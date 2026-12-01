"""Scanner analytics: GEX sized against the underlying, its own history, gamma concentration, pinning,
confirmed regime changes and the Top-10 ranking.

Units
- Net GEX: $ millions of dealer hedging per 1% move in the underlying (gex.compute; standard dealer
  assumption: dealers long calls, short puts). This already IS "GEX per 1% move": no further scaling.
- Hedge % of ADV: |Net GEX| in dollars / average daily dollar volume of the underlying x 100, signed like Net GEX.
  "Dealers would need to trade about X% of a normal day's dollar volume for each 1% move" - an ESTIMATE of
  hedge demand from open interest, not observed dealer trading.
"""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

ADV_DAYS = 20
INDEX_SYMBOLS = {"SPX", "NDX", "RUT", "VIX", "XSP", "DJX", "XND", "OEX", "XEO"}


# ---------------------------------------------------------------- size of the underlying
def adv_dollar(bars: list[dict], today_iso: str, n: int = ADV_DAYS):
    """Average daily dollar volume (close x volume) over the last n COMPLETED sessions (today's partial bar is
    left out). Returns (adv, sessions used, None) or (None, 0, reason)."""
    done = [b for b in bars or [] if datetime.fromtimestamp(b["time"], timezone.utc).date().isoformat() < today_iso]
    last = done[-n:]
    if not last:
        return None, 0, "no daily price history"
    vols = [float(b.get("volume") or 0) for b in last]
    if sum(vols) <= 0:
        return None, 0, "no share volume (index)"
    if len(last) < 10:
        return None, len(last), f"only {len(last)} days of volume history"
    adv = sum(float(b["close"]) * v for b, v in zip(last, vols)) / len(last)
    return adv, len(last), None


def hedge_pct(net_gex_m: float, adv: float | None):
    """Signed hedge demand per 1% move as % of average daily dollar volume."""
    if adv is None or adv <= 0 or net_gex_m is None:
        return None
    return net_gex_m * 1e6 / adv * 100.0


def market_caps(fund: dict | None, price: float):
    """Market cap and float market cap ($) from Schwab's fundamental data. Schwab (like TD Ameritrade before it)
    may report these in $ millions: the unit is detected by comparing with shares outstanding x price.
    Returns {cap, floatCap, src} with None where unavailable."""
    out = {"cap": None, "floatCap": None, "src": None}
    if not fund:
        return out
    def num(k):
        try:
            v = float(fund.get(k))
            return v if v > 0 and math.isfinite(v) else None
        except (TypeError, ValueError):
            return None
    cap, fcap, sh = num("marketCap"), num("marketCapFloat"), num("sharesOutstanding")
    implied = sh * price if sh and price else None
    scale = 1.0
    if cap and implied:
        if 0.3 < cap * 1e6 / implied < 3:      # reported in $ millions
            scale = 1e6
        elif not 0.3 < cap / implied < 3:      # neither unit agrees with shares x price: don't trust it
            cap, fcap = None, None
    elif cap and cap < 1e7:                    # a $10M-or-less optionable company is implausible: millions
        scale = 1e6
    if cap:
        out["cap"], out["src"] = cap * scale, "Schwab fundamentals (market cap)"
        if fcap and fcap * scale <= cap * scale * 1.05:
            out["floatCap"] = fcap * scale
    elif implied:
        out["cap"], out["src"] = implied, "shares outstanding x price (no market cap reported; for ETFs ~ AUM)"
    return out


# ---------------------------------------------------------------- daily history (as the app runs)
class GexHistory:
    """One record per symbol, expiration window and session day: the latest reading of that day (the close,
    once the app has run through it). History exists only for days the app scanned the symbol."""

    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.lock = threading.Lock()
        self.mem: dict = {}

    def _path(self, symbol, days):
        safe = "".join(ch if ch.isalnum() else "_" for ch in symbol)
        return self.dir / f"gexhist_{safe}_{days}d.json"

    def load(self, symbol, days) -> dict:
        key = (symbol, days)
        if key not in self.mem:
            try:
                self.mem[key] = json.loads(self._path(symbol, days).read_text())
            except (OSError, ValueError):
                self.mem[key] = {}
        return self.mem[key]

    def record(self, symbol, days, day_iso, rec: dict):
        with self.lock:
            h = self.load(symbol, days)
            h[day_iso] = rec
            for k in sorted(h)[:-250]:          # about a year is plenty
                del h[k]
            try:
                self.dir.mkdir(exist_ok=True)
                p = self._path(symbol, days)
                tmp = p.with_suffix(".tmp")
                tmp.write_text(json.dumps(h))
                tmp.replace(p)
            except OSError:
                pass

    def before(self, symbol, days, day_iso) -> list[tuple[str, dict]]:
        h = self.load(symbol, days)
        return [(d, h[d]) for d in sorted(h) if d < day_iso]


def percentile_rank(values: list[float], x: float) -> float:
    """Share (0-100) of past values at or below x."""
    if not values:
        return float("nan")
    return 100.0 * sum(1 for v in values if v <= x) / len(values)


def history_view(past: list[tuple[str, dict]], net_now: float, need=(20, 60)) -> dict:
    """Percentile of today's Net GEX against the last 20 / 60 RECORDED sessions; None (with the count so far)
    until there are enough."""
    vals = [r["net"] for _, r in past if r.get("net") is not None]
    out = {"recorded": len(vals)}
    for n in need:
        out[f"p{n}"] = round(percentile_rank(vals[-n:], net_now)) if len(vals) >= n else None
    return out


def interp_profile(profile: list[dict], price: float):
    """Net GEX of today's positions re-priced at another underlying price (the gamma profile), or None if that
    price is outside the profile's range."""
    if not profile or price is None:
        return None
    xs = [p["price"] for p in profile]
    if price < xs[0] or price > xs[-1]:
        return None
    for a, b in zip(profile, profile[1:]):
        if a["price"] <= price <= b["price"]:
            w = 0 if b["price"] == a["price"] else (price - a["price"]) / (b["price"] - a["price"])
            return a["gex"] + w * (b["gex"] - a["gex"])
    return profile[-1]["gex"]


def day_change(past: list[tuple[str, dict]], net_now: float, spot_now: float, profile: list[dict]):
    """Change in Net GEX since the previous recorded session, split in two:
    price: today's positions re-priced from yesterday's price to today's (what the price move alone did);
    overnight: the rest - new open interest, contracts that expired, time decay and IV changes.
    Both use the same window of expirations. Returns None if no earlier day was recorded."""
    if not past:
        return None
    pday, prev = past[-1]
    total = net_now - prev["net"]
    out = {"prevDate": pday, "prev": round(prev["net"], 1), "total": round(total, 1), "price": None, "overnight": None}
    g_then, g_now = interp_profile(profile, prev.get("spot")), interp_profile(profile, spot_now)
    if g_then is not None and g_now is not None:
        out["price"] = round(g_now - g_then, 1)
        out["overnight"] = round(total - (g_now - g_then), 1)
    return out


# ---------------------------------------------------------------- where the gamma sits in time
def concentration(expo: list[dict], near_dte: int = 2):
    """Share of gross gamma in expirations 0-near_dte days out vs later ones."""
    if not expo:
        return None
    near = [e for e in expo if e["dte"] is not None and e["dte"] <= near_dte]
    far = [e for e in expo if e not in near]
    g_all = sum(e["gross"] for e in expo)
    if g_all <= 0:
        return None
    gn = sum(e["gross"] for e in near)
    return {"nearPct": round(gn / g_all * 100, 1), "farPct": round(100 - gn / g_all * 100, 1),
            "nearNet": round(sum(e["net"] for e in near), 1), "farNet": round(sum(e["net"] for e in far), 1),
            "nearExps": [e["exp"] for e in near], "horizon": max((e["dte"] or 0) for e in expo)}


def front_share(heat: dict, strike: float):
    """Share of a strike's net GEX (within the window) that sits in the first expiration: how much of the
    level disappears after it expires."""
    if not heat or not heat.get("rows"):
        return None
    row = next((r for r in heat["rows"] if abs(r["strike"] - strike) < 1e-9), None)
    if not row or not row["cells"]:
        return None
    tot = sum(row["cells"])
    if tot == 0:
        return None
    return max(0.0, min(1.0, row["cells"][0] / tot))


def pin_risk(by_strike: list[dict], heat: dict, spot: float, em_pct: float | None, front_exp: str | None,
             front_dte: int | None, today: date, kind_of):
    """A large POSITIVE-gamma strike right next to price, mostly in an expiration that ends today or tomorrow:
    dealers hedging it tend to lean against moves away from it. A tendency, never a direction or a promise."""
    if not by_strike or front_exp is None or front_dte is None or front_dte > 1:
        return None
    biggest = max(abs(r["net"]) for r in by_strike) or 1.0
    reach = min(1.0, 0.5 * em_pct) if em_pct else 0.5
    best = None
    for r in by_strike:
        d = (r["strike"] / spot - 1) * 100
        if r["net"] <= 0 or abs(d) > reach or r["net"] < 0.3 * biggest:
            continue
        sh = front_share(heat, r["strike"])
        if sh is None or sh < 0.4:
            continue
        if best is None or r["net"] > best["net"]:
            best = {"strike": r["strike"], "distPct": round(d, 2), "net": r["net"], "frontShare": round(sh * 100),
                    "exp": front_exp}
    if best:
        ed = date.fromisoformat(front_exp)
        best["expToday"] = ed == today
        best["friday"] = ed.weekday() == 4
        best["kind"] = kind_of(front_exp)
    return best


# ---------------------------------------------------------------- liquidity
def option_liquidity(chain: dict, spot: float, max_days: int):
    """Total open interest in the window, and the bid-ask spread (% of mid) of the at-the-money call and put in
    the first expiration."""
    oi, best = 0.0, None
    for key in ("callExpDateMap", "putExpDateMap"):
        for ek, strikes in (chain.get(key) or {}).items():
            try:
                dte = float(ek.split(":")[1])
            except (IndexError, ValueError):
                dte = 0
            if dte > max_days:
                continue
            for sk, cs in strikes.items():
                for c in cs:
                    oi += float(c.get("openInterest") or 0)
                    k = float(c.get("strikePrice", sk))
                    b, a = float(c.get("bid") or 0), float(c.get("ask") or 0)
                    if a > 0 and b > 0:
                        cand = (dte, abs(k - spot), (a - b) / ((a + b) / 2) * 100)
                        if best is None or cand[:2] < best[:2]:
                            best = cand
    spread = round(best[2], 1) if best else None
    if spread is None:              # no live quotes (e.g. outside market hours): judge on open interest, say so
        grade = "ok" if oi >= 10_000 else "thin"
    elif oi >= 50_000 and spread <= 5:
        grade = "good"
    elif oi >= 10_000 and spread <= 10:
        grade = "ok"
    else:
        grade = "thin"
    return {"oi": int(oi), "spreadPct": spread, "grade": grade, "spreadKnown": spread is not None}


# ---------------------------------------------------------------- regime changes, confirmed
class RegimeTracker:
    """Positive / negative gamma per symbol, switched only when a COMPLETED 5-minute bar closes beyond the flip
    by `buffer` percent; between flip - buffer and flip + buffer nothing changes (no flapping). One alert per
    change, and no repeat alert for the same symbol within `cooldown` seconds."""

    def __init__(self, path: Path, cooldown: int = 1800, stale: int = 1800):
        self.path, self.cooldown, self.stale = Path(path), cooldown, stale
        self.lock = threading.Lock()
        try:
            self.state = json.loads(self.path.read_text())
        except (OSError, ValueError):
            self.state = {}
        self.switches: list[dict] = self.state.pop("_switches", []) if isinstance(self.state.get("_switches"), list) else []

    def _save(self):
        try:
            self.path.parent.mkdir(exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps({**self.state, "_switches": self.switches[-200:]}))
            tmp.replace(self.path)
        except OSError:
            pass

    @staticmethod
    def side_regime(price, flip, pos_above):
        return "positive" if (price > flip) == pos_above else "negative"

    def update(self, symbol, spot, flip, regime_now, buffer_pct, last_close_fn, in_session, now=None):
        """regime_now: sign of Net GEX at spot. last_close_fn() -> (close, bar time) of the last completed 5-min
        bar, called only when price has crossed the band. Returns the state dict (with 'switch' if it changed)."""
        now = now or time.time()
        with self.lock:
            st = self.state.get(symbol)
            if flip is None:                     # no flip within range: the regime is unambiguous
                target = regime_now
                band = None
            else:
                pos_above = (regime_now == "positive") == (spot >= flip)
                band = (flip * (1 - buffer_pct / 100), flip * (1 + buffer_pct / 100))
                if band[0] <= spot <= band[1]:
                    target = None                # inside the buffer: keep what we have
                else:
                    target = self.side_regime(spot, flip, pos_above)
            if st is None or now - (st.get("seen") or 0) > self.stale:
                # first reading, or not watched for a while: a change that happened while nobody was looking
                # is not news - start fresh, no alert
                st = {"regime": target or regime_now, "since": None, "confirmedBy": None,
                      "lastAlert": (st or {}).get("lastAlert", 0), "seen": now}
                self.state[symbol] = st
                self._save()
                return dict(st)
            st["seen"] = now
            out = dict(st)
            if target and target != st["regime"] and in_session:
                close, t_bar = last_close_fn()
                ok = close is not None and (band is None or not band[0] <= close <= band[1]) and (
                    band is None or self.side_regime(close, flip, (regime_now == "positive") == (spot >= flip)) == target)
                if ok:
                    ev = {"symbol": symbol, "from": st["regime"], "to": target, "time": now, "close": close,
                          "flip": flip, "buffer": buffer_pct, "barTime": t_bar}
                    alert = now - (st.get("lastAlert") or 0) >= self.cooldown
                    st.update({"regime": target, "since": now, "confirmedBy": close})
                    if alert:
                        st["lastAlert"] = now
                        ev["id"] = f"{symbol}|{int(now)}"
                        self.switches.append(ev)
                    self._save()
                    out = dict(st)
                    out["switch"] = ev if alert else None
                else:
                    out["pending"] = target      # crossed, waiting for a 5-minute close beyond the buffer
            return out

    def recent(self, symbols, since):
        s = set(symbols)
        return [e for e in self.switches if e["symbol"] in s and e["time"] >= since]


# ---------------------------------------------------------------- Top-10 ranking
def _pct_rank(vals, x):
    vals = [v for v in vals if v is not None]
    if not vals or x is None:
        return None
    return sum(1 for v in vals if v <= x) / len(vals)


# factor -> (label, maximum points). The maxima add up to 100; the only deduction is fair option liquidity.
FACTORS = [
    ("size", "Size vs daily $ volume", 25),
    ("levels", "Distance to flip / walls", 25),
    ("history", "Unusual vs own history", 15),
    ("change", "Change since last session", 10),
    ("netsize", "Net GEX in $", 5),
    ("regime", "Recent confirmed regime change", 10),
    ("pin", "Pin risk", 5),
    ("near", "0-2 DTE concentration", 5),
    ("liq", "Option liquidity (fair: -5)", 0),
]


def score_rows(rows: list[dict]) -> None:
    """Ranking points 0-100 with each factor's contribution. An UNVALIDATED ranking to sort what deserves a look
    first - not a probability of winning, not backtested. The total is the sum of the rounded parts."""
    ok = [r for r in rows if not r.get("error")]
    norms = [abs(r["norm"]) for r in ok if r.get("norm") is not None]
    nets = [abs(r["netGEX"]) for r in ok]
    for r in ok:
        part, note, why = {}, {}, []
        # size of positioning relative to the underlying (cross-section of this scan)
        if r.get("norm") is not None:
            q = _pct_rank(norms, abs(r["norm"]))
            part["size"] = 25 * q
            rank = 1 + sum(1 for v in norms if v > abs(r["norm"]))
            note["size"] = f"#{rank} of {len(norms)} by |% of daily $ volume|"
            if q >= 0.8:
                why.append(f"hedge demand {abs(r['norm']):.1f}% of daily $ volume per 1% move (#{rank} of {len(norms)})")
        else:
            part["size"] = 12.5 * (_pct_rank(nets, abs(r["netGEX"])) or 0)
            note["size"] = "no share volume: ranked by $ Net GEX at half weight"
        q_net = _pct_rank(nets, abs(r["netGEX"])) or 0
        part["netsize"] = 5 * q_net
        note["netsize"] = f"#{1 + sum(1 for v in nets if v > abs(r['netGEX']))} of {len(nets)} by |Net GEX|"
        # distance to the nearest key level, in units of today's expected move
        unit = r.get("emPct") or 1.0
        lv = [(n, r.get(k), r.get(k + "Pct")) for n, k in (("flip", "flip"), ("call wall", "callWall"), ("put wall", "putWall"))]
        lv = [(n, v, d) for n, v, d in lv if v is not None and d is not None]
        if lv:
            n, v, d = min(lv, key=lambda x: abs(x[2]))
            em_units = abs(d) / unit
            part["levels"] = 25 * max(0.0, 1 - em_units)
            note["levels"] = f"{n} {v:g} is {abs(d):.2f}% away = {em_units:.2f}x today's expected move (0 points at 1x or more)"
            if em_units <= 0.5:
                where = "above" if d >= 0 else "below"
                why.append(f"{n} {v:g} {abs(d):.2f}% {where} ({'right at it' if em_units < 0.05 else f'{em_units:.1f}x today' + chr(39) + 's expected move'})")
            r["nearest"] = {"level": n, "value": v, "distPct": d, "em": round(em_units, 2)}
        else:
            part["levels"] = 0.0
            note["levels"] = "no flip or wall in range"
        # unusual versus its own recorded history
        h = r.get("hist") or {}
        if h.get("p20") is not None:
            part["history"] = 15 * abs(h["p20"] - 50) / 50
            note["history"] = f"20-session percentile {h['p20']} (points grow toward 0 or 100)"
            if h["p20"] >= 90 or h["p20"] <= 10:
                why.append(f"Net GEX at the {h['p20']}th percentile of its last 20 recorded sessions")
        else:
            part["history"] = 0.0
            note["history"] = f"building: {h.get('recorded', 0)} of 20 sessions recorded"
        # change since the last recorded session (total, whatever caused it)
        c = r.get("chg")
        if c and c.get("prev"):
            rel = abs(c["total"]) / max(abs(c["prev"]), 1e-9)
            part["change"] = 10 * min(1.0, rel)
            note["change"] = f"changed {rel * 100:.0f}% of the previous session's Net GEX (full points at 100%)"
            if rel >= 0.5:
                why.append(f"Net GEX changed {c['total']:+.0f}M since {c['prevDate'][5:]}")
        else:
            part["change"] = 0.0
            note["change"] = "no earlier session recorded"
        # bonuses
        rs = r.get("regimeState") or {}
        part["regime"] = 10.0 if rs.get("since") and time.time() - rs["since"] <= 2 * 3600 else 0.0
        note["regime"] = "switched in the last 2 hours (5-min close beyond the flip)" if part["regime"] else "no recent switch"
        if part["regime"]:
            why.append(f"switched to {rs['regime']} gamma (5-min close beyond the flip)")
        part["pin"] = 5.0 if r.get("pin") else 0.0
        note["pin"] = "pin conditions met" if r.get("pin") else "no pin conditions"
        if r.get("pin"):
            p = r["pin"]
            why.append(f"possible pin near {p['strike']:g} ({p['distPct']:+.2f}%, {p['frontShare']}% expires {p['exp'][5:]})")
        cc = r.get("conc")
        part["near"] = 5.0 if cc and cc["nearPct"] >= 50 else 0.0
        note["near"] = (f"{cc['nearPct']:.0f}% of gamma in 0-2 DTE (5 points at 50% or more)" if cc else "not available")
        if part["near"]:
            why.append(f"{cc['nearPct']:.0f}% of gamma in 0-2 DTE: levels are short-lived")
        liq = r.get("liq") or {}
        part["liq"] = -5.0 if liq.get("grade") == "ok" else 0.0
        note["liq"] = {"good": "good", "ok": "fair (-5)", "thin": "thin: left out of the Top 10"}.get(liq.get("grade"), "unknown")
        parts = [{"key": k, "label": lab, "max": mx, "points": round(part.get(k, 0.0)), "note": note.get(k, "")}
                 for k, lab, mx in FACTORS]
        total = sum(x["points"] for x in parts)
        r["score"] = {"points": max(0, total), "parts": parts, "reasons": why[:5], "thin": liq.get("grade") == "thin",
                      "takeaway": takeaway(r), "kind": "unvalidated ranking points, not a probability"}


def takeaway(r: dict) -> str:
    """What the positioning tends to mean - a description, not a forecast."""
    neg = r.get("regime") == "negative"
    n = r.get("nearest") or {}
    lvl, em, d = n.get("level"), n.get("em"), n.get("distPct")
    if em is not None and em <= 0.5 and d is not None:
        if lvl == "flip":
            return "At the gamma flip: dealer hedging can switch from damping moves to chasing them; wait for a 5-min close."
        name = f"{lvl} {n['value']:g}"
        if d >= 0:
            return (f"{name.capitalize()} just above in negative gamma: a push through can extend." if neg else
                    f"{name.capitalize()} just above with dealers damping moves: rallies tend to stall there.")
        return (f"{name.capitalize()} just below in negative gamma: a break can accelerate lower." if neg else
                f"{name.capitalize()} just below with dealers damping moves: dips tend to get bought there.")
    if r.get("pin"):
        p = r["pin"]
        return (f"Possible pin near {p['strike']:g} into the {p['exp'][5:]} expiration: hedging tends to lean against "
                "moves away from it (a tendency, not a target).")
    if neg:
        return "Negative gamma: dealer hedging tends to add to moves; wider ranges."
    return "Positive gamma: dealer hedging tends to damp moves; ranges and mean reversion."
