"""This worker's label and tier, for the menu, the board and the tray.

Setup writes `enrolled.json` (label and tier, never the key), but a PC set up by an older version, or one whose key was
typed in, has no such file. Then the site is asked once (`GET /api/worker/me`, the key as a bearer token, exactly as the
worker does it) and the answer is saved there. A known label is asked about again at most once a day, in case it was
renamed on the site. Every failure is silent and keeps what was known. The key is read, sent and never stored, printed
or logged here.
"""
import json
import os
import threading
import time
import urllib.request
from pathlib import Path

from . import __version__
from .net import open_url

REFRESH_SECONDS = 24 * 3600            # a known label is re-read at most this often
RETRY_SECONDS = 30 * 60                # an unknown label is retried at most this often (background loop)
TIMEOUT = 2.0                          # never hold the menu for longer than this


CONFIG_2, ENROLLED_2 = "worker_config_2.json", "enrolled_2.json"     # the second worker on the same card


def read_key(install, config="worker_config.json"):
    try:
        key = json.loads((Path(install) / config).read_text(encoding="utf-8")).get("worker_key")
    except (OSError, ValueError, AttributeError):
        return ""
    return key if isinstance(key, str) else ""


def cached(install, enrolled="enrolled.json"):
    """What is saved: {"label", "tier", "checked_at", ...} (empty when nothing is)."""
    if not install:
        return {}
    try:
        d = json.loads((Path(install) / enrolled).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def label_of(install):
    return str(cached(install).get("label") or "")


def is_fresh(info, now):
    try:
        age = now - float(info.get("checked_at") or 0)
    except (TypeError, ValueError):
        age = REFRESH_SECONDS
    return bool(info.get("label")) and age < REFRESH_SECONDS


def fetch(base, key, opener=open_url, timeout=TIMEOUT):
    """-> {"label", "tier"} from the site, or None on any failure."""
    req = urllib.request.Request(base.rstrip("/") + "/api/worker/me", method="GET",
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                          "User-Agent": f"speakstone-worker-cli/{__version__}",
                                          "X-Worker-Protocol": "1"})
    try:
        with opener(req, timeout=timeout) as r:
            if getattr(r, "status", 200) != 200:
                return None
            data = json.loads(r.read(100_000).decode("utf-8"))
    except Exception:                                   # unreachable, refused, slow, not JSON: all the same here
        return None
    if isinstance(data, dict) and isinstance(data.get("worker"), dict):
        data = data["worker"]
    if not isinstance(data, dict) or not isinstance(data.get("label"), str) or not data["label"].strip():
        return None
    tier = data.get("tier")
    out = {"label": data["label"].strip()[:80], "tier": tier if isinstance(tier, str) else ""}
    if data.get("purpose") in ("gpu", "text"):          # the site says which kind of key this is (2026-11-25)
        out["purpose"] = data["purpose"]
    if isinstance(data.get("label_public"), bool):      # whether the site shows the name (2026-12-10)
        out["label_public"] = data["label_public"]
    return out


def save(install, info, now, enrolled="enrolled.json"):
    """Merge label and tier into enrolled.json (keeping worker_id and the rest). Never touches the key."""
    d = dict(cached(install, enrolled))
    d.update({"label": info["label"], "tier": info.get("tier") or d.get("tier"), "checked_at": now})
    if info.get("purpose"):
        d["purpose"] = info["purpose"]
    if isinstance(info.get("label_public"), bool):
        d["label_public"] = info["label_public"]
    d.pop("key", None)
    _write(install, enrolled, d)
    return d


def _write(install, name, d):
    path = Path(install) / name
    # one temp name per writer: the service and a menu window both refresh the label, and a shared name let one move
    # the other's half-written file into place
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(d), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def refresh(install, base, opener=open_url, now=None, timeout=TIMEOUT, force=False):
    """Ask the site when the label is unknown or a day old and a key exists. -> the saved info (possibly empty)."""
    now = time.time() if now is None else now
    info = cached(install)
    if not force and is_fresh(info, now):
        return info
    key = read_key(install)
    if not key:
        return info                                     # no key, no request
    got = fetch(base, key, opener, timeout)
    return save(install, got, now) if got else info


def describe(install):
    """The sentence for Settings line 4."""
    info = cached(install)
    label = str(info.get("label") or "")
    if label:
        tier = str(info.get("tier") or "")
        return f"{label} ({tier})" if tier else label
    return "(could not ask the site yet)" if read_key(install) else "(not set up yet - choose Start now)"


# ---- renaming the worker (the owner types a name in Settings)
import re  # noqa: E402
import urllib.error  # noqa: E402

NAME_RE = re.compile(r"^[A-Za-z0-9 _'.\-]{2,32}$")


def check_name(text):
    """-> (name, "") or (None, why). Trimmed; 2-32 characters of letters, digits, space, - _ ' ."""
    name = (text or "").strip()
    if not NAME_RE.match(name):
        return None, "A name is 2 to 32 characters: letters, digits, spaces, - _ ' and . only."
    return name, ""


def _error_text(err):
    try:
        data = json.loads(err.read(10_000).decode("utf-8"))
        msg = data.get("message") if isinstance(data, dict) else None
        return msg.strip()[:200] if isinstance(msg, str) and msg.strip() else ""
    except Exception:
        return ""


TAKEN = "That name is taken. Pick another."


def rename(install, base, name, opener=open_url, timeout=10.0, now=None, config="worker_config.json",
           enrolled="enrolled.json", key=None):
    """POST the new label. -> (True, "Renamed to X") or (False, sentence in plain words). Never includes the key.
    `config` / `enrolled` pick the worker: the defaults are the first one, CONFIG_2 / ENROLLED_2 the second.
    `key`: rename the worker of this key instead (a key being replaced); nothing is saved for it."""
    name, why = check_name(name)
    if not name:
        return False, why
    given = bool(key)
    key = key or read_key(install, config)
    if not key:
        return False, "This PC is not set up yet - choose Start now first."
    req = urllib.request.Request(base.rstrip("/") + "/api/worker/me", method="POST",
                                 data=json.dumps({"label": name}).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {key}", "Accept": "application/json",
                                          "Content-Type": "application/json",
                                          "User-Agent": f"speakstone-worker-cli/{__version__}",
                                          "X-Worker-Protocol": "1"})
    try:
        with opener(req, timeout=timeout) as r:
            status = getattr(r, "status", 200)
            data = json.loads(r.read(100_000).decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (404, 405):
            return False, "The site cannot rename workers yet. Try again after the next site update."
        if e.code == 409:
            return False, TAKEN
        if e.code in (400, 422):
            return False, _error_text(e) or "The site did not accept that name."
        return False, "The site did not accept that name."
    except Exception:
        return False, "Could not reach the site."
    if status != 200:
        return False, "The site did not accept that name."
    if isinstance(data, dict) and isinstance(data.get("worker"), dict):
        data = data["worker"]
    label = data.get("label") if isinstance(data, dict) else None
    if not isinstance(label, str) or not label.strip():
        return False, "The site's answer was not understood."
    tier = data.get("tier")
    if not given:                                   # a name the worker chose is shown on the site from now on
        save(install, {"label": label.strip()[:80], "tier": tier if isinstance(tier, str) else "", "label_public": True},
             time.time() if now is None else now, enrolled)
    return True, f"Renamed to {label.strip()[:80]}"


DEFAULT_LABEL = re.compile(r"^Worker \d+$")      # what the site names a new worker; not worth carrying across


def name_hidden(install):
    """True when the site lists this worker by number, not by name: the Hall of Fame and the network page show only a
    name the worker chose here (a label typed by the owner, or the site's own "Worker N", stays private). The menu then
    suggests choosing one. A site older than 2026-12-10 does not say; then only "Worker N" counts as unchosen. A
    text-upload key gets the hint too: since 2026-12-11 the site credits the WoW text a worker sends under its chosen
    name, and anonymously until then. A rented card is never listed by name, so it gets none."""
    info = cached(install)
    label = str(info.get("label") or "")
    if not label or info.get("tier") == "rented":
        return False
    shown = info.get("label_public")
    if isinstance(shown, bool):
        return not shown
    return bool(DEFAULT_LABEL.match(label))


NAME_HINT = "choose a name to be credited in the Hall of Fame"


def carry_name(install, base, old_label, old_key, renamer=None):
    """A text-upload-only key was just replaced by a GPU key (the site cannot upgrade one), and the new key came with a
    new label. Give it the name the player had chosen. The old key still holds that name on the site, so when it is
    taken the old one is renamed out of the way first ("<name> old"; it is unused and the site retires it after 30
    idle days). -> True when the new key carries the old name. Best effort, never raises."""
    renamer = renamer or rename
    try:
        if not old_label or DEFAULT_LABEL.match(old_label) or label_of(install) == old_label:
            return False
        ok, msg = renamer(install, base, old_label)
        if not ok and msg == TAKEN and old_key:
            freed, _ = renamer(install, base, old_label[:28].rstrip() + " old", key=old_key)
            if freed:
                ok, _ = renamer(install, base, old_label)
        return ok
    except Exception:
        return False


def pair_second(install, base, opener=open_url, timeout=10.0, now=None):
    """Link the second worker on this card to the first on the site (POST /api/worker/pair, site 2026-12-10). The
    network page and the Hall of Fame then show the two as one helper, under the first's name, with both workers'
    lines. Until 1.2.33 the app asked the site to give the second the first's name instead, which the site always
    refused (two live workers may not share a label), so the second stayed "Worker N" and showed as a helper of its own.

    The second's key is the bearer and the first's goes in the body: holding both is the proof they are one PC.
    enrolled_2.json keeps the first's worker id once paired, so this asks again only when the first changes (a new
    key). Best effort: no second key, no connection or a refusal leaves things as they were. -> True when paired."""
    return try_pair(install, base, opener, timeout, now)[0] == "paired"


PAIR_WAITS = (60, 300, 1800, 7200)      # seconds between tries when the site could not be reached


def keep_pairing(install, base, log=None, sleep=time.sleep, attempt=None):
    """Pair at start, and try again when the site could not be reached: a service that starts before the network is up
    asked once, in silence, and its two workers then showed as two helpers until the next restart. A refusal is final
    (the same keys get the same answer). At most five requests per start. `log` gets one line when it does not work
    out. -> the last state (see try_pair)."""
    state, why = "none", ""
    for wait in (*PAIR_WAITS, None):
        state, why = (attempt or try_pair)(install, base)
        if state != "unreachable" or wait is None:
            break
        sleep(wait)
    if log and state in ("refused", "unreachable"):
        log(f"the second worker could not be linked to the first on the website ({why}); it shows as a helper of its own")
    return state


def try_pair(install, base, opener=open_url, timeout=10.0, now=None):
    """One pairing request (see pair_second). -> (state, why): "paired", "none" (nothing to pair), "refused" or
    "unreachable" (worth another try). `why` never holds a key."""
    if not install:
        return "none", ""
    first_key, second_key = read_key(install), read_key(install, CONFIG_2)
    if not first_key or not second_key or first_key == second_key:
        return "none", ""
    first_id = str(cached(install).get("worker_id") or "")
    second = cached(install, ENROLLED_2)
    if first_id and str(second.get("paired_to") or "") == first_id:
        return "paired", ""
    req = urllib.request.Request(base.rstrip("/") + "/api/worker/pair", method="POST",
                                 data=json.dumps({"first_key": first_key}).encode("utf-8"),
                                 headers={"Authorization": f"Bearer {second_key}", "Accept": "application/json",
                                          "Content-Type": "application/json",
                                          "User-Agent": f"speakstone-worker-cli/{__version__}",
                                          "X-Worker-Protocol": "1"})
    try:
        with opener(req, timeout=timeout) as r:
            status = getattr(r, "status", 200)
            if status != 200:
                return _pair_problem(status)
            data = json.loads(r.read(10_000).decode("utf-8"))
    except urllib.error.HTTPError as e:
        return _pair_problem(e.code)
    except Exception as e:
        return "unreachable", type(e).__name__
    paired_to = data.get("paired_to") if isinstance(data, dict) else None
    if not isinstance(paired_to, str) or not paired_to:
        return "refused", "an answer this version does not understand"
    d = dict(second)
    d.update({"paired_to": paired_to[:64], "paired_at": time.time() if now is None else now})
    d.pop("key", None)
    _write(install, ENROLLED_2, d)
    return "paired", ""


def _pair_problem(status):
    return ("unreachable" if status == 429 or status >= 500 else "refused"), f"HTTP {status}"
