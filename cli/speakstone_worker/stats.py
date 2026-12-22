"""Board data: the worker's own log, one nvidia-smi reading, and the public queue figures.
Also what the live board shows: words, audio minutes, history and events."""
import calendar
import json
import math
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request  # noqa: F401  (kept: tests patch it)
from pathlib import Path

from .net import open_url

MAKING_EVENTS = {"claim", "resume", "run_start"}
DONE_EVENTS = {"complete", "fail", "idle", "stop", "lease_lost"}
_KV = re.compile(r'(\w+)=("(?:[^"\\]|\\.)*"|\S+)')
BUCKET_SECONDS = 600
BUCKETS = 12                                        # 2 hours of 10-minute buckets


def _epoch(stamp):
    """'2026-11-11T10:00:00' (UTC) -> epoch seconds. About 10x quicker than strptime, which the board paid per log line."""
    if len(stamp) != 19 or stamp[4] != "-" or stamp[7] != "-" or stamp[10] != "T" or stamp[13] != ":" or stamp[16] != ":":
        raise ValueError(stamp)
    return float(calendar.timegm((int(stamp[0:4]), int(stamp[5:7]), int(stamp[8:10]),
                                  int(stamp[11:13]), int(stamp[14:16]), int(stamp[17:19]), 0, 0, 0)))


def parse_line(line):
    """'2026-11-11T10:00:00Z claim job=ab attempt=1 lines=12' -> (epoch, event, {kv}) or None."""
    parts = line.strip().split(" ", 2)
    if len(parts) < 2:
        return None
    try:
        ts = _epoch(parts[0].rstrip("Z")[:19])
    except ValueError:
        return None
    kv = {}
    for k, v in _KV.findall(parts[2] if len(parts) > 2 else ""):
        if v.startswith('"'):
            try:
                v = json.loads(v)
            except ValueError:
                pass
        kv[k] = v
    return ts, parts[1], kv


def _int(v, d=0):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return d


def _flt(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


_PARSED = {}            # log file path -> [(size, mtime_ns, inode), bytes consumed, parsed events]


def _parse_file(f):
    """Parsed events of one log file. The worker only ever appends to its log, so when a file has grown only the new
    complete lines are parsed (it used to parse the whole day's log again every time a line was added: several times a
    minute while a job runs). A file that got shorter is parsed again from the start."""
    st = f.stat()
    stamp = (st.st_size, st.st_mtime_ns, st.st_ino)
    key = str(f)
    hit = _PARSED.get(key)
    if hit and hit[0] == stamp:
        return hit[2]
    if hit and hit[0][2] == st.st_ino and st.st_size >= hit[1]:
        offset, events = hit[1], hit[2]
    else:
        offset, events = 0, []
    with open(f, "rb") as fh:
        fh.seek(offset)
        data = fh.read()
    end = data.rfind(b"\n") + 1                       # a half-written last line waits for the next read
    for ln in data[:end].decode("utf-8", errors="replace").splitlines():
        p = parse_line(ln)
        if p:
            p[2]["job"] = p[2].get("job", "-")
            events.append(p)
    _PARSED[key] = [stamp, offset + end, events]
    return events


def read_events(log_dir, since=None, max_files=3):
    """Events from the newest `max_files` daily logs. The board asks every second; parsing three days of log each time
    cost about 16 ms per day of log, so each file is parsed once and again only when its size or time changes."""
    events = []
    files = sorted(Path(log_dir).glob("worker_*.log"))
    for f in files[:-max_files]:
        _PARSED.pop(str(f), None)                       # an older day the board no longer reads
    for f in files[-max_files:]:
        try:
            events += [p for p in _parse_file(f) if since is None or p[0] >= since]
        except OSError:
            pass
    return events


def local_midnight(now):
    t = time.localtime(now)
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))


def summarize(events, now, avg_job_seconds_default=60.0):
    """Reduce log events to what the board shows. Pure."""
    day0 = local_midnight(now)
    out = {"lines": 0, "words": 0, "audio_min": 0.0, "lines_hour": 0, "words_hour": 0.0, "first_today": None,
           "making": False, "job": None, "job_lines": 0, "job_started": 0.0, "avg_job_seconds": avg_job_seconds_default,
           "events": [], "idle_reason": None, "spark": [0.0] * BUCKETS, "errors": 0, "dl_today": 0, "dl_job": 0}
    buckets = [0.0] * BUCKETS
    seconds = []
    dl_by_job = {}                                  # bytes the worker itself fetched, per job
    for ts, ev, kv in events:
        job = kv.get("job", "-")
        if ev in MAKING_EVENTS:
            if out["idle_reason"] == "yield":       # work is back after stepping aside: say so once
                out["events"].append((ts, "resumed", "the graphics card is free again", "carrying on"))
            out["idle_reason"] = None
        if ev == "complete":
            n = _int(kv.get("ok")) + _int(kv.get("held"))
            w = _int(kv.get("words"))
            if ts >= day0:
                out["lines"] += n
                out["words"] += w
                out["audio_min"] += _flt(kv.get("audio")) / 60.0
                out["first_today"] = out["first_today"] or ts
            if now - ts <= 3600:
                out["lines_hour"] += n
                out["words_hour"] += w
            age = int((now - ts) // BUCKET_SECONDS)
            if 0 <= age < BUCKETS:
                buckets[BUCKETS - 1 - age] += (w or n)
            if _flt(kv.get("seconds")) > 0:
                seconds.append(_flt(kv.get("seconds")))
            out["making"] = False
            out["events"].append((ts, "done", f"job {job[:8]} - {n} lines", f"{_flt(kv.get('seconds')):.0f} s"))
        elif ev in MAKING_EVENTS:
            if ev != "run_start":
                out["job"], out["job_lines"], out["job_started"] = job, _int(kv.get("lines")), ts
                if ev == "resume":
                    out["events"].append((ts, "resumed", f"job {job[:8]}", "after a restart"))
            out["making"] = True
        elif ev == "run_end" and kv.get("error"):
            out["events"].append((ts, "error", f"job {job[:8]} - {kv['error']}", ""))
        elif ev == "fail":
            out["making"] = False
            out["events"].append((ts, "retry", f"job {job[:8]} - given back", kv.get("reason", "")))
        elif ev == "idle":
            reason = kv.get("reason") or "none"
            if reason == "yield" and out["idle_reason"] != "yield":      # one line when it starts, not one per 20 s
                out["events"].append((ts, "paused", "another program is using the graphics card", ""))
            elif reason != "yield" and out["idle_reason"] == "yield":
                out["events"].append((ts, "resumed", "the graphics card is free again", "carrying on"))
            if reason == "model_mismatch" and out["idle_reason"] != "model_mismatch":    # once, when it starts
                out["events"].append((ts, "error", "work is waiting, but not for this PC's voice model files",
                                      "restart; ask on Discord if it stays"))
            if reason == "update_required" and not any(e[1] == "update" for e in out["events"][-3:]):
                out["events"].append((ts, "update", "this version is too old for new work", "it updates itself"))
            out["idle_reason"] = reason
            out["making"] = False
        elif ev == "lease_lost":
            out["making"] = False
            out["events"].append((ts, "dropped", f"job {job[:8]}", "the queue gave it to someone else"))
        elif ev == "ref_fetch":
            n = _int(kv.get("bytes"))
            if n:
                dl_by_job[job] = dl_by_job.get(job, 0) + n
                if ts >= day0:
                    out["dl_today"] += n
        elif ev == "error":
            out["errors"] += 1
            out["events"].append((ts, "error", kv.get("where", "worker"), "will retry"))
        elif ev == "stop":
            out["making"] = False
    if out["making"] and now - out["job_started"] > 3 * 3600:
        out["making"] = False                       # a job cannot outlive the 3 h lease cap
    if seconds:
        out["avg_job_seconds"] = sum(seconds[-10:]) / len(seconds[-10:])
    out["spark"] = buckets
    out["dl_job"] = dl_by_job.get(out["job"], 0)
    out["events"] = out["events"][-8:][::-1]
    out["audio_min"] = round(out["audio_min"])
    return out


def gpu_index(env=None):
    """The card named by SSW_GPU (a small whole number, as nvidia-smi lists them), or None. The same rule the worker
    follows (net_worker.gpu_index), so the board shows the card the worker really uses."""
    env = os.environ if env is None else env
    v = str(env.get("SSW_GPU") or "").strip()
    return int(v) if v.isdigit() and int(v) < 64 else None


def gpu_reading(runner=subprocess.run, env=None, biggest=False):
    """One nvidia-smi reading. SSW_GPU set: that card only (`-i <n>`). Otherwise card 0 (what a worker without SSW_GPU
    uses), or with `biggest` the card with the most memory (the "is this PC good enough" checks: a PC with a small card
    in slot 0 and a large one beside it was refused). Before 2026-11-14 the first line was always read, whatever the
    worker was pinned to."""
    try:
        cmd = ["nvidia-smi", "--query-gpu=temperature.gpu,utilization.gpu,memory.used,memory.total,name",
               "--format=csv,noheader,nounits"]
        i = gpu_index(env)
        if i is not None:
            cmd += ["-i", str(i)]
        r = runner(cmd, capture_output=True, text=True, timeout=5)
        found = []
        for line in r.stdout.strip().splitlines():
            try:
                vals = [x.strip() for x in line.split(",")]
                t, u, mu, mt = (int(float(v)) for v in vals[:4])
            except ValueError:
                continue
            found.append({"temp_c": t, "util_pct": u, "mem_used_mib": mu, "mem_total_mib": mt,
                          "name": vals[4] if len(vals) > 4 else "NVIDIA graphics card"})
        if not found:
            return None
        return max(found, key=lambda g: g["mem_total_mib"]) if biggest and i is None and len(found) > 1 else found[0]
    except Exception:
        return None


def gpu_total_mib(runner=subprocess.run, env=None):
    g = gpu_reading(runner, env, biggest=True)
    return g["mem_total_mib"] if g else None


def _seconds(v):
    """A time from the site, or None unless it is a finite number of seconds, 0 or more. The board prints it with
    format_duration (int()), so a string, a list or "inf" from the site stopped the board."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v < 0:
        return None
    return v


def fetch_queue(api_base, opener=open_url, timeout=8):
    """Public figures from /api/network/stats. None when unreachable.

    `online` is how many workers were seen in the last ten minutes and `busy` how many of them are making lines, two on
    one card counting as two. A site from before 2026-12-22 only counts helpers (two on one card are one), and then
    that is used. Either is None when the site does not say."""
    try:
        with opener(api_base.rstrip("/") + "/api/network/stats", timeout=timeout) as r:
            d = json.loads(r.read(2_000_000).decode("utf-8"))
        q = d.get("queue") or {}
        t = d.get("totals") or {}
        ws = d.get("workers")
        online = t.get("workers_running", t.get("workers_active"))
        busy = t.get("workers_working")
        if busy is None and isinstance(ws, list):
            busy = sum(1 for w in ws if isinstance(w, dict) and w.get("state") == "working")
        return {"queued_lines": _int(q.get("queued_lines")) + _int(q.get("in_progress_lines")),
                "eta_seconds": _seconds(d.get("eta_seconds")),
                "online": _int(online) if online is not None else None,
                "busy": _int(busy) if busy is not None else None}
    except Exception:
        return None


def format_duration(sec):
    if sec is None:
        return "-"
    sec = int(sec)
    if sec < 90:
        return f"{sec} s"
    if sec < 5400:
        return f"{sec // 60} m"
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    return f"{h} h {m:02d} m" if h < 48 else f"{h / 24:.1f} days"


def time_left(queue, words_hour_est, lines_hour):
    if queue and queue.get("eta_seconds") is not None:
        return queue["eta_seconds"]
    if queue and lines_hour > 0:
        return queue["queued_lines"] / lines_hour * 3600
    return None


JOB_KEYS = ("making", "job", "job_lines", "job_started", "avg_job_seconds", "idle_reason")


def merge_summaries(parts):
    """Add several workers' board summaries into one."""
    if len(parts) == 1:
        return parts[0]
    out = dict(parts[0])
    for k in ("lines", "words", "lines_hour", "words_hour", "errors"):
        out[k] = sum(p[k] for p in parts)
    out["audio_min"] = sum(p["audio_min"] for p in parts)
    out["spark"] = [sum(v) for v in zip(*(p["spark"] for p in parts))]
    firsts = [p["first_today"] for p in parts if p["first_today"]]
    out["first_today"] = min(firsts) if firsts else None
    out["events"] = sorted((e for p in parts for e in p["events"]), key=lambda e: -e[0])[:8]
    out["avg_job_seconds"] = sum(p["avg_job_seconds"] for p in parts) / len(parts)
    out["dl_today"] = sum(p.get("dl_today", 0) for p in parts)          # the second worker's downloads count too
    making = [p for p in parts if p["making"]]
    out["making"] = bool(making)
    reasons = [p.get("idle_reason") for p in parts if not p["making"] and p.get("idle_reason")]
    out["idle_reason"] = None if making else (reasons[0] if reasons else None)
    if making:
        best = max(making, key=lambda p: p["job_started"])
        out["job"], out["job_lines"], out["job_started"] = best["job"], best["job_lines"], best["job_started"]
        out["dl_job"] = best.get("dl_job", 0)
    # Each worker's own job, in worker order: the totals above can only carry one, so the board showed a single job
    # while both workers were busy (owner, 2026-12-22).
    out["jobs"] = [{k: p.get(k) for k in JOB_KEYS} for p in parts]
    return out


# ---------------------------------------------------------------- GPU utilisation, smoothed
UTIL_WINDOW = 10.0                         # seconds of samples averaged for the board


def rolling_avg(samples, now, window=UTIL_WINDOW):
    """Mean of the (time, value) samples from the last `window` seconds; None when there are none."""
    vals = [v for t, v in samples if v is not None and now - t <= window]
    return sum(vals) / len(vals) if vals else None


_TYPEPERF_3D = r"\GPU Engine(*engtype_3D)\Utilization Percentage"
_LUID = re.compile(r"luid_(0x[0-9a-fA-F]+_0x[0-9a-fA-F]+)", re.I)


def parse_typeperf_3d(text):
    """Windows `typeperf ... -sc 1` CSV -> 3D utilisation of the busiest adapter (sum over its engines), or None.
    Task Manager's 3D graph is that sum per adapter, so the busiest adapter is the card doing our work."""
    rows = [ln for ln in text.splitlines() if ln.startswith('"')]
    if len(rows) < 2:
        return None
    head = [c.strip('"') for c in rows[0].split('","')]
    vals = [c.strip('"') for c in rows[1].split('","')]
    per = {}
    for name, v in zip(head[1:], vals[1:]):
        m = _LUID.search(name)
        try:
            x = float(v)
        except ValueError:
            continue
        if m:
            per[m.group(1)] = per.get(m.group(1), 0.0) + x
    return min(100.0, max(per.values())) if per else None


def read_3d(runner=subprocess.run):
    try:
        r = runner(["typeperf", _TYPEPERF_3D, "-sc", "1"], capture_output=True, text=True, timeout=8,
                   creationflags=0x08000000)
        return parse_typeperf_3d(r.stdout)
    except Exception:
        return None


class GpuMonitor:
    """nvidia-smi every call, averaged over ~10 s; on Windows also the 3D engine figure Task Manager shows (read on its
    own thread because typeperf takes about a second). The 3D figure is dropped for good if it ever fails."""

    def __init__(self, reader=None, d3_reader=None, clock=time.time, windows=None, start_thread=True):
        self.reader, self.clock = reader or gpu_reading, clock
        self.d3_reader = d3_reader or read_3d
        self.util, self.d3 = [], []
        self.d3_ok = (sys.platform == "win32") if windows is None else windows
        self._last3d = 0.0
        self._closed = threading.Event()
        self._thread = None
        if self.d3_ok and start_thread:
            self._thread = threading.Thread(target=self._loop3d, daemon=True)
            self._thread.start()

    def _loop3d(self):
        while self.d3_ok and not self._closed.is_set():
            try:
                self.sample3d()
            except Exception:                  # one bad reading must not end the thread; try again in 2 s
                pass
            self._closed.wait(2)

    def close(self):
        """Stop the 3D sampling thread. The board makes a new monitor each time it opens, and without this every
        visit left one more thread running typeperf for the life of the program."""
        self._closed.set()

    def sample3d(self):
        v = self.d3_reader()
        if v is None:
            self.d3_ok = False
            self.d3.clear()
        else:
            self.d3.append((self.clock(), v))
            del self.d3[:-20]

    def read(self):
        g = self.reader()
        now = self.clock()
        if not g:
            return None
        self.util.append((now, g["util_pct"]))
        del self.util[:-20]
        g = dict(g)
        g["util_pct"] = round(rolling_avg(self.util, now))
        d3 = rolling_avg(self.d3, now) if self.d3_ok else None
        if d3 is not None:
            g["util3d_pct"] = round(d3)
        return g


def download_figures(s):
    """(this job MB, today MB) of the worker's OWN downloads (voice sample clips it logged), from a summary."""
    return (s.get("dl_job", 0) / 1e6, s.get("dl_today", 0) / 1e6)


# ---- which graphics cards this PC has (any maker), for "can this PC make voice lines?"
def display_adapters(runner=subprocess.run, platform_name=None):
    """Names of every graphics adapter the OS reports (NVIDIA, AMD, Intel, ...). Best effort: [] when it cannot tell.
    nvidia-smi only ever sees NVIDIA cards, so this is how an AMD or Intel card gets a name in the message."""
    plat = platform_name or sys.platform
    try:
        if plat == "win32":
            r = runner(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name }"],
                       capture_output=True, text=True, timeout=10, creationflags=0x08000000)
            names = [ln.strip() for ln in (r.stdout or "").splitlines()]
        else:
            r = runner(["lspci"], capture_output=True, text=True, timeout=5)
            names = []
            for ln in (r.stdout or "").splitlines():
                low = ln.lower()
                if "vga compatible" in low or "3d controller" in low or "display controller" in low:
                    names.append(ln.split(":", 2)[-1].strip())
    except Exception:
        return []
    return [n[:80] for n in names if n][:8]


MIN_LINES_MIB = 7900                      # setup.MIN_VRAM_MIB: an "8 GB" card reports 8192 MiB


def lines_support(reading, adapters=()):
    """Can this PC make voice lines? -> (ok, sentence). `reading` is gpu_reading(biggest=True) (None when nvidia-smi
    found no NVIDIA card); `adapters` is display_adapters(). The voice engine runs on CUDA, so NVIDIA only."""
    if not reading:
        others = [a for a in adapters if "nvidia" not in a.lower()]
        if others:
            return False, (f"Found {others[0]}. Making voice lines needs an NVIDIA graphics card "
                           "(8 GB or more), so this part stays off on this PC.")
        if any("nvidia" in a.lower() for a in adapters):
            return False, ("Found an NVIDIA card, but its driver did not answer (nvidia-smi). Install the current "
                           "NVIDIA driver to make voice lines.")
        return False, "No NVIDIA graphics card was found. Making voice lines needs one with 8 GB or more."
    mib = int(reading.get("mem_total_mib") or 0)
    if mib < MIN_LINES_MIB:
        return False, (f"{reading.get('name') or 'Your graphics card'} has {round(mib / 1024)} GB of memory; making "
                       "voice lines needs 8 GB or more.")
    return True, f"{reading.get('name') or 'NVIDIA graphics card'}, {round(mib / 1024)} GB"
