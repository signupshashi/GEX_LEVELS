"""GEX engine: turns a Schwab option-chain response into dealer gamma levels.

Convention (same as SpotGamma/Bullflow style GEX): dealers are long the calls
customers sell them and short the puts customers buy, so call gamma counts +
and put gamma counts -. Values are dollar gamma per 1% move, in $ millions.
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402

import math
from datetime import datetime, timezone

import numpy as np

SQRT2PI = math.sqrt(2 * math.pi)
MIN_T = 15 * 60 / (365 * 86400)  # floor: 15 minutes


def _d1(s, k, iv, t, r=RISK_FREE_RATE):
    return (np.log(s / k) + (r + 0.5 * iv * iv) * t) / (iv * np.sqrt(t))


def _bs_gamma(s, k, iv, t, r=RISK_FREE_RATE):
    """Black-Scholes gamma (no dividends), vectorised. s may be scalar or array."""
    st = iv * np.sqrt(t)
    d1 = _d1(s, k, iv, t, r)
    return np.exp(-0.5 * d1 * d1) / (SQRT2PI * s * st)


def _ncdf(x):
    return 0.5 * (1.0 + np.vectorize(math.erf)(np.asarray(x, dtype=float) / math.sqrt(2.0)))


def _bs_delta(s, k, iv, t, is_call, r=RISK_FREE_RATE):
    """Black-Scholes delta (no dividends), vectorised."""
    d1 = _d1(s, k, iv, t, r)
    nd = _ncdf(d1)
    return np.where(is_call, nd, nd - 1.0)


def _bs_vanna(s, k, iv, t, r=RISK_FREE_RATE):
    """d(delta)/d(vol), vol as a decimal (same for calls and puts)."""
    st = iv * np.sqrt(t)
    d1 = _d1(s, k, iv, t, r)
    d2 = d1 - st
    return -np.exp(-0.5 * d1 * d1) / SQRT2PI * d2 / iv


def third_friday(y, m):
    from datetime import date as _d
    first = _d(y, m, 1)
    return first.replace(day=1 + (4 - first.weekday()) % 7 + 14)


def expiry_kind(exp: str) -> str:
    """'quarterly' / 'monthly' OPEX (third Friday), else ''."""
    from datetime import date as _d
    d = _d.fromisoformat(exp)
    if d == third_friday(d.year, d.month):
        return "quarterly" if d.month in (3, 6, 9, 12) else "monthly"
    return ""


def _years_to_expiry(contract, now):
    exp = contract.get("expirationDate")
    if exp:
        try:
            dt = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max((dt - now).total_seconds() / (365 * 86400), MIN_T)
        except ValueError:
            pass
    dte = float(contract.get("daysToExpiration") or 0)
    return max(dte / 365, MIN_T)


def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _mid(c):
    """Option price: mark, else bid/ask midpoint, else last."""
    for v in (c.get("mark"),):
        v = _num(v)
        if v > 0:
            return v
    b, a = _num(c.get("bid")), _num(c.get("ask"))
    if b > 0 and a > 0:
        return (b + a) / 2
    v = _num(c.get("last"))
    return v if v > 0 else float("nan")


def expected_moves(rows, spot, today):
    """ATM straddle for the nearest expiration (daily) and the last expiration
    of this week (weekly). Falls back to 0.8 * S * IV * sqrt(T) without prices."""
    from datetime import date, timedelta
    exps = sorted({r["exp"] for r in rows})
    if not exps:
        return {}
    friday = today + timedelta(days=(4 - today.weekday()) % 7)
    weekly = max([e for e in exps if date.fromisoformat(e) <= friday] or [exps[0]])

    def em(exp):
        rs = [r for r in rows if r["exp"] == exp]
        k = min({r["strike"] for r in rs}, key=lambda x: abs(x - spot))
        c = next((r for r in rs if r["strike"] == k and r["side"] == "C"), None)
        p = next((r for r in rs if r["strike"] == k and r["side"] == "P"), None)
        if c and p and c["mid"] == c["mid"] and p["mid"] == p["mid"]:   # not NaN
            move, how = c["mid"] + p["mid"], "straddle"
        else:
            iv = next((r["iv"] for r in (c, p) if r and r["iv"] == r["iv"]), 0.25)
            t = (c or p)["t"]
            move, how = 0.8 * spot * iv * math.sqrt(t), "model"
        return {"exp": exp, "move": round(move, 2), "strike": k, "method": how}

    return {"daily": em(exps[0]), "weekly": em(weekly)}


def term_structure(rows, spot):
    """At-the-money IV and time to expiry for each expiration (calendar years)."""
    out = []
    for e in sorted({r["exp"] for r in rows}):
        rs = [r for r in rows if r["exp"] == e and r["iv"] == r["iv"]]
        if not rs:
            continue
        near = [r for r in rs if abs(r["strike"] / spot - 1) < 0.015] or \
            sorted(rs, key=lambda r: abs(r["strike"] - spot))[:4]
        ivs = sorted(r["iv"] for r in near)
        out.append({"exp": e, "t": max(r["t"] for r in rs), "iv": ivs[len(ivs) // 2]})
    return out


def detect_events(term, spot, ratio=1.6, min_move_pct=1.0):
    """Find expirations whose IV implies an extra jump (earnings, CPI, FOMC...).

    Total implied variance V = iv^2 * t should grow smoothly with time. When the
    variance added between two expirations is much bigger than the usual pace,
    an event is priced in that window. The extra variance gives the implied
    event move (0.8 x one standard deviation, the straddle convention) and the
    'ex-event' IV each later expiration should fall to once the event passes."""
    if len(term) < 3:
        return []
    V = [x["iv"] ** 2 * x["t"] for x in term]
    fwd = [term[0]["iv"]]                       # forward vol of each window
    for i in range(1, len(term)):
        dt = term[i]["t"] - term[i - 1]["t"]
        fwd.append(math.sqrt(max(V[i] - V[i - 1], 0) / dt) if dt > 0 else term[i]["iv"])
    base = sorted(fwd)[len(fwd) // 2]           # typical (median) forward vol
    events = []
    for i, f in enumerate(fwd):
        if f < ratio * base:
            continue
        dt = term[i]["t"] - (term[i - 1]["t"] if i else 0)
        ev = (V[i] - (V[i - 1] if i else 0)) - base ** 2 * dt
        if ev <= 0:
            continue
        move_pct = 0.8 * math.sqrt(ev) * 100
        if move_pct < min_move_pct:
            continue
        ex_iv = {x["exp"]: round(math.sqrt(max(V[j] - ev, 1e-8) / x["t"]), 4)
                 for j, x in enumerate(term) if j >= i}
        events.append({
            "after": term[i - 1]["exp"] if i else None, "by": term[i]["exp"],
            "movePct": round(move_pct, 2), "move": round(move_pct / 100 * spot, 2),
            "windowVol": round(f, 4), "baseVol": round(base, 4), "exIV": ex_iv,
        })
    events.sort(key=lambda e: -e["movePct"])
    return events[:2]


def max_pain(k, c, q, mu, spot):
    """Strike where all options of one expiration are worth the least at expiry.
    k strikes, c is_call, q open interest, mu multiplier. Returns (strike, $M there, $M at spot)."""
    k, c, q, mu = (np.asarray(x, dtype=float) for x in (k, c, q, mu))
    c = c.astype(bool)
    cands = np.unique(k)

    def val(x):
        return float((q * mu * np.where(c, np.maximum(x - k, 0), np.maximum(k - x, 0))).sum()) / 1e6

    pay = np.array([val(x) for x in cands])
    i = int(np.argmin(pay))
    return float(cands[i]), round(float(pay[i]), 1), round(val(spot), 1)


def max_pain_from_chain(chain, exp, spot):
    """Max pain over every strike of one expiration (chain fetched without a strike limit)."""
    rows = [r for r in flatten_chain(chain, 3650) if r["exp"] == exp]
    if not rows:
        return None
    return max_pain([r["strike"] for r in rows], [r["side"] == "C" for r in rows],
                    [r["oi"] for r in rows], [r["mult"] for r in rows], spot)


def close_estimate(strike, is_call, oi, mult, exp_arr, dg_oi, rows, spot, today=None):
    """Where the nearest expiration may settle, two classic ways (open interest only, no volume):
    - max pain: the price where all of that expiration's options are worth the least in total
      (option buyers lose the most / option sellers keep the most)
    - pin: the strike with the most open interest (that expiration only) within the remaining
      expected move; hedging of that open interest tends to hold price near it into the close."""
    if not len(strike):
        return None
    e0 = sorted(set(exp_arr.tolist()))[0]
    m = exp_arr == e0
    k, c, q, mu = strike[m], is_call[m], oi[m], mult[m]
    if q.sum() <= 0:
        return None
    mp, mp_val, spot_val = max_pain(k, c, q, mu, spot)
    # remaining move for this expiration: ATM straddle (falls back to the model move)
    em = expected_moves([r for r in rows if r["exp"] == e0], spot, today or datetime.now().date()).get("daily") or {}
    move = float(em.get("move") or 0.005 * spot)
    move = max(move, 0.002 * spot)
    lo, hi = spot - move, spot + move
    # pin = strike with the most open contracts (calls + puts) in the remaining range. Open interest is
    # fixed for the day, so the pin doesn't chase price the way "biggest gamma right now" does
    # (0DTE gamma is always largest at whatever strike price is sitting on).
    ois, net = {}, {}
    for kk, qq, mm, g in zip(k, q, mu, dg_oi[m]):
        if lo <= kk <= hi:
            ois[float(kk)] = ois.get(float(kk), 0.0) + float(qq * mm / 100)
            net[float(kk)] = net.get(float(kk), 0.0) + float(g)
    pos = {kk: v for kk, v in ois.items() if v > 0}
    pin = max(pos, key=lambda x: (pos[x], -abs(x - spot))) if pos else None
    tot = sum(pos.values())
    return {"exp": e0, "maxPain": mp, "maxPainValue": mp_val, "spotValue": spot_val, "maxPainStrikes": "loaded",
            "pin": pin, "pinOI": int(pos[pin]) if pin else None, "pinGex": round(net[pin], 1) if pin else None,
            "pinShare": round(pos[pin] / tot, 2) if pin and tot else None,
            "move": round(move, 2), "range": [round(lo, 2), round(hi, 2)]}


def osi_symbol(root: str, exp: str, side: str, strike: float) -> str:
    """OCC option symbol, e.g. 'QQQ   261127C00640000' (Schwab's format)."""
    return f"{root.upper():<6}{exp[2:4]}{exp[5:7]}{exp[8:10]}{side}{int(round(strike * 1000)):08d}"


def flatten_chain(chain: dict, max_days: int, now: datetime | None = None):
    """Return a list of dicts, one per contract, within max_days."""
    now = now or datetime.now(timezone.utc)
    rows = []
    root = str(chain.get("symbol") or "").replace("$", "")
    for side, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for exp_key, strikes in (chain.get(key) or {}).items():
            exp_date = exp_key.split(":")[0]
            for strike_key, contracts in strikes.items():
                for c in contracts:
                    if c.get("nonStandard"):          # adjusted contracts (after splits etc.)
                        continue
                    dte = float(c.get("daysToExpiration") or 0)
                    if dte > max_days:
                        continue
                    iv = c.get("volatility")
                    try:
                        iv = float(iv) / 100.0
                    except (TypeError, ValueError):
                        iv = float("nan")
                    if not (0.01 < iv < 5):
                        iv = float("nan")
                    k_ = float(c.get("strikePrice", strike_key))
                    rows.append({
                        "sym": c.get("symbol") or osi_symbol(root, exp_date, side, k_),
                        "side": side,
                        "exp": exp_date,
                        "strike": float(c.get("strikePrice", strike_key)),
                        "oi": float(c.get("openInterest") or 0),
                        "vol": float(c.get("totalVolume") or 0),
                        "iv": iv,
                        "t": _years_to_expiry(c, now),
                        "mult": float(c.get("multiplier") or 100),
                        "bgamma": _num(c.get("gamma")), "bdelta": _num(c.get("delta")),
                        "mid": _mid(c),
                    })
    return rows


def next_expiration_only(rows):
    """"Next expiration" = exactly one expiration: the nearest one still trading. A 1-day window
    would otherwise also take tomorrow's (e.g. Dec 02 + Dec 03 on the morning of Dec 02), and
    after today's close the nearest live one is tomorrow's."""
    exps = sorted({r["exp"] for r in rows})
    live = [e for e in exps if max(r["t"] for r in rows if r["exp"] == e) > MIN_T * 1.01]
    pick = (live or exps)[0]
    return [r for r in rows if r["exp"] == pick]


def _bs_price_nr(s, k, iv, t, is_call, r=RISK_FREE_RATE):
    """Black-Scholes price (the same model and rate as the gamma), vectorised. Puts by put-call parity."""
    st = iv * np.sqrt(t)
    d1 = _d1(s, k, iv, t, r)
    d2 = d1 - st
    nd = lambda x: 0.5 * (1.0 + _erf(x / math.sqrt(2.0)))        # noqa: E731
    disc = k * np.exp(-r * t)
    call = s * nd(d1) - disc * nd(d2)
    return np.where(is_call, call, call - s + disc)


_erf = np.vectorize(math.erf)


def implied_vol(price, s, k, t, is_call):
    """Implied vol from option prices by bisection, vectorised. NaN where the price can't be matched
    (no price, below intrinsic, expired)."""
    price, k, t = (np.asarray(x, dtype=float) for x in (price, k, t))
    is_call = np.asarray(is_call, dtype=bool)
    disc = k * np.exp(-RISK_FREE_RATE * np.maximum(t, 0.0))   # no-arbitrage bounds at the same rate as the model
    intrinsic = np.where(is_call, np.maximum(0.0, s - disc), np.maximum(0.0, disc - s))
    ok = (price > 0) & (t > 0) & (price > intrinsic + 1e-6) & (price < np.where(is_call, s, disc))
    out = np.full(price.shape, np.nan)
    if not ok.any():
        return out
    p, kk, tt, cc = price[ok], k[ok], t[ok], is_call[ok]
    lo, hi = np.full(p.shape, 0.005), np.full(p.shape, 5.0)
    for _ in range(60):
        mid = (lo + hi) / 2
        v = _bs_price_nr(s, kk, mid, tt, cc)
        high = v > p
        hi = np.where(high, mid, hi)
        lo = np.where(high, lo, mid)
    res = (lo + hi) / 2
    good = (res > 0.01) & (res < 4.9)
    out[np.where(ok)[0][good]] = res[good]
    return out


def clean_iv(strike, iv, exp_arr, spot, mid=None, is_call=None, t=None):
    """Implied vols for every contract. Missing Schwab IV is backed out of the option's bid/ask mid; whatever is
    still missing or junk gets that expiration's at-the-money IV. Returns (iv, ATM IV or None, quality), where
    quality says how much was real. If no contract has a real IV at all, 25% is used to keep the math running
    and quality['defaulted'] is True - callers must not present flip / regime / ATM IV as real then."""
    iv = iv.copy()
    n = len(iv)
    schwab = ~np.isnan(iv)
    implied = np.zeros(n, dtype=bool)
    if mid is not None and is_call is not None and t is not None and (~schwab).any():
        miss = ~schwab
        tt, cc, mm = np.asarray(t, dtype=float), np.asarray(is_call, dtype=bool), np.asarray(mid, dtype=float)
        # out-of-the-money options carry the vol information (in-the-money prices are mostly intrinsic value)
        otm = np.where(cc, strike >= spot, strike <= spot)
        use = miss & otm
        got = implied_vol(mm[use], spot, strike[use], tt[use], cc[use])
        idx = np.where(use)[0]
        okv = ~np.isnan(got)
        if okv.any():
            # keep it only where 1 vol point moves the price by at least a cent (penny-priced wings say nothing)
            sig, kk, t_ = got[okv], strike[idx[okv]], tt[idx[okv]]
            d1 = _d1(spot, kk, sig, t_)
            vega_pt = spot * np.exp(-0.5 * d1 * d1) / SQRT2PI * np.sqrt(t_) * 0.01
            keep = vega_pt >= 0.01
            sel = idx[okv][keep]
            iv[sel] = sig[keep]
            implied[sel] = True
        # in-the-money contracts with no IV: the out-of-the-money one at the same strike and expiration
        key = {}
        for i in np.where(implied | schwab)[0]:
            if otm[i]:
                key[(exp_arr[i], float(strike[i]))] = iv[i]
        for i in np.where(miss & ~otm)[0]:
            v = key.get((exp_arr[i], float(strike[i])))
            if v is not None and v == v:
                iv[i] = v
                implied[i] = True
    real_mask = ~np.isnan(iv)
    # gaps: follow that expiration's smile. Inside the range of real strikes: straight lines between them.
    # Outside it (the wings, where prices are pennies): a smile curve (quadratic in log-moneyness) fitted to the
    # real points, so the put skew keeps rising instead of going flat; capped at 3x / floored at 0.5x ATM.
    for e in np.unique(exp_arr):
        m = exp_arr == e
        have = m & real_mask
        gap = m & ~real_mask
        if not gap.any() or have.sum() < 2:
            continue
        ks, vs = strike[have], iv[have]
        o = np.argsort(ks)
        ks, vs = ks[o], vs[o]
        inside = gap & (strike >= ks[0]) & (strike <= ks[-1])
        iv[inside] = np.interp(strike[inside], ks, vs)
        outside = gap & ~inside
        if outside.any():
            fill = np.interp(strike[outside], ks, vs)               # flat ends
            x = np.log(ks / spot)
            if len(ks) >= 5 and x.min() < 0 < x.max():
                a2, a1, a0 = np.polyfit(x, vs, 2)
                if a2 >= 0:                                          # a smile, not a frown
                    xo = np.log(strike[outside] / spot)
                    atm_v = a0
                    fill = np.clip(a2 * xo * xo + a1 * xo + a0, 0.5 * atm_v, 3.0 * atm_v)
            iv[outside] = fill
    # IVs confirmed by the option's own price: an out-of-the-money contract with a real two-sided price whose IV
    # agrees with the IV backed out of that price. Short-dated wings legitimately trade at several times the ATM
    # IV (0DTE puts at 3-5x are normal); those must not be flattened to the ATM IV below (that erases their gamma
    # and moves the flip). Junk prints don't agree with their own price, so they are still replaced.
    confirmed = np.zeros(n, dtype=bool)
    if mid is not None and is_call is not None and t is not None:
        tt, cc, mm = np.asarray(t, dtype=float), np.asarray(is_call, dtype=bool), np.asarray(mid, dtype=float)
        otm_ = np.where(cc, strike >= spot, strike <= spot)
        use = otm_ & ~np.isnan(iv) & (mm > 0)
        if use.any():
            idx = np.where(use)[0]
            got = implied_vol(mm[use], spot, strike[use], tt[use], cc[use])
            okv = ~np.isnan(got)
            if okv.any():
                g_, k_, t_ = got[okv], strike[idx[okv]], tt[idx[okv]]
                d1 = _d1(spot, k_, g_, t_)
                vega_pt = spot * np.exp(-0.5 * d1 * d1) / SQRT2PI * np.sqrt(t_) * 0.01
                agree = (np.abs(g_ - iv[idx[okv]]) <= 0.15 * g_) & (vega_pt >= 0.005)
                confirmed[idx[okv][agree]] = True
    valid = ~np.isnan(iv)
    near_mask = np.abs(strike / spot - 1) < 0.02
    if real_mask.any():
        near = real_mask & near_mask
        fallback = float(np.median(iv[near])) if near.any() else float(np.median(iv[real_mask]))
    else:
        fallback = 0.25
    for e in np.unique(exp_arr):
        m = exp_arr == e
        atm = m & valid & (np.abs(strike / spot - 1) < 0.015)
        e_atm = float(np.median(iv[atm])) if atm.any() else fallback
        bad = m & (~valid | (((iv < 0.4 * e_atm) | (iv > 3.0 * e_atm)) & ~confirmed))
        iv[bad] = e_atm
    w = np.abs(strike / spot - 1) < 0.10          # the strikes that drive the levels
    real = (schwab | implied) & w
    quality = {"contracts": int(n), "schwab": int(schwab.sum()), "implied": int(implied.sum()),
               "filled": int(n - (schwab | implied).sum()),
               "nearReal": round(float(real.sum()) / max(1, int(w.sum())), 3) if w.any() else 0.0,
               "defaulted": not real_mask.any()}
    return iv, (None if quality["defaulted"] else fallback), quality


def expiry_exposure(chain: dict, max_days: int = 35, now: datetime | None = None, gamma_source: str = "schwab"):
    """Dealer dollar gamma ($M per 1% move, standard dealer assumption) per expiration, using the same gamma
    and IV cleaning as compute(). Returns [{exp, dte, net, gross}] sorted by expiration; gross = sum of |exposure|
    over contracts (calls and puts don't cancel), the measure of how much gamma sits in that expiration."""
    spot = float(chain.get("underlyingPrice") or (chain.get("underlying") or {}).get("last") or 0)
    rows = flatten_chain(chain, max_days, now)
    if spot <= 0 or not rows:
        return []
    strike = np.array([r["strike"] for r in rows])
    iv = np.array([r["iv"] for r in rows])
    exp_arr = np.array([r["exp"] for r in rows])
    t = np.array([r["t"] for r in rows])
    iv, _, _ = clean_iv(strike, iv, exp_arr, spot, [r["mid"] for r in rows], [r["side"] == "C" for r in rows], t)
    qty = np.array([r["oi"] for r in rows]) * np.array([r["mult"] for r in rows])
    sign = np.array([1.0 if r["side"] == "C" else -1.0 for r in rows])
    model = _bs_gamma(spot, strike, iv, t)
    bg = np.array([r["bgamma"] for r in rows])
    if gamma_source == "schwab":
        okg = ~np.isnan(bg) & (bg > 0) & (bg < 1)
        gam = np.where(okg, bg, model)
    else:
        gam = model
    dg = qty * gam * spot * spot * 0.01 / 1e6 * sign
    dte = {}
    for side_key in ("callExpDateMap", "putExpDateMap"):
        for k in (chain.get(side_key) or {}):
            e, _, d = k.partition(":")
            try:
                dte[e] = min(dte.get(e, 9999), int(float(d)))
            except ValueError:
                pass
    out = []
    for e in sorted(set(exp_arr.tolist())):
        m = exp_arr == e
        out.append({"exp": e, "dte": dte.get(e), "net": round(float(dg[m].sum()), 3), "gross": round(float(np.abs(dg[m]).sum()), 3)})
    return out


def compute(chain: dict, max_days: int = 30, range_pct: float = 0.06,
            hot_ratio: float = 2.0, hot_min_vol: float = 5000,
            top_n: int = 6, now: datetime | None = None,
            gamma_source: str = "schwab", vol_weight: float = 0.0,
            dealer: dict | None = None, flow_today: dict | None = None,
            charm_until: datetime | None = None) -> dict:
    """dealer: None = standard assumption (dealers long calls, short puts). Otherwise the flow-adjusted
    estimate {osi: (customers long, customers short)} from dealer.py; flow_today {osi: {"buy","sell"}}
    signs today's volume when vol_weight > 0."""
    spot = float(chain.get("underlyingPrice")
                 or (chain.get("underlying") or {}).get("last") or 0)
    if spot <= 0:
        raise ValueError("Chain has no underlying price")
    rows = flatten_chain(chain, max_days, now)
    if not rows:   # e.g. "Next expiration" on a Friday evening / weekend / before a holiday: use the nearest one
        allr = flatten_chain(chain, 3650, now)
        if allr:
            first = min(r["exp"] for r in allr)
            rows = [r for r in allr if r["exp"] == first]
    if not rows:
        raise ValueError("No contracts in the selected expiration window")
    rows = next_expiration_only(rows) if max_days <= 1 else rows

    strike = np.array([r["strike"] for r in rows])
    vol = np.array([r["vol"] for r in rows])
    # "estimated today": count part of today's volume as new positions (open interest
    # itself only updates overnight). 0 = open interest only.
    oi_raw = np.array([r["oi"] for r in rows])
    oi = oi_raw + vol_weight * vol
    iv = np.array([r["iv"] for r in rows])
    t = np.array([r["t"] for r in rows])
    mult = np.array([r["mult"] for r in rows])
    is_call = np.array([r["side"] == "C" for r in rows])
    sign = np.where(is_call, 1.0, -1.0)
    # dealer position in contracts (signed): standard = +OI calls / -OI puts (+ unsigned est. today)
    if dealer is None:
        qty, sgn = oi, sign
        tracked = None
    else:
        from dealer import dealer_position
        pos = np.zeros(len(rows))
        tr_ = 0.0
        for i, r in enumerate(rows):
            L, S = dealer.get(r["sym"], (0.0, 0.0))
            pos[i] = dealer_position(L, S, r["oi"], r["side"] == "C")
            tr_ += min(L + S, r["oi"])
            if vol_weight:
                f = (flow_today or {}).get(r["sym"])
                if f is not None:   # today's flow, signed: customers buying = dealers short
                    pos[i] -= vol_weight * (f.get("buy", 0) - f.get("sell", 0))
                else:
                    pos[i] += vol_weight * r["vol"] * (1.0 if r["side"] == "C" else -1.0)
        qty, sgn = np.abs(pos), np.sign(pos)
        tracked = tr_

    exp_arr = np.array([r["exp"] for r in rows])
    bgamma = np.array([r["bgamma"] for r in rows])

    # ---- clean implied vol, per expiration ----
    # Schwab sometimes reports junk IV (e.g. 0.09% on deep ITM, or huge values on
    # illiquid strikes). Junk IV near the money makes gamma explode, so anything
    # far from that expiration's at-the-money IV is replaced by the ATM IV.
    iv, fallback, ivq = clean_iv(strike, iv, exp_arr, spot, [r["mid"] for r in rows], [r["side"] == "C" for r in rows],
                                 [r["t"] for r in rows])
    if fallback is None:
        fallback = 0.25                 # keeps the math running; flagged below and never shown as real

    for r_, v_ in zip(rows, iv):
        r_["iv"] = float(v_)
    term = term_structure(rows, spot) if not ivq["defaulted"] else []     # no fake 25% term structure
    events = detect_events(term, spot) if term else []

    def dollar_gamma(s):
        """$M of hedging per 1% move, per contract row, at price s."""
        return qty * mult * _bs_gamma(s, strike, iv, t) * s * s * 0.01 / 1e6

    dg_model = dollar_gamma(spot)
    if gamma_source == "schwab":
        # Schwab's own per-contract gamma (what thinkorswim shows); model if missing/junk
        okg = ~np.isnan(bgamma) & (bgamma > 0) & (bgamma < 1)
        dg_broker = qty * mult * np.where(okg, bgamma, 0) * spot * spot * 0.01 / 1e6
        dg = np.where(okg, dg_broker, dg_model) * sgn
    else:
        dg = dg_model * sgn

    # ---- per strike ----
    lo, hi = spot * (1 - range_pct), spot * (1 + range_pct)
    strikes = np.unique(strike[(strike >= lo) & (strike <= hi)])
    by_strike = []
    for k in strikes:
        m = strike == k
        c, p = m & is_call, m & ~is_call
        row = {
            "strike": float(k),
            "call": round(float(dg[c].sum()), 2),
            "put": round(float(dg[p].sum()), 2),
            "callOI": int(oi_raw[c].sum()), "putOI": int(oi_raw[p].sum()),
            "callVol": int(vol[c].sum()), "putVol": int(vol[p].sum()),
        }
        row["net"] = round(row["call"] + row["put"], 2)
        row["hotCall"] = row["callVol"] >= hot_min_vol and row["callVol"] > hot_ratio * max(row["callOI"], 1)
        row["hotPut"] = row["putVol"] >= hot_min_vol and row["putVol"] > hot_ratio * max(row["putOI"], 1)
        by_strike.append(row)

    net_total = float(dg.sum())
    close_est = close_estimate(strike, is_call, oi_raw, mult, exp_arr,
                               dg if dealer is not None else dg * np.where(oi > 0, oi_raw / np.where(oi > 0, oi, 1), 0),
                               rows, spot, (now or datetime.now(timezone.utc)).astimezone().date())

    # ---- heatmap: net GEX by strike x expiration ----
    exps_sorted = sorted(np.unique(exp_arr).tolist())
    heat = []
    for k in strikes[::-1]:
        m = strike == k
        heat.append({"strike": float(k),
                     "cells": [round(float(dg[m & (exp_arr == e)].sum()), 3) for e in exps_sorted]})

    # ---- gamma profile and flip ----
    grid = np.linspace(spot * (1 - range_pct), spot * (1 + range_pct), 241)
    profile = np.array([float((dollar_gamma(s) * sgn).sum()) for s in grid])
    flips = []
    for i in range(1, len(grid)):
        a, b = profile[i - 1], profile[i]
        if (a < 0) != (b < 0):
            flips.append(float(grid[i - 1] + (grid[i] - grid[i - 1]) * (-a) / (b - a)))
    flip = min(flips, key=lambda x: abs(x - spot)) if flips else None

    # ---- walls and top levels ----
    call_wall = max(by_strike, key=lambda r: r["call"]) if by_strike else None
    put_wall = min(by_strike, key=lambda r: r["put"]) if by_strike else None
    # with the flow-adjusted dealer book, calls can net negative (or puts positive) everywhere:
    # then there is no real wall on that side, rather than a misleading "least bad" strike
    if call_wall and call_wall["call"] <= 0:
        call_wall = None
    if put_wall and put_wall["put"] >= 0:
        put_wall = None
    top = sorted(by_strike, key=lambda r: abs(r["net"]), reverse=True)[:top_n]

    exps = sorted({r["exp"] for r in rows})
    greeks = dealer_greeks(spot, strike, iv, t, mult, is_call, qty * sgn, dg, exp_arr, grid, range_pct, sgn, qty,
                           now or datetime.now(timezone.utc), charm_until)
    data_warning = None
    if ivq["defaulted"]:
        flip = None
        data_warning = ("Schwab sent no usable implied volatility for this chain and none could be worked out from "
                        "option prices: the gamma flip and ATM IV can't be computed. Walls use Schwab's gamma where given.")
    elif ivq["nearReal"] < 0.5:
        data_warning = (f"Only {ivq['nearReal'] * 100:.0f}% of contracts near the money have a real implied vol "
                        "(from Schwab or their prices); the rest are estimated, so the flip is less reliable.")
    if flip is None:
        regime_note = "flip outside range" if not ivq["defaulted"] else "flip unavailable (no implied vol)"
    else:
        regime_note = "above flip" if spot >= flip else "below flip"

    return {
        "spot": round(spot, 2),
        "netGEX": round(net_total, 1),
        "regime": "positive" if net_total >= 0 else "negative",
        "regimeNote": regime_note,
        "flip": round(flip, 2) if flip else None,
        "callWall": {"strike": call_wall["strike"], "value": call_wall["call"]} if call_wall else None,
        "putWall": {"strike": put_wall["strike"], "value": put_wall["put"]} if put_wall else None,
        "levels": [{"strike": r["strike"], "net": r["net"]} for r in top],
        "byStrike": by_strike,
        "profile": [{"price": round(float(g), 2), "gex": round(float(v), 1)} for g, v in zip(grid, profile)],
        "expirations": exps,
        "atmIV": None if ivq["defaulted"] else round(fallback * 100, 1),
        "ivQuality": ivq,
        "dataWarning": data_warning,
        "closeEst": close_est,
        "gammaSource": gamma_source,
        "dealerModel": "flow" if dealer is not None else "standard",
        "trackedOI": (round(tracked / max(float(oi_raw.sum()), 1.0), 3) if dealer is not None else None),
        "volWeight": vol_weight,
        "term": [{"exp": x["exp"], "iv": round(x["iv"], 4), "t": round(x["t"], 6)} for x in term],
        "events": events,
        "em": {k: v for k, v in expected_moves(rows, spot, (now or datetime.now(timezone.utc)).astimezone().date()).items()
               if not ivq["defaulted"] or v.get("method") == "straddle"},      # straddle prices are real; a 25% model isn't
        "prevClose": (lambda v: None if v != v else v)(_num((chain.get("underlying") or {}).get("close"))),
        "heatmap": {"expirations": exps_sorted, "rows": heat},
        "contracts": len(rows),
        **greeks,
    }


CHARM_FLOOR = 30 * 60 / (365 * 86400)   # charm for contracts expiring at the horizon: measured to 30 min before


def dealer_greeks(spot, strike, iv, t, mult, is_call, pos, dg, exp_arr, grid, range_pct, sgn, qty, now, charm_until):
    """Gamma roll-off by expiration, plus vanna and charm hedging flows.

    pos: dealer position in contracts (signed; + = dealers long). Flows are the dealers' HEDGE trades in the
    underlying, in $ millions: + = dealers buy, - = dealers sell.
    - vanna: hedge flow if every option's IV falls 1 point (IV crush after an event, or a calm rally).
    - charm: hedge flow from time passing alone (price and IV unchanged) until `charm_until` (the close).
    """
    out = {}
    # ---------------- vanna: IV -1 pt -> option delta changes by -vanna*0.01; hedge = +pos*mult*vanna*0.01*S
    vanna = _bs_vanna(spot, strike, iv, t)
    vanna_flow = pos * mult * vanna * 0.01 * spot / 1e6
    # ---------------- charm: delta at the horizon minus delta now, hedge = -(change in dealer delta)
    if charm_until is None:
        charm_until = now
    h = max((charm_until - now).total_seconds(), 0.0) / (365 * 86400)
    t_end = np.maximum(t - h, np.minimum(t, CHARM_FLOOR))
    d_now = _bs_delta(spot, strike, iv, t, is_call)
    d_end = _bs_delta(spot, strike, iv, t_end, is_call)
    charm_flow = -pos * mult * (d_end - d_now) * spot / 1e6

    exps = sorted(np.unique(exp_arr).tolist())
    absg = np.abs(dg)
    tot_abs = float(absg.sum()) or 1.0
    by_exp = []
    for e in exps:
        m = exp_arr == e
        by_exp.append({"exp": e, "kind": expiry_kind(e), "net": round(float(dg[m].sum()), 1),
                       "share": round(float(absg[m].sum()) / tot_abs, 4),
                       "vanna": round(float(vanna_flow[m].sum()), 1), "charm": round(float(charm_flow[m].sum()), 1)})
    out["vannaFlow"] = round(float(vanna_flow.sum()), 1)
    out["charmFlow"] = round(float(charm_flow.sum()), 1)
    out["charmHours"] = round(h * 365 * 24, 2)

    # per-strike vanna / charm near the money (for the table)
    lo, hi = spot * (1 - range_pct), spot * (1 + range_pct)
    ks = np.unique(strike[(strike >= lo) & (strike <= hi)])
    rows = []
    for k in ks:
        m = strike == k
        rows.append({"strike": float(k), "vanna": round(float(vanna_flow[m].sum()), 2),
                     "charm": round(float(charm_flow[m].sum()), 2), "gex": round(float(dg[m].sum()), 2)})
    out["greekStrikes"] = rows

    # ---------------- roll-off: what's left after the nearest expiration expires
    roll = {"byExp": by_exp}
    if exps:
        first = exps[0]
        keep = exp_arr != first
        roll["nearest"] = {"exp": first, "share": by_exp[0]["share"], "kind": by_exp[0]["kind"]}
        # share expiring by this Friday (inclusive)
        from datetime import date as _d, timedelta as _td
        d0 = _d.fromisoformat(first)
        fri = d0 + _td(days=(4 - d0.weekday()) % 7)
        roll["byFriday"] = {"date": fri.isoformat(),
                            "share": round(sum(x["share"] for x in by_exp if x["exp"] <= fri.isoformat()), 4)}
        opex = [x for x in by_exp if x["kind"]]
        if opex:
            roll["nextOpex"] = {"exp": opex[0]["exp"], "kind": opex[0]["kind"], "share": opex[0]["share"],
                                "byThen": round(sum(x["share"] for x in by_exp if x["exp"] <= opex[0]["exp"]), 4)}
        if keep.any():
            dgk = dg * keep
            # walls / flip without the nearest expiration
            m_rng = (strike >= lo) & (strike <= hi)
            cw = pw = None
            best_c, best_p = 0.0, 0.0
            for k in ks:
                m = (strike == k) & keep
                c = float(dgk[m & is_call].sum())
                p = float(dgk[m & ~is_call].sum())
                if c > best_c:
                    best_c, cw = c, float(k)
                if p < best_p:
                    best_p, pw = p, float(k)
            prof = []
            for g in grid:
                prof.append(float((qty[keep] * mult[keep] * _bs_gamma(g, strike[keep], iv[keep], t[keep])
                                   * g * g * 0.01 / 1e6 * sgn[keep]).sum()))
            flips = [float(grid[i - 1] + (grid[i] - grid[i - 1]) * (-prof[i - 1]) / (prof[i] - prof[i - 1]))
                     for i in range(1, len(grid)) if (prof[i - 1] < 0) != (prof[i] < 0)]
            fl = min(flips, key=lambda x: abs(x - spot)) if flips else None
            roll["after"] = {"callWall": cw, "putWall": pw, "flip": round(fl, 2) if fl else None,
                             "netGEX": round(float(dgk.sum()), 1), "inRange": bool(m_rng.any())}
    out["rolloff"] = roll
    return out


def iv_surface(chain: dict, now: datetime | None = None, max_days: int = 60) -> dict:
    """Skew and term structure from the chain: ATM IV, 25-delta put/call IV and the risk reversal per expiration,
    plus the out-of-the-money IV smile for two expirations (nearest and about 30 days)."""
    now = now or datetime.now(timezone.utc)
    spot = float(chain.get("underlyingPrice") or (chain.get("underlying") or {}).get("last") or 0)
    if spot <= 0:
        raise ValueError("Chain has no underlying price")
    rows = [r for r in flatten_chain(chain, max_days, now) if r["iv"] == r["iv"]]
    if not rows:
        raise ValueError("No contracts with implied volatility")
    exps = sorted({r["exp"] for r in rows})
    term, smiles = [], {}
    for e in exps:
        rs = [r for r in rows if r["exp"] == e]
        t = max(r["t"] for r in rs)
        # out-of-the-money side only: puts below spot, calls at/above
        otm = sorted([r for r in rs if (r["side"] == "P" and r["strike"] < spot) or (r["side"] == "C" and r["strike"] >= spot)],
                     key=lambda r: r["strike"])
        if len(otm) < 5:
            continue
        near = sorted(rs, key=lambda r: abs(r["strike"] - spot))[:4]
        atm = sorted(r["iv"] for r in near)
        atm_iv = (atm[1] + atm[2]) / 2 if len(atm) >= 4 else atm[len(atm) // 2]
        # drop junk prints far from the ATM level
        otm = [r for r in otm if 0.4 * atm_iv < r["iv"] < 3.0 * atm_iv]

        def iv_at_delta(side, target):
            pts = []
            for r in otm:
                if r["side"] != side:
                    continue
                d = float(_bs_delta(spot, r["strike"], r["iv"], r["t"], side == "C"))
                pts.append((abs(d), r["iv"]))
            pts.sort()
            for (d1, v1), (d2, v2) in zip(pts, pts[1:]):
                if d1 <= target <= d2 and d2 > d1:
                    return v1 + (v2 - v1) * (target - d1) / (d2 - d1)
            return None

        p25, c25 = iv_at_delta("P", 0.25), iv_at_delta("C", 0.25)
        dte = (datetime.fromisoformat(e).date() - now.astimezone().date()).days
        term.append({"exp": e, "dte": dte, "kind": expiry_kind(e), "atm": round(atm_iv * 100, 2),
                     "put25": round(p25 * 100, 2) if p25 else None, "call25": round(c25 * 100, 2) if c25 else None,
                     "rr25": round((p25 - c25) * 100, 2) if p25 and c25 else None,
                     "move": round(spot * atm_iv * math.sqrt(t), 2)})
        smiles[e] = [{"strike": r["strike"], "iv": round(r["iv"] * 100, 2), "side": r["side"],
                      "m": round(r["strike"] / spot - 1, 4)} for r in otm if abs(r["strike"] / spot - 1) <= 0.08]
    if not term:
        raise ValueError("Not enough strikes to measure the skew")
    front = term[0]
    month = min(term, key=lambda x: abs(x["dte"] - 30))
    shape = None
    if len(term) >= 2:
        back = month if month is not front else term[-1]
        diff = front["atm"] - back["atm"]
        shape = "inverted" if diff > 1.0 else "flat" if diff > -1.0 else "normal"
    return {"spot": round(spot, 2), "term": term, "front": front["exp"], "month": month["exp"],
            "smile": {"front": smiles.get(front["exp"], []), "month": smiles.get(month["exp"], [])},
            "shape": shape, "rr25": month.get("rr25"), "atm30": month["atm"]}
