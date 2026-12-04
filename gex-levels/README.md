# GEX Levels

A local dashboard that pulls option chains from the Schwab Market Data API and shows
dealer gamma exposure (GEX) levels, a trade desk, a stocks desk and an estimated
dealer positioning model in your browser at `http://127.0.0.1:8050`.

It runs entirely on your own machine. It never places orders.

> Not financial advice. Picks, sizing and the dealer model are estimates; the app
> labels every number as DATA, CALC or MODEL. Paper trade first.

## Requirements

- Python 3.11+
- A Schwab developer app (free, approval takes 1-3 days) for live data.
  The demo mode needs no account.

## Quick start (demo, no login)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python server.py --demo
```

Then open http://127.0.0.1:8050. On Windows you can double-click `start-demo.bat` instead.

## Live data (Schwab)

1. At developer.schwab.com create an app with **Market Data Production**
   (add Accounts and Trading if offered) and callback URL `https://127.0.0.1:8182`.
2. Copy `config.example.json` to `config.json` and paste your App Key and Secret.
   `config.json` is git-ignored, so your keys stay local.
3. Run `python server.py` (or `start.bat`). A Schwab login opens; approve it and
   click through the expected certificate warning for `127.0.0.1:8182`.
   The login token is saved to `schwab_token.json` (also git-ignored).

Schwab asks you to log in again about once a week; the dashboard prompts you.

Full user guide (phone access, autostart, backups, every panel): see `README.txt`.

## Files that stay on your machine

These are created at runtime and listed in `.gitignore`. Do not commit them:

| File / folder | Contains |
|---|---|
| `config.json` | Schwab App Key and Secret |
| `schwab_token.json` | Schwab OAuth access/refresh token |
| `phone_access.json` | Phone access code |
| `history/` | OI snapshots, paper trades, journal, dealer recordings |
| `logs/`, `exports/`, `backups/` | Logs, CSV exports, backups |
| `watchlist.csv`, `journal.json` | Your watchlist and journal |

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest tests
```

UI flows (need Node and the demo server on port 8050):
`node tests/ui/clickthrough.js`, `node tests/ui/rail.js`, `node tests/ui/desk_flow.js`,
`node tests/ui/stocks_flow.js`, `node tests/ui/dealer_flow.js`.

Check live data during market hours: `python tools/validate_live.py --symbols SPY,QQQ`.

## Project layout

- `server.py` – Flask app and Schwab client
- `gex.py`, `dealer.py`, `positioning.py` – GEX and dealer positioning math
- `desk.py`, `trade.py`, `manage.py` – trade desk, tickets, position management
- `stocks.py`, `stocks_api.py` – stocks desk
- `static/` – front end (vanilla JS, TradingView Lightweight Charts)
- `research/` – backtests and their results
- `tests/` – pytest suite and sample market data
