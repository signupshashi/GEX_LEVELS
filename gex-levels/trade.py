"""Option-chain data for the Trade view (planner, spreads, chain, decay).

Pulls the contracts near the money for the nearest expirations out of a
Schwab chain response and adds the thinkorswim symbol for each one, so the
page can price trades and you can paste the symbol into thinkorswim.
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402

import math
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:
    ET = None


def _num(x):
    try:
        v = float(x)
        return v if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def tos_symbol(c: dict, fallback_root: str) -> str:
    """'QQQ   261127C00640000' (Schwab/OSI) -> '.QQQ261127C640' (thinkorswim)."""
    sym = (c.get("symbol") or "").strip()
    if len(sym) >= 21:
        root, rest = sym[:6].strip(), sym[6:]
        ymd, cp, k = rest[:6], rest[6], int(rest[7:15]) / 1000
    else:  # build it ourselves
        root = fallback_root
        exp = datetime.fromisoformat(str(c.get("expirationDate"))[:10])
        ymd, cp, k = exp.strftime("%y%m%d"), "C" if c.get("putCall") == "CALL" else "P", float(c.get("strikePrice"))
    ks = f"{k:g}" if k != int(k) else str(int(k))
    return f".{root}{ymd}{cp}{ks}"


def seconds_to_close(now=None, close_dt=None):
    """Seconds until today's regular close (from Schwab market hours when known,
    otherwise 4:00 pm ET). 0 after the close or on a market holiday."""
    now = now or datetime.now(timezone.utc)
    if close_dt is not None:
        return max(0, int((close_dt - now).total_seconds()))
    if ET is None:
        return None
    et = now.astimezone(ET)
    close = et.replace(hour=16, minute=0, second=0, microsecond=0)
    return max(0, int((close - et).total_seconds()))


def regular_session(hours_json):
    """(start, end) of the regular session in a Schwab market-hours response (EQO, then EQ),
    False when the market is closed that day, None if unknown."""
    found, open_flags = {}, []

    def walk(x, product=None):
        if isinstance(x, dict):
            product = x.get("product", product)
            if "isOpen" in x:
                open_flags.append(bool(x["isOpen"]))
            for k, v in x.items():
                if k == "regularMarket" and isinstance(v, list):
                    for sess in v:
                        try:
                            st = datetime.fromisoformat(str(sess["start"]).replace("Z", "+00:00"))
                            en = datetime.fromisoformat(str(sess["end"]).replace("Z", "+00:00"))
                            found.setdefault(product or "?", []).append((st, en))
                        except (KeyError, ValueError):
                            pass
                else:
                    walk(v, product)
        elif isinstance(x, list):
            for v in x:
                walk(v, product)

    walk(hours_json)
    for prod in ("EQO", "EQ"):
        if found.get(prod):
            return min(x[0] for x in found[prod]), max(x[1] for x in found[prod])
    if found:
        allv = [x for v in found.values() for x in v]
        return min(x[0] for x in allv), max(x[1] for x in allv)
    if open_flags and not any(open_flags):
        return False
    return None


def regular_close(hours_json):
    """Today's regular-session end from a Schwab market-hours response.
    Prefers equity options (EQO), then equities (EQ); index options (IND) run
    15 minutes later, so they are only used if nothing else is there.
    Returns False when Schwab says the market is closed today, None if unknown."""
    found, open_flags = {}, []

    def walk(x, product=None):
        if isinstance(x, dict):
            product = x.get("product", product)
            if "isOpen" in x:
                open_flags.append(bool(x["isOpen"]))
            for k, v in x.items():
                if k == "regularMarket" and isinstance(v, list):
                    for sess in v:
                        try:
                            end = datetime.fromisoformat(str(sess["end"]).replace("Z", "+00:00"))
                            found.setdefault(product or "?", []).append(end)
                        except (KeyError, ValueError):
                            pass
                else:
                    walk(v, product)
        elif isinstance(x, list):
            for v in x:
                walk(v, product)

    walk(hours_json)
    for prod in ("EQO", "EQ"):
        if found.get(prod):
            return max(found[prod])
    if found:
        return max(e for v in found.values() for e in v)
    if open_flags and not any(open_flags):
        return False
    return None


def session_timing(now, close_dt=None, next_sess=None):
    """When you can next trade, for the planner.
    Returns (closed, gap_secs, session_secs): closed = today's session is over (or no session today),
    gap_secs = seconds until trading starts (0 during the session), session_secs = seconds from when
    trading starts until that session's close.
    next_sess: (open, close) of the next trading session from Schwab market hours (skips holidays,
    knows half days); without it the next weekday 9:30-16:00 ET is assumed."""
    s2c = 0 if close_dt is False else seconds_to_close(now, close_dt or None)
    if s2c is None or ET is None:
        return False, 0, s2c or 0
    et = now.astimezone(ET)
    open_today = et.replace(hour=9, minute=30, second=0, microsecond=0)
    if s2c > 0:
        if et < open_today:   # pre-market: trading starts at today's open
            close = et + timedelta(seconds=s2c)
            return False, int((open_today - et).total_seconds()), int((close - open_today).total_seconds())
        return False, 0, s2c
    if next_sess:
        o, c = next_sess
        return True, max(0, int((o - now).total_seconds())), int((c - o).total_seconds())
    # closed: next weekday's session (holidays unknown without market hours)
    d = et.date() + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    nxt = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)
    return True, int((nxt - et).total_seconds()), int(6.5 * 3600)


def chain_table(chain: dict, root: str, max_exps: int = 5, range_pct: float = 0.07, now=None, close_dt=None,
                next_sess=None) -> dict:
    now = now or datetime.now(timezone.utc)
    und = chain.get("underlying") or {}
    spot = _num(chain.get("underlyingPrice")) or _num(und.get("last"))
    closed, gap, session = session_timing(now, close_dt, next_sess)
    today_et = (now.astimezone(ET) if ET else now).date().isoformat()
    exps = {}
    for side, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for exp_key, strikes in (chain.get(key) or {}).items():
            exp = exp_key.split(":")[0]
            for contracts in strikes.values():
                for c in contracts:
                    k = _num(c.get("strikePrice"))
                    if k is None or abs(k / spot - 1) > range_pct:
                        continue
                    if c.get("nonStandard") or (_num(c.get("multiplier")) or 100) != 100:
                        continue
                    if closed and (int(_num(c.get("daysToExpiration")) or 0) <= 0 or exp <= today_et):
                        continue   # today's options already expired at the close
                    t = None
                    if c.get("expirationDate"):
                        try:
                            dt = datetime.fromisoformat(str(c["expirationDate"]).replace("Z", "+00:00"))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            t = (dt - now).total_seconds() / (365 * 86400)
                        except ValueError:
                            pass
                    if t is None:
                        t = (_num(c.get("daysToExpiration")) or 0) / 365
                    # same-day options stop trading at today's close (1:00 pm ET on half days)
                    if close_dt and (int(_num(c.get("daysToExpiration")) or 0) == 0 or exp == today_et):
                        t = min(t, max(0.0, (close_dt - now).total_seconds()) / (365 * 86400))
                    bid, ask = _num(c.get("bid")) or 0, _num(c.get("ask")) or 0
                    mark = _num(c.get("mark"))
                    mid = (bid + ask) / 2 if bid > 0 and ask > 0 else (mark or _num(c.get("last")) or 0)
                    iv = _num(c.get("volatility"))
                    iv = iv / 100 if iv and 1 < iv < 500 else None
                    e = exps.setdefault(exp, {"exp": exp, "t": max(t, 60 / (365 * 86400)),
                                              "dte": int(_num(c.get("daysToExpiration")) or 0), "rows": {}})
                    row = e["rows"].setdefault(k, {"strike": k})
                    row[side] = {
                        "bid": bid, "ask": ask, "mid": round(mid, 3), "last": _num(c.get("last")),
                        "delta": _num(c.get("delta")), "gamma": _num(c.get("gamma")),
                        "theta": _num(c.get("theta")), "vega": _num(c.get("vega")), "iv": iv,
                        "oi": int(_num(c.get("openInterest")) or 0), "vol": int(_num(c.get("totalVolume")) or 0),
                        "tos": tos_symbol(c, root),
                    }
    out = []
    for exp in sorted(exps)[:max_exps]:
        e = exps[exp]
        rows = [e["rows"][k] for k in sorted(e["rows"])]
        # ATM IV for this expiration (used when a contract has no IV)
        near = [r for r in rows if abs(r["strike"] / spot - 1) < 0.01]
        ivs = [r[s]["iv"] for r in near for s in ("C", "P") if s in r and r[s]["iv"]]
        e["atmIV"] = sorted(ivs)[len(ivs) // 2] if ivs else None
        e["rows"] = rows
        out.append(e)
    return {
        "spot": spot,
        "prevClose": _num(und.get("close")),
        "dayHigh": _num(und.get("highPrice")),
        "dayLow": _num(und.get("lowPrice")),
        "secsToClose": 0 if close_dt is False else seconds_to_close(now, close_dt or None),
        "marketClosed": closed, "secsToOpen": gap, "sessionSecs": session,
        "expirations": out,
    }


def demo_prices(chain: dict, now) -> dict:
    """Add Black-Scholes bid/ask/greeks to the demo chain (it only has OI)."""
    spot = chain["underlyingPrice"]

    def ncdf(x):
        return 0.5 * (1 + math.erf(x / math.sqrt(2)))

    for key, side in (("callExpDateMap", "C"), ("putExpDateMap", "P")):
        for exp_key, strikes in chain[key].items():
            for cs in strikes.values():
                for c in cs:
                    k = c["strikePrice"]
                    dt = datetime.fromisoformat(c["expirationDate"].replace("Z", "+00:00"))
                    t = max((dt - now).total_seconds() / (365 * 86400), 1e-4)
                    iv = 0.30 + 0.9 * abs(k / spot - 1) + (0.06 if side == "P" else 0)  # simple smile
                    st = iv * math.sqrt(t)
                    d1 = (math.log(spot / k) + (RISK_FREE_RATE + 0.5 * iv * iv) * t) / st
                    d2 = d1 - st
                    disc = k * math.exp(-RISK_FREE_RATE * t)
                    if side == "C":
                        price, delta = spot * ncdf(d1) - disc * ncdf(d2), ncdf(d1)
                    else:
                        price, delta = disc * ncdf(-d2) - spot * ncdf(-d1), ncdf(d1) - 1
                    pdf = math.exp(-d1 * d1 / 2) / math.sqrt(2 * math.pi)
                    spread = max(0.01, round(0.01 + 0.012 * price, 2))
                    c.update({
                        "bid": round(max(0.0, price - spread / 2), 2), "ask": round(price + spread / 2, 2),
                        "mark": round(price, 2), "volatility": round(iv * 100, 2), "delta": round(delta, 3),
                        "gamma": round(pdf / (spot * st), 4), "theta": round((-spot * pdf * iv / (2 * math.sqrt(t))
                                         - RISK_FREE_RATE * disc * (ncdf(d2) if side == "C" else -ncdf(-d2))) / 365, 3),
                        "vega": round(spot * pdf * math.sqrt(t) / 100, 3),
                        "symbol": f"QQQ   {exp_key[2:4]}{exp_key[5:7]}{exp_key[8:10]}{side}{int(k * 1000):08d}",
                    })
    chain.setdefault("underlying", {}).update({"close": 627.52, "highPrice": 637.61, "lowPrice": 607.74, "last": spot})
    return chain
