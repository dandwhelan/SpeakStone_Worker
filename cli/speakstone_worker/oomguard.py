"""Two workers on one card that keeps running out of memory: go back to one, by itself.

The worker logs an `oom` event when the card was too full for a job (net_worker.py, 1.2.46). One is bad luck: a long
line, a game that was just opened. Several different jobs in a few hours mean the card has no room for two, and the
helper would go on making lines only to throw them away (2026-12-19: a 16 GB card failed half its jobs that way).
The second worker finishes the job in hand and leaves; the first is never touched. Choosing two again in Settings is
respected: only what happens after that counts."""
import time
from pathlib import Path

from . import stats

OOM_JOBS = 3                    # different jobs that ran out of memory ...
WINDOW_SECONDS = 6 * 3600       # ... within this long
CHECK_SECONDS = 60
NOTE_SECONDS = 24 * 3600        # how long the board says why there is one worker now
NOTE = "The graphics card kept running out of memory with two workers, so this PC now runs one."
HINT = "Settings [5] turns the second one back on."


def _get(st, key):
    try:
        return float(st[key] or 0)
    except (KeyError, TypeError, ValueError):
        return 0.0


def oom_jobs(install, since):
    """(ids of the jobs that ran out of memory since then on either worker, whether the second worker did anything)."""
    jobs, second = set(), False
    for work in ("work", "work_2"):
        events = stats.read_events(Path(install) / work / "logs", since=since)
        second = second or (work == "work_2" and bool(events))
        jobs.update(kv.get("job", "-") for _, ev, kv in events
                    if ev == "oom" or (ev == "fail" and kv.get("reason") == "gpu_oom"))
    return jobs, second


def chosen(st, count, now=None):
    """The person set the number of workers: count from here, and drop the old explanation."""
    st["workers_chosen_at"] = now or time.time()
    st["workers_dropped_at"] = 0
    st["workers"] = count


def note(st, now=None):
    """The sentence for the board while it is news, else None."""
    at = _get(st, "workers_dropped_at")
    return f"{NOTE} {HINT}" if at and 0 <= (now or time.time()) - at < NOTE_SECONDS else None


class Guard:
    """Asked on every tick by the program that runs the workers; looks at the logs once a minute."""

    def __init__(self, install, clock=time.time):
        self.install, self.clock, self.next = install, clock, 0.0

    def step(self, runner, st):
        """-> True when it has just gone from two workers to one."""
        now = self.clock()
        if now < self.next or getattr(runner, "count", 1) != 2 or not runner.running:
            return False
        self.next = now + CHECK_SECONDS
        jobs, second = oom_jobs(self.install, max(now - WINDOW_SECONDS, _get(st, "workers_chosen_at")))
        if not second or len(jobs) < OOM_JOBS:
            return False
        st["workers_dropped_at"] = now
        st["workers"] = 1
        runner.set_count(1)
        return True
