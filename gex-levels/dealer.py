"""Flow-adjusted dealer positioning.

Standard GEX assumes dealers are long every call and short every put. This module keeps a
per-contract estimate of how much of the open interest was opened by customers BUYING (dealer
short) or SELLING (dealer long), using two things the app already sees:

  * the bought/sold flow estimate for each streamed contract (trade vs quote), saved per day
  * the next morning's change in open interest (OI)

Daily update, per contract, from day d to d+1:
  dOI > 0  (new positions):  net = clamp(bought - sold, -dOI, +dOI)
                             customers opened long  max(net, 0) + (dOI - |net|) / 2
                             customers opened short max(-net, 0) + (dOI - |net|) / 2
           (with no flow seen for that contract, the new OI stays "untracked")
  dOI < 0  (closed positions): every bucket (long, short, untracked) shrinks in proportion.
Untracked OI keeps the standard assumption. Customer long L, customer short S, untracked U:
  dealer position = S - L + U * (+1 for calls, -1 for puts)
It's an estimate: the flow only covers the contracts the app streamed while it was running,
and nobody outside the exchanges knows who actually traded.
"""
from __future__ import annotations

import json
import threading
from datetime import date
from pathlib import Path


def dealer_position(L: float, S: float, oi: float, is_call: bool) -> float:
    """Signed dealer position in contracts (+ = dealers long)."""
    L, S = max(L, 0.0), max(S, 0.0)
    if L + S > oi > 0:
        f = oi / (L + S)
        L, S = L * f, S * f
    elif oi <= 0:
        return 0.0
    U = oi - L - S
    return S - L + U * (1.0 if is_call else -1.0)


def step(entry: dict, new_oi: float, bought: float | None, sold: float | None) -> dict:
    """One day's update for one contract. entry: {"oi", "L", "S"} (yesterday). Returns the new entry
    with the day's interpretation (dOI, bought, sold, opened long/short, closed)."""
    oi0, L, S = float(entry.get("oi", 0)), float(entry.get("L", 0)), float(entry.get("S", 0))
    U = max(oi0 - L - S, 0.0)
    d = new_oi - oi0
    info = {"dOI": d, "bought": bought or 0, "sold": sold or 0, "openL": 0.0, "openS": 0.0, "closed": 0.0, "flow": bought is not None}
    if d > 0:
        if bought is not None and (bought + (sold or 0)) > 0:
            sold = sold or 0
            net = max(-d, min(d, bought - sold))
            rest = (d - abs(net)) / 2
            oL, oS = max(net, 0) + rest, max(-net, 0) + rest
            L, S = L + oL, S + oS
            info["openL"], info["openS"] = oL, oS
        else:
            U += d
    elif d < 0:
        tot = L + S + U
        k = new_oi / tot if tot > 0 else 0.0
        L, S, U = L * k, S * k, U * k
        info["closed"] = -d
    # keep the buckets consistent with the new OI
    tot = L + S + U
    if tot > 0 and abs(tot - new_oi) > 1e-6:
        k = new_oi / tot
        L, S = L * k, S * k
    return {"oi": new_oi, "L": round(L, 3), "S": round(S, 3)}, info


class DealerBook:
    """Per-symbol state in history/dealer_<SYMBOL>.json:
    {"day": "YYYY-MM-DD" (the OI date), "days": n, "contracts": {osi: {"oi", "L", "S"}}, "last": {...}}"""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.lock = threading.Lock()

    def _path(self, symbol):
        return self.folder / f"dealer_{symbol.upper().replace('$', '')}.json"

    def load(self, symbol):
        try:
            return json.loads(self._path(symbol).read_text())
        except (OSError, ValueError):
            return {}

    def _save(self, symbol, st):
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self._path(symbol).with_suffix(".tmp")
        tmp.write_text(json.dumps(st))
        tmp.replace(self._path(symbol))

    def update(self, symbol, today: date, ois: dict, flow_for_day) -> str:
        """Roll the state forward to today's open interest.
        ois: {osi: (oi, exp 'YYYY-MM-DD', 'C'|'P', strike)} for contracts in the chain.
        flow_for_day(d) -> {osi: {"buy", "sell"}} for the trading day d (or None if no file).
        Returns "init", "updated", "same-day", or "oi-not-updated"."""
        with self.lock:
            st = self.load(symbol)
            tday = today.isoformat()
            if st.get("day") == tday:
                return "same-day"
            cons = st.get("contracts") or {}
            if not cons:
                st = {"day": tday, "days": 0, "contracts": {s: {"oi": v[0], "L": 0.0, "S": 0.0} for s, v in ois.items()},
                      "meta": {s: [v[1], v[2], v[3]] for s, v in ois.items()}, "last": None}
                self._save(symbol, st)
                return "init"
            flow = flow_for_day(st["day"]) or {}
            # open interest is published overnight; if it hasn't changed yet, wait for it. Judge by the
            # contracts that traded (or the nearest expiration), since far-out contracts often don't change.
            common = [s for s in ois if s in cons and ois[s][0] > 0]
            traded = [s for s in common if (flow.get(s) or {}).get("buy", 0) + (flow.get(s) or {}).get("sell", 0) > 0]
            if len(traded) < 5 and common:
                e0 = min(ois[s][1] for s in common)
                traded = [s for s in common if ois[s][1] == e0]
            if traded:
                same = sum(1 for s in traded if abs(ois[s][0] - cons[s]["oi"]) < 0.5)
                if same / len(traded) > 0.9:
                    return "oi-not-updated"
            new, meta, last = {}, dict(st.get("meta") or {}), {}
            for s, (oi, exp, cp, k) in ois.items():
                if exp < tday:
                    continue
                prev = cons.get(s)
                if prev is None:                       # first time we see this contract
                    new[s] = {"oi": oi, "L": 0.0, "S": 0.0}
                else:
                    f = flow.get(s)
                    new[s], info = step(prev, oi, f["buy"] if f else None, f["sell"] if f else None)
                    if info["dOI"] or info["bought"] or info["sold"]:
                        last[s] = info
                meta[s] = [exp, cp, k]
            for s, v in cons.items():                  # outside today's chain window: carry over
                m = meta.get(s)
                if s not in new and m and m[0] >= tday:
                    new[s] = v
            meta = {s: m for s, m in meta.items() if s in new}
            st = {"day": tday, "days": int(st.get("days", 0)) + 1, "contracts": new, "meta": meta,
                  "last": {"from": st["day"], "to": tday, "flowDay": bool(flow), "contracts": last}}
            self._save(symbol, st)
            return "updated"

    def positions(self, symbol):
        st = self.load(symbol)
        return {s: (v["L"], v["S"]) for s, v in (st.get("contracts") or {}).items()}, st

    def oi_change(self, symbol, spot=None, range_pct=0.05):
        """Per strike/side summary of the last overnight update for the Flow tab."""
        st = self.load(symbol)
        last = st.get("last") or {}
        meta = st.get("meta") or {}
        rows = {}
        for s, info in (last.get("contracts") or {}).items():
            m = meta.get(s)
            if not m:
                continue
            exp, cp, k = m
            if spot and abs(k / spot - 1) > range_pct:
                continue
            r = rows.setdefault((k, cp), {"strike": k, "cp": cp, "dOI": 0.0, "bought": 0.0, "sold": 0.0,
                                         "openL": 0.0, "openS": 0.0, "closed": 0.0, "flow": False})
            for f in ("dOI", "bought", "sold", "openL", "openS", "closed"):
                r[f] += info.get(f, 0)
            r["flow"] = r["flow"] or info.get("flow", False)
        out = sorted(rows.values(), key=lambda r: (r["strike"], r["cp"]))
        return {"from": last.get("from"), "to": last.get("to"), "flowDay": last.get("flowDay"),
                "days": st.get("days", 0), "rows": out}
