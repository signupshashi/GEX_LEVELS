"""Edge tracker: which setups have actually made money, measured on your own symbols.

Two sources of signals, scored the same way:
  * replay  - each finished day, the morning's saved levels are replayed bar by bar with the same
              setup rules the live plan uses (only bars after the levels were saved, so nothing from
              later in the day leaks in)
  * live    - setups the plan showed you, saved with the real option quotes at that moment, so the
              option structures (long option, debit spread, credit spread) can be scored in dollars

Outcome rule (same as the live setup tracker): target or stop, whichever a 5-minute bar touches first
(a bar touching both counts as stopped); otherwise the trade is closed at the close of the 18th bar
(90 minutes) or at the last bar of the session.

R = result in units of risk (entry to stop). Expectancy = average R per signal.
Option results use the real bid/ask at the signal: bought legs at the ask, sold legs at the bid, and the
same half-spread again when closing. The exit value is estimated with Black-Scholes at the exit price and
time, keeping each contract's implied volatility from the signal. Commissions are not included.
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402

import json
import math
import re
import threading
import time
from datetime import datetime
from pathlib import Path

import evidence as ev
import plan as pl

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # noqa: BLE001
    ET = None

MIN_N = ev.MIN_N     # signals needed before a verdict (the shared standard: evidence.py)
MIN_N_OPT = 10      # option results needed before suggesting a structure
HOLD_BARS = pl.HOLD_SECONDS // 300
YEAR = 365 * 86400
VERSION = 1
TYPES = ["Bounce|long", "Rejection|short", "Breakout|long", "Breakdown|short",
         "Flip reclaim|long", "Flip loss|short", "Squeeze fired|long", "Squeeze fired|short"]
TYPE_NAMES = {"Bounce|long": "Bounce (long)", "Rejection|short": "Rejection (short)",
              "Breakout|long": "Breakout (long)", "Breakdown|short": "Breakdown (short)",
              "Flip reclaim|long": "Flip reclaim (long)", "Flip loss|short": "Flip loss (short)",
              "Squeeze fired|long": "Squeeze up (long)", "Squeeze fired|short": "Squeeze down (short)"}
STRUCT_NAMES = {"long": "Single option", "debit": "Debit spread", "credit": "Credit spread"}


def et_dt(ts):
    return datetime.fromtimestamp(ts, ET) if ET else datetime.fromtimestamp(ts)


# --------------------------------------------------------------------------- Black-Scholes (rates.RISK_FREE_RATE, like the rest of the app)
def ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(S, K, t, iv, call, r=RISK_FREE_RATE):
    if t <= 0 or not iv or iv <= 0 or S <= 0 or K <= 0:
        return max(0.0, S - K) if call else max(0.0, K - S)
    sd = iv * math.sqrt(t)
    d1 = (math.log(S / K) + r * t + 0.5 * sd * sd) / sd
    d2 = d1 - sd
    disc = K * math.exp(-r * t)
    return S * ncdf(d1) - disc * ncdf(d2) if call else disc * ncdf(-d2) - S * ncdf(-d1)


# --------------------------------------------------------------------------- volatility
def realized_vol(closes):
    """closes: daily closes, oldest first. Annualized close-to-close volatility and a blended forecast."""
    c = [x for x in closes if x and x > 0]
    rets = [math.log(b / a) for a, b in zip(c, c[1:])]

    def rv(n):
        if len(rets) < n:
            return None
        x = rets[-n:]
        return math.sqrt(252 * sum(v * v for v in x) / n)
    out = {"rv5": rv(5), "rv10": rv(10), "rv20": rv(20)}
    parts = [(w, out[k]) for w, k in ((0.4, "rv5"), (0.35, "rv10"), (0.25, "rv20")) if out[k] is not None]
    out["forecast"] = sum(w * v for w, v in parts) / sum(w for w, _ in parts) if parts else None
    out["days"] = len(rets)
    return out


def iv_of(r_or_ctx):
    """ATM implied volatility (decimal) of the first expiration at least ~1 day out, else the nearest."""
    term = r_or_ctx.get("term") or []
    for x in term:
        if x.get("iv") and (x.get("t") or 0) >= 0.9 / 365:
            return x["iv"]
    for x in term:
        if x.get("iv"):
            return x["iv"]
    a = r_or_ctx.get("atmIV")
    return a / 100 if a else None


def vol_state(iv, rv):
    f = (rv or {}).get("forecast")
    out = {"iv": round(iv, 4) if iv else None, "rv": round(f, 4) if f else None,
           "rv5": (rv or {}).get("rv5"), "rv20": (rv or {}).get("rv20"), "ratio": None, "state": None, "text": ""}
    if not iv or not f:
        out["text"] = "Not enough data to compare implied and realized volatility."
        return out
    ratio = iv / f
    out["ratio"] = round(ratio, 2)
    if ratio >= 1.25:
        out["state"], out["label"] = "rich", "Options rich"
        out["text"] = (f"Options price a bigger move than the stock has been making (IV {iv:.0%} vs ~{f:.0%} expected). "
                       "Buying single options needs a quick, large move; spreads keep the cost down.")
    elif ratio <= 0.85:
        out["state"], out["label"] = "cheap", "Options cheap"
        out["text"] = (f"Options price a smaller move than the stock has been making (IV {iv:.0%} vs ~{f:.0%} expected). "
                       "Buying options is favored; selling premium pays little for the risk.")
    else:
        out["state"], out["label"] = "fair", "Options fair"
        out["text"] = f"Options are priced about in line with recent moves (IV {iv:.0%} vs ~{f:.0%} expected)."
    for k in ("rv5", "rv20"):
        if out[k] is not None:
            out[k] = round(out[k], 4)
    return out


# --------------------------------------------------------------------------- outcomes
def outcome(sig, after, complete=True):
    """after: the session's regular 5-min bars that start after the signal bar, in order.
    Returns None while the result isn't known yet (session still running) or when no bar follows."""
    e, s, t = sig["entry"], sig["stop"], sig["target"]
    long_ = sig["side"] == "long"
    risk = abs(e - s)
    if risk <= 0:
        return None
    mfe = mae = 0.0
    window = after[:HOLD_BARS]
    for i, b in enumerate(window):
        fav = (b["high"] - e) if long_ else (e - b["low"])
        adv = (e - b["low"]) if long_ else (b["high"] - e)
        mfe, mae = max(mfe, fav / risk), max(mae, adv / risk)
        if (b["low"] <= s) if long_ else (b["high"] >= s):
            # a bar that opens beyond the stop fills at its open (a gap), not at the stop
            px = min(b["open"], s) if long_ else max(b["open"], s)
            R = ((px - e) if long_ else (e - px)) / risk
            return {"result": "stopped", "R": round(min(R, -1.0), 3), "exitPrice": px, "exitTime": b["time"] + 300,
                    "bars": i + 1, "mfe": round(mfe, 3), "mae": round(mae, 3)}
        if (b["high"] >= t) if long_ else (b["low"] <= t):
            return {"result": "target", "R": round(abs(t - e) / risk, 3), "exitPrice": t, "exitTime": b["time"] + 300,
                    "bars": i + 1, "mfe": round(mfe, 3), "mae": round(mae, 3)}
    if not window or (len(window) < HOLD_BARS and not complete):
        return None
    last = window[-1]
    R = ((last["close"] - e) if long_ else (e - last["close"])) / risk
    return {"result": "90 min" if len(window) >= HOLD_BARS else "session end", "R": round(R, 3),
            "exitPrice": last["close"], "exitTime": last["time"] + 300, "bars": len(window),
            "mfe": round(mfe, 3), "mae": round(mae, 3)}


def tod_bucket(mins_from_open, mins_to_close):
    if mins_from_open <= 60:
        return "First hour"
    if mins_to_close <= 120:
        return "Last 2 hours"
    return "Midday"


# --------------------------------------------------------------------------- replay
def legacy_ctx(levels):
    """Snapshots saved before the edge tracker only kept the main levels: rebuild what we can."""
    ctx = {"levels": [], "byStrike": [], "approx": True}
    em = {}
    for lv in levels or []:
        k, n, p = lv.get("kind"), lv.get("name", ""), lv.get("price")
        if p is None:
            continue
        if k == "wall":
            ctx["callWall" if n.startswith("Call") else "putWall"] = {"strike": p, "value": None}
        elif k == "flip":
            ctx["flip"] = p
        elif k == "gex":
            m = re.search(r"([+-]?\d+(?:\.\d+)?)M", n)
            net = float(m.group(1)) if m else 0.0
            ctx["levels"].append({"strike": p, "net": net})
            ctx["byStrike"].append({"strike": p, "net": net})
        elif k == "em":
            em["upper" if "high" in n else "lower"] = p
        elif k == "pd":
            ctx["pdh" if n == "PDH" else "pdl"] = p
    if "upper" in em and "lower" in em:
        ctx["emBands"] = {"daily": em}
    ctx["netGEX"] = sum(x["net"] for x in ctx["levels"])
    return ctx


def r_from(ctx, spot):
    r = {k: v for k, v in ctx.items() if k not in ("approx", "term", "atmIV")}
    r["spot"] = spot
    r.setdefault("netGEX", 0.0)
    r.setdefault("levels", [])
    return r


def make_signal(s, symbol, day, phase, tod, vstate, o, source, approx=False):
    key = f"{s['kind']}|{s['side']}"
    return {"id": f"{symbol}|{day}|{key}|{s['level']}|{s['time']}", "symbol": symbol, "date": day, "time": s["time"],
            "type": key, "kind": s["kind"], "side": s["side"], "level": s.get("level"), "stars": s.get("stars"),
            "regime": s.get("regime"), "phase": phase, "tod": tod, "vol": vstate,
            "entry": s["entry"], "stop": s["stop"], "target": s["target"], "rr": s["rr"],
            "source": source, "approx": approx, **(o or {})}


def replay_day(symbol, snap, hist, day_bars, day, rv=None):
    """hist: regular 5-min bars of the previous sessions (for ATR, volume, squeeze); day_bars: the day's bars."""
    if not day_bars:
        return []
    ctx = snap.get("ctx") or legacy_ctx(snap.get("levels"))
    approx = bool(ctx.get("approx"))
    vs = vol_state(iv_of(ctx), rv).get("state") if not approx else None
    t0 = snap.get("t", 0)
    open_ts, close_ts = day_bars[0]["time"], day_bars[-1]["time"] + 300
    allbars = list(hist) + list(day_bars)
    nh = len(hist)
    out, busy = [], {}
    for i, b in enumerate(day_bars[:-1]):           # a signal on the last bar has nothing to score
        end = b["time"] + 300
        if end <= t0:
            continue                                # the levels weren't known yet at this bar
        mins_open, mins_close = (end - open_ts) / 60, (close_ts - end) / 60
        phase = "open" if mins_open < 30 else "last" if mins_close <= 60 else "mid"
        r = r_from(ctx, b["close"])
        zones = pl.build_zones(r, pl.vwap_of(day_bars[:i + 1]), None, phase, day)
        for s in pl.detect_setups(r, allbars[:nh + i + 1], zones, phase, day):
            key = f"{s['kind']}|{s['side']}|{s['level']}"
            if busy.get(key, 0) > s["time"]:
                continue                            # the same setup is still being followed
            o = outcome(s, day_bars[i + 1:], complete=True)
            if not o:
                continue
            busy[key] = o["exitTime"] - 300         # free again after its exit bar
            out.append(make_signal(s, symbol, day, phase, tod_bucket(mins_open, mins_close), vs, o, "replay", approx))
    return out


# --------------------------------------------------------------------------- option structures
def pick_structures(sig, table, now_ts, today_close_ts):
    """Contracts for a signal from the live chain table (trade.chain_table output)."""
    today = et_dt(now_ts).date().isoformat()
    exps = table.get("expirations") or []
    e = next((x for x in exps if x["exp"] == today and today_close_ts and today_close_ts - now_ts >= 3600), None) \
        or next((x for x in exps if x["exp"] > today), None)
    if not e:
        return None
    long_ = sig["side"] == "long"
    typ, otyp = ("C", "P") if long_ else ("P", "C")
    if e["exp"] == today:
        exp_close = today_close_ts
    else:
        d = datetime.fromisoformat(e["exp"])
        exp_close = int(datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET).timestamp()) if ET else int(d.timestamp()) + 72000

    def q(row, ty):
        c = row.get(ty)
        if not c or not c.get("bid") or not c.get("ask") or c["ask"] < c["bid"] or c["bid"] <= 0:
            return None
        iv = c.get("iv") or e.get("atmIV")
        return {"type": ty, "strike": row["strike"], "bid": c["bid"], "ask": c["ask"], "iv": iv, "tos": c.get("tos")} if iv else None

    rows = e["rows"]

    def leg(c, d):
        return {"type": c["type"], "strike": c["strike"], "dir": d, "fill": c["ask"] if d > 0 else c["bid"],
                "hs": round((c["ask"] - c["bid"]) / 2, 4), "iv": c["iv"], "tos": c.get("tos")}
    quoted = [(row["strike"], q(row, typ)) for row in rows]
    quoted = [(k, c) for k, c in quoted if c]
    if not quoted:
        return None
    atm = min(quoted, key=lambda kc: abs(kc[0] - sig["entry"]))[1]
    out = {"exp": e["exp"], "expClose": exp_close, "quoteTime": int(now_ts), "structures": {}}
    out["structures"]["long"] = {"legs": [leg(atm, 1)], "risk": atm["ask"], "width": None}
    beyond = [c for k, c in quoted if (k > atm["strike"] if long_ else k < atm["strike"])]
    if beyond:
        far = min(beyond, key=lambda c: abs(c["strike"] - sig["target"]))
        debit = atm["ask"] - far["bid"]
        w = abs(far["strike"] - atm["strike"])
        if 0 < debit < w:
            out["structures"]["debit"] = {"legs": [leg(atm, 1), leg(far, -1)], "risk": round(debit, 4), "width": w}
    oq = [(row["strike"], q(row, otyp)) for row in rows]
    oq = [(k, c) for k, c in oq if c]
    spot = table.get("spot") or sig["entry"]
    if long_:
        shorts = [c for k, c in oq if k <= sig["stop"] and k < spot]
        short = max(shorts, key=lambda c: c["strike"]) if shorts else None
    else:
        shorts = [c for k, c in oq if k >= sig["stop"] and k > spot]
        short = min(shorts, key=lambda c: c["strike"]) if shorts else None
    if short:
        w0 = max(abs(sig["entry"] - sig["stop"]), 0.01)
        wings = [c for k, c in oq if (k < short["strike"] if long_ else k > short["strike"])]
        if wings:
            wing = min(wings, key=lambda c: abs(abs(c["strike"] - short["strike"]) - w0))
            credit = short["bid"] - wing["ask"]
            w = abs(short["strike"] - wing["strike"])
            if 0 < credit < w:
                out["structures"]["credit"] = {"legs": [leg(short, -1), leg(wing, 1)], "risk": round(w - credit, 4), "width": w}
    return out


OPT_COMMISSION = 0.65   # $ per contract per side (Schwab's standard option commission)


def value_structures(ss, S, ts):
    """Dollar result per 1 contract / 1 spread if closed at price S at time ts."""
    res = {}
    if not ss:
        return res
    t = max(0.0, (ss["expClose"] - ts)) / YEAR
    for name, st in ss["structures"].items():
        entry = sum(lg["dir"] * lg["fill"] for lg in st["legs"])
        value = 0.0
        for lg in st["legs"]:
            v = bs(S, lg["strike"], t, lg["iv"], lg["type"] == "C")
            value += lg["dir"] * (max(0.0, v - lg["hs"]) if lg["dir"] > 0 else v + lg["hs"])
        if st.get("width"):
            value = max(-st["width"], min(st["width"], value))
        fees = 2 * OPT_COMMISSION * len(st["legs"])          # open and close every leg
        pnl = (value - entry) * 100 - fees
        risk = st["risk"] * 100 + fees
        res[name] = {"pnl": round(pnl, 2), "risk": round(risk, 2), "pct": round(pnl / risk, 4) if risk > 0 else None}
    return res


# --------------------------------------------------------------------------- statistics
def stats(values, m=1):
    """Summary of R values; lo/hi = the 95% range of the average, adjusted for m setups tracked (evidence.py)."""
    n = len(values)
    if not n:
        return {"n": 0}
    mean = sum(values) / n
    wins = [x for x in values if x > 0]
    losses = [x for x in values if x <= 0]
    out = {"n": n, "win": round(len(wins) / n, 3), "avgWin": round(sum(wins) / len(wins), 3) if wins else None,
           "avgLoss": round(sum(losses) / len(losses), 3) if losses else None, "exp": round(mean, 3),
           "worst": round(min(values), 3), "best": round(max(values), 3)}
    neg = -sum(losses)
    out["pf"] = round(sum(wins) / neg, 2) if neg > 0 else None
    if n >= 2:
        sd = math.sqrt(sum((x - mean) ** 2 for x in values) / (n - 1))
        se = sd / math.sqrt(n)
        z = ev.z_for(m)
        out["lo"], out["hi"], out["sd"] = round(mean - z * se, 3), round(mean + z * se, 3), round(sd, 3)
        out["se"] = se
    return out


def verdict(st, min_n=MIN_N, m=1):
    """The shared verdict (evidence.py): proven needs 50+ signals and an adjusted 95% range above zero."""
    return ev.verdict({"n": st.get("n", 0), "exp": st.get("exp"), "se": st.get("se")}, m=m, min_n=min_n)


def group(sigs, key_fn):
    g = {}
    for s in sigs:
        k = key_fn(s)
        if k is not None:
            g.setdefault(k, []).append(s)
    return g


def report(sigs):
    """Scorecard for resolved signals (each has R; some have option results)."""
    sigs = sorted([s for s in sigs if s.get("R") is not None], key=lambda s: s["time"])
    types = []
    m = len(TYPES)                        # setups tracked side by side: the "proven" bar adjusts for this
    for t in TYPES:
        ss = [s for s in sigs if s["type"] == t]
        st = stats([s["R"] for s in ss], m)
        row = {"type": t, "name": TYPE_NAMES[t], **st, **verdict(st, m=m)}
        if st["n"]:
            rec = [s["R"] for s in ss[-20:]]
            row["recent"] = round(sum(rec) / len(rec), 3)
            row["fading"] = row["v"] == "proven" and row["recent"] < 0
            row["target"] = round(sum(1 for s in ss if s["result"] == "target") / st["n"], 3)
            row["stopped"] = round(sum(1 for s in ss if s["result"] == "stopped") / st["n"], 3)
        br = {}
        for name, fn in (("Regime", lambda s: {"pos": "Positive gamma", "neg": "Negative gamma"}.get(s.get("regime"))),
                         ("Level stars", lambda s: f"{s['stars']}★" if s.get("stars") else None),
                         ("Time of day", lambda s: s.get("tod")),
                         ("Options", lambda s: {"rich": "Options rich", "fair": "Options fair", "cheap": "Options cheap"}.get(s.get("vol")))):
            gg = group(ss, fn)
            mb = m * max(1, len(gg))      # every slice is another comparison
            br[name] = [{"k": k, **(lambda st_: {**st_, **verdict(st_, m=mb)})(stats([s["R"] for s in v], mb))}
                        for k, v in sorted(gg.items())]
        row["breakdown"] = br
        opts = {}
        for sn in ("long", "debit", "credit"):
            vals = [s["options"][sn] for s in ss if (s.get("options") or {}).get(sn)]
            if vals:
                st_ = stats([v["pct"] for v in vals], m * 3)
                opts[sn] = {**st_, "avgPnl": round(sum(v["pnl"] for v in vals) / len(vals), 2),
                            "avgRisk": round(sum(v["risk"] for v in vals) / len(vals), 2), **verdict(st_, MIN_N_OPT, m * 3)}
        row["options"] = opts
        good = [(sn, o) for sn, o in opts.items() if o["n"] >= MIN_N_OPT and o["exp"] > 0]
        row["bestStructure"] = max(good, key=lambda x: x[1]["exp"])[0] if good else None
        types.append(row)
    overall = stats([s["R"] for s in sigs])
    days = sorted({s["date"] for s in sigs})
    return {"types": types, "overall": {**overall, **verdict(overall)}, "signals": len(sigs), "days": len(days),
            "first": days[0] if days else None, "last": days[-1] if days else None,
            "optionSignals": sum(1 for s in sigs if s.get("options")),
            "approx": sum(1 for s in sigs if s.get("approx")),
            "recent": [{k: s.get(k) for k in ("symbol", "date", "time", "type", "kind", "side", "level", "stars", "regime", "tod",
                                              "vol", "entry", "stop", "target", "rr", "result", "R", "source", "options")}
                       for s in sigs[-40:]][::-1]}


def badge(rep, typekey, regime=None, scope=""):
    """Short verdict for a setup type: the regime-specific result when it has enough data, else the overall one."""
    row = next((x for x in (rep or {}).get("types", []) if x["type"] == typekey), None)
    if not row:
        return None
    use, where = row, "all regimes"
    if regime:
        rk = {"pos": "Positive gamma", "neg": "Negative gamma"}[regime]
        rr = next((x for x in row["breakdown"].get("Regime", []) if x["k"] == rk), None)
        if rr and rr["n"] >= MIN_N:
            use, where = rr, rk.lower()
    return {"v": use["v"], "label": use["label"], "n": use["n"], "exp": use.get("exp"), "win": use.get("win"),
            "where": where, "scope": scope, "best": row.get("bestStructure"), "fading": row.get("fading", False)}


# --------------------------------------------------------------------------- storage
class EdgeBook:
    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.dir.mkdir(exist_ok=True)
        self._lock = threading.RLock()
        self.jobs: dict = {}         # (symbol, days) -> {"running", "done", "total", "error"}
        self._rep: dict = {}         # (symbol, days) -> (time, report)

    def path(self, symbol, days):
        safe = re.sub(r"[^A-Z0-9_.-]", "_", symbol.upper())
        return self.dir / f"edge_{safe}_{days}d.json"

    def load(self, symbol, days):
        try:
            d = json.loads(self.path(symbol, days).read_text())
            if d.get("version") == VERSION:
                d.setdefault("days", {})
                d.setdefault("live", [])
                return d
        except (OSError, ValueError):
            pass
        return {"version": VERSION, "symbol": symbol, "days": {}, "live": []}

    def save(self, symbol, days, d):
        p = self.path(symbol, days)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        tmp.replace(p)
        self._rep.pop((symbol, days), None)
        self._rep.pop(("*", days), None)

    # ---- replay of finished days
    def replay(self, symbol, days, snapshots, get_bars, get_rv, today, session_over, max_days=60):
        """get_bars(day) -> (hist_bars, day_bars) with volume; get_rv(day) -> realized vol before that day."""
        job = self.jobs.setdefault((symbol, days), {})
        with self._lock:
            d = self.load(symbol, days)
        todo = [s for s in snapshots[-max_days:] if s["date"] not in d["days"] and (s["date"] < today or (s["date"] == today and session_over))]
        job.update({"running": True, "done": 0, "total": len(todo), "error": None})
        try:
            for snap in todo:
                day = snap["date"]
                try:
                    hist, bars = get_bars(day)
                except Exception as e:  # noqa: BLE001 - keep going; this day is retried next time
                    job["error"] = f"{type(e).__name__}: {e}"
                    job["done"] += 1
                    continue
                if not bars:
                    entry = {"status": "no data", "signals": []}
                else:
                    try:
                        rv = get_rv(day)
                    except Exception:  # noqa: BLE001
                        rv = None
                    entry = {"status": "ok", "signals": replay_day(symbol, snap, hist, bars, day, rv),
                             "approx": "ctx" not in snap, "bars": len(bars)}
                with self._lock:
                    d = self.load(symbol, days)
                    d["days"][day] = entry
                    self.save(symbol, days, d)
                job["done"] += 1
        finally:
            job["running"] = False
        return job

    # ---- live signals (with option quotes)
    def has_live(self, symbol, days, sid):
        with self._lock:
            return any(x["id"] == sid for x in self.load(symbol, days)["live"])

    def log_live(self, symbol, days, s, phase, tod, vstate, structures):
        day = et_dt(s["time"]).date().isoformat()
        sig = make_signal(s, symbol, day, phase, tod, vstate, None, "live")
        sig["structures"] = structures
        with self._lock:
            d = self.load(symbol, days)
            if any(x["id"] == sig["id"] for x in d["live"]):
                return False
            d["live"].append(sig)
            d["live"] = d["live"][-2000:]
            self.save(symbol, days, d)
        return True

    def resolve_live(self, symbol, days, get_day_bars, today, session_over):
        """Score live signals whose result is now known. get_day_bars(day) -> that day's regular bars."""
        with self._lock:
            d = self.load(symbol, days)
        pending = [x for x in d["live"] if x.get("R") is None and not x.get("void")]
        if not pending:
            return 0
        changed = 0
        cache = {}
        for x in pending:
            day = x["date"]
            if day not in cache:
                try:
                    cache[day] = get_day_bars(day)
                except Exception:  # noqa: BLE001
                    cache[day] = None
            bars = cache[day]
            if bars is None:
                continue
            complete = day < today or (day == today and session_over)
            o = outcome(x, [b for b in bars if b["time"] > x["time"]], complete=complete)
            if o is None:
                if complete:
                    x["void"] = True            # nothing traded after the signal
                    changed += 1
                continue
            x.update(o)
            x["options"] = value_structures(x.get("structures"), o["exitPrice"], o["exitTime"])
            changed += 1
        if changed:
            with self._lock:
                cur = self.load(symbol, days)
                byid = {x["id"]: x for x in d["live"]}
                cur["live"] = [byid.get(x["id"], x) for x in cur["live"]]
                self.save(symbol, days, cur)
        return changed

    # ---- merged signals and reports
    def signals(self, symbol, days):
        d = self.load(symbol, days)
        rep = [s for day in d["days"].values() for s in day.get("signals", [])]
        live = [x for x in d["live"] if x.get("R") is not None]
        out = list(rep)
        for x in live:
            # the same setup seen live and in the replay: keep the replay's price result, add the live option results
            m = next((s for s in rep if s["date"] == x["date"] and s["type"] == x["type"] and s["level"] == x["level"]
                      and abs(s["time"] - x["time"]) <= 600), None)
            if m:
                m["options"] = x.get("options")
                m["source"] = "replay + live"
            else:
                out.append(x)
        return out

    def symbols(self, days):
        out = []
        for p in self.dir.glob(f"edge_*_{days}d.json"):
            try:
                out.append(json.loads(p.read_text()).get("symbol"))
            except (OSError, ValueError):
                pass
        return sorted(x for x in out if x)

    def report(self, symbol, days, ttl=120):
        key = (symbol, days)
        hit = self._rep.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        if symbol == "*":
            sigs = [s for sym in self.symbols(days) for s in self.signals(sym, days)]
        else:
            sigs = self.signals(symbol, days)
        rep = report(sigs)
        d = self.load(symbol, days) if symbol != "*" else None
        if d is not None:
            rep["daysReplayed"] = sum(1 for v in d["days"].values() if v.get("status") == "ok")
            rep["daysNoData"] = sum(1 for v in d["days"].values() if v.get("status") == "no data")
            rep["livePending"] = sum(1 for x in d["live"] if x.get("R") is None and not x.get("void"))
        self._rep[key] = (time.time(), rep)
        return rep

    def badge(self, symbol, days, typekey, regime=None):
        own = badge(self.report(symbol, days), typekey, regime, symbol)
        if own and own["n"] >= MIN_N:
            return own
        pooled = badge(self.report("*", days), typekey, regime, "all your symbols")
        if pooled and pooled["n"] >= MIN_N:
            return pooled
        return own or pooled
