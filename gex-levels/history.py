"""Intraday GEX history + locked expected-move bands.

Every refresh (at most once a minute) the key numbers are appended to
history/<SYMBOL>_<date>_<days>d.jsonl, so the page can show how net GEX,
the flip and the walls moved during the day.

Expected moves are "locked" the first time they are seen each day (daily)
and each week (weekly), anchored at the previous close, like most traders
draw them. If you start the dashboard mid-day, the lock happens then.
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
    ET = ZoneInfo("America/New_York")
except Exception:
    ET = None

_lock = threading.Lock()


def _today():
    return (datetime.now(ET) if ET else datetime.now()).date()


class History:
    def __init__(self, folder: Path):
        self.dir = folder
        self.dir.mkdir(exist_ok=True)
        self.locks_path = self.dir / "expected_moves.json"
        self._mem = {}   # path -> list of records

    def _path(self, symbol, days, day=None):
        # "Next expiration" (days <= 1) has its own file name: it used to include tomorrow's expiration
        # too, so older 1-day files hold a different measure and must not be mixed in
        win = "next1d" if int(days) <= 1 else f"{days}d"
        return self.dir / f"{symbol}_{(day or _today()).isoformat()}_{win}.jsonl"

    def _load(self, path):
        if path not in self._mem:
            rows = []
            if path.exists():
                for ln in path.read_text().splitlines():
                    try:
                        rows.append(json.loads(ln))
                    except ValueError:
                        pass
            self._mem[path] = rows
        return self._mem[path]

    def record(self, symbol, days, r, min_gap=55):
        """Append a snapshot and return today's history for this symbol/window."""
        path = self._path(symbol, days)
        with _lock:
            rows = self._load(path)
            now = int(time.time())
            if not rows or now - rows[-1]["t"] >= min_gap:
                rec = {
                    "t": now, "spot": r["spot"], "net": r["netGEX"], "flip": r["flip"],
                    "callWall": (r.get("callWall") or {}).get("strike"),
                    "putWall": (r.get("putWall") or {}).get("strike"),
                    "top": r["levels"][0]["strike"] if r.get("levels") else None,
                }
                rows.append(rec)
                with path.open("a") as f:
                    f.write(json.dumps(rec) + "\n")
            return list(rows)

    def today(self, symbol, days):
        """Today's history without adding a point."""
        with _lock:
            return list(self._load(self._path(symbol, days)))

    def locked_daily(self, symbol):
        """Today's locked daily band if one was taken: {"day", "band"} or None."""
        try:
            s = json.loads(self.locks_path.read_text()).get(symbol) or {}
        except (OSError, ValueError):
            return None
        v = s.get("daily")
        if not v or not s.get("day"):
            return None
        return {"day": s["day"], "band": {**v, "upper": round(v["anchor"] + v["move"], 2), "lower": round(v["anchor"] - v["move"], 2)}}

    def lock_em(self, symbol, em, anchor):
        """Daily/weekly expected-move bands fixed at their first reading."""
        if not em or anchor is None:
            return None
        today = _today()
        monday = today - timedelta(days=today.weekday())
        with _lock:
            try:
                locks = json.loads(self.locks_path.read_text())
            except (OSError, ValueError):
                locks = {}
            s = locks.setdefault(symbol, {})
            changed = False
            if s.get("day") != today.isoformat() and em.get("daily"):
                s["day"] = today.isoformat()
                s["daily"] = {**em["daily"], "anchor": anchor}
                changed = True
            if s.get("week") != monday.isoformat() and em.get("weekly"):
                s["week"] = monday.isoformat()
                s["weekly"] = {**em["weekly"], "anchor": anchor}
                changed = True
            if changed:
                self.locks_path.write_text(json.dumps(locks, indent=1))
        out = {}
        for k in ("daily", "weekly"):
            v = s.get(k)
            if v:
                out[k] = {**v, "upper": round(v["anchor"] + v["move"], 2),
                          "lower": round(v["anchor"] - v["move"], 2)}
        return out
