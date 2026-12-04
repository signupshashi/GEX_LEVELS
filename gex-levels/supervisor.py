"""Watchdog: runs the dashboard in the background and restarts it if it stops or stops answering.

Started at Windows logon by install-autostart.bat (hidden, no console window). You normally never run this
by hand. To stop the background app: stop-background.bat (it asks the app to shut down cleanly; the watchdog
then exits too instead of restarting it).

- restarts after a crash: 10 s, then 30 s, 1 min, 2 min, 5 min apart if it keeps failing; back to 10 s after
  30 minutes of running fine
- restarts a hung app: no answer to a health check for 3 minutes in a row
- one copy only: if the dashboard is already running on the port, it exits
- writes logs/supervisor.json (starts, restarts and why) for the Health panel
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOGS = HERE / "logs"
STATE = LOGS / "supervisor.json"
STOP = HERE / "stop.request"
BACKOFF = [10, 30, 60, 120, 300]
CHECK_EVERY = 60
HUNG_AFTER = 3          # failed checks in a row
GRACE = 180             # seconds after a start before checks count (Schwab login, first loads)


def ping(port, timeout=20) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def load_state():
    try:
        return json.loads(STATE.read_text())
    except (OSError, ValueError):
        return {"restarts": []}


def save_state(st):
    LOGS.mkdir(exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(STATE)


def tail(path: Path, n=15) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-n:])
    except OSError:
        return ""


def child_cmd(port, extra):
    return [sys.executable, str(HERE / "server.py"), "--background", "--port", str(port), *extra]


def run(port=8050, extra=(), max_restarts=None, check_every=CHECK_EVERY, grace=GRACE, backoff=BACKOFF, sleep=time.sleep):
    LOGS.mkdir(exist_ok=True)
    if ping(port, timeout=3):
        print("dashboard already running on port", port)
        return "already-running"
    STOP.unlink(missing_ok=True)
    st = load_state()
    st.update(supervisorStarted=int(time.time()), supervisorPid=os.getpid(), port=port)
    st["restarts"] = st.get("restarts", [])[-50:]
    save_state(st)
    fails_in_row, restarts = 0, 0
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    while True:
        crash_log = LOGS / "last-start-errors.log"
        with open(crash_log, "w", encoding="utf-8") as err:
            proc = subprocess.Popen(child_cmd(port, extra), cwd=str(HERE), stdout=subprocess.DEVNULL, stderr=err,
                                    creationflags=flags)
        started = time.time()
        st["childStarted"], st["childPid"] = int(started), proc.pid
        save_state(st)
        bad_checks, reason = 0, None
        while True:
            waited = 0.0
            while waited < check_every and proc.poll() is None:   # notice a stop/crash within a second
                step = min(1.0, check_every - waited)
                sleep(step)
                waited += step
            code = proc.poll()
            if code is not None:
                reason = f"stopped (exit code {code})"
                break
            if time.time() - started < grace:
                continue
            if ping(port):
                bad_checks = 0
                if time.time() - started > 1800:
                    fails_in_row = 0
            else:
                bad_checks += 1
                if bad_checks >= HUNG_AFTER:
                    secs = HUNG_AFTER * check_every
                    reason = f"not answering for {secs // 60} minutes" if secs >= 60 else f"not answering for {secs} seconds"
                    proc.kill()
                    try:
                        proc.wait(timeout=30)
                    except Exception:  # noqa: BLE001
                        pass
                    break
        if STOP.exists():
            STOP.unlink(missing_ok=True)
            st["stopped"] = int(time.time())
            save_state(st)
            return "stopped"
        restarts += 1
        wait = backoff[min(fails_in_row, len(backoff) - 1)]
        fails_in_row += 1
        st["restarts"].append({"time": int(time.time()), "reason": reason, "ranFor": int(time.time() - started),
                               "nextIn": wait, "errors": tail(crash_log)[-1500:]})
        st["restarts"] = st["restarts"][-50:]
        save_state(st)
        if max_restarts is not None and restarts >= max_restarts:
            return "max-restarts"
        sleep(wait)


def parse_args(args):
    """supervisor.py [--port N] [--phone]  ->  (port, extra arguments for the dashboard)"""
    port = int(args[args.index("--port") + 1]) if "--port" in args else 8050
    return port, [a for a in args if a == "--phone"]      # phone access in the background too


if __name__ == "__main__":
    port, extra = parse_args(sys.argv[1:])
    run(port, extra=extra)
