"""Signal tracking: every signal the app shows is recorded with the market at that moment, then scored against
what actually happened. Over weeks this answers "do these signals work?" with numbers instead of impressions.

Signals recorded (market hours only, once each):
  top10   a symbol entering the Scanner's Top 10: its points (and each factor), nearest level, regime, expected move
  regime  a confirmed regime switch
  pin     a pin-risk condition on an expiration day
  trade   an Opportunities trade (swing / day / untested day) with the option's bid/ask at that moment

Outcomes (filled in once the needed session has closed):
  top10   did price reach the nearest level by the end of the next session, and if so did it hold
          (no 5-minute close more than 0.10% through it) or break; next-session range / (2 x expected move)
  regime  did the new regime stick (close on the same side of the flip), range after the switch in expected moves
  pin     closed within 0.20% of the strike on expiration; ended closer to it than at the signal
  trade   result in R on the stock (swing: the backtest's rules; day: half at T1, rest at T2, stop, or the
          close) and an estimated option return (entry at the ask; exit at a saved snapshot's mid when the
          exit is at a close and one exists, otherwise Black-Scholes at the signal's IV - labelled 'model')
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402

import csv
import io
import json
import math
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

TOUCH = 0.0005        # within 0.05% counts as reaching the level
BREAK = 0.0010        # a 5-minute close more than 0.10% through it = broke
PIN_BAND = 0.0020     # within 0.20% of the strike at the close = pinned
WIN_R = 0.3           # same definition as the backtest


# ---------------------------------------------------------------- statistics
def wilson(k: int, n: int, z: float = 1.96):
    """95% confidence interval for a rate k/n."""
    if n <= 0:
        return None, None
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return round(max(0.0, c - h), 4), round(min(1.0, c + h), 4)


def rate(k, n):
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": round(k / n, 4) if n else None, "lo": lo, "hi": hi, "enough": n >= 30}


def mean_se(xs):
    xs = [float(x) for x in xs if x is not None]
    n = len(xs)
    if not n:
        return {"n": 0, "mean": None, "se": None, "enough": False}
    m = sum(xs) / n
    se = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1) / n) if n > 1 else None
    return {"n": n, "mean": round(m, 4), "se": round(se, 4) if se is not None else None, "enough": n >= 30}


# ---------------------------------------------------------------- outcome rules (pure: given bars)
def level_outcome(level: float, spot: float, bars: list[dict]):
    """bars: 5-minute bars from the signal to the end of the next session. -> 'held' / 'broke' / 'not tested'."""
    above = level > spot
    touched_at = None
    for i, b in enumerate(bars):
        if (above and b["high"] >= level * (1 - TOUCH)) or (not above and b["low"] <= level * (1 + TOUCH)):
            touched_at = i
            break
    if touched_at is None:
        return "not tested"
    for b in bars[touched_at:]:
        if (above and b["close"] > level * (1 + BREAK)) or (not above and b["close"] < level * (1 - BREAK)):
            return "broke"
    return "held"


def range_ratio(day_bars: list[dict], spot: float, em_pct: float | None):
    if not day_bars or not em_pct:
        return None
    hi, lo = max(b["high"] for b in day_bars), min(b["low"] for b in day_bars)
    return round((hi - lo) / (2 * spot * em_pct / 100), 3)


def regime_outcome(to: str, flip: float, confirm_close: float, after: list[dict], spot: float, em_pct):
    """after: the rest of that session's 5-minute bars after the switch."""
    if not after:
        return None
    side_now = confirm_close > flip
    stuck = (after[-1]["close"] > flip) == side_now
    rr = None
    if em_pct:
        hi, lo = max(b["high"] for b in after), min(b["low"] for b in after)
        rr = round((hi - lo) / (spot * em_pct / 100), 3)
    return {"stuck": stuck, "rangeEM": rr, "close": after[-1]["close"]}


def pin_outcome(strike: float, spot_at_signal: float, close: float):
    return {"pinned": abs(close / strike - 1) <= PIN_BAND, "closer": abs(close - strike) < abs(spot_at_signal - strike),
            "close": close, "distPct": round((close / strike - 1) * 100, 3)}


def day_trade_R(plan: dict, side: str, bars: list[dict]):
    """Half at T1, the rest at T2; everything out at the stop (checked first in a bar) or at the last bar's close.
    Returns (R, exit price, how, exit bar index) or None."""
    e, st, t1, t2 = (plan.get(k) for k in ("entry", "stop", "t1", "t2"))
    if not bars or None in (e, st, t1, t2):
        return None
    long_ = side == "long"
    risk = (e - st) if long_ else (st - e)
    if risk <= 0:
        return None
    r1 = ((t1 - e) if long_ else (e - t1)) / risk
    r2 = ((t2 - e) if long_ else (e - t2)) / risk
    half = False
    for i, b in enumerate(bars):
        if (long_ and b["low"] <= st) or (not long_ and b["high"] >= st):
            return (0.5 * r1 - 0.5 if half else -1.0), st, ("T1 then stop" if half else "stop"), i
        if not half and ((long_ and b["high"] >= t1) or (not long_ and b["low"] <= t1)):
            half = True
        if half and ((long_ and b["high"] >= t2) or (not long_ and b["low"] <= t2)):
            return 0.5 * r1 + 0.5 * r2, t2, "T2", i
    cx = bars[-1]["close"]
    rc = ((cx - e) if long_ else (e - cx)) / risk
    return (0.5 * r1 + 0.5 * rc if half else rc), cx, ("T1 then close" if half else "close"), len(bars) - 1


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs_price(s, k, t, iv, call, r=RISK_FREE_RATE):
    if t <= 0 or iv <= 0:
        return max(0.0, s - k) if call else max(0.0, k - s)
    d1 = (math.log(s / k) + (r + iv * iv / 2) * t) / (iv * math.sqrt(t))
    d2 = d1 - iv * math.sqrt(t)
    if call:
        return s * _ncdf(d1) - k * math.exp(-r * t) * _ncdf(d2)
    return k * math.exp(-r * t) * _ncdf(-d2) - s * _ncdf(-d1)


def option_return(contract: dict, exit_price: float, exit_ts: int, at_close: bool, snapshot_mark=None):
    """Estimated option return for a trade: entry at the ask seen at the signal."""
    ask = contract.get("ask")
    if not ask or ask <= 0:
        return None
    if at_close and snapshot_mark is not None:
        val, src = snapshot_mark, "snapshot"
    else:
        exp = datetime.fromisoformat(contract["exp"]).replace(hour=21, tzinfo=timezone.utc)   # ~4 pm ET
        t = max(0.0, (exp.timestamp() - exit_ts) / (365 * 86400))
        iv = (contract.get("iv") or 30) / 100 if (contract.get("iv") or 0) > 3 else (contract.get("iv") or 0.3)
        val, src = bs_price(exit_price, contract["strike"], t, iv, contract.get("cp", "C") == "C"), "model"
    val = float(val)
    return {"exitValue": round(val, 3), "retPct": round((val / ask - 1) * 100, 1), "source": src}


# ---------------------------------------------------------------- the log
class SignalLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()
        self._mem = None

    def _load(self):
        if self._mem is None:
            try:
                self._mem = json.loads(self.path.read_text())
            except (OSError, ValueError):
                self._mem = []
        return self._mem

    def _save(self):
        try:
            self.path.parent.mkdir(exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._mem[-20000:], separators=(",", ":")))
            tmp.replace(self.path)
        except OSError:
            pass

    def add(self, sig: dict) -> bool:
        """Record a signal once (by id). Returns True if new."""
        with self.lock:
            log = self._load()
            if any(x["id"] == sig["id"] for x in log[-3000:]):
                return False
            sig.setdefault("status", "open")
            sig.setdefault("logged", int(time.time()))
            log.append(sig)
            self._save()
            return True

    def all(self):
        with self.lock:
            return list(self._load())

    def update(self, sid, **fields):
        with self.lock:
            for x in self._load():
                if x["id"] == sid:
                    x.update(fields)
                    break
            self._save()

    def open(self):
        return [x for x in self.all() if x.get("status") == "open"]


# ---------------------------------------------------------------- summaries
def bucket(points):
    return "60+" if points >= 60 else "40-59" if points >= 40 else "0-39"


def summary(signals: list[dict]) -> dict:
    done = [x for x in signals if x.get("status") == "done"]
    out = {"counts": {k: {"open": sum(1 for x in signals if x["kind"] == k and x.get("status") == "open"),
                          "done": sum(1 for x in done if x["kind"] == k)} for k in ("top10", "regime", "pin", "trade")}}
    # Top 10: did the nearest level hold, and does a higher score mean better behaviour?
    t = [x for x in done if x["kind"] == "top10"]
    tested = [x for x in t if x["outcome"]["level"] != "not tested"]
    held = lambda xs: sum(1 for x in xs if x["outcome"]["level"] == "held")
    out["top10"] = {
        "reached": rate(len(tested), len(t)),
        "held": rate(held(tested), len(tested)),
        "byPoints": {b: {"reached": rate(sum(1 for x in t if bucket(x["points"]) == b and x["outcome"]["level"] != "not tested"),
                                         sum(1 for x in t if bucket(x["points"]) == b)),
                         "held": rate(held([x for x in tested if bucket(x["points"]) == b]),
                                      sum(1 for x in tested if bucket(x["points"]) == b))}
                     for b in ("0-39", "40-59", "60+")},
        "byLevel": {lv: rate(held([x for x in tested if x["level"]["name"] == lv]), sum(1 for x in tested if x["level"]["name"] == lv))
                    for lv in ("flip", "call wall", "put wall")},
        "rangeByRegime": {g: mean_se([x["outcome"].get("rangeRatio") for x in t if x["regime"] == g]) for g in ("positive", "negative")},
    }
    r = [x for x in done if x["kind"] == "regime"]
    out["regime"] = {"stuck": rate(sum(1 for x in r if x["outcome"]["stuck"]), len(r)),
                     "rangeEM": {g: mean_se([x["outcome"].get("rangeEM") for x in r if x["to"] == g]) for g in ("positive", "negative")}}
    p = [x for x in done if x["kind"] == "pin"]
    out["pin"] = {"pinned": rate(sum(1 for x in p if x["outcome"]["pinned"]), len(p)),
                  "closer": rate(sum(1 for x in p if x["outcome"]["closer"]), len(p))}
    tr = [x for x in done if x["kind"] == "trade" and x["outcome"].get("R") is not None]
    def grp(xs):
        return {"win": rate(sum(1 for x in xs if x["outcome"]["R"] >= WIN_R), len(xs)), "R": mean_se([x["outcome"]["R"] for x in xs]),
                "opt": mean_se([(x["outcome"].get("option") or {}).get("retPct") for x in xs])}
    out["trade"] = {"all": grp(tr), "swing": grp([x for x in tr if x["type"] == "swing" and not x.get("untested")]),
                    "day": grp([x for x in tr if x["type"] == "day" and not x.get("untested")]),
                    "untested": grp([x for x in tr if x.get("untested")]),
                    "bySetup": {s: grp([x for x in tr if x["setup"] == s]) for s in sorted({x["setup"] for x in tr})}}
    return out


CSV_FIELDS = ["id", "kind", "symbol", "day", "time", "status", "spot", "regime", "points", "level", "levelValue", "levelDistPct",
              "emPct", "type", "setup", "side", "untested", "contract", "bid", "ask", "result", "R", "optionRetPct", "optionSource",
              "rangeRatio", "resolved"]


def to_csv(signals: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=CSV_FIELDS)
    w.writeheader()
    for x in signals:
        o = x.get("outcome") or {}
        lv = x.get("level") or {}
        c = x.get("contract") or {}
        res = o.get("level") or ({True: "stuck", False: "reverted"}.get(o.get("stuck")) if x["kind"] == "regime" else None) \
            or ({True: "pinned", False: "not pinned"}.get(o.get("pinned")) if x["kind"] == "pin" else None) or o.get("how")
        w.writerow({"id": x.get("id"), "kind": x.get("kind"), "symbol": x.get("symbol"), "day": x.get("day"),
                    "time": datetime.fromtimestamp(x["time"], timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ") if x.get("time") else "",
                    "status": x.get("status"), "spot": x.get("spot"), "regime": x.get("regime") or x.get("to"), "points": x.get("points"),
                    "level": lv.get("name"), "levelValue": lv.get("value"), "levelDistPct": lv.get("distPct"), "emPct": x.get("emPct"),
                    "type": x.get("type"), "setup": x.get("setup"), "side": x.get("side"), "untested": x.get("untested"),
                    "contract": c.get("symbol"), "bid": c.get("bid"), "ask": c.get("ask"), "result": res, "R": o.get("R"),
                    "optionRetPct": (o.get("option") or {}).get("retPct"), "optionSource": (o.get("option") or {}).get("source"),
                    "rangeRatio": o.get("rangeRatio"), "resolved": o.get("resolvedDay")})
    return buf.getvalue()


def next_session(day: str, sessions: list[str]):
    """The first session date after `day` from a sorted list of session dates, or None."""
    for d in sessions:
        if d > day:
            return d
    return None


def et_day(ts, tz):
    return datetime.fromtimestamp(ts, tz).date().isoformat()


__all__ = ["SignalLog", "summary", "to_csv", "wilson", "level_outcome", "range_ratio", "regime_outcome", "pin_outcome",
           "day_trade_R", "option_return", "bs_price", "rate", "mean_se", "date"]
