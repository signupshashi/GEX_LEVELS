"""GEX backtest from your own history: the daily option-chain snapshots (snapshots.py, saved after every close)
replayed against what the stock did the NEXT session.

Schwab has no historical open interest, so this is the only honest way to test the GEX ideas on real data. It
grows by one day per tracked symbol per session; until enough days exist, every result says so.

No look-ahead: the levels come from the snapshot taken after session D closed (open interest as of D), and they
are scored only on session D+1's bar. A snapshot taken before D's close is skipped.

Tests, each on day D+1 (with D's flip, walls, net GEX and the one-day move implied by D's at-the-money IV,
sd1 = spot x IV x sqrt(1/252)):
  1. regime    the next day's high-low range in units of sd1, positive vs negative gamma days.
               The GEX claim: positive gamma dampens moves, so ranges should be smaller.
  2. walls     the share of next days whose high stays at or under the call wall / low at or over the put wall,
               against the share you'd expect from the implied move alone (driftless lognormal at the ATM IV).
  3. flip      the next day's close-to-close move (in sd1) when the close sat above vs below the flip.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timezone
from statistics import NormalDist

import evidence as ev
import gex
import snapshots as snp

MIN_DAYS = 30            # symbol-days before a test's result is shown as more than "building"
_N = NormalDist()


def _bar_day(b):
    if b.get("date"):
        return str(b["date"])[:10]
    return datetime.fromtimestamp(b["time"], timezone.utc).date().isoformat()


def levels_from_snapshot(rec: dict) -> dict | None:
    """Flip, walls, regime, net GEX and the daily expected move from one saved snapshot."""
    chain = snp.expand(rec)
    taken = datetime.fromtimestamp(rec.get("taken") or 0, timezone.utc) if rec.get("taken") else None
    try:
        r = gex.compute(chain, max_days=30, now=taken, gamma_source="model")
    except Exception:  # noqa: BLE001 - an unreadable snapshot is skipped, never fatal
        return None
    iv = r.get("atmIV")                     # percent
    sd1 = r["spot"] * iv / 100 * math.sqrt(1 / 252) if iv and r.get("spot") else None
    cw, pw = r.get("callWall"), r.get("putWall")
    return {"spot": r.get("spot"), "flip": r.get("flip"), "net": r.get("netGEX"), "regime": r.get("regime"),
            "callWall": cw["strike"] if cw else None, "putWall": pw["strike"] if pw else None, "em": sd1,
            "atmIV": r.get("atmIV")}


def _taken_after_close(rec: dict) -> bool:
    """Snapshots are due 15 minutes after the close; anything taken before 20:00 UTC on its own day is not
    end-of-day data (covers both EST and EDT: the close is 20:00 or 21:00 UTC)."""
    t = rec.get("taken")
    if not t or not rec.get("date"):
        return False
    dt = datetime.fromtimestamp(t, timezone.utc)
    return dt.date().isoformat() > rec["date"] or dt.hour >= 20


def collect(store: "snp.ChainStore", symbols, bars_fn) -> list[dict]:
    """One row per (symbol, snapshot day D) that has a next session: D's levels + D+1's bar."""
    rows = []
    for sym in symbols:
        days = store.days(sym)
        if not days:
            continue
        try:
            bars = bars_fn(sym) or []
        except Exception:  # noqa: BLE001
            continue
        by_day = {_bar_day(b): b for b in bars}
        order = sorted(by_day)
        for d in days:
            if d not in by_day:
                continue
            i = order.index(d)
            if i + 1 >= len(order):
                continue                      # no next session yet
            rec = store.load(sym, d)
            if not rec or not _taken_after_close(rec):
                continue
            lv = levels_from_snapshot(rec)
            if not lv or not lv.get("em") or not lv.get("spot"):
                continue
            b0, b1 = by_day[d], by_day[order[i + 1]]
            rows.append({"symbol": sym, "day": d, "next": order[i + 1], **lv, "close0": b0["close"],
                         "open1": b1["open"], "high1": b1["high"], "low1": b1["low"], "close1": b1["close"]})
    return rows


def _mean_ci(xs, m=1):
    s = ev.summarize(xs)
    if s.get("n", 0) < 2:
        return {"n": s.get("n", 0), "mean": s.get("exp")}
    lo, hi = ev.interval(s, m)
    return {"n": s["n"], "mean": round(s["exp"], 4), "lo": round(lo, 4), "hi": round(hi, 4)}


def _p_inside(spot, level, em, above):
    """Chance the next day's high stays under (above=True) / low stays over a level from the implied move alone
    (driftless, one-day sd = em = spot x IV x sqrt(1/252)). Reflection principle for the running max/min:
    P(max < L) = 1 - 2 P(close > L)."""
    if not level or not em or em <= 0 or spot <= 0:
        return None
    sd = em / spot
    z = math.log(level / spot) / sd
    p_close_beyond = 1 - _N.cdf(z) if above else _N.cdf(z)
    return max(0.0, 1 - 2 * p_close_beyond)


def run(rows: list[dict]) -> dict:
    """The three tests. Every block says whether it has enough days to mean anything."""
    out = {"days": len(rows), "symbols": len({r["symbol"] for r in rows}), "minDays": MIN_DAYS,
           "first": min((r["day"] for r in rows), default=None), "last": max((r["day"] for r in rows), default=None)}
    # 1. regime: range / expected move
    pos = [(r["high1"] - r["low1"]) / r["em"] for r in rows if r["regime"] == "positive"]
    neg = [(r["high1"] - r["low1"]) / r["em"] for r in rows if r["regime"] == "negative"]
    reg = {"positive": _mean_ci(pos, 3), "negative": _mean_ci(neg, 3)}
    if len(pos) >= 2 and len(neg) >= 2:
        sp, sn = ev.summarize(pos), ev.summarize(neg)
        diff = sn["exp"] - sp["exp"]
        se = math.sqrt(sp["se"] ** 2 + sn["se"] ** 2) if sp.get("se") and sn.get("se") else None
        reg["negMinusPos"] = round(diff, 4)
        reg["z"] = round(diff / se, 2) if se else None
    reg["status"] = _status(len(pos), len(neg), reg.get("z"), "negative-gamma days have wider ranges")
    out["regime"] = reg
    # 2. walls: containment vs what the expected move alone implies
    wall = {}
    for name, key, above, hit in (("callWall", "callWall", True, lambda r: r["high1"] <= r["callWall"]),
                                  ("putWall", "putWall", False, lambda r: r["low1"] >= r["putWall"])):
        use = [r for r in rows if r.get(key) and ((r[key] > r["close0"]) if above else (r[key] < r["close0"]))]
        held = [1.0 if hit(r) else 0.0 for r in use]
        base = [p for p in (_p_inside(r["close0"], r[key], r["em"], above) for r in use) if p is not None]
        n = len(held)
        w = {"n": n, "held": round(sum(held) / n, 4) if n else None,
             "expected": round(sum(base) / len(base), 4) if base else None}
        if n >= 2 and base:
            # excess containment: each day's (held - expected); mean > 0 means the wall held more than chance
            ex = [h - p for h, p in zip(held, base)]
            w["excess"] = _mean_ci(ex, 2)
            s_ = ev.summarize(ex)
            w["z"] = round(s_["t"], 2) if s_.get("t") is not None and math.isfinite(s_["t"]) else None
        w["status"] = _status(n, n, w.get("z"), "the wall holds more often than the expected move implies")
        wall[name] = w
    out["walls"] = wall
    # 3. flip: next-day move (in expected moves) above vs below
    above = [(r["close1"] - r["close0"]) / r["em"] for r in rows if r.get("flip") and r["close0"] > r["flip"]]
    below = [(r["close1"] - r["close0"]) / r["em"] for r in rows if r.get("flip") and r["close0"] < r["flip"]]
    fl = {"above": _mean_ci(above, 2), "below": _mean_ci(below, 2)}
    fl["status"] = _status(len(above), len(below), None, None)
    out["flip"] = fl
    return out


def _status(n1, n2, z, claim):
    n = min(n1, n2)
    if n < MIN_DAYS:
        return {"v": "building", "label": f"building: {n} of {MIN_DAYS} days in the smaller group"}
    if z is None or claim is None:
        return {"v": "info", "label": "enough days; descriptive only"}
    zc = ev.z_for(3)
    if z >= zc:
        return {"v": "supported", "label": f"supported: {claim} (z = {z:.1f})"}
    if z <= -zc:
        return {"v": "contradicted", "label": f"contradicted: the opposite of '{claim}' (z = {z:.1f})"}
    return {"v": "unclear", "label": f"not shown yet (z = {z:.1f}, needs {zc:.1f})"}


def report(store, symbols, bars_fn) -> dict:
    rows = collect(store, symbols, bars_fn)
    res = run(rows)
    res["generated"] = date.today().isoformat()
    return res
