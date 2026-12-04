"""Live portfolio risk: totals, beta weighting, stress tests and limits. Read-only; it warns, never trades.

Scenario P/L re-prices every option with Black-Scholes at the shocked price, implied vol and (optionally) one
day later, and subtracts the same model's value today - so the result is the CHANGE in value, not affected by
the model's level being a little off the market. Shares move 1:1 with their underlying.

Beta-weighted mode: a SPY move of x% moves each underlying by beta x x% (beta from 60 days of daily returns
against SPY; 1.0 when unknown, and flagged). Same-% mode: every underlying moves x%.
"""
from __future__ import annotations

from rates import RISK_FREE_RATE  # noqa: E402

import json
import math
import threading
from datetime import datetime, timezone
from pathlib import Path

SPOT_MOVES = [-10, -5, -3, -2, -1, 0, 1, 2, 3, 5, 10]
IV_MOVES = [-10, -5, 0, 5, 10]          # implied vol points
RATE = RISK_FREE_RATE
DEFAULT_IV = 30.0
INDEX_BETA1 = {"SPY", "SPX", "XSP", "SPXW", "VOO", "IVV", "$SPX"}

LIMIT_DEFAULTS = {"enabled": False, "maxScenarioLoss": 2000.0, "maxBetaDelta": 25000.0, "maxConcentration": 60.0,
                  "maxShortGamma": 2000.0, "mode": "beta", "horizon": 0}


def _ncdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def bs(s, k, t, iv, call):
    if s <= 0:
        return max(0.0, k - s) if not call else 0.0
    if t <= 0 or iv <= 0:
        return max(0.0, s - k) if call else max(0.0, k - s)
    d1 = (math.log(s / k) + (RATE + iv * iv / 2) * t) / (iv * math.sqrt(t))
    d2 = d1 - iv * math.sqrt(t)
    return s * _ncdf(d1) - k * math.exp(-RATE * t) * _ncdf(d2) if call else k * math.exp(-RATE * t) * _ncdf(-d2) - s * _ncdf(-d1)


def beta(stock_closes: list[float], spy_closes: list[float], n: int = 60):
    """Regression beta of daily returns over the last n days (aligned by position from the end)."""
    m = min(len(stock_closes), len(spy_closes)) - 1
    if m < 20:
        return None
    a, b = stock_closes[-(min(n, m) + 1):], spy_closes[-(min(n, m) + 1):]
    ra = [a[i + 1] / a[i] - 1 for i in range(len(a) - 1)]
    rb = [b[i + 1] / b[i] - 1 for i in range(len(b) - 1)]
    mb, ma = sum(rb) / len(rb), sum(ra) / len(ra)
    var = sum((x - mb) ** 2 for x in rb)
    if var <= 0:
        return None
    return round(sum((x - mb) * (y - ma) for x, y in zip(rb, ra)) / var, 3)


def _years(exp: str, now: datetime) -> float:
    e = datetime.fromisoformat(exp).replace(hour=21, minute=0, tzinfo=timezone.utc)      # ~4 pm ET
    return max(0.0, (e - now).total_seconds() / (365 * 86400))


def legs(positions: list[dict]):
    """Positions (accounts.snapshot rows) -> legs for re-pricing. Missing IV / price is recorded, not hidden."""
    out, notes = [], []
    for p in positions:
        und, px = p.get("underlying"), p.get("undPrice")
        if not und:
            continue
        if not px:
            notes.append(f"{p.get('symbol')}: no underlying price - left out of the stress test")
            continue
        if p.get("type") == "OPTION":
            iv = p.get("iv")
            assumed = not iv or iv <= 0
            if assumed:
                iv = DEFAULT_IV
                notes.append(f"{p.get('tos') or p.get('symbol')}: no implied vol from Schwab - {DEFAULT_IV:.0f}% assumed")
            out.append({"kind": "option", "und": und, "S": float(px), "K": float(p["strike"]), "exp": p["exp"], "call": p.get("cp") == "C",
                        "qty": float(p["qty"]), "mult": float(p.get("mult") or 100), "iv": float(iv) / 100, "ivAssumed": assumed,
                        "label": p.get("tos") or p.get("symbol")})
        else:
            out.append({"kind": "stock", "und": und, "S": float(px), "qty": float(p["qty"]), "label": p.get("symbol")})
    return out, notes


def leg_pl(leg, move_pct, iv_pts, horizon_days, now):
    s1 = leg["S"] * (1 + move_pct / 100)
    if leg["kind"] == "stock":
        return leg["qty"] * (s1 - leg["S"])
    t0 = _years(leg["exp"], now)
    t1 = max(0.0, t0 - horizon_days / 365)
    v0 = bs(leg["S"], leg["K"], t0, leg["iv"], leg["call"])
    v1 = bs(s1, leg["K"], t1, max(0.01, leg["iv"] + iv_pts / 100), leg["call"])
    return leg["qty"] * leg["mult"] * (v1 - v0)


def stress(legs_, betas: dict, mode: str = "beta", horizon_days: float = 0, now=None):
    """Grid of total P/L: rows = spot move (%: SPY move in beta mode), cols = IV change (pts). Also the P/L by
    underlying in the worst cell."""
    now = now or datetime.now(timezone.utc)
    grid, worst, by_und_worst = [], None, {}
    for m in SPOT_MOVES:
        row = []
        for v in IV_MOVES:
            per = {}
            for lg in legs_:
                b = betas.get(lg["und"], 1.0) if mode == "beta" else 1.0
                per[lg["und"]] = per.get(lg["und"], 0.0) + leg_pl(lg, m * (b if b is not None else 1.0), v, horizon_days, now)
            tot = sum(per.values())
            row.append(round(tot, 2))
            if worst is None or tot < worst["pl"]:
                worst = {"pl": round(tot, 2), "move": m, "iv": v}
                by_und_worst = {k: round(x, 2) for k, x in per.items()}
        grid.append(row)
    return {"spot": SPOT_MOVES, "iv": IV_MOVES, "grid": grid, "worst": worst, "worstByUnderlying": by_und_worst,
            "mode": mode, "horizon": horizon_days}


def totals(positions: list[dict], betas: dict, spy_price: float | None):
    """Net $ delta, beta-weighted delta (SPY shares and $), gamma in $ delta per 1% move, theta $/day, vega $/vol pt."""
    t = {"dollarDelta": 0.0, "betaDollarDelta": 0.0, "gamma1pct": 0.0, "theta": 0.0, "vega": 0.0, "missingGreeks": []}
    for p in positions:
        px = p.get("undPrice")
        if not px:
            continue
        b = betas.get(p.get("underlying"), 1.0)
        b = 1.0 if b is None else b
        d = float(p.get("delta") or 0)          # shares
        t["dollarDelta"] += d * px
        t["betaDollarDelta"] += d * px * b
        t["gamma1pct"] += float(p.get("gamma") or 0) * px * px * 0.01     # change in $ delta for a 1% move
        t["theta"] += float(p.get("theta") or 0)
        t["vega"] += float(p.get("vega") or 0)
        if p.get("type") == "OPTION" and not p.get("greeks"):
            t["missingGreeks"].append(p.get("tos") or p.get("symbol"))
    t["betaSpyShares"] = round(t["betaDollarDelta"] / spy_price, 1) if spy_price else None
    for k in ("dollarDelta", "betaDollarDelta", "gamma1pct", "theta", "vega"):
        t[k] = round(t[k], 2)
    return t


def check_limits(lim: dict, tot: dict, st: dict) -> list[dict]:
    """Limit status lines: level 'ok' / 'warn' (80%+) / 'hit'."""
    if not lim.get("enabled"):
        return []
    out = []
    def add(name, used, cap, text):
        if cap <= 0:
            return
        r = used / cap
        out.append({"name": name, "used": round(used, 2), "cap": cap, "pct": round(r * 100),
                    "level": "hit" if r >= 1 else "warn" if r >= 0.8 else "ok", "text": text})
    worst = -(st.get("worst") or {}).get("pl", 0.0)
    add("Worst stress-test loss", max(0.0, worst), lim["maxScenarioLoss"],
        f"worst case ${max(0.0, worst):,.0f} (SPY {(st.get('worst') or {}).get('move', 0):+}%, IV {(st.get('worst') or {}).get('iv', 0):+} pts)")
    add("Beta-weighted delta", abs(tot["betaDollarDelta"]), lim["maxBetaDelta"], f"${tot['betaDollarDelta']:,.0f} SPY-equivalent")
    neg = [-v for v in (st.get("worstByUnderlying") or {}).values() if v < 0]
    if neg and worst > 0:
        top_und, top_loss = max(((k, -v) for k, v in st["worstByUnderlying"].items() if v < 0), key=lambda x: x[1])
        share = top_loss / sum(neg) * 100
        add("Concentration", share, lim["maxConcentration"], f"{top_und} is {share:.0f}% of the worst-case loss")
    add("Short gamma", max(0.0, -tot["gamma1pct"]), lim["maxShortGamma"], f"${tot['gamma1pct']:,.0f} of delta change per 1% move")
    return out


class PortfolioLimits:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def get(self) -> dict:
        try:
            d = json.loads(self.path.read_text())
        except (OSError, ValueError):
            d = {}
        return {k: d.get(k, v) for k, v in LIMIT_DEFAULTS.items()}

    def update(self, body: dict) -> dict:
        def num(x, lo, hi, d):
            try:
                v = float(x)
                return min(hi, max(lo, v)) if v == v else d
            except (TypeError, ValueError):
                return d
        with self.lock:
            s = self.get()
            if "enabled" in body:
                s["enabled"] = bool(body["enabled"])
            for k, hi in (("maxScenarioLoss", 1e8), ("maxBetaDelta", 1e9), ("maxConcentration", 100), ("maxShortGamma", 1e8)):
                if k in body:
                    s[k] = round(num(body[k], 0, hi, LIMIT_DEFAULTS[k]), 2)
            if body.get("mode") in ("beta", "same"):
                s["mode"] = body["mode"]
            if "horizon" in body:
                s["horizon"] = 1 if str(body["horizon"]) in ("1", "1.0", "True", "true") else 0
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(s))
            tmp.replace(self.path)
            return s
