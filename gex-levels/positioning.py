"""Estimated dealer positioning model.

Nobody outside the exchanges and the clearing house can see what dealers (market makers) actually hold. This module
estimates it from what Schwab does publish, and keeps every number in one of three classes, which the page shows
as a badge next to it:

  DATA   what Schwab reported: price, open interest, volume, bid/ask, implied vol, Schwab's own greeks
  CALC   arithmetic on DATA with no assumption about who holds what (per-contract Black-Scholes greeks,
         open-interest walls, put/call ratios, the overnight change in open interest)
  MODEL  anything that needs a guess about the dealer's side of the trade: dealer gamma / delta / vanna / charm
         exposure, the gamma flip, the GEX walls, hedging pressure, which side of a trade the customer was on

How the dealer book is estimated, per contract (signed contracts, + = dealers long):
  1. Standard assumption (the industry default): customers buy puts and sell calls, so dealers are long every
     call and short every put in open interest.
  2. Flow-adjusted book (dealer.py): open interest that appeared on days the app classified the trades is split
     into customer-long / customer-short using the bought/sold flow; the rest keeps the standard assumption.
  3. Today: open interest only updates overnight, so today's classified flow is applied on top. Whether a trade
     opened or closed a position does not matter for the dealer: if a dealer took the other side, the dealer's
     position moves by minus the customer's net buying either way. `participation` is the assumed share of
     customer volume that a dealer took (1.0 = all of it, the same assumption standard GEX makes).

All greeks are Black-Scholes at the cleaned implied vol (gex.clean_iv), the app's one risk-free rate, no dividends,
sticky-strike (each contract keeps its IV when price moves). Exposures are in $ millions.
"""
from __future__ import annotations

import math
from datetime import date, datetime, timezone

import numpy as np

import gex
from dealer import dealer_position
from rates import RISK_FREE_RATE

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    ET = None

MODEL_VERSION = "dealer-positioning 1.0"
YEAR_S = 365 * 86400
DAY_T = 1 / 365
CHARM_FLOOR = gex.CHARM_FLOOR            # charm for a contract expiring inside the horizon: measured to 30 min before
MOVES = (-0.02, -0.01, -0.005, 0.005, 0.01, 0.02)
GRID_N = 161
DATA, CALC, MODEL = "data", "calc", "model"

ASSUMPTIONS = [
    "Dealers are assumed to be the counterparty to customer trades. Customer-to-customer trades (and trades between "
    "dealers) are invisible in public data and would make every MODEL number smaller or a different sign.",
    "Where no flow was classified, dealers are assumed long calls and short puts (customers buy puts, sell calls). "
    "Covered-call sellers and put sellers make this right; call buyers and put sellers make it wrong.",
    "Customer side of a trade comes from the trade price vs the bid/ask at the time (at/above the ask = customer "
    "bought, at/below the bid = sold). Spreads and multi-leg orders print at prices between the quotes and are split "
    "leg by leg, so they can be misread.",
    "Dealers are assumed to hedge their option delta in the underlying, so their hedge is the opposite of their option "
    "delta and changes with gamma, vanna and charm. Real desks hedge in futures, other options or not at all.",
    "Greeks are Black-Scholes at each contract's cleaned implied vol, no dividends, the app's single risk-free rate. "
    "Price-move scenarios keep each contract's IV fixed (sticky strike) and do not let time pass.",
    "Open interest is the previous trading day's (published overnight by OCC). Today's new positions only appear in "
    "it tomorrow; until then they are estimated from today's classified flow.",
]


# ---------------------------------------------------------------- math
_P = 0.3275911
_A = (0.254829592, -0.284496736, 1.421413741, -1.453152027, 1.061405429)


def _erf(x):
    """erf, vectorised (Abramowitz & Stegun 7.1.26, |error| < 1.5e-7): fast enough for the price grids."""
    x = np.asarray(x, dtype=float)
    s = np.sign(x)
    a = np.abs(x)
    t = 1.0 / (1.0 + _P * a)
    y = 1.0 - (((((_A[4] * t + _A[3]) * t) + _A[2]) * t + _A[1]) * t + _A[0]) * t * np.exp(-a * a)
    return s * y


def ncdf(x):
    return 0.5 * (1.0 + _erf(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def greeks(s, k, iv, t, is_call, r=RISK_FREE_RATE):
    """Black-Scholes delta, gamma (per $1) and vanna (d delta / d vol, vol as a decimal). Broadcasts: s may be a column
    of prices (grid) against rows of contracts."""
    s = np.asarray(s, dtype=float)
    st = iv * np.sqrt(t)
    d1 = (np.log(s / k) + (r + 0.5 * iv * iv) * t) / st
    d2 = d1 - st
    pdf = np.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
    nd = ncdf(d1)
    delta = np.where(is_call, nd, nd - 1.0)
    gamma = pdf / (s * st)
    vanna = -pdf * d2 / iv
    return delta, gamma, vanna


def delta_only(s, k, iv, t, is_call, r=RISK_FREE_RATE):
    st = iv * np.sqrt(t)
    d1 = (np.log(np.asarray(s, dtype=float) / k) + (r + 0.5 * iv * iv) * t) / st
    nd = ncdf(d1)
    return np.where(is_call, nd, nd - 1.0)


def _f(x, nd=2):
    """Round for JSON; NaN / inf -> None."""
    if x is None:
        return None
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return round(x, nd) if math.isfinite(x) else None


def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _nn(x):
    """Non-negative finite number, else 0 (for counts that arrive as junk)."""
    v = _num(x)
    return v if v == v and v > 0 else 0.0


# ---------------------------------------------------------------- inputs
def load_contracts(chain: dict, max_days: int, now: datetime):
    """The chain as arrays (same contract filter and IV cleaning as the GEX engine). Raises ValueError when there is
    nothing to analyse."""
    spot = _num(chain.get("underlyingPrice") or (chain.get("underlying") or {}).get("last"))
    if not (spot > 0):
        raise ValueError("Chain has no underlying price")
    # expirations before today (ET) are gone even if the chain still lists them (a cached or replayed chain)
    cutoff = (now.astimezone(ET) if ET else now).date().isoformat()
    rows = [r for r in gex.flatten_chain(chain, max_days, now) if r["exp"] >= cutoff]
    if not rows:       # weekend / holiday with a 1-day window: the nearest expiration
        allr = [r for r in gex.flatten_chain(chain, 3650, now) if r["exp"] >= cutoff]
        if allr:
            first = min(r["exp"] for r in allr)
            rows = [r for r in allr if r["exp"] == first]
    if not rows:
        raise ValueError("No contracts in the selected expiration window")
    if max_days <= 1:
        rows = gex.next_expiration_only(rows)
    raw = {}
    for key in ("callExpDateMap", "putExpDateMap"):
        for strikes in (chain.get(key) or {}).values():
            for cs in strikes.values():
                for c in cs:
                    if c.get("symbol"):
                        raw[c["symbol"]] = c
    a = {
        "sym": [r["sym"] for r in rows],
        "strike": np.array([r["strike"] for r in rows], dtype=float),
        "is_call": np.array([r["side"] == "C" for r in rows], dtype=bool),
        "exp": np.array([r["exp"] for r in rows]),
        "t": np.array([r["t"] for r in rows], dtype=float),
        "mult": np.array([r["mult"] for r in rows], dtype=float),
        "oi": np.maximum(np.nan_to_num(np.array([r["oi"] for r in rows], dtype=float)), 0.0),
        "vol": np.maximum(np.nan_to_num(np.array([r["vol"] for r in rows], dtype=float)), 0.0),
        "iv_raw": np.array([r["iv"] for r in rows], dtype=float),
        "bgamma": np.array([r["bgamma"] for r in rows], dtype=float),
        "bdelta": np.array([r["bdelta"] for r in rows], dtype=float),
        "mid": np.array([r["mid"] for r in rows], dtype=float),
        "bid": np.array([_num((raw.get(r["sym"]) or {}).get("bid")) for r in rows], dtype=float),
        "ask": np.array([_num((raw.get(r["sym"]) or {}).get("ask")) for r in rows], dtype=float),
    }
    a["mult"] = np.where(a["mult"] > 0, a["mult"], 100.0)
    iv, atm, ivq = gex.clean_iv(a["strike"], a["iv_raw"], a["exp"], spot, a["mid"], a["is_call"], a["t"])
    a["iv"] = np.where(np.isfinite(iv) & (iv > 0), iv, atm or 0.25)
    a["atm_iv"] = atm
    a["ivq"] = ivq
    a["spot"] = float(spot)
    a["n"] = len(rows)
    return a


def dealer_books(a, book=None, flow=None, participation=1.0):
    """Signed dealer contracts for the three books. book: {osi: (customer long, customer short)} from dealer.py.
    flow: {osi: {"buy", "sell", ...}} today's classified customer flow (contracts)."""
    oi, is_call, syms = a["oi"], a["is_call"], a["sym"]
    p = min(1.0, max(0.0, float(participation if participation is not None else 1.0)))
    std = np.where(is_call, oi, -oi)
    base = std.copy()
    tracked = 0.0
    in_book = 0
    for i, s in enumerate(syms):
        v = (book or {}).get(s)
        if v is None:
            continue
        try:
            L, S = _nn(v[0]), _nn(v[1])
        except (TypeError, IndexError, KeyError):
            continue
        base[i] = dealer_position(L, S, float(oi[i]), bool(is_call[i]))
        tracked += min(max(L, 0) + max(S, 0), float(oi[i]))
        in_book += 1
    buy = np.zeros(a["n"])
    sell = np.zeros(a["n"])
    neutral = np.zeros(a["n"])
    for i, s in enumerate(syms):
        f = (flow or {}).get(s)
        if not f:
            continue
        buy[i], sell[i], neutral[i] = _nn(f.get("buy")), _nn(f.get("sell")), _nn(f.get("neutral"))
    now = base - p * (buy - sell)
    tot_oi = float(oi.sum())
    return {"standard": std, "book": base, "now": now, "buy": buy, "sell": sell, "neutral": neutral,
            "participation": p, "trackedShare": (tracked / tot_oi) if tot_oi > 0 else 0.0, "inBook": in_book,
            "hasBook": bool(book), "hasFlow": bool(flow)}


# ---------------------------------------------------------------- exposures
def exposures(a, pos, s=None, t_shift=0.0):
    """Per-contract dealer exposures at price s ($M): gex (per 1% move), dex (option delta, $), dexSh (shares),
    vex (dealer $ delta change if every IV rises 1 point)."""
    s = a["spot"] if s is None else s
    t = np.maximum(a["t"] - t_shift, np.minimum(a["t"], CHARM_FLOOR)) if t_shift else a["t"]
    d, g, v = greeks(s, a["strike"], a["iv"], t, a["is_call"])
    n = pos * a["mult"]
    return {"gex": n * g * s * s * 0.01 / 1e6, "dexSh": n * d, "dex": n * d * s / 1e6,
            "vex": n * v * 0.01 * s / 1e6, "delta": d, "gamma": g}


def charm_flow(a, pos, hours):
    """Dealer HEDGE flow ($M, + = dealers buy) from time passing alone for `hours` (price and IV unchanged)."""
    h = max(float(hours), 0.0) / (365 * 24)
    t_end = np.maximum(a["t"] - h, np.minimum(a["t"], CHARM_FLOOR))
    d0 = delta_only(a["spot"], a["strike"], a["iv"], a["t"], a["is_call"])
    d1 = delta_only(a["spot"], a["strike"], a["iv"], t_end, a["is_call"])
    return -pos * a["mult"] * (d1 - d0) * a["spot"] / 1e6


def profile(a, pos, grid, mask=None):
    """Dealer GEX ($M per 1%) and dealer option delta (shares) at every grid price."""
    m = np.ones(a["n"], dtype=bool) if mask is None else mask
    if not m.any():
        z = np.zeros(len(grid))
        return z, z
    S = np.asarray(grid, dtype=float)[:, None]
    d, g, _ = greeks(S, a["strike"][m], a["iv"][m], a["t"][m], a["is_call"][m])
    n = (pos * a["mult"])[m]
    gx = (n * g * S * S * 0.01 / 1e6).sum(axis=1)
    dx = (n * d).sum(axis=1)
    return gx, dx


def find_flip(grid, prof, spot):
    """Zero crossing of the GEX profile nearest to spot (linear between grid points), or None."""
    xs = []
    for i in range(1, len(grid)):
        a_, b_ = prof[i - 1], prof[i]
        if a_ == 0 and b_ == 0:
            continue
        if (a_ < 0) != (b_ < 0):
            xs.append(float(grid[i - 1] + (grid[i] - grid[i - 1]) * (-a_) / (b_ - a_)))
    return min(xs, key=lambda x: abs(x - spot)) if xs else None


def walls(strikes, by):
    """Model walls from the per-strike dealer GEX: call wall = most positive call GEX, put wall = most negative put
    GEX, magnet = largest |net|. None when no strike qualifies (e.g. customers net long calls everywhere)."""
    cw = max(by, key=lambda r: r["gexCall"]) if by else None
    pw = min(by, key=lambda r: r["gexPut"]) if by else None
    mg = max(by, key=lambda r: abs(r["gex"])) if by else None
    return {"callWall": {"strike": cw["strike"], "gex": _f(cw["gexCall"])} if cw and cw["gexCall"] > 0 else None,
            "putWall": {"strike": pw["strike"], "gex": _f(pw["gexPut"])} if pw and pw["gexPut"] < 0 else None,
            "magnet": {"strike": mg["strike"], "gex": _f(mg["gex"])} if mg and abs(mg["gex"]) > 0 else None}


def _strike_table(a, ex, books, mask_rng, extra=None):
    out = []
    strike, is_call = a["strike"], a["is_call"]
    for k in np.unique(strike[mask_rng]):
        m = (strike == k) & mask_rng
        c, p = m & is_call, m & ~is_call
        row = {"strike": float(k),
               "callOI": int(a["oi"][c].sum()), "putOI": int(a["oi"][p].sum()),
               "callVol": int(a["vol"][c].sum()), "putVol": int(a["vol"][p].sum()),
               "gexCall": float(ex["gex"][c].sum()), "gexPut": float(ex["gex"][p].sum()),
               "gex": float(ex["gex"][m].sum()), "dex": float(ex["dex"][m].sum()), "vex": float(ex["vex"][m].sum()),
               "custNetCall": float((books["buy"] - books["sell"])[c].sum()),
               "custNetPut": float((books["buy"] - books["sell"])[p].sum())}
        if extra is not None:
            row["charm"] = float(extra[m].sum())
        out.append(row)
    return out


def _round_rows(rows, keys=("gexCall", "gexPut", "gex", "dex", "vex", "charm"), nd=3):
    for r in rows:
        for k_ in keys:
            if k_ in r:
                r[k_] = _f(r[k_], nd)
        for k_ in ("custNetCall", "custNetPut"):
            if k_ in r:
                r[k_] = int(round(r[k_]))
    return rows


# ---------------------------------------------------------------- main
def analyze(chain: dict, *, max_days: int = 30, range_pct: float = 0.06, now: datetime | None = None,
            today: date | None = None, book: dict | None = None, book_info: dict | None = None,
            flow: dict | None = None, flow_info: dict | None = None, oi_change: dict | None = None,
            adv_shares: float | None = None, hours_to_close: float | None = None, participation: float = 1.0,
            data_status: dict | None = None, intraday: list | None = None, is_index: bool = False) -> dict:
    """The full estimated-positioning report for one chain. Every optional input may be missing; the report says what
    is missing and the confidence score drops. Raises ValueError only when the chain itself is unusable."""
    now = now or datetime.now(timezone.utc)
    today = today or now.astimezone().date()
    adv_shares = _nn(adv_shares) or None            # NaN / negative / junk -> unknown
    hours_to_close = _nn(hours_to_close) if hours_to_close is not None else None
    a = load_contracts(chain, max_days, now)
    spot = a["spot"]
    notes = []
    B = dealer_books(a, book, flow, participation)
    pos = B["now"]

    # ---- exposures, three books
    ex = exposures(a, pos)
    ex_std = exposures(a, B["standard"])
    ex_book = exposures(a, B["book"])
    hrs = hours_to_close if hours_to_close is not None else 0.0
    ch_close = charm_flow(a, pos, hrs)
    ch_day = charm_flow(a, pos, 24.0)

    # ---- profile, flip, regime (one consistent gamma: Black-Scholes at the cleaned IV)
    lo, hi = spot * (1 - range_pct), spot * (1 + range_pct)
    grid = np.linspace(lo, hi, GRID_N)
    prof_g, prof_d = profile(a, pos, grid)
    prof_g_std, _ = profile(a, B["standard"], grid)
    flip = find_flip(grid, prof_g, spot) if not a["ivq"]["defaulted"] else None
    flip_std = find_flip(grid, prof_g_std, spot) if not a["ivq"]["defaulted"] else None
    net_gex = float(ex["gex"].sum())
    tot_oi = float(a["oi"].sum())
    if tot_oi <= 0 and not B["hasFlow"]:
        regime = "unknown"
        notes.append("No open interest in this window: there is no position to estimate.")
    elif abs(net_gex) < 1e-9:
        regime = "flat"
    else:
        regime = "long" if net_gex > 0 else "short"
    if a["ivq"]["defaulted"]:
        notes.append("Schwab sent no usable implied volatility and none could be backed out of option prices: greeks "
                     "use a 25% placeholder, so the flip is not shown and every MODEL number is unreliable.")

    # ---- per strike, walls
    rng = (a["strike"] >= lo) & (a["strike"] <= hi)
    by = _strike_table(a, ex, B, rng, ch_close)
    W = walls([r["strike"] for r in by], by)
    by_std = _strike_table(a, ex_std, B, rng)
    W_std = walls([r["strike"] for r in by_std], by_std)
    oi_call = max(by, key=lambda r: r["callOI"]) if by else None
    oi_put = max(by, key=lambda r: r["putOI"]) if by else None
    vol_call = max(by, key=lambda r: r["callVol"]) if by else None
    vol_put = max(by, key=lambda r: r["putVol"]) if by else None

    # ---- hedging pressure: dealer hedge = -(change in dealer option delta)
    d0 = float(ex["dexSh"].sum())
    hedge = []
    for m in MOVES:
        s1 = spot * (1 + m)
        e1 = exposures(a, pos, s1)
        dd = float(e1["dexSh"].sum()) - d0
        sh = -dd
        usd = sh * s1 / 1e6
        hedge.append({"move": m, "price": _f(s1), "shares": int(round(sh)), "usd": _f(usd, 1),
                      "pctADV": _f(abs(sh) / adv_shares * 100, 2) if adv_shares and adv_shares > 0 and not is_index else None,
                      "side": "BUY" if sh > 0 else "SELL" if sh < 0 else "NONE",
                      "effect": ("amplifies" if (sh > 0) == (m > 0) else "dampens") if sh else "none"})
    vanna_down = float(ex["vex"].sum())          # hedge flow if every IV falls 1 point
    charm_close = float(ch_close.sum())
    charm_day = float(ch_day.sum())

    def pct_adv(usd_m):
        if not adv_shares or adv_shares <= 0 or is_index:
            return None
        return _f(abs(usd_m) * 1e6 / spot / adv_shares * 100, 2)

    # ---- expirations: 0DTE / front
    exps = sorted(set(a["exp"].tolist()))
    tday = today.isoformat()
    zero = tday in exps
    front = tday if zero else exps[0]
    fm = a["exp"] == front
    absg = np.abs(ex["gex"])
    tot_abs = float(absg.sum()) or 1.0
    fprof, _ = profile(a, pos, grid, fm)
    by_f = _strike_table(a, ex, B, rng & fm)
    Wf = walls([r["strike"] for r in by_f], by_f)
    f_vol, f_oi = float(a["vol"][fm].sum()), float(a["oi"][fm].sum())
    f_cust = float((B["buy"] - B["sell"])[fm].sum())
    f_delta_flow = float(((B["buy"] - B["sell"]) * a["mult"] * ex["delta"])[fm].sum())
    try:
        f_days = (date.fromisoformat(front) - today).days
    except ValueError:
        f_days = None
    front_block = {
        "exp": front, "isToday": zero, "daysAway": f_days, "kind": gex.expiry_kind(front),
        "gex": _f(ex["gex"][fm].sum(), 1), "dex": _f(ex["dex"][fm].sum(), 1), "vex": _f(ex["vex"][fm].sum(), 1),
        "charmToClose": _f(ch_close[fm].sum(), 1),
        "gexStandard": _f(ex_std["gex"][fm].sum(), 1),
        "share": _f(float(absg[fm].sum()) / tot_abs, 4),
        "volume": int(f_vol), "oi": int(f_oi), "volToOI": _f(f_vol / f_oi, 2) if f_oi > 0 else None,
        "custNet": int(round(f_cust)), "custNetDeltaShares": int(round(f_delta_flow)),
        "flip": _f(find_flip(grid, fprof, spot)) if not a["ivq"]["defaulted"] else None,
        "regime": "long" if float(ex["gex"][fm].sum()) > 0 else "short" if float(ex["gex"][fm].sum()) < 0 else "flat",
        **{k: v for k, v in Wf.items()},
    }
    by_exp = []
    for e in exps:
        m = a["exp"] == e
        by_exp.append({"exp": e, "kind": gex.expiry_kind(e), "gex": _f(ex["gex"][m].sum(), 1), "dex": _f(ex["dex"][m].sum(), 1),
                       "vex": _f(ex["vex"][m].sum(), 1), "charmToClose": _f(ch_close[m].sum(), 1),
                       "share": _f(float(absg[m].sum()) / tot_abs, 4), "oi": int(a["oi"][m].sum()), "volume": int(a["vol"][m].sum())})

    # ---- flow (customer side, classified)
    buy, sell, neu = B["buy"], B["sell"], B["neutral"]
    cls = buy + sell + neu
    win_vol = float(a["vol"].sum())
    near = (np.abs(a["strike"] / spot - 1) <= 0.03) & np.isin(a["exp"], exps[:3])
    near_vol = float(a["vol"][near].sum())
    streamed = np.array([s in (flow or {}) for s in a["sym"]], dtype=bool)
    prem = {"callBuy": 0.0, "callSell": 0.0, "putBuy": 0.0, "putSell": 0.0}
    q_tick = q_multi = q_sized = 0.0
    for i, s in enumerate(a["sym"]):
        f = (flow or {}).get(s)
        if not f:
            continue
        side = "call" if a["is_call"][i] else "put"
        prem[side + "Buy"] += _nn(f.get("buyPrem"))
        prem[side + "Sell"] += _nn(f.get("sellPrem"))
        q_tick += _nn(f.get("tickVol"))
        q_multi += _nn(f.get("multiVol"))
        q_sized += _nn(f.get("sizedVol"))
    tot_cls = float(cls.sum())
    cust_delta_sh = float(((buy - sell) * a["mult"] * ex["delta"]).sum())
    cust_gamma = float(((buy - sell) * a["mult"] * ex["gamma"] * spot * spot * 0.01 / 1e6).sum())
    flow_block = {
        "available": bool(flow),
        "why": (flow_info or {}).get("why"),          # also when there is flow but the stream has since dropped
        "callBought": int(buy[a["is_call"]].sum()), "callSold": int(sell[a["is_call"]].sum()),
        "putBought": int(buy[~a["is_call"]].sum()), "putSold": int(sell[~a["is_call"]].sum()),
        "neutral": int(neu.sum()),
        "premium": {k: _f(v, 0) for k, v in prem.items()},
        "custNetDeltaShares": int(round(cust_delta_sh)), "custNetDeltaUSD": _f(cust_delta_sh * spot / 1e6, 1),
        "dealerDeltaChangeUSD": _f(-B["participation"] * cust_delta_sh * spot / 1e6, 1),
        "dealerGexChange": _f(-B["participation"] * cust_gamma, 1),
        "classified": int(tot_cls), "windowVolume": int(win_vol),
        "coverage": _f(tot_cls / win_vol, 3) if win_vol > 0 else None,
        "nearCoverage": _f(float(cls[near].sum()) / near_vol, 3) if near_vol > 0 else None,
        "streamedContracts": int(streamed.sum()),
        "neutralShare": _f(float(neu.sum()) / tot_cls, 3) if tot_cls > 0 else None,
        "tickShare": _f(q_tick / tot_cls, 3) if tot_cls > 0 else None,
        "multiShare": _f(q_multi / q_sized, 3) if q_sized > 0 else None,
        "sizedShare": _f(q_sized / tot_cls, 3) if tot_cls > 0 else None,
        "since": (flow_info or {}).get("since"),
    }

    # ---- open-interest change (overnight)
    oic = None
    if oi_change and not oi_change.get("error"):
        rows = [r for r in (oi_change.get("rows") or []) if lo <= float(r.get("strike", 0)) <= hi]
        tot_c = sum(r.get("dOI", 0) for r in rows if r.get("cp") == "C")
        tot_p = sum(r.get("dOI", 0) for r in rows if r.get("cp") == "P")
        top_up = sorted([r for r in rows if r.get("dOI", 0) > 0], key=lambda r: -r["dOI"])[:8]
        top_dn = sorted([r for r in rows if r.get("dOI", 0) < 0], key=lambda r: r["dOI"])[:5]

        def fmt(r):
            oL, oS = float(r.get("openL", 0)), float(r.get("openS", 0))
            lean = None
            if r.get("flow") and (oL + oS) > 0:
                lean = "customers opened LONG (dealers short)" if oL > 1.2 * oS else \
                    "customers opened SHORT (dealers long)" if oS > 1.2 * oL else "mixed"
            return {"strike": r.get("strike"), "cp": r.get("cp"), "dOI": int(round(r.get("dOI", 0))),
                    "bought": int(round(r.get("bought", 0))), "sold": int(round(r.get("sold", 0))),
                    "openL": int(round(oL)), "openS": int(round(oS)), "flow": bool(r.get("flow")), "lean": lean}
        oic = {"available": True, "from": oi_change.get("from"), "to": oi_change.get("to"), "days": oi_change.get("days", 0),
               "flowDay": bool(oi_change.get("flowDay")), "callChange": int(round(tot_c)), "putChange": int(round(tot_p)),
               "newPositions": [fmt(r) for r in top_up], "closedPositions": [fmt(r) for r in top_dn],
               "demo": bool(oi_change.get("demo"))}
    else:
        oic = {"available": False, "why": (oi_change or {}).get("error") or
               "No overnight open-interest comparison yet: it needs the app to have seen this symbol's chain on two "
               "trading days."}

    # ---- market data block (DATA / CALC)
    c_oi, p_oi = float(a["oi"][a["is_call"]].sum()), float(a["oi"][~a["is_call"]].sum())
    c_v, p_v = float(a["vol"][a["is_call"]].sum()), float(a["vol"][~a["is_call"]].sum())
    okg = np.isfinite(a["bgamma"]) & (a["bgamma"] > 0) & (a["bgamma"] < 1)
    gex_schwab = float((B["standard"] * a["mult"] * np.where(okg, a["bgamma"], 0) * spot * spot * 0.01 / 1e6)[okg].sum())
    gex_model_same = float(ex_std["gex"][okg].sum())
    und = chain.get("underlying") or {}
    market = {
        "spot": _f(spot), "prevClose": _f(_num(und.get("close"))), "underlyingVolume": int(_nn(und.get("totalVolume"))) or None,
        "callOI": int(c_oi), "putOI": int(p_oi), "callVolume": int(c_v), "putVolume": int(p_v),
        "pcrOI": _f(p_oi / c_oi, 2) if c_oi > 0 else None, "pcrVolume": _f(p_v / c_v, 2) if c_v > 0 else None,
        "atmIV": _f(a["atm_iv"] * 100, 1) if a["atm_iv"] else None, "contracts": a["n"], "expirations": exps,
        "ivQuality": a["ivq"], "oiWalls": {"call": oi_call and oi_call["strike"], "callOI": oi_call and oi_call["callOI"],
                                           "put": oi_put and oi_put["strike"], "putOI": oi_put and oi_put["putOI"]},
        "volWalls": {"call": vol_call and vol_call["strike"], "callVol": vol_call and vol_call["callVol"],
                     "put": vol_put and vol_put["strike"], "putVol": vol_put and vol_put["putVol"]},
        "schwabGamma": {"contracts": int(okg.sum()), "gexSchwab": _f(gex_schwab, 1), "gexModel": _f(gex_model_same, 1),
                        "ratio": _f(gex_schwab / gex_model_same, 3) if okg.any() and abs(gex_model_same) > 1e-9 else None},
        "advShares": int(adv_shares) if adv_shares and adv_shares > 0 else None,
        "dataStatus": data_status,
        "strikeRange": [_f(float(a["strike"].min())), _f(float(a["strike"].max()))],
    }

    # ---- models side by side
    def summary_of(name, exx, flp, W_):
        g_ = float(exx["gex"].sum())
        return {"model": name, "gex": _f(g_, 1), "dex": _f(exx["dex"].sum(), 1), "vex": _f(exx["vex"].sum(), 1),
                "regime": "long" if g_ > 0 else "short" if g_ < 0 else "flat", "flip": _f(flp),
                "callWall": (W_.get("callWall") or {}).get("strike"), "putWall": (W_.get("putWall") or {}).get("strike")}
    by_book = _strike_table(a, ex_book, B, rng)
    prof_book, _ = profile(a, B["book"], grid)
    models = [summary_of("standard", ex_std, flip_std, W_std),
              summary_of("flowBook", ex_book, find_flip(grid, prof_book, spot) if not a["ivq"]["defaulted"] else None,
                         walls([r["strike"] for r in by_book], by_book)),
              summary_of("headline", ex, flip, W)]
    agree = (models[0]["regime"] == models[2]["regime"])

    # ---- confidence
    conf = confidence(
        data_status=data_status, ivq=a["ivq"], book_days=int((book_info or {}).get("days") or 0),
        tracked=B["trackedShare"], has_book=B["hasBook"], flow_block=flow_block, oic=oic, today=today,
        model_agree=agree, flip=flip, flip_std=flip_std, spot=spot, strike_range=(float(a["strike"].min()), float(a["strike"].max())),
        range_need=(lo, hi), zero=zero, front_vol_to_oi=(f_vol / f_oi) if f_oi > 0 else None, tot_oi=tot_oi,
        book_day=(book_info or {}).get("day"))

    # ---- intraday change (from the recorder's snapshots)
    intr = intraday_summary(intraday or [], {
        "gex": net_gex, "frontGex": float(ex["gex"][fm].sum()), "flip": flip, "spot": spot,
        "callWall": (W.get("callWall") or {}).get("strike"), "putWall": (W.get("putWall") or {}).get("strike")})

    headline = {
        "regime": regime, "gex": _f(net_gex, 1), "gexAt1pct": _f(net_gex, 1),
        "dex": _f(ex["dex"].sum(), 1), "dexShares": int(round(d0)),
        "hedgeNow": _f(-ex["dex"].sum(), 1),
        "vex": _f(vanna_down, 1), "vannaHedgeIVDown1": _f(vanna_down, 1), "vannaHedgeIVUp1": _f(-vanna_down, 1),
        "charmToClose": _f(charm_close, 1), "charmPerDay": _f(charm_day, 1), "hoursToClose": _f(hrs, 2),
        "charmPctADV": pct_adv(charm_close), "vannaPctADV": pct_adv(vanna_down),
        "flip": _f(flip), "flipSide": (None if flip is None else "above" if spot >= flip else "below"),
        "flipDistPct": _f((spot / flip - 1) * 100, 2) if flip else None,
        **W,
    }
    text = narrative(headline, hedge, front_block, flow_block, conf, spot, is_index)

    return {
        "version": MODEL_VERSION, "spot": _f(spot), "asOf": now.isoformat(), "today": tday, "windowDays": max_days,
        "rangePct": range_pct, "isIndex": is_index,
        "kinds": {"market": DATA, "oiChange.dOI": CALC, "headline": MODEL, "hedging": MODEL, "front": MODEL,
                  "flow": MODEL, "models": MODEL, "byStrike": MODEL, "profile": MODEL},
        "market": market,
        "headline": headline,
        "hedging": hedge,
        "front": front_block,
        "byExp": by_exp,
        "flow": flow_block,
        "oiChange": oic,
        "models": models,
        "modelsAgree": agree,
        "inputs": {"participation": B["participation"], "book": {"present": B["hasBook"], "contracts": B["inBook"],
                                                                  "trackedShare": _f(B["trackedShare"], 3),
                                                                  **{k: v for k, v in (book_info or {}).items() if k in ("days", "day", "demo")}},
                   "flow": flow_info or {}, "hoursToClose": _f(hrs, 2), "adv": int(adv_shares) if adv_shares else None},
        "byStrike": _round_rows(by),
        "profile": [{"price": _f(g_), "gex": _f(v, 2), "dealerDelta": int(round(d_)), "gexStandard": _f(s_, 2)}
                    for g_, v, d_, s_ in zip(grid, prof_g, prof_d, prof_g_std)],
        "frontProfile": [{"price": _f(g_), "gex": _f(v, 2)} for g_, v in zip(grid, fprof)],
        "confidence": conf,
        "intraday": intr,
        "notes": notes,
        "narrative": text,
        "assumptions": ASSUMPTIONS,
    }


# ---------------------------------------------------------------- confidence
def _clip01(x):
    return max(0.0, min(1.0, float(x)))


def confidence(*, data_status, ivq, book_days, tracked, has_book, flow_block, oic, today, model_agree, flip, flip_std,
               spot, strike_range, range_need, zero, front_vol_to_oi, tot_oi, book_day=None):
    """Dealer Positioning Confidence Score, 0-100: how far the MODEL numbers can be trusted given the data behind
    them. It scores the inputs, not the market. Each component is 0-1 with a weight; caps apply when the data is
    unusable."""
    comps = []

    def add(key, label, score, weight, detail):
        comps.append({"key": key, "label": label, "score": round(_clip01(score), 3), "weight": weight, "detail": detail})

    st = (data_status or {}).get("state")
    fresh = {"live": 1.0, "demo": 1.0, "closed": 0.8, "stale": 0.2, "delayed": 0.1}.get(st, 0.5)
    add("quotes", "Price data fresh", fresh, 10,
        {"live": "Live quote.", "demo": "Demo data.", "closed": "Market closed: last session's quote.",
         "stale": "Quote is stale (older than 5 minutes in market hours).",
         "delayed": "Schwab marked the data DELAYED."}.get(st, "Quote freshness unknown."))
    near = float(ivq.get("nearReal") or 0)
    add("iv", "Implied vol is real", 0 if ivq.get("defaulted") else near, 10,
        f"{near * 100:.0f}% of contracts within 10% of price have an IV from Schwab or their own price; the rest are filled.")
    lo_need, hi_need = range_need
    cover = 1.0
    if strike_range[0] > lo_need or strike_range[1] < hi_need:
        span = hi_need - lo_need
        cover = _clip01((min(strike_range[1], hi_need) - max(strike_range[0], lo_need)) / span) if span > 0 else 0
    add("chain", "Chain covers the price range", cover if tot_oi > 0 else 0, 10,
        f"Strikes {strike_range[0]:g}-{strike_range[1]:g} vs the analysed range {lo_need:.2f}-{hi_need:.2f}"
        + ("" if tot_oi > 0 else "; no open interest at all"))
    depth = _clip01(book_days / 20.0) if has_book else 0.0
    add("history", "Days of tracked open-interest history", 0.5 * depth + 0.5 * _clip01(tracked / 0.5) if has_book else 0, 15,
        (f"{book_days} overnight updates; {tracked * 100:.0f}% of open interest has a known customer side (the rest uses "
         "the standard assumption).") if has_book else
        "No flow-tracked history yet: every contract uses the standard assumption. It builds up each day the app runs "
        "with live streaming.")
    cov = flow_block.get("nearCoverage")
    if not flow_block.get("available"):
        add("flow", "Today's volume classified", 0, 20, flow_block.get("why") or "No live trade flow (streaming off).")
    else:
        add("flow", "Today's volume classified", _clip01((cov or 0) / 0.6), 20,
            f"{(cov or 0) * 100:.0f}% of today's near-the-money volume (3 nearest expirations, within 3%) was seen and "
            f"classified bought/sold; {(flow_block.get('coverage') or 0) * 100:.0f}% of all volume in the window.")
    if flow_block.get("available") and flow_block.get("classified"):
        neutral = flow_block.get("neutralShare") or 0
        tick = flow_block.get("tickShare") or 0
        multi = flow_block.get("multiShare")
        clar = (1 - neutral) * (1 - 0.5 * tick) * (1 - 0.5 * (multi if multi is not None else 0.3))
        # a clean read of a sliver of the volume says little: scale by how much was seen (full credit from 30%)
        seen = math.sqrt(_clip01((flow_block.get("nearCoverage") or 0) / 0.3))
        add("direction", "Trade direction is clear", clar * seen, 15,
            f"Only {(flow_block.get('nearCoverage') or 0) * 100:.0f}% of near-the-money volume seen (full credit from 30%). "
            f"Of the classified volume, {neutral * 100:.0f}% printed at the mid (no side), "
            f"{tick * 100:.0f}% classified by tick test (quote lagging)"
            + (f", {multi * 100:.0f}% of volume arrived as several trades in one update" if multi is not None else
               ", trade sizes not reported (assumed 30% bundled)") + ".")
    else:
        add("direction", "Trade direction is clear", 0, 15, "No classified trades yet.")
    if oic.get("available"):
        to = oic.get("to")
        okday = 1.0 if to == today.isoformat() else 0.6 if to else 0.0
        add("oi", "Open interest is today's", okday, 10,
            f"Last overnight open-interest update: {to or 'none'}" + ("" if okday == 1 else
                                                                      " (not this morning's yet: OCC publishes before the open)."))
    else:
        bd = 1.0 if book_day == today.isoformat() else 0.0
        add("oi", "Open interest is today's", 0.5 * bd, 10, oic.get("why") or "No open-interest comparison yet.")
    if flip is not None and flip_std is not None and spot:
        fd = abs(flip - flip_std) / spot
        ag = (1.0 if model_agree else 0.3) * (1 - _clip01(fd / 0.02))
    else:
        ag = 1.0 if model_agree else 0.3
    add("agree", "Standard and flow-adjusted models agree", ag, 10,
        ("Both books give the same gamma sign" if model_agree else "The flow-adjusted book flips the gamma sign of the "
         "standard assumption: positioning is contested") + (f"; flips {flip:.2f} vs {flip_std:.2f}." if flip and flip_std else "."))
    total_w = sum(c["weight"] for c in comps)
    score = 100.0 * sum(c["score"] * c["weight"] for c in comps) / total_w
    caps = []
    if st in ("stale", "delayed"):
        caps.append({"cap": 40, "why": "price data is " + st})
    if ivq.get("defaulted"):
        caps.append({"cap": 25, "why": "no real implied volatility"})
    if tot_oi <= 0:
        caps.append({"cap": 10, "why": "no open interest"})
    if zero and front_vol_to_oi is not None and front_vol_to_oi > 3 and (flow_block.get("nearCoverage") or 0) < 0.3:
        caps.append({"cap": 55, "why": "0DTE volume is over 3x its open interest and little of it was classified, so "
                                      "today's 0DTE positioning is mostly unseen"})
    nc = flow_block.get("nearCoverage") or 0
    if nc < 0.1:
        caps.append({"cap": 50, "why": "less than 10% of today's near-the-money volume was classified, so today's "
                                      "changes in positioning are mostly unseen"})
    elif nc < 0.25:
        caps.append({"cap": 65, "why": "less than 25% of today's near-the-money volume was classified, so a good part of "
                                      "today's changes in positioning is unseen"})
    for c in caps:
        score = min(score, c["cap"])
    score = round(score)
    grade = "High" if score >= 70 else "Medium" if score >= 45 else "Low"
    weakest = sorted(comps, key=lambda c: c["score"] * c["weight"] - c["weight"])[:3]
    return {"score": score, "grade": grade, "components": comps, "caps": caps,
            "limits": [c["label"] + ": " + c["detail"] for c in weakest if c["score"] < 0.75],
            "meaning": "How far the MODEL numbers can be trusted given the data behind them. It does not predict "
                       "direction, and 100 would still be an estimate."}


# ---------------------------------------------------------------- intraday
def snapshot(r: dict) -> dict:
    """The compact record the recorder stores every few minutes."""
    h, f = r["headline"], r["front"]
    return {"spot": r["spot"], "gex": h["gex"], "dex": h["dex"], "vex": h["vex"], "charm": h["charmToClose"],
            "flip": h["flip"], "callWall": (h.get("callWall") or {}).get("strike"), "putWall": (h.get("putWall") or {}).get("strike"),
            "frontExp": f["exp"], "frontGex": f["gex"], "frontDex": f["dex"], "frontVol": f["volume"], "frontCust": f["custNet"],
            "custDelta": r["flow"]["custNetDeltaShares"], "classified": r["flow"]["classified"],
            "score": r["confidence"]["score"], "regime": h["regime"]}


def intraday_summary(series: list, now_vals: dict) -> dict:
    """Change since the first snapshot of the day (and over the last ~30 minutes)."""
    pts = [p for p in series if isinstance(p, dict) and p.get("t") is not None]
    if not pts:
        return {"points": 0, "series": [], "note": "No snapshots yet today: they are taken every 5 minutes in market hours "
                                                    "while the app runs."}
    pts.sort(key=lambda p: p["t"])
    first, last = pts[0], pts[-1]
    back = [p for p in pts if p["t"] <= last["t"] - 30 * 60]
    ref30 = back[-1] if back else first

    def d(k, ref):
        a_, b_ = ref.get(k), now_vals.get(k)
        if a_ is None or b_ is None:
            return None
        return _f(b_ - a_, 2)
    return {"points": len(pts), "first": first.get("t"), "last": last.get("t"),
            "sinceOpen": {k: d(k, first) for k in ("gex", "frontGex", "flip", "spot", "callWall", "putWall")},
            "last30": {k: d(k, ref30) for k in ("gex", "frontGex", "flip", "spot")},
            "series": pts[-400:]}


# ---------------------------------------------------------------- words
def _usd(m):
    if m is None:
        return "n/a"
    a_ = abs(m)
    return ("-" if m < 0 else "") + (f"${a_ / 1000:.2f}B" if a_ >= 1000 else f"${a_:.1f}M" if a_ >= 1 else f"${a_ * 1000:.0f}K")


def narrative(h, hedge, front, flow, conf, spot, is_index):
    """Plain sentences built from the MODEL numbers, each one saying it is an estimate."""
    out = []
    if h["regime"] in ("long", "short"):
        out.append(f"Model estimate: dealers are net {h['regime'].upper()} gamma ({_usd(h['gex'])} of hedging per 1% move). "
                   + ("Their hedging would lean against moves (sell rallies, buy dips), which tends to damp volatility."
                      if h["regime"] == "long" else
                      "Their hedging would follow moves (buy rallies, sell dips), which tends to amplify volatility."))
    elif h["regime"] == "flat":
        out.append("Model estimate: dealer gamma is about zero here: no strong hedging bias either way.")
    else:
        out.append("No open interest in this window, so there is no dealer position to estimate.")
    up = next((x for x in hedge if abs(x["move"] - 0.01) < 1e-9), None)
    dn = next((x for x in hedge if abs(x["move"] + 0.01) < 1e-9), None)
    if up and dn and up["usd"] is not None:
        def one(x, word):
            adv = f" (~{x['pctADV']:.1f}% of average daily volume)" if x.get("pctADV") is not None else ""
            return f"a 1% {word} → dealers may {x['side'].lower()} about {_usd(abs(x['usd']))}{adv}, which {x['effect']} the move"
        out.append("Estimated hedging if price moves (IV fixed): " + one(up, "rise") + "; " + one(dn, "drop") + ".")
    if h.get("flip") is not None:
        out.append(f"Model gamma flip at {h['flip']:.2f}: price is {abs(h['flipDistPct']):.2f}% {h['flipSide']} it.")
    if h.get("charmToClose") is not None and h.get("hoursToClose"):
        c = h["charmToClose"]
        out.append(f"Time decay alone into the close (charm, {h['hoursToClose']:.1f} h): dealers may "
                   f"{'buy' if c > 0 else 'sell'} about {_usd(abs(c))}.")
    if h.get("vex") is not None:
        v = h["vex"]
        out.append(f"If implied vol falls 1 point (vanna), dealers may {'buy' if v > 0 else 'sell'} about {_usd(abs(v))}; "
                   "a 1-point rise does the opposite.")
    if front.get("isToday"):
        out.append(f"0DTE ({front['exp']}): {front['share'] * 100:.0f}% of the gamma; dealers estimated "
                   f"{front['regime']} 0DTE gamma ({_usd(front['gex'])} per 1%).")
    if flow.get("available") and flow.get("classified"):
        cd = flow["custNetDeltaUSD"]
        out.append(f"Classified flow today: customers net {'bought' if cd > 0 else 'sold'} about {_usd(abs(cd))} of delta "
                   f"(calls {flow['callBought']:,} bought / {flow['callSold']:,} sold, puts {flow['putBought']:,} / "
                   f"{flow['putSold']:,}); dealers took the other side.")
    out.append(f"Confidence {conf['score']}/100 ({conf['grade']}).")
    return out
