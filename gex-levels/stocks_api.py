"""Stocks desk: server wiring (routes, Schwab data, background refresh). The logic is in stocks.py.

Installed by one line at the end of server.py:  stocks_api.install(sys.modules[__name__])
It only READS the options side (the server's Schwab client and caches, the desk's market verdict and risk
settings, your Schwab positions, the morning data check). Everything it writes lives in history/stocks/:
    settings.json   the Stocks desk's own risk settings and scan list options
    book.json       paper picks, intraday paper trades, positions you track yourself
    watchlist.json  the stocks you follow, with price alerts
    alerts.json     today's stock alerts
Nothing here can place, change or cancel an order.
"""
from __future__ import annotations

import csv
import io
import math
import random
import threading
import time
from datetime import datetime, timedelta, timezone

from flask import Response, jsonify, request

import manage as mg
import opps
import stocks as stk

S = None                      # the server module
STK = {"state": "idle", "progress": "", "result": None, "error": None, "last": None, "viewed": 0.0}
_lock = threading.Lock()
_q_cache: dict = {}
_x_cache: dict = {}           # (symbol, last bar time, bars, rule) -> (X, backtest, technicals)
_i_cache: dict = {}           # symbol -> (fetched at, 5-minute bars)
_detail_cache: dict = {}
_jobs = {"started": False}
REFRESH_SESSION = 60          # seconds between scans in market hours (prices and forming setups)
REFRESH_CLOSED = 15 * 60
MAX_SYMBOLS = 650
INTRADAY_MAX = 40             # 5-minute history is loaded for the watchlist + picks only (Schwab request budget)
INDEXES = {"SPX", "NDX", "RUT", "VIX", "XSP", "DJX", "OEX"}
GICS_ETF = {"Information Technology": "XLK", "Financials": "XLF", "Energy": "XLE", "Health Care": "XLV",
            "Consumer Discretionary": "XLY", "Consumer Staples": "XLP", "Industrials": "XLI", "Materials": "XLB",
            "Utilities": "XLU", "Real Estate": "XLRE", "Communication Services": "XLC"}
_sp500 = {"rows": None}


def paths():
    h = S.HIST_DIR / "stocks"
    return {"dir": h, "settings": h / "settings.json", "book": h / "book.json", "watch": h / "watchlist.json",
            "alerts": h / "alerts.json"}


def book():
    return stk.StockBook(paths()["book"])


def watch():
    return stk.Watchlist(paths()["watch"])


def alerts():
    return mg.AlertBook(paths()["alerts"])


def settings():
    desk_risk = None
    try:
        desk_risk = S.dsk.risk_settings(S.DESK_RISK_PATH)          # read only: the starting values
    except Exception:  # noqa: BLE001
        pass
    return stk.read_settings(paths()["settings"], desk_risk)


def backtest_file():
    return S.HERE / "stocks_backtest.json"


def sp500():
    """S&P 500 members and their GICS sectors (stocks_sp500.csv, from the public datasets/s-and-p-500-companies list)."""
    if _sp500["rows"] is None:
        rows = {}
        try:
            with open(S.HERE / "stocks_sp500.csv", encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    sym = (r.get("Symbol") or "").strip().upper()
                    if sym:
                        rows[sym] = r.get("GICS Sector") or None
        except OSError:
            pass
        _sp500["rows"] = rows
    return _sp500["rows"]


def now_ts():
    return S.DEMO_NOW.timestamp() if S.DEMO else time.time()


def minutes_since_open():
    et = datetime.fromtimestamp(now_ts(), S.cdl.ET) if S.cdl.ET else datetime.now()
    return et.hour * 60 + et.minute - 570


def friendly(e):
    try:
        return S.friendly_error(e)
    except Exception:  # noqa: BLE001
        return str(e)


# ----------------------------------------------------------------------------- data
def quotes(symbols: list[str]) -> dict:
    """Full Schwab quotes: price, % change, day open/high/low, volume, bid/ask, quote time, delayed flag.
    Cached 10 seconds. Demo: the last demo close, marked 'demo'."""
    out, need = {}, []
    for s in symbols:
        hit = _q_cache.get(s)
        if hit and time.time() - hit[0] < 10:
            out[s] = hit[1]
        else:
            need.append(s)
    if S.DEMO:
        for s in need:
            try:
                b = S.demo_daily(s)
                c, pc = b[-1]["close"], b[-2]["close"]
                q = {"price": c, "chgPct": c / pc - 1, "open": b[-1]["open"], "high": b[-1]["high"], "low": b[-1]["low"],
                     "volume": b[-1]["volume"], "bid": round(c - 0.01, 2), "ask": round(c + 0.01, 2),
                     "quoteTime": int(now_ts() * 1000), "delayed": False, "demo": True}
            except Exception:  # noqa: BLE001
                continue
            out[s] = q
            _q_cache[s] = (time.time(), q)
        return out
    for i in range(0, len(need), 100):
        part = need[i:i + 100]
        try:
            r = S.client.get_quotes([S.SYMBOL_MAP.get(s, s) for s in part])
            r.raise_for_status()
            data = r.json() or {}
        except Exception as e:  # noqa: BLE001
            print("[stocks] quotes unavailable:", friendly(e)[:100])
            continue
        for s in part:
            ent = data.get(S.SYMBOL_MAP.get(s, s)) or {}
            qq = ent.get("quote") or {}
            px = S.fut.quote_price(ent)
            if not px:
                continue
            close = stk._f(qq.get("closePrice"))
            chg = stk._f(qq.get("netPercentChange"))
            q = {"price": px, "chgPct": (chg / 100 if chg is not None else (px / close - 1 if close else None)),
                 "open": stk._f(qq.get("openPrice")), "high": stk._f(qq.get("highPrice")), "low": stk._f(qq.get("lowPrice")),
                 "volume": stk._f(qq.get("totalVolume")), "bid": stk._f(qq.get("bidPrice")), "ask": stk._f(qq.get("askPrice")),
                 "close": close, "quoteTime": qq.get("quoteTime") or qq.get("tradeTime"),
                 "delayed": ent.get("realtime") is False or bool(qq.get("delayed")),
                 "high52": stk._f(qq.get("52WeekHigh")), "low52": stk._f(qq.get("52WeekLow"))}
            out[s] = q
            _q_cache[s] = (time.time(), q)
    return out


def daily(sym, today, over):
    """Completed daily bars (the server's 5-year cache, refreshed once a session)."""
    return S._desk_bars(sym, today, over)


def demo_intraday(sym, close):
    """A deterministic 5-minute series for the demo (6 sessions to 2026-11-25 15:45 ET) ending near the close."""
    rnd = random.Random(sum(ord(c) * (k + 7) for k, c in enumerate(sym)))
    et = S.cdl.ET
    out, px = [], close * (1 + rnd.gauss(0, 0.01))
    days = [datetime(2026, 11, d) for d in (18, 19, 20, 21, 24, 25)]
    for d in days:
        t = datetime(d.year, d.month, d.day, 9, 30, tzinfo=et)
        end = datetime(d.year, d.month, d.day, 15, 45, tzinfo=et) if d.day == 25 else datetime(d.year, d.month, d.day, 16, 0, tzinfo=et)
        k = 0
        while t < end:
            o = px
            px = px * math.exp(rnd.gauss(0, 0.0016))
            u = (k - 39) / 39.0
            v = int(rnd.uniform(0.6, 1.4) * 80_000 * (1 + 1.6 * u * u))
            out.append({"time": int(t.timestamp()), "open": round(o, 2), "high": round(max(o, px) * 1.0007, 2),
                        "low": round(min(o, px) * 0.9993, 2), "close": round(px, 2), "volume": v})
            t += timedelta(minutes=5)
            k += 1
    f = close / out[-1]["close"]
    for b in out:
        for kk in ("open", "high", "low", "close"):
            b[kk] = round(b[kk] * f, 2)
    return out


def bars5(sym, force=False):
    """Regular-session 5-minute bars for about the last 12 days (cached 60 s)."""
    hit = _i_cache.get(sym)
    if hit and not force and time.time() - hit[0] < 60:
        return hit[1]
    if S.DEMO:
        b = S.demo_daily(sym)
        out = demo_intraday(sym, b[-1]["close"])
    else:
        end = datetime.now(timezone.utc)
        r = S.client.get_price_history_every_five_minutes(S.SYMBOL_MAP.get(sym, sym), start_datetime=end - timedelta(days=12),
                                                          end_datetime=end, need_extended_hours_data=False)
        r.raise_for_status()
        cs = S.cdl.clean_candles((r.json() or {}).get("candles") or [])
        out = [{"time": int(c["datetime"] // 1000), "open": c["open"], "high": c["high"], "low": c["low"], "close": c["close"],
                "volume": c.get("volume") or 0} for c in cs if c.get("close")]
    _i_cache[sym] = (time.time(), out)
    return out


def intraday_for(sym, avg_vol):
    try:
        return stk.intraday(bars5(sym), S.cdl.ET, now_ts(), avg_vol)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "why": "5-minute bars unavailable: " + friendly(e)[:80]}


def chain_for(sym, close=None):
    if S.DEMO:
        c = close or S.demo_daily(sym)[-1]["close"]
        return S.demo_chain(sym, c, 0.22 + (sum(map(ord, sym)) % 30) / 100)
    return S.fetch_chain(sym, 75, S.strike_count_for(sym, 60))


def market_now(today, over):
    """The options desk's market verdict when it is fresh (read only), otherwise the same calculation here."""
    d = S.DESK.get("result") or {}
    if d.get("market") and S.DESK.get("last") and time.time() - S.DESK["last"] < 15 * 60:
        return d["market"], d.get("dataStatus"), "desk"
    idx = {s: daily(s, today, over) for s in ("SPY", "QQQ", "IWM", "SPX")}
    vix = daily("VIX", today, over)
    sectors = {s: b for s in S.dsk.SECTOR_ETFS for b in [daily(s, today, over)] if b}
    rsp = daily("RSP", today, over)
    spy_gex, ds = None, None
    try:
        spy_gex = S.cached_build("SPY", 7, tf=None, subscribe=False)
        ds = spy_gex.get("dataStatus")
    except Exception as e:  # noqa: BLE001
        print("[stocks] SPY GEX:", friendly(e)[:80])
    m = S.dsk.market_snapshot(idx, vix, sectors, rsp, spy_gex, S._desk_futures())
    return m, ds, "stocks"


def schwab_equities():
    """Your Schwab stock positions (read only): [{symbol, qty, avg, mark, openPL, ...}], error text."""
    try:
        data, err = S.positions_data()
    except Exception as e:  # noqa: BLE001
        return [], friendly(e)
    rows = [r for r in ((data or {}).get("positions") or []) if r.get("type") in ("EQUITY", "ETF", "COLLECTIVE_INVESTMENT")]
    return rows, err


def universe_symbols(st=None):
    st = st or settings()
    _, base = S.opp_watchlist()
    syms = ["SPY", "QQQ", "IWM"] + list(base) + watch().symbols() + opps.parse_symbols(st.get("extra") or "")
    if S.DEMO:
        syms += ("AAPL MSFT NVDA AMZN META GOOGL AVGO TSLA AMD NFLX CRM ADBE QCOM TXN MU AMAT PLTR JPM BAC GS COP XOM "
                 "LLY UNH COST WMT HD DE GE UPS FDX NOW V MA AXP").split()
    if st.get("sp500"):
        syms += list(sp500())
    out = []
    for s in syms:
        s = s.upper().lstrip("$")
        if s and s not in INDEXES and not s.startswith("/") and s not in out:
            out.append(s)
    return out[:MAX_SYMBOLS]


# ----------------------------------------------------------------------------- the scan
def run():
    if not _lock.acquire(blocking=False):
        return
    S._scan_ctx.on = True         # count toward the server's shared Schwab request budget (waits when needed)
    try:
        STK["state"], STK["error"] = "running", None
        st = settings()
        rule = st.get("exitRule", "single")
        today, over = S._desk_day()
        in_sess = S.in_session()
        ts = now_ts()
        STK["progress"] = "market verdict"
        market, ds, msrc = market_now(today, over)
        syms = universe_symbols(st)
        STK["progress"] = f"quotes for {len(syms)} stocks"
        q = quotes(syms)
        sectors = sp500()
        wl = set(watch().symbols())
        universe = {}
        for k, sym in enumerate(syms):
            STK["progress"] = f"daily bars {k + 1}/{len(syms)}: {sym}"
            bars = daily(sym, today, over)
            if not bars:
                universe[sym] = {"bars": [], "quote": q.get(sym)}
                continue
            key = (sym, bars[-1]["time"], len(bars), rule)
            hit = _x_cache.get(sym)
            if not hit or hit[0] != key:
                x = stk.extended(bars)
                hit = (key, x, stk.backtest(bars, x=x, sym=sym, rule=rule))
                _x_cache[sym] = hit
            universe[sym] = {"bars": bars, "x": hit[1], "bt": hit[2], "quote": q.get(sym), "sector": sectors.get(sym),
                             "minutesSinceOpen": minutes_since_open()}
        # technicals need SPY: cache them by the same key
        spy = (universe.get("SPY") or {}).get("bars")
        for sym, u in universe.items():
            if u.get("x") is not None:
                tk = ("tech", sym, u["bars"][-1]["time"], len(u["bars"]), spy[-1]["time"] if spy else None)
                t = _x_cache.get(tk)
                if t is None:
                    t = stk.technicals(u["bars"], u["x"], spy)
                    _x_cache[tk] = t
                u["tech"] = t
        expected_last = stk.bar_date(spy[-1]) if spy else None
        # what you actually hold: positions you track here + your Schwab shares. Paper picks are a record of the
        # desk's calls, not holdings, so they never block or size a new pick.
        held_rows = [r for r in book().read() if not r.get("result") and r["kind"] == "manual"]
        held = {r["symbol"] for r in held_rows}
        eq, _ = ([], None) if S.DEMO else schwab_equities()
        held |= {r.get("symbol") for r in eq}
        # intraday analytics for the watchlist and anything already a candidate (Schwab request budget)
        if in_sess or S.DEMO:
            want = [s for s in syms if s in wl][:INTRADAY_MAX]
            for k, sym in enumerate(want):
                STK["progress"] = f"5-minute bars {k + 1}/{len(want)}: {sym}"
                u = universe.get(sym) or {}
                if u.get("tech"):
                    u["intraday"] = intraday_for(sym, u["tech"]["volume"]["avg20"])
        risk = {k: st[k] for k in ("account", "riskPct", "maxHeatPct", "maxPositions", "maxPositionPct", "allowShorts")}
        if not risk.get("account") and not S.DEMO:
            try:
                data, _err = S.positions_data()
                nl = sum(a.get("netLiq") or 0 for a in (data or {}).get("accounts", [])) if data else 0
                if nl:
                    risk["account"] = round(nl, 2)
                    risk["accountFrom"] = "Schwab net liquidation value"
            except Exception:  # noqa: BLE001
                pass
        positions = [{"underlying": r["symbol"], "direction": 1 if r["side"] == "long" else -1,
                      "risk": abs(r["price"] - r["stop"]) * (r.get("shares") or 0)} for r in held_rows]
        positions += [{"underlying": r["symbol"], "direction": 1 if (r.get("qty") or 0) > 0 else -1, "risk": 0.0}
                      for r in eq if r.get("symbol") not in held]
        STK["progress"] = "evaluating setups"
        res = stk.evaluate(universe, market, risk, stk.load_prior(backtest_file(), rule), in_session=in_sess, now_ts=ts,
                           today=today.isoformat(), expected_last=expected_last,
                           chain_fn=lambda s: chain_for(s, (universe.get(s) or {}).get("bars", [{}])[-1].get("close")),
                           positions=positions, demo=S.DEMO, held=held, rule=rule)
        # never recommend on stale or delayed market data, or after a failed 9:45 data check (same rules as the desk)
        blocked = None
        if ds and ds.get("state") in ("stale", "delayed"):
            blocked = f"Market data is {ds['state'].upper()}: no stock recommendations until it is live."
        dc = S.DATACHECK.get("result")
        if not blocked and dc and S.DATACHECK.get("day") == today.isoformat() and dc.get("level") == "bad":
            blocked = f"The {dc.get('time', '')[-5:]} live-data check found problems ({dc.get('summary')}): no new picks until it passes."
        if blocked and res["picks"]:
            for p in res["picks"]:
                res["rejected"].append({"symbol": p["symbol"], "setup": p["setup"], "side": p["side"], "reason": blocked, "stage": "data"})
            res["picks"], res["oversize"] = [], []
            res["noTrade"] = blocked
        res["blocked"] = blocked
        for p in res["picks"] + res["oversize"]:
            p["sector"] = sectors.get(p["symbol"])
        # intraday analytics for the picks too
        if in_sess or S.DEMO:
            for p in res["picks"]:
                if p["symbol"] not in wl:
                    t = (universe.get(p["symbol"]) or {}).get("tech") or {}
                    i = intraday_for(p["symbol"], (t.get("volume") or {}).get("avg20"))
                    if i.get("ok"):
                        p["intraday"] = {k: i.get(k) for k in ("vwap", "aboveVwap", "rvol", "rvolSource", "orHigh", "orLow")}
        sector_rank = {r["symbol"]: n + 1 for n, r in enumerate(market.get("sectors") or [])}
        for r in res["rows"]:
            etf = GICS_ETF.get(r.get("sector") or "")
            if etf:
                r["sectorEtf"], r["sectorRank"] = etf, sector_rank.get(etf)
        res.update({"market": market, "marketFrom": msrc, "dataStatus": ds, "universe": len(universe), "inSession": in_sess,
                    "asOf": datetime.now().strftime("%H:%M:%S"), "asOfTs": time.time(), "signalDay": expected_last,
                    "exitRule": rule, "exitRuleText": stk.EXIT_RULES[rule], "watchlist": sorted(wl)})
        if not S.DEMO and not in_sess:
            res["sessionNote"] = ("Market closed: setups use the last completed session. A pick shown now is filled at the next "
                                  "open only if the stock opens inside the entry zone.")
        bk = book()
        day = today.isoformat()
        if not blocked:
            bk.log_picks(res["picks"], day, int(time.time()))
            if in_sess and not S.DEMO:
                bk.log_intraday([d for d in res["developing"] if d.get("intraday")], day, int(time.time()))
        try:
            bk.resolve(lambda s: (universe.get(s) or {}).get("bars") or daily(s, today, over) or [], intraday_day_bars)
        except Exception as e:  # noqa: BLE001
            print("[stocks] paper resolve:", e)
        STK["result"] = res
        STK["last"] = time.time()
    except Exception as e:  # noqa: BLE001
        STK["error"] = friendly(e)
        print("[stocks] failed:", type(e).__name__, e)
    finally:
        S._scan_ctx.on = False
        STK["state"], STK["progress"] = "idle", ""
        _lock.release()


def intraday_day_bars(sym, day):
    """That session's 5-minute bars (for scoring intraday paper trades), only once the session is over."""
    bars = bars5(sym)
    out = [b for b in bars if stk._et_minutes(b["time"], S.cdl.ET)[0] == day and 0 <= stk._et_minutes(b["time"], S.cdl.ET)[1] < 390]
    if day == S.today_et() and not S.session_over_today():
        return None
    return out or None


def start(force=False):
    if STK["state"] != "running":
        threading.Thread(target=run, daemon=True).start()


def stale_age():
    return REFRESH_SESSION if S.in_session() else REFRESH_CLOSED


def position_states():
    """Open positions in the stock book with live prices, plus your Schwab stock positions (read only)."""
    today, over = S._desk_day()
    rows = [r for r in book().read() if not r.get("result")]
    syms = sorted({r["symbol"] for r in rows})
    q = quotes(syms) if syms else {}
    states = []
    for r in rows:
        bars = daily(r["symbol"], today, over) or []
        after = [b for b in bars if stk.bar_date(b) > r["day"]] if r["kind"] != "intraday" else []
        px = (q.get(r["symbol"]) or {}).get("price")
        s = stk.position_state(r, after, px)
        qs = stk.quote_state(q.get(r["symbol"]), S.in_session(), now_ts(), S.DEMO)
        s["data"] = qs["state"]
        if qs["state"] in ("stale", "delayed", "missing") and S.in_session():
            s["todo"] = f"Price data is {qs['state']}: check the price in thinkorswim. " + s["todo"]
        states.append(s)
    order = {"stop": 0, "time": 1, "near stop": 2, "t3": 3, "t2": 4, "t1": 5, "holding": 6, "not filled": 7, "no quote": 8, "closed": 9}
    states.sort(key=lambda s: (order.get(s["status"], 9), s["symbol"]))
    eq, err = schwab_equities()
    tracked = {r["symbol"] for r in rows if r["kind"] in ("pick", "manual")}
    real = [{"symbol": r.get("symbol"), "qty": r.get("qty"), "avg": r.get("avg"), "mark": r.get("mark"), "openPL": r.get("openPL"),
             "dayPL": r.get("dayPL"), "value": r.get("value"), "tracked": r.get("symbol") in tracked} for r in eq]
    return {"positions": states, "schwab": real, "schwabError": err, "updated": datetime.now().strftime("%H:%M:%S"), "demo": S.DEMO}


def alert_tick():
    st = position_states()["positions"]
    res = STK.get("result") or {}
    w = watch().read()
    syms = sorted({p["symbol"] for p in res.get("picks") or []} | {x["symbol"] for x in w})
    q = quotes(syms) if syms else {}
    rows = {r["symbol"]: r for r in res.get("rows") or []}
    return stk.stock_alerts(alerts(), S.today_et(), res.get("picks") or [], st, q, w, rows)


class StockJobs(threading.Thread):
    """In market hours: rescan every minute while the Stocks page was opened in the last 15 minutes, or when you
    have a stock watchlist or open stock positions (so alerts keep working with the page closed); alerts each minute."""

    def __init__(self):
        super().__init__(daemon=True)
        self.last_alert = 0.0

    def run(self):
        time.sleep(30)
        while True:
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                print("[stocks jobs]", type(e).__name__, e)
            time.sleep(20)

    def tick(self):
        if S.DEMO or not S.in_session():
            return
        busy = time.time() - STK["viewed"] < 15 * 60 or watch().read() or any(not r.get("result") for r in book().read())
        if busy and (STK["last"] is None or time.time() - STK["last"] >= REFRESH_SESSION):
            run()
        if time.time() - self.last_alert >= 60:
            self.last_alert = time.time()
            alert_tick()


def ensure_jobs():
    if _jobs["started"] or S.app.testing:
        return
    _jobs["started"] = True
    StockJobs().start()


# ----------------------------------------------------------------------------- routes
def install(server):
    global S
    S = server
    app = S.app

    @app.route("/api/stocks")
    def api_stocks():
        ensure_jobs()
        STK["viewed"] = time.time()
        if (STK["last"] is None or time.time() - STK["last"] > stale_age()) and STK["state"] != "running":
            start()
        return jsonify({"state": STK["state"], "progress": STK["progress"], "error": STK["error"], "result": STK["result"],
                        "settings": settings(), "demo": S.DEMO, "exitRules": stk.EXIT_RULES,
                        "age": None if STK["last"] is None else round(time.time() - STK["last"]),
                        "refreshSec": stale_age()})

    @app.route("/api/stocks/scan", methods=["POST"])
    def api_stocks_scan():
        start(force=True)
        return jsonify({"ok": True})

    @app.route("/api/stocks/settings", methods=["POST"])
    def api_stocks_settings():
        try:
            s = stk.save_settings(paths()["settings"], request.get_json(silent=True) or {}, settings())
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        _x_cache.clear()
        STK["last"] = None
        return jsonify(s)

    @app.route("/api/stocks/quotes")
    def api_stocks_quotes():
        syms = opps.parse_symbols(request.args.get("symbols", ""))[:150]
        q = quotes(syms)
        insess = S.in_session()
        out = {s: {**v, "data": stk.quote_state(v, insess, now_ts(), S.DEMO)} for s, v in q.items()}
        return jsonify({"quotes": out, "missing": [s for s in syms if s not in q], "inSession": insess,
                        "updated": datetime.now().strftime("%H:%M:%S")})

    @app.route("/api/stocks/detail")
    def api_stocks_detail():
        sym = (opps.parse_symbols(request.args.get("symbol", "")) or [""])[0]
        if not sym:
            return jsonify({"error": "symbol required"}), 400
        today, over = S._desk_day()
        try:
            bars = daily(sym, today, over)
        except Exception as e:  # noqa: BLE001
            return jsonify({"error": friendly(e)}), 502
        if not bars or len(bars) < stk.MIN_BARS:
            return jsonify({"error": f"{sym}: not enough daily history ({len(bars or [])} bars, needs {stk.MIN_BARS})."}), 404
        spy = daily("SPY", today, over)
        x = stk.extended(bars)
        tech = stk.technicals(bars, x, spy)
        q = quotes([sym]).get(sym)
        qs = stk.quote_state(q, S.in_session(), now_ts(), S.DEMO)
        intr = intraday_for(sym, tech["volume"]["avg20"]) if (S.in_session() or S.DEMO or request.args.get("intraday")) else \
            {"ok": False, "why": "market closed: intraday analytics run in the session"}
        unusual = None
        try:
            if sym not in ("SPY", "QQQ", "IWM"):
                unusual = stk.unusual_options(opps.chain_rows(chain_for(sym, bars[-1]["close"]),
                                                              S.DEMO_NOW if S.DEMO else None))
        except Exception as e:  # noqa: BLE001
            unusual = {"error": friendly(e)[:100]}
        row = next((r for r in ((STK.get("result") or {}).get("rows") or []) if r["symbol"] == sym), None)
        pick = next((p for p in ((STK.get("result") or {}).get("picks") or []) if p["symbol"] == sym), None)
        I = x.I
        n0 = max(0, len(bars) - 260)
        series = lambda arr: [{"time": bars[k]["time"], "value": round(float(arr[k]), 4)} for k in range(n0, len(bars)) if arr[k] == arr[k]]  # noqa: E731
        chart = {"bars": [{k: b[k] for k in ("time", "open", "high", "low", "close", "volume")} for b in bars[n0:]],
                 "sma20": series(I.sma20), "sma50": series(I.sma50), "sma200": series(I.sma200)}
        intr_out = dict(intr)
        if intr.get("ok"):
            today_bars = [b for b in bars5(sym) if stk._et_minutes(b["time"], S.cdl.ET)[0] == intr["day"]]
            intr_out["bars"] = today_bars
        else:
            intr_out.pop("vwapSeries", None)
        return jsonify({"symbol": sym, "tech": tech, "quote": q, "data": qs, "intraday": intr_out, "unusualOptions": unusual,
                        "chart": chart, "row": row, "pick": pick, "sector": sp500().get(sym), "demo": S.DEMO,
                        "updated": datetime.now().strftime("%H:%M:%S")})

    @app.route("/api/stocks/watchlist", methods=["GET", "POST"])
    def api_stocks_watchlist():
        w = watch()
        if request.method == "POST":
            try:
                w.update(request.get_json(silent=True) or {})
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
            STK["last"] = None if STK["state"] != "running" else STK["last"]
        rows = w.read()
        syms = [r["symbol"] for r in rows]
        q = quotes(syms) if syms else {}
        res = STK.get("result") or {}
        by = {r["symbol"]: r for r in res.get("rows") or []}
        picks = {p["symbol"]: p for p in res.get("picks") or []}
        insess = S.in_session()
        out = []
        for r in rows:
            s = r["symbol"]
            qq = q.get(s)
            row = by.get(s) or {}
            p = picks.get(s)
            px = (qq or {}).get("price")
            out.append({"symbol": s, "alerts": r.get("alerts", []), "quote": qq,
                        "data": stk.quote_state(qq, insess, now_ts(), S.DEMO),
                        "bias": row.get("bias"), "rank": row.get("rank"),
                        "setups": [{k: v for k, v in x.items() if k in ("setup", "side", "status", "blockedWhy", "developingWhy", "forming", "intraday")}
                                   for x in row.get("setups", [])],
                        "rvol": (row.get("intraday") or {}).get("rvol") or row.get("liveRvol") or ((row.get("tech") or {}).get("volume") or {}).get("rvol"),
                        "vwap": (row.get("intraday") or {}).get("vwap"), "trend": ((row.get("tech") or {}).get("trend") or {}).get("label"),
                        "rsi": (row.get("tech") or {}).get("rsi14"), "institutional": (((row.get("tech") or {}).get("institutional")) or {}).get("label"),
                        "pick": {"action": p["action"], "entryZone": p["entryZone"], "stop": p["stop"], "t2": p["t2"],
                                 "toEntry": round(px / ((p["entryZone"][0] + p["entryZone"][1]) / 2) - 1, 4) if px else None,
                                 "toStop": round(px / p["stop"] - 1, 4) if px else None} if p else None})
        return jsonify({"rows": out, "inSession": insess, "updated": datetime.now().strftime("%H:%M:%S"), "demo": S.DEMO})

    @app.route("/api/stocks/positions", methods=["GET", "POST"])
    def api_stocks_positions():
        if request.method == "POST":
            try:
                book().add_manual(request.get_json(silent=True) or {}, S.today_et() if not S.DEMO else "2026-11-25")
            except ValueError as e:
                return jsonify({"error": str(e)}), 400
        return jsonify(position_states())

    @app.route("/api/stocks/positions/close", methods=["POST"])
    def api_stocks_close():
        b = request.get_json(silent=True) or {}
        try:
            book().close_manual(str(b.get("id") or ""), b.get("price"), S.today_et() if not S.DEMO else "2026-11-25")
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify(position_states())

    @app.route("/api/stocks/positions/delete", methods=["POST"])
    def api_stocks_delete():
        b = request.get_json(silent=True) or {}
        if not book().delete(str(b.get("id") or "")):
            return jsonify({"error": "only positions you added can be deleted"}), 400
        return jsonify(position_states())

    @app.route("/api/stocks/record")
    def api_stocks_record():
        rows = book().read()
        bt = stk.load_backtest(backtest_file())
        res = STK.get("result") or {}
        return jsonify({"paper": stk.analytics(rows), "backtest": {k: bt.get(k) for k in ("generated", "split", "symbols", "costs", "notes",
                                                                                           "single", "thirds", "exitRuleChoice", "allBySetup", "exitRule")} if bt else None,
                        "evidence": res.get("evidence"), "exitRule": settings().get("exitRule"), "rules": stk.ev.RULES_TEXT,
                        "closed": [r for r in rows if r.get("result")][-200:][::-1]})

    @app.route("/api/stocks/alerts")
    def api_stocks_alerts():
        try:
            since = float(request.args.get("since", 0))
        except ValueError:
            return jsonify({"error": "bad since"}), 400
        return jsonify({"alerts": alerts().since(since), "now": time.time()})

    @app.route("/api/stocks/book.csv")
    def api_stocks_book_csv():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["day", "kind", "symbol", "side", "setup", "confidence", "entry", "stop", "t1", "t2", "t3", "shares",
                    "exitRule", "R_after_costs", "pnl", "exitDay", "exits", "note"])
        for r in book().read():
            res = r.get("result") or {}
            w.writerow([r["day"], r["kind"], r["symbol"], r["side"], r.get("setup"), r.get("confidence"), r.get("price"), r["stop"],
                        r["t1"], r["t2"], r["t3"], r.get("shares"), r.get("rule"), res.get("Rnet"), res.get("pnl"), res.get("exitDay"),
                        "; ".join(f"{x.get('how')} {x.get('price')}" for x in res.get("exits", [])) or res.get("why", ""), r.get("note", "")])
        return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=stock_trades.csv"})
