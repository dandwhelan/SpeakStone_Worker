"""CLI settings (the worker key is NOT here: it lives in the worker's own config, written by `net_worker.py init`)."""
import copy
import json
import os
import re
import threading
import time
from pathlib import Path

from .paths import data_dir

DEFAULTS = {
    "idle_minutes": 10,
    "pause_from": "",           # "HH:MM"; with pause_to, the worker never runs in that window
    "pause_to": "",
    "block_fullscreen": True,
    "block_on_battery": True,
    "workers": 1,               # workers on this card: 1, or 2 on a 16 GB+ card with room
    "workers_chosen_at": 0,     # internal: when the person last set the number of workers (oomguard.py)
    "workers_dropped_at": 0,    # internal: when the app went from two to one by itself; 0 = it did not
    "paused_until": 0,          # epoch seconds: a timed pause from the tray, kept so it survives a restart; 0 = none
    "start_on_open": True,      # opening the app starts making lines at once (the menu is one key away)
    "auto_update": True,        # fetch and install a newer release by itself; off = only say one is available
    "send_wow_text": True,      # the service sends the add-on's captured quest/gossip/book text from WoW (wowtext.py)
    "update_addons": True,      # keep the SpeakStone add-ons already installed in WoW up to date (addons.py)
    "detect_missing_addons": True,  # alert when a supported WoW folder is missing SpeakStone or voice packs
    "detect_new_addons": True,      # alert when a newly published SpeakStone add-on or voice pack appears
    "auto_install_new_addons": False,  # opt-in: install newly published add-ons automatically into games with SpeakStone
    "ignored_addons": {},           # {game folder name: [add-on name, ...]} ignored from missing/new alerts
    "wow_folder": "",           # WoW install folder, when it is not in a usual place; blank = look for it
    "wow_text_on_v2": False,    # internal: the one-time switch-on of send_wow_text (owner 2026-11-24) has been done
    "make_lines": True,         # lend the graphics card: make voice lines from the shared queue when the PC is idle
    "first_run_done": False,    # the first-start feature menu (firstrun.py) has been answered
    "two_workers_wanted": False,  # chosen in the first-start menu before setup: add the second worker once setup ends
    "first_run_v1": False,      # internal: PCs set up before the first-start menu existed are never shown it
}
# Settings whose default changed after release. A cli.json written by an older version holds the old default for every
# key (save() writes them all), so a new default alone would never reach an existing PC. Each entry switches the key
# to its new value once, then sets the marker so a player who turns it off again afterwards stays off.
#   marker key -> (setting, new value)
MIGRATIONS = {
    "wow_text_on_v2": ("send_wow_text", True),   # owner 2026-11-24: send captured WoW text automatically by default
    "first_run_v1": ("first_run_done", True),    # 1.2.26: an existing PC already chose; only a new install sees the menu
}
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class Settings:
    def __init__(self, path=None):
        self.path = Path(path) if path else data_dir() / "cli.json"
        self.data = copy.deepcopy(DEFAULTS)
        d = None
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(d, dict):
                self.data.update({k: d[k] for k in DEFAULTS if k in d})
        except (OSError, ValueError):
            pass
        self._migrate(isinstance(d, dict))

    def _migrate(self, had_file):
        """Apply MIGRATIONS once. A fresh install (no file yet) already has the new defaults: only the markers are set,
        in memory, and reach the file with the first save."""
        todo = [m for m in MIGRATIONS if not self.data.get(m)]
        if not todo:
            return
        for marker in todo:
            key, value = MIGRATIONS[marker]
            if had_file:
                self.data[key] = value
            self.data[marker] = True
        if had_file:
            try:
                self.save()
            except OSError:
                pass                                 # read-only folder: it is tried again on the next start

    def reload(self):
        """Read the file again, so a change made in another window (the menu, the tray) is seen by a running process."""
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(d, dict):
            self.data.update({k: d[k] for k in DEFAULTS if k in d})

    def save(self):
        """The background loop, its tray thread and a menu window can all save at once. Each writer gets its own temp
        name (one shared `cli.tmp` let one writer move the other's file away), and on Windows the swap is tried again
        for a moment while another process has the file open to read it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.stem}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        for attempt in range(10):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                if attempt == 9:
                    tmp.unlink(missing_ok=True)
                    raise
                time.sleep(0.05)
            except OSError:
                tmp.unlink(missing_ok=True)
                raise

    def __getitem__(self, k):
        return self.data[k]

    def __setitem__(self, k, v):
        # Re-read first: this copy may be older than the file. The window and the tray each keep their own copy, and
        # writing a stale one back undid a change the other had made a moment earlier. Only this key changes.
        self.reload()
        self.data[k] = v
        self.save()


def parse_hhmm(s):
    m = _HHMM.match((s or "").strip())
    return int(m.group(1)) * 60 + int(m.group(2)) if m else None


def in_pause_window(now_minutes, pause_from, pause_to):
    """True when `now_minutes` (minutes since midnight) is inside the daily pause window. Handles overnight."""
    a, b = parse_hhmm(pause_from), parse_hhmm(pause_to)
    if a is None or b is None or a == b:
        return False
    return (a <= now_minutes < b) if a < b else (now_minutes >= a or now_minutes < b)
