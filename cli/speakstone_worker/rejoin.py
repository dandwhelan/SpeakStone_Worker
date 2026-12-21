"""A worker whose key the website no longer accepts.

The site revokes a public worker after 30 days with no contact (`gen_worker_expire_public(30)`, daily maintenance,
reason "inactive for 30 days"). Its key is refused from then on with a plain 401, the same answer as an unknown key:
the site never says why. Until 1.2.45 the worker then ended with exit 3 ("key refused") and the board showed only
"Stopped." with no reason, for ever (found 2026-12-21: a helper who had made 6,856 lines came back after six weeks to a
board that said "Stopped." and a GPU that did nothing).

What happens now:
- When the key is refused and this PC's worker last held a working key 28 days ago or more (or the app has no record,
  an install from before this file existed), it is the idle revoke. The app joins the queue again with a new key, the
  same way setup does, and starts again by itself. The old key file is kept beside it as worker_config.refused.json.
- When the key worked less than 28 days ago it cannot be the idle revoke: someone turned this worker off on purpose.
  Nothing is done by itself; the board and the tray say so, and [J] on the board joins again when the person chooses.

"Held a working key" is recorded by the app, not the site: `key_ok.json` gets the time whenever a worker has run for
two minutes (a refused key ends the worker within seconds of its first request), at most once an hour.
The key is read and sent, never stored elsewhere, printed or logged.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__, identity
from .net import open_url

KEY_REFUSED = 3                         # net_worker.py's exit code for a 401 (and for a text-upload-only key)
IDLE_DAYS = 28                          # the site revokes at 30; two days for clocks and a daily maintenance run
RUNNING_PROOF_SECONDS = 120             # a worker this old was not refused at its first request
RECORD_EVERY = 3600
RETRY_SECONDS = 30 * 60                 # a re-join that failed (site down) is tried again after this
KEY_OK_FILE = "key_ok.json"
REFUSED_SUFFIX = ".refused.json"

REFUSED_SENTENCE = ("Stopped: the website no longer accepts this worker's key (it was turned off on the site). "
                    "Press [J] to join again with a new key.")
REFUSED_TRAY = "Stopped: the website no longer accepts this worker's key. Open the app and press [J] to join again."
REJOINING_SENTENCE = "This worker's key had expired after a long break. Joining the queue again with a new key..."


def key_status(base, key, opener=open_url, timeout=5.0):
    """HTTP status of GET /api/worker/me with this key (200 accepted, 401 refused), or None when the site could not be
    reached. Only a real 401 counts as refused: a network fault must never cost a worker its key."""
    req = urllib.request.Request(base.rstrip("/") + "/api/worker/me", method="GET",
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                          "User-Agent": f"speakstone-worker-cli/{__version__}",
                                          "X-Worker-Protocol": "1"})
    try:
        with opener(req, timeout=timeout) as r:
            return int(getattr(r, "status", 200) or 200)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:
        return None


# ---- when this PC last held a working key

def last_ok(install):
    """Epoch seconds of the last record, or None (never recorded: an install from before 1.2.45)."""
    try:
        at = json.loads((Path(install) / KEY_OK_FILE).read_text(encoding="utf-8")).get("at")
        return float(at) if at is not None else None
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def record_ok(install, now=None):
    now = time.time() if now is None else now
    path = Path(install) / KEY_OK_FILE
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps({"at": now}), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def note_running(install, runner, memo, now=None):
    """Call every tick. A worker running for RUNNING_PROOF_SECONDS holds a working key: record it (hourly at most).
    `memo` is a dict the caller keeps; it remembers when each worker was first seen running."""
    now = time.time() if now is None else now
    seen = memo.setdefault("since", {})
    proven = False
    for r in list(getattr(runner, "runners", None) or [runner]):
        i = getattr(r, "index", 1)
        if not getattr(r, "running", False):
            seen.pop(i, None)
            continue
        first = seen.setdefault(i, now)
        if now - first >= RUNNING_PROOF_SECONDS:
            proven = True
    last = memo.get("recorded")
    if proven and (last is None or now - last >= RECORD_EVERY):
        record_ok(install, now)
        memo["recorded"] = now
        return True
    return False


def idle_retired(install, now=None):
    """True when the refusal can only be the site's idle revoke (or the app has no record to say otherwise)."""
    now = time.time() if now is None else now
    at = last_ok(install)
    return at is None or now - at >= IDLE_DAYS * 86400


# ---- deciding and re-joining

def _key_of(install, r):
    return identity.read_key(install, Path(getattr(r, "config_path", "worker_config.json")).name)


def refused_members(install, runner, base, prober=key_status, text_key=None):
    """Workers that ended with exit 3 and whose key the site really refuses now (asked once more with GET /me).
    A text-upload-only first key (exit 3 for "this key can only upload text") is not ours to replace."""
    out = []
    for r in list(getattr(runner, "runners", None) or [runner]):
        if getattr(r, "running", False) or getattr(r, "exit_code", None) != KEY_REFUSED:
            continue
        if getattr(r, "index", 1) == 1 and text_key is not None and text_key(install):
            continue
        key = _key_of(install, r)
        if key and prober(base, key) == 401:
            out.append(r)
    return out


def set_aside(r):
    """Move the refused key's config out of the way (kept, never deleted) so setup's enrolment writes a new one."""
    cfg = Path(r.config_path)
    if not cfg.exists():
        return
    dest = cfg.with_name(cfg.stem + REFUSED_SUFFIX)
    try:
        os.replace(cfg, dest)
    except OSError:
        cfg.unlink(missing_ok=True)


class Rejoiner:
    """Runs the check and the re-join off the caller's thread (both talk to the site; enrolment starts a process), so
    the board keeps drawing and the service keeps ticking. One attempt at a time; a failed one waits RETRY_SECONDS.

    `enroll_first(install)` / `enroll_second(install)` join the queue again and write the worker's config, as setup
    does. `log(text)` takes one line. state: None, "checking", "rejoining", "refused" (needs the person),
    "rejoined" (start the workers again) or "failed"."""

    def __init__(self, install, base, enroll_first, enroll_second, prober=key_status, text_key=None,
                 log=None, clock=time.time, spawn=None):
        self.install, self.base = install, base
        self.enroll_first, self.enroll_second = enroll_first, enroll_second
        self.prober, self.text_key = prober, text_key
        self.log = log or (lambda text: None)
        self.clock = clock
        self.spawn = spawn or (lambda fn: threading.Thread(target=fn, daemon=True).start())
        self.state = None
        self.label = ""
        self.error = ""
        self.next_try = 0.0
        self._lock = threading.Lock()
        self._busy = False

    def step(self, runner, force=False):
        """Call each tick while the worker is stopped. `force`: the person pressed [J] (re-join even when the key
        worked recently). Returns the state."""
        with self._lock:
            if self._busy or (not force and self.clock() < self.next_try):
                return self.state
            if not force and self.state == "refused":
                return self.state                      # waits for the person
            if not any(not getattr(r, "running", False) and getattr(r, "exit_code", None) == KEY_REFUSED
                       for r in list(getattr(runner, "runners", None) or [runner])):
                return self.state
            self._busy = True
            self.state = "rejoining" if force else "checking"
        self.spawn(lambda: self._run(runner, force))
        return self.state

    def _run(self, runner, force):
        try:
            refused = refused_members(self.install, runner, self.base, self.prober, self.text_key)
            if not refused:
                state = None                           # not a refusal after all (site unreachable, or it works again)
            elif not force and not idle_retired(self.install, self.clock()):
                state = "refused"
                self.log("the website refused this worker's key although it worked recently: waiting for the person")
            else:
                with self._lock:
                    self.state = "rejoining"
                for r in sorted(refused, key=lambda r: getattr(r, "index", 1)):
                    set_aside(r)
                    label = (self.enroll_first if getattr(r, "index", 1) == 1 else self.enroll_second)(self.install)
                    if getattr(r, "index", 1) == 1:
                        self.label = str(label or identity.label_of(self.install) or "")
                record_ok(self.install, self.clock())   # a fresh key: the idle clock starts again
                self.log(f"the website had turned off this worker's key; joined again as {self.label or 'a new worker'}")
                state = "rejoined"
        except Exception as e:                         # site down, enrolment refused: try again later
            self.error = f"{type(e).__name__}: {str(e)[:160]}"
            self.log(f"joining the queue again failed: {self.error}")
            state = "failed"
        with self._lock:
            self.state = state
            self.next_try = self.clock() + (0 if state == "rejoined" else RETRY_SECONDS)
            self._busy = False

    def take_rejoined(self):
        """True once after a re-join: the caller restarts the workers (and forgets their old exit)."""
        with self._lock:
            if self.state == "rejoined":
                self.state = None
                return True
            return False

    def sentence(self):
        """For the board's "Now making" line, or None."""
        if self.state == "rejoining":
            return REJOINING_SENTENCE
        if self.state == "refused":
            return REFUSED_SENTENCE
        if self.state == "failed":
            return ("Stopped: the website no longer accepts this worker's key, and joining again failed "
                    f"({self.error or 'no answer'}). It tries again in 30 minutes, or press [J].")
        return None
