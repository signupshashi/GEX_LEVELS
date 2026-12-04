"""Dealer positioning desk: server wiring (routes, Schwab data, the 5-minute intraday recorder). The model is in
positioning.py.

Installed by one line at the end of server.py:  positioning_api.install(sys.modules[__name__])
It only READS the options side (the server's Schwab client and chain cache, the flow-adjusted dealer book, the live
option-flow stream). The one thing it changes there: the option-flow stream also covers the symbol open on the
Dealer page (server.set_flow_contracts keeps the 2 most recently requested symbols). Everything it writes lives in
history/positioning/:
    <SYMBOL>_<date>_<days>d.jsonl   one snapshot every 5 minutes in market hours (intraday changes)
Nothing here can place, change or cancel an order.
"""
from __future__ import annotations

import csv
import io
import json
import threading
import time
from datetime import date, datetime, timezone

from flask import Response, jsonify, request

import positioning as pos

S = None                      # the server module
_lock = threading.Lock()
_cache: dict = {}             # (symbol, days, range) -> (ts, result)
_last_good: dict = {}
_viewed: dict = {}            # (symbol, days) -> last time the page asked
_adv: dict = {}               # symbol -> (day, shares)
_demo_series: dict = {}
JOB = {"started": False, "last": {}, "errors": {}, "runs": 0}
CACHE_S = 10
REC_EVERY = 300               # seconds between intraday snapshots
VIEW_KEEP = 2 * 3600          # a window viewed in the last 2 hours keeps being recorded
DEFAULT_SYMBOLS = ["SPY", "QQQ"]
WINDOWS = (1, 7, 30, 60)
RANGE = 0.06


def cfg():
    try:
        return S.app_cfg() or {}
    except Exception:  # noqa: BLE001
        return {}


def participation():
    try:
        return min(1.0, max(0.0, float(cfg().get("dealer_participation", 1.0))))
    except (TypeError, ValueError):
        return 1.0


def record_symbols():
    v = cfg().get("dealer_symbols", DEFAULT_SYMBOLS)
    if not isinstance(v, list):
        return list(DEFAULT_SYMBOLS)
    return [str(x).upper().strip() for x in v if str(x).strip()][:6]


def safe(sym):
    return "".join(ch if ch.isalnum() else "_" for ch in sym)


def rec_path(sym, day, days):
    return S.HIST_DIR / "positioning" / f"{safe(sym)}_{day}_{int(days)}d.jsonl"


def read_series(sym, day, days):
    p = rec_path(sym, day, days)
    out = []
    try:
        for ln in p.read_text().splitlines():
            try:
                x = json.loads(ln)
                if isinstance(x, dict) and x.get("t"):
                    out.append(x)
            except ValueError:
                continue            # a half-written line after a crash: skip it
    except OSError:
        pass
    return out


def append_snapshot(sym, day, days, rec):
    p = rec_path(sym, day, days)
    p.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")


def et_today():
    return S.et_now().date()


def adv_for(symbol, is_index):
    """20-day average daily share volume of the underlying (completed sessions), or None."""
    if is_index:
        return None
    today, over = S._desk_day()
    hit = _adv.get(symbol)
    if hit and hit[0] == today.isoformat():
        return hit[1]
    if hit and hit[0] == "failed" and time.time() - hit[1] < 600:
        return None                   # failed in the last 10 minutes: don't hammer Schwab on every refresh
    bars = S._desk_bars("QQQ" if S.DEMO else symbol, today, over) or []
    vols = [float(b.get("volume") or 0) for b in bars[-20:] if float(b.get("volume") or 0) > 0]
    v = sum(vols) / len(vols) if len(vols) >= 5 else None
    # remembered for the day; a failed lookup is retried after 10 minutes, not remembered all day
    _adv[symbol] = (today.isoformat(), v) if v is not None else ("failed", time.time())
    return v


def hours_to_close():
    if S.DEMO:
        return 0.25
    try:
        h = (S.charm_horizon() - datetime.now(timezone.utc)).total_seconds() / 3600
        return max(0.0, h)
    except Exception:  # noqa: BLE001
        return 0.0


def flow_inputs():
    st = S.streamer
    if st is None or not hasattr(st, "flow"):
        return None, {"status": "off", "why": "Live streaming is off (\"streaming\": false in config.json), so no trades "
                                              "are classified: flow-based estimates are unavailable."}
    detail = st.flow.detail_by_contract()
    info = {"status": st.status, "msg": st.message, "since": getattr(st.flow, "started", None),
            "watched": len(getattr(st, "opt_wanted", ()) or ())}
    if not detail:
        info["why"] = ("No option trades classified yet today" + ("" if st.status == "live" else f" (stream: {st.message or st.status})")
                       + ". Flow starts once the stream is live and contracts trade.")
        return None, info
    if st.status != "live":
        info["why"] = f"Stream is not live ({st.message or st.status}); showing flow classified before it stopped."
    return detail, info


def demo_chain():
    import trade as trd
    return trd.demo_prices(json.loads(S.DEMO_PATH.read_text()), S.DEMO_NOW)


def demo_series(days):
    """--demo: replay the demo day's 5-minute bars through the model (standard book) every 10 minutes."""
    if days in _demo_series:
        return _demo_series[days]
    import candles as cdl
    base = demo_chain()
    book = S.demo_dealer(base)
    bars, _ = cdl.demo("5m", base["underlyingPrice"])
    end = S.DEMO_NOW.timestamp()
    day = [b for b in bars if cdl._et(b["time"] * 1000).date().isoformat() == "2026-11-25" and b["time"] <= end]
    out = []
    for b in day[::2]:
        ch = dict(base)
        ch["underlyingPrice"] = b["close"]
        t = datetime.fromtimestamp(b["time"], timezone.utc)
        try:
            r = pos.analyze(ch, max_days=days, range_pct=RANGE, now=t, today=date(2026, 11, 25), book=book,
                            book_info={"days": 12, "day": "2026-11-25", "demo": True},
                            hours_to_close=max(0.0, (datetime(2026, 11, 25, 21, 0, tzinfo=timezone.utc) - t).total_seconds() / 3600),
                            data_status={"state": "demo"})
        except ValueError:
            continue
        out.append({"t": b["time"], **pos.snapshot(r)})
    _demo_series[days] = out
    return out


def run(symbol, days, rng, subscribe=True):
    """One full analysis. Partial failures (dealer book, flow, OI change, volume history) are reported in the result
    and lower the confidence score; only an unusable chain raises."""
    notes = []
    is_index = symbol in S.SYMBOL_MAP
    if S.DEMO:
        chain = demo_chain()
        now, today = S.DEMO_NOW, date(2026, 11, 25)
        book, book_info = S.demo_dealer(chain), {"days": 12, "day": "2026-11-25", "demo": True}
        flow, finfo = flow_inputs()
        oic = S.demo_oichange()
        series = demo_series(days)
        ds = S.data_status(chain)
        symbol_label = "QQQ (DEMO 11/25)"
    else:
        now, today = datetime.now(timezone.utc), et_today()
        chain = S.fetch_chain(symbol, days, S.strike_count_for(symbol, 80))
        if subscribe:
            try:
                S.set_flow_contracts(symbol, chain)
            except Exception as e:  # noqa: BLE001
                notes.append(f"Couldn't point the flow stream at {symbol}: {e}"[:160])
        book, book_info = None, {}
        try:
            p_, st_, _ = S.dealer_inputs(symbol)
            if st_.get("days", 0) > 0 and p_:
                book, book_info = p_, {"days": st_.get("days", 0), "day": st_.get("day")}
            elif st_.get("day"):
                book_info = {"days": 0, "day": st_.get("day")}
        except Exception as e:  # noqa: BLE001
            notes.append("Flow-adjusted dealer book unavailable (" + S.friendly_error(e)[:120] + "): standard assumption used.")
        flow, finfo = flow_inputs()
        oic = None
        try:
            spot = float(chain.get("underlyingPrice") or 0) or None
            o = S.DEALERS.oi_change(symbol, spot, range_pct=max(rng, 0.05))
            if o.get("to") and o.get("rows"):
                oic = o
        except Exception as e:  # noqa: BLE001
            notes.append("Open-interest change unavailable: " + S.friendly_error(e)[:120])
        series = read_series(symbol, today.isoformat(), days)
        ds = S.data_status(chain)
        symbol_label = symbol
    adv = None
    try:
        adv = adv_for(symbol, is_index)
        if adv is None and not is_index:
            notes.append("Average daily volume unavailable (no daily price history from Schwab): hedging is shown in $ "
                         "only, without the % of volume.")
    except Exception as e:  # noqa: BLE001
        notes.append("Average daily volume unavailable (hedging shown in $ only): " + S.friendly_error(e)[:100])
    r = pos.analyze(chain, max_days=days, range_pct=rng, now=now, today=today, book=book, book_info=book_info,
                    flow=flow, flow_info=finfo, oi_change=oic, adv_shares=adv, hours_to_close=hours_to_close(),
                    participation=participation(), data_status=ds, intraday=series, is_index=is_index)
    r["notes"] = notes + r["notes"]
    r["symbol"] = symbol_label
    r["dataStatus"] = ds
    r["demo"] = bool(S.DEMO)
    r["updated"] = datetime.now().strftime("%H:%M:%S")
    return r


def maybe_record(symbol, days, r, force=False):
    """Append a snapshot if the market is open and the last one is 5+ minutes old. Never from stale/delayed data."""
    if S.DEMO or not S.in_session():
        return False
    if (r.get("dataStatus") or {}).get("state") not in ("live",):
        return False
    day = et_today().isoformat()
    key = (symbol, days, day)
    last = JOB["last"].get(key)
    if last is None:
        ser = read_series(symbol, day, days)
        last = ser[-1]["t"] if ser else 0
    if not force and time.time() - last < REC_EVERY - 5:
        return False
    append_snapshot(symbol, day, days, {"t": int(time.time()), **pos.snapshot(r)})
    JOB["last"][key] = time.time()
    return True


def recorder_tick():
    """One pass of the background recorder (also called by the tests)."""
    if S.DEMO or not S.in_session():
        return 0
    now = time.time()
    want = {(s, 30) for s in record_symbols()}
    want |= {k for k, t in list(_viewed.items()) if now - t < VIEW_KEEP}
    day = et_today().isoformat()
    n = 0
    for sym, days in sorted(want):
        last = JOB["last"].get((sym, days, day), 0)
        if now - last < REC_EVERY - 5:
            continue
        S._scan_ctx.on = True            # background: waits its turn in the Schwab request budget
        try:
            r = run(sym, days, RANGE, subscribe=False)
            if maybe_record(sym, days, r):
                n += 1
            JOB["errors"].pop(sym, None)
        except Exception as e:  # noqa: BLE001 - next pass retries
            JOB["errors"][sym] = {"at": datetime.now().strftime("%H:%M:%S"), "error": S.friendly_error(e)[:200]}
        finally:
            S._scan_ctx.on = False
    JOB["runs"] += 1
    return n


class DealerJobs(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)

    def run(self):
        while True:
            try:
                recorder_tick()
            except Exception as e:  # noqa: BLE001
                print("[dealer] recorder:", e)
            time.sleep(30)


def ensure_jobs():
    if JOB["started"] or S.DEMO or S.client is None:
        return
    JOB["started"] = True
    if cfg().get("dealer_record", True):
        DealerJobs().start()


def parse_args(args):
    symbol = (args.get("symbol") or "SPY").upper().strip()
    if not symbol or len(symbol) > 12 or not all(ch.isalnum() or ch in "./$" for ch in symbol):
        raise ValueError("symbol: letters, digits and . / only")
    symbol = symbol.replace("$", "")
    try:
        days = int(args.get("days", 30))
        rng = float(args.get("range", RANGE * 100)) / 100
    except (TypeError, ValueError):
        raise ValueError("days must be a whole number and range a number (percent)")
    if not (1 <= days <= 120 and 0.01 <= rng <= 0.2):
        raise ValueError("days 1-120, range 1-20 (%)")
    return symbol, days, rng


def get(symbol, days, rng, fresh=False):
    key = (symbol, days, round(rng, 4))
    with _lock:
        hit = _cache.get(key)
        if hit and not fresh and time.time() - hit[0] < CACHE_S:
            return hit[1], None
    if fresh and not S.DEMO:
        for k in [k for k in list(S._chain_cache) if k[0] == symbol]:
            S._chain_cache.pop(k, None)
    try:
        r = run(symbol, days, rng)
    except Exception as e:  # noqa: BLE001
        msg = S.friendly_error(e)
        with _lock:
            good = _last_good.get(key)
        if good and time.time() - good[0] <= S.STALE_MAX_SECONDS:
            out = dict(good[1])
            out["stale"] = f"{msg} Showing the analysis from {out.get('updated')}."
            out["dataStatus"] = {**(out.get("dataStatus") or {}), "state": "stale", "reason": msg[:200]}
            return out, None
        return None, msg
    with _lock:
        _cache[key] = (time.time(), r)
        _last_good[key] = (time.time(), r)
    if abs(rng - RANGE) < 1e-9:
        _viewed[(symbol, days)] = time.time()
        try:
            maybe_record(symbol, days, r)
        except OSError as e:
            r["notes"].append(f"Couldn't save the intraday snapshot: {e}"[:160])
    return r, None


def install(server):
    global S
    S = server
    app = S.app

    @app.route("/api/dealer")
    def api_dealer():
        ensure_jobs()
        try:
            symbol, days, rng = parse_args(request.args)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        r, err = get(symbol, days, rng, fresh=request.args.get("fresh") == "1")
        if err:
            return jsonify({"error": err}), 500
        return jsonify(r)

    @app.route("/api/dealer/intraday")
    def api_dealer_intraday():
        try:
            symbol, days, _ = parse_args(request.args)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        if S.DEMO:
            return jsonify({"symbol": "QQQ", "day": "2026-11-25", "days": days, "series": demo_series(days), "demo": True})
        day = request.args.get("day") or et_today().isoformat()
        try:
            date.fromisoformat(day)
        except ValueError:
            return jsonify({"error": "day must be YYYY-MM-DD"}), 400
        return jsonify({"symbol": symbol, "day": day, "days": days, "series": read_series(symbol, day, days)})

    @app.route("/api/dealer/strikes.csv")
    def api_dealer_csv():
        try:
            symbol, days, rng = parse_args(request.args)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        r, err = get(symbol, days, rng)
        if err:
            return jsonify({"error": err}), 500
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["# Estimated dealer positioning (MODEL, not actual holdings). DATA columns: strike, *OI, *Vol. "
                    "MODEL columns: dealer gex/dex/vex/charm ($M), customer net flow (classified contracts)."])
        w.writerow([f"# {r['symbol']} spot {r['spot']} as of {r['asOf']} window {r['windowDays']}d, confidence "
                    f"{r['confidence']['score']}/100, {r['version']}"])
        cols = ["strike", "callOI", "putOI", "callVol", "putVol", "gexCall", "gexPut", "gex", "dex", "vex", "charm",
                "custNetCall", "custNetPut"]
        w.writerow(cols)
        for row in r["byStrike"]:
            w.writerow([row.get(c) for c in cols])
        fn = f"dealer_{safe(symbol)}_{r['today']}_{days}d.csv"
        return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={fn}"})

    @app.route("/api/dealer/status")
    def api_dealer_status():
        return jsonify({"recording": JOB["started"], "symbols": record_symbols(), "everySec": REC_EVERY,
                        "participation": participation(),
                        "last": {f"{k[0]} {k[1]}d {k[2]}": datetime.fromtimestamp(v).strftime("%H:%M:%S")
                                 for k, v in JOB["last"].items()},
                        "errors": JOB["errors"], "demo": bool(S.DEMO)})
