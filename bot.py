#!/usr/bin/env python3
"""
Market & Business News Bot (Telegram, on demand)
------------------------------------------------
Anyone can open the bot and ask, any time:
    /markets  -> Sensex, Nifty 50, Gold, USD/INR
    /sensex  /nifty  /gold  /usd   -> one item
    /news     -> AI summary of the major business headlines
    /brief    -> prices + news together
Plain questions like "what is the sensex today" also work.

Runs as a webhook web server (Flask + gunicorn), e.g. on Render's free plan.
For quick testing on your own computer or Colab:  python bot.py --poll

Environment variables
    TELEGRAM_BOT_TOKEN   (required) from @BotFather
    WEBHOOK_SECRET       (required for webhook mode) any random string of letters/digits/_/-
    PUBLIC_URL           (optional) your public https URL; Render sets RENDER_EXTERNAL_URL itself
    ANTHROPIC_API_KEY | GEMINI_API_KEY | GROQ_API_KEY   (optional, first found is used;
                         with none, the news summary uses a simple built-in ranking)
    CLAUDE_MODEL, GEMINI_MODEL, GROQ_MODEL              (optional model overrides)
"""

import html as htmllib
import os
import re
import sys
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import feedparser
import requests
from flask import Flask, abort, request

# ----------------------------------------------------------------------------
# CONFIG
# ----------------------------------------------------------------------------

TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.0-flash")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")

PRICE_TTL = 60          # seconds to reuse fetched prices (protects free data sources)
NEWS_TTL = 30 * 60      # seconds to reuse a news summary (one AI call serves everyone)
USER_COOLDOWN = 3       # seconds between requests from the same chat
NEWS_STORIES = 6
NEWS_HOURS_BACK = 48
OUNCE_IN_GRAMS = 31.1035

IST = timezone(timedelta(hours=5, minutes=30))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}

# Some feeds may be down or change over time; failures are skipped automatically.
NEWS_FEEDS = [
    "https://feeds.bbci.co.uk/news/business/rss.xml",
    "https://www.theguardian.com/uk/business/rss",
    "https://www.livemint.com/rss/markets",
    "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms",
    "https://www.moneycontrol.com/rss/business.xml",
    "https://www.thehindubusinessline.com/markets/feeder/default.rss",
    "https://www.cnbc.com/id/10001147/device/rss/rss.html",
]
BUSINESS_KEYWORDS = [
    "sensex", "nifty", "rbi", "inflation", "gdp", "rate", "markets", "stocks", "shares",
    "economy", "budget", "tariff", "trade", "oil", "gold", "dollar", "rupee", "fed",
    "bank", "earnings", "profit", "ipo", "india", "recession", "merger", "crude",
]

app = Flask(__name__)

# ----------------------------------------------------------------------------
# SMALL HELPERS: cache, formatting
# ----------------------------------------------------------------------------

_cache = {}
_cache_lock = threading.Lock()
_key_locks = defaultdict(threading.Lock)


def cached(key, ttl, fn):
    """Return a fresh cached value, or compute it once even if many users ask at the same time.
    If recomputing fails but an old value exists, the old value is returned."""
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
    if hit and now - hit[0] < ttl:
        return hit[1]
    with _key_locks[key]:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        try:
            value = fn()
        except Exception:
            if hit:
                return hit[1]
            raise
        with _cache_lock:
            _cache[key] = (time.time(), value)
        return value


def esc(s):
    return htmllib.escape(str(s), quote=False)


def inr(x, decimals=0):
    """Format a number in Indian grouping, e.g. 1,23,456."""
    s = f"{abs(x):.{decimals}f}"
    whole, _, frac = s.partition(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        whole = head + "," + tail
    return ("-" if x < 0 else "") + "\u20b9" + whole + ("." + frac if frac else "")


def as_of(ts):
    return datetime.fromtimestamp(ts, IST).strftime("%d %b, %I:%M %p IST")


def change_text(price, prev):
    if not prev:
        return ""
    ch = price - prev
    pct = ch / prev * 100
    arrow = "\U0001F7E2\u25B2" if ch >= 0 else "\U0001F534\u25BC"
    return f"{arrow} {ch:+,.2f} ({pct:+.2f}%)"


# ----------------------------------------------------------------------------
# PRICES
# ----------------------------------------------------------------------------


def http_get_json(url, params=None, timeout=10):
    r = requests.get(url, params=params, headers=UA, timeout=timeout)
    r.raise_for_status()
    return r.json()


def yahoo_quote(symbol):
    """Latest price and previous close from Yahoo Finance's public chart endpoint."""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + quote(symbol, safe="")
    data = http_get_json(url, {"range": "5d", "interval": "1d"})
    res = data["chart"]["result"][0]
    meta = res["meta"]
    price = meta.get("regularMarketPrice")
    if price is None:
        raise ValueError("no price in response")
    ts = meta.get("regularMarketTime")
    offset = meta.get("gmtoffset") or 0
    stamps = res.get("timestamp") or []
    closes = ((res.get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    prev = None
    if ts is not None:
        market_day = (ts + offset) // 86400
        for t, c in zip(stamps, closes):
            if c is not None and (t + offset) // 86400 < market_day:
                prev = c  # last close from an earlier day
    if prev is None:
        prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    return {"price": float(price), "prev": prev, "time": ts, "source": "yahoo"}


def usd_inr_fallback():
    d = http_get_json("https://open.er-api.com/v6/latest/USD")
    return {"price": float(d["rates"]["INR"]), "prev": None,
            "time": d.get("time_last_update_unix"), "source": "exchangerate-api"}


def gold_fallback():
    d = http_get_json("https://api.gold-api.com/price/XAU")
    ts = None
    try:
        ts = datetime.fromisoformat(d["updatedAt"].replace("Z", "+00:00")).timestamp()
    except Exception:
        pass
    return {"price": float(d["price"]), "prev": None, "time": ts, "source": "gold-api"}


SOURCES = {
    "sensex": ("^BSESN", None),
    "nifty": ("^NSEI", None),
    "gold": ("GC=F", gold_fallback),     # COMEX gold futures, USD per troy ounce
    "usd": ("INR=X", usd_inr_fallback),  # USD/INR
}


def get_quotes():
    def fetch(key):
        symbol, fallback = SOURCES[key]
        try:
            return yahoo_quote(symbol)
        except Exception as e:
            print(f"[warn] {key}: Yahoo failed ({e})", file=sys.stderr)
        if fallback:
            try:
                return fallback()
            except Exception as e:
                print(f"[warn] {key}: fallback failed ({e})", file=sys.stderr)
        return None

    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {k: ex.submit(fetch, k) for k in SOURCES}
        return {k: f.result() for k, f in futures.items()}


def block_index(title, q):
    if not q:
        return f"<b>{title}</b>\nData unavailable right now. Please try again in a minute."
    out = f"<b>{title}</b>  <code>{q['price']:,.2f}</code>"
    ch = change_text(q["price"], q["prev"])
    if ch:
        out += "\n" + ch
    if q.get("time"):
        out += f"\n<i>as of {as_of(q['time'])}</i>"
    return out


def block_gold(g, usd):
    if not g:
        return "<b>Gold</b>\nData unavailable right now. Please try again in a minute."
    out = f"<b>Gold (international)</b>  <code>${g['price']:,.2f}</code> per oz"
    ch = change_text(g["price"], g["prev"])
    if ch:
        out += "\n" + ch
    if usd:
        per10g = g["price"] * usd["price"] / OUNCE_IN_GRAMS * 10
        out += f"\n\u2248 <code>{inr(per10g)}</code> per 10 g at the current USD/INR"
    if g.get("time"):
        out += f"\n<i>as of {as_of(g['time'])}</i>"
    out += ("\n<i>This is the international price converted to rupees. Shop and MCX rates in "
            "India differ (import duty, GST, local premium).</i>")
    return out


def block_usd(q):
    if not q:
        return "<b>USD/INR</b>\nData unavailable right now. Please try again in a minute."
    out = f"<b>USD/INR</b>  1 USD = <code>\u20b9{q['price']:.2f}</code>"
    ch = change_text(q["price"], q["prev"])
    if ch:
        out += "\n" + ch
    if q.get("time"):
        out += f"\n<i>as of {as_of(q['time'])}</i>"
    if q.get("source") == "exchangerate-api":
        out += "\n<i>Rates by Exchange Rate API (exchangerate-api.com), updated daily.</i>"
    return out


def market_message(keys=None):
    quotes = cached("quotes", PRICE_TTL, get_quotes)
    keys = keys or ["sensex", "nifty", "gold", "usd"]
    blocks = {
        "sensex": lambda: block_index("Sensex", quotes["sensex"]),
        "nifty": lambda: block_index("Nifty 50", quotes["nifty"]),
        "gold": lambda: block_gold(quotes["gold"], quotes["usd"]),
        "usd": lambda: block_usd(quotes["usd"]),
    }
    parts = ["<b>\U0001F4CA Market snapshot</b>"] + [blocks[k]() for k in keys]
    parts.append("<i>Public data, may be delayed. Not investment advice.</i>")
    return "\n\n".join(parts)


# ----------------------------------------------------------------------------
# NEWS
# ----------------------------------------------------------------------------


def clean(text):
    return htmllib.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def fetch_one_feed(url):
    try:
        r = requests.get(url, headers=UA, timeout=10)
        r.raise_for_status()
        feed = feedparser.parse(r.content)
    except Exception as e:
        print(f"[warn] feed failed {url}: {e}", file=sys.stderr)
        return []
    source = feed.feed.get("title", url)
    cutoff = time.time() - NEWS_HOURS_BACK * 3600
    out = []
    for entry in feed.entries[:20]:
        t = entry.get("published_parsed") or entry.get("updated_parsed")
        if t and time.mktime(t) < cutoff - 86400:  # mktime uses local tz; allow a day of slack
            continue
        title = clean(entry.get("title"))
        link = entry.get("link")
        if title and link:
            out.append({"title": title, "link": link, "source": source,
                        "summary": clean(entry.get("summary"))[:300]})
    return out


def fetch_news_items():
    with ThreadPoolExecutor(max_workers=7) as ex:
        results = list(ex.map(fetch_one_feed, NEWS_FEEDS))
    items, seen = [], set()
    for batch in results:
        for it in batch:
            key = it["title"].lower()
            if key not in seen:
                seen.add(key)
                items.append(it)
    return items[:100]


NEWS_PROMPT = """You are a business news editor writing a short digest for Indian readers.

Below are {n} headlines from business news feeds. Pick the {k} most important stories,
giving priority to Indian markets and economy (Sensex, Nifty, RBI, rupee, major companies,
policy) and to major global business and market news that affects them (central banks,
oil, gold, trade, big companies). If several headlines cover the same event, merge them.

For each story write:
- a short headline
- a 2 sentence summary based ONLY on the information given below (never invent details or numbers)
- the source name and the link

Format as plain text, no markdown symbols, numbered 1 to {k}, with a blank line between
stories. Do not add an introduction or a closing remark.

HEADLINES:
{headlines}
"""


def ask_claude(prompt):
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": os.environ["ANTHROPIC_API_KEY"],
                 "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": CLAUDE_MODEL, "max_tokens": 1500,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=90,
    )
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json()["content"] if b.get("type") == "text").strip()


def ask_gemini(prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent"
    r = requests.post(url, headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"]},
                      json={"contents": [{"parts": [{"text": prompt}]}]}, timeout=90)
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts).strip()


def ask_groq(prompt):
    r = requests.post(
        "https://api.groq.com/openai/v1/chat/completions",
        headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
        json={"model": GROQ_MODEL, "temperature": 0.3,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=90,
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


STOPWORDS = set("the a an and or of to in on for with at by from is are was were be as it its this "
                "that after over into new says say will has have had not but about up out than more "
                "what who how why when".split())


def words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOPWORDS and len(w) > 2}


def no_ai_summary(items):
    """No API key: rank by how many sources cover a story plus business keywords."""
    tokens = [words(it["title"]) for it in items]
    scored = []
    for i, it in enumerate(items):
        sources = {it["source"]}
        for j, other in enumerate(items):
            if i != j and tokens[i] and tokens[j]:
                if len(tokens[i] & tokens[j]) / min(len(tokens[i]), len(tokens[j])) >= 0.5:
                    sources.add(other["source"])
        text = (it["title"] + " " + it["summary"]).lower()
        hits = sum(1 for k in BUSINESS_KEYWORDS if re.search(rf"\b{re.escape(k)}\b", text))
        scored.append((len(sources) * 3 + hits, it))
    scored.sort(key=lambda x: x[0], reverse=True)

    picked, picked_tokens = [], []
    for _, it in scored:
        t = words(it["title"])
        if any(t and p and len(t & p) / min(len(t), len(p)) >= 0.5 for p in picked_tokens):
            continue
        picked.append(it)
        picked_tokens.append(t)
        if len(picked) == NEWS_STORIES:
            break
    lines = []
    for n, it in enumerate(picked, 1):
        lines.append(f"{n}. {it['title']}")
        if it["summary"]:
            s = it["summary"]
            lines.append(s[:220].rstrip() + ("..." if len(s) > 220 else ""))
        lines.append(f"Source: {it['source']} - {it['link']}")
        lines.append("")
    return "\n".join(lines).strip()


def make_news_text():
    items = fetch_news_items()
    if not items:
        raise RuntimeError("no news items")
    headlines = "\n".join(f"{i + 1}. [{it['source']}] {it['title']} | {it['summary']} | {it['link']}"
                          for i, it in enumerate(items))
    prompt = NEWS_PROMPT.format(n=len(items), k=min(NEWS_STORIES, len(items)), headlines=headlines)

    providers = []
    if os.environ.get("ANTHROPIC_API_KEY"):
        providers.append(("Claude", ask_claude))
    if os.environ.get("GEMINI_API_KEY"):
        providers.append(("Gemini", ask_gemini))
    if os.environ.get("GROQ_API_KEY"):
        providers.append(("Groq", ask_groq))

    body, used_ai = None, False
    for name, fn in providers:
        try:
            body = fn(prompt)
            used_ai = bool(body)
            if body:
                break
        except Exception as e:
            print(f"[warn] {name} failed ({e})", file=sys.stderr)
    if not body:
        body = no_ai_summary(items)

    stamp = datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
    note = ("Summaries are AI-generated from headlines; open the links for the full stories."
            if used_ai else "Headlines and snippets are taken from the news feeds' own text.")
    return f"\U0001F4F0 Business news summary ({stamp})\n\n{body}\n\n{note}"


# ----------------------------------------------------------------------------
# TELEGRAM
# ----------------------------------------------------------------------------


def api(method):
    return f"https://api.telegram.org/bot{TOKEN}/{method}"


KEYBOARD = {
    "keyboard": [[{"text": "\U0001F4C8 Markets"}, {"text": "\U0001F4F0 Business News"}],
                 [{"text": "\U0001F5DE Full Brief"}, {"text": "\u2139\uFE0F Help"}]],
    "resize_keyboard": True,
}
BUTTON_MAP = {
    "\U0001F4C8 Markets": "markets",
    "\U0001F4F0 Business News": "news",
    "\U0001F5DE Full Brief": "brief",
    "\u2139\uFE0F Help": "help",
}

HELP_HTML = (
    "<b>Market &amp; Business News Bot</b>\n\n"
    "Ask me any time:\n"
    "/markets - Sensex, Nifty 50, Gold and USD/INR\n"
    "/sensex, /nifty, /gold, /usd - one at a time\n"
    "/news - summary of the major business headlines\n"
    "/brief - prices and news together\n\n"
    "You can also just type things like <i>what is the sensex today</i> or <i>gold price</i>, "
    "or use the buttons below.\n\n"
    "<i>Data comes from public sources and can be delayed. Not investment advice.</i>"
)

COMMAND_ALIASES = {
    "start": "start", "help": "help",
    "markets": "markets", "market": "markets", "prices": "markets", "price": "markets",
    "snapshot": "markets",
    "sensex": "sensex", "nifty": "nifty", "gold": "gold",
    "usd": "usd", "dollar": "usd", "rupee": "usd", "inr": "usd",
    "news": "news", "brief": "brief",
}


def guess_intent(t):
    if "brief" in t:
        return "brief"
    kws = [("sensex", "sensex"), ("nifty", "nifty"), ("gold", "gold"), ("dollar", "usd"),
           ("usd", "usd"), ("rupee", "usd"), ("inr", "usd"), ("exchange", "usd")]
    found = []
    for k, v in kws:
        if k in t and v not in found:
            found.append(v)
    if found:
        return "assets:" + ",".join(found)
    if "news" in t or "headline" in t:
        return "news"
    if any(w in t for w in ("price", "market", "rate", "stock")):
        return "markets"
    return ""


def tg_send(chat_id, text, html=False, keyboard=False):
    for i in range(0, len(text), 4000):
        payload = {"chat_id": chat_id, "text": text[i:i + 4000], "disable_web_page_preview": True}
        if html:
            payload["parse_mode"] = "HTML"
        if keyboard and i == 0:
            payload["reply_markup"] = KEYBOARD
        for attempt in range(3):
            r = requests.post(api("sendMessage"), json=payload, timeout=20)
            if r.status_code == 429:
                time.sleep(r.json().get("parameters", {}).get("retry_after", 2) + 1)
                continue
            if not r.ok:
                print(f"[warn] sendMessage {r.status_code}: {r.text[:200]}", file=sys.stderr)
            break


def route(text):
    """Turn the user's message into an intent string."""
    raw = text.strip()
    if raw.startswith("/"):
        cmd = raw.split()[0][1:].split("@")[0].lower()
        return COMMAND_ALIASES.get(cmd, "unknown")
    if raw in BUTTON_MAP:
        return BUTTON_MAP[raw]
    return guess_intent(raw.lower()) or "unknown"


def respond(chat_id, intent):
    if intent in ("start", "help"):
        tg_send(chat_id, HELP_HTML, html=True, keyboard=True)
    elif intent == "markets":
        tg_send(chat_id, market_message(), html=True, keyboard=True)
    elif intent in ("sensex", "nifty", "gold", "usd"):
        tg_send(chat_id, market_message([intent]), html=True)
    elif intent.startswith("assets:"):
        tg_send(chat_id, market_message(intent.split(":", 1)[1].split(",")), html=True)
    elif intent == "news":
        tg_send(chat_id, cached("news", NEWS_TTL, make_news_text))
    elif intent == "brief":
        tg_send(chat_id, market_message(), html=True)
        tg_send(chat_id, cached("news", NEWS_TTL, make_news_text))
    else:
        tg_send(chat_id, "I didn't understand that. Try /markets, /news or /brief, "
                         "or ask something like \"gold price\".", keyboard=True)


_last_request = {}
_last_warned = {}
_seen_updates = OrderedDict()
_state_lock = threading.Lock()


def handle_update(update):
    uid = update.get("update_id")
    with _state_lock:
        if uid is not None:
            if uid in _seen_updates:   # Telegram retried a delivery we already handled
                return
            _seen_updates[uid] = True
            while len(_seen_updates) > 2000:
                _seen_updates.popitem(last=False)

    msg = update.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    text = (msg.get("text") or "").strip()
    if not chat_id or not text:
        return

    intent = route(text)
    # In groups, stay quiet unless it was a command or a button press
    if (msg.get("chat") or {}).get("type") != "private" and not text.startswith("/") and intent == "unknown":
        return

    now = time.time()
    notify = False
    with _state_lock:
        if now - _last_request.get(chat_id, 0) < USER_COOLDOWN:
            wait = True
            # tell the user once per window; stay silent for further rapid messages
            if now - _last_warned.get(chat_id, 0) >= USER_COOLDOWN:
                _last_warned[chat_id] = now
                notify = True
        else:
            wait = False
            _last_request[chat_id] = now
            if len(_last_request) > 5000:
                for k in [k for k, v in _last_request.items() if now - v > 3600]:
                    del _last_request[k]
                    _last_warned.pop(k, None)
    if wait:
        if notify:
            tg_send(chat_id, "One moment, please wait a few seconds between requests.")
        return

    if intent in ("news", "brief", "markets") or intent.startswith("assets:") or intent in ("sensex", "nifty", "gold", "usd"):
        try:
            requests.post(api("sendChatAction"), json={"chat_id": chat_id, "action": "typing"}, timeout=10)
        except Exception:
            pass
    try:
        respond(chat_id, intent)
    except Exception as e:
        print(f"[error] handling '{text[:40]}': {e}", file=sys.stderr)
        tg_send(chat_id, "Sorry, something went wrong while fetching that. Please try again in a minute.")


def safe_handle(update):
    try:
        handle_update(update)
    except Exception as e:
        print(f"[error] update failed: {e}", file=sys.stderr)


# ----------------------------------------------------------------------------
# WEB SERVER (webhook mode)
# ----------------------------------------------------------------------------


@app.get("/")
def home():
    return "Market & Business News bot is running."


@app.get("/health")
def health():
    return "ok"


@app.post("/webhook")
def webhook():
    if not WEBHOOK_SECRET or request.headers.get("X-Telegram-Bot-Api-Secret-Token") != WEBHOOK_SECRET:
        abort(403)
    update = request.get_json(silent=True) or {}
    # Answer Telegram immediately; do the real work in the background.
    threading.Thread(target=safe_handle, args=(update,), daemon=True).start()
    return "ok"


def setup_bot_profile():
    commands = [
        {"command": "markets", "description": "Sensex, Nifty, Gold and USD/INR"},
        {"command": "news", "description": "Major business news summary"},
        {"command": "brief", "description": "Prices and news together"},
        {"command": "sensex", "description": "Sensex"},
        {"command": "nifty", "description": "Nifty 50"},
        {"command": "gold", "description": "Gold price"},
        {"command": "usd", "description": "Dollar to rupee rate"},
        {"command": "help", "description": "How to use this bot"},
    ]
    for method, payload in [
        ("setMyCommands", {"commands": commands}),
        ("setMyShortDescription",
         {"short_description": "Sensex, Nifty, Gold, USD/INR and business news summaries on demand."}),
        ("setMyDescription",
         {"description": "Ask me any time for the Sensex, Nifty 50, gold price and dollar-rupee rate, "
                         "plus a summary of the major business news. Press Start."}),
    ]:
        try:
            requests.post(api(method), json=payload, timeout=20)
        except Exception as e:
            print(f"[warn] {method} failed: {e}", file=sys.stderr)


def startup():
    if not TOKEN:
        print("[warn] TELEGRAM_BOT_TOKEN is not set.", file=sys.stderr)
        return
    setup_bot_profile()
    if not (PUBLIC_URL and WEBHOOK_SECRET):
        print("[warn] PUBLIC_URL / WEBHOOK_SECRET missing: webhook not set.", file=sys.stderr)
        return
    try:
        r = requests.post(api("setWebhook"), json={
            "url": PUBLIC_URL.rstrip("/") + "/webhook",
            "secret_token": WEBHOOK_SECRET,
            "allowed_updates": ["message"],
            "max_connections": 20,
        }, timeout=20)
        print("setWebhook:", r.text[:200])
    except Exception as e:
        print(f"[warn] setWebhook failed: {e}", file=sys.stderr)


# ----------------------------------------------------------------------------
# POLLING MODE (for testing on your own computer / Colab)
# ----------------------------------------------------------------------------


def run_polling():
    if not TOKEN:
        sys.exit("Set TELEGRAM_BOT_TOKEN first.")
    requests.post(api("deleteWebhook"), json={"drop_pending_updates": False}, timeout=20)
    setup_bot_profile()
    print("Polling for messages. Press Ctrl+C (or stop the cell) to quit.")
    offset = 0
    while True:
        try:
            r = requests.get(api("getUpdates"), params={"offset": offset, "timeout": 30}, timeout=45)
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                threading.Thread(target=safe_handle, args=(u,), daemon=True).start()
        except Exception as e:
            print(f"[warn] polling error: {e}", file=sys.stderr)
            time.sleep(3)


if "--poll" not in sys.argv:
    threading.Thread(target=startup, daemon=True).start()

if __name__ == "__main__":
    if "--poll" in sys.argv:
        run_polling()
    else:
        app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
