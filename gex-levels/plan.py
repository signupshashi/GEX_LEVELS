"""Game plan, scored levels and live setups, built from the GEX result and 5-minute candles.

Everything here is a rules-based reading of the data (no prediction). Wording is plain English so the
panel can be read at a glance:
  * zones   - nearby levels merged into price zones, each scored 1-5 stars
  * plan    - what kind of day to expect, a bias with reasons, if/then scenarios, intraday + swing ideas
  * setups  - live intraday setups (bounce, breakout, flip cross, squeeze) with entry/stop/target/R:R
"""
from __future__ import annotations

import math
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET = None

KIND_WEIGHT = {"callwall": 1.2, "putwall": 1.2, "flip": 2.0, "pdh": 0.7, "pdl": 0.7, "em_hi": 0.5, "em_lo": 0.5,
               "emw_hi": 0.4, "emw_lo": 0.4, "vwap": 0.4, "pin": 0.5, "maxpain": 0.3, "gex": 0.0}
KIND_PRIORITY = ["callwall", "putwall", "gex", "flip", "pdh", "pdl", "pin", "em_hi", "em_lo", "emw_hi", "emw_lo", "maxpain", "vwap"]
LOG_KIND = {"callwall": "wall", "putwall": "wall", "flip": "flip", "gex": "gex", "em_hi": "em", "em_lo": "em",
            "pdh": "pd", "pdl": "pd"}



def gamma_positive(r):
    """Dealer-gamma regime at the current price. The gamma profile at spot is the direct answer (the profile can
    cross zero more than once, so 'spot above the nearest flip' can be wrong); then spot vs flip; then net GEX."""
    spot, prof = r.get("spot"), r.get("profile") or []
    if spot and len(prof) >= 2:
        xs = [p["price"] for p in prof]
        if xs[0] <= spot <= xs[-1]:
            for a, b in zip(prof, prof[1:]):
                if a["price"] <= spot <= b["price"]:
                    w = (spot - a["price"]) / ((b["price"] - a["price"]) or 1)
                    v = a["gex"] + w * (b["gex"] - a["gex"])
                    if v != 0:
                        return v > 0
                    break
    flip = r.get("flip")
    return (spot >= flip) if flip else (r.get("netGEX", 0) >= 0)

def fm(v):
    """$M with sign, e.g. +$145M / -$8.2M."""
    a = abs(v)
    s = f"{a:.0f}" if a >= 10 else f"{a:.1f}"
    return ("+" if v >= 0 else "-") + "$" + s + "M"


def p2(x):
    return f"{x:,.2f}"


# --------------------------------------------------------------------------- indicators on 5m bars
def ema(xs, n):
    out, k, e = [None] * len(xs), 2 / (n + 1), None
    if len(xs) < n:
        return out
    e = sum(xs[:n]) / n
    out[n - 1] = e
    for i in range(n, len(xs)):
        e = xs[i] * k + e * (1 - k)
        out[i] = e
    return out


def atr(bars, n=14):
    trs = [b["high"] - b["low"] if i == 0 else max(b["high"] - b["low"], abs(b["high"] - bars[i - 1]["close"]),
           abs(b["low"] - bars[i - 1]["close"])) for i, b in enumerate(bars)]
    if len(trs) < n:
        return None
    w = sum(trs[:n]) / n
    for x in trs[n:]:
        w = (w * (n - 1) + x) / n
    return w


def squeeze_state(bars, n=20):
    """(on list, momentum list) like the chart's TTM-style squeeze (BB 2.0 inside KC 1.5 x SMA of TR)."""
    cl = [b["close"] for b in bars]
    on, mom, delta = [None] * len(bars), [None] * len(bars), [None] * len(bars)
    trs = [b["high"] - b["low"] if i == 0 else max(b["high"] - b["low"], abs(b["high"] - bars[i - 1]["close"]),
           abs(b["low"] - bars[i - 1]["close"])) for i, b in enumerate(bars)]
    for i in range(n - 1, len(bars)):
        w = cl[i - n + 1:i + 1]
        m = sum(w) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        a = sum(trs[i - n + 1:i + 1]) / n
        on[i] = (m + 2 * sd < m + 1.5 * a) and (m - 2 * sd > m - 1.5 * a)
        hh = max(b["high"] for b in bars[i - n + 1:i + 1]); ll = min(b["low"] for b in bars[i - n + 1:i + 1])
        delta[i] = cl[i] - ((hh + ll) / 2 + m) / 2
    sx, sxx = n * (n - 1) / 2, (n - 1) * n * (2 * n - 1) / 6
    den = n * sxx - sx * sx
    for i in range(2 * n - 2, len(bars)):
        ys = delta[i - n + 1:i + 1]
        if any(y is None for y in ys):
            continue
        sy = sum(ys); sxy = sum(j * y for j, y in enumerate(ys))
        b_ = (n * sxy - sx * sy) / den
        mom[i] = (sy - b_ * sx) / n + b_ * (n - 1)
    return on, mom


def session_bars(bars, day=None):
    """Regular-session bars of the most recent session (by ET date of the last bar).
    With day (ISO date), only that day's bars: none if the last bar is from an earlier day."""
    bars = [b for b in (bars or []) if not b.get("ext")]
    if not bars:
        return []
    def d(b):
        t = datetime.fromtimestamp(b["time"], ET) if ET else datetime.fromtimestamp(b["time"])
        return t.date().isoformat()
    last = d(bars[-1])
    if day and last != day:
        return []
    return [b for b in bars if d(b) == last]


def vwap_of(bars):
    pv = vv = 0.0
    for b in bars:
        v = b.get("volume") or 0
        pv += (b["high"] + b["low"] + b["close"]) / 3 * v
        vv += v
    return pv / vv if vv > 0 else None


# --------------------------------------------------------------------------- zones
def build_zones(r, vwap=None, ll_stats=None, phase="session", today=None):
    spot = r["spot"]
    cands = []
    for lv in r.get("levels") or []:
        cands.append((lv["strike"], "gex", f"GEX {fm(lv['net'])}"))
    if r.get("callWall"):
        cands.append((r["callWall"]["strike"], "callwall", "Call wall"))
    if r.get("putWall"):
        cands.append((r["putWall"]["strike"], "putwall", "Put wall"))
    if r.get("flip"):
        cands.append((r["flip"], "flip", "GEX flip"))
    if r.get("pdh"):
        cands.append((r["pdh"], "pdh", "Prior-day high"))
    if r.get("pdl"):
        cands.append((r["pdl"], "pdl", "Prior-day low"))
    eb = r.get("emBands") or {}
    dd, ww = eb.get("daily"), eb.get("weekly")
    if dd:
        nm = "next-day" if dd.get("next") else "day"
        cands += [(dd["upper"], "em_hi", f"Expected move ({nm}) high"), (dd["lower"], "em_lo", f"Expected move ({nm}) low")]
    if ww and (not dd or ww.get("exp") != dd.get("exp")):
        cands += [(ww["upper"], "emw_hi", "Weekly expected move high"), (ww["lower"], "emw_lo", "Weekly expected move low")]
    if vwap and phase in ("open", "mid", "last"):
        cands.append((round(vwap, 2), "vwap", "VWAP"))
    ce = r.get("closeEst") or {}
    if ce and today and ce.get("exp") == today and phase in ("mid", "last"):
        if ce.get("pin") is not None:
            cands.append((ce["pin"], "pin", "Close pin (0DTE)"))
        if ce.get("maxPain") is not None:
            cands.append((ce["maxPain"], "maxpain", "Max pain (0DTE)"))
    cands = [c for c in cands if c[0] and abs(c[0] / spot - 1) < 0.08]
    cands.sort(key=lambda c: c[0])

    # merge levels closer than ~0.12% into one zone
    tol = max(0.0012 * spot, 0.02)
    clusters = []
    for c in cands:
        if clusters and c[0] - clusters[-1][0][0] <= tol:
            clusters[-1].append(c)
        else:
            clusters.append([c])

    bys = r.get("byStrike") or []
    near = [b for b in bys if abs(b["strike"] / spot - 1) < 0.06]
    max_abs = max([abs(b["net"]) for b in near] or [1.0]) or 1.0
    stats = {s["kind"]: s for s in (ll_stats or [])}
    zones = []
    for cl in clusters:
        kinds = []
        for c in cl:
            if c[1] not in kinds:
                kinds.append(c[1])
        main = min(cl, key=lambda c: KIND_PRIORITY.index(c[1]))
        price = main[0]
        gexv = None
        if bys:
            nb = min(bys, key=lambda b: abs(b["strike"] - price))
            if abs(nb["strike"] - price) <= tol:
                gexv = nb["net"]
        score = 0.0
        if gexv is not None and ("gex" in kinds or "callwall" in kinds or "putwall" in kinds):
            score += 2.0 * min(1.0, abs(gexv) / max_abs)
        score += sum(KIND_WEIGHT[k] for k in kinds)
        score += min(0.9, 0.3 * (len(kinds) - 1))
        adj = [((stats.get(LOG_KIND.get(k)) or {}).get("holdRate") - 0.5)
               for k in kinds if LOG_KIND.get(k) and (stats.get(LOG_KIND[k]) or {}).get("levels", 0) >= 8
               and (stats.get(LOG_KIND[k]) or {}).get("holdRate") is not None]
        if adj:
            score += sum(adj) / len(adj)
        stars = int(max(1, min(5, math.floor(score + 1))))
        d = price - spot
        role = "at price" if abs(d) / spot < 0.0003 else ("resistance" if d > 0 else "support")
        if "flip" in kinds and len(kinds) == 1:
            behavior = "regime line: above it moves tend to calm, below it they tend to speed up"
        elif gexv is not None and gexv > 0 and ("gex" in kinds or "wall" in " ".join(kinds)):
            behavior = "positive gamma: price tends to stall or bounce here"
        elif gexv is not None and gexv < 0 and ("gex" in kinds or "wall" in " ".join(kinds)):
            behavior = "negative gamma: breaks through here can speed up"
        else:
            behavior = "reference level"
        labels = []
        for c in sorted(cl, key=lambda c: KIND_PRIORITY.index(c[1])):
            if c[2] not in labels:
                labels.append(c[2])
        zones.append({"price": round(price, 2), "stars": stars, "score": round(score, 2), "kinds": kinds,
                      "label": " · ".join(labels), "role": role, "behavior": behavior,
                      "gex": round(gexv, 1) if gexv is not None else None,
                      "dist": round(d, 2), "distPct": round(d / spot * 100, 2)})
    return zones


# --------------------------------------------------------------------------- game plan
def phase_name(ph):
    return {"pre": "Before the open", "open": "Opening 30 minutes", "mid": "Midday", "last": "Last hour",
            "closed": "Market closed", "holiday": "Market closed today"}.get(ph, ph)


def nearest(zones, side, min_stars=1, skip=0):
    zs = [z for z in zones if z["role"] == side and z["stars"] >= min_stars]
    zs.sort(key=lambda z: abs(z["dist"]))
    return zs[skip] if len(zs) > skip else None


def ladder(zones, side, n=3, min_stars=2):
    zs = [z for z in zones if z["role"] == side and z["stars"] >= min_stars]
    zs.sort(key=lambda z: abs(z["dist"]))
    return zs[:n]


def rr(entry, stop, target):
    risk = abs(entry - stop)
    return round(abs(target - entry) / risk, 2) if risk > 1e-9 else None


def game_plan(r, bars5, phase, today, ll_stats=None, setups=None, mins_to_close=None):
    spot = r["spot"]
    sb = session_bars(bars5, today) if phase in ("open", "mid", "last") else []
    vwap = vwap_of(sb) if sb else None
    closes = [b["close"] for b in bars5]
    e9, e21 = ema(closes, 9), ema(closes, 21)
    a14 = atr(bars5, 14) if len(bars5) >= 15 else None
    zones = build_zones(r, vwap, ll_stats, phase, today)

    flip = r.get("flip")
    pos = gamma_positive(r)
    near_flip = bool(flip) and abs(spot - flip) / spot < 0.0015
    regime = {"positive": pos, "name": "Positive gamma" if pos else "Negative gamma",
              "text": ("Dealers' hedging tends to dampen moves: ranges, mean reversion, levels hold more often."
                       if pos else "Dealers' hedging tends to add to moves: trends and fast breaks are more likely.")}

    # expected move used today (from the anchor of today's band)
    eb = (r.get("emBands") or {}).get("daily")
    em_used = None
    if eb and sb and not eb.get("next"):
        hi, lo = max(b["high"] for b in sb), min(b["low"] for b in sb)
        em_used = round(max(hi - eb["anchor"], eb["anchor"] - lo) / eb["move"], 2) if eb["move"] else None

    # ---- bias
    score, reasons = 0.0, []
    if vwap:
        if spot > vwap:
            score += 1; reasons.append(f"Price is above VWAP ({p2(vwap)}): buyers in control today")
        else:
            score -= 1; reasons.append(f"Price is below VWAP ({p2(vwap)}): sellers in control today")
    if e9 and e9[-1] is not None and e21[-1] is not None:
        if e9[-1] > e21[-1]:
            score += 1; reasons.append("5-min EMA 9 is above EMA 21: short-term trend up")
        else:
            score -= 1; reasons.append("5-min EMA 9 is below EMA 21: short-term trend down")
    if flip:
        if spot >= flip:
            score += 0.5; reasons.append(f"Above the GEX flip ({p2(flip)})")
        else:
            score -= 0.5; reasons.append(f"Below the GEX flip ({p2(flip)})")
    if eb and pos and eb["move"]:
        z = (spot - eb["anchor"]) / eb["move"]
        if z > 0.8:
            score -= 0.5; reasons.append("Stretched near the top of the expected move: upside is limited in positive gamma")
        elif z < -0.8:
            score += 0.5; reasons.append("Stretched near the bottom of the expected move: downside is limited in positive gamma")
    label = "Bullish" if score >= 1.5 else "Bearish" if score <= -1.5 else "Neutral"
    if phase in ("pre", "closed", "holiday"):
        reasons = [x for x in reasons if "VWAP" not in x]
    bias = {"label": label, "score": score, "reasons": reasons[:4]}

    S1, S2, S3 = (ladder(zones, "support", 3, 2) + [None, None, None])[:3]
    R1, R2, R3 = (ladder(zones, "resistance", 3, 2) + [None, None, None])[:3]
    Sx = nearest(zones, "support", 3) or S1
    Rx = nearest(zones, "resistance", 3) or R1
    trend_up = label == "Bullish"
    trend_down = label == "Bearish"

    # ---- headline
    if phase in ("closed", "holiday"):
        head = "Plan for the next session. " + (
            "Positive gamma: expect a calmer, range-bound open between the levels below."
            if pos else "Negative gamma: expect bigger moves; let price break a level before acting.")
        day_type = "Next session"
    elif near_flip:
        head = f"Sitting on the GEX flip ({p2(flip)}). The next move decides the regime: wait for a 5-minute close above or below it."
        day_type = "At the flip"
    elif pos and em_used is not None and em_used >= 1.0:
        head = (f"Stretched day: price has already used {round(em_used * 100)}% of today's expected move in positive gamma. "
                "Moves tend to fade from here; avoid chasing.")
        day_type = "Stretched"
    elif pos:
        head = ("Range day likely. Positive gamma above the flip: expect support near "
                f"{p2(Sx['price']) if Sx else 'the levels below'} and resistance near {p2(Rx['price']) if Rx else 'the levels above'}. "
                "Fade the edges, don't chase the middle.")
        day_type = "Range"
    elif trend_up or trend_down:
        head = (f"Trend day risk. Negative gamma and price is trending {'up' if trend_up else 'down'}: "
                "trade with the move, don't fade it.")
        day_type = "Trend"
    else:
        head = ("Volatile, two-way day. Negative gamma below the flip: wait for a clean break of a level, then go with it.")
        day_type = "Volatile"
    if phase == "pre":
        head = "Before the open. " + head

    # ---- scenarios
    buf = max(0.0015 * spot, (a14 or 0) * 0.5)
    sc = []
    def tgt(*zs):
        return [z["price"] for z in zs if z]
    if pos and not near_flip:
        if Sx and Rx:
            sc.append({"title": f"Holds between {p2(Sx['price'])} and {p2(Rx['price'])}", "side": "range", "edgeKind": "Bounce|long",
                       "text": (f"Buy dips into {p2(Sx['price'])} ({Sx['label'].split(' · ')[0]}) and sell rips into {p2(Rx['price'])} ({Rx['label'].split(' · ')[0]}). "
                                "Best in the first half of the day; take profits in the middle of the range."),
                       "entry": Sx["price"], "stop": round(Sx["price"] - buf, 2), "targets": [round((Sx["price"] + Rx["price"]) / 2, 2), Rx["price"]],
                       "invalidation": f"5-min close below {p2(Sx['price'] - buf)}"})
        if Sx:
            nxt = [z for z in (S2, S3) if z and z["price"] < Sx["price"]]
            sc.append({"title": f"Breaks below {p2(Sx['price'])}", "side": "short", "edgeKind": "Breakdown|short",
                       "text": ("Support gives way" + (" and price drops under the flip: the regime turns volatile, moves can speed up."
                                if flip and Sx["price"] <= flip + 1e-9 else ": look for the next support.")),
                       "entry": round(Sx["price"] - 0.0005 * spot, 2), "stop": round(Sx["price"] + buf, 2), "targets": tgt(*nxt)[:2],
                       "invalidation": f"back above {p2(Sx['price'] + buf)}"})
        if Rx:
            nxt = [z for z in (R2, R3) if z and z["price"] > Rx["price"]]
            wall = "callwall" in Rx["kinds"]
            sc.append({"title": f"Breaks above {p2(Rx['price'])}", "side": "long", "edgeKind": "Breakout|long",
                       "text": ("Breaks above the call wall often stall in positive gamma: wait for a hold or retest before buying."
                                if wall else "Resistance gives way: look for the next level up."),
                       "entry": round(Rx["price"] + 0.0005 * spot, 2), "stop": round(Rx["price"] - buf, 2), "targets": tgt(*nxt)[:2],
                       "invalidation": f"back below {p2(Rx['price'] - buf)}"})
    else:
        if near_flip and flip:
            up = [z for z in (R1, R2) if z and z["price"] > flip]
            dn = [z for z in (S1, S2) if z and z["price"] < flip]
            sc.append({"title": f"5-min close above the flip {p2(flip)}", "side": "long", "edgeKind": "Flip reclaim|long",
                       "text": "Back into positive gamma: moves calm down, dips tend to get bought.",
                       "entry": round(flip + 0.0005 * spot, 2), "stop": round(flip - buf, 2), "targets": tgt(*up)[:2],
                       "invalidation": f"back below {p2(flip - buf)}"})
            sc.append({"title": f"5-min close below the flip {p2(flip)}", "side": "short", "edgeKind": "Flip loss|short",
                       "text": "Into negative gamma: breaks can run, don't buy the first dip.",
                       "entry": round(flip - 0.0005 * spot, 2), "stop": round(flip + buf, 2), "targets": tgt(*dn)[:2],
                       "invalidation": f"back above {p2(flip + buf)}"})
        else:
            if Sx:
                nxt = [z for z in (S2, S3) if z and z["price"] < Sx["price"]]
                sc.append({"title": f"Breaks below {p2(Sx['price'])}", "side": "short", "edgeKind": "Breakdown|short",
                           "text": "Negative gamma: a break can speed up. Go with it after a 5-min close below, not before.",
                           "entry": round(Sx["price"] - 0.0005 * spot, 2), "stop": round(Sx["price"] + buf, 2), "targets": tgt(*nxt)[:2],
                           "invalidation": f"back above {p2(Sx['price'] + buf)}"})
            if Rx:
                nxt = [z for z in (R2, R3) if z and z["price"] > Rx["price"]]
                sc.append({"title": f"Reclaims {p2(Rx['price'])}", "side": "long", "edgeKind": "Breakout|long",
                           "text": ("Back above the flip: shorts cover and the regime calms." if flip and Rx["price"] >= flip - 1e-9
                                    else "A squeeze higher: negative gamma can push it fast toward the next level."),
                           "entry": round(Rx["price"] + 0.0005 * spot, 2), "stop": round(Rx["price"] - buf, 2), "targets": tgt(*nxt)[:2],
                           "invalidation": f"back below {p2(Rx['price'] - buf)}"})
            if Sx and Rx:
                sc.append({"title": f"Chops between {p2(Sx['price'])} and {p2(Rx['price'])}", "side": "wait",
                           "text": "No clean break: stand aside. Fading in negative gamma is where most losses come from.",
                           "entry": None, "stop": None, "targets": [], "invalidation": ""})
    for s in sc:
        if s.get("entry") is not None:   # a target must be past the entry
            up = s["side"] in ("long", "range")
            s["targets"] = [x for x in s["targets"] if (x > s["entry"] if up else x < s["entry"])]
        s["rr"] = rr(s["entry"], s["stop"], s["targets"][0]) if s.get("entry") and s.get("stop") and s.get("targets") else None
        s["dir"] = "call" if s["side"] == "long" else "put" if s["side"] == "short" else None
        if s["side"] == "range":
            s["dir"] = "call"

    # ---- ideas
    intraday, swing = [], []
    ce = r.get("closeEst") or {}
    if phase in ("closed", "holiday"):
        intraday.append({"text": "Intraday ideas update at the open. Re-check the levels after the first 15 minutes."})
    elif pos and not near_flip:
        intraday.append({"text": (f"Fade the edges with 0-1 DTE options: calls or call debit spreads near {p2(Sx['price'])}, "
                                  f"puts or put debit spreads near {p2(Rx['price'])}. Stop on a 5-min close beyond the level.") if Sx and Rx
                         else "Fade moves into strong levels; stop on a 5-min close beyond the level.",
                         "plan": {"dir": "call", "entry": Sx["price"], "target": Rx["price"], "stop": round(Sx["price"] - buf, 2)} if Sx and Rx else None})
    else:
        def beyond(z, up):   # next 2+ star level past z
            zs = sorted([y for y in zones if y["stars"] >= 2 and (y["price"] > z["price"] if up else y["price"] < z["price"])],
                        key=lambda y: abs(y["price"] - z["price"]))
            return zs[0] if zs else None
        dn_t = beyond(Sx, False) if Sx else None
        up_t = beyond(Rx, True) if Rx else None
        plan_ = None
        if Sx and dn_t and not trend_up:
            plan_ = {"dir": "put", "entry": round(Sx["price"] - 0.0005 * spot, 2), "target": dn_t["price"], "stop": round(Sx["price"] + buf, 2)}
        elif Rx and up_t and not trend_down:
            plan_ = {"dir": "call", "entry": round(Rx["price"] + 0.0005 * spot, 2), "target": up_t["price"], "stop": round(Rx["price"] - buf, 2)}
        intraday.append({"text": "Go with breaks: after a 5-min close through a level, buy calls/puts (or a debit spread) toward the next level. "
                                 "Skip trades in the middle of the range.", "plan": plan_})
    if phase == "last" and ce.get("exp") == today and ce.get("pin") is not None:
        agree = ce.get("maxPain") is not None and abs(ce["pin"] - ce["maxPain"]) <= max(1, spot * 0.002)
        intraday.append({"text": (f"Into the close: 0DTE pin at {p2(ce['pin'])}"
                                  + (f", max pain agrees ({p2(ce['maxPain'])})" if agree else f", max pain {p2(ce['maxPain'])}")
                                  + (". Positive gamma: drift toward the pin is more likely." if pos else ". Negative gamma: pins are less reliable today."))})
    ev = (r.get("events") or [])
    if ev:
        e0 = ev[0]
        when = f"by {e0['by']}" if e0.get("by") else "in the next expirations"
        size = f" (about ±{e0['movePct']}%)" if e0.get("movePct") else ""
        swing.append({"text": f"An event is priced in {when}{size}: implied volatility usually drops right after it. "
                              "Prefer spreads over single options when holding across it."})
    if pos:
        swing.append({"text": "Positive gamma: selling premium outside the walls and the expected move works best (credit spreads, iron condor). "
                              "Spread builder places the short strikes there.", "builder": True})
    else:
        swing.append({"text": f"Negative gamma: favor directional debit spreads with the bias ({label.lower()}), targeting the next level or the "
                              "weekly expected-move edge. Avoid selling premium into a trend.", "builder": True})
    ww = (r.get("emBands") or {}).get("weekly")
    if ww:
        swing.append({"text": f"Weekly expected move: {p2(ww['lower'])} – {p2(ww['upper'])} (±{ww['move']}). "
                              "Strikes outside this range are where the market prices less than ~30% odds of reaching by expiry."})

    notes = []
    if r.get("dealerModel") == "flow":
        notes.append(f"Using flow-adjusted dealer positions ({round((r.get('trackedOI') or 0) * 100)}% of open interest tracked).")
    if r.get("volWeight"):
        notes.append("Est. today is on: levels include half of today's volume (an estimate).")
    if em_used is not None:
        notes.append(f"Expected move used today: {round(em_used * 100)}%.")

    above = sorted([z for z in zones if z["price"] > spot], key=lambda z: z["price"])[:4]
    below = sorted([z for z in zones if z["price"] <= spot], key=lambda z: -z["price"])[:4]
    return {"phase": phase, "phaseName": phase_name(phase), "minsToClose": mins_to_close, "headline": head, "dayType": day_type,
            "regime": regime, "bias": bias, "emUsed": em_used, "vwap": round(vwap, 2) if vwap else None,
            "atr5": round(a14, 2) if a14 else None, "zones": zones, "above": above, "below": below,
            "scenarios": sc, "intraday": intraday, "swing": swing, "notes": notes, "setups": setups or [],
            "spot": spot, "symbol": r.get("symbol")}


# --------------------------------------------------------------------------- live setups
def detect_setups(r, bars5, zones, phase, today=None):
    """Setups on the last completed 5-minute bar of today's session."""
    if phase not in ("open", "mid", "last"):
        return []
    sb = session_bars(bars5, today)
    if len(sb) < 3 or len(bars5) < 25:
        return []
    spot = r["spot"]
    flip = r.get("flip")
    pos = gamma_positive(r)
    a = atr(bars5, 14) or spot * 0.001
    buf = max(0.0015 * spot, 0.5 * a)
    b, pb = sb[-1], sb[-2]
    vols = [x.get("volume") or 0 for x in bars5[-21:-1]]
    vavg = sum(vols) / len(vols) if vols else 0
    strong = [z for z in zones if z["stars"] >= 3]
    out = []

    def nxt(price, up, skip_price=None):
        zs = sorted([z for z in zones if (z["price"] > price + 1e-9 if up else z["price"] < price - 1e-9)
                     and z["stars"] >= 2 and z["price"] != skip_price], key=lambda z: abs(z["price"] - price))
        return zs[0] if zs else None

    def add(kind, side, z, entry, stop, why):
        # never a stop tighter than half the noise buffer (keeps R:R honest)
        stop = min(stop, entry - 0.5 * buf) if side == "long" else max(stop, entry + 0.5 * buf)
        entry, stop = round(entry, 2), round(stop, 2)   # R:R from the numbers shown
        tz = nxt(entry, side == "long", z["price"] if z else None)
        if not tz:
            return
        target = tz["price"]
        if (side == "long" and not (target > entry > stop)) or (side == "short" and not (target < entry < stop)):
            return
        out.append({"kind": kind, "side": side, "dir": "call" if side == "long" else "put",
                    "level": z["price"] if z else None, "levelLabel": z["label"] if z else "",
                    "entry": round(entry, 2), "stop": round(stop, 2), "target": target, "targetLabel": tz["label"],
                    "rr": rr(entry, stop, target), "why": why, "time": b["time"],
                    "stars": z["stars"] if z else None, "regime": "pos" if pos else "neg"})

    for z in strong:
        lvl = z["price"]
        rng_ = max(b["high"] - b["low"], 1e-9)
        # bounce off support / rejection at resistance (positive gamma)
        if pos and z["role"] in ("support", "at price") and b["low"] <= lvl + 0.0008 * spot and b["close"] > lvl and \
                (b["close"] - b["low"]) / rng_ >= 0.5:
            add("Bounce", "long", z, b["close"], lvl - buf,
                [f"Tested {z['label'].split(' · ')[0]} ({p2(lvl)}) and closed back above it", "Positive gamma: levels tend to hold",
                 f"{'★' * z['stars']} level"])
        if pos and z["role"] in ("resistance", "at price") and b["high"] >= lvl - 0.0008 * spot and b["close"] < lvl and \
                (b["high"] - b["close"]) / rng_ >= 0.5:
            add("Rejection", "short", z, b["close"], lvl + buf,
                [f"Tested {z['label'].split(' · ')[0]} ({p2(lvl)}) and closed back below it", "Positive gamma: levels tend to hold",
                 f"{'★' * z['stars']} level"])
        # breakout / breakdown on a 5-min close with volume
        vol_ok = vavg <= 0 or (b.get("volume") or 0) >= 1.2 * vavg
        if pb["close"] <= lvl < b["close"] and b["close"] - lvl >= 0.0005 * spot and vol_ok and "flip" not in z["kinds"]:
            add("Breakout", "long", z, b["close"], lvl - buf,
                [f"5-min close above {z['label'].split(' · ')[0]} ({p2(lvl)})", "Volume above average" if vavg else "",
                 "Negative gamma: breaks can run" if not pos else "Positive gamma: breakouts can stall, manage tightly"])
        if pb["close"] >= lvl > b["close"] and lvl - b["close"] >= 0.0005 * spot and vol_ok and "flip" not in z["kinds"]:
            add("Breakdown", "short", z, b["close"], lvl + buf,
                [f"5-min close below {z['label'].split(' · ')[0]} ({p2(lvl)})", "Volume above average" if vavg else "",
                 "Negative gamma: breaks can run" if not pos else "Positive gamma: breakdowns can stall, manage tightly"])
    if flip:
        zf = next((z for z in zones if "flip" in z["kinds"]), {"price": flip, "label": "GEX flip", "stars": 3, "kinds": ["flip"]})
        if pb["close"] < flip <= b["close"]:
            add("Flip reclaim", "long", zf, b["close"], flip - buf, ["Closed back above the GEX flip", "Regime turning calmer: dips tend to get bought"])
        if pb["close"] >= flip > b["close"]:
            add("Flip loss", "short", zf, b["close"], flip + buf, ["Closed below the GEX flip", "Regime turning volatile: breaks can run"])
    on, mom = squeeze_state(bars5)
    if len(on) >= 8 and on[-1] is False and any(on[-3:-1]) and sum(1 for x in on[-10:-1] if x) >= 5 and mom[-1] is not None:
        side = "long" if mom[-1] > 0 else "short"
        lows, highs = [x["low"] for x in bars5[-6:]], [x["high"] for x in bars5[-6:]]
        stop = min(lows) if side == "long" else max(highs)
        add("Squeeze fired", side, None, b["close"], stop,
            ["Volatility squeeze just released on the 5-min chart", f"Momentum is {'up' if side == 'long' else 'down'}"])
    for s in out:
        s["why"] = [w for w in s["why"] if w]
    # keep the best per kind/side, R:R >= 1
    best = {}
    for s in out:
        k = (s["kind"], s["side"])
        if (s["rr"] or 0) >= 1.0 and (k not in best or (s["rr"] or 0) > (best[k]["rr"] or 0)):
            best[k] = s
    return sorted(best.values(), key=lambda s: -(s["rr"] or 0))


HOLD_SECONDS = 90 * 60   # a setup is followed for 18 five-minute bars after the signal bar


class SetupTracker:
    """Remembers today's setups so they don't flicker, and tracks whether each hit its target or stop."""

    def __init__(self):
        self.book = {}   # symbol -> {"day": d, "items": {key: setup}}

    def update(self, symbol, today, new, bars5):
        st = self.book.get(symbol)
        if not st or st["day"] != today:
            st = self.book[symbol] = {"day": today, "items": {}}
        for s in new:
            key = f"{s['kind']}|{s['side']}|{s['level']}"
            old = st["items"].get(key)
            # new, or the same setup again later after the earlier one finished
            if not old or (old["status"] != "active" and s["time"] > old["seen"]):
                st["items"][key] = {**s, "status": "active", "seen": s["time"]}
        sb = session_bars(bars5, today)
        for s in st["items"].values():
            if s["status"] != "active":
                continue
            for b in sb:
                if b["time"] <= s["seen"]:
                    continue
                if b["time"] > s["seen"] + HOLD_SECONDS:
                    break   # outside the 90-minute window (same rule as the edge tracker)
                if s["side"] == "long":
                    if b["low"] <= s["stop"]:
                        s["status"] = "stopped"; break
                    if b["high"] >= s["target"]:
                        s["status"] = "target hit"; break
                else:
                    if b["high"] >= s["stop"]:
                        s["status"] = "stopped"; break
                    if b["low"] <= s["target"]:
                        s["status"] = "target hit"; break
            if s["status"] == "active" and sb and sb[-1]["time"] >= s["seen"] + HOLD_SECONDS:
                s["status"] = "expired"
        items = sorted(st["items"].values(), key=lambda s: -s["seen"])
        return items[:12]
