"""What the site has confirmed, as fingerprints, each with the day it was last seen on this PC. Shared by the WoW-text
send (wowtext_sent.json) and the cached-lines send (dbcache_sent.json).

Until 1.2.38 these files were plain lists that only ever grew: a line the add-on had cleared, or a cache row the game
had replaced, kept its fingerprint for ever. Now a run marks every fingerprint it meets on the PC as seen today, and
one not seen for KEEP_DAYS is dropped when a run that read everything cleanly saves the file. A dropped line that comes
back is only sent again; the site already knows it and counts it as known.

The file keeps its "sent" key, now an object {fingerprint: day}. A version before this one reads `set(d["sent"])`,
which gives the same fingerprints from an object as from a list, so going back a version loses nothing.
"""
import json
import os
import threading
import time
from pathlib import Path

KEEP_DAYS = 180


def day_of(now=None):
    """Days since 1970 (UTC): the unit a fingerprint's last sighting is kept in."""
    return int((time.time() if now is None else now) // 86400)


class SentSet:
    """A set of fingerprints. A membership test is how a run asks "was this sent?" about something it has just read on
    the PC, so a fingerprint that is found is also marked seen today. Works anywhere a plain set of fingerprints did."""

    def __init__(self, days=None, now=None):
        self.today = day_of(now)
        self.days = dict(days or {})
        self.changed = False                 # something to write: a new fingerprint or a first sighting today

    def __contains__(self, fp):
        d = self.days.get(fp)
        if d is None:
            return False
        if d != self.today:
            self.days[fp] = self.today
            self.changed = True
        return True

    def add(self, fp):
        self.days[fp] = self.today
        self.changed = True

    def update(self, fps):
        for fp in fps:
            self.add(fp)

    def __iter__(self):
        return iter(self.days)

    def __len__(self):
        return len(self.days)

    def prune(self, keep_days=KEEP_DAYS):
        """Drop fingerprints not seen for keep_days. -> how many."""
        cutoff = self.today - keep_days
        old = [fp for fp, d in self.days.items() if d < cutoff]
        for fp in old:
            del self.days[fp]
        if old:
            self.changed = True
        return len(old)


def load(path, now=None):
    """-> SentSet from the file (empty when missing or unreadable). A list from an older version counts as seen today."""
    s = SentSet(now=now)
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return s
    sent = d.get("sent") if isinstance(d, dict) else None
    if isinstance(sent, dict):
        s.days = {fp: (v if isinstance(v, int) and not isinstance(v, bool) else s.today)
                  for fp, v in sent.items() if isinstance(fp, str)}
    elif isinstance(sent, list):
        s.days = {fp: s.today for fp in sent if isinstance(fp, str)}
    return s


def save(path, sent, last=None, prune=False):
    """Write the fingerprints (a SentSet, or any set of them) and the time of this run. `prune` only after a run that
    read everything it found: a file that failed to read has not marked its lines seen."""
    if not isinstance(sent, SentSet):
        plain, sent = sent, SentSet()
        sent.update(plain)
    if prune:
        sent.prune()
    p = Path(path)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps({"sent": sent.days, "last_run": last or time.time()}, separators=(",", ":")),
                   encoding="utf-8")
    os.replace(tmp, p)
    sent.changed = False
