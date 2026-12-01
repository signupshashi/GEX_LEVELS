"""Daily option-chain snapshots: your own options history.

Schwab has no historical option chains or open interest. After each session closes, the app saves every
tracked symbol's chain (expirations up to 60 days) in a compact gzip file:

    history/chains/<SYMBOL>/<YYYY-MM-DD>.json.gz

Open interest in a snapshot is what Schwab reported during that session (it reflects the PREVIOUS session's
close; Schwab updates it once a day before the open). Prices, IV and greeks are as of the snapshot time
(after the close). The files are written once and never changed, so backups can copy new files only.
"""
from __future__ import annotations

import gzip
import json
import os
import threading
import time
from pathlib import Path

COLS = ["exp", "dte", "side", "strike", "oi", "vol", "bid", "ask", "last", "mark", "iv", "delta", "gamma", "theta", "vega", "mult", "expAt"]


def _n(x, nd=4):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    if v != v or v in (float("inf"), float("-inf")) or v <= -999:      # Schwab uses -999 for "no value"
        return None
    return round(v, nd)


def _sig(x, n=6):
    """Round to n significant digits (gamma on index options is tiny: decimals would lose it)."""
    v = _n(x, 12)
    if not v:
        return v
    from math import floor, log10
    return round(v, n - 1 - int(floor(log10(abs(v)))))


def compact(chain: dict) -> dict:
    """Schwab chain -> compact record (one row per contract)."""
    rows, exp_at = [], []           # exact expiration times (SPX AM / PM settlement share a date), stored once each
    def at_ix(v):
        if not v:
            return None
        v = str(v)
        if v not in exp_at:
            exp_at.append(v)
        return exp_at.index(v)
    for side, key in (("C", "callExpDateMap"), ("P", "putExpDateMap")):
        for ek, strikes in (chain.get(key) or {}).items():
            exp, _, dte = ek.partition(":")
            for sk, cs in strikes.items():
                for c in cs:
                    if c.get("nonStandard"):
                        continue
                    rows.append([exp, int(float(dte or c.get("daysToExpiration") or 0)), side,
                                 _n(c.get("strikePrice", sk), 3), int(float(c.get("openInterest") or 0)),
                                 int(float(c.get("totalVolume") or 0)), _n(c.get("bid"), 3), _n(c.get("ask"), 3),
                                 _n(c.get("last"), 3), _n(c.get("mark"), 3), _n(c.get("volatility"), 3),
                                 _n(c.get("delta"), 4), _sig(c.get("gamma")), _sig(c.get("theta")), _sig(c.get("vega")),
                                 int(float(c.get("multiplier") or 100)), at_ix(c.get("expirationDate"))])
    und = chain.get("underlying") or {}
    return {"v": 2, "symbol": chain.get("symbol"), "spot": _n(chain.get("underlyingPrice"), 4), "expAt": exp_at,
            "underlying": {k: _n(und.get(k), 4) for k in ("last", "close", "open", "highPrice", "lowPrice", "totalVolume")},
            "cols": COLS, "rows": rows}


def expand(rec: dict) -> dict:
    """Compact record -> a Schwab-format chain that gex.compute() and the rest of the app can read."""
    ix = {c: i for i, c in enumerate(rec["cols"])}
    exp_at = rec.get("expAt") or []
    out = {"symbol": rec.get("symbol"), "underlyingPrice": rec.get("spot"), "underlying": dict(rec.get("underlying") or {}),
           "callExpDateMap": {}, "putExpDateMap": {}}
    for r in rec["rows"]:
        key = "callExpDateMap" if r[ix["side"]] == "C" else "putExpDateMap"
        ek = f"{r[ix['exp']]}:{r[ix['dte']]}"
        k = r[ix["strike"]]
        c = {"strikePrice": k, "openInterest": r[ix["oi"]], "totalVolume": r[ix["vol"]], "bid": r[ix["bid"]], "ask": r[ix["ask"]],
             "last": r[ix["last"]], "mark": r[ix["mark"]], "volatility": r[ix["iv"]], "delta": r[ix["delta"]], "gamma": r[ix["gamma"]],
             "theta": r[ix["theta"]], "vega": r[ix["vega"]], "daysToExpiration": r[ix["dte"]], "multiplier": r[ix["mult"]],
             "putCall": "CALL" if r[ix["side"]] == "C" else "PUT"}
        if "expAt" in ix and r[ix["expAt"]] is not None:
            c["expirationDate"] = exp_at[r[ix["expAt"]]]
        out[key].setdefault(ek, {}).setdefault(str(float(k)), []).append(c)
    return out


class ChainStore:
    def __init__(self, folder: Path):
        self.dir = Path(folder)
        self.lock = threading.Lock()

    @staticmethod
    def _safe(symbol):
        return "".join(ch if ch.isalnum() else "_" for ch in symbol.upper())

    def path(self, symbol, day):
        return self.dir / self._safe(symbol) / f"{day}.json.gz"

    def has(self, symbol, day):
        return self.path(symbol, day).exists()

    def save(self, symbol, day, chain, taken=None):
        rec = compact(chain)
        rec["date"], rec["taken"] = day, int(taken or time.time())
        p = self.path(symbol, day)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(rec, f, separators=(",", ":"))
        tmp.replace(p)
        return p.stat().st_size

    def load(self, symbol, day):
        p = self.path(symbol, day)
        if not p.exists():
            return None
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return json.load(f)

    def days(self, symbol):
        d = self.dir / self._safe(symbol)
        return sorted(x.name[:10] for x in d.glob("*.json.gz")) if d.exists() else []

    def mark(self, symbol, day, exp, side, strike):
        """Snapshot mark (mid) of one contract on a day, or None."""
        rec = self.load(symbol, day)
        if not rec:
            return None
        ix = {c: i for i, c in enumerate(rec["cols"])}
        for r in rec["rows"]:
            if r[ix["exp"]] == exp and r[ix["side"]] == side and abs((r[ix["strike"]] or 0) - strike) < 1e-6:
                b, a = r[ix["bid"]], r[ix["ask"]]
                if b is not None and a is not None and a > 0:
                    return round((b + a) / 2, 4)
                return r[ix["mark"]]
        return None

    def stats(self):
        syms, files, size, last = 0, 0, 0, None
        if self.dir.exists():
            for d in self.dir.iterdir():
                if not d.is_dir():
                    continue
                fs = list(d.glob("*.json.gz"))
                if fs:
                    syms += 1
                    files += len(fs)
                    size += sum(f.stat().st_size for f in fs)
                    m = max(f.name[:10] for f in fs)
                    last = m if last is None or m > last else last
        return {"symbols": syms, "files": files, "bytes": size, "lastDay": last}

    def all_files(self):
        if not self.dir.exists():
            return []
        return [p for p in self.dir.rglob("*.json.gz")]


def run_snapshots(store: ChainStore, symbols, day, fetch, log=print, stop=None):
    """Save today's chain for each symbol not yet saved. fetch(symbol) -> Schwab chain. Returns a summary."""
    done, skipped, failed = 0, 0, {}
    t0 = time.time()
    for s in symbols:
        if stop and stop():
            break
        if store.has(s, day):
            skipped += 1
            continue
        try:
            ch = fetch(s)
            if not ch or not (ch.get("callExpDateMap") or ch.get("putExpDateMap")):
                raise ValueError("empty chain")
            store.save(s, day, ch)
            done += 1
        except Exception as e:  # noqa: BLE001 - one symbol failing must not stop the rest
            failed[s] = f"{type(e).__name__}: {e}"[:120]
    out = {"day": day, "saved": done, "already": skipped, "failed": failed, "seconds": round(time.time() - t0, 1),
           "finished": int(time.time())}
    log(f"[snapshots] {day}: saved {done}, already had {skipped}, failed {len(failed)}")
    return out


def disk_free(path) -> int:
    try:
        import shutil
        return shutil.disk_usage(os.fspath(path)).free
    except OSError:
        return -1
