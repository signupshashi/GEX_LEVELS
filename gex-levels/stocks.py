"""Stocks desk: the decision layer for trading SHARES (not options). Separate from the options Trade Desk (desk.py):
it reads the same verified building blocks (opps.py indicators and setups, evidence.py verdicts, desk.py market
verdict and evidence pooling) and never changes them.

Every function here is pure (no Schwab calls), so the live desk, the tests and the historical backtest
(research/backtest_stocks.py) run exactly the same code.

What it answers, in order:
  1. Is the data good enough to say anything? (live, fresh quote; complete daily history; clean intraday bars)
  2. What does each stock look like? (trend, RSI, MACD, ADX, VWAP, moving averages, momentum, volume, support and
     resistance, supply/demand zones, liquidity levels, breakouts, reversals, trend changes, institutional volume)
  3. Which setups fired, and is each one CONFIRMED (completed bar, measured record that is not losing, every gate
     passed) or DEVELOPING (still forming on today's bar, too little evidence, or an intraday setup still building
     its record)? Setups with a losing record are shown greyed out and never recommended.
  4. Which 0-5 trades pass every gate: entry zone, stop, three targets, reward-to-risk after costs, share count,
     a 0-100 confidence score with its parts shown.
  5. For each: would the option have been better than the shares?

One trade-management rule everywhere (backtest, paper record, open-position manager), chosen in the settings:
  single  (default) the whole position exits at the stop, at Target 2 (the setup's tested target) or at the time
          stop. Target 1 and Target 3 are shown as reference levels.
  thirds  a third at Target 1 with the stop moved to break-even, a third at Target 2, the rest at Target 3 or the
          time stop.
research/backtest_stocks.py ran both on the same 6,879 signals (1998-2021): scaling out in thirds lowered the
average by about 0.02R per trade, before 2012 and after, so the tested single target is the default.
Stops and targets act when the stock trades there; inside a daily bar the stop is checked first; a gap through a
level fills at the open.
"""
from __future__ import annotations

import json
import math
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np

import desk as dsk
import evidence as ev
import opps

# ----------------------------------------------------------------------------- constants
MAX_PICKS = 5
ENTRY_MAX_ATR = 0.6              # price already this many ATRs past the signal close: entry missed
STALE_QUOTE_SECONDS = 5 * 60     # same rule as the options desk
INTRADAY_GAP_MAX = 15 * 60       # a hole longer than this in today's 5-minute bars: no intraday analytics
MIN_BARS = 260
SLIP_BPS = 5.0                   # per side, stocks (spread + slippage); Schwab charges no stock commission
SLIP_BPS_ETF = {"SPY": 2.0, "QQQ": 2.0, "IWM": 3.0, "DIA": 2.0}
EVENT_WITHHOLD_DAYS = 2          # an earnings/event date this close: no new pick
WIN_R = opps.WIN_R

# name: (stop in ATRs, target 2 in ATRs, max holding days). The first five are the scanner's setups (opps.py),
# unchanged; the two "stock desk" setups were written before they were tested (research/backtest_stocks.py) and
# nothing was tuned afterwards.
SETUPS = {**{k: v for k, v in opps.SETUPS.items()},
          "Accumulation breakout": (1.5, 3.0, 10),
          "Zone retest": (1.5, 2.5, 10)}
NEW_SETUPS = ("Accumulation breakout", "Zone retest")
SETUP_WHY = {**opps.SETUP_WHY,
             ("Accumulation breakout", "long"): "Closed above its 20-day high on 1.5x+ volume with the accumulation/distribution "
                                                  "line at a 50-day high and more volume on up days than down days",
             ("Accumulation breakout", "short"): "Closed below its 20-day low on 1.5x+ volume with the accumulation/distribution "
                                                   "line at a 50-day low and more volume on down days than up days",
             ("Zone retest", "long"): "Uptrend; came back into a fresh demand zone (the base before a strong up move) and "
                                       "closed back above it on a green day",
             ("Zone retest", "short"): "Downtrend; came back into a fresh supply zone (the base before a strong down move) "
                                        "and closed back below it on a red day"}
INTRADAY_SETUPS = {"VWAP reclaim": "Below VWAP for 30+ minutes, then a 5-minute bar closed back above it on rising volume "
                                   "(short: the reverse), in the direction of the daily trend",
                   "Opening range breakout": "A 5-minute bar closed beyond the first 30 minutes' range after 10:00 ET on "
                                             "1.5x normal volume, in the direction of the daily trend"}

# Share of a normal day's volume traded by each half hour after the open (9:30 ET), median of 21 sessions of
# minute data (SPY, BAC, IBM, AIG; tests/data). Used for relative volume while the day is still going when the
# stock's own 5-minute history isn't loaded: an ESTIMATE, labelled as one.
VOL_CURVE = [0.0, 0.135, 0.231, 0.303, 0.37, 0.446, 0.497, 0.538, 0.6, 0.646, 0.708, 0.757, 0.824, 1.0]


def _f(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _r(x, n=2):
    v = _f(x)
    return None if v is None else round(v, n)


def slip_bps(sym: str) -> float:
    return SLIP_BPS_ETF.get(sym, SLIP_BPS)


# ============================================================================= 1. indicators
def macd(c, fast=12, slow=26, sig=9):
    line = opps.ema(c, fast) - opps.ema(c, slow)
    valid = ~np.isnan(line)
    s = np.full(len(c), np.nan)
    if valid.sum() >= sig:
        first = int(np.argmax(valid))
        s[first:] = opps.ema(line[first:], sig)
    return line, s, line - s


def adx(h, lo, c, n=14):
    h, lo, c = (np.asarray(v, float) for v in (h, lo, c))
    up = np.diff(h, prepend=np.nan)
    dn = -np.diff(lo, prepend=np.nan)
    pdm = np.where((up > dn) & (up > 0), up, 0.0)
    mdm = np.where((dn > up) & (dn > 0), dn, 0.0)
    pc = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum.reduce([h - lo, np.abs(h - pc), np.abs(lo - pc)])
    atr_ = opps.wilder(tr[1:], n)
    pdi = 100 * opps.wilder(pdm[1:], n) / np.where(atr_ > 0, atr_, np.nan)
    mdi = 100 * opps.wilder(mdm[1:], n) / np.where(atr_ > 0, atr_, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        dx = 100 * np.abs(pdi - mdi) / (pdi + mdi)
    dx = np.nan_to_num(dx, nan=0.0)
    a = np.full(len(dx), np.nan)
    start = n - 1 + n - 1
    if len(dx) > start:
        a[start] = dx[n - 1:start + 1].mean()
        for i in range(start + 1, len(dx)):
            a[i] = (a[i - 1] * (n - 1) + dx[i]) / n
    pad = lambda x: np.concatenate([[np.nan], x])  # noqa: E731
    return pad(a), pad(pdi), pad(mdi)


def obv(c, v):
    c, v = np.asarray(c, float), np.asarray(v, float)
    d = np.sign(np.diff(c, prepend=c[0]))
    return np.cumsum(d * v)


def ad_line(h, lo, c, v):
    """Chaikin accumulation/distribution line: volume weighted by where the close sits in the day's range."""
    h, lo, c, v = (np.asarray(x, float) for x in (h, lo, c, v))
    rng = h - lo
    with np.errstate(divide="ignore", invalid="ignore"):
        mfm = np.where(rng > 0, ((c - lo) - (h - c)) / rng, 0.0)
    return np.cumsum(mfm * v)


def cmf(h, lo, c, v, n=20):
    h, lo, c, v = (np.asarray(x, float) for x in (h, lo, c, v))
    rng = h - lo
    with np.errstate(divide="ignore", invalid="ignore"):
        mfv = np.where(rng > 0, ((c - lo) - (h - c)) / rng, 0.0) * v
    out = np.full(len(c), np.nan)
    for i in range(n - 1, len(c)):
        vs = v[i - n + 1:i + 1].sum()
        out[i] = mfv[i - n + 1:i + 1].sum() / vs if vs > 0 else 0.0
    return out


@dataclass
class X:
    """The scanner's indicators (opps.Ind) plus the stock desk's extras, all aligned to the same daily bars."""
    I: opps.Ind
    macd: np.ndarray
    macd_sig: np.ndarray
    macd_hist: np.ndarray
    adx: np.ndarray
    pdi: np.ndarray
    mdi: np.ndarray
    obv: np.ndarray
    ad: np.ndarray
    cmf20: np.ndarray
    ad_hi50: np.ndarray       # highest A/D value of the 50 bars up to and including this one
    ad_lo50: np.ndarray
    hh252: np.ndarray         # highest high of the 252 bars BEFORE this one
    ll252: np.ndarray
    dates: list = field(default_factory=list)


def extended(bars: list[dict]) -> X:
    I = opps.indicators(bars)
    m, s, hst = macd(I.c)
    a, p, mi = adx(I.h, I.l, I.c)
    adl = ad_line(I.h, I.l, I.c, I.v)
    prev = lambda arr: np.concatenate([[np.nan], arr[:-1]])  # noqa: E731
    return X(I, m, s, hst, a, p, mi, obv(I.c, I.v), adl, cmf(I.h, I.l, I.c, I.v),
             opps.rolling_max(adl, 50), opps.rolling_min(adl, 50),
             prev(opps.rolling_max(I.h, 252)), prev(opps.rolling_min(I.l, 252)),
             [bar_date(b) for b in bars])


def bar_date(b) -> str:
    if b.get("date"):
        d = str(b["date"])
        return d if "-" in d else f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    return datetime.fromtimestamp(b["time"], timezone.utc).date().isoformat()


def _ok(*vals):
    return all(v is not None and v == v for v in vals)


def updown_ratio(c, v, i, n=50):
    """Volume on up days / volume on down days over the last n bars."""
    lo = max(1, i - n + 1)
    up = dn = 0.0
    for j in range(lo, i + 1):
        if c[j] > c[j - 1]:
            up += v[j]
        elif c[j] < c[j - 1]:
            dn += v[j]
    return up / dn if dn > 0 else (None if up == 0 else 9.99)


# ============================================================================= 2. market structure
def pivots(h, lo, i, k=3, look=250):
    """Confirmed swing highs/lows up to bar i: a bar whose high (low) is the highest (lowest) of the k bars on each
    side. Only bars at least k bars old can be confirmed. Returns ([(index, price)], [(index, price)])."""
    hi, lw = [], []
    for j in range(max(k, i - look), i - k + 1):
        win_h = h[j - k:j + k + 1]
        win_l = lo[j - k:j + k + 1]
        if h[j] == win_h.max() and (win_h == h[j]).sum() == 1:
            hi.append((j, float(h[j])))
        if lo[j] == win_l.min() and (win_l == lo[j]).sum() == 1:
            lw.append((j, float(lo[j])))
    return hi, lw


def structure(x: X, i: int) -> dict:
    """Trend from swing points (higher highs and higher lows = uptrend), plus a break of structure: the close
    taking out the last swing high in a downtrend (possible bullish trend change) or the last swing low in an
    uptrend (bearish)."""
    I = x.I
    hi, lw = pivots(I.h, I.l, i)
    out = {"swingHighs": [{"date": x.dates[j], "price": round(p, 2)} for j, p in hi[-3:]],
           "swingLows": [{"date": x.dates[j], "price": round(p, 2)} for j, p in lw[-3:]]}
    if len(hi) < 2 or len(lw) < 2:
        out.update({"trend": "unclear", "event": None})
        return out
    hh, hl = hi[-1][1] > hi[-2][1], lw[-1][1] > lw[-2][1]
    lh, ll = hi[-1][1] < hi[-2][1], lw[-1][1] < lw[-2][1]
    trend = "uptrend (higher highs and higher lows)" if hh and hl else \
        "downtrend (lower highs and lower lows)" if lh and ll else "range (no clear sequence)"
    c = float(I.c[i])
    event = None
    if lh and ll and c > hi[-1][1]:
        event = {"kind": "bullish break of structure", "level": round(hi[-1][1], 2),
                 "text": f"closed above the last swing high {hi[-1][1]:.2f} after lower highs: possible trend change up"}
    elif hh and hl and c < lw[-1][1]:
        event = {"kind": "bearish break of structure", "level": round(lw[-1][1], 2),
                 "text": f"closed below the last swing low {lw[-1][1]:.2f} after higher lows: possible trend change down"}
    out.update({"trend": trend, "event": event, "lastSwingHigh": round(hi[-1][1], 2), "lastSwingLow": round(lw[-1][1], 2)})
    return out


def sr_levels(x: X, i: int, n_each=3) -> dict:
    """Support and resistance: swing highs and lows of the last year merged when within half an ATR of each other
    (a merged level is never wider than one ATR).
    Strength = how many swing points touched the level. The nearest few on each side of the price."""
    I = x.I
    a = float(I.atr14[i]) if _ok(I.atr14[i]) else 0.0
    hi, lw = pivots(I.h, I.l, i)
    pts = sorted([p for _, p in hi] + [p for _, p in lw])
    clusters = []
    for p in pts:
        if clusters and a > 0 and p - clusters[-1]["hi"] <= 0.5 * a and p - clusters[-1]["lo"] <= 1.0 * a:
            cl = clusters[-1]
            cl["hi"] = p
            cl["n"] += 1
            cl["sum"] += p
        else:
            clusters.append({"lo": p, "hi": p, "n": 1, "sum": p})
    c = float(I.c[i])
    lv = [{"price": round(cl["sum"] / cl["n"], 2), "touches": cl["n"]} for cl in clusters]
    sup = sorted([v for v in lv if v["price"] < c], key=lambda v: -v["price"])[:n_each]
    res = sorted([v for v in lv if v["price"] > c], key=lambda v: v["price"])[:n_each]
    return {"support": sup, "resistance": res}


def zones(x: X, i: int, look=120) -> list[dict]:
    """Supply and demand zones: the base bar right before an impulsive move (range >= 1.8 ATR, body >= 60% of the
    range). Demand = base before a strong up move, supply = before a strong down move. 'fresh' until price trades
    back into it, 'tested' after, 'broken' once a close goes through the far side. Nearest active zones first."""
    I = x.I
    out = []
    for j in range(max(2, i - look), i + 1):
        a = I.atr14[j - 1]
        if not _ok(a) or a <= 0:
            continue
        rng = I.h[j] - I.l[j]
        body = abs(I.c[j] - I.o[j])
        if rng < 1.8 * a or body < 0.6 * rng:
            continue
        b = j - 1
        if I.h[b] - I.l[b] > 1.2 * a:
            continue
        up = I.c[j] > I.o[j]
        if up:
            z_lo, z_hi = float(I.l[b]), float(max(I.o[b], I.c[b]))
        else:
            z_lo, z_hi = float(min(I.o[b], I.c[b])), float(I.h[b])
        if z_hi <= z_lo:
            continue
        status, test_day = "fresh", None
        for k in range(j + 1, i + 1):
            if up:
                if I.c[k] < z_lo:
                    status = "broken"; break
                if I.l[k] <= z_hi and status == "fresh":
                    status, test_day = "tested", k
            else:
                if I.c[k] > z_hi:
                    status = "broken"; break
                if I.h[k] >= z_lo and status == "fresh":
                    status, test_day = "tested", k
        out.append({"kind": "demand" if up else "supply", "lo": round(z_lo, 2), "hi": round(z_hi, 2), "date": x.dates[b],
                    "status": status, "formedIdx": b, "testIdx": test_day})
    c = float(I.c[i])
    act = [z for z in out if z["status"] != "broken"]
    act.sort(key=lambda z: min(abs(c - z["lo"]), abs(c - z["hi"])))
    return act[:6]


def liquidity(bars: list[dict], x: X, i: int) -> dict:
    """Where stops tend to sit: prior day and prior week high/low, the 52-week high/low, and 'equal highs/lows'
    (two swing points within 0.1 ATR of each other) that a move often runs through."""
    I = x.I
    out = {}
    if i >= 1:
        out["prevDayHigh"], out["prevDayLow"] = round(float(I.h[i - 1]), 2), round(float(I.l[i - 1]), 2)
    # previous ISO week
    wk = lambda d: date.fromisoformat(d).isocalendar()[:2]  # noqa: E731
    this_w = wk(x.dates[i])
    prev = [j for j in range(max(0, i - 15), i + 1) if wk(x.dates[j]) < this_w]
    if prev:
        w = wk(x.dates[prev[-1]])
        idx = [j for j in prev if wk(x.dates[j]) == w]
        out["prevWeekHigh"] = round(float(max(I.h[j] for j in idx)), 2)
        out["prevWeekLow"] = round(float(min(I.l[j] for j in idx)), 2)
    lo = max(0, i - 251)
    out["high52w"], out["low52w"] = round(float(I.h[lo:i + 1].max()), 2), round(float(I.l[lo:i + 1].min()), 2)
    a = float(I.atr14[i]) if _ok(I.atr14[i]) else 0
    hi, lw = pivots(I.h, I.l, i, look=120)
    eqh = [(p1 + p2) / 2 for (_, p1), (_, p2) in zip(hi, hi[1:]) if a and abs(p1 - p2) <= 0.1 * a]
    eql = [(p1 + p2) / 2 for (_, p1), (_, p2) in zip(lw, lw[1:]) if a and abs(p1 - p2) <= 0.1 * a]
    c = float(I.c[i])
    out["equalHighs"] = [round(p, 2) for p in eqh if p > c][-2:]
    out["equalLows"] = [round(p, 2) for p in eql if p < c][-2:]
    return out


def events(x: X, i: int) -> list[dict]:
    """Breakouts, reversals and trend changes on the last completed bar, in words."""
    I = x.I
    c = float(I.c[i])
    out = []

    def add(kind, side, text):
        out.append({"kind": kind, "side": side, "text": text})
    if _ok(I.hh20[i]) and c > I.hh20[i]:
        add("breakout", "long", f"closed above its 20-day high ({I.hh20[i]:.2f})")
    if _ok(I.ll20[i]) and c < I.ll20[i]:
        add("breakdown", "short", f"closed below its 20-day low ({I.ll20[i]:.2f})")
    if _ok(x.hh252[i]) and c > x.hh252[i]:
        add("52-week high", "long", f"new 52-week closing high above {x.hh252[i]:.2f}")
    if _ok(x.ll252[i]) and c < x.ll252[i]:
        add("52-week low", "short", f"new 52-week closing low below {x.ll252[i]:.2f}")
    for j in range(max(1, i - 9), i + 1):
        if _ok(I.sma50[j], I.sma200[j], I.sma50[j - 1], I.sma200[j - 1]):
            if I.sma50[j - 1] <= I.sma200[j - 1] and I.sma50[j] > I.sma200[j]:
                add("trend change", "long", f"50-day average crossed above the 200-day {i - j} day(s) ago (golden cross)")
            if I.sma50[j - 1] >= I.sma200[j - 1] and I.sma50[j] < I.sma200[j]:
                add("trend change", "short", f"50-day average crossed below the 200-day {i - j} day(s) ago (death cross)")
    if _ok(x.macd_hist[i], x.macd_hist[i - 1]):
        if x.macd_hist[i - 1] <= 0 < x.macd_hist[i]:
            add("momentum", "long", "MACD crossed above its signal line")
        if x.macd_hist[i - 1] >= 0 > x.macd_hist[i]:
            add("momentum", "short", "MACD crossed below its signal line")
    if i >= 1 and _ok(I.bbl[i - 1], I.bbl[i]) and I.c[i - 1] < I.bbl[i - 1] and c > I.bbl[i] and c > I.o[i]:
        add("reversal", "long", "closed back inside the lower Bollinger Band on a green day")
    if i >= 1 and _ok(I.bbu[i - 1], I.bbu[i]) and I.c[i - 1] > I.bbu[i - 1] and c < I.bbu[i] and c < I.o[i]:
        add("reversal", "short", "closed back inside the upper Bollinger Band on a red day")
    return out


# ============================================================================= 3. institutional activity (estimates)
def institutional(x: X, i: int) -> dict:
    """Signs of large buyers or sellers, ESTIMATED from daily price and volume (Schwab's API has no trade-by-trade
    data or dark-pool prints). Score -1..+1 from five parts; +0.35 or more = accumulation, -0.35 or less =
    distribution."""
    I = x.I
    if i < 60 or not _ok(I.vavg20[i]) or I.vavg20[i] <= 0:
        return {"label": "unknown", "score": None, "parts": {}, "note": "not enough history"}
    va = float(I.vavg20[i])
    rvol = float(I.v[i] / va)
    clamp = lambda v: max(-1.0, min(1.0, v))  # noqa: E731
    ad_slope = (x.ad[i] - x.ad[i - 20]) / (va * 20)
    obv_slope = (x.obv[i] - x.obv[i - 20]) / (va * 20)
    udr = updown_ratio(I.c, I.v, i, 50)
    acc = dist = 0
    for j in range(i - 24, i + 1):
        chg = I.c[j] / I.c[j - 1] - 1
        if I.v[j] > I.v[j - 1]:
            if chg >= 0.002:
                acc += 1
            elif chg <= -0.002:
                dist += 1
    big_up = big_dn = 0
    for j in range(i - 19, i + 1):
        rng = I.h[j] - I.l[j]
        if _ok(I.vavg20[j]) and I.vavg20[j] > 0 and I.v[j] >= 2 * I.vavg20[j] and rng > 0:
            pos = (I.c[j] - I.l[j]) / rng
            if I.c[j] > I.c[j - 1] and pos >= 0.75:
                big_up += 1
            elif I.c[j] < I.c[j - 1] and pos <= 0.25:
                big_dn += 1
    parts = {"adTrend": clamp(ad_slope * 2), "obvTrend": clamp(obv_slope * 2),
             "upDownVolume": clamp(((udr or 1) - 1) / 0.5), "accDistDays": clamp((acc - dist) / 6),
             "bigVolumeDays": clamp((big_up - big_dn) / 3)}
    score = float(np.mean(list(parts.values())))
    label = "accumulation" if score >= 0.35 else "distribution" if score <= -0.35 else "neutral"
    return {"label": label, "score": round(score, 2), "rvol": round(rvol, 2), "upDownRatio": _r(udr),
            "accDays": acc, "distDays": dist, "bigUpDays": big_up, "bigDownDays": big_dn,
            "cmf20": _r(x.cmf20[i], 3), "parts": {k: round(v, 2) for k, v in parts.items()},
            "note": "estimated from daily price and volume, not actual institutional orders"}


def expected_volume_frac(minutes_since_open: float) -> float:
    """Share of a normal day's volume expected by this many minutes after 9:30 ET (VOL_CURVE, linear in between)."""
    m = max(0.0, min(390.0, minutes_since_open))
    k = m / 30
    lo = int(k)
    if lo >= len(VOL_CURVE) - 1:
        return 1.0
    return VOL_CURVE[lo] + (VOL_CURVE[lo + 1] - VOL_CURVE[lo]) * (k - lo)


def live_rvol(day_volume, avg_volume, minutes_since_open):
    """Today's volume so far against a normal day's volume by this time (estimate from VOL_CURVE)."""
    if not day_volume or not avg_volume or minutes_since_open is None or minutes_since_open < 5:
        return None
    frac = expected_volume_frac(minutes_since_open)
    return round(day_volume / (avg_volume * frac), 2) if frac > 0 else None


def unusual_options(chain_rows: list[dict]) -> dict | None:
    """Option contracts trading more than twice their open interest today (fresh positioning), calls vs puts."""
    if not chain_rows:
        return None
    calls = [r for r in chain_rows if r["side"] == "C"]
    puts = [r for r in chain_rows if r["side"] == "P"]
    vol = lambda rs: sum(r.get("vol") or 0 for r in rs)  # noqa: E731
    hot = [r for r in chain_rows if (r.get("vol") or 0) >= 500 and (r.get("vol") or 0) > 2 * max(r.get("oi") or 0, 1)]
    cv, pv = vol(calls), vol(puts)
    return {"callVolume": cv, "putVolume": pv, "putCallRatio": round(pv / cv, 2) if cv else None,
            "hot": [{"side": r["side"], "strike": r["strike"], "exp": r["exp"], "vol": r.get("vol"), "oi": r.get("oi")}
                    for r in sorted(hot, key=lambda r: -(r.get("vol") or 0))[:6]],
            "note": "contracts trading over 2x their open interest = new positions being opened"}


# ============================================================================= 4. setups
def zone_retest_at(x: X, i: int) -> list[tuple[str, str]]:
    """Long: uptrend (above the 200-day, 20 EMA over 50 EMA), the low of bar i comes into a demand zone that was
    still fresh, and the bar closes above the zone on a green day. Short: the mirror with a supply zone."""
    I = x.I
    if i < 200 or not _ok(I.sma200[i], I.ema20[i], I.ema50[i]):
        return []
    c, o = I.c[i], I.o[i]
    out = []
    up_trend = c > I.sma200[i] and I.ema20[i] > I.ema50[i]
    dn_trend = c < I.sma200[i] and I.ema20[i] < I.ema50[i]
    if not (up_trend or dn_trend):
        return []
    for z in zones(x, i - 1, look=60):          # zones as they stood BEFORE bar i
        if z["status"] != "fresh" or z["formedIdx"] > i - 4:
            continue
        if up_trend and z["kind"] == "demand" and I.l[i] <= z["hi"] and I.l[i] >= z["lo"] - 0.25 * I.atr14[i] \
                and c > z["hi"] and c > o:
            out.append(("Zone retest", "long"))
            break
        if dn_trend and z["kind"] == "supply" and I.h[i] >= z["lo"] and I.h[i] <= z["hi"] + 0.25 * I.atr14[i] \
                and c < z["lo"] and c < o:
            out.append(("Zone retest", "short"))
            break
    return out


def signals(x: X, i: int) -> list[tuple[str, str]]:
    """Every daily setup that fires on the close of bar i: the scanner's five plus the stock desk's two."""
    I = x.I
    out = list(opps.signals_at(I, i))
    if i >= 200 and _ok(I.hh20[i], I.vavg20[i], I.sma50[i], x.ad_hi50[i], x.ad_lo50[i]) and I.vavg20[i] > 0:
        udr = updown_ratio(I.c, I.v, i, 50)
        if I.c[i] > I.hh20[i] and I.v[i] >= 1.5 * I.vavg20[i] and I.c[i] > I.sma50[i] and x.ad[i] >= x.ad_hi50[i] \
                and (udr or 0) > 1.2:
            out.append(("Accumulation breakout", "long"))
        if I.c[i] < I.ll20[i] and I.v[i] >= 1.5 * I.vavg20[i] and I.c[i] < I.sma50[i] and x.ad[i] <= x.ad_lo50[i] \
                and udr is not None and udr < 1 / 1.2:
            out.append(("Accumulation breakout", "short"))
    out += zone_retest_at(x, i)
    return out


def setup_name(setup: str, side: str) -> str:
    if setup == "Zone retest":
        return "Demand zone retest" if side == "long" else "Supply zone retest"
    if setup == "Accumulation breakout" and side == "short":
        return "Distribution breakdown"
    return setup


# ============================================================================= 5. one trade-management rule
def levels(x: X, i: int, side: str, entry: float, setup: str) -> dict:
    """Stop and three targets on the stock. Stop and Target 2 are the setup's own ATR multiples (the backtested
    levels); Target 1 = 1R (or halfway to Target 2 when Target 2 is under 1R); Target 3 = the 60-day extreme beyond
    Target 2, else 1.5x Target 2's distance."""
    sm, tm, hold = SETUPS[setup]
    I = x.I
    a = float(I.atr14[i])
    sgn = 1 if side == "long" else -1
    stop = entry - sgn * sm * a
    t1 = entry + sgn * sm * a
    t2 = entry + sgn * tm * a
    lo = max(0, i - 60)
    ext = float(np.max(I.h[lo:i + 1])) if sgn > 0 else float(np.min(I.l[lo:i + 1]))
    t3 = ext if (ext - t2) * sgn > 0.25 * a else entry + sgn * 1.5 * tm * a
    if (t2 - t1) * sgn <= 0:
        t1 = entry + sgn * 0.5 * tm * a
    return {"stop": stop, "t1": t1, "t2": t2, "t3": t3, "atr": a, "holdDays": hold}


EXIT_RULES = {"single": "One exit: the whole position at the stop, Target 2 or the time stop (tested best)",
              "thirds": "Scale out: a third at Target 1 (stop to break-even), a third at Target 2, the rest at Target 3"}


def walk(entry, stop, t1, t2, t3, side, bars_after, hold, fill_open_first=False, rule="single") -> dict:
    """Trade one position bar by bar with the desk's rule. bars_after: bars from the first bar the position is
    held (for a next-open entry, the entry bar itself). Returns {"done", "legs": [(fraction, price, bar n, how)],
    "left", "hit1", "hit2", "stopNow"}. A bar is never 'done' early: with fewer than `hold` bars and no full exit,
    the trade is still open."""
    sgn = 1 if side == "long" else -1
    left, legs = 1.0, []
    hit1 = hit2 = False
    cur_stop = stop
    if rule == "single":
        for n, b in enumerate(bars_after[:hold], 1):
            o, h, lo = b["open"], b["high"], b["low"]
            adverse, fav = (lo, h) if sgn > 0 else (h, lo)
            if not (n == 1 and fill_open_first):
                if (o - stop) * sgn <= 0:
                    legs.append((1.0, o, n, "stop (gap)")); left = 0; break
                if (o - t2) * sgn >= 0:
                    legs.append((1.0, o, n, "target (gap)")); left = 0; hit1 = hit2 = True; break
            if (adverse - stop) * sgn <= 0:
                legs.append((1.0, stop, n, "stop")); left = 0; break
            if (fav - t2) * sgn >= 0:
                legs.append((1.0, t2, n, "target 2")); left = 0; hit1 = hit2 = True; break
            if (fav - t1) * sgn >= 0:
                hit1 = True
        else:
            if len(bars_after) >= hold:
                legs.append((1.0, bars_after[hold - 1]["close"], hold, "time stop")); left = 0
        return {"done": left <= 1e-9, "legs": legs, "left": left, "hit1": hit1, "hit2": hit2, "stopNow": stop}
    for n, b in enumerate(bars_after[:hold], 1):
        o, h, lo, cl = b["open"], b["high"], b["low"], b["close"]
        adverse, fav = (lo, h) if sgn > 0 else (h, lo)
        if not (n == 1 and fill_open_first):
            if (o - cur_stop) * sgn <= 0:
                legs.append((left, o, n, "stop (gap)" if not hit1 else "break-even stop (gap)")); left = 0; break
        if (adverse - cur_stop) * sgn <= 0:
            legs.append((left, cur_stop, n, "stop" if not hit1 else "break-even stop")); left = 0; break
        if not hit1 and (fav - t1) * sgn >= 0:
            px = o if (n > 1 or not fill_open_first) and (o - t1) * sgn >= 0 else t1
            legs.append((1 / 3, px, n, "target 1")); left -= 1 / 3; hit1 = True; cur_stop = entry
        if hit1 and not hit2 and (fav - t2) * sgn >= 0:
            legs.append((1 / 3, t2, n, "target 2")); left -= 1 / 3; hit2 = True
        if hit2 and (fav - t3) * sgn >= 0:
            legs.append((left, t3, n, "target 3")); left = 0; break
    else:
        if len(bars_after) >= hold and left > 1e-9:
            legs.append((left, bars_after[hold - 1]["close"], hold, "time stop")); left = 0
    return {"done": left <= 1e-9, "legs": legs, "left": left, "hit1": hit1, "hit2": hit2, "stopNow": cur_stop}


def r_of(legs, entry, risk, side, slip=SLIP_BPS) -> tuple[float, float]:
    """(gross R, R after costs) of the exits taken so far. Costs: slip bps of the price on the entry and on each
    exit, in R."""
    sgn = 1 if side == "long" else -1
    gross = sum(f * (px - entry) * sgn / risk for f, px, _, _ in legs)
    done = sum(f for f, *_ in legs)
    cost = slip / 1e4 * (entry * done + sum(f * px for f, px, _, _ in legs)) / risk
    return gross, gross - cost


def simulate(x: X, i: int, side: str, setup: str, slip=SLIP_BPS, rule="single"):
    """Backtest one signal on bar i: enter at the next bar's open, levels from that price and bar i's ATR, then
    walk(). Returns (R after costs, exit bar index, how) or None when the trade hasn't finished."""
    I = x.I
    if i + 1 >= len(I.c):
        return None
    e = float(I.o[i + 1])
    lv = levels(x, i, side, e, setup)
    risk = abs(e - lv["stop"])
    if risk <= 0 or e <= 0:
        return None
    seq = [{"open": float(I.o[j]), "high": float(I.h[j]), "low": float(I.l[j]), "close": float(I.c[j])}
           for j in range(i + 1, min(len(I.c), i + 1 + lv["holdDays"]))]
    w = walk(e, lv["stop"], lv["t1"], lv["t2"], lv["t3"], side, seq, lv["holdDays"], fill_open_first=True, rule=rule)
    if not w["done"]:
        return None
    _, net = r_of(w["legs"], e, risk, side, slip)
    last_n = max(n for _, _, n, _ in w["legs"])
    return net, i + last_n, w["legs"][-1][3]


def backtest(bars: list[dict], years: int = 5, x: X | None = None, sym: str = "", rule="single") -> dict:
    """{(setup, side): stats with "outcomes": [(R after costs, days held)]} on the stock's own daily history,
    non-overlapping trades per setup and side."""
    x = x or extended(bars)
    n = len(x.I.c)
    start = max(200, n - years * 252)
    busy, trades = {}, {}
    s = slip_bps(sym)
    for i in range(start, n - 1):
        for setup, side in signals(x, i):
            k = (setup, side)
            if busy.get(k, -1) >= i:
                continue
            res = simulate(x, i, side, setup, s, rule)
            if res is None:
                continue
            R, j, how = res
            busy[k] = j
            trades.setdefault(k, []).append((float(R), how, i, j - i))
    out = {}
    for k, ts in trades.items():
        out[k] = opps.stats([t[0] for t in ts])
        out[k]["outcomes"] = [(round(t[0], 4), int(t[3])) for t in ts]
    return out


def load_backtest(path) -> dict:
    try:
        d = json.loads(Path(path).read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def load_prior(path, rule="single") -> dict:
    """The long-run record of each setup with this exit rule (research/backtest_stocks.py, 1998-2021)."""
    try:
        d = load_backtest(path)
        return {(k.split(" | ")[0], k.split(" | ")[1]): v for k, v in (d.get("prior") or {}).get(rule, {}).items()}
    except (OSError, ValueError, IndexError):
        return {}


def pool(universe_bt: dict, prior: dict) -> dict:
    """Every scanned stock's own trades (already after costs) blended with the long-run prior, then the app's one
    standard of evidence (evidence.verdict / paper_eligible)."""
    return dsk.pool_evidence(universe_bt, cost_r=0.0, prior=prior)


def evidence_state(pooled: dict, key) -> tuple[str, str]:
    """'tradeable' | 'building' (not enough yet) | 'losing'."""
    p = pooled.get(key)
    if not p or p["n"] < ev.PAPER_MIN_N:
        return "building", f"only {p['n'] if p else 0} past trades of this setup (needs {ev.PAPER_MIN_N})"
    if p.get("v") == "losing" or p["exp"] <= 0:
        return "losing", f"loses on average after costs ({p['exp']:+.2f}R over {p['n']} trades)"
    if p["t"] < ev.PAPER_MIN_T:
        return "building", f"positive but not yet clear ({p['exp']:+.2f}R, t = {p['t']:.1f} over {p['n']} trades)"
    tag = "proven" if p.get("v") == "proven" else "positive, not proven"
    return "tradeable", f"{p['exp']:+.2f}R per trade after costs over {p['n']} trades (t = {p['t']:.1f}; {tag})"


# ============================================================================= 6. technical read of one stock
def strength(x: X, i: int, rs, inst: dict, st: dict) -> dict:
    """Technical strength for each direction, 0-100: trend 25, momentum 20, RSI/MACD 15, volume 20, structure 20.
    Ranking points for comparing stocks, NOT a probability."""
    I = x.I
    c = float(I.c[i])
    out = {}
    for side in ("long", "short"):
        g = 1 if side == "long" else -1
        pts = {}
        tr = 0
        for ma, w in ((I.sma20[i], 5), (I.sma50[i], 6), (I.sma200[i], 7)):
            if _ok(ma):
                tr += w if (c - ma) * g > 0 else 0
        if _ok(I.sma50[i], I.sma200[i]) and (I.sma50[i] - I.sma200[i]) * g > 0:
            tr += 4
        if _ok(x.adx[i]) and x.adx[i] >= 20 and _ok(x.pdi[i], x.mdi[i]) and (x.pdi[i] - x.mdi[i]) * g > 0:
            tr += 3
        pts["trend"] = tr
        mom = 0.0
        if rs is not None:
            mom += max(0.0, min(10.0, 10 * rs * g / 0.10))
        else:
            mom += 5
        if i >= 20:
            roc = c / I.c[i - 20] - 1
            mom += max(0.0, min(10.0, 10 * roc * g / 0.08))
        pts["momentum"] = round(mom, 1)
        osc = 0.0
        r = I.rsi14[i]
        if _ok(r):
            osc += 7 if (g > 0 and 50 <= r <= 70) or (g < 0 and 30 <= r <= 50) else 3 if (r - 50) * g > 0 else 0
        if _ok(x.macd_hist[i], x.macd[i]):
            osc += (4 if x.macd_hist[i] * g > 0 else 0) + (4 if x.macd[i] * g > 0 else 0)
        pts["rsiMacd"] = osc
        vol = 0.0
        if inst.get("score") is not None:
            vol += max(0.0, 14 * inst["score"] * g)
        rv = inst.get("rvol")
        chg = c / I.c[i - 1] - 1 if i else 0
        if rv and rv >= 1.3 and chg * g > 0:
            vol += 6
        pts["volume"] = round(min(20.0, vol), 1)
        sv = 0.0
        t = st.get("trend") or ""
        if (g > 0 and t.startswith("uptrend")) or (g < 0 and t.startswith("downtrend")):
            sv += 14
        elif t.startswith("range"):
            sv += 5
        e = st.get("event")
        if e and (("bullish" in e["kind"]) == (g > 0)):
            sv += 6
        pts["structure"] = min(20.0, sv)
        out[side] = {"score": round(sum(pts.values()), 1), "parts": pts}
    return out


def technicals(bars: list[dict], x: X, spy_bars=None) -> dict:
    """The full read of one stock on its last completed bar."""
    I = x.I
    i = len(I.c) - 1
    c = float(I.c[i])
    rs = dsk.rel_strength(bars, spy_bars) if spy_bars else None
    tsc, tlabel = dsk.trend_score(c, I.sma20[i], I.sma50[i], I.sma200[i]) if _ok(I.sma200[i]) else (0, "unknown")
    st = structure(x, i)
    inst = institutional(x, i)
    macd_state = None
    if _ok(x.macd_hist[i]):
        k = 0
        while k < 30 and i - k - 1 >= 0 and _ok(x.macd_hist[i - k - 1]) and np.sign(x.macd_hist[i - k - 1]) == np.sign(x.macd_hist[i]):
            k += 1
        macd_state = ("above" if x.macd_hist[i] > 0 else "below") + f" signal for {k + 1} day(s)"
    return {
        "date": x.dates[i], "close": round(c, 2), "chg1d": _r(c / I.c[i - 1] - 1, 4) if i else None,
        "chg5d": _r(c / I.c[i - 5] - 1, 4) if i >= 5 else None, "chg21d": _r(c / I.c[i - 21] - 1, 4) if i >= 21 else None,
        "trend": {"score": tsc, "label": tlabel, "sma20": _r(I.sma20[i]), "sma50": _r(I.sma50[i]), "sma200": _r(I.sma200[i]),
                  "ema20": _r(I.ema20[i]), "adx": _r(x.adx[i], 1), "plusDI": _r(x.pdi[i], 1), "minusDI": _r(x.mdi[i], 1)},
        "rsi14": _r(I.rsi14[i], 1), "rsi2": _r(I.rsi2[i], 1),
        "macd": {"line": _r(x.macd[i], 3), "signal": _r(x.macd_sig[i], 3), "hist": _r(x.macd_hist[i], 3), "state": macd_state},
        "atr": _r(I.atr14[i]), "atrPct": _r(I.atr14[i] / c, 4) if _ok(I.atr14[i]) else None,
        "bollinger": {"upper": _r(I.bbu[i]), "lower": _r(I.bbl[i])},
        "momentum": {"roc20": _r(c / I.c[i - 20] - 1, 4) if i >= 20 else None, "roc63": _r(c / I.c[i - 63] - 1, 4) if i >= 63 else None,
                     "rsVsSpy63": rs},
        "volume": {"last": int(I.v[i]), "avg20": int(I.vavg20[i]) if _ok(I.vavg20[i]) else None,
                   "rvol": _r(I.v[i] / I.vavg20[i]) if _ok(I.vavg20[i]) and I.vavg20[i] > 0 else None,
                   "dollarAvg20": round(float(np.mean([b["close"] * (b.get("volume") or 0) for b in bars[-20:]])))},
        "structure": st, "sr": sr_levels(x, i), "zones": [{k: v for k, v in z.items() if k not in ("formedIdx", "testIdx")}
                                                         for z in zones(x, i)],
        "liquidity": liquidity(bars, x, i), "events": events(x, i), "institutional": inst,
        "strength": strength(x, i, rs, inst, st),
    }


# ============================================================================= 7. intraday (5-minute bars)
def _et_minutes(ts, tz):
    d = datetime.fromtimestamp(ts, tz)
    return d.date().isoformat(), d.hour * 60 + d.minute - 570


def intraday(bars5: list[dict], tz, now_ts=None, daily_avg_vol=None) -> dict:
    """Today's VWAP, opening range, relative volume by time of day (from the stock's own previous sessions in the
    data) and the intraday setups, on CLOSED 5-minute bars only. bars5: regular-session 5-minute bars, several days."""
    now_ts = now_ts or time.time()
    days: dict = {}
    for b in bars5:
        d, m = _et_minutes(b["time"], tz)
        if 0 <= m < 390:
            days.setdefault(d, []).append((m, b))
    if not days:
        return {"ok": False, "why": "no 5-minute bars"}
    today = max(days)
    rows = [b for m, b in sorted(days[today], key=lambda t: t[0]) if b["time"] + 300 <= now_ts]    # closed bars
    if not rows:
        return {"ok": False, "why": "no closed 5-minute bar yet today", "day": today}
    gaps = [rows[k + 1]["time"] - rows[k]["time"] for k in range(len(rows) - 1)]
    first_m = _et_minutes(rows[0]["time"], tz)[1]
    if (gaps and max(gaps) > INTRADAY_GAP_MAX) or first_m > 15:
        return {"ok": False, "day": today, "why": f"today's 5-minute bars have a gap of {max(gaps + [first_m * 60]) // 60} minutes"}
    pv = vv = 0.0
    vwap = []
    for b in rows:
        tp = (b["high"] + b["low"] + b["close"]) / 3
        pv += tp * (b.get("volume") or 0)
        vv += b.get("volume") or 0
        vwap.append(pv / vv if vv > 0 else tp)
    orb = rows[:6]
    or_hi, or_lo = max(b["high"] for b in orb), min(b["low"] for b in orb)
    last_m = _et_minutes(rows[-1]["time"], tz)[1] + 5
    cum_today = sum(b.get("volume") or 0 for b in rows)
    prev_cum = []
    for d in sorted(days):
        if d == today:
            continue
        prev_cum.append(sum((b.get("volume") or 0) for m, b in days[d] if m < last_m))
    prev_cum = prev_cum[-10:]
    rvol, rvol_src = None, None
    if len(prev_cum) >= 3 and np.mean(prev_cum) > 0:
        rvol, rvol_src = round(cum_today / float(np.mean(prev_cum)), 2), f"vs the same time on the last {len(prev_cum)} sessions"
    elif daily_avg_vol:
        rvol, rvol_src = live_rvol(cum_today, daily_avg_vol, last_m), "estimated from a typical intraday volume curve"
    c = rows[-1]["close"]
    out = {"ok": True, "day": today, "bars": len(rows), "last": round(c, 2), "lastBarEnds": last_m,
           "vwap": round(vwap[-1], 2), "aboveVwap": c > vwap[-1], "orHigh": round(or_hi, 2), "orLow": round(or_lo, 2),
           "orComplete": len(rows) >= 6, "dayHigh": round(max(b["high"] for b in rows), 2),
           "dayLow": round(min(b["low"] for b in rows), 2), "rvol": rvol, "rvolSource": rvol_src,
           "vwapSeries": [{"time": b["time"], "value": round(v, 4)} for b, v in zip(rows, vwap)]}
    out["setups"] = intraday_setups(rows, vwap, or_hi, or_lo, tz)
    return out


def intraday_setups(rows, vwap, or_hi, or_lo, tz) -> list[dict]:
    """VWAP reclaim and opening-range breakout on the last closed bar. Stops: VWAP reclaim = below the lowest low
    of the bars under VWAP; ORB = the middle of the opening range. Targets 1R / 2R / 3R; exit by 15:55 ET."""
    out = []
    n = len(rows)
    if n < 8:
        return out
    b = rows[-1]
    m = _et_minutes(b["time"], tz)[1]
    if m > 360:                         # no new intraday trades in the last 25 minutes
        return out
    vols = [r.get("volume") or 0 for r in rows]
    avgv = float(np.mean(vols[-13:-1])) if n > 2 else 0
    rising = avgv > 0 and vols[-1] >= 1.2 * avgv
    below = [k for k in range(n - 7, n - 1) if rows[k]["close"] < vwap[k]]
    above = [k for k in range(n - 7, n - 1) if rows[k]["close"] > vwap[k]]
    if len(below) == 6 and b["close"] > vwap[-1] and rising:
        stop = min(r["low"] for r in rows[n - 7:])
        out.append({"setup": "VWAP reclaim", "side": "long", "entry": b["close"], "stop": stop})
    if len(above) == 6 and b["close"] < vwap[-1] and rising:
        stop = max(r["high"] for r in rows[n - 7:])
        out.append({"setup": "VWAP reclaim", "side": "short", "entry": b["close"], "stop": stop})
    if m >= 30 and n > 6:
        big = avgv > 0 and vols[-1] >= 1.5 * avgv
        prev_in = rows[-2]["close"] <= or_hi and rows[-2]["close"] >= or_lo
        mid = (or_hi + or_lo) / 2
        if prev_in and b["close"] > or_hi and big:
            out.append({"setup": "Opening range breakout", "side": "long", "entry": b["close"], "stop": mid})
        if prev_in and b["close"] < or_lo and big:
            out.append({"setup": "Opening range breakout", "side": "short", "entry": b["close"], "stop": mid})
    for s in out:
        r = abs(s["entry"] - s["stop"])
        g = 1 if s["side"] == "long" else -1
        s.update({"t1": s["entry"] + g * r, "t2": s["entry"] + g * 2 * r, "t3": s["entry"] + g * 3 * r,
                  "barTime": b["time"], "why": INTRADAY_SETUPS[s["setup"]]})
        for k in ("entry", "stop", "t1", "t2", "t3"):
            s[k] = round(s[k], 2)
    return [s for s in out if abs(s["entry"] - s["stop"]) > 0.0005 * s["entry"]]


# ============================================================================= 8. data gate
def quote_state(q: dict | None, in_session: bool, now_ts: float, demo=False) -> dict:
    """'live' | 'stale' | 'delayed' | 'closed' | 'missing' | 'demo' for one stock's quote."""
    if demo:
        return {"state": "demo", "ageSec": None}
    if not q or not q.get("price"):
        return {"state": "missing", "ageSec": None}
    age = None
    if q.get("quoteTime"):
        age = max(0, round(now_ts - q["quoteTime"] / 1000))
    if q.get("delayed"):
        return {"state": "delayed", "ageSec": age}
    if in_session and (age is None or age > STALE_QUOTE_SECONDS):
        return {"state": "stale", "ageSec": age}
    return {"state": "live" if in_session else "closed", "ageSec": age}


def history_ok(bars: list[dict], expected_last: str | None) -> tuple[bool, str]:
    if not bars or len(bars) < MIN_BARS:
        return False, f"only {len(bars or [])} daily bars (needs {MIN_BARS})"
    if expected_last and bar_date(bars[-1]) < expected_last:
        return False, f"daily history ends {bar_date(bars[-1])}, the last session was {expected_last}"
    closes_ = [b["close"] for b in bars[-260:]]
    if any((c or 0) <= 0 for c in closes_):
        return False, "bad prices in the daily history"
    return True, ""


def forming_bars(bars: list[dict], q: dict) -> list[dict] | None:
    """Completed bars plus today's bar so far, from the live quote (open, high, low, last, volume). None when the
    quote doesn't carry the day's open/high/low."""
    if not q or not all(q.get(k) for k in ("open", "high", "low", "price")):
        return None
    return bars + [{"time": int(time.time()), "open": q["open"], "high": max(q["high"], q["price"]),
                    "low": min(q["low"], q["price"]), "close": q["price"], "volume": q.get("volume") or 0}]


# ============================================================================= 9. score, size, picks
@dataclass
class Score:
    parts: dict = field(default_factory=dict)

    def add(self, name, pts, max_pts, why):
        self.parts[name] = {"points": round(pts, 1), "max": max_pts, "why": why}

    @property
    def total(self):
        return round(sum(p["points"] for p in self.parts.values()), 1)


def confidence(evid: dict, pooled_key: dict, market: dict, side: str, rs, tech: dict, rr2) -> Score:
    """0-100 with every part shown. The measured record carries the most weight because it is the only part with
    a track record; the rest ranks trades that all passed the same gates."""
    sc = Score()
    exp, t = evid["exp"], pooled_key["t"]
    sc.add("Evidence", min(35, max(0, 35 * min(1, exp / 0.15) * min(1, t / 3))), 35,
           f"{exp:+.2f}R per trade after costs expected (this stock's own record weighted {evid['weightOwn']:.0%}); pooled t = {t:.1f}")
    long_ = side == "long"
    align = (market.get("bias") == "CALLS") if long_ else (market.get("bias") == "PUTS")
    sc.add("Market", 15 if align else 6 if (long_ and market.get("allowLong")) else 0, 15,
           f"market verdict {market.get('bias')} (score {market.get('score', 0):+.1f})")
    st = (tech.get("strength") or {}).get(side) or {}
    tr = (st.get("parts") or {}).get("trend", 0)
    sc.add("Trend", 15 * tr / 25, 15, f"{tech['trend']['label']}, ADX {tech['trend'].get('adx')}")
    if rs is not None:
        r = rs if long_ else -rs
        sc.add("Relative strength", max(0, min(10, 10 * r / 0.10)), 10, f"{rs:+.1%} vs SPY over 3 months")
    else:
        sc.add("Relative strength", 5, 10, "is the benchmark itself")
    inst = tech.get("institutional") or {}
    g = 1 if long_ else -1
    sc.add("Volume", max(0, min(10, 10 * (inst.get("score") or 0) * g / 0.6)), 10,
           f"institutional volume read: {inst.get('label')} ({inst.get('score')})")
    rr = rr2 or 0
    sc.add("Reward/risk", max(0, min(15, 15 * (rr - 0.8) / 1.2)), 15, f"Target 2 pays {rr:.2f}x the risk after costs")
    return sc


def size_shares(entry, stop, account, risk_pct, open_risk=0.0, max_heat_pct=6.0, max_pos_pct=25.0, slip=SLIP_BPS) -> dict:
    """Shares so a stop-out loses at most risk_pct of the account (with slippage), total open risk stays under
    max_heat_pct, and the position is no more than max_pos_pct of the account."""
    per = abs(entry - stop) + entry * 2 * slip / 1e4
    if not account or per <= 0:
        return {"shares": 0, "why": "account size not set"}
    budget = account * risk_pct / 100
    heat_left = max(0.0, account * max_heat_pct / 100 - open_risk)
    by_risk = int(min(budget, heat_left) // per)
    by_cap = int(account * max_pos_pct / 100 // entry)
    n = max(0, min(by_risk, by_cap))
    why = f"{n} shares x ${per:,.2f} risk = ${n * per:,.0f} ({n * per / account:.2%} of ${account:,.0f})"
    if by_cap < by_risk:
        why += f"; capped at {max_pos_pct:.0f}% of the account (${n * entry:,.0f})"
    if n == 0:
        why = "one share risks more than the room left" if heat_left < per else "position cap too small for one share"
    return {"shares": n, "riskPerShare": round(per, 4), "riskDollars": round(n * per, 2), "value": round(n * entry, 2),
            "budget": round(budget, 2), "heatLeft": round(heat_left, 2), "why": why}


def rr_after_costs(entry, stop, tgt, slip=SLIP_BPS):
    risk = abs(entry - stop) + entry * 2 * slip / 1e4
    gain = abs(tgt - entry) - (entry + tgt) * slip / 1e4
    return round(gain / risk, 2) if risk > 0 else None


def trading_days_ahead(day_iso: str, n: int) -> str:
    d = date.fromisoformat(day_iso)
    k = 0
    while k < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            k += 1
    return d.isoformat()


def evaluate(universe: dict, market: dict, risk: dict, prior: dict, *, in_session: bool, now_ts: float,
             today: str, expected_last: str | None = None, chain_fn=None, positions: list | None = None,
             demo=False, max_picks=MAX_PICKS, held: set | None = None, rule="single") -> dict:
    """The stock desk for one moment.
    universe: {symbol: {"bars": completed daily bars, "quote": {...} | None, "intraday": intraday() | None,
                        "sector": str | None}} (must include SPY for relative strength)
    market:   desk.market_snapshot() output (bias, allowLong, allowShort, ...)
    risk:     {"account", "riskPct", "maxHeatPct", "maxPositions", "maxPositionPct", "allowShorts"}
    chain_fn: symbol -> Schwab chain (only for trades that pass the price gates: earnings/event check and the
              options comparison); None = skip both, and say so on the ticket
    Returns {"picks", "oversize", "developing", "losing", "rejected", "rows", "evidence", "noTrade"}."""
    positions = positions or []
    held = set(held or set())
    spy = (universe.get("SPY") or {}).get("bars")
    xs, bts, techs = {}, {}, {}
    for sym, u in universe.items():
        bars = u.get("bars") or []
        if len(bars) < MIN_BARS:
            continue
        x = u.get("x") or extended(bars)
        xs[sym] = x
        bts[sym] = u.get("bt") if u.get("bt") is not None else backtest(bars, x=x, sym=sym, rule=rule)
        techs[sym] = u.get("tech") or technicals(bars, x, spy)
    pooled = pool(bts, prior)
    rejected, cands, developing, losing, rows = [], [], [], [], []
    open_risk = sum(max(0.0, p.get("risk") or 0) for p in positions)
    n_open = len({p["underlying"] for p in positions})

    def reject(sym, setup, side, why, stage):
        rejected.append({"symbol": sym, "setup": setup_name(setup, side), "side": side, "reason": why, "stage": stage})

    for sym, u in universe.items():
        bars = u.get("bars") or []
        q = u.get("quote")
        qs = quote_state(q, in_session, now_ts, demo)
        hok, hwhy = history_ok(bars, expected_last)
        row = {"symbol": sym, "sector": u.get("sector"), "quote": {k: q.get(k) for k in ("price", "chgPct", "volume", "bid", "ask")} if q else None,
               "data": {**qs, "history": "ok" if hok else hwhy}, "setups": []}
        rows.append(row)
        if sym not in xs:
            row["blocked"] = hwhy or "not enough history"
            continue
        x, tech = xs[sym], techs[sym]
        row["tech"] = {k: tech[k] for k in ("date", "close", "chg1d", "chg5d", "chg21d", "trend", "rsi14", "macd", "atr", "atrPct",
                                            "momentum", "volume", "institutional", "strength", "events")}
        row["tech"]["structure"] = {k: tech["structure"].get(k) for k in ("trend", "event")}
        row["tech"]["sr"] = tech["sr"]
        I = x.I
        i = len(I.c) - 1
        price = (q or {}).get("price") if qs["state"] in ("live", "closed", "demo") else None
        if demo:
            price = float(I.c[i])
        ok_liq, liq_why = opps.liquid(bars)
        if u.get("intraday") and u["intraday"].get("ok"):
            row["intraday"] = {k: u["intraday"].get(k) for k in ("vwap", "aboveVwap", "orHigh", "orLow", "rvol", "rvolSource", "last")}
        elif q and q.get("volume") and in_session and tech["volume"]["avg20"]:
            row["liveRvol"] = live_rvol(q["volume"], tech["volume"]["avg20"], u.get("minutesSinceOpen"))
        sigs = signals(x, i)
        sides = {sd for _, sd in sigs}
        data_bad = None
        if not hok:
            data_bad = hwhy
        elif qs["state"] in ("stale", "delayed", "missing") and (in_session or qs["state"] == "delayed"):
            data_bad = {"stale": f"quote is {qs['ageSec']}s old (over {STALE_QUOTE_SECONDS // 60} minutes)",
                        "delayed": "Schwab marks this quote delayed", "missing": "no quote from Schwab"}[qs["state"]]
        for setup, side in sigs:
            key = (setup, side)
            name = setup_name(setup, side)
            est, etxt = evidence_state(pooled, key)
            item = {"symbol": sym, "setup": name, "setupKey": setup, "side": side, "evidence": etxt, "evidenceState": est}
            if est == "losing":
                item["status"] = "losing"
                row["setups"].append(item); losing.append(item)
                reject(sym, setup, side, etxt, "evidence"); continue
            if est == "building":
                item["status"] = "developing"
                item["developingWhy"] = "evidence still building: " + etxt
                lv = levels(x, i, side, price or float(I.c[i]), setup)
                item["levels"] = {k: round(v, 2) for k, v in lv.items() if k in ("stop", "t1", "t2", "t3")}
                row["setups"].append(item); developing.append(item)
                reject(sym, setup, side, etxt, "evidence"); continue
            item["status"] = "blocked"
            row["setups"].append(item)
            long_ = side == "long"
            why = None
            stage = None
            if data_bad:
                why, stage = data_bad, "data"
            elif not ok_liq:
                why, stage = liq_why, "liquidity"
            elif len(sides) > 1:
                why, stage = "buy and sell signals on the same stock today", "conflict"
            elif not long_ and not risk.get("allowShorts", True):
                why, stage = "short-sale picks are turned off in the settings", "settings"
            elif not (market.get("allowLong") if long_ else market.get("allowShort")):
                why, stage = f"market verdict is {market.get('bias')}", "market"
            if why is None:
                rs = tech["momentum"]["rsVsSpy63"] if sym != "SPY" else None
                if rs is not None and ((rs <= 0) if long_ else (rs >= 0)):
                    why, stage = f"{'lagging' if long_ else 'leading'} SPY by {abs(rs):.1%} over 3 months", "relative strength"
            if why is None and sym in held:
                why, stage = "you already hold it (stock book or Schwab shares)", "portfolio"
            if why is None and in_session and not demo and not price:
                why, stage = "no live price: the entry can't be checked", "data"
            if why is None:
                px = price or float(I.c[i])
                a = float(I.atr14[i])
                moved = (px - I.c[i]) * (1 if long_ else -1)
                lv0 = levels(x, i, side, float(I.c[i]), setup)
                if moved > ENTRY_MAX_ATR * a:
                    why, stage = f"entry missed: already {moved / a:.1f} ATR past the signal close", "entry"
                elif (px - lv0["stop"]) * (1 if long_ else -1) <= 0:
                    why, stage = "already through the stop", "entry"
            if why:
                item["blockedWhy"] = why
                reject(sym, setup, side, why, stage); continue
            px = price or float(I.c[i])
            lv = levels(x, i, side, px, setup)
            evid = dsk.shrink(bts[sym].get(key), pooled[key])
            rr2 = rr_after_costs(px, lv["stop"], lv["t2"], slip_bps(sym))
            sc = confidence(evid, pooled[key], market, side, tech["momentum"]["rsVsSpy63"] if sym != "SPY" else None, tech, rr2)
            item["status"] = "candidate"
            cands.append({"symbol": sym, "setup": setup, "side": side, "price": px, "lv": lv, "x": x, "i": i, "tech": tech,
                          "evid": evid, "pooled": pooled[key], "evText": etxt, "score": sc, "confidence": sc.total,
                          "priceSrc": "demo" if demo else ("live" if in_session else "close"), "item": item})
        # forming: setups that would fire if today closed here (in the session, with a live quote)
        if in_session and not demo and qs["state"] == "live" and hok:
            fb = forming_bars(bars, q)
            if fb:
                xf = extended(fb)
                done = {(s, sd) for s, sd in sigs}
                for setup, side in signals(xf, len(fb) - 1):
                    if (setup, side) in done:
                        continue
                    est, etxt = evidence_state(pooled, (setup, side))
                    if est == "losing":
                        continue
                    lv = levels(xf, len(fb) - 1, side, q["price"], setup)
                    item = {"symbol": sym, "setup": setup_name(setup, side), "setupKey": setup, "side": side, "status": "developing",
                            "developingWhy": "forming on today's bar: it is confirmed only if the stock closes like this",
                            "evidence": etxt, "evidenceState": est, "forming": True,
                            "levels": {k: round(v, 2) for k, v in lv.items() if k in ("stop", "t1", "t2", "t3")}}
                    row["setups"].append(item); developing.append(item)
        # intraday setups: always developing (paper only) until they have their own record
        for s in ((u.get("intraday") or {}).get("setups") or []):
            if data_bad:
                continue
            item = {"symbol": sym, "setup": s["setup"], "setupKey": s["setup"], "side": s["side"], "status": "developing",
                    "developingWhy": "intraday setup: paper-traded until it has 30 results of its own", "intraday": True,
                    "levels": {k: s[k] for k in ("entry", "stop", "t1", "t2", "t3")}, "why": s["why"], "barTime": s["barTime"]}
            row["setups"].append(item); developing.append(item)
        if data_bad:
            row["blocked"] = data_bad

    # event check + options comparison, only for what survived (chains are the expensive part)
    priced = []
    for c in sorted(cands, key=lambda c: -c["confidence"]):
        sym, side, lv, px = c["symbol"], c["side"], c["lv"], c["price"]
        warns = []
        chain = None
        if chain_fn:
            try:
                chain = chain_fn(sym)
            except Exception as e:  # noqa: BLE001
                warns.append(f"option chain unavailable ({str(e)[:60]}): earnings date not checked")
        elif not chain_fn:
            warns.append("earnings date not checked (no option data)")
        ev_by = None
        if chain:
            ev_by = event_date(chain, px)
        size_mult = 1.0
        if ev_by:
            if ev_by <= trading_days_ahead(today, EVENT_WITHHOLD_DAYS):
                c["item"]["status"] = "blocked"
                c["item"]["blockedWhy"] = f"earnings/event priced in by {ev_by}: too close to enter"
                reject(sym, c["setup"], side, c["item"]["blockedWhy"], "event"); continue
            if ev_by <= trading_days_ahead(today, lv["holdDays"]):
                size_mult = 0.5
                warns.append(f"earnings/event priced in by {ev_by}, inside the holding period: size halved")
        c["chain"], c["eventBy"], c["sizeMult"], c["warnings"] = chain, ev_by, size_mult, warns
        priced.append(c)
    # correlation with what you hold and between picks
    bars_of = {s: u.get("bars") for s, u in universe.items()}

    def corr(a, b):
        if not bars_of.get(a) or not bars_of.get(b):
            return None
        return dsk.correlation(bars_of[a], bars_of[b])
    keep = []
    for p in priced:
        dirn = 1 if p["side"] == "long" else -1
        hit = next((q for q in positions if q.get("direction") == dirn and q["underlying"] != p["symbol"]
                    and (corr(p["symbol"], q["underlying"]) or 0) > dsk.MAX_CORR), None)
        if hit:
            p["item"]["status"] = "blocked"
            p["item"]["blockedWhy"] = f"moves with your open {hit['underlying']} position (correlation over {dsk.MAX_CORR})"
            reject(p["symbol"], p["setup"], p["side"], p["item"]["blockedWhy"], "portfolio"); continue
        keep.append(p)
    room = max(0, int(risk.get("maxPositions", 6)) - n_open)
    picks_c, dropped = dsk.select(keep, max_picks=min(max_picks, room) if room else 0, corr_fn=corr)
    for d in dropped:
        d["item"]["status"] = "ranked out"
        d["item"]["blockedWhy"] = d["dropReason"] if room else f"{n_open} positions already open (limit {risk.get('maxPositions', 6)})"
        reject(d["symbol"], d["setup"], d["side"], d["item"]["blockedWhy"], "ranking")
    heat = open_risk
    picks, oversize = [], []
    for p in picks_c:
        s = slip_bps(p["symbol"])
        sz = size_shares(p["price"], p["lv"]["stop"], risk.get("account") or 0, risk.get("riskPct", 1.0) * p["sizeMult"],
                         heat, risk.get("maxHeatPct", 6.0), risk.get("maxPositionPct", 25.0), s)
        t = ticket(p, len(picks) + 1, sz, market, today, in_session, demo, rule)
        t["optionsVsStock"] = compare_option(p, universe, bts, now_ts) if p.get("chain") else \
            {"verdict": "Stock", "why": "no option chain checked for this symbol", "option": None}
        if sz["shares"] <= 0 and (risk.get("account") or 0) > 0:
            p["item"]["status"] = "too large"
            p["item"]["blockedWhy"] = sz["why"]
            t["rank"] = None
            oversize.append(t)
            reject(p["symbol"], p["setup"], p["side"], sz["why"], "size")
            continue
        heat += sz.get("riskDollars") or 0
        p["item"]["status"] = "confirmed"
        picks.append(t)
    why_none = None
    if not picks:
        stages = {}
        for r in rejected:
            stages[r["stage"]] = stages.get(r["stage"], 0) + 1
        why_none = ("No stock trade right now. " + (market.get("why", "") + " " if market.get("bias") == "STAND ASIDE" else "")
                    + ("Setups stopped at: " + ", ".join(f"{k} ({v})" for k, v in sorted(stages.items(), key=lambda kv: -kv[1]))
                       if stages else "No setup fired on the last completed bar."))
    ev_table = [{"setup": setup_name(k[0], k[1]), "setupKey": k[0], "side": k[1], **{kk: vv for kk, vv in v.items() if kk != "se"},
                 "state": evidence_state(pooled, k)[0], "new": k[0] in NEW_SETUPS}
                for k, v in sorted(pooled.items())]
    for r in rows:
        stg = (r.get("tech") or {}).get("strength") or {}
        if stg:
            lg, sh = stg["long"]["score"], stg["short"]["score"]
            r["bias"] = "bullish" if lg >= sh + 10 else "bearish" if sh >= lg + 10 else "neutral"
            r["rank"] = max(lg, sh)
    rows.sort(key=lambda r: -(r.get("rank") or -1))
    return {"picks": picks, "oversize": oversize, "developing": developing, "losing": losing, "rejected": rejected,
            "rows": rows, "evidence": ev_table, "noTrade": why_none,
            "risk": {**risk, "openRisk": round(open_risk, 2), "openPositions": n_open, "heatAfter": round(heat, 2)}}


def event_date(chain: dict, spot: float, now=None) -> str | None:
    """First earnings/event date the option prices imply (gex.detect_events, the options desk's own check)."""
    import gex
    try:
        evs = gex.detect_events(gex.term_structure(gex.flatten_chain(chain, 90, now), spot), spot)
        evs = [e for e in evs if e.get("by")]
        return min(e["by"] for e in evs) if evs else None
    except Exception:  # noqa: BLE001
        return None


def ticket(p: dict, rank, sz: dict, market: dict, today: str, in_session: bool, demo: bool, rule="single") -> dict:
    sym, side, lv, px = p["symbol"], p["side"], p["lv"], p["price"]
    long_ = side == "long"
    a = lv["atr"]
    sgn = 1 if long_ else -1
    s = slip_bps(sym)
    zone = sorted([round(px - sgn * 0.15 * a, 2), round(px + sgn * 0.25 * a, 2)])
    tech = p["tech"]
    warns = list(p.get("warnings") or [])
    res = tech["sr"]["resistance"] if long_ else tech["sr"]["support"]
    block = next((r for r in res if (r["price"] - px) * sgn > 0 and (r["price"] - lv["t2"]) * sgn < 0 and r["touches"] >= 2), None)
    if block:
        warns.append(f"{'resistance' if long_ else 'support'} at {block['price']} ({block['touches']} touches) before Target 2")
    if not long_:
        warns.append("short sale: confirm the shares are available to borrow in thinkorswim before entering")
    if (market.get("gamma") or {}).get("label") == "negative gamma":
        warns.append("SPY dealer gamma is negative: expect bigger swings")
    if tech.get("atrPct") and tech["atrPct"] > 0.05:
        warns.append(f"volatile stock: a normal day moves {tech['atrPct']:.1%}")
    fill = "now" if in_session and not demo else "next open"
    rr = {k: rr_after_costs(px, lv["stop"], lv[k], s) for k in ("t1", "t2", "t3")}
    sc = p["score"]
    ts_day = trading_days_ahead(today, lv["holdDays"])
    if rule == "single":
        plan = [f"Stop {lv['stop']:.2f}: exit everything if the stock trades there.",
                f"Target {lv['t2']:.2f} (Target 2): sell everything. This is the setup's tested target.",
                f"Time stop: sell at the close on {ts_day} if neither is hit.",
                f"Reference levels: Target 1 {lv['t1']:.2f} (1R), Target 3 {lv['t3']:.2f} (stretch). Taking part off at "
                f"Target 1 lowered the tested result, so it is not part of the plan."]
    else:
        plan = [f"Stop {lv['stop']:.2f}: exit everything if the stock trades there.",
                f"Target 1 {lv['t1']:.2f}: sell a third, move the stop to your entry.",
                f"Target 2 {lv['t2']:.2f}: sell another third.",
                f"Target 3 {lv['t3']:.2f}: sell the rest, or at the close on {ts_day} (time stop)."]
    return {
        "id": f"{today}|{sym}|{p['setup']}|{side}", "rank": rank, "symbol": sym, "side": side,
        "action": "BUY" if long_ else "SELL SHORT", "setup": setup_name(p["setup"], side), "setupKey": p["setup"],
        "status": "confirmed", "why": SETUP_WHY.get((p["setup"], side), ""), "evidenceText": p["evText"],
        "evidence": {"exp": p["evid"]["exp"], "win": p["evid"]["win"], "ownN": p["evid"]["ownN"], "weightOwn": p["evid"]["weightOwn"],
                     "pooledN": p["pooled"]["n"], "pooledExp": p["pooled"]["exp"], "t": p["pooled"]["t"], "verdict": p["pooled"].get("v")},
        "price": round(px, 2), "priceSrc": p["priceSrc"], "entryZone": zone, "fill": fill,
        "entryRule": (f"{'Buy' if long_ else 'Sell short'} between {zone[0]} and {zone[1]}. "
                      + ("Skip it if the stock opens outside that zone (a gap past the zone is a missed entry)."
                         if fill == "next open" else "Skip it if price leaves the zone before you are filled.")),
        "stop": round(lv["stop"], 2), "t1": round(lv["t1"], 2), "t2": round(lv["t2"], 2), "t3": round(lv["t3"], 2),
        "rr": rr, "holdDays": lv["holdDays"], "timeStop": trading_days_ahead(today, lv["holdDays"]), "atr": round(a, 2),
        "plan": plan, "exitRule": rule,
        "size": sz, "confidence": sc.total, "score": sc.parts, "warnings": warns, "eventBy": p.get("eventBy"),
        "sizeNote": "size halved for the event" if p.get("sizeMult", 1) < 1 else None,
        "market": market.get("bias"), "rs": tech["momentum"]["rsVsSpy63"], "institutional": tech["institutional"].get("label"),
        "rvol": tech["volume"]["rvol"], "sector": None,
    }


def compare_option(p: dict, universe: dict, bts: dict, now_ts: float) -> dict:
    """Shares vs the option the options desk would pick for the same signal: capital, worst loss, break-even,
    time decay, IV vs realized volatility, and each one's expected result per $1 risked from this stock's own
    past trades of the setup. Verdict: Stock, Option or Either."""
    sym, side, lv, px = p["symbol"], p["side"], p["lv"], p["price"]
    call = side == "long"
    stock_exp = p["evid"]["exp"]
    out = {"stock": {"expPerRisk": round(stock_exp, 3), "capitalPer100": round(100 * px, 2),
                     "riskPer100": round(100 * abs(px - lv["stop"]), 2), "breakEvenPct": round(2 * slip_bps(sym) / 1e4, 4)}}
    try:
        rows = opps.chain_rows(p["chain"], datetime.fromtimestamp(now_ts, timezone.utc))
        conts, rej, (d0, d1) = dsk.contract_candidates(rows, px, call, lv["holdDays"], p.get("eventBy"), now_ts=now_ts)
    except Exception as e:  # noqa: BLE001
        return {**out, "verdict": "Stock", "why": f"option chain couldn't be read ({str(e)[:60]})", "option": None}
    if not conts:
        top = ", ".join(f"{k} ({v})" for k, v in sorted(rej.items(), key=lambda kv: -kv[1])[:2]) or "no contracts listed"
        return {**out, "verdict": "Stock", "why": f"no liquid option {d0}-{d1} days out: {top}", "option": None}
    st = (bts.get(sym) or {}).get((p["setup"], side)) or {}
    outcomes = st.get("outcomes") or []
    best = None
    for k in conts[:6]:
        oev = opps.option_ev(k, px, call, abs(px - lv["stop"]), outcomes=outcomes, days_hold=lv["holdDays"]) if outcomes else None
        evr = (oev or {}).get("evPerRisk")
        if evr is None:
            continue
        if best is None or evr > best[1]:
            best = (k, evr)
    k = best[0] if best else conts[0]
    evr = best[1] if best else None
    lad = dsk.option_ladder(k, px, call, {kk: lv[kk] for kk in ("stop", "t1", "t2", "t3")}, lv["holdDays"], sym)
    rv = dsk.realized_vol(dsk.closes(universe[sym]["bars"]), 20)
    be = (k["strike"] + k["ask"]) / px - 1 if call else 1 - (k["strike"] - k["ask"]) / px
    opt = {"contract": f"{k['exp']} {k['strike']:g} {'call' if call else 'put'}", "delta": k["delta"], "ask": k["ask"],
           "mid": k["mid"], "capital": round(k["ask"] * 100, 2), "riskPerContract": lad["riskPerContract"],
           "breakEvenAtExpiryPct": round(be, 4), "thetaPctPerDay": k["thetaPct"], "iv": round(k["iv"], 4),
           "rv20": round(rv, 4) if rv else None, "spreadPct": k["spreadPct"], "expPerRisk": round(evr, 3) if evr is not None else None,
           "rrT2": lad["rr"].get("t2")}
    rich = bool(rv and k["iv"] > dsk.RICH_IV * rv)
    reasons = []
    if evr is None:
        verdict = "Stock"
        reasons.append("no past trades to replay on the option")
    elif evr > stock_exp + 0.05 and not rich and k["spreadPct"] <= 0.05:
        verdict = "Option"
        reasons.append(f"the option's replayed result ({evr:+.2f} per $1 risked) beats the shares ({stock_exp:+.2f}R)")
    elif evr < stock_exp - 0.05 or rich or evr <= 0:
        verdict = "Stock"
        if evr <= 0:
            reasons.append(f"the option loses after spread, decay and commissions ({evr:+.2f} per $1 risked)")
        elif evr < stock_exp - 0.05:
            reasons.append(f"the shares' expected result ({stock_exp:+.2f}R) beats the option ({evr:+.2f} per $1 risked)")
        if rich:
            reasons.append(f"options are expensive: IV {k['iv']:.0%} vs {rv:.0%} realized")
    else:
        verdict = "Either"
        reasons.append(f"similar expected results: shares {stock_exp:+.2f}R, option {evr:+.2f} per $1 risked")
    if k["thetaPct"] > 0.01:
        reasons.append(f"time decay costs {k['thetaPct']:.1%} of the premium a day")
    return {**out, "verdict": verdict, "why": "; ".join(reasons), "option": opt,
            "note": "Across 1998-2021 the same signals made +0.049R per trade as shares and -0.045R as bought options "
                    "(research/results/desk_backtest.json)."}


# ============================================================================= 10. the stock book: paper picks + your positions
class StockBook:
    """Every confirmed pick (paper), intraday developing setups (paper, to build their record) and positions you
    track yourself. history/stocks/book.json. Never touches the options desk's files."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def read(self) -> list[dict]:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, list) else []
        except (OSError, ValueError):
            return []

    def _write(self, rows):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, indent=0))
        tmp.replace(self.path)

    def log_picks(self, picks: list[dict], day: str, ts: int) -> int:
        """One paper entry per symbol and side per day (the first time it is shown)."""
        with self.lock:
            rows = self.read()
            have = {(r["day"], r["symbol"], r["side"], r["kind"]) for r in rows}
            n = 0
            for p in picks:
                k = (day, p["symbol"], p["side"], "pick")
                if k in have:
                    continue
                rows.append({"id": f"P{ts}{n}{p['symbol']}", "kind": "pick", "day": day, "ts": ts, "symbol": p["symbol"],
                             "side": p["side"], "setup": p["setup"], "setupKey": p.get("setupKey"), "confidence": p["confidence"],
                             "price": p["price"], "fill": p["fill"], "entryZone": p["entryZone"], "stop": p["stop"],
                             "t1": p["t1"], "t2": p["t2"], "t3": p["t3"], "holdDays": p["holdDays"],
                             "shares": (p.get("size") or {}).get("shares") or 0, "slipBps": slip_bps(p["symbol"]),
                             "optionVerdict": (p.get("optionsVsStock") or {}).get("verdict"), "rule": p.get("exitRule", "single"),
                             "result": None})
                have.add(k)
                n += 1
            if n:
                self._write(rows)
            return n

    def log_intraday(self, items: list[dict], day: str, ts: int) -> int:
        with self.lock:
            rows = self.read()
            have = {(r["day"], r["symbol"], r["side"], r.get("setup")) for r in rows if r["kind"] == "intraday"}
            n = 0
            for s in items:
                k = (day, s["symbol"], s["side"], s["setup"])
                if k in have:
                    continue
                lv = s["levels"]
                rows.append({"id": f"I{ts}{n}{s['symbol']}", "kind": "intraday", "day": day, "ts": ts, "barTime": s.get("barTime"),
                             "symbol": s["symbol"], "side": s["side"], "setup": s["setup"], "price": lv["entry"], "fill": "now",
                             "stop": lv["stop"], "t1": lv["t1"], "t2": lv["t2"], "t3": lv["t3"], "holdDays": 1, "shares": 0,
                             "slipBps": slip_bps(s["symbol"]), "rule": "thirds", "result": None})
                have.add(k)
                n += 1
            if n:
                self._write(rows)
            return n

    def add_manual(self, body: dict, day: str) -> dict:
        sym = str(body.get("symbol") or "").upper().strip()
        if not sym or len(sym) > 10 or not all(ch.isalnum() or ch in ".-/" for ch in sym):
            raise ValueError("enter a ticker symbol")
        side = body.get("side") or "long"
        if side not in ("long", "short"):
            raise ValueError("side must be long or short")
        nums = {}
        for k in ("entry", "shares", "stop", "t1", "t2", "t3"):
            v = _f(body.get(k))
            if v is None and k in ("entry", "shares", "stop"):
                raise ValueError(f"{k} is required")
            if v is not None and v <= 0:
                raise ValueError(f"{k} must be above zero")
            nums[k] = v
        g = 1 if side == "long" else -1
        if (nums["entry"] - nums["stop"]) * g <= 0:
            raise ValueError("the stop must be below the entry for a long (above it for a short)")
        risk = abs(nums["entry"] - nums["stop"])
        for k, m in (("t1", 1), ("t2", 2), ("t3", 3)):
            if nums[k] is None:
                nums[k] = round(nums["entry"] + g * m * risk, 2)
            elif (nums[k] - nums["entry"]) * g <= 0:
                raise ValueError(f"{k} must be beyond the entry in the trade's direction")
        hold = int(_f(body.get("holdDays")) or 20)
        row = {"id": f"M{int(time.time() * 1000)}", "kind": "manual", "day": str(body.get("day") or day), "ts": int(time.time()),
               "symbol": sym, "side": side, "setup": str(body.get("setup") or "Manual")[:40], "price": nums["entry"],
               "fill": "filled", "stop": nums["stop"], "t1": nums["t1"], "t2": nums["t2"], "t3": nums["t3"],
               "holdDays": max(1, min(hold, 250)), "shares": int(nums["shares"]), "slipBps": 0.0,
               "note": str(body.get("note") or "")[:200], "rule": body.get("rule") if body.get("rule") in EXIT_RULES else "thirds",
               "result": None}
        with self.lock:
            rows = self.read()
            rows.append(row)
            self._write(rows)
        return row

    def close_manual(self, rid: str, price, day: str) -> dict:
        px = _f(price)
        if px is None or px <= 0:
            raise ValueError("enter the exit price")
        with self.lock:
            rows = self.read()
            r = next((r for r in rows if r["id"] == rid), None)
            if not r or r["kind"] != "manual":
                raise ValueError("no such position")
            if r.get("result"):
                raise ValueError("already closed")
            g = 1 if r["side"] == "long" else -1
            risk = abs(r["price"] - r["stop"])
            prior = (r.get("partial") or [])
            done = sum(f for f, *_ in prior)
            legs = prior + [(1 - done, px, 0, "closed by you")]
            R = sum(f * (p - r["price"]) * g for f, p, *_ in legs) / risk
            pnl = sum(f * (p - r["price"]) * g for f, p, *_ in legs) * r["shares"]
            r["result"] = {"R": round(R, 3), "Rnet": round(R, 3), "pnl": round(pnl, 2), "exitDay": day,
                           "exits": [{"frac": round(f, 3), "price": round(p, 2), "how": h} for f, p, _, h in legs]}
            self._write(rows)
            return r

    def delete(self, rid: str) -> bool:
        with self.lock:
            rows = self.read()
            keep = [r for r in rows if not (r["id"] == rid and r["kind"] == "manual")]
            if len(keep) == len(rows):
                return False
            self._write(keep)
            return True

    def resolve(self, bars_fn, intraday_fn=None) -> int:
        """Close paper rows whose outcome is known: daily picks on the daily bars after the pick day; intraday rows
        on that day's 5-minute bars after the signal bar. Manual positions are closed by you."""
        with self.lock:
            rows = self.read()
            n = 0
            for r in rows:
                if r.get("result") or r["kind"] == "manual":
                    continue
                try:
                    res = resolve_row(r, bars_fn, intraday_fn)
                except Exception:  # noqa: BLE001
                    res = None
                if res:
                    r["result"] = res
                    n += 1
            if n:
                self._write(rows)
            return n


def resolve_row(r: dict, bars_fn, intraday_fn=None) -> dict | None:
    if r["kind"] == "intraday":
        if not intraday_fn:
            return None
        bars = intraday_fn(r["symbol"], r["day"])
        if not bars:
            return None
        after = [b for b in bars if b["time"] > (r.get("barTime") or 0)]
        last_day_bar = bars[-1]
        from_close = datetime.fromtimestamp(last_day_bar["time"], timezone.utc)
        if not after or (from_close.hour * 60 + from_close.minute) < (20 * 60 - 10) and len(bars) < 78:
            return None                 # the session hasn't finished in the data yet
        w = walk(r["price"], r["stop"], r["t1"], r["t2"], r["t3"], r["side"], after, len(after), rule=r.get("rule", "thirds"))
        entry = r["price"]
    else:
        bars = bars_fn(r["symbol"]) or []
        after = [b for b in bars if bar_date(b) > r["day"]]
        if not after:
            return None
        entry = r["price"]
        fill_first = False
        if r.get("fill") == "next open":
            o = after[0]["open"]
            lo, hi = r["entryZone"]
            if not (lo <= o <= hi):
                return {"skipped": True, "why": f"opened at {o:.2f}, outside the entry zone {lo}-{hi}: not taken",
                        "R": 0.0, "Rnet": 0.0, "exitDay": bar_date(after[0]), "exits": []}
            entry, fill_first = o, True
        w = walk(entry, r["stop"], r["t1"], r["t2"], r["t3"], r["side"], after, r["holdDays"], fill_open_first=fill_first,
                 rule=r.get("rule", "thirds"))
    if not w["done"]:
        return None
    risk = abs(entry - r["stop"])
    if risk <= 0:
        return None
    g, net = r_of(w["legs"], entry, risk, r["side"], r.get("slipBps", SLIP_BPS))
    last = max(n for _, _, n, _ in w["legs"])
    ex_bar = after[last - 1]
    return {"R": round(g, 3), "Rnet": round(net, 3), "entry": round(entry, 2), "exitDay": bar_date(ex_bar) if r["kind"] != "intraday" else r["day"],
            "pnl": round(net * risk * (r.get("shares") or 0), 2) if r.get("shares") else None,
            "exits": [{"frac": round(f, 3), "price": round(px, 2), "bar": n, "how": h} for f, px, n, h in w["legs"]]}


def position_state(r: dict, bars_after: list[dict], live: float | None) -> dict:
    """Where an open position stands: what has been hit, live P/L in $ and R, and what to do now."""
    g = 1 if r["side"] == "long" else -1
    entry = r["price"]
    if r.get("fill") == "next open" and bars_after:
        entry = bars_after[0]["open"]
    risk = abs(entry - r["stop"]) or 1e-9
    hold = r["holdDays"]
    rule = r.get("rule", "thirds")
    w = walk(entry, r["stop"], r["t1"], r["t2"], r["t3"], r["side"], bars_after, hold,
             fill_open_first=r.get("fill") == "next open", rule=rule) if bars_after else \
        {"done": False, "legs": [], "left": 1.0, "hit1": False, "hit2": False, "stopNow": r["stop"]}
    if r["kind"] == "manual" and r.get("partial"):
        w["legs"] = [tuple(x) for x in r["partial"]] + w["legs"]
    px = live
    status, todo = "holding", "Hold. Stop and targets as planned."
    realized = sum(f * (p - entry) * g for f, p, *_ in w["legs"])
    open_frac = max(0.0, 1 - sum(f for f, *_ in w["legs"]))
    if w["done"]:
        how = w["legs"][-1][3]
        status = ("time" if how == "time stop" else "stop" if "stop" in how and "break-even" not in how
                  else "t3" if how in ("target 3", "target 2", "target (gap)") else "closed")
        todo = {"stop": "Stopped out: the position should be closed.", "time": "Time stop reached: sell the rest at the close.",
                "t3": "Final target reached: the trade is complete."}.get(status, "Closed.")
    elif px is not None:
        cur_stop = w["stopNow"]
        if (px - cur_stop) * g <= 0:
            status, todo = "stop", f"Price {px:.2f} is through the stop {cur_stop:.2f}: exit now."
        elif rule == "single" and (px - r["t2"]) * g >= 0:
            status, todo = "t2", f"At the target {r['t2']}: sell the whole position."
        elif rule == "single" and (px - r["t1"]) * g >= 0:
            status, todo = "holding", f"Past Target 1 {r['t1']} (reference): hold for the target {r['t2']}; stop stays {cur_stop:.2f}."
        elif w["hit2"]:
            status, todo = "t2", f"Target 2 hit: two thirds sold. Hold the rest for Target 3 {r['t3']}, stop at break-even {entry:.2f}."
        elif w["hit1"]:
            status, todo = "t1", f"Target 1 hit: a third sold, stop moved to break-even {entry:.2f}. Next: Target 2 {r['t2']}."
        elif (px - r["t1"]) * g >= 0:
            status, todo = "t1", f"At Target 1 {r['t1']}: sell a third and move the stop to {entry:.2f}."
        elif abs(px - cur_stop) <= 0.25 * risk:
            status, todo = "near stop", f"Within a quarter of the risk of the stop {cur_stop:.2f}: be ready to exit."
        days_left = hold - len(bars_after)
        if days_left <= 0 and status in ("holding", "t1", "t2", "near stop"):
            status, todo = "time", "Time stop: sell what is left at today's close."
    elif not bars_after:
        status, todo = ("not filled" if r.get("fill") == "next open" else "no quote"), \
            ("Waiting for the next open inside the entry zone." if r.get("fill") == "next open" else "No live price.")
    unreal = (px - entry) * g * open_frac if px is not None and not w["done"] else 0.0
    sh = r.get("shares") or 0
    return {"id": r["id"], "kind": r["kind"], "symbol": r["symbol"], "side": r["side"], "setup": r.get("setup"), "day": r["day"],
            "entry": round(entry, 2), "stop": r["stop"], "stopNow": round(w["stopNow"], 2), "t1": r["t1"], "t2": r["t2"], "t3": r["t3"],
            "shares": sh, "price": px, "status": status, "todo": todo, "daysHeld": len(bars_after), "daysLeft": max(0, hold - len(bars_after)),
            "R": round((realized + unreal) / risk, 2), "pnl": round((realized + unreal) * sh, 2) if sh else None,
            "hit": [h for _, _, _, h in w["legs"]], "confidence": r.get("confidence"), "note": r.get("note"), "rule": rule}


# ============================================================================= 11. performance
def analytics(rows: list[dict]) -> dict:
    """The paper record and your closed positions: win rate, average R after costs, equity curve in R, drawdown,
    by setup, by kind, by month, and whether the confidence score has meant anything (calibration)."""
    done = [r for r in rows if r.get("result") and not r["result"].get("skipped")]
    done.sort(key=lambda r: (r["result"].get("exitDay") or r["day"], r["ts"]))

    def st(xs):
        rs = [r["result"]["Rnet"] for r in xs]
        if not rs:
            return {"n": 0}
        s = ev.summarize(rs)
        eq = np.cumsum(rs)
        dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq])))
        return {"n": len(rs), "win": round(sum(1 for x in rs if x > 0) / len(rs), 3), "avgR": round(float(np.mean(rs)), 3),
                "totalR": round(float(eq[-1]), 2), "maxDD_R": round(dd, 2), "t": round(s["t"], 2) if s.get("t") is not None and math.isfinite(s["t"]) else None,
                "pnl": round(sum(r["result"].get("pnl") or 0 for r in xs), 2)}
    groups = lambda keyf: {k: st([r for r in done if keyf(r) == k]) for k in sorted({keyf(r) for r in done})}  # noqa: E731
    bucket = lambda c: "80+" if c >= 80 else "65-79" if c >= 65 else "50-64" if c >= 50 else "under 50"  # noqa: E731
    curve, eq = [], 0.0
    for r in done:
        eq += r["result"]["Rnet"]
        curve.append({"day": r["result"].get("exitDay") or r["day"], "R": round(eq, 3), "symbol": r["symbol"]})
    picks = [r for r in done if r["kind"] == "pick"]
    return {"all": st(done), "picks": st(picks), "byKind": groups(lambda r: r["kind"]), "bySetup": groups(lambda r: r.get("setup")),
            "byMonth": groups(lambda r: (r["result"].get("exitDay") or r["day"])[:7]),
            "calibration": {k: v for k, v in groups(lambda r: bucket(r.get("confidence") or 0)).items()} if picks else {},
            "skipped": sum(1 for r in rows if (r.get("result") or {}).get("skipped")),
            "open": sum(1 for r in rows if not r.get("result")), "curve": curve[-500:],
            "verdict": ev.verdict({"n": len(picks), "exp": st(picks).get("avgR") or 0,
                                   "se": (ev.summarize([r["result"]["Rnet"] for r in picks]) or {}).get("se")}, m=1) if picks else {"v": "data"}}


# ============================================================================= 12. watchlist + alerts
class Watchlist:
    """Stocks you follow on the Stocks page, each with optional price alerts. history/stocks/watchlist.json."""

    def __init__(self, path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def read(self) -> list[dict]:
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, list) else []
        except (OSError, ValueError):
            return []

    def _write(self, rows):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows, indent=0))
        tmp.replace(self.path)

    def symbols(self) -> list[str]:
        return [r["symbol"] for r in self.read()]

    def update(self, body: dict) -> list[dict]:
        with self.lock:
            rows = self.read()
            for s in opps.parse_symbols(str(body.get("add") or ""))[:200]:
                if s not in [r["symbol"] for r in rows]:
                    rows.append({"symbol": s, "alerts": []})
            rm = str(body.get("remove") or "").upper()
            if rm:
                rows = [r for r in rows if r["symbol"] != rm]
            if body.get("alert"):
                a = body["alert"]
                sym = str(a.get("symbol") or "").upper()
                kind = a.get("kind")
                px = _f(a.get("price"))
                r = next((r for r in rows if r["symbol"] == sym), None)
                if not r:
                    raise ValueError("add the symbol to the watchlist first")
                if kind not in ("above", "below") or px is None or px <= 0:
                    raise ValueError("an alert needs 'above' or 'below' and a price")
                r["alerts"] = [x for x in r["alerts"] if not (x["kind"] == kind and x["price"] == px)] + [{"kind": kind, "price": px}]
                r["alerts"] = r["alerts"][-6:]
            if body.get("clearAlerts"):
                sym = str(body["clearAlerts"]).upper()
                for r in rows:
                    if r["symbol"] == sym:
                        r["alerts"] = []
            self._write(rows[:300])
            return rows


def stock_alerts(book, day: str, picks: list[dict], states: list[dict], quotes: dict, watch: list[dict],
                 rows_by_sym: dict, ts=None) -> int:
    """New confirmed picks, price in a pick's entry zone, every action on an open position, watchlist price
    alerts, unusual volume and new setups on watchlist stocks. Each raised once per day (manage.AlertBook)."""
    n = 0
    for p in picks:
        n += book.raise_(day, f"stk-new|{p['id']}", f"New stock trade: {p['action']} {p['symbol']}",
                         f"{p['setup']}, entry {p['entryZone'][0]}-{p['entryZone'][1]}, stop {p['stop']}, confidence {p['confidence']:.0f}",
                         "good", ts)
        px = (quotes.get(p["symbol"]) or {}).get("price")
        if px and p["entryZone"][0] <= px <= p["entryZone"][1]:
            n += book.raise_(day, f"stk-zone|{p['id']}", f"{p['symbol']} is in its entry zone", f"{px:.2f} (zone {p['entryZone'][0]}-{p['entryZone'][1]})", "info", ts)
    for s in states:
        if s["status"] in ("stop", "t1", "t2", "t3", "time", "near stop"):
            lvl = {"stop": "bad", "near stop": "warn", "time": "warn"}.get(s["status"], "good")
            n += book.raise_(day, f"stk-pos|{s['id']}|{s['status']}", f"{s['symbol']}: {s['status']}", s["todo"], lvl, ts)
    for w in watch:
        sym = w["symbol"]
        q = quotes.get(sym) or {}
        px = q.get("price")
        for a in w.get("alerts", []):
            if px and ((a["kind"] == "above" and px >= a["price"]) or (a["kind"] == "below" and px <= a["price"])):
                n += book.raise_(day, f"stk-px|{sym}|{a['kind']}|{a['price']}", f"{sym} {a['kind']} {a['price']}", f"last {px:.2f}", "warn", ts)
        r = rows_by_sym.get(sym) or {}
        rv = (r.get("intraday") or {}).get("rvol") or r.get("liveRvol")
        if rv and rv >= 2.0:
            n += book.raise_(day, f"stk-vol|{sym}", f"Unusual volume in {sym}", f"{rv:.1f}x normal for this time of day", "info", ts)
        for s in r.get("setups", []):
            if s["status"] in ("confirmed", "developing", "candidate", "blocked"):
                n += book.raise_(day, f"stk-setup|{sym}|{s['setup']}|{s['side']}", f"{sym}: {s['setup']} ({s['side']})",
                                 f"{s['status']}" + (f": {s.get('blockedWhy') or s.get('developingWhy')}" if s.get('blockedWhy') or s.get('developingWhy') else ""),
                                 "info", ts)
    return n


# ============================================================================= 13. settings
DEFAULTS = {"account": 0.0, "riskPct": 0.5, "maxHeatPct": 6.0, "maxPositions": 6, "maxPositionPct": 25.0,
            "allowShorts": True, "sp500": False, "extra": "", "exitRule": "single"}
LIMITS = {"account": (0, 1e9), "riskPct": (0.05, 5.0), "maxHeatPct": (0.5, 30.0), "maxPositions": (1, 30), "maxPositionPct": (1, 100)}


def read_settings(path, desk_risk: dict | None = None) -> dict:
    """The Stocks desk's own settings. The first time, account size and risk % start from the options desk's
    settings (read only)."""
    try:
        d = json.loads(Path(path).read_text())
        if isinstance(d, dict):
            return {**DEFAULTS, **{k: v for k, v in d.items() if k in DEFAULTS}}
    except (OSError, ValueError):
        pass
    s = dict(DEFAULTS)
    if desk_risk:
        if desk_risk.get("account"):
            s["account"] = float(desk_risk["account"])
        if desk_risk.get("riskPct"):
            s["riskPct"] = float(desk_risk["riskPct"])
    return s


def save_settings(path, body: dict, current: dict) -> dict:
    s = dict(current)
    for k, (lo, hi) in LIMITS.items():
        if k in body:
            v = _f(body[k])
            if v is None or not (lo <= v <= hi):
                raise ValueError(f"{k} must be between {lo:g} and {hi:g}")
            s[k] = int(v) if k == "maxPositions" else v
    for k in ("allowShorts", "sp500"):
        if k in body:
            s[k] = bool(body[k])
    if "exitRule" in body:
        if body["exitRule"] not in EXIT_RULES:
            raise ValueError("exitRule must be 'single' or 'thirds'")
        s["exitRule"] = body["exitRule"]
    if "extra" in body:
        s["extra"] = " ".join(opps.parse_symbols(str(body["extra"]))[:300])
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(s, indent=1))
    return s
