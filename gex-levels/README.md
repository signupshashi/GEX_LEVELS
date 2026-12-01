# GEX Levels

A local, read-only options dashboard for Schwab / thinkorswim data: dealer gamma exposure (GEX) levels on a live
chart, a multi-symbol GEX scanner with a transparent ranking, an Opportunities scanner with backtested setups,
portfolio risk and stress tests, and a track record that scores every signal against what actually happened.

It runs on your own PC and shows itself in your browser at `http://127.0.0.1:8050`.
**It never places orders**: order entry stays in thinkorswim.

> Not financial advice. GEX is an estimate built on assumptions about who holds which side of each option,
> and every number here is a model output, not a prediction or a guarantee.

## Features
- **Chart**: candles with the top GEX levels, call / put walls, gamma flip, expected-move bands, VWAP and indicators.
- **Heatmap**: GEX by strike and expiration.
- **Scanner** (up to 200 symbols, load from Excel / CSV): Net GEX in $ per 1% move and as a % of average daily
  dollar volume, comparison with the symbol's own history, day-over-day change (price move vs everything else),
  0-2 DTE gamma concentration, pin risk, confirmed regime-change alerts, and a Top 10 with a per-factor
  breakdown of its ranking points (an unvalidated ranking, not a probability).
- **Opportunities**: swing and day setups backtested on 5 years of daily bars, a specific contract, entry,
  stop and targets, alerts.
- **Trade view**: trade planner, spread builder, option chain, positions, flow, level log, edge, journal,
  dealer greeks, IV skew, **portfolio risk** (beta-weighted greeks, stress grid, limits).
- **Track record**: every signal recorded in market hours and scored afterwards, with 95% ranges.
- **Daily option-chain snapshots**: your own options history, saved after each close.
- **Runs reliably**: optional start with Windows, watchdog restarts, keep-awake in market hours, health
  checks, log files and nightly backups.

Full user guide: [README.txt](README.txt).

## Quick start (Windows)
1. Install Python 3.11+ from python.org (tick "Add python.exe to PATH").
2. Try it with sample data, no login: double-click `start-demo.bat`.
3. Create a Schwab developer app (developer.schwab.com), callback URL `https://127.0.0.1:8182`.
4. Copy `config.example.json` to `config.json` and put your app key and secret in it.
5. Double-click `start.bat` and log in to Schwab once.
6. Optional: `install-autostart.bat` to run it hidden at every Windows login.

## Keep your keys and data out of git
`.gitignore` already excludes them. Never commit:
- `config.json` (your Schwab app key and secret) and `schwab_token.json` (your login)
- `history/`, `logs/`, `backups/`, `journal.json`, `watchlist*.csv` (your trading data)

## Tests
Run against a mock Schwab client, no login or market data needed:
```
pip install -r requirements-dev.txt
python tests/run_all.py --quick     # unit tests, seconds
python tests/run_all.py             # everything incl. end-to-end, a few minutes
```

## Layout
| Path | What |
|---|---|
| `server.py` | web server, Schwab connection, all endpoints and background jobs |
| `gex.py` | GEX math (exposure, walls, flip, profile, expected moves) |
| `scanplus.py` | scanner analytics and ranking |
| `opps.py` | Opportunities engine (setups, backtests, contracts, odds) |
| `tracker.py`, `snapshots.py`, `portfolio.py`, `ops.py`, `supervisor.py` | track record, chain snapshots, portfolio risk, logs / backups / keep-awake, watchdog |
| `static/` | the web page |
| `tests/` | test suites and the mock Schwab client |

## License
MIT, see [LICENSE](LICENSE). Third-party code and trademarks: [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
