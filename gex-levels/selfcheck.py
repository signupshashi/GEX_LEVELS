"""Live-data self-check: pulls real data for a few symbols and checks every field the app's math relies on.
Read-only. The report has no account numbers, positions or keys, so it can be shared to get help.

Per symbol (option chain): underlying price present, fresh and close to the last daily close; expirations;
implied vol present and in the expected units (agrees with vol backed out of the option's own price);
gamma present and in the expected units (agrees with Black-Scholes gamma at that IV); open interest;
bid/ask quotes; call/put delta signs; and the GEX result itself (warnings, flip, walls, ATM IV).
Plus: login, daily bars, 5-minute bars, market-cap units, live stream.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone

import numpy as np

import gex


def _lvl(ok_cond, warn_cond=None):
    if ok_cond:
        return "ok"
    if warn_cond:
        return "warn"
    return "bad"


def chain_checks(sym, chain, in_session, last_close=None, fetch_ms=None, now=None):
    """Checks on one Schwab option chain. Returns a list of {symbol, name, level, text}."""
    out = []
    add = lambda name, level, text: out.append({"symbol": sym, "name": name, "level": level, "text": text})  # noqa: E731
    now = now or datetime.now(timezone.utc)
    spot = float(chain.get("underlyingPrice") or (chain.get("underlying") or {}).get("last") or 0)
    if fetch_ms is not None:
        add("Option chain", "ok" if fetch_ms < 8000 else "warn", f"received in {fetch_ms / 1000:.1f} s")
    if spot <= 0:
        add("Underlying price", "bad", "no underlying price in the chain")
        return out
    und = chain.get("underlying") or {}
    qt = und.get("quoteTime") or und.get("tradeTime")
    if qt:
        age = (now.timestamp() - float(qt) / 1000) / 60
        add("Underlying price", _lvl(not in_session or age < 15, age < 60), f"{spot:g}, quoted {age:.0f} min ago" + ("" if in_session else " (market closed)"))
    else:
        add("Underlying price", "ok", f"{spot:g} (no quote time given)")
    if last_close:
        dev = abs(spot / last_close - 1) * 100
        add("Price sanity", _lvl(dev < 15, dev < 30), f"{dev:.1f}% from the last daily close {last_close:g}")
    rows = gex.flatten_chain(chain, 35, now)
    exps = sorted({r["exp"] for r in rows})
    if not rows:
        add("Expirations", "bad", "no contracts within 35 days")
        return out
    near7 = [e for e in exps if (datetime.fromisoformat(e).date() - now.date()).days <= 7]
    add("Expirations", _lvl(len(near7) >= 1), f"{len(exps)} within 35 days ({len(near7)} within 7), {len(rows)} contracts")
    k = np.array([r["strike"] for r in rows])
    mny = np.abs(k / spot - 1)
    near = mny < 0.05
    nr = [r for r, n in zip(rows, near) if n]
    if not nr:
        add("Strikes", "bad", "no strikes within 5% of the price")
        return out
    # implied vol: present, and in percent (Schwab) - check against vol backed out of the option's own price
    iv = np.array([r["iv"] for r in nr])
    has_iv = ~np.isnan(iv)
    share = has_iv.mean()
    add("Implied vol present", _lvl(share >= 0.9, share >= 0.5), f"{share:.0%} of contracts within 5% of the price have IV from Schwab")
    mid = np.array([r["mid"] for r in nr])
    t = np.array([r["t"] for r in nr])
    calls = np.array([r["side"] == "C" for r in nr])
    kn = np.array([r["strike"] for r in nr])
    atm = (np.abs(kn / spot - 1) < 0.02) & has_iv & (mid > 0) & (t > 2 / 365)
    otm = np.where(calls, kn >= spot, kn <= spot)
    sel = atm & otm
    if sel.sum() >= 3:
        imp = gex.implied_vol(mid[sel], spot, kn[sel], t[sel], calls[sel])
        okv = ~np.isnan(imp)
        if okv.sum() >= 3:
            diff = float(np.median(np.abs(imp[okv] - iv[sel][okv]))) * 100
            add("Implied vol units", _lvl(diff < 3, diff < 8), f"Schwab IV vs IV from the option prices: median difference {diff:.1f} vol pts")
    # gamma: present, and in the expected units (shares per $1)
    bg = np.array([r["bgamma"] for r in nr])
    has_g = ~np.isnan(bg) & (bg > 0) & (bg < 1)
    add("Gamma present", _lvl(has_g.mean() >= 0.9, has_g.mean() >= 0.5), f"{has_g.mean():.0%} of contracts within 5% have gamma from Schwab")
    gsel = has_g & has_iv & (t > 2 / 365) & (np.abs(kn / spot - 1) < 0.02)
    if gsel.sum() >= 3:
        model = gex._bs_gamma(spot, kn[gsel], iv[gsel], t[gsel])
        ratio = float(np.median(bg[gsel] / model))
        add("Gamma units", _lvl(0.7 < ratio < 1.4, 0.4 < ratio < 2.5), f"Schwab gamma / Black-Scholes gamma = {ratio:.2f} (should be ~1)")
    # open interest, quotes, delta signs
    oi = np.array([r["oi"] for r in nr])
    add("Open interest", _lvl(oi.sum() > 0 and (oi > 0).mean() >= 0.5, oi.sum() > 0),
        f"{int(oi.sum()):,} contracts open within 5%; {(oi > 0).mean():.0%} of them have open interest")
    quoted = 0
    deltas_ok, deltas_n = 0, 0
    for side_key, sgn in (("callExpDateMap", 1), ("putExpDateMap", -1)):
        for ek, ss in (chain.get(side_key) or {}).items():
            try:
                if float(ek.split(":")[1]) > 35:          # same window as the contracts counted above
                    continue
            except (IndexError, ValueError):
                pass
            for sk, cs in ss.items():
                for c in cs:
                    try:
                        kk = float(c.get("strikePrice", sk))
                    except (TypeError, ValueError):
                        continue
                    if abs(kk / spot - 1) >= 0.05:
                        continue
                    b, a = c.get("bid") or 0, c.get("ask") or 0
                    if b and a and float(a) >= float(b) > 0:
                        quoted += 1
                    d = c.get("delta")
                    try:
                        d = float(d)
                        if -1.01 <= d <= 1.01 and d != -999:
                            deltas_n += 1
                            deltas_ok += (d * sgn >= -0.001)
                    except (TypeError, ValueError):
                        pass
    qs = quoted / max(1, len(nr))
    add("Bid/ask quotes", _lvl(qs >= 0.8 or not in_session, qs >= 0.4), f"{qs:.0%} of contracts within 5% have a two-sided quote" + ("" if in_session else " (market closed)"))
    if deltas_n:
        add("Delta signs", _lvl(deltas_ok == deltas_n), f"{deltas_ok} of {deltas_n} deltas have the right sign (calls +, puts -)")
    # the GEX result
    try:
        r = gex.compute(chain, max_days=7, now=now)
        q = r.get("ivQuality") or {}
        if r.get("dataWarning"):
            add("GEX levels", "bad" if q.get("defaulted") else "warn", r["dataWarning"])
        else:
            src = "Schwab" if q.get("implied", 0) < 0.2 * max(1, q.get("contracts", 1)) else "option prices (Schwab sent little IV)"
            add("GEX levels", "ok", f"Net GEX {r['netGEX']:+,.0f}M/1%, flip {r['flip'] or 'out of range'}, call wall "
                f"{(r['callWall'] or {}).get('strike', '-')}, put wall {(r['putWall'] or {}).get('strike', '-')}, ATM IV {r['atmIV']}% (IV from {src})")
    except Exception as e:  # noqa: BLE001
        add("GEX levels", "bad", f"couldn't compute: {type(e).__name__}: {e}"[:200])
    return out


def caps_check(sym, fund, price, market_caps):
    if not fund:
        return {"symbol": sym, "name": "Market cap", "level": "warn", "text": "no fundamentals returned"}
    m = market_caps(fund, price)
    raw = fund.get("marketCap")
    if m["cap"] is None:
        return {"symbol": sym, "name": "Market cap", "level": "warn", "text": f"not usable (marketCap={raw}, sharesOutstanding={fund.get('sharesOutstanding')})"}
    unit = "$ millions" if raw and m["cap"] / float(raw) > 1000 else "$" if raw else "shares x price"
    return {"symbol": sym, "name": "Market cap", "level": "ok", "text": f"${m['cap'] / 1e9:,.1f}B (Schwab reports {unit}; {m['src']})"}


def bars_check(sym, bars, last_session, index=False):
    if not bars:
        return {"symbol": sym, "name": "Daily bars", "level": "bad", "text": "none returned"}
    last = datetime.fromtimestamp(bars[-1]["time"], timezone.utc).date().isoformat()
    vol = bars[-1].get("volume") or 0
    lvl = "ok" if last >= (last_session or last) else "warn"
    v = "no share volume (index, expected)" if index and not vol else f"last volume {vol:,.0f}" if vol else "volume 0"
    if not index and not vol:
        lvl = "warn"
    return {"symbol": sym, "name": "Daily bars", "level": lvl, "text": f"{len(bars)} bars, last {last}; {v}"}


def candles_check(sym, bars, in_session, now_ts=None):
    now_ts = now_ts or time.time()
    if not bars:
        return {"symbol": sym, "name": "5-min bars", "level": "bad" if in_session else "warn", "text": "none returned"}
    age = (now_ts - bars[-1]["time"]) / 60
    return {"symbol": sym, "name": "5-min bars", "level": _lvl(not in_session or age < 12, age < 30),
            "text": f"last bar {age:.0f} min ago" + ("" if in_session else " (market closed)")}


def report_text(res: dict) -> str:
    lines = [f"GEX Levels live-data check · {res['time']} · market {res['phase']} · {res['summary']}"]
    for c in res["checks"]:
        mark = {"ok": "OK  ", "warn": "WARN", "bad": "BAD "}[c["level"]]
        lines.append(f"{mark} {c['symbol'] or '-':6s} {c['name']}: {c['text']}")
    return "\n".join(lines)


def summarize(checks):
    b = sum(1 for c in checks if c["level"] == "bad")
    w = sum(1 for c in checks if c["level"] == "warn")
    return ("all checks passed" if not b and not w else f"{b} problem(s), {w} warning(s)"), ("bad" if b else "warn" if w else "ok")


__all__ = ["chain_checks", "caps_check", "bars_check", "candles_check", "report_text", "summarize", "math"]
