"""One Schwab login, shared safely by every part of the dashboard.

The dashboard talks to Schwab from many threads at once (page refreshes, scanner, snapshots,
opportunities, positions, live stream). schwab-py renews the 30-minute access token inside whichever
request notices it has run out, without any locking, so several threads could renew at the same moment
with the same refresh token. Schwab can treat that as reuse and cancel the login, which shows up as
"Schwab login expired" long before the 7 days are up.

This module makes renewal one-at-a-time:
- inside this program: a lock, and a re-check after waiting (another thread may have just renewed);
- across programs that share schwab_token.json (a second copy of the dashboard): a lock file, and if the
  file already holds a newer token, that token is taken over instead of renewing again;
- the token file is written in one step (temp file + rename), so nobody ever reads half a file.
It also fixes a schwab-py gap: a client made by the login page (client_from_login_flow, which easy_client
also uses when the saved login is too old) has no token address, so after 30 minutes it can't renew and
every request fails with "token_invalid" without even asking Schwab. Every client gets the address here.

It also answers "does the login still work?" with one real request, so one rejected call doesn't open
the Schwab login page when the login is fine.
"""
from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path

TOKEN_ENDPOINT = "https://api.schwabapi.com/v1/oauth/token"
LOCK = threading.RLock()
STATS = {"refreshes": 0, "failedRenewals": 0, "adopted": 0, "lastRefresh": None, "lastAdopt": None, "lastCheck": None,
         "lastCheckOk": None, "lastCheckMsg": ""}


@contextmanager
def file_lock(token_path, timeout=30.0):
    """Exclusive lock shared by every program using this token file. Never blocks forever: after
    `timeout` seconds it goes ahead without the lock (a stuck program must not freeze the dashboard)."""
    lp = str(token_path) + ".lock"
    f = None
    got = False
    try:
        f = open(lp, "a+")
        t0 = time.time()
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = True
                break
            except OSError:
                if time.time() - t0 > timeout:
                    break
                time.sleep(0.05)
    except OSError:
        pass
    try:
        yield got
    finally:
        if f is not None:
            if got:
                try:
                    if os.name == "nt":
                        import msvcrt
                        f.seek(0)
                        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            f.close()


def atomic_writer(token_path):
    """Token file writer: write a temp file, then rename it over the old one."""
    path = str(token_path)

    def write(token, *args, **kwargs):
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w") as f:
            json.dump(token, f)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        for _ in range(40):            # Windows: a reader may hold the file for a moment
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                time.sleep(0.05)
        with open(path, "w") as f:     # last resort: plain write
            json.dump(token, f)
        try:
            os.remove(tmp)
        except OSError:
            pass
    return write


def _read_file(token_path):
    try:
        d = json.loads(Path(token_path).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(d, dict) or not isinstance(d.get("token"), dict) or not d["token"].get("access_token"):
        return None
    return d


def adopt_from_file(client, token_path) -> bool:
    """If the token file holds a newer token than this client (another copy of the dashboard renewed it,
    or a new login wrote it), take it over. Newer = later access-token expiry."""
    d = _read_file(token_path)
    if d is None:
        return False
    s = client.session
    cur = s.token or {}
    ft = d["token"]
    if float(ft.get("expires_at") or 0) <= float(cur.get("expires_at") or 0):
        return False
    s.token = ft
    md = getattr(client, "token_metadata", None)
    if md is not None:
        md.token = ft
        if d.get("creation_timestamp"):
            md.creation_timestamp = d["creation_timestamp"]
    STATS["adopted"] += 1
    STATS["lastAdopt"] = time.time()
    return True


def _expired(s) -> bool:
    t = s.token
    return bool(t) and bool(t.is_expired(leeway=getattr(s, "leeway", 60)))


def harden(client, token_path):
    """Make one schwab-py client renew its token one-at-a-time and write its token file atomically.
    Safe to call twice; does nothing for clients without an OAuth session (tests, demo)."""
    s = getattr(client, "session", None)
    if client is None or s is None or getattr(client, "_gex_guarded", False) or not hasattr(s, "ensure_active_token"):
        return client
    md = getattr(client, "token_metadata", None)
    if md is not None and hasattr(md, "unwrapped_token_write_func"):
        md.unwrapped_token_write_func = atomic_writer(token_path)
    meta = getattr(s, "metadata", None)
    if isinstance(meta, dict) and not meta.get("token_endpoint"):
        try:
            from schwab.auth import TOKEN_ENDPOINT as ep
        except ImportError:
            ep = TOKEN_ENDPOINT
        meta["token_endpoint"] = ep        # login-page clients come without it and can't renew
    plain = type(s).ensure_active_token

    def ensure_active_token(token=None):
        if not _expired(s):
            return True
        with LOCK, file_lock(token_path):
            if not _expired(s):                 # another thread renewed it while we waited
                return True
            if adopt_from_file(client, token_path) and not _expired(s):
                return True                     # another program renewed it: use that one
            ok = plain(s, s.token)              # always the current token, never the stale argument
            if ok and not _expired(s):
                STATS["refreshes"] += 1
                STATS["lastRefresh"] = time.time()
            else:
                STATS["failedRenewals"] += 1
            return ok

    s.ensure_active_token = ensure_active_token
    client._gex_guarded = True
    return client


def transplant(client, new):
    """Put a freshly logged-in token into the existing client, so every part of the dashboard that holds
    the client keeps working and nobody keeps renewing with the old, cancelled login."""
    with LOCK:
        client.session.token = dict(new.session.token)
        meta = getattr(client.session, "metadata", None)
        if isinstance(meta, dict) and not meta.get("token_endpoint"):
            meta["token_endpoint"] = TOKEN_ENDPOINT
        md, nmd = getattr(client, "token_metadata", None), getattr(new, "token_metadata", None)
        if md is not None and nmd is not None:
            md.token = nmd.token
            md.creation_timestamp = nmd.creation_timestamp
    return client


def login_works(client, token_path, is_token_error):
    """One real request to tell a dead login from a one-off rejection.
    True = works, False = Schwab says the login is no longer valid, None = can't tell (network etc.)."""
    if client is None:
        return False
    with LOCK:
        if getattr(client, "session", None) is not None:
            adopt_from_file(client, token_path)
    STATS["lastCheck"] = time.time()
    try:
        r = client.get_quotes(["SPY"])
        code = getattr(r, "status_code", 0)
        if code == 200:
            res, msg = True, "login works"
        elif code == 401:
            res, msg = False, "Schwab answered 401 (not authorized)"
        else:
            res, msg = None, f"Schwab answered {code}"
    except Exception as e:  # noqa: BLE001
        text = f"{type(e).__name__}: {e}"
        res, msg = (False if is_token_error(text) else None), text[:160]
    STATS["lastCheckOk"], STATS["lastCheckMsg"] = res, msg
    return res
