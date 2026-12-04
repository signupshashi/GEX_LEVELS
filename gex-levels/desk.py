"""Trade Desk: the decision layer on top of the scanner.

It answers, in order: does the market favor CALLS, PUTS or standing aside; which setups have real evidence behind
them; which of today's signals pass every gate; which option contract to buy; how big; and why.
Every function here is pure (no Schwab calls), so the live desk and the historical backtest
(research/backtest_desk.py) run exactly the same code.

Methodology (fixed BEFORE the backtest; nothing below was tuned on the out-of-sample years)
  1. Market bias from trend (SPY/QQQ/IWM vs their 20/50/200-day averages), volatility regime (VIX level and
     direction; realized vol when VIX is unavailable), breadth (share of sector ETFs above their 50-day average,
     equal-weight vs cap-weight S&P) and dealer gamma (SPY/SPX net GEX and the flip). Long trades need a bias that
     is not bearish; short trades need a bearish bias. Stress (VIX > 30 and rising) blocks new long-premium trades.
  2. Evidence: a setup is tradeable only if its POOLED record (all symbols, every past trade, after costs) has a
     positive average with t >= 1. A stock's own short record is shrunk toward that pooled number (empirical
     Bayes), because 10-20 trades on one stock are mostly noise.
  3. Relative strength: longs must be outperforming SPY over 3 months, shorts underperforming.
  4. Contract: delta 0.55-0.75, expiration at least 2.5x the expected holding period (never through an event),
     spread <= 8% of the premium, open interest >= 250, daily time decay <= 2% of the premium; the option's
     expected value after the ask/bid and commissions must be positive.
  5. Ranking: a 0-100 confidence score with published parts; at most 5 picks, one per symbol, and no two picks
     whose prices are more than 0.8 correlated. When nothing passes, the desk says so.
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402
import evidence as ev  # noqa: E402
from datetime import datetime, timezone  # noqa: E402

import math
from dataclasses import dataclass, field

import numpy as np

import opps
import manage as mg

# ----------------------------------------------------------------------------- constants
MAX_PICKS = 5
SHRINK_N0 = 40                # pooled prior counts as 40 trades when shrinking a stock's own record
RS_DAYS = 63                  # relative strength look-back (3 months)
MAX_CORR = 0.8                # two picks more correlated than this: keep the better one
OPT_COMM = 0.65
DELTA_LO, DELTA_TARGET, DELTA_HI = 0.60, 0.70, 0.80   # slightly in the money (tested best: research/backtest_desk.py)
MAX_THETA_PCT = 0.015         # daily time decay as a share of the premium
RICH_IV = 1.5                 # IV above 1.5x 20-day realized vol = options are expensive

SECTOR_ETFS = ["XLK", "XLF", "XLE", "XLV", "XLY", "XLP", "XLI", "XLB", "XLU", "XLRE", "XLC", "SMH"]
SECTOR_NAMES = {"XLK": "Technology", "XLF": "Financials", "XLE": "Energy", "XLV": "Health care",
                "XLY": "Consumer discr.", "XLP": "Consumer staples", "XLI": "Industrials", "XLB": "Materials",
                "XLU": "Utilities", "XLRE": "Real estate", "XLC": "Communication", "SMH": "Semiconductors"}
INDEXES = ["SPY", "QQQ", "IWM"]


# ----------------------------------------------------------------------------- small helpers
def _last(x):
    return float(x[-1]) if len(x) and x[-1] == x[-1] else None


def closes(bars):
    return np.array([b["close"] for b in bars], float)


def pct_change(c, n):
    if len(c) <= n or c[-n - 1] <= 0:
        return None
    return float(c[-1] / c[-n - 1] - 1)


def realized_vol(c, n=20):
    if len(c) < n + 1:
        return None
    lr = np.diff(np.log(c[-n - 1:]))
    return float(np.std(lr, ddof=1) * math.sqrt(252))


# ----------------------------------------------------------------------------- 1. market
def trend_score(c, s20, s50, s200) -> tuple[int, str]:
    """-4..+4: price vs the 20, 50 and 200-day averages, plus the 50 vs the 200."""
    c, s20, s50, s200 = float(c), float(s20), float(s50), float(s200)
    parts = [int(c > s20) - int(c < s20), int(c > s50) - int(c < s50), int(c > s200) - int(c < s200)]
    golden = int(s50 > s200) - int(s50 < s200)
    s = int(sum(parts))
    label = ("strong uptrend" if s == 3 and golden > 0 else "uptrend" if s >= 1 and golden > 0
             else "strong downtrend" if s == -3 and golden < 0 else "downtrend" if s <= -1 and golden < 0
             else "mixed")
    return s + golden, label


def trend_state(bars) -> dict:
    """Trend of one index from daily bars, plus the 1-day / 5-day / 1-month change."""
    if len(bars) < 210:
        return {"score": 0, "label": "unknown"}
    I = opps.indicators(bars)
    c = I.c[-1]
    sc, label = trend_score(c, I.sma20[-1], I.sma50[-1], I.sma200[-1])
    cl = closes(bars)
    return {"score": sc, "label": label, "close": round(float(c), 2),
            "sma20": round(float(I.sma20[-1]), 2), "sma50": round(float(I.sma50[-1]), 2),
            "sma200": round(float(I.sma200[-1]), 2), "chg1d": pct_change(cl, 1), "chg5d": pct_change(cl, 5),
            "chg21d": pct_change(cl, 21), "rsi14": round(float(I.rsi14[-1]), 1)}


def vol_label(lvl, avg, src="VIX") -> dict:
    rising = lvl > 1.15 * avg
    label = "calm" if lvl < 16 else "normal" if lvl < 22 else "elevated" if lvl < 30 else "stress"
    score = {"calm": 1, "normal": 0, "elevated": -1, "stress": -2}[label] - (1 if rising else 0)
    return {"label": label, "level": round(lvl, 2), "avg20": round(avg, 2), "rising": bool(rising), "score": score,
            "source": src, "stress": label == "stress" and rising}


def vol_regime(vix_bars=None, spy_bars=None) -> dict:
    """VIX level and direction (or SPY 20-day realized vol x 1.2, in VIX points, when VIX isn't available)."""
    if vix_bars and len(vix_bars) >= 25:
        v = closes(vix_bars)
        return vol_label(float(v[-1]), float(np.mean(v[-20:])))
    if spy_bars and len(spy_bars) >= 45:
        c = closes(spy_bars)
        rvs = [realized_vol(c[: len(c) - k], 20) for k in range(20)]
        return vol_label(120 * rvs[0], 120 * float(np.mean(rvs)), "SPY realized vol x 1.2 (VIX unavailable)")
    return {"label": "unknown", "level": None, "score": 0}


def breadth(sector_bars: dict, rsp_bars=None, spy_bars=None) -> dict:
    """Share of sector ETFs above their 50-day average, and equal-weight vs cap-weight S&P over a month."""
    above, n = 0, 0
    for b in sector_bars.values():
        if len(b) >= 55:
            c = closes(b)
            n += 1
            above += c[-1] > np.mean(c[-50:])
    share = above / n if n else None
    ew = None
    if rsp_bars and spy_bars and len(rsp_bars) > 22 and len(spy_bars) > 22:
        a, b = pct_change(closes(rsp_bars), 21), pct_change(closes(spy_bars), 21)
        ew = None if a is None or b is None else a - b
    score = 0
    if share is not None:
        score += 1 if share >= 0.65 else -1 if share <= 0.35 else 0
    if ew is not None:
        score += 1 if ew > 0.005 else -1 if ew < -0.01 else 0
    label = "broad" if score >= 1 else "narrow / weak" if score <= -1 else "mixed"
    return {"sectorsAbove50": share, "sectorsCounted": n, "equalVsCap1m": ew, "score": score, "label": label}


def sector_table(sector_bars: dict, spy_bars) -> list[dict]:
    """Sectors ranked by 1-month return relative to SPY (and 3-month), strongest first."""
    sc = closes(spy_bars) if spy_bars else None
    out = []
    for sym, b in sector_bars.items():
        c = closes(b)
        r1, r3 = pct_change(c, 21), pct_change(c, 63)
        s1 = pct_change(sc, 21) if sc is not None else 0
        s3 = pct_change(sc, 63) if sc is not None else 0
        if r1 is None:
            continue
        out.append({"symbol": sym, "name": SECTOR_NAMES.get(sym, sym), "ret1m": round(r1, 4),
                    "rel1m": round(r1 - (s1 or 0), 4), "rel3m": round((r3 or 0) - (s3 or 0), 4) if r3 is not None else None,
                    "above50": bool(len(c) >= 50 and c[-1] > np.mean(c[-50:]))})
    out.sort(key=lambda r: -(r["rel1m"] + 0.5 * (r["rel3m"] or 0)))
    return out


def gamma_state(g: dict | None) -> dict:
    """Dealer gamma for SPY/SPX from gex.compute: positive = moves get dampened (dips get bought, ranges);
    negative = moves get amplified (trends and fast drops)."""
    if not g or g.get("netGEX") is None:
        return {"label": "unknown", "score": 0}
    spot, flip, net = g.get("spot"), g.get("flip"), g["netGEX"]
    pos = (spot >= flip) if (flip and spot) else net >= 0
    return {"label": "positive gamma" if pos else "negative gamma", "netGEX": net, "flip": flip, "spot": spot,
            "symbol": str(g.get("symbol") or "SPY"),
            "callWall": (g.get("callWall") or {}).get("strike"), "putWall": (g.get("putWall") or {}).get("strike"),
            "score": 1 if pos else -1, "positive": bool(pos)}


def market_bias(trends: dict, vol: dict, br: dict, gam: dict, futures: dict | None = None) -> dict:
    """CALLS / PUTS / STAND ASIDE, with every component shown. Trend carries most of the weight (it is the only
    component with a long, tested record here); volatility, breadth and gamma can tilt or veto."""
    comps = []
    tsum = 0.0
    w = {"SPY": 0.5, "QQQ": 0.3, "IWM": 0.2}
    for s, t in trends.items():
        if t.get("label") == "unknown":
            continue
        tsum += w.get(s, 0.2) * t["score"]
        comps.append({"name": f"{s} trend", "value": t["label"], "score": round(w.get(s, 0.2) * t["score"], 2)})
    score = tsum                                   # -4 .. +4
    if vol.get("score") is not None and vol.get("label") != "unknown":
        score += 0.5 * vol["score"]
        comps.append({"name": "Volatility", "value": f"{vol['label']} ({vol.get('source', 'VIX')} {vol.get('level')}"
                      + (", rising" if vol.get("rising") else "") + ")", "score": 0.5 * vol["score"]})
    if br.get("label") and br.get("sectorsCounted"):
        score += 0.5 * br["score"]
        comps.append({"name": "Breadth", "value": br["label"], "score": 0.5 * br["score"]})
    if gam.get("label") != "unknown":
        comps.append({"name": "Dealer gamma (SPY)", "value": gam["label"], "score": 0})
    if futures and futures.get("chg") is not None:
        comps.append({"name": "Futures since close", "value": " · ".join(f"{f['symbol'].lstrip('/')} {f['chg']:+.2%}"
                                                                        for f in futures.get("list") or [futures]), "score": 0})
    if vol.get("stress"):
        bias = "STAND ASIDE"
        why = "Volatility stress (VIX over 30 and rising): premiums are expensive and moves are erratic."
    elif score >= 1.5:
        bias, why = "CALLS", "Indexes are trending up and nothing major disagrees."
    elif score <= -1.5:
        bias, why = "PUTS", "Indexes are trending down and nothing major disagrees."
    else:
        bias, why = "STAND ASIDE", "Signals are mixed: no clear edge for either calls or puts."
    if gam.get("label") == "negative gamma" and bias == "CALLS":
        why += " Dealer gamma is negative, so expect bigger swings: size down."
    if gam.get("label") == "positive gamma" and bias == "STAND ASIDE":
        why += " Positive dealer gamma tends to dampen moves: expect ranges more than breakouts."
    return {"bias": bias, "score": round(score, 2), "why": why, "components": comps,
            "allowLong": bias == "CALLS" or (bias == "STAND ASIDE" and score >= 0 and not vol.get("stress")),
            "allowShort": bias == "PUTS"}


def add_live_prices(market: dict, quotes: dict, ts: float) -> None:
    """Live price and change since the last completed close on each index tile (and live VIX on the volatility
    tile). The trend, score and verdict stay on completed closes, so they don't flip back and forth."""
    vol = market.get("vol") or {}
    vix = (quotes or {}).get("VIX")
    if vix and vol.get("source") == "VIX":
        vol["live"], vol["liveAt"] = round(float(vix), 2), int(ts)
    for sym, px in (quotes or {}).items():
        t = (market.get("trends") or {}).get(sym)
        if t and t.get("close") and px:
            t["live"] = round(float(px), 2)
            t["chgLive"] = float(px) / t["close"] - 1
            t["liveAt"] = int(ts)


def market_snapshot(index_bars: dict, vix_bars=None, sector_bars=None, rsp_bars=None, spy_gex=None,
                    futures=None) -> dict:
    """Everything the market header shows, plus the CALLS / PUTS / STAND ASIDE verdict."""
    sector_bars = sector_bars or {}
    trends = {s: trend_state(b) for s, b in index_bars.items() if b}
    spy = index_bars.get("SPY")
    vol = vol_regime(vix_bars, spy)
    br = breadth(sector_bars, rsp_bars, spy)
    gam = gamma_state(spy_gex)
    bias = market_bias({s: t for s, t in trends.items() if s in INDEXES}, vol, br, gam, futures)
    return {**bias, "trends": trends, "vol": vol, "breadth": br, "gamma": gam,
            "sectors": sector_table(sector_bars, spy) if spy else [], "futures": futures}


# ----------------------------------------------------------------------------- 2. evidence
def t_stat(xs):
    n = len(xs)
    if n < 2:
        return None
    sd = float(np.std(xs, ddof=1))
    return float(np.mean(xs)) / (sd / math.sqrt(n)) if sd > 0 else None


# Long-run prior: research/backtest_swing.py, 1998-2021, 9 symbols, after costs (R per trade, win = +0.3R or better).
# It is blended with your own watchlist's last 5 years, capped at PRIOR_CAP trades so recent data can outvote it.
PRIOR = {
    ("Bollinger reversal", "long"): {"n": 876, "exp": -0.042, "t": -1.28, "win": 0.443},
    ("Bollinger reversal", "short"): {"n": 919, "exp": -0.068, "t": -2.15, "win": 0.417},
    ("Breakout", "long"): {"n": 300, "exp": 0.154, "t": 2.02, "win": 0.46},
    ("Breakout", "short"): {"n": 371, "exp": -0.079, "t": -1.17, "win": 0.315},
    ("Mean reversion", "long"): {"n": 1329, "exp": 0.064, "t": 3.28, "win": 0.451},
    ("Mean reversion", "short"): {"n": 648, "exp": -0.004, "t": -0.15, "win": 0.35},
    ("Pullback", "long"): {"n": 1405, "exp": 0.032, "t": 1.01, "win": 0.414},
    ("Pullback", "short"): {"n": 629, "exp": -0.087, "t": -1.91, "win": 0.347},
    ("Squeeze", "long"): {"n": 175, "exp": 0.069, "t": 0.81, "win": 0.446},
    ("Squeeze", "short"): {"n": 146, "exp": -0.002, "t": -0.02, "win": 0.37},
}
PRIOR_CAP = 300


def pool_evidence(outcomes_by_symbol: dict, cost_r: float = 0.03, prior: dict | None = PRIOR) -> dict:
    """{(setup, side): {"n", "exp", "t", "win", "own": {...}, "prior": {...}}}: every watchlist symbol's past trades
    (R after an average cost) combined with the long-run prior (capped at PRIOR_CAP trades)."""
    pool: dict = {}
    for per in outcomes_by_symbol.values():
        for k, st in per.items():
            for R, _d in st.get("outcomes", []) if isinstance(st, dict) else st:
                pool.setdefault(k, []).append(R - cost_r)
    out = {}
    for k in set(pool) | set(prior or {}):
        xs = pool.get(k, [])
        n1 = len(xs)
        m1 = float(np.mean(xs)) if xs else 0.0
        s1 = float(np.std(xs, ddof=1)) if n1 > 1 else 0.0
        w1 = sum(1 for x in xs if x >= opps.WIN_R) / n1 if n1 else 0.0
        own = {"n": n1, "exp": round(m1, 4), "t": round(t_stat(xs) or 0, 2), "win": round(w1, 4)}
        pr = (prior or {}).get(k)
        if pr:
            n2 = min(pr["n"], PRIOR_CAP)
            m2 = pr["exp"]
            s2 = abs(pr["exp"] * math.sqrt(pr["n"]) / pr["t"]) if pr.get("t") else 0.9
            s2 = s2 or 0.9
            w2 = pr["win"]
        else:
            n2, m2, s2, w2 = 0, 0.0, 0.0, 0.0
        n = n1 + n2
        if n < 2:
            continue
        m = (n1 * m1 + n2 * m2) / n
        var = ((max(n1 - 1, 0)) * s1 ** 2 + (max(n2 - 1, 0)) * s2 ** 2 + n1 * (m1 - m) ** 2 + n2 * (m2 - m) ** 2) / (n - 1)
        t = m / (math.sqrt(var) / math.sqrt(n)) if var > 0 else 0.0
        out[k] = {"n": n, "exp": round(m, 4), "t": round(t, 2), "win": round((n1 * w1 + n2 * w2) / n, 4), "own": own,
                  "se": math.sqrt(var / n) if var > 0 else None,
                  "prior": {"n": pr["n"], "exp": pr["exp"], "t": pr["t"]} if pr else None}
    m_setups = len(out)                       # the "proven" bar adjusts for every setup tracked side by side
    for k, o in out.items():
        o.update(ev.verdict(o, m=m_setups))
        o["paperEligible"] = ev.paper_eligible(o)
    return out


def tradeable(pooled: dict, key) -> tuple[bool, str]:
    """The desk's gate = evidence.paper_eligible (30+ trades, average > 0, t >= 1), with the reason in words."""
    p = pooled.get(key)
    if not p or p["n"] < ev.PAPER_MIN_N:
        return False, "not enough pooled history for this setup"
    if p["exp"] <= 0:
        return False, f"this setup loses on average after costs ({p['exp']:+.2f}R over {p['n']} trades)"
    if p["t"] < ev.PAPER_MIN_T:
        return False, f"edge not statistically clear (t = {p['t']:.1f} over {p['n']} trades)"
    tag = "proven" if p.get("v") == "proven" else "positive, not proven"
    return True, f"{p['exp']:+.2f}R per trade over {p['n']} trades (t = {p['t']:.1f}; {tag})"


def shrink(own: dict | None, pooled: dict) -> dict:
    """Blend a stock's own record with the pooled record: weight n / (n + SHRINK_N0)."""
    n = (own or {}).get("n") or 0
    w = n / (n + SHRINK_N0)
    exp = w * ((own or {}).get("exp") or 0) + (1 - w) * pooled["exp"]
    win = w * ((own or {}).get("win") or pooled["win"]) + (1 - w) * pooled["win"]
    return {"exp": round(exp, 4), "win": round(win, 4), "ownN": n, "weightOwn": round(w, 2)}


# ----------------------------------------------------------------------------- 3. relative strength
def rel_strength(stock_bars, spy_bars, n=RS_DAYS):
    a, b = pct_change(closes(stock_bars), n), pct_change(closes(spy_bars), n)
    if a is None or b is None:
        return None
    return round(a - b, 4)


def correlation(a_bars, b_bars, n=60):
    a, b = closes(a_bars), closes(b_bars)
    m = min(len(a), len(b), n + 1)
    if m < 30:
        return None
    ra, rb = np.diff(np.log(a[-m:])), np.diff(np.log(b[-m:]))
    if np.std(ra) == 0 or np.std(rb) == 0:
        return None
    return float(np.corrcoef(ra, rb)[0, 1])


# ----------------------------------------------------------------------------- 4. targets and contract
def levels(I, i, side, entry, setup):
    """Stop and three targets on the underlying. Stop and Target 2 are the backtested setup's own levels;
    Target 1 = 1R (take a third, stop to break-even); Target 3 = the 60-day extreme beyond T2, else 1.5x T2's
    distance (runner)."""
    sm, tm, hold = opps.SETUPS[setup]
    a = float(I.atr14[i])
    long_ = side == "long"
    sgn = 1 if long_ else -1
    stop = entry - sgn * sm * a
    t1 = entry + sgn * sm * a
    t2 = entry + sgn * tm * a
    lo = max(0, i - 60)
    ext = float(np.max(I.h[lo:i + 1])) if long_ else float(np.min(I.l[lo:i + 1]))
    t3 = ext if (ext - t2) * sgn > 0.25 * a else entry + sgn * 1.5 * tm * a
    if (t2 - t1) * sgn <= 0:          # setups whose target is under 1R (mean reversion): T1 = halfway
        t1 = entry + sgn * 0.5 * tm * a
    return {"stop": stop, "t1": t1, "t2": t2, "t3": t3, "atr": a, "holdDays": hold}


def contract_candidates(rows, spot, call, hold_days, event_by=None, today_dte_floor=None, quote_max_age=None, now_ts=None):
    """Score every listed contract of the right side. Returns (ranked list, rejection counts).
    quote_max_age: seconds; during the session a contract whose own quote is older than this is skipped."""
    side = "C" if call else "P"
    min_dte = max(21, int(math.ceil(2.5 * hold_days * 7 / 5)))
    max_dte = min_dte + 30
    rej: dict = {}
    out = []

    def no(why):
        rej[why] = rej.get(why, 0) + 1

    for r in rows:
        if r["side"] != side:
            continue
        if not (min_dte <= r["dte"] <= max_dte):
            continue
        if event_by and r["exp"] >= event_by:
            no("expires after an earnings/event date"); continue
        if r["bid"] > r["ask"] > 0:
            no("crossed quote (bid above ask)"); continue
        if r["mid"] is None or r["mid"] < 0.30:
            no("premium under $0.30"); continue
        if quote_max_age and r.get("qt") and now_ts and now_ts - float(r["qt"]) / 1000 > quote_max_age:
            no("option quote is stale"); continue
        iv = r["iv"] if 0.03 < r["iv"] < 4 else None
        if iv is None:
            no("no implied vol"); continue
        d = opps.bs_delta(spot, r["strike"], r["t"], iv, call)
        if not (DELTA_LO <= abs(d) <= DELTA_HI):
            continue
        spr = (r["ask"] - r["bid"]) / r["mid"]
        if spr > 0.08 and (r["ask"] - r["bid"]) > 0.05:
            no("bid/ask spread over 8% of the price"); continue
        if r["oi"] < 250:
            no("open interest under 250"); continue
        # Greeks from Black-Scholes at the contract's own IV (consistent units for every row)
        g = greeks(spot, r["strike"], r["t"], iv, call)
        theta_pct = -g["theta"] / r["mid"]
        if theta_pct > MAX_THETA_PCT:
            no(f"time decay over {MAX_THETA_PCT:.1%} of the premium per day"); continue
        # quality 0..1: tight spread, deep liquidity, delta near the target, slow decay
        q = (0.35 * max(0, 1 - spr / 0.08) + 0.25 * min(1, math.log10(max(r["oi"], 1)) / 4)
             + 0.25 * max(0, 1 - abs(abs(d) - DELTA_TARGET) / 0.10) + 0.15 * max(0, 1 - theta_pct / MAX_THETA_PCT))
        out.append({**r, "iv": iv, "delta": round(d, 3), "gamma": g["gamma"], "theta": g["theta"], "vega": g["vega"],
                    "spreadPct": round(spr, 4), "thetaPct": round(theta_pct, 4), "quality": round(q, 3)})
    out.sort(key=lambda r: -r["quality"])
    return out, rej, (min_dte, max_dte)


def greeks(S, K, t, iv, call, r=RISK_FREE_RATE):
    sd = iv * math.sqrt(t)
    d1 = (math.log(S / K) + (r + 0.5 * iv * iv) * t) / sd
    d2 = d1 - sd
    pdf = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    N = opps.ncdf
    gamma = pdf / (S * sd)
    vega = S * pdf * math.sqrt(t) / 100                         # per 1 vol point
    if call:
        theta = (-S * pdf * iv / (2 * math.sqrt(t)) - r * K * math.exp(-r * t) * N(d2)) / 365
    else:
        theta = (-S * pdf * iv / (2 * math.sqrt(t)) + r * K * math.exp(-r * t) * N(-d2)) / 365
    return {"gamma": round(gamma, 5), "theta": round(theta, 4), "vega": round(vega, 4)}


def option_ladder(c, spot, call, lv, hold_days, sym=""):
    """Option prices at the stop and the three targets, after the time each typically takes (T1: a third of the
    holding period; T2: half; T3: the whole period). The stop is valued at the END of the holding period: a stop
    hit late has lost the most to time decay, so the risk used for sizing is the worst case within the plan
    (a gap through the stop can still lose more). Entry = the mid; the realistic fill and exits (ask in, bid out)
    and commissions are in the risk and the R:R."""
    k, t, iv = c["strike"], c["t"], c["iv"]
    adj = c["mid"] - opps.bs_price(spot, k, t, iv, call)

    def at(u, days):
        dt = opps.years(days)
        tl = max(t - dt, 1e-6)
        return max(0.01, opps.bs_price(u, k, tl, iv, call) + adj * tl / t)

    half = (c["ask"] - c["bid"]) / 2
    buy = c["ask"]
    vals = {"stop": at(lv["stop"], max(1, hold_days)), "t1": at(lv["t1"], max(1, hold_days / 3)),
            "t2": at(lv["t2"], max(1, hold_days / 2)), "t3": at(lv["t3"], hold_days)}
    sell = {k_: max(0.0, v - half * v / c["mid"]) for k_, v in vals.items()}     # same % spread at exit
    risk = (buy - sell["stop"]) * 100 + 2 * OPT_COMM
    rr = {k_: round(((sell[k_] - buy) * 100 - 2 * OPT_COMM) / risk, 2) if risk > 0 else None for k_ in ("t1", "t2", "t3")}
    return {"entryMid": opps.tick(c["mid"], sym), "entryMax": opps.tick(c["mid"] + 0.25 * (c["ask"] - c["mid"]) * 2, sym),
            "stop": opps.tick(vals["stop"], sym), "t1": opps.tick(vals["t1"], sym), "t2": opps.tick(vals["t2"], sym),
            "t3": opps.tick(vals["t3"], sym), "riskPerContract": round(risk, 2), "rr": rr}


# ----------------------------------------------------------------------------- 5. score, size, select
@dataclass
class Score:
    parts: dict = field(default_factory=dict)

    def add(self, name, pts, max_pts, why):
        self.parts[name] = {"points": round(pts, 1), "max": max_pts, "why": why}

    @property
    def total(self):
        return round(sum(p["points"] for p in self.parts.values()), 1)


def confidence(evid: dict, pooled_key: dict, bias: dict, side: str, rs, contract_q, ev_per_risk, rel_vol=None,
               rr_t2=None) -> Score:
    """0-100, every part shown. Evidence dominates because it is the only part with a measured record."""
    sc = Score()
    exp, t = evid["exp"], pooled_key["t"]
    sc.add("Evidence", min(35, max(0, 35 * min(1, exp / 0.15) * min(1, t / 3))), 35,
           f"expected {exp:+.2f}R per trade after costs (stock's own record weighted {evid['weightOwn']:.0%}), pooled t = {t:.1f}")
    long_ = side == "long"
    align = (bias["bias"] == "CALLS") if long_ else (bias["bias"] == "PUTS")
    sc.add("Market", 20 if align else 8 if (long_ and bias["allowLong"]) else 0, 20,
           f"market bias {bias['bias']} (score {bias['score']:+.1f})")
    if rs is not None:
        r = rs if long_ else -rs
        sc.add("Relative strength", min(15, max(0, 15 * r / 0.10)), 15, f"{rs:+.1%} vs SPY over 3 months")
    else:
        sc.add("Relative strength", 7.5, 15, "is the benchmark itself")
    sc.add("Contract quality", 15 * (contract_q or 0), 15, "spread, open interest, delta and decay")
    evr_ = ev_per_risk or 0
    sc.add("Option value", min(15, max(0, 15 * evr_ / 0.25)), 15,
           f"expected {evr_:+.2f} per $1 risked on the option after spread and commissions")
    return sc


def size_position(risk_per_contract: float, account: float, risk_pct: float, open_risk: float = 0.0,
                  max_heat_pct: float = 5.0) -> dict:
    """Contracts so that a stop-out loses at most risk_pct of the account, and total open risk stays under
    max_heat_pct."""
    if not risk_per_contract or risk_per_contract <= 0 or not account:
        return {"contracts": 0, "why": "account size not set"}
    budget = account * risk_pct / 100
    heat_left = max(0.0, account * max_heat_pct / 100 - open_risk)
    n = int(min(budget, heat_left) // risk_per_contract)
    why = (f"{n} x ${risk_per_contract:,.0f} risk = ${n * risk_per_contract:,.0f} "
           f"({n * risk_per_contract / account:.2%} of ${account:,.0f})")
    if n == 0:
        why = (f"one contract risks ${risk_per_contract:,.0f}, more than the "
               + (f"${budget:,.0f} per-trade limit" if budget < risk_per_contract else f"${heat_left:,.0f} of open-risk room left"))
    return {"contracts": n, "riskDollars": round(n * risk_per_contract, 2), "budget": round(budget, 2),
            "heatLeft": round(heat_left, 2), "why": why}


def select(cands: list[dict], max_picks=MAX_PICKS, corr_fn=None) -> tuple[list, list]:
    """Best first; one pick per symbol; skip a pick too correlated with one already chosen."""
    picks, dropped = [], []
    for c in sorted(cands, key=lambda x: -x["confidence"]):
        if any(p["symbol"] == c["symbol"] for p in picks):
            dropped.append({**c, "dropReason": "another setup on the same symbol ranks higher"}); continue
        if corr_fn:
            hit = next((p for p in picks if (corr_fn(c["symbol"], p["symbol"]) or 0) > MAX_CORR and p["side"] == c["side"]), None)
            if hit:
                dropped.append({**c, "dropReason": f"moves with {hit['symbol']} (correlation over {MAX_CORR}), which ranks higher"}); continue
        if len(picks) >= max_picks:
            dropped.append({**c, "dropReason": f"only the top {max_picks} are shown"}); continue
        picks.append(c)
    return picks, dropped


# ----------------------------------------------------------------------------- 6. the whole desk
def evaluate(universe: dict, market: dict, chain_fn, risk: dict, positions: list | None = None,
             now=None, max_picks=MAX_PICKS, quote_max_age=None, need_live=False) -> dict:
    """The desk for one moment.
    universe: {symbol: {"bars": completed daily bars, "bt": opps.backtest(bars), "price": live price or None}}
              (must include "SPY" for relative strength)
    market:   market_bias() output plus "trends", "vol", "breadth", "sectors", "gamma"
    chain_fn: symbol -> Schwab chain dict (only called for signals that pass the price-based gates)
    risk:     {"account", "riskPct", "maxHeatPct", "maxPositions"}
    positions: open positions [{"underlying", "direction": +1/-1, "risk": $}] for heat, count and correlation
    Returns {"picks", "rejected", "evidence", "noTrade", "risk"}."""
    import gex                                    # local: keeps desk importable without the chain code
    positions = positions or []
    spy = (universe.get("SPY") or {}).get("bars")
    pooled = pool_evidence({s: u["bt"] for s, u in universe.items() if u.get("bt")})
    open_risk = sum(max(0.0, p.get("risk") or 0) for p in positions)
    n_open = len({p["underlying"] for p in positions})
    rejected, cands = [], []

    def reject(sym, setup, side, why, stage):
        rejected.append({"symbol": sym, "setup": setup, "side": side, "reason": why, "stage": stage})

    for sym, u in universe.items():
        bars = u.get("bars") or []
        ok, why = opps.liquid(bars)
        if not ok:
            continue
        I = opps.indicators(bars)
        i = len(bars) - 1
        sigs = opps.signals_at(I, i)
        if not sigs:
            continue
        sides = {sd for _, sd in sigs}
        for setup, side in sigs:
            long_ = side == "long"
            key = (setup, side)
            if len(sides) > 1:
                reject(sym, setup, side, "call and put signals on the same stock today", "conflict"); continue
            ok, ev_txt = tradeable(pooled, key)
            if not ok:
                reject(sym, setup, side, ev_txt, "evidence"); continue
            if not (market["allowLong"] if long_ else market["allowShort"]):
                reject(sym, setup, side, f"market bias is {market['bias']}", "market"); continue
            rs = None if sym == "SPY" or not spy else rel_strength(bars, spy)
            if rs is not None and ((rs <= 0) if long_ else (rs >= 0)):
                reject(sym, setup, side, f"{'lagging' if long_ else 'leading'} SPY by {abs(rs):.1%} over 3 months", "relative strength"); continue
            if need_live and not u.get("price"):
                # in market hours the entry check needs today's price; yesterday's close would pass a missed entry
                reject(sym, setup, side, "no live quote from Schwab: the entry can't be checked", "data"); continue
            price = u.get("price") or float(I.c[i])
            price_src = "live" if u.get("price") else "close"
            a = float(I.atr14[i])
            moved = (price - I.c[i]) * (1 if long_ else -1)
            if moved > 0.6 * a:
                reject(sym, setup, side, f"entry missed: already {moved / a:.1f} ATR past the signal", "entry"); continue
            sm_ = opps.SETUPS[setup][0]
            if -moved >= sm_ * a:          # the stop measured from the signal close has already been hit
                reject(sym, setup, side, f"already through the stop: {-moved / a:.1f} ATR against the signal", "entry"); continue
            lv = levels(I, i, side, price, setup)
            evid = shrink(u["bt"].get(key), pooled[key])
            cands.append({"symbol": sym, "setup": setup, "side": side, "price": price, "priceSrc": price_src, "I": I, "i": i, "lv": lv,
                          "evid": evid, "pooled": pooled[key], "rs": rs, "evText": ev_txt,
                          "relVol": float(I.v[i] / I.vavg20[i]) if I.vavg20[i] == I.vavg20[i] and I.vavg20[i] > 0 else None})
    # contracts, only for what survived (chain requests are the expensive part)
    priced = []
    for c in sorted(cands, key=lambda x: -x["evid"]["exp"]):
        sym, side, price, lv = c["symbol"], c["side"], c["price"], c["lv"]
        call = side == "long"
        try:
            chain = chain_fn(sym)
        except Exception as e:  # noqa: BLE001
            reject(sym, c["setup"], side, f"option chain unavailable: {str(e)[:80]}", "contract"); continue
        rows = opps.chain_rows(chain, now)
        event_by, event_txt = None, None
        try:
            evs = gex.detect_events(gex.term_structure(gex.flatten_chain(chain, 90, now), price), price)
            evs = [e for e in evs if e.get("by")]
            if evs:
                first = min(evs, key=lambda e: e["by"])
                event_by = first["by"]
                event_txt = f"event priced in by {event_by} (move about ±{first.get('move', '?')})"
        except Exception:  # noqa: BLE001
            pass
        conts, rej, (d0, d1) = contract_candidates(rows, price, call, lv["holdDays"], event_by, quote_max_age=quote_max_age,
                                                   now_ts=(now or datetime.now(timezone.utc)).timestamp())
        if not conts:
            top = ", ".join(f"{k} ({v})" for k, v in sorted(rej.items(), key=lambda kv: -kv[1])[:2]) or "no contracts listed"
            reject(sym, c["setup"], side, f"no contract passes the rules {d0}-{d1} days out: {top}", "contract"); continue
        best = None
        for k in conts[:6]:                        # the best few by quality: pick by option value after costs
            lad = option_ladder(k, price, call, lv, lv["holdDays"], sym)
            oev = opps.option_ev(k, price, call, abs(price - lv["stop"]),
                                 outcomes=[(r, d) for r, d in (u_out(c, universe))], days_hold=lv["holdDays"])
            evr = (oev or {}).get("evPerRisk")
            if evr is None:
                continue
            if best is None or evr > best[2]:
                best = (k, lad, evr, oev)
        if best is None and not u_out(c, universe):
            reject(sym, c["setup"], side, "no past trades of this setup to replay on the option, so its value after "
                   "costs can't be checked", "option value"); continue
        if not best or best[2] <= 0:
            reject(sym, c["setup"], side, "the option loses money after the spread, decay and commissions"
                   + (f" ({best[2]:+.2f} per $1 risked)" if best else ""), "option value"); continue
        k, lad, evr, oev = best
        rr2 = lad["rr"].get("t2")
        if rr2 is None or rr2 < 1.0:
            reject(sym, c["setup"], side, f"option reward to Target 2 only {rr2}x the risk after costs", "reward/risk"); continue
        rv = realized_vol(closes(universe[sym]["bars"]), 20)
        warns = []
        if event_txt and k["exp"] >= (event_by or "9999"):
            warns.append(event_txt)
        if rv and k["iv"] > RICH_IV * rv:
            warns.append(f"options are expensive: IV {k['iv']:.0%} vs {rv:.0%} realized")
        if k["spreadPct"] > 0.05:
            warns.append(f"wide spread ({k['spreadPct']:.0%} of the price): use a limit order")
        if k["thetaPct"] > 0.01:
            warns.append(f"time decay {k['thetaPct']:.1%} of the premium per day")
        if market.get("gamma", {}).get("label") == "negative gamma":
            warns.append("SPY dealer gamma is negative: expect bigger swings")
        sc = confidence(c["evid"], c["pooled"], market, side, c["rs"], k["quality"], evr, c["relVol"], rr2)
        if rv and k["iv"] > RICH_IV * rv:
            sc.parts["Contract quality"]["points"] = round(sc.parts["Contract quality"]["points"] * 0.5, 1)
            sc.parts["Contract quality"]["why"] += " (halved: IV rich)"
        priced.append({**{kk: vv for kk, vv in c.items() if kk not in ("I", "lv")}, "contract": k, "ladder": lad,
                       "optionEV": oev, "evPerRisk": evr, "warnings": warns, "score": sc, "confidence": sc.total,
                       "levels": {kk: round(vv, 2) for kk, vv in lv.items() if kk != "holdDays"}, "holdDays": lv["holdDays"],
                       "iv": k["iv"], "rv": rv})
    # correlation with open positions and between picks
    bars_of = {s: u["bars"] for s, u in universe.items()}

    def corr(a, b):
        if a not in bars_of or b not in bars_of:
            return None
        return correlation(bars_of[a], bars_of[b])
    keep = []
    for p in priced:
        dirn = 1 if p["side"] == "long" else -1
        hit = next((q for q in positions if q.get("direction") == dirn and q["underlying"] != p["symbol"]
                    and (corr(p["symbol"], q["underlying"]) or 0) > MAX_CORR), None)
        held = next((q for q in positions if q["underlying"] == p["symbol"]), None)
        if held:
            reject(p["symbol"], p["setup"], p["side"], "you already hold a position in it", "portfolio"); continue
        if hit:
            reject(p["symbol"], p["setup"], p["side"], f"moves with your open {hit['underlying']} position (correlation over {MAX_CORR})", "portfolio"); continue
        keep.append(p)
    # a trade whose single contract risks more than the per-trade limit can't be taken in this account: it is
    # shown apart ("too large for your risk limit"), never as one of the trades
    oversize = []
    budget = (risk.get("account") or 0) * risk.get("riskPct", 1.0) / 100
    if budget > 0:
        fit = []
        for p in keep:
            (fit if p["ladder"]["riskPerContract"] <= budget else oversize).append(p)
        for p in oversize:
            reject(p["symbol"], p["setup"], p["side"], f"one contract risks ${p['ladder']['riskPerContract']:,.0f}, over your "
                   f"${budget:,.0f} per-trade limit", "size")
        keep = fit
    room = max(0, risk.get("maxPositions", 5) - n_open)
    picks, dropped = select(keep, max_picks=min(max_picks, room) if room else 0, corr_fn=corr)
    for d in dropped:
        reject(d["symbol"], d["setup"], d["side"], d["dropReason"] if room else
               f"{n_open} positions already open (limit {risk.get('maxPositions', 5)})", "ranking")
    heat_used = open_risk
    out = []
    for rank, p in enumerate(picks, 1):
        sz = size_position(p["ladder"]["riskPerContract"], risk.get("account") or 0, risk.get("riskPct", 1.0),
                           heat_used, risk.get("maxHeatPct", 5.0))
        heat_used += sz.get("riskDollars") or 0
        out.append(ticket(p, rank, sz, market))
    why_none = None
    if not out:
        stages = {}
        for r in rejected:
            stages[r["stage"]] = stages.get(r["stage"], 0) + 1
        why_none = ("No trade today. " + (market["why"] + " " if market["bias"] == "STAND ASIDE" else "")
                    + ("Signals stopped at: " + ", ".join(f"{k} ({v})" for k, v in sorted(stages.items(), key=lambda kv: -kv[1]))
                       if stages else "No setups fired on the last completed bar."))
    ev_table = [{"setup": k[0], "side": k[1], **v, "tradeable": tradeable(pooled, k)[0]} for k, v in sorted(pooled.items())]
    big = [ticket(p, None, size_position(p["ladder"]["riskPerContract"], risk.get("account") or 0, risk.get("riskPct", 1.0),
                                         heat_used, risk.get("maxHeatPct", 5.0)), market)
           for p in _one_per_symbol(sorted(oversize, key=lambda x: -x["confidence"]))[:max_picks]]
    return {"picks": out, "oversize": big, "rejected": rejected, "evidence": ev_table, "noTrade": why_none,
            "risk": {"openRisk": round(open_risk, 2), "openPositions": n_open, **risk,
                     "heatAfter": round(heat_used, 2)}}


def u_out(c, universe):
    """The stock's own backtest trades for this setup (R, days held), for replaying on the option."""
    st = (universe[c["symbol"]].get("bt") or {}).get((c["setup"], c["side"])) or {}
    outs = list(st.get("outcomes") or [])
    if len(outs) >= 20:
        return outs
    # too few of its own: borrow the pooled trades of this setup from the whole universe
    pool = []
    for u in universe.values():
        pool += list(((u.get("bt") or {}).get((c["setup"], c["side"])) or {}).get("outcomes") or [])
    return pool or outs


def ticket(p, rank, sz, market) -> dict:
    """Everything the trader needs, in one record."""
    k, lad, lv = p["contract"], p["ladder"], p["levels"]
    call = p["side"] == "long"
    reasons = [opps.SETUP_WHY.get((p["setup"], p["side"]), p["setup"]),
               f"Evidence: {p['evText']}",
               f"Market: {market['bias']} ({market['why']})",
               (f"Relative strength: {p['rs']:+.1%} vs SPY over 3 months" if p["rs"] is not None else "Benchmark ETF"),
               f"Contract: delta {abs(k['delta']):.2f}, {k['dte']} days, spread {k['spreadPct']:.1%}, OI {k['oi']:,}, "
               f"decay {k['thetaPct']:.1%}/day",
               f"Option value after costs: {p['evPerRisk']:+.2f} per $1 risked"]
    if p.get("relVol") and p["relVol"] >= 1.5:
        reasons.append(f"Volume {p['relVol']:.1f}x normal")
    hold = p["holdDays"]
    return {"rank": rank, "symbol": p["symbol"], "dir": "CALL" if call else "PUT", "side": p["side"], "setup": p["setup"],
            "exp": k["exp"], "dte": k["dte"], "strike": k["strike"], "optionSymbol": k.get("sym"),
            "bid": k["bid"], "ask": k["ask"], "mid": round(k["mid"], 2), "entry": {"limit": lad["entryMid"], "max": lad["entryMax"]},
            "priceSrc": p.get("priceSrc", "live"),
            "under": {"price": round(p["price"], 2), "stop": lv["stop"], "t1": lv["t1"], "t2": lv["t2"], "t3": lv["t3"],
                      "entryZone": [round(p["price"] - 0.25 * lv["atr"], 2), round(p["price"] + 0.25 * lv["atr"], 2)]},
            "option": {"stop": lad["stop"], "t1": lad["t1"], "t2": lad["t2"], "t3": lad["t3"]},
            "rr": lad["rr"], "riskPerContract": lad["riskPerContract"], "size": sz,
            "greeks": {"delta": k["delta"], "gamma": k["gamma"], "theta": k["theta"], "vega": k["vega"], "iv": round(k["iv"], 4),
                       "rv20": round(p["rv"], 4) if p.get("rv") else None},
            "liquidity": {"oi": k["oi"], "volume": k.get("vol"), "spreadPct": k["spreadPct"]},
            "hold": f"up to {hold} trading days", "holdDays": hold, "bias": market.get("bias"),
            "stock": mg.stock_plan(p["price"], lv["stop"], lv["t1"], lv["t2"], lv["t3"], p["side"], (sz or {}).get("budget")),
            "confidence": p["confidence"], "scoreParts": p["score"].parts, "reasons": reasons, "warnings": p["warnings"],
            "evidence": {"pooled": p["pooled"], "blended": p["evid"]}, "optionEV": p["optionEV"],
            "plan": [f"Buy {('CALL' if call else 'PUT')} with a limit at {lad['entryMid']:.2f}; don't pay over {lad['entryMax']:.2f}.",
                     f"Stop: exit as soon as {p['symbol']} trades {'below' if call else 'above'} {lv['stop']:.2f} (option about {lad['stop']:.2f}).",
                     f"Target 1 {lv['t1']:.2f}: sell a third, move the stop to break-even.",
                     f"Target 2 {lv['t2']:.2f}: sell another third.",
                     f"Target 3 {lv['t3']:.2f}: sell the rest, or exit after {hold} trading days, whichever comes first."]}


# ----------------------------------------------------------------------------- 7. paper trading
def paper_resolve(pick: dict, bars_after: list[dict]) -> dict | None:
    """Score one logged pick on the daily bars AFTER the day it was shown, the way the ticket says to trade it:
    stop (whole position), a third at T1 then stop to break-even, a third at T2, the rest at T3 or the time stop.
    Stop checked first inside a bar; gaps fill at the open. Option exits re-priced with the entry IV, sold at the
    bid (same % spread as at entry), $0.65 per contract each way. Returns None while the trade is still open."""
    u = pick["under"]
    long_ = pick["side"] == "long"
    sgn = 1 if long_ else -1
    entry = u["price"]
    stop = u["stop"]
    risk_u = abs(entry - stop)
    if risk_u <= 0:
        return None
    left, done_r, legs = 1.0, 0.0, []
    hit1 = hit2 = False
    hold = pick["holdDays"]
    for n, b in enumerate(bars_after[:hold], 1):
        o, h, lo, cl = b["open"], b["high"], b["low"], b["close"]
        adverse = lo if long_ else h
        fav = h if long_ else lo
        if (o - stop) * sgn <= 0:                        # gapped through the stop
            legs.append((left, o, n, "stop (gap)")); left = 0; break
        if (adverse - stop) * sgn <= 0:
            legs.append((left, stop, n, "stop" if not hit1 else "break-even stop")); left = 0; break
        if not hit1 and (fav - u["t1"]) * sgn >= 0:
            legs.append((1 / 3, u["t1"], n, "target 1")); left -= 1 / 3; hit1 = True; stop = entry
        if hit1 and not hit2 and (fav - u["t2"]) * sgn >= 0:
            legs.append((1 / 3, u["t2"], n, "target 2")); left -= 1 / 3; hit2 = True
        if hit2 and (fav - u["t3"]) * sgn >= 0:
            legs.append((left, u["t3"], n, "target 3")); left = 0; break
    else:
        if len(bars_after) < hold:
            return None                                   # still open
        legs.append((left, bars_after[hold - 1]["close"], hold, "time")); left = 0
    if left > 1e-9:
        return None
    for frac, px, _, _ in legs:
        done_r += frac * (px - entry) * sgn / risk_u
    # option P/L per contract
    k, iv, call = pick["strike"], pick["greeks"]["iv"], pick["dir"] == "CALL"
    t0 = max(pick["dte"], 1) / 365
    mid0 = pick["mid"]
    half_pct = (pick["ask"] - pick["bid"]) / 2 / mid0 if mid0 else 0
    adj = mid0 - opps.bs_price(entry, k, t0, iv, call)
    pnl = 0.0
    for frac, px, n, _ in legs:
        tl = max(t0 - opps.years(n), 1e-6)
        v = max(0.0, opps.bs_price(px, k, tl, iv, call) + adj * tl / t0)
        pnl += frac * ((v * (1 - half_pct)) - pick["ask"]) * 100
    pnl -= 2 * OPT_COMM
    return {"stockR": round(done_r, 3), "optionPnl": round(pnl, 2), "optionR": round(pnl / pick["riskPerContract"], 3)
            if pick.get("riskPerContract") else None, "exitDay": _bar_day(bars_after[legs[-1][2] - 1]) if legs else None,
            "exits": [{"frac": round(f, 3), "price": round(px, 2), "day": n, "how": h}
                                                                for f, px, n, h in legs]}


def _bar_day(b):
    if b.get("date"):
        return b["date"]
    return datetime.fromtimestamp(b["time"], timezone.utc).date().isoformat() if b.get("time") else None


def _one_per_symbol(rows):
    """Keep the first row of each symbol (rows come best first): two setups on one stock are one trade."""
    seen, out = set(), []
    for r in rows:
        if r["symbol"] not in seen:
            seen.add(r["symbol"]); out.append(r)
    return out


class PaperBook:
    """Every desk pick, logged when first shown (one per symbol/setup/side/day), scored when it finishes."""

    def __init__(self, path):
        from pathlib import Path
        self.path = Path(path)

    def read(self) -> list:
        import json
        try:
            d = json.loads(self.path.read_text())
            return d if isinstance(d, list) else []
        except (OSError, ValueError):
            return []

    def write(self, rows):
        import json
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(rows[-5000:]))
        tmp.replace(self.path)

    def log(self, picks: list, day: str, ts: int) -> int:
        rows = self.read()
        have = {r["id"] for r in rows}
        # the same contract on the same day is one paper trade, even when two setups point to it
        held = {(r["symbol"], r.get("dir"), r.get("exp"), r.get("strike"), r["day"]) for r in rows}
        n = 0
        for p in picks:
            pid = f"{p['symbol']}|{p['setup']}|{p['side']}|{day}"
            key = (p["symbol"], p.get("dir"), p.get("exp"), p.get("strike"), day)
            if pid in have or key in held:
                continue
            have.add(pid); held.add(key)
            rows.append({**{k: p[k] for k in ("symbol", "dir", "side", "setup", "exp", "dte", "strike", "optionSymbol", "bid",
                                               "ask", "mid", "under", "option", "rr", "riskPerContract", "greeks", "holdDays",
                                               "confidence")}, "bias": p.get("bias"), "stock": p.get("stock"), "id": pid, "day": day, "shown": ts, "result": None,
                         "kind": "pick" if p.get("rank") else "oversize"})
            n += 1
        if n:
            self.write(rows)
        return n

    def resolve(self, bars_fn) -> int:
        """bars_fn(symbol) -> daily bars with 'date' (YYYY-MM-DD) or 'time' (epoch). Scores finished picks."""
        from datetime import datetime, timezone
        rows = self.read()
        n = 0
        for r in rows:
            if r.get("result") is not None:
                continue
            try:
                bars = bars_fn(r["symbol"])
            except Exception:  # noqa: BLE001
                continue
            after = [b for b in bars if (b.get("date") or datetime.fromtimestamp(b["time"], timezone.utc).date().isoformat()) > r["day"]]
            res = paper_resolve(r, after)
            if res:
                r["result"] = res
                n += 1
        if n:
            self.write(rows)
        return n

    def summary(self) -> dict:
        rows = self.read()
        done = [r for r in rows if r.get("result")]
        opt = [r["result"]["optionPnl"] for r in done]
        sr = [r["result"]["stockR"] for r in done]
        by = {}
        for r in done:
            by.setdefault(f"{r['setup']} | {r['side']}", []).append(r["result"]["optionPnl"])
        out = {"logged": len(rows), "open": len(rows) - len(done), "closed": len(done)}
        if done:
            wins = [x for x in opt if x > 0]
            losses = [x for x in opt if x <= 0]
            eq = np.cumsum(opt)
            out.update({"winRate": round(len(wins) / len(done), 3), "avgOptionPnl": round(float(np.mean(opt)), 2),
                        "totalOptionPnl": round(float(eq[-1]), 2), "avgStockR": round(float(np.mean(sr)), 3),
                        "profitFactor": round(sum(wins) / -sum(losses), 2) if losses and sum(losses) < 0 else None,
                        "maxDrawdown": round(float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq]))), 2),
                        "bySetup": {k: {"n": len(v), "avgPnl": round(float(np.mean(v)), 2)} for k, v in by.items()}})
        out["recent"] = [{**{k: r.get(k) for k in ("day", "symbol", "dir", "strike", "exp", "setup", "ask", "confidence", "result")},
                          "kind": r.get("kind", "pick")} for r in rows[-15:]][::-1]
        # graduation counts the desk's own picks only, not the too-large trades logged beside them
        picks = [r["result"]["optionPnl"] for r in done if r.get("kind", "pick") == "pick"]
        out["closedPicks"] = len(picks)
        out["avgPickPnl"] = round(float(np.mean(picks)), 2) if picks else None
        out["graduated"] = len(picks) >= 30 and (out["avgPickPnl"] or 0) > 0
        return out


# ----------------------------------------------------------------------------- 8. risk settings
RISK_DEFAULTS = {"account": None, "riskPct": 1.0, "maxHeatPct": 5.0, "maxPositions": 5}


def risk_settings(path) -> dict:
    import json
    from pathlib import Path
    try:
        d = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        d = {}
    return {k: d.get(k, v) for k, v in RISK_DEFAULTS.items()}


def save_risk_settings(path, body: dict) -> dict:
    import json
    from pathlib import Path
    s = risk_settings(path)

    def num(k, lo, hi, cast=float):
        if k in body:
            try:
                v = cast(body[k])
            except (TypeError, ValueError):
                raise ValueError(f"{k} must be a number")
            if not (lo <= v <= hi):
                raise ValueError(f"{k} must be between {lo} and {hi}")
            s[k] = v
    if body.get("account") in (None, ""):
        if "account" in body:
            s["account"] = None
    else:
        num("account", 100, 1e9)
    num("riskPct", 0.1, 5.0)
    num("maxHeatPct", 0.5, 30.0)
    num("maxPositions", 1, 20, int)
    p = Path(path)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(p)
    return s
