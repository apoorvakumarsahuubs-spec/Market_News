# Market & Business News Telegram Bot

A Telegram bot anyone can message at any time to get:

- **Sensex** and **Nifty 50** levels with the day's change
- **Gold** (international price in USD/oz, converted to approx. INR per 10 g)
- **USD/INR** exchange rate
- A short **summary of the major business news** (Indian and global), written by an LLM

## Commands

| Command | What it does |
|---|---|
| `/markets` | Sensex, Nifty 50, Gold and USD/INR |
| `/sensex` `/nifty` `/gold` `/usd` | One item only |
| `/news` | Summary of the major business headlines |
| `/brief` | Prices and news together |
| `/help` | Shows the commands |

Plain messages such as "what is the sensex today" or "gold price" also work, and there are
tap-to-use buttons.

## How it works

- Telegram sends each message to a small Flask web server (webhook), so replies are instant
  and no polling loop is needed.
- Prices come from Yahoo Finance's public chart endpoint, with free fallbacks for gold
  (gold-api.com) and USD/INR (open.er-api.com).
- News is collected from several business RSS feeds, then summarized by Claude, Gemini or Groq
  (whichever API key you set). With no key it falls back to a simple built-in ranking.
- Results are cached (prices 60 s, news 30 min), so many users cost almost nothing and one
  AI call serves everyone. Requests are rate-limited per chat.

## Run locally or in Google Colab (for testing)

```bash
pip install flask feedparser requests
export TELEGRAM_BOT_TOKEN=123456:ABC...
python bot.py --poll
```

## Deploy

See the step-by-step guide (Render free plan): set `TELEGRAM_BOT_TOKEN`, `WEBHOOK_SECRET`
and optionally one AI key as environment variables, build with
`pip install -r requirements.txt`, and start with
`gunicorn bot:app --workers 1 --threads 8 --timeout 120 --bind 0.0.0.0:$PORT`.

## Data sources and notes

- Market data: Yahoo Finance public endpoint (unofficial, can be delayed or rate-limited).
- Gold fallback: gold-api.com. Exchange-rate fallback: Exchange Rate API (open access,
  updated daily, attribution: https://www.exchangerate-api.com).
- Gold in INR is the **international price converted**; Indian jewellery and MCX rates differ
  because of import duty, GST and local premiums.
- Prices are informational only and **not investment advice**.
