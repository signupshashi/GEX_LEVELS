"""Option-flow estimate from Schwab's live option quotes (LEVELONE_OPTIONS).

Schwab doesn't publish who initiated each trade, so this uses the standard
"trade vs quote" rule: when a contract's volume goes up, the new volume is
counted as BOUGHT if it printed at/above the ask (or closer to the ask than
the bid), SOLD if at/below the bid (or closer to the bid), and NEUTRAL exactly
at the mid. When the quote lags a fast move and the price is far outside it,
the side comes from the tick test instead (see classify). Several trades
between two updates are attributed at the last price. It's an estimate, and whether trades opened or closed positions is only
known the next morning when open interest updates.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:
    ET = None


def _today():
    return (datetime.now(ET) if ET else datetime.now()).date()


def flow_for_day(folder, day: str):
    """{osi: {"buy", "sell"}} saved for a trading day, or None."""
    import json
    from pathlib import Path
    try:
        data = json.loads((Path(folder) / f"flow_{day}.json").read_text())
    except (OSError, ValueError):
        return None
    return {s: {"buy": a.get("buy", 0), "sell": a.get("sell", 0)} for s, a in (data.get("agg") or {}).items()}


def parse_osi(sym):
    if not sym or len(sym) < 21:
        return None
    root, rest = sym[:6].strip(), sym[6:]
    try:
        return root, f"20{rest[0:2]}-{rest[2:4]}-{rest[4:6]}", rest[6], int(rest[7:15]) / 1000
    except (ValueError, IndexError):
        return None


def classify(px, prev_q, cur_q, prev_last):
    """Bought / sold / neutral for a print at px.
    Schwab sends quote and trade updates bundled (about once a second), so either the quote from
    before this update or the one that came with it may be the one the trade hit. Use the quote
    that contains the price (or, failing that, whose mid is nearest). If the price is still far
    outside that quote (quotes lagging a fast move), the quote can't tell the side, so fall back
    to the tick test: above the previous trade = bought, below = sold.
    Returns (bid, ask, side, basis) with basis "quote" or "tick"."""
    qs = [(b, a) for b, a in (prev_q, cur_q) if b is not None and a is not None and a >= b > 0]
    if not qs:
        return None, None, _tick(px, prev_last), "tick"
    inside = [q for q in qs if q[0] - 1e-9 <= px <= q[1] + 1e-9]
    bid, ask = inside[0] if inside else min(qs, key=lambda q: abs(px - (q[0] + q[1]) / 2))
    spread, mid = ask - bid, (bid + ask) / 2
    outside = max(bid - px, px - ask, 0)
    if outside > max(2 * spread, 0.03, 0.02 * mid):
        return bid, ask, _tick(px, prev_last), "tick"
    if px >= ask - 1e-9 or px > mid + 1e-9:
        return bid, ask, "buy", "quote"
    if px <= bid + 1e-9 or px < mid - 1e-9:
        return bid, ask, "sell", "quote"
    return bid, ask, "neutral", "quote"


def _tick(px, prev_last):
    if prev_last is None or abs(px - prev_last) < 1e-9:
        return "neutral"
    return "buy" if px > prev_last else "sell"


class FlowBook:
    def __init__(self, big_premium=50_000, big_qty=500):
        self.lock = threading.Lock()
        self.big_premium, self.big_qty = big_premium, big_qty
        self.reset()

    def reset(self):
        self.day = _today()
        self.state = {}      # option symbol -> {bid, ask, last, vol}
        self.agg = {}        # option symbol -> {buy, sell, neutral, buyPrem, sellPrem, neutralPrem}
        self.big = []        # recent large trades
        self.started = time.time()

    # ---- persistence: today's per-contract totals survive a restart and feed the dealer model ----
    def save(self, folder):
        import json
        from pathlib import Path
        with self.lock:
            data = {"day": self.day.isoformat(), "agg": self.agg, "watched": sorted(self.state)}
        folder = Path(folder); folder.mkdir(parents=True, exist_ok=True)
        p = folder / f"flow_{data['day']}.json"
        tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(data)); tmp.replace(p)

    def load(self, folder):
        import json
        from pathlib import Path
        p = Path(folder) / f"flow_{_today().isoformat()}.json"
        try:
            data = json.loads(p.read_text())
        except (OSError, ValueError):
            return
        with self.lock:
            if data.get("day") == self.day.isoformat():
                for sym, a in (data.get("agg") or {}).items():
                    cur = self.agg.setdefault(sym, {"buy": 0, "sell": 0, "neutral": 0, "buyPrem": 0.0, "sellPrem": 0.0, "neutralPrem": 0.0})
                    for k, v in a.items():
                        cur[k] = cur.get(k, 0) + v

    def rebase(self, syms=None):
        """Forget the last-seen volume (all contracts, or the given ones). Used when a contract is
        (re)subscribed or the stream reconnects: volume that traded while we weren't watching must not
        be counted as one big trade at the next price."""
        with self.lock:
            for s in (list(self.state) if syms is None else syms):
                st = self.state.get(s)
                if st:
                    st.pop("vol", None)
                    st.pop("prev_last", None)

    def today_by_contract(self):
        with self.lock:
            if self.day != _today():      # no option update yet today: yesterday's totals are not today's flow
                return {}
            return {s: {"buy": a["buy"], "sell": a["sell"]} for s, a in self.agg.items()}

    def detail_by_contract(self):
        """Copy of today's per-contract totals with premiums and the direction-quality counters (dealer model).
        Empty until the first option update of a new day (the totals still in memory are yesterday's, and the
        flow-adjusted book already counts those once the overnight open interest arrives)."""
        with self.lock:
            if self.day != _today():
                return {}
            return {s: dict(a) for s, a in self.agg.items()}

    def on_message(self, msg):
        """Handler for schwab-py add_level_one_option_handler."""
        if _today() != self.day:
            if getattr(self, "folder", None):
                try:
                    self.save(self.folder)      # finish yesterday's file first
                except OSError:
                    pass
            with self.lock:
                self.reset()
        for item in msg.get("content", []):
            self.update(item.get("key"), item)

    def update(self, sym, f, now=None):
        if not sym:
            return
        with self.lock:
            st = self.state.setdefault(sym, {})
            prev_bid, prev_ask, prev_vol = st.get("bid"), st.get("ask"), st.get("vol")
            if f.get("BID_PRICE") is not None:
                st["bid"] = float(f["BID_PRICE"])
            if f.get("ASK_PRICE") is not None:
                st["ask"] = float(f["ASK_PRICE"])
            if f.get("LAST_PRICE") is not None:
                st["last"] = float(f["LAST_PRICE"])
            if f.get("LAST_SIZE") is not None:      # Schwab streams only changed fields: keep the last one seen
                try:
                    st["lsize"] = float(f["LAST_SIZE"])
                except (TypeError, ValueError):
                    pass
            vol = f.get("TOTAL_VOLUME")
            if vol is None:
                return
            vol = float(vol)
            st["vol"] = vol
            if prev_vol is None:          # first sighting: volume before we started watching
                st["base"] = vol
                return
            dq = vol - prev_vol
            if dq <= 0 or st.get("last") is None:
                return
            px = st["last"]
            bid, ask, side, basis = classify(px, (prev_bid, prev_ask), (st.get("bid"), st.get("ask")), st.get("prev_last"))
            st["prev_last"] = px
            prem = dq * px * 100
            a = self.agg.setdefault(sym, {"buy": 0, "sell": 0, "neutral": 0, "buyPrem": 0.0, "sellPrem": 0.0, "neutralPrem": 0.0})
            a[side] += dq
            a[side + "Prem"] += prem
            # how clear the side is (the dealer model's confidence score): classified by the tick test because the
            # quote lagged, and volume that arrived as several trades in one update (all given the last price's side)
            if basis == "tick":
                a["tickVol"] = a.get("tickVol", 0) + dq
            ls = st.get("lsize")
            if ls is not None and ls > 0:
                a["sizedVol"] = a.get("sizedVol", 0) + dq
                if dq > ls + 1e-9:
                    a["multiVol"] = a.get("multiVol", 0) + dq
            if prem >= self.big_premium or dq >= self.big_qty:
                self.big.append({"t": now or time.time(), "sym": sym, "side": side, "qty": dq, "price": px, "premium": prem,
                                 "bid": bid, "ask": ask, "basis": basis})
                self.big = self.big[-200:]

    def summary(self, underlying: str, spot: float | None = None) -> dict:
        und = underlying.upper()
        with self.lock:
            by = {}
            tot = {"callBuy": 0.0, "callSell": 0.0, "putBuy": 0.0, "putSell": 0.0, "neutral": 0.0,
                   "callBuyVol": 0, "callSellVol": 0, "putBuyVol": 0, "putSellVol": 0}
            n = 0
            for sym, a in self.agg.items():
                p = parse_osi(sym)
                if not p or not _match(p[0], und):
                    continue
                n += 1
                _, exp, cp, k = p
                row = by.setdefault(k, {"strike": k, "cBuy": 0.0, "cSell": 0.0, "pBuy": 0.0, "pSell": 0.0})
                if cp == "C":
                    row["cBuy"] += a["buyPrem"]; row["cSell"] += a["sellPrem"]
                    tot["callBuy"] += a["buyPrem"]; tot["callSell"] += a["sellPrem"]
                    tot["callBuyVol"] += a["buy"]; tot["callSellVol"] += a["sell"]
                else:
                    row["pBuy"] += a["buyPrem"]; row["pSell"] += a["sellPrem"]
                    tot["putBuy"] += a["buyPrem"]; tot["putSell"] += a["sellPrem"]
                    tot["putBuyVol"] += a["buy"]; tot["putSellVol"] += a["sell"]
                tot["neutral"] += a["neutralPrem"]
            big = []
            for b in reversed(self.big):
                p = parse_osi(b["sym"])
                if p and _match(p[0], und):
                    big.append({**b, "exp": p[1], "cp": p[2], "strike": p[3], "tos": _tos(p)})
                if len(big) >= 60:
                    break
            watched = sum(1 for s in self.state if (lambda q: q and _match(q[0], und))(parse_osi(s)))
        tot["bullish"] = tot["callBuy"] + tot["putSell"]
        tot["bearish"] = tot["putBuy"] + tot["callSell"]
        tot["net"] = tot["bullish"] - tot["bearish"]
        return {"since": self.started, "contracts": n, "watched": watched, "totals": tot,
                "byStrike": sorted(by.values(), key=lambda r: r["strike"]), "big": big}


# index options trade under extra roots (weeklies / PM-settled)
INDEX_ROOTS = {"SPX": {"SPX", "SPXW"}, "NDX": {"NDX", "NDXP"}, "RUT": {"RUT", "RUTW"}, "XSP": {"XSP"}, "VIX": {"VIX", "VIXW"}}


def _match(root, und):
    return root == und or root in INDEX_ROOTS.get(und, ())


def _tos(p):
    root, exp, cp, k = p
    ks = f"{k:g}" if k != int(k) else str(int(k))
    return f".{root}{exp[2:4]}{exp[5:7]}{exp[8:10]}{cp}{ks}"
