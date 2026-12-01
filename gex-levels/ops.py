"""Keeping the app running and its data safe: log files, keep-awake during market hours, nightly backups.

Logs    logs/app-YYYY-MM-DD.log, everything the app prints, time-stamped; 30 days kept.
Awake   on Windows, asks the system not to sleep during US market hours on trading days (the screen may
        still turn off). It does not stop you from putting the PC to sleep yourself or closing a laptop lid.
Backup  every evening after the snapshots: a zip of the app's records (journal, history, signals, settings)
        into <backup folder>/daily/, 30 kept; option-chain snapshots are copied file by file (they never
        change) into <backup folder>/chains/. config.json and the Schwab login token are NOT backed up
        (they hold your keys).
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import threading
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

LOG_KEEP_DAYS = 30
BACKUP_KEEP = 30
SKIP_IN_BACKUP = {"daily", "chains", "fundamentals.json", "opps_latest.json"}


# ---------------------------------------------------------------- logs
class _Tee(io.TextIOBase):
    """Copies everything written to stdout / stderr into today's log file, with a time stamp per line."""

    def __init__(self, folder: Path, orig, tag=""):
        self.folder, self.orig, self.tag = folder, orig, tag
        self.lock = threading.Lock()
        self.buf = ""
        self.errors_24h: list[float] = []

    def writable(self):
        return True

    def write(self, s):
        if self.orig is not None:
            try:
                self.orig.write(s)
            except Exception:  # noqa: BLE001 - a closed console must not break the app
                pass
        with self.lock:
            self.buf += s
            while "\n" in self.buf:
                line, self.buf = self.buf.split("\n", 1)
                if line.strip():
                    self._emit(line)
        return len(s)

    def _emit(self, line):
        now = datetime.now()
        low = line.lower()
        if "traceback" in low or "error" in low or "failed" in low:
            self.errors_24h.append(time.time())
            self.errors_24h = [t for t in self.errors_24h if time.time() - t < 86400]
        try:
            self.folder.mkdir(exist_ok=True)
            with open(self.folder / f"app-{now:%Y-%m-%d}.log", "a", encoding="utf-8") as f:
                f.write(f"{now:%H:%M:%S} {self.tag}{line}\n")
        except OSError:
            pass

    def flush(self):
        if self.orig is not None:
            try:
                self.orig.flush()
            except Exception:  # noqa: BLE001
                pass


_tees: list[_Tee] = []


def setup_logs(folder: Path):
    """Send stdout and stderr to the console (if any) and to the log folder. Old logs are pruned."""
    folder.mkdir(exist_ok=True)
    out, err = _Tee(folder, sys.stdout), _Tee(folder, sys.stderr, "ERR ")
    sys.stdout, sys.stderr = out, err
    _tees[:] = [out, err]
    prune_logs(folder)


def prune_logs(folder: Path, keep_days=LOG_KEEP_DAYS, today=None):
    today = today or datetime.now().date()
    for p in folder.glob("app-*.log"):
        try:
            d = datetime.strptime(p.stem[4:], "%Y-%m-%d").date()
        except ValueError:
            continue
        if (today - d).days >= keep_days:
            try:
                p.unlink()
            except OSError:
                pass


def recent_errors() -> int:
    return sum(len([t for t in x.errors_24h if time.time() - t < 86400]) for x in _tees)


# ---------------------------------------------------------------- keep awake (Windows only)
ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001


class KeepAwake:
    """Call set(True/False) from ONE long-lived thread: Windows ties the request to the calling thread."""

    def __init__(self):
        self.on = False
        self.supported = os.name == "nt"

    def set(self, want: bool) -> bool:
        if not self.supported or want == self.on:
            return self.on
        try:
            import ctypes
            flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if want else 0)
            ok = ctypes.windll.kernel32.SetThreadExecutionState(flags)
            if ok:
                self.on = want
        except Exception:  # noqa: BLE001
            self.supported = False
        return self.on


# ---------------------------------------------------------------- backups
def backup_dir(cfg: dict, here: Path) -> Path:
    p = (cfg or {}).get("backup_dir")
    return Path(os.path.expandvars(os.path.expanduser(p))) if p else here / "backups"


def run_backup(here: Path, hist: Path, dest: Path, keep=BACKUP_KEEP, today=None, extra_files=()):
    """Zip the app's records, mirror new chain snapshots, prune old zips. Returns a status dict."""
    t0 = time.time()
    today = today or datetime.now().strftime("%Y-%m-%d")
    out = {"time": int(t0), "dest": str(dest), "ok": False}
    try:
        daily = dest / "daily"
        daily.mkdir(parents=True, exist_ok=True)
        zpath = daily / f"gex-backup-{today}.zip"
        tmp = zpath.with_suffix(".tmp")
        n = 0
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            if hist.exists():
                for p in hist.rglob("*"):
                    rel = p.relative_to(hist)
                    if not p.is_file() or rel.parts[0] in SKIP_IN_BACKUP or p.suffix == ".tmp":
                        continue
                    z.write(p, Path("history") / rel)
                    n += 1
            for name in extra_files:
                p = here / name
                if p.is_file():
                    z.write(p, name)
                    n += 1
        tmp.replace(zpath)
        # verify the zip reads back
        with zipfile.ZipFile(zpath) as z:
            bad = z.testzip()
        if bad:
            raise OSError(f"backup zip is damaged ({bad})")
        zips = sorted(daily.glob("gex-backup-*.zip"))
        for old in zips[:-keep]:
            old.unlink()
        # chain snapshots: copy what isn't there yet
        copied = 0
        src = hist / "chains"
        if src.exists():
            for p in src.rglob("*.json.gz"):
                tgt = dest / "chains" / p.relative_to(src)
                if not tgt.exists() or tgt.stat().st_size != p.stat().st_size:
                    tgt.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, tgt)
                    copied += 1
        out.update(ok=True, files=n, zip=str(zpath), zipBytes=zpath.stat().st_size, chainsCopied=copied,
                   kept=min(len(zips), keep), seconds=round(time.time() - t0, 1))
    except Exception as e:  # noqa: BLE001
        out["error"] = f"{type(e).__name__}: {e}"[:200]
    return out


def folder_bytes(p: Path) -> int:
    total = 0
    if p.exists():
        for f in p.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                pass
    return total


def read_json(p: Path, default=None):
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        return default


def write_json(p: Path, data):
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(data))
        tmp.replace(p)
    except OSError:
        pass


def last_trading_day(sessions: list[str], today: str, over_today: bool):
    """The most recent completed session date."""
    done = [d for d in sessions if d < today or (d == today and over_today)]
    return done[-1] if done else None


__all__ = ["setup_logs", "KeepAwake", "run_backup", "backup_dir", "recent_errors", "prune_logs", "folder_bytes",
           "read_json", "write_json", "last_trading_day", "timedelta"]
