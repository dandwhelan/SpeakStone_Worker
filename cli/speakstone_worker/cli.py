"""Menu, live board, settings and the hidden --background mode."""
import argparse
import ctypes
import json
import os
import platform
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from rich.console import Console
from rich.live import Live
from rich.markup import escape

from . import (APP_NAME, __version__, addons, board, firstrun, identity, wowtext, locking, oomguard, control as control_mod, enroll as enroll_mod, idle, paths, service, setup,
               rejoin as rejoin_mod, stats, tray as tray_mod, uninstall, update)
from .keys import KeyReader, drain
from .runner import WorkerGroup, install_close_handlers
from .settings import Settings, in_pause_window, parse_hhmm


WAIT_LEAVE = 120                            # seconds the board waits for a worker on its way out (as stop_and_wait does)
VT = {"on": True}                           # False when the console cannot do ANSI: no alternate screen then


def enable_vt(kernel32=None):
    """Windows: switch on ANSI escape handling for the console's output (and input). Classic conhost starts with it
    off, so clears and the alternate screen are silently ignored. True when output VT is on (always True elsewhere)."""
    if sys.platform != "win32" and kernel32 is None:
        return True
    try:
        import ctypes
        from ctypes import wintypes
        k = kernel32 or ctypes.windll.kernel32
        ok_out = False
        for std, flag in ((-11, 0x0004), (-10, 0x0200)):        # stdout: VT processing; stdin: VT input
            h = k.GetStdHandle(std)
            mode = wintypes.DWORD()
            if not h or not k.GetConsoleMode(h, ctypes.byref(mode)):
                continue
            ok = bool(k.SetConsoleMode(h, mode.value | flag))
            if std == -11:
                ok_out = ok
        return ok_out
    except Exception:
        return False


def fresh_screen(console):
    """Start a screen from nothing: stale keys dropped, a hard clear (cls on Windows, works with or without ANSI),
    then rich's own clear and the cursor back."""
    drain()
    if sys.platform == "win32":
        try:
            subprocess.run(["cmd", "/c", "cls"], check=False)  # fixed argument list, no user input
        except Exception:
            pass
    try:
        console.show_cursor(True)
    except Exception:
        pass
    console.clear()


def window_title(status=""):
    return f"{APP_NAME} {__version__}" + (f" - {status}" if status else "")


def set_title(text, platform=None, kernel32=None, write=None):
    """Console window title. Windows: the API (works with or without ANSI); elsewhere the terminal escape."""
    platform = platform or sys.platform
    try:
        if platform == "win32":
            import ctypes
            (kernel32 or ctypes.windll.kernel32).SetConsoleTitleW(text)
        else:
            (write or sys.stdout.write)(f"\x1b]0;{text}\x07")
    except Exception:
        pass


def output_is_console():
    """Windows: does this program's standard output really end at a console window? `isatty()` cannot tell: it is also
    True for the NUL device, which is exactly where a restart from 1.2.4 or older sends the output."""
    try:
        k32 = ctypes.windll.kernel32
        k32.GetStdHandle.restype = ctypes.c_void_p
        k32.GetConsoleMode.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        mode = ctypes.c_ulong(0)
        return bool(k32.GetConsoleMode(k32.GetStdHandle(0xFFFFFFF5), ctypes.byref(mode)))
    except Exception:
        return True                                    # cannot tell: change nothing


def attach_console(platform=None, is_console=None, opener=open, set_handle=None):
    """Windows: when this program has a console window but its output goes nowhere, point output and input at the
    window. Versions up to 1.2.4 restart the program after an update with its output thrown away, so the first start
    of ANY newer version from one of those is an empty black window unless the new version repairs it itself.
    -> True when it re-attached. Never raises."""
    platform = platform or sys.platform
    if platform != "win32":
        return False
    if (is_console or output_is_console)():
        return False
    try:
        con_out = opener("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
        con_in = opener("CONIN$", "r", encoding="utf-8", errors="replace")
    except OSError:
        return False                                  # no console at all (a pipe, a service): leave things as they are
    sys.stdout = sys.stderr = con_out
    sys.stdin = con_in
    try:
        if set_handle is None:
            import msvcrt
            k32 = ctypes.windll.kernel32
            k32.SetStdHandle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]

            def set_handle(which, stream):
                k32.SetStdHandle(which, msvcrt.get_osfhandle(stream.fileno()))
        set_handle(0xFFFFFFF5, con_out)               # STD_OUTPUT_HANDLE (-11)
        set_handle(0xFFFFFFF4, con_out)               # STD_ERROR_HANDLE (-12)
        set_handle(0xFFFFFFF6, con_in)                # STD_INPUT_HANDLE (-10)
    except Exception:
        pass
    return True


def make_console():
    attach_console()
    VT["on"] = enable_vt()                           # before the Console is made, so rich sees ANSI is available
    for stream in (sys.stdout, sys.stderr):          # piped/cp1252 consoles would choke on the block letters
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    return Console(highlight=False)


def worker_version(install):
    try:
        m = re.search(r'WORKER_VERSION\s*=\s*"([^"]+)"', (install / "net_worker.py").read_text(encoding="utf-8"))
        return m.group(1) if m else "1.1.0"
    except OSError:
        return "1.1.0"


def worker_label(install):
    return identity.label_of(install)


def ask_site_for_label(install, wait=identity.TIMEOUT, opener=None, force=False):
    """Fill in the label from the site when it is unknown or a day old; never longer than `wait` seconds, silent."""
    kw = {"opener": opener} if opener else {}
    kw["force"] = force
    t = threading.Thread(target=lambda: identity.refresh(install, paths.api_base(), **kw), daemon=True)
    t.start()
    t.join(wait)


# ---------------------------------------------------------------- setup with a progress board
def run_setup_ui(console, install, base, only=None):
    """`only`: run just these steps (setup.LIGHT_STEPS: a worker key without the voice engine)."""
    steps = list(only or setup.STEPS)
    done, cur = set(setup.load_state(setup.Env(install, paths.resource_dir()))) & set(steps), [None]
    # Two steps can now run at once (setup.LANE_A / LANE_B), so each active step keeps its own bar, line and speed,
    # and the board shows the most recently updated one with the other's short status on the same line.
    ui_lock = threading.RLock()
    active = {}                                  # step -> {"frac", "line", "dl", "t0"}
    dl_by_thread = {}                            # a download's speed text, picked up by the progress call in the same thread
    live = Live(console=console, refresh_per_second=4, screen=VT["on"])     # alternate screen: nothing is left behind the menu
    lane_steps = set(setup.LANE_A) | set(setup.LANE_B)

    def redraw(error=None):
        with ui_lock:
            cur_view = active.get(cur[0]) or {"frac": None, "line": "", "dl": ""}
            labels = dict(setup.LABELS)
            others = []
            for s, v in active.items():
                if s == cur[0]:
                    continue
                labels[s] = labels.get(s, s) + "  (running)"
                pct = f" {round(v['frac'] * 100)}%" if v["frac"] is not None else ""
                others.append(setup.LABELS.get(s, s).split(" (")[0] + pct)
            line = cur_view["line"]
            if others:
                line = " / ".join(others) + "  |  " + line
            live.update(board.render_setup(steps, labels, done, cur[0], cur_view["frac"], line, cur_view["dl"], error))

    def progress(step, frac, msg):
        if step == "done":
            return
        with ui_lock:
            if step not in active:
                if step not in lane_steps:               # a step that runs alone ends everything before it
                    done.update(active)
                    active.clear()
                else:                                    # a lane step ends when its done-marker is saved
                    done.update(setup.load_state(setup.Env(install, paths.resource_dir())))
                    active.pop("hf_hub", None)
                    for s in [s for s in active if s in done]:
                        del active[s]
                active[step] = {"frac": None, "line": "", "dl": "", "t0": time.time()}
            v = active[step]
            cur[0] = step
            if frac is not None and step not in ("gpu",):
                v["frac"] = frac if step in ("uv", "index_tts", "ffmpeg", "model", "extras") else v["frac"]
            if step in lane_steps or step == "index_tts":
                v["dl"] = dl_by_thread.get(threading.get_ident(), v["dl"]) if frac is not None else v["dl"]
            if msg:
                v["line"] = msg
            redraw()

    def download(url, dest, cb):
        t0 = time.time()

        def inner(frac, got, total):
            if total:
                rate = got / max(0.5, time.time() - t0)
                dl_by_thread[threading.get_ident()] = f"{got / 1e6:.0f} of {total / 1e6:.0f} MB  {rate / 1e6:.1f} MB/s"
            cb(frac, got, total)
        setup.real_download(url, dest, inner)

    api = paths.api_base()
    host = socket.gethostname()

    def do_enroll(machine_name=None):
        gpu = stats.gpu_reading() or {}
        return enroll_mod.enroll(api, machine_name or host, gpu.get("name", "unknown"), gpu.get("mem_total_mib", 0),
                                 ("windows" if platform.system() == "Windows" else "linux"), worker_version(install),
                                 purpose=enroll_mod.PURPOSE_TEXT if only else None)

    env = setup.Env(install, paths.resource_dir(), download=download, run=setup.real_run, enroll=do_enroll,
                    gpu_total_mib=stats.gpu_total_mib, progress=progress, api_base=(api if os.environ.get("SPEAKSTONE_API_BASE") else ""),
                    machine_name=host, light=bool(only),
                    carry_name=lambda label, key: identity.carry_name(install, api, label, key))
    with live:
        redraw()
        try:
            setup.run_setup(env, only=only)
        except (setup.SetupError, enroll_mod.EnrollError) as e:
            redraw(error=str(e))
            return str(e)
        except Exception as e:                   # anything else: a message and "run this again", never a traceback
            text = f"something unexpected went wrong ({type(e).__name__}: {str(e)[:160]})"
            redraw(error=text)
            return text
        done.update(steps)
        redraw()
        time.sleep(2)
    fresh_screen(console)
    return None


def ensure_setup(console, install, st=None):
    """Full setup when this PC makes voice lines. With making lines off (first-start menu or Settings [G]): only the
    light setup for a worker key, and only when the WoW text is to be sent; nothing at all otherwise. -> True when the
    caller can go on (with lines off that is always: the add-on updates need nothing from setup)."""
    if st is not None and not _setting(st, "make_lines", True):
        if _setting(st, "send_wow_text", True) and not setup.key_ready(install):
            err = run_setup_ui(console, install, os.environ, only=setup.LIGHT_STEPS)
            if err:
                console.print(f"\n[#e0962c]Could not get this PC a key for sending WoW text: {err}[/]\n"
                              "The add-on updates still work. Run this again to try once more.")
                time.sleep(4)
        return True
    if setup.is_set_up(install) and not setup.extras_cached(install):
        setup.forget_extras(install)             # setup says done but the cache lost the files: fetch them once, with a bar
    if setup.is_set_up(install):
        return True
    err = run_setup_ui(console, install, os.environ)
    if err:
        console.print(f"\n[#e0962c]Setup stopped: {err}[/]\nRun this again to carry on from where it stopped.")
        return False
    return True


def add_wanted_second_worker(console, install, st, enroll_runner=None, gpu_reader=None):
    """Two workers were chosen in the first-start menu, before there was a setup to add the second to: add it now,
    once. -> the sentence shown, or None when nothing was wanted."""
    if not _setting(st, "two_workers_wanted", False):
        return None
    st["two_workers_wanted"] = False             # asked once: a refusal is shown, and Settings [5] can try again
    if st["workers"] == 2:
        return None
    msg = set_workers(console, install, st, gpu_reader=gpu_reader, enroll_runner=enroll_runner)
    console.print(msg)
    time.sleep(2)
    return msg


# ---------------------------------------------------------------- live board
class Collector:
    """Gathers board data; the slow queue call runs on its own thread."""

    def __init__(self, install, api, started):
        self.install, self.api, self.started = install, api, started
        self.queue = None
        self.gpu_cache = None
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self._stop:
            try:
                self.queue = stats.fetch_queue(self.api)
            except Exception:                  # keep the last answer and ask again in 30 s
                pass
            for _ in range(30):
                if self._stop:
                    return
                time.sleep(1)

    def close(self):
        self._stop = True


def board_state(install, queue, gpu, state, started, now=None, events=None, workers=1, update_version=None,
                label=""):
    now = now or time.time()
    if events is not None:
        s = stats.summarize(events, now)
    else:
        dirs = [install / "work" / "logs"] + ([install / "work_2" / "logs"] if workers == 2 else [])
        s = stats.merge_summaries([stats.summarize(stats.read_events(d), now) for d in dirs])
    s["workers"] = workers
    s["net"] = stats.download_figures(s)
    s["queue"], s["gpu"], s["state"], s["update"], s["label"] = queue, gpu, state, update_version, label
    s["time_left"] = stats.time_left(queue, s["words_hour"], s["lines_hour"])
    s["since_label"] = time.strftime("%H:%M", time.localtime(s["first_today"] or started))
    for j in (s, *s.get("jobs", ())):
        if j["making"]:
            add_progress(install, j, now)
    if state == "paused":
        s["making"] = False
    return s


def add_progress(install, s, now):
    """Fill in how far the job in `s` (the board's state, or one worker's entry in its "jobs") has got."""
    # Count the lines that are made, do not guess from the clock: the guess sat at "95%" for ten minutes on a job
    # that was two thirds done because something else was sharing the card (owner, 2026-11-14). The clock is only
    # used while the first line is not out yet (the engine is loading), and then it stops short of the first line.
    done = lines_made(install, s.get("job"))
    s["job_done"] = done
    total = s.get("job_lines") or 0
    if done and total:
        s["job_pct"] = min(1.0, done / total)
    else:
        guess = (now - s["job_started"]) / max(1.0, s["avg_job_seconds"])
        s["job_pct"] = min(guess, (0.5 / total) if total else 0.05)


def lines_made(install, job):
    """How many lines of the job in hand exist as finished clips (held ones count: they are made). 0 when unknown."""
    if not job:
        return 0
    n = 0
    try:
        for work in Path(install).glob("work*"):
            out = work / "jobs" / str(job) / "out"
            if out.is_dir():
                n += sum(1 for p in out.glob("*.ogg"))
                held = out / "_held_qc"
                if held.is_dir():
                    n += sum(1 for p in held.glob("*.ogg"))
    except OSError:
        return 0
    return n


def start_now(console, install, settings, flow=None, keep=None, respect_pause=False):
    """The working board. `keep` holds the worker between the board and the menu, so [M] stops nothing and coming back
    does not start a second one. `respect_pause`: an active pause set from the tray shows the board paused."""
    keep = keep if keep is not None else {}
    if not _setting(settings, "make_lines", True):
        console.print("Making voice lines is off on this PC (Settings [G]). The add-on updates and the WoW text "
                      "carry on in the background service (menu [2]).")
        time.sleep(3)
        return "menu"
    if not ensure_setup(console, install):
        return "menu"
    add_wanted_second_worker(console, install, settings)
    fresh_screen(console)
    setup.sync_worker_files(install, paths.resource_dir())
    runner = keep.get("runner")
    reuse = runner is not None and runner.running
    gates = keep.setdefault("gates", RestartGates())
    gates.release_all()
    clear_latches(install=install)               # opening the board / pressing Start now is the person acting
    if not reuse:
        runner = WorkerGroup(install, settings["workers"])
    old = None if reuse else runner.find_existing()
    if old:
        console.print(f"\nA worker from an earlier window is still running (process {', '.join(map(str, old.values()))}).")
        console.print(f"  [{board.GOLD}][S][/] Stop it and start fresh    [{board.GOLD}][A][/] Attach to it (show the board)")
        with KeyReader() as keys:
            k = keys.wait()
        runner.adopt(old)
        if k != "a":
            console.print("Giving its job back...")
            runner.stop_and_wait()
            runner = WorkerGroup(install, settings["workers"])
            old = None
    started, paused, paused_until, choosing = time.time(), False, None, False
    if respect_pause and not reuse and not old:
        paused, paused_until = pause_active(install, settings)
    ctl = control_mod.Control()
    if flow:
        flow.args = ["--start"]                      # an update while working restarts straight into making lines
    col = Collector(install, paths.api_base(), started)
    install_close_handlers(runner.shutdown_fast)
    watching = False
    if not old and not reuse and not paused and runner.busy_elsewhere():          # a worker with this key already runs (another window or the service)
        watching = True
    if not old and not watching and not reuse and not paused:
        runner.start()
    result = "menu"
    follow = {"looked": time.time()}
    monitor = None
    # Set when the worker should run again but the last one is still on its way out (it hands its job back first, which
    # takes a few seconds). start() refuses while it runs, so the start waits here until it has gone.
    want_start = False
    rejoiner = make_rejoiner(install)              # a key the site turned off: join again (rejoin.py)
    guard = oomguard.Guard(install)                # two workers on a card without room for them: one (oomguard.py)
    key_memo = {}
    try:
        monitor = stats.GpuMonitor()
        with KeyReader() as keys, Live(console=console, screen=VT["on"], auto_refresh=False) as live:
            last_gpu, gpu, last_draw, last_view, last_size = 0, None, 0, None, console.size
            while True:
                if want_start and not paused and not runner.running:
                    runner.start()
                    want_start = False
                if getattr(runner, "runners", None) and not paused and not watching and not want_start \
                        and not follow.get("draining") and ctl.drain_reason is None:
                    observe_gates(runner, gates)           # a worker that died while the other runs starts again
                    revive_members(runner, gates, ctl)
                rejoin_mod.note_running(install, runner, key_memo)
                if not paused and not watching:
                    rejoiner.step(runner)
                    guard.step(runner, settings)
                if rejoiner.take_rejoined():
                    gates.release_all()
                    clear_latches(runner, install)
                    if runner.running:
                        runner.start(only=[r for r in runner.active if not r.running])
                    else:
                        want_start = True
                if time.time() - last_gpu > 2:
                    gpu, last_gpu = monitor.read(), time.time()
                state = "paused" if paused else ("stopped" if not runner.running and not watching else "idle")
                view = board_state(install, col.queue, gpu, state, started, workers=runner.count,
                                   update_version=flow.version if flow else None, label=worker_label(install))
                view["pause_choice"] = choosing
                view["watching"] = watching
                view["workers_note"] = oomguard.note(settings)
                if state == "stopped" and _group_exit_code(runner) == 6:
                    view["stop_note"] = BUSY_SENTENCE
                if state == "stopped" and (_group_exit_code(runner) == LATCH_CODE or latched_now(runner, gates)):
                    view["stop_note"] = BROKEN_SENTENCE
                if state == "stopped" and rejoiner.sentence():
                    view["stop_note"] = rejoiner.sentence()
                view["paused_until"] = control_mod.until_label(paused_until) if paused and paused_until else None
                # Redraw only every 5 s or when something changed: a 4/s full-screen redraw flickered (owner 2026-11-11).
                resized = console.size != last_size
                if resized or (view != last_view and time.time() - last_draw >= 2) or time.time() - last_draw >= 5:
                    live.update(board.render_board(view), refresh=True)
                    last_draw, last_view, last_size = time.time(), view, console.size
                k = keys.poll(1.0)
                if not paused or not runner.running:
                    follow_installed_update(flow, runner, watching, follow)    # the service updated: follow it
                if flow and not paused and not watching and not follow.get("draining"):
                    # a swap restarts with --start and does not return; True here means it failed after the worker
                    # had already left for it, so the worker starts again
                    if update_step(flow, ctl, settings, runner):
                        want_start = True
                if paused and paused_until and time.time() >= paused_until:      # a timed pause ends by itself
                    paused, paused_until = False, None
                    want_start = True
                if watching:
                    if k == "s":                                              # stop the OTHER worker through its STOP file
                        runner.stop_foreign()
                        console.print("Asked the other worker to stop; it hands its job back.")
                        result = "menu"
                        break
                    if k == "m":
                        break
                    k = None
                if choosing and k:
                    choosing = False
                    minutes = board.PAUSE_KEYS.get(k)
                    if minutes is not None:
                        paused, paused_until = True, (time.time() + minutes * 60 if minutes else None)
                        runner.request_stop()
                    k = None
                elif k == "p":
                    if paused:
                        paused, paused_until = False, None
                        want_start = True
                    else:
                        choosing = True                                       # next key picks how long
                elif k == "j" and not runner.running and not watching and rejoiner.state is not None:
                    rejoiner.step(runner, force=True)                       # the person chose: join again with a new key
                elif k in ("s", "m"):
                    result = "exit" if k == "s" else "menu"
                    break
    except KeyboardInterrupt:
        result = "exit"
    finally:
        if flow:
            flow.args = []                         # back at the menu: an update restarts to the menu
        col.close()
        if monitor:
            monitor.close()
        fresh_screen(console)                      # the board's screen is gone: land on a clean one
        if result == "menu":
            if want_start and not paused:          # [M] stops nothing: the old worker is still leaving, then it starts again
                console.print("Waiting for the old worker to hand its job back, then starting again...")
                end = time.time() + WAIT_LEAVE
                while runner.running and time.time() < end:
                    time.sleep(0.5)
                if not runner.running:
                    runner.start()
            keep["runner"] = runner                # [M] stops nothing: the worker keeps making lines behind the menu
        elif runner.running:
            console.print("Giving the current job back before stopping...")
            runner.stop_and_wait()
    return result


# ---------------------------------------------------------------- settings
def update_now(flow, working=False):
    """Settings [9]: look for a newer version now and install it. -> the sentence to show. Does not return when the
    program was replaced (it restarts as the new version). With a worker making lines in this window nothing is cut
    short: the board installs the update after the job in hand."""
    if flow is None or update.disabled():
        return "Updates are switched off on this PC."
    said, keep = [], flow.log
    flow.log = lambda text: (said.append(text), keep(text))[0]
    try:
        flow.next_check = 0.0
        rel = flow.check()
    finally:
        flow.log = keep
    if rel is None:
        problem = next((t for t in said if t.startswith("update check:")), None)
        if problem:
            return "Could not look for updates: " + problem[len("update check:"):].strip() + "."
        return f"You have the latest version ({__version__})."
    ok, why = flow.can_apply()
    if not ok:
        return f"Version {rel.version} is available ({why}). Download it from the releases page."
    if working:
        flow.forced = True
        return f"Version {rel.version} is available. Open the board: it installs after the job in hand."
    return flow.apply()                         # does not return when it worked


def wow_survey_lines(install, st, surveyor=wowtext.survey):
    """Settings: what the WoW-text send finds on this PC, and how the add-on updates went, as lines. Never raises."""
    try:
        rows = surveyor(install, st["wow_folder"])
        lines = wowtext.survey_lines(rows, wowtext.last_run(install) or None)
    except Exception as e:                           # a strange folder must not take the settings screen down
        lines = [f"Could not look at the WoW folders ({type(e).__name__})."]
    last = wowtext.recent_uploads(install, 1)
    lines.append(f"Last upload: {last[0]}" if last else "Last upload: none yet ([L] shows the upload log)")
    try:
        lines += addons.status_lines(install, st["update_addons"])
    except Exception as e:
        lines.append(f"Could not read the add-on update status ({type(e).__name__}).")
    return lines


def _addon_update_cell(g):
    """One game's add-on update state (addons.py state) as a short coloured cell."""
    if not g:
        return "[dim]-[/]"
    if g.get("problems"):
        return f"[red]not updated[/] [dim]({escape(g['problems'][0][:40])})[/]"
    if g.get("waiting"):
        return f"[{board.GOLD}]{len(g['waiting'])} waiting for WoW to close[/]"
    if g.get("updated"):
        vers = {u.rsplit(" to ", 1)[-1] for u in g["updated"]}
        n = len(g["updated"])
        return f"[green]updated {n} add-on{'s' if n != 1 else ''}" + (f" to {escape(vers.pop())}" if len(vers) == 1 else "") + "[/]"
    if g.get("checked") or not g.get("skipped"):
        return "[green]up to date[/]"
    return "[dim]nothing to update[/]"


def wow_survey_view(install, st, surveyor=wowtext.survey):
    """Settings: what it found in the WoW folders, as a table (one row per game) plus the last upload. Never raises.
    Until 1.2.24 this was a block of dim sentences (owner 2026-11-24: "easier to read and nicer to view")."""
    from rich.console import Group
    from rich.table import Table
    from rich import box
    parts = []
    try:
        rows = surveyor(install, st["wow_folder"])
    except Exception as e:                           # a strange folder must not take the settings screen down
        return Group(f"      [red]Could not look at the WoW folders ({type(e).__name__}).[/]")
    if not rows:
        return Group(f"      [{board.GOLD}]No WoW folder found.[/] Set it with [{board.GOLD}][F][/].")
    try:
        upd = addons.load_state(install) if st["update_addons"] else {}
    except Exception:
        upd = {}
    games = upd.get("games") or {}
    folders = sorted({r["folder"] for r in rows})
    t = Table(box=box.SIMPLE_HEAD, show_edge=False, pad_edge=False, padding=(0, 2), header_style=f"bold {board.GOLD}")
    t.add_column("Game", style="bold", no_wrap=True)
    t.add_column("SpeakStone", no_wrap=True)
    t.add_column("Voice packs", justify="right")
    t.add_column("Captured", justify="right")
    t.add_column("To send", justify="right")
    t.add_column("Add-on updates" if st["update_addons"] else "Add-on updates (off)")
    supported = ("_retail_", "_forever_")       # SpeakStone is made for these two only (owner 2026-11-24)
    for r in sorted(rows, key=lambda r: (r["game"] not in supported, not r["addons"], r["name"])):
        name = escape(r["name"])
        if len(folders) > 1:
            name += f"\n[dim not bold]{escape(r['folder'])}[/]"
        if r["game"] not in supported:
            t.add_row(f"[dim]{name}[/]", "[dim]not supported[/]", "[dim]-[/]", "[dim]-[/]", "[dim]-[/]", "[dim]-[/]")
            continue
        if r["addons"]:
            ver = ", ".join(f"[green]{escape(str(v))}[/]" for v in r["addons"].values())
            packs = str(r["packs"]) if r["packs"] else "[dim]none[/]"
        else:
            ver, packs = "[dim]not installed[/]", "[dim]-[/]"
        files = r["files"]
        bad = [f for f in files if f["error"]]
        if not files:
            captured = "[dim]-[/]" if not r["addons"] else "[dim]nothing yet[/]"
            waiting = "[dim]-[/]"
        else:
            total = sum(f["entries"] for f in files)
            wait = sum(f["waiting"] for f in files)
            captured = str(total) + (f" [dim]({len(files)} accounts)[/]" if len(files) > 1 else "")
            if bad:
                captured += " [red](1 file unreadable)[/]" if len(bad) == 1 else f" [red]({len(bad)} unreadable)[/]"
            if r["test_realm"]:
                waiting = "[dim]test realm, never sent[/]"
            else:
                waiting = f"[{board.GOLD}]{wait}[/]" if wait else "[green]0[/]"
        if r["addons"] and st["update_addons"]:
            cell = _addon_update_cell(games.get(r["game"]))
        elif not r["addons"] and _setting(st, "detect_missing_addons", True):
            base_name = addons.BASE_FOR_GAME.get(r["game"], "")
            if base_name and base_name in addons.ignored_for(st, r["game"]):
                cell = "[dim]ignored[/]"
            else:
                cell = f"[{board.AMBER}]base missing[/]"
        else:
            cell = "[dim]-[/]"
        g_upd = games.get(r["game"]) or {}
        ign = addons.ignored_for(st, r["game"])
        extra = []
        if _setting(st, "detect_new_addons", True):
            n_new = sum(1 for n in (g_upd.get("new_addons") or []) if n not in ign)
            if n_new:
                extra.append(f"[{board.GOLD}]{n_new} new[/]")
        if _setting(st, "detect_missing_addons", True) and r["addons"]:
            n_miss = sum(1 for n in (g_upd.get("missing") or []) if n not in ign)
            if n_miss:
                extra.append(f"[dim]{n_miss} available[/]")
        if extra:
            cell = (cell + "  " + ", ".join(extra)) if cell != "[dim]-[/]" else ", ".join(extra)
        t.add_row(name, ver, packs, captured, waiting, cell)
    title = "[bold]What it found[/]"
    if len(folders) == 1:
        title += f"  [dim]in {escape(folders[0])}[/]"
    parts.append(title)
    parts.append(t)
    if any(r["addons"] and not r["files"] and r["game"] in supported for r in rows):
        parts.append("[dim]Nothing captured yet: WoW saves it when you log out or type /reload.[/]")
    parts.append("")
    last = wowtext.recent_uploads(install, 1)
    if last:
        line = last[0]
        url = ""
        m = re.search(r"\s+(https://\S+)\s*$", line)
        if m:
            line, url = line[:m.start()], m.group(1)
        for folder, nice in wowtext.GAME_NAMES.items():
            line = line.replace(f"  {folder} / ", f"  {nice} / ")
        line = re.sub(r"(\s{2}[^/]+) / [^:]+:", r"\1:", line, count=1)       # the account name adds nothing here
        parts.append(f"[bold]Last upload[/]  {escape(line)}")
        if url:
            parts.append(f"             [dim]{escape(url)}[/]")
    else:
        parts.append(f"[bold]Last upload[/]  [dim]none yet ([{board.GOLD}][L][/] shows the upload log)[/]")
    stamps = []
    looked = wowtext.last_run(install)
    if looked:
        stamps.append("folders looked at " + time.strftime("%Y-%m-%d %H:%M", time.localtime(looked)))
    if upd.get("last_check"):
        stamps.append("add-ons checked " + time.strftime("%Y-%m-%d %H:%M", time.localtime(upd["last_check"])))
    if stamps:
        parts.append("[dim]" + "  ·  ".join(stamps) + "[/]")
    from rich.padding import Padding
    return Padding(Group(*parts), (1, 0, 1, 6))


def update_addons_now(console, install, st, runner=addons.check_and_update, wait=input):
    """Settings [U]: look for add-on updates now and install them (WoW must be closed). -> the run's result or None."""
    console.print("Looking for SpeakStone add-on updates on GitHub (WoW must be closed for them to be installed)...")
    res = runner(install, st["wow_folder"], log=lambda text: console.print(escape(str(text))))
    if res is None:
        console.print("An add-on update is already running in the background. Try again in a few minutes.")
    else:
        for line in addons.status_lines(install):
            console.print(escape(line))
        # Show brief "What's new" release notes for any add-ons just updated
        notes_shown = []
        for gname, g in sorted((res.get("games") or {}).items()):
            for aname, info in sorted((g.get("notes") or {}).items()):
                if info and info.get("text"):
                    notes_shown.append((aname, info.get("version", ""), info["text"]))
        if notes_shown:
            console.print(f"\n[{board.GOLD}]What's new:[/]")
            for aname, ver, text in notes_shown[:5]:
                console.print(f"  [bold]{escape(addons.friendly_name(aname))} v{escape(str(ver))}[/]")
                for ln in text.splitlines():
                    console.print(f"    [dim]{escape(ln)}[/]")
        if res["updated_base"] and st["send_wow_text"]:
            key = identity.read_key(install)
            if key:                                  # the update put back the empty receipt: write it again now
                wowtext.collect_and_send(install, paths.api_base(), key, st["wow_folder"], say=lambda *_: None)
    console.show_cursor(True)
    try:
        wait("Press Enter to go back to Settings. ")
    except EOFError:
        pass
    return res


def _parse_addon_selection(text, items, base_name=None):
    """Parse user input like '1,3', '1-3', 'all', or 'base' into a list of add-on names from `items`."""
    s = (text or "").strip().lower()
    if not s:
        return []
    if s == "all":
        return list(items)
    if s == "base" and base_name and base_name in items:
        return [base_name]
    chosen, seen = [], set()
    for part in re.split(r"[\s,]+", s):
        if not part:
            continue
        m = re.match(r"^(\d+)-(\d+)$", part)
        if m:
            lo, hi = int(m.group(1)), int(m.group(2))
            if lo > hi:
                lo, hi = hi, lo
            idxs = range(lo, hi + 1)
        elif part.isdigit():
            idxs = (int(part),)
        else:
            continue
        for i in idxs:
            if 1 <= i <= len(items):
                name = items[i - 1]
                if name not in seen:
                    seen.add(name)
                    chosen.append(name)
    return chosen


def _confirm_and_install(console, install, game, chosen, previewer=addons.preview_install,
                         installer=addons.install_addons, ask=input):
    """Fetch sizes & disk space, show a preview, ask confirmation, then install. -> status note string."""
    console.print("Checking download sizes and free disk space...")
    pv = previewer(install, game, chosen)
    if pv["problems"]:
        for p in pv["problems"]:
            console.print(f"  [{board.AMBER}]! {escape(p)}[/]")
    items = pv["items"]
    if not items:
        return "Nothing available to install."
    console.print(f"\n  [{board.GOLD}]Ready to install ({len(items)} add-on{'s' if len(items) != 1 else ''}):[/]")
    for it in items:
        console.print(f"    * {escape(addons.friendly_name(it['name']))}  "
                      f"[green]v{escape(str(it['version']))}[/]  [dim]({addons.format_bytes(it['size'])})[/]")
        if it.get("notes"):
            first_line = it["notes"].splitlines()[0]
            console.print(f"      [dim]What's new: {escape(first_line)}[/]")
    free_txt = addons.format_bytes(pv["free_bytes"]) if pv["free_bytes"] is not None else "unknown"
    console.print(f"\n  Total download: [bold]{addons.format_bytes(pv['total_bytes'])}[/]   "
                  f"Space needed (with staging): [bold]{addons.format_bytes(pv['needed_bytes'])}[/]   "
                  f"Free on drive: [{'green' if pv['enough_space'] else 'red'}]{free_txt}[/]")
    if not pv["enough_space"]:
        console.print("  [red]Warning: free disk space looks too low for this install.[/]")
    console.show_cursor(True)
    prompt = "Proceed with install? [Y/n]: " if pv["enough_space"] else "Free space is low. Proceed anyway? [y/N]: "
    try:
        ans = (ask(prompt) or "").strip().lower()
    except EOFError:
        ans = "n"
    ok = (ans in ("", "y", "yes")) if pv["enough_space"] else (ans in ("y", "yes"))
    if not ok:
        return "Install cancelled."
    console.print(f"Installing {len(items)} add-on{'s' if len(items) != 1 else ''} (WoW must be closed)...")
    rel_map = {it["name"]: it["release"] for it in items}
    try:
        res = installer(install, game, [it["name"] for it in items], releases=rel_map,
                        log=lambda text: console.print(escape(str(text))))
    except TypeError:
        # Backwards compatibility for test fakes that do not accept `releases=`
        res = installer(install, game, [it["name"] for it in items],
                        log=lambda text: console.print(escape(str(text))))
    parts = []
    if res["installed"]:
        parts.append("Installed: " + ", ".join(res["installed"]))
    if res["waiting"]:
        parts.append("Waiting for WoW to close: " + ", ".join(res["waiting"]))
    if res["problems"]:
        parts.append("Problems: " + "; ".join(res["problems"]))
    return " | ".join(parts) if parts else "Nothing installed."


def manage_addons_menu(console, install, st, find_games=None, catalog_fetcher=addons.catalog_or_fallback,
                       installer=addons.install_addons, updater=addons.check_and_update,
                       previewer=addons.preview_install, repairer=addons.repair_addons,
                       retirer=addons.replace_retired, uninstaller=addons.uninstall_addons,
                       keys_factory=KeyReader, ask=input, clear=fresh_screen):
    """Menu [5] / Settings [O] / --addons: inspect installed, new, missing, retired, health and ignored SpeakStone
    add-ons, and install, preset-install, repair, uninstall, update, or ignore them."""
    games_fn = find_games or (lambda: wowtext.find_games(wowtext.candidate_roots(st["wow_folder"] or None)))
    supported_games = [g for g in games_fn() if g.name in addons.SUPPORTED_GAMES]
    if not supported_games:
        clear(console)
        console.print(f"\n[{board.GOLD}]SPEAKSTONE ADD-ONS[/]")
        console.print(f"\n  [{board.AMBER}]No supported WoW game folder found (Retail or WoW Forever).[/]")
        console.print(f"  Set your WoW folder in Settings [{board.GOLD}][F][/], then open this screen again.")
        console.show_cursor(True)
        try:
            ask("\nPress Enter to go back. ")
        except EOFError:
            pass
        return
    supported_games.sort(key=lambda g: (g.name != "_retail_", g.name))
    idx = 0
    catalog, from_github = catalog_fetcher()
    # Record catalog state on visit so missing/new tracking stays up to date
    prev_state = addons.load_state(install)
    det = addons.detect_catalog_changes(supported_games, catalog, prev_state=prev_state,
                                        ignored=_setting(st, "ignored_addons", {}))
    merged = dict(prev_state)
    merged["seen_catalog"] = det["seen_catalog"]
    merged["catalog_live"] = from_github
    merged_games = dict(merged.get("games") or {})
    for gname, info in det["games"].items():
        gentry = dict(merged_games.get(gname) or {"folder": "", "updated": [], "waiting": [], "skipped": [],
                                                  "problems": [], "checked": 0})
        gentry.update(info)
        merged_games[gname] = gentry
    merged["games"] = merged_games
    with addons.exclusive(install) as held:                 # a running check saves its own, newer state
        if held:
            try:
                addons.save_state(install, merged)
            except OSError:
                pass

    note = ""
    while True:
        game = supported_games[idx]
        gname = game.name
        nice_game = wowtext.GAME_NAMES.get(gname, gname)
        base_name = addons.BASE_FOR_GAME[gname]
        inst_rows = addons.installed_addons(game)
        inst_names = {n for n, *_ in inst_rows}
        removable_rows = [(n, f, v) for n, f, v, reason in inst_rows if not reason]
        ign = addons.ignored_for(st, gname)
        avail_all = list(catalog.get(gname) or addons.KNOWN_ADDONS.get(gname, ()))
        cur_game_state = (addons.load_state(install).get("games") or {}).get(gname) or {}
        saved_new = set(cur_game_state.get("new_addons") or [])
        saved_notes = cur_game_state.get("notes") or {}
        new_list = [n for n in avail_all if n in saved_new and n not in inst_names and n not in ign]
        missing_list = [n for n in avail_all if n not in inst_names and n not in ign and n not in new_list]
        ignored_list = [n for n in avail_all if n in ign and n not in inst_names]
        pickable = new_list + missing_list
        health_issues = addons.check_health(game)
        retired_pairs = addons.detect_retired(game)
        presets = addons.PRESETS.get(gname, ())

        clear(console)
        src_note = "" if from_github else "  [dim](offline list - press [R] to refresh from GitHub)[/]"
        console.print(f"\n[{board.GOLD}]SPEAKSTONE ADD-ONS - {escape(nice_game)}[/]{src_note}")
        console.print(f"  [dim]{escape(str(game / 'Interface' / 'AddOns'))}[/]\n")

        if base_name not in inst_names and base_name not in ign:
            console.print(f"  [{board.AMBER}]! {escape(addons.friendly_name(base_name))} is not installed in {escape(nice_game)}.[/]")
            console.print("    [dim]Install it with [I] -> base, or pick a preset with [P].[/]\n")

        if health_issues:
            console.print(f"  [red]Health issues ({len(health_issues)}) - press [H] to repair:[/]")
            for iss in health_issues:
                console.print(f"    ! {escape(iss['message'])}")
            console.print("")

        if retired_pairs:
            console.print(f"  [{board.AMBER}]Retired pack(s) found - press [C] to replace:[/]")
            for old_n, reps in retired_pairs:
                rep_lbl = ", ".join(addons.friendly_name(r) for r in reps)
                console.print(f"    ! {escape(old_n)} is superseded by {escape(rep_lbl)}")
            console.print("")

        console.print(f"  [bold]Installed ({len(inst_rows)})[/]")
        if not inst_rows:
            console.print("    [dim]none[/]")
        else:
            for name, _folder, ver, reason in inst_rows:
                tag = f"[dim]({escape(reason)})[/]" if reason else f"[green]v{escape(str(ver or '?'))}[/]"
                console.print(f"    * {escape(addons.friendly_name(name))}  {tag}  [dim]{escape(name)}[/]")

        num = 1
        if new_list:
            console.print(f"\n  [{board.GREEN}]New add-ons available ({len(new_list)})[/]")
            for name in new_list:
                req = f"  [{board.AMBER}][BASE][/]" if name == base_name else ""
                console.print(f"    [{board.GOLD}][{num:2d}][/] [{board.GREEN}]NEW[/] {escape(addons.friendly_name(name))}{req}  [dim]{escape(name)}[/]")
                num += 1

        if missing_list:
            console.print(f"\n  [{board.GOLD}]Available to install ({len(missing_list)})[/]")
            for name in missing_list:
                req = f"  [{board.AMBER}][REQUIRED BASE][/]" if name == base_name else ""
                console.print(f"    [{board.GOLD}][{num:2d}][/] {escape(addons.friendly_name(name))}{req}  [dim]{escape(name)}[/]")
                num += 1
        elif not new_list:
            console.print(f"\n  [{board.GREEN}]All available SpeakStone add-ons for {escape(nice_game)} are installed (or ignored).[/]")

        if ignored_list:
            console.print(f"\n  [dim]Ignored ({len(ignored_list)}): " +
                          ", ".join(escape(addons.friendly_name(n)) for n in ignored_list) + "[/]")

        det_m = _setting(st, "detect_missing_addons", True)
        det_n = _setting(st, "detect_new_addons", True)
        auto_n = _setting(st, "auto_install_new_addons", False)
        console.print("")
        row1 = []
        if pickable:
            row1.append(f"[{board.GOLD}][I][/] Install add-on(s)")
            if presets:
                row1.append(f"[{board.GOLD}][P][/] Recommended presets")
            row1.append(f"[{board.GOLD}][X][/] Ignore add-on(s)")
        if ignored_list:
            row1.append(f"[{board.GOLD}][E][/] Unignore")
        if row1:
            console.print("  " + "   ".join(row1))
        row2 = []
        if health_issues:
            row2.append(f"[{board.GOLD}][H][/] Repair health issues")
        if retired_pairs:
            row2.append(f"[{board.GOLD}][C][/] Replace retired pack(s)")
        if removable_rows:
            row2.append(f"[{board.GOLD}][D][/] Uninstall add-on(s)")
        if saved_notes:
            row2.append(f"[{board.GOLD}][W][/] What's new")
        if row2:
            console.print("  " + "   ".join(row2))
        console.print(f"  [{board.GOLD}][U][/] Update installed add-ons now   [{board.GOLD}][R][/] Refresh list from GitHub")
        console.print(f"  [{board.GOLD}][M][/] Detect missing: [bold]{'on' if det_m else 'off'}[/]   "
                      f"[{board.GOLD}][N][/] Alert on new: [bold]{'on' if det_n else 'off'}[/]   "
                      f"[{board.GOLD}][A][/] Auto-install new: [bold]{'on' if auto_n else 'off'}[/]")
        if len(supported_games) > 1:
            other = wowtext.GAME_NAMES.get(supported_games[(idx + 1) % len(supported_games)].name, "next game")
            console.print(f"  [{board.GOLD}][G][/] Switch to {escape(other)}")
        console.print(f"  [{board.GOLD}][B][/] Back")
        if note:
            console.print(f"\n  [{board.AMBER}]{escape(note)}[/]")
            note = ""

        with keys_factory() as keys:
            k = keys.wait()

        if k in ("b", "q", "\x1b"):
            return
        elif k == "g" and len(supported_games) > 1:
            idx = (idx + 1) % len(supported_games)
        elif k == "m":
            st["detect_missing_addons"] = not det_m
        elif k == "n":
            st["detect_new_addons"] = not det_n
        elif k == "a":
            st["auto_install_new_addons"] = not auto_n
        elif k == "r":
            console.print("Refreshing add-on list from GitHub...")
            catalog, from_github = catalog_fetcher()
            prev_s = addons.load_state(install)
            det = addons.detect_catalog_changes(supported_games, catalog, prev_state=prev_s,
                                                ignored=_setting(st, "ignored_addons", {}))
            prev_s["seen_catalog"] = det["seen_catalog"]
            prev_s["catalog_live"] = from_github
            pg = dict(prev_s.get("games") or {})
            for gn, info in det["games"].items():
                ge = dict(pg.get(gn) or {"folder": "", "updated": [], "waiting": [], "skipped": [],
                                         "problems": [], "checked": 0})
                ge.update(info)
                pg[gn] = ge
            prev_s["games"] = pg
            with addons.exclusive(install, wait=addons.MENU_WAIT,
                                  on_wait=lambda text: console.print(escape(text))) as held:
                if held:
                    try:
                        addons.save_state(install, prev_s)
                    except OSError:
                        pass
            note = "Refreshed from GitHub." if from_github else "Could not reach GitHub; showing built-in list."
        elif k == "u":
            update_addons_now(console, install, st, runner=updater, wait=ask)
        elif k == "i" and pickable:
            console.show_cursor(True)
            try:
                raw = ask("Numbers to install (e.g. 1,3 or 1-4 or 'base' or 'all', blank to cancel): ")
            except EOFError:
                raw = ""
            chosen = _parse_addon_selection(raw, pickable, base_name=base_name)
            if not chosen:
                note = "Nothing selected."
                continue
            note = _confirm_and_install(console, install, game, chosen, previewer=previewer,
                                        installer=installer, ask=ask)
        elif k == "p" and presets and pickable:
            console.print(f"\n  [{board.GOLD}]Recommended presets for {escape(nice_game)}:[/]")
            for pi, (pkey, ptitle, pdesc, _members) in enumerate(presets, 1):
                want = [n for n in addons.preset_addons(gname, pkey, catalog) if n not in inst_names]
                console.print(f"    [{board.GOLD}][{pi}][/] [bold]{escape(ptitle)}[/] "
                              f"[dim]({len(want)} to install) - {escape(pdesc)}[/]")
            console.show_cursor(True)
            try:
                raw = (ask("Pick a preset number (blank to cancel): ") or "").strip()
            except EOFError:
                raw = ""
            if not raw.isdigit() or not 1 <= int(raw) <= len(presets):
                note = "Cancelled."
                continue
            pkey = presets[int(raw) - 1][0]
            want = [n for n in addons.preset_addons(gname, pkey, catalog) if n not in inst_names]
            if not want:
                note = "Everything in that preset is already installed."
                continue
            note = _confirm_and_install(console, install, game, want, previewer=previewer,
                                        installer=installer, ask=ask)
        elif k == "h" and health_issues:
            console.print(f"Repairing {len(health_issues)} health issue{'s' if len(health_issues) != 1 else ''} (WoW must be closed)...")
            res = repairer(install, game, health_issues, log=lambda text: console.print(escape(str(text))))
            parts = []
            if res["repaired"]:
                parts.append("Repaired: " + ", ".join(res["repaired"]))
            if res["waiting"]:
                parts.append("Waiting for WoW to close: " + ", ".join(res["waiting"]))
            if res["problems"]:
                parts.append("Problems: " + "; ".join(res["problems"]))
            note = " | ".join(parts) if parts else "Nothing repaired."
        elif k == "c" and retired_pairs:
            console.print("Installing replacement packs and removing retired pack(s) (WoW must be closed)...")
            res = retirer(install, game, retired_pairs, log=lambda text: console.print(escape(str(text))))
            parts = []
            if res["installed"]:
                parts.append("Installed: " + ", ".join(res["installed"]))
            if res["removed"]:
                parts.append(f"Removed: {', '.join(res['removed'])} ({addons.format_bytes(res['freed_bytes'])} freed)")
            if res["waiting"]:
                parts.append("Waiting for WoW to close: " + ", ".join(res["waiting"]))
            if res["problems"]:
                parts.append("Problems: " + "; ".join(res["problems"]))
            note = " | ".join(parts) if parts else "Nothing changed."
        elif k == "d" and removable_rows:
            console.print(f"\n  [{board.GOLD}]Installed add-ons you can uninstall:[/]")
            rm_names = []
            for ri, (aname, afolder, aver) in enumerate(removable_rows, 1):
                rm_names.append(aname)
                sz = addons.format_bytes(addons.folder_size(afolder))
                console.print(f"    [{board.GOLD}][{ri:2d}][/] {escape(addons.friendly_name(aname))}  "
                              f"[dim]v{escape(str(aver or '?'))}  ({sz})[/]")
            console.show_cursor(True)
            try:
                raw = ask("Numbers to uninstall (e.g. 2,3 or blank to cancel): ")
            except EOFError:
                raw = ""
            chosen = _parse_addon_selection(raw, rm_names, base_name=base_name)
            if not chosen:
                note = "Nothing selected."
                continue
            try:
                conf = (ask(f"Delete {len(chosen)} add-on folder(s) and add them to Ignored? [y/N]: ") or "").strip().lower()
            except EOFError:
                conf = "n"
            if conf not in ("y", "yes"):
                note = "Uninstall cancelled."
                continue
            res = uninstaller(install, game, chosen, st=st, log=lambda text: console.print(escape(str(text))))
            parts = []
            if res["removed"]:
                parts.append(f"Removed {len(res['removed'])} ({addons.format_bytes(res['freed_bytes'])} freed, added to Ignored)")
            if res["problems"]:
                parts.append("Problems: " + "; ".join(res["problems"]))
            note = " | ".join(parts) if parts else "Nothing removed."
        elif k == "w" and saved_notes:
            clear(console)
            console.print(f"\n[{board.GOLD}]WHAT'S NEW - {escape(nice_game)}[/]\n")
            for aname, info in sorted(saved_notes.items()):
                if not isinstance(info, dict) or not info.get("text"):
                    continue
                console.print(f"  [bold]{escape(addons.friendly_name(aname))}[/] [green]v{escape(str(info.get('version', '')))}[/]")
                for ln in info["text"].splitlines():
                    console.print(f"    {escape(ln)}")
                console.print("")
            console.show_cursor(True)
            try:
                ask("Press Enter to go back. ")
            except EOFError:
                pass
        elif k == "x" and pickable:
            console.show_cursor(True)
            try:
                raw = ask("Numbers to ignore (e.g. 1,3 or 'all', blank to cancel): ")
            except EOFError:
                raw = ""
            chosen = _parse_addon_selection(raw, pickable, base_name=base_name)
            if not chosen:
                note = "Nothing selected."
                continue
            addons.ignore_addons(st, gname, chosen)
            note = f"Ignored {len(chosen)} add-on{'s' if len(chosen) != 1 else ''} for {nice_game}."
        elif k == "e" and ignored_list:
            console.print("")
            for i, name in enumerate(ignored_list, 1):
                console.print(f"    [{board.GOLD}][{i:2d}][/] {escape(addons.friendly_name(name))}  [dim]{escape(name)}[/]")
            console.show_cursor(True)
            try:
                raw = ask("Numbers to unignore (e.g. 1 or 'all', blank to cancel): ")
            except EOFError:
                raw = ""
            chosen = _parse_addon_selection(raw, ignored_list, base_name=base_name)
            if not chosen:
                note = "Nothing selected."
                continue
            addons.unignore_addons(st, gname, chosen)
            note = f"Unignored {len(chosen)} add-on{'s' if len(chosen) != 1 else ''} for {nice_game}."


def show_upload_log(console, install, wait=input, n=25):
    """Settings [L]: what the WoW-text send has uploaded, newest last, with a link to each upload on the site."""
    fresh_screen(console)
    console.print(f"\n[{board.GOLD}]WOW TEXT SENT TO THE SITE[/] (last {n})")
    lines = wowtext.recent_uploads(install, n)
    if not lines:
        console.print("Nothing sent yet. The send runs every few hours in the background, or now from menu [4].")
    for line in lines:
        console.print("  " + escape(line))
    console.print(f"\n[dim]The full log: {escape(str(wowtext.upload_log_path(install)))}[/]")
    console.show_cursor(True)
    try:
        wait("Press Enter to go back to Settings. ")
    except EOFError:
        pass


def settings_menu(console, install, st, flow=None, working=lambda: False):
    ask_site_for_label(install, force=True)          # a rename on the site shows at once
    wow_lines = None                                 # looked up once per visit, and again after [F] or [R]
    while True:
        if wow_lines is None:
            wow_lines = wow_survey_view(install, st)
        fresh_screen(console)
        console.print(f"\n[{board.GOLD}]SETTINGS[/]")
        console.print(f"  [{board.GOLD}][1][/] Idle minutes before starting: [bold]{st['idle_minutes']}[/]")
        sched = f"{st['pause_from']} - {st['pause_to']}" if st["pause_from"] and st["pause_to"] else "none"
        console.print(f"  [{board.GOLD}][2][/] Daily pause (no work in this window): [bold]{sched}[/]")
        console.print(f"  [{board.GOLD}][3][/] Uninstall the service")
        console.print(f"  [{board.GOLD}][4][/] Worker label: [bold]{escape(identity.describe(install))}[/]"
                      + (f" [{board.AMBER}]({identity.NAME_HINT})[/]" if identity.name_hidden(install) else ""))
        console.print(f"  [{board.GOLD}][5][/] Workers on this card: [bold]{st['workers']}[/]")
        if st["workers"] == 1 and _setting(st, "workers_dropped_at", 0):
            console.print(f"      [{board.AMBER}]{oomguard.NOTE}[/]")
        console.print(f"  [{board.GOLD}][6][/] Remove SpeakStone Worker from this PC (deletes every downloaded file)")
        console.print(f"  [{board.GOLD}][7][/] Update automatically: [bold]{'on' if st['auto_update'] else 'off'}[/]")
        console.print(f"  [{board.GOLD}][8][/] Start making lines when the app opens: "
                      f"[bold]{'on' if st['start_on_open'] else 'off'}[/]")
        console.print(f"  [{board.GOLD}][9][/] Update now (this is version [bold]{__version__}[/])")
        console.print(f"  [{board.GOLD}][G][/] Lend my graphics card (make voice lines when idle): "
                      f"[bold]{'on' if _setting(st, 'make_lines', True) else 'off'}[/]")
        console.print(f"  [{board.GOLD}][W][/] Send my captured WoW text automatically: "
                      f"[bold]{'on' if st['send_wow_text'] else 'off'}[/]")
        console.print(f"  [{board.GOLD}][A][/] Keep my SpeakStone add-ons up to date: "
                      f"[bold]{'on' if st['update_addons'] else 'off'}[/]")
        console.print(f"  [{board.GOLD}][M][/] Detect missing SpeakStone add-ons: "
                      f"[bold]{'on' if _setting(st, 'detect_missing_addons', True) else 'off'}[/]")
        console.print(f"  [{board.GOLD}][N][/] Alert when new SpeakStone add-ons are available: "
                      f"[bold]{'on' if _setting(st, 'detect_new_addons', True) else 'off'}[/]")
        console.print(f"  [{board.GOLD}][K][/] Auto-install newly published SpeakStone add-ons: "
                      f"[bold]{'on' if _setting(st, 'auto_install_new_addons', False) else 'off'}[/]")
        console.print(f"  [{board.GOLD}][O][/] Manage SpeakStone add-ons (install, update, or ignore)")
        console.print(f"  [{board.GOLD}][U][/] Update my SpeakStone add-ons now (close WoW first)")
        console.print(f"  [{board.GOLD}][F][/] WoW folder, if it is not found by itself: "
                      f"[bold]{escape(st['wow_folder']) or 'look for it'}[/]")
        console.print(f"  [{board.GOLD}][R][/] Look at the WoW folders again")
        console.print(f"  [{board.GOLD}][L][/] Show what was sent (upload log)")
        console.print(wow_lines)                     # folder and account names are escaped in there
        console.print(f"  [{board.GOLD}][B][/] Back")
        with KeyReader() as keys:
            k = keys.wait()
        if k == "9":
            console.print("Looking for a newer version...")
            console.print(update_now(flow, working()))
            time.sleep(3)
        elif k == "8":
            st["start_on_open"] = not st["start_on_open"]
        elif k == "g":
            console.print(toggle_make_lines(st))
            time.sleep(2.5)
        elif k == "w":
            st["send_wow_text"] = not st["send_wow_text"]
        elif k == "a":
            st["update_addons"] = not st["update_addons"]
            wow_lines = None
        elif k == "m":
            st["detect_missing_addons"] = not _setting(st, "detect_missing_addons", True)
            wow_lines = None
        elif k == "n":
            st["detect_new_addons"] = not _setting(st, "detect_new_addons", True)
            wow_lines = None
        elif k == "k":
            st["auto_install_new_addons"] = not _setting(st, "auto_install_new_addons", False)
        elif k == "o":
            manage_addons_menu(console, install, st)
            wow_lines = None
        elif k == "u":
            update_addons_now(console, install, st)
            wow_lines = None
        elif k == "r":
            wow_lines = None
        elif k == "l":
            show_upload_log(console, install)
        elif k == "f":
            console.show_cursor(True)
            v = input("WoW folder (for example D:\\Games\\World of Warcraft), blank to look for it: ").strip().strip('"')
            if not v or os.path.isdir(v):
                st["wow_folder"] = v
                wow_lines = None
            else:
                console.print("That folder does not exist.")
                time.sleep(2)
        elif k == "7":
            st["auto_update"] = not st["auto_update"]
        elif k == "6":
            if remove_program(console, install):
                return "exit"
        elif k == "1":
            console.show_cursor(True)
            v = input("Minutes of no keyboard or mouse use before starting (1-240): ").strip()
            if v.isdigit() and 1 <= int(v) <= 240:
                st["idle_minutes"] = int(v)
        elif k == "2":
            console.show_cursor(True)
            v = input("Pause window as HH:MM-HH:MM (for example 18:00-23:00), blank for none: ").strip()
            m = re.match(r"^(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})$", v)
            if m and parse_hhmm(m.group(1)) is not None and parse_hhmm(m.group(2)) is not None:
                st["pause_from"], st["pause_to"] = m.group(1), m.group(2)
            elif not v:
                st["pause_from"] = st["pause_to"] = ""
        elif k == "3":
            gone = service.uninstall(data_dir=install)
            console.print(gone.sentence())
            time.sleep(1.5 if gone else 8)
        elif k == "4":
            console.print(rename_flow(console, install))
            time.sleep(2.5)
        elif k == "5":
            console.print(set_workers(console, install, st))
            time.sleep(2)
        elif k in ("b", "q", "\x1b"):
            return


def toggle_make_lines(st, gpu=None):
    """Settings [G]. Turning it on needs an NVIDIA card of 8 GB or more. -> the sentence to show."""
    if _setting(st, "make_lines", True):
        st["make_lines"] = False
        return "Making voice lines is off. A job in hand is finished first; nothing more is taken."
    gpu = gpu or firstrun.gpu_facts()
    if not gpu["ok"]:
        return gpu["why"]
    st["make_lines"] = True
    return "Making voice lines is on. Choose Start now to finish the setup (about 20 GB) if it has not run yet."


def send_wow_text_now(console, install, st, sender=wowtext.collect_and_send, wait=input):
    """Menu [4]: read the SpeakStone add-on's saved text from this PC's WoW folder and send what is new."""
    key = identity.read_key(install)
    if not key:
        console.print("This PC is not set up yet - choose Start now first.")
        time.sleep(2.5)
        return None
    console.print("Looking in your WoW folder for text the SpeakStone add-on captured "
                  "(WoW saves it when you log out or type /reload)...")
    # folder, account and site messages may hold [ ], which rich would read as markup (or fail on)
    summary = sender(install, paths.api_base(), key, st["wow_folder"], say=lambda text: console.print(escape(str(text))))
    if summary["files"]:
        console.print(f"Done: {summary['entries']} captured entries sent"
                      + (f", {summary['skipped']} already sent before" if summary["skipped"] else "") + ".")
    console.show_cursor(True)
    try:
        wait("Press Enter to go back to the menu. ")
    except EOFError:
        pass
    return summary


def rename_flow(console, install, ask=input, renamer=identity.rename):
    """Settings > 4: show the label, ask for a new one, send it to the site. Returns the sentence to show."""
    console.print(f"Worker label: {escape(identity.describe(install))}")
    if identity.name_hidden(install):
        console.print("The site lists this PC by number until you choose a name. A name you choose here is shown in "
                      "the Hall of Fame and on the network page, with the voice lines this PC made and the WoW text "
                      "it sent. Typing the current name again shows it as it is.")
    console.show_cursor(True)
    text = ask("New name (Enter to keep): ").strip()
    if not text:
        return "Kept the current name."
    name, why = identity.check_name(text)
    if not name:
        return why
    ok, msg = renamer(install, paths.api_base(), name)    # a paired second worker is shown under this name too
    return msg


def stop_all_workers(install, wait=8.0):
    group = WorkerGroup(install, 2)
    found = group.find_existing()
    if found:
        group.adopt(found)
        group.shutdown_fast(wait=wait)


def remove_program(console, install, ask=input, remover=uninstall.remove_everything, sleep=time.sleep):
    """Settings > 6. True when the user went ahead (the app then exits)."""
    gb = uninstall.folder_bytes(install) / 1e9
    console.print(f"\nThis stops the workers, removes the service and deletes [bold]{install}[/] ({gb:.1f} GB):")
    console.print("Python, the voice engine, the model files, download caches, logs, settings and this PC's worker key.")
    console.print("Running the app again later downloads everything again.")
    console.show_cursor(True)
    if ask("Type DELETE to go ahead, anything else to cancel: ").strip() != "DELETE":
        console.print("Nothing was deleted.")
        sleep(1.5)
        return False
    console.print("Deleting...")
    r = remover(install, stop_workers=lambda: stop_all_workers(install), remove_service=lambda: service.uninstall(data_dir=install))
    if r["ok"]:
        console.print(f"Done. {r['freed'] / 1e9:.1f} GB freed. You can now delete the SpeakStoneWorker program file itself.")
    else:
        console.print(f"Some files could not be deleted ({r['freed'] / 1e9:.1f} GB freed). Close other programs "
                      f"using them, then delete this folder by hand: {r['left']}")
    ask("Press Enter to close.")
    return True


def set_workers(console, install, st, gpu_reader=None, enroll_runner=None):
    """Flip between 1 and 2 workers on this card. Returns the sentence to show. 2 needs room on the card at this
    moment and a second key (kept for next time, even after switching back to 1)."""
    if st["workers"] == 2:
        oomguard.chosen(st, 1)
        return "One worker on this card. The second one stops the next time you start."
    ok, why = setup.second_worker_allowed((gpu_reader or stats.gpu_reading)())
    if not ok:
        return why
    if not setup.is_set_up(install):
        return "Finish the first-time setup first (choose Start now)."
    try:
        (enroll_runner or enroll_second_worker)(install)
    except (setup.SetupError, enroll_mod.EnrollError) as e:
        return str(e)
    oomguard.chosen(st, 2)
    return "Two workers on this card. It takes effect the next time you start."


def enroll_second_worker(install):
    api, host = paths.api_base(), socket.gethostname()

    def do_enroll(machine_name=None):
        gpu = stats.gpu_reading() or {}
        return enroll_mod.enroll(api, machine_name or host, gpu.get("name", "unknown"), gpu.get("mem_total_mib", 0),
                                 ("windows" if platform.system() == "Windows" else "linux"), worker_version(install))
    env = setup.Env(install, paths.resource_dir(), run=setup.real_run, enroll=do_enroll,
                    api_base=(api if os.environ.get("SPEAKSTONE_API_BASE") else ""), machine_name=host)
    setup.enroll_second(env)
    try:                                         # one helper with the first on the site, under the first's name
        identity.pair_second(install, api)
    except Exception:
        pass


def _enroll_env(install):
    """setup.Env for joining the queue from a running app (no downloads): the same enrolment setup does."""
    api, host = paths.api_base(), socket.gethostname()

    def do_enroll(machine_name=None):
        gpu = stats.gpu_reading() or {}
        return enroll_mod.enroll(api, machine_name or host, gpu.get("name", "unknown"), gpu.get("mem_total_mib", 0),
                                 ("windows" if platform.system() == "Windows" else "linux"), worker_version(install))
    return setup.Env(install, paths.resource_dir(), run=setup.real_run, enroll=do_enroll,
                     api_base=(api if os.environ.get("SPEAKSTONE_API_BASE") else ""), machine_name=host)


def rejoin_first(install):
    """The first worker's key was refused (rejoin.py): join the queue again, keep the name the person chose when the
    site lets the new worker have it, and pair a second worker with the new first. -> the new label."""
    old_label = identity.label_of(install)
    setup.step_enroll(_enroll_env(install))
    api = paths.api_base()
    identity.carry_name(install, api, old_label, "")      # best effort; "Worker N" names are never carried
    identity.refresh(install, api, force=True)
    try:
        identity.pair_second(install, api)
    except Exception:
        pass
    return identity.label_of(install)


def rejoin_second(install):
    setup.enroll_second(_enroll_env(install))
    try:
        identity.pair_second(install, paths.api_base())
    except Exception:
        pass
    return ""


def make_rejoiner(install, log=None):
    return rejoin_mod.Rejoiner(install, paths.api_base(), rejoin_first, rejoin_second, text_key=setup.text_key,
                               log=log or (lambda text: log_background_error(install, text)))


def pair_workers_soon(install):
    """At start, in the background: a second worker set up before 1.2.33 (or whose first got a new key) is linked to
    the first. Nothing is shown; identity.keep_pairing asks the site only when it has not already said yes, tries again
    when it cannot be reached, and leaves one line in background.log when it does not work out."""
    threading.Thread(target=lambda: identity.keep_pairing(
        install, paths.api_base(), log=lambda text: log_background_error(install, text)), daemon=True).start()


# ---------------------------------------------------------------- background mode
def hide_console():
    if sys.platform == "win32":
        try:
            import ctypes
            h = ctypes.windll.kernel32.GetConsoleWindow()
            if h:
                ctypes.windll.user32.ShowWindow(h, 0)
        except Exception:
            pass


# Exit codes the worker uses when restarting cannot help (key refused and the like): wait long, then try once more.
NO_RESTART_CODES = (3, 4, 5, 6, 7)
NO_RESTART_WAIT = 30 * 60
BUSY_WAIT = 60                  # code 6: another window holds this key; it may close in seconds, so look again soon
LATCH_CODE = 7                  # "cannot make lines": never retried by itself, only when the person acts
LATCH_RETRY_SECONDS = 6 * 3600  # a latch older than this is lifted once by itself: a site or network outage ends without anyone acting
LATCH_FILE = "CANNOT_MAKE_LINES"   # in the worker's work folder: the worker writes it on exit 7 and removes it after a job
CRASH_BACKOFF_FIRST = 30
CRASH_BACKOFF_MAX = 10 * 60


BUSY_SENTENCE = "Another SpeakStone Worker is already running with this key on this PC."
BROKEN_SENTENCE = ("Stopped: this PC could not make a single line, two jobs in a row. Nothing more is taken from the "
                   "queue. Open the log folder for the reason, then start again.")


class RestartGate:
    """Decides when ONE worker that exited may be started again, so a refused key is not retried every few seconds.
    The worker's own exit code is the only input; `clock` is injected for tests. Exit 7 ("cannot make lines") is a
    latch: until 2026-11-14 it was retried every 30 minutes by a fresh process that had forgotten the failure, so a
    broken PC took (and failed) a job every half hour for ever. The latch is the file CANNOT_MAKE_LINES in the worker's
    work folder, so it survives a service restart; only the person acting (start in the app, tray Resume, an installed
    update) removes it. `work_dir` is that folder (None in tests that have none; the latch then lives in memory)."""

    def __init__(self, clock=time.time, work_dir=None):
        self.clock = clock
        self.work_dir = work_dir
        self.until = 0.0
        self.crashes = 0
        self.seen_running = False
        self._mem_latch = False
        self._latched_at = None     # when this process saw the latch set; None for one found on disk after a restart

    @property
    def latch_path(self):
        return Path(self.work_dir) / LATCH_FILE if self.work_dir else None

    def latched(self):
        p = self.latch_path
        on_disk = bool(p and p.exists())
        if not (self._mem_latch or on_disk):
            return False
        since = self._latched_at
        if since is None and on_disk:
            try:
                since = p.stat().st_mtime       # survives a service restart (the gate's own clock is the same epoch)
            except OSError:
                since = None
        if since is not None and self.clock() - since >= LATCH_RETRY_SECONDS:
            self.release()                      # one more try; if the worker breaks again, exit 7 latches it again
            return False
        return True

    def release(self):
        """The person acted (or the latch ran out): forget every failure."""
        self._mem_latch, self.until, self.crashes, self._latched_at = False, 0.0, 0, None
        p = self.latch_path
        try:
            if p:
                p.unlink()
        except OSError:
            pass

    def blocked(self):
        return self.latched() or self.clock() < self.until

    def observe(self, running, exit_code):
        """Call once per tick with whether the worker runs and, when it does not, how its process ended."""
        if running:
            self.seen_running = True
            return
        if not self.seen_running:
            return
        self.seen_running = False
        if exit_code in (None, 0):
            self.crashes = 0
            return
        if exit_code == LATCH_CODE:
            self._latched_at = self.clock()
            p = self.latch_path
            try:
                if not p:
                    raise OSError("no folder")
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("exit 7", encoding="utf-8")
            except OSError:
                self._mem_latch = True
            return
        if exit_code == 6:
            self.until = self.clock() + BUSY_WAIT
            return
        if exit_code in NO_RESTART_CODES:
            self.until = self.clock() + NO_RESTART_WAIT
            return
        self.until = self.clock() + min(CRASH_BACKOFF_MAX, CRASH_BACKOFF_FIRST * 2 ** self.crashes)
        self.crashes += 1


class RestartGates:
    """One RestartGate per worker (by its index), so one worker's bad exit never blocks the healthy one."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.by_index = {}

    def of(self, r):
        i = getattr(r, "index", 1)
        if i not in self.by_index:
            self.by_index[i] = RestartGate(self.clock, getattr(r, "work_dir", None))
        return self.by_index[i]

    def release_all(self):
        for g in self.by_index.values():
            g.release()


def _gate_of(gate, r):
    """`gate` is a RestartGates (one gate per worker) or, for a single fake runner in tests, one RestartGate."""
    return gate.of(r) if hasattr(gate, "of") else gate


def _all_members(runner):
    return list(getattr(runner, "runners", None) or [runner])


def _active_members(runner):
    return list(getattr(runner, "active", None) or [runner])


def clear_latches(runner=None, install=None):
    """The person acted (start, Resume, an installed update): remove every CANNOT_MAKE_LINES file so the worker may
    start again. Never raises."""
    dirs = [getattr(r, "work_dir", None) for r in _all_members(runner)] if runner is not None else []
    if install:
        dirs += [Path(install) / "work", Path(install) / "work_2"]
    for d in dirs:
        try:
            if d:
                (Path(d) / LATCH_FILE).unlink()
        except OSError:
            pass


def latched_now(runner, gate=None):
    """True when an active worker is held back by exit 7 (a file or this process's own latch)."""
    for r in _active_members(runner):
        wd = getattr(r, "work_dir", None)
        if gate is not None and hasattr(gate, "of") and gate.of(r).latched():
            return True                  # asked first: a latch past LATCH_RETRY_SECONDS lifts itself here (file removed)
        try:
            if wd and (Path(wd) / LATCH_FILE).exists():
                return True
        except OSError:
            pass
    return False


def observe_gates(runner, gate):
    """Feed each worker's own gate this tick. A stop we asked for (idle ended, pause) is not a crash, whatever code a
    killed process leaves."""
    for r in _all_members(runner):
        _gate_of(gate, r).observe(r.running, 0 if r.stop_asked_at or r.running else _group_exit_code(r))


def dead_members_to_start(runner, gate):
    """Active workers of a group that are not running, whose own gate allows it and that no other program holds."""
    if not getattr(runner, "runners", None):
        return []
    out = []
    for r in runner.active:
        busy = getattr(r, "busy_elsewhere", None)
        if not r.running and not _gate_of(gate, r).blocked() and not (busy and busy()):
            out.append(r)
    return out


def revive_members(runner, gate, control=None):
    """B4: a group meant to be running but with one worker dead (the other still running) starts the dead one again
    when its own gate allows. Until 2026-11-14 only "nothing runs" counted, so a crashed second worker stayed off for
    as long as the first one ran. -> the workers started."""
    if gate is None or not getattr(runner, "runners", None) or not runner.running or runner.stop_asked_at:
        return []
    if control is not None and (control.paused or control.drain_reason):
        return []
    todo = dead_members_to_start(runner, gate)
    if todo:
        runner.start(only=todo)
        for r in todo:
            _gate_of(gate, r).seen_running = True
    return todo


def _group_exit_code(runner):
    """First non-zero exit code among the workers that have ended, else 0 (None if there is nothing to read)."""
    rs = getattr(runner, "runners", None) or [runner]
    codes = [getattr(r, "exit_code", None) for r in rs]
    bad = [c for c in codes if c not in (None, 0)]
    return bad[0] if bad else (0 if any(c == 0 for c in codes) else None)


def log_background_error(install, text):
    """One line in work/logs/background.log. Best effort: logging must never be the thing that stops the service."""
    try:
        d = Path(install) / "work" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "background.log", "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + text + "\n")
    except OSError:
        pass


BACKGROUND_LOG_MAX = 1_000_000      # above this the service log is cut down once, when the service starts
BACKGROUND_LOG_KEEP = 200_000


def trim_background_log(path, max_bytes=BACKGROUND_LOG_MAX, keep=BACKGROUND_LOG_KEEP):
    """background.log only ever grew. When it is over max_bytes keep just its last `keep` bytes (from a line start).
    Rewritten in place once per service start, never while it is being appended to. Never raises."""
    try:
        path = Path(path)
        if path.stat().st_size <= max_bytes:
            return False
        with open(path, "rb") as f:
            f.seek(-keep, os.SEEK_END)
            tail = f.read()
        nl = tail.find(b"\n")
        tail = tail[nl + 1:] if 0 <= nl < len(tail) - 1 else tail
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(tail)
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def safe_check(flow, install):
    """flow.check() for a thread: whatever goes wrong becomes one line in background.log, never a dead thread."""
    try:
        flow.check()
    except Exception as e:
        log_background_error(install, f"update check failed: {type(e).__name__}: {e}")


def background_tick(runner, st, now=None, readers=None, gate=None, control=None):
    """One decision. Returns the action taken. Pure apart from starting/stopping the worker."""
    r = readers or {}
    idle_s = (r.get("idle_seconds") or idle.idle_seconds)()
    t = time.localtime(now or time.time())
    paused = in_pause_window(t.tm_hour * 60 + t.tm_min, st["pause_from"], st["pause_to"])
    if control is not None and control.paused:
        # the tray's Pause: finish the job in hand, take no new one (nothing is handed back)
        foreign = not runner.running and _busy(runner)       # a worker started in the app window: pause it too
        if (runner.running or foreign) and control.drain_reason is None:
            if runner.running:
                runner.request_drain()
            else:
                runner.drain_foreign()
            control.drain_reason = "pause"
        runner.poll_stop()
        return "drain" if (runner.running or foreign) else "keep"
    if control is not None and control.drain_reason == "pause":      # Resume: cancel a drain that has not finished yet
        runner.clear_drain()
        control.drain_reason = None
    mode = "idle"
    if idle_s is None:                         # no idle time available: always on, at low priority
        mode, idle_s, runner.nice = "now", 0, True
    fullscreen, battery = (r.get("fullscreen") or idle.fullscreen_busy)(), (r.get("battery") or idle.on_battery)()
    action = idle.decide(mode, runner.running, idle_s, st["idle_minutes"], fullscreen, battery, paused,
                         st["block_fullscreen"], st["block_on_battery"])
    if control is not None and control.force_start_until:
        # it was working when an update restarted the program: carry on at once, even if the PC is not idle by the
        # rule. The pause window, full-screen and battery blocks still win.
        if runner.running or time.time() > control.force_start_until:
            control.force_start_until = 0.0
        elif action == "keep" and not paused and not (st["block_fullscreen"] and fullscreen) \
                and not (st["block_on_battery"] and battery):
            action = "start"
    to_start = None
    if gate is not None:
        observe_gates(runner, gate)
        if action == "start":
            if getattr(runner, "runners", None):
                to_start = dead_members_to_start(runner, gate)
                if not to_start:
                    action = "wait"
            elif _gate_of(gate, runner).blocked():
                action = "wait"
    if action == "start":
        busy = getattr(runner, "busy_elsewhere", None)
        if busy is not None and busy():
            action = "wait"                    # a worker with this key already runs (another window): never start a second
    if action == "start" and control is not None and control.drain_reason == "update":
        action = "wait"                        # the worker left so the update can go in: do not start another
    if action == "start":
        if to_start is not None:
            runner.start(only=to_start)
        else:
            runner.start()
        if control is not None:
            control.force_start_until = 0.0
        if gate is not None:                   # a refused key exits within seconds, before the next tick sees it run
            for r in (to_start if to_start is not None else [runner]):
                _gate_of(gate, r).seen_running = True
    elif action == "keep" and revive_members(runner, gate, control):
        action = "start"
    elif action == "stop":
        runner.request_stop()
    runner.poll_stop()
    if not runner.running:
        runner.stop_asked_at = 0.0
    return action


LINES_OFF = "Making voice lines is off (Settings)"


def lines_off_tick(runner, control):
    """One background turn with making lines switched off: a running worker finishes its job and leaves (nothing is
    handed back), no new one starts. The add-on updates and the WoW text run on their own thread regardless."""
    if runner.running and control.drain_reason is None:
        runner.request_drain()
        control.drain_reason = "lines_off"
    runner.poll_stop()
    if not runner.running:
        if control.drain_reason == "lines_off":
            runner.clear_drain()
            control.drain_reason = None
        control.status = LINES_OFF
    else:
        control.status = control_mod.PAUSING
    return "drain" if runner.running else "off"


def apply_worker_count(runner, st):
    """The number of workers wanted changed in the app window or the tray: apply it to the running group at once. The
    first worker is never restarted for it; a second that is no longer wanted finishes its job and leaves. Never raises."""
    try:
        want = int(st["workers"])
    except (KeyError, TypeError, ValueError):
        return False
    setter = getattr(runner, "set_count", None)
    return bool(setter and setter(want))


def _busy(runner):
    f = getattr(runner, "busy_elsewhere", None)
    return bool(f and f())


RESUME_MARKER = "update_resume.json"
RESUME_VALID_SECONDS = 5 * 60
PAUSE_FLAG = "paused_by_tray.json"


def write_resume_marker(install, now=None):
    """Just before an update swap that followed a drain: 'it was working', so the new process starts a worker at once."""
    try:
        Path(install).mkdir(parents=True, exist_ok=True)
        (Path(install) / RESUME_MARKER).write_text(json.dumps({"at": now or time.time()}), encoding="utf-8")
    except OSError:
        pass


def consume_resume_marker(install, now=None):
    """True when a marker written at most 5 minutes ago exists. The file is removed either way."""
    p = Path(install) / RESUME_MARKER
    try:
        at = float(json.loads(p.read_text(encoding="utf-8")).get("at", 0))
    except (OSError, ValueError, AttributeError, TypeError):
        at = 0.0
    try:
        p.unlink()
    except OSError:
        pass
    return bool(at) and 0 <= (now or time.time()) - at <= RESUME_VALID_SECONDS


def clear_resume_marker(install):
    try:
        (Path(install) / RESUME_MARKER).unlink()
    except OSError:
        pass


def write_pause_flag(install, pid=None):
    try:
        (Path(install) / PAUSE_FLAG).write_text(json.dumps({"pid": pid or os.getpid()}), encoding="utf-8")
    except OSError:
        pass


def clear_pause_flag(install):
    try:
        (Path(install) / PAUSE_FLAG).unlink()
    except OSError:
        pass


def pause_active(install, st, now=None, alive=locking.pid_alive):
    """(active, until) for a pause set from the tray: a timed one still running (saved in the settings) or an 'until I
    resume' one whose service process is still alive. Read by an app window that is opening."""
    now = now or time.time()
    until = _setting(st, "paused_until", 0) or 0
    if until > now:
        return True, until
    try:
        pid = json.loads((Path(install) / PAUSE_FLAG).read_text(encoding="utf-8")).get("pid")
    except (OSError, ValueError, AttributeError):
        return False, None
    return (True, None) if pid and alive(pid) else (False, None)


def _setting(st, key, default=None):
    try:
        return st[key]
    except KeyError:
        return default


def interactive_command():
    """[program, args] that opens the normal menu: the exe itself, or `python -m speakstone_worker` from source."""
    return [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "speakstone_worker"]


def follow_installed_update(flow, runner, watching, state, clock=time.time, every=15):
    """Board and menu: when another copy of the program (the service) has already installed a newer version, this
    window restarts as it. Our own worker first finishes the job in hand; a worker that belongs to the service is
    left alone. `state` is a dict kept by the caller. Does not return when it restarted."""
    if not flow or update.disabled() or clock() - state.get("looked", 0) < every:
        return False
    state["looked"] = clock()
    if not flow.replaced():
        return False
    if runner is not None and runner.running and not watching:
        if not state.get("draining"):
            runner.request_drain()
            state["draining"] = True
            flow.log("a newer version is installed; restarting after the job in hand")
        return False
    clear_latches(runner)                       # a newer version is being installed: let the worker try again
    return flow.restart_as_installed()


def service_follow_step(flow, runner, state, install, note=None):
    """The background service's side of follow_installed_update: when the app WINDOW installed a newer version, the
    service (and its tray icon) restarts as it. Until 1.2.9 only a window followed the service, never the other way
    round, so the tray went on showing and running the old version (seen 2026-11-13). The service's own worker first
    finishes its job and is started again by the new process; a worker that belongs to the window is left alone.
    Does not return when it restarted."""
    resume = bool(state.get("draining")) and not runner.running
    if resume:
        write_resume_marker(install)                 # the restarted service starts a worker at once
    try:
        done = follow_installed_update(flow, runner, False, state)
    except SystemExit:
        if note is not None:
            note.updating = True
        raise
    if resume and not done:
        clear_resume_marker(install)
    return done


DRAIN_LIMIT = 30 * 60           # how long an update waits for the job in hand before giving up for this round


UPDATE_FILE = "UPDATE_REQUIRED"          # the worker writes it when the site says this version is too old (net_worker.py)


def take_update_request(runner):
    """Did a worker leave an UPDATE_REQUIRED note (the site gives this version no work)? The note is removed.
    Never raises; a runner without work folders (tests, nothing started) answers False."""
    found = False
    for r in (getattr(runner, "runners", None) or [runner]):
        work = getattr(r, "work_dir", None)
        if not work:
            continue
        try:
            note = Path(work) / UPDATE_FILE
            if note.exists():
                note.unlink()
                found = True
        except OSError:
            pass
    return found


def update_step(flow, control, st, runner, clock=time.time, drain_limit=DRAIN_LIMIT, allow=True):
    """Update work for the background loop and the live board. Look every 6 hours (or when asked). When one may be
    installed: (1) download and prove the new file first, (2) ask a running worker to finish its job and leave, no
    job is cut short, (3) when it has gone, swap and restart. After `drain_limit` of waiting the round is given up,
    the worker keeps going and it is tried again at the next check. A successful swap does not return.
    Returns True when a swap was tried."""
    if update.disabled():
        return False
    asked = control.take_check()
    if take_update_request(runner):                # the site will give this version no work: look for the update now
        flow.log("the queue needs a newer version of this program; looking for the update now")
        asked = True
    if asked:
        flow.forced = True
        flow.next_check = 0.0
    if flow.due():
        flow.check()
        control.update_version = flow.version
    if not flow.release or not allow or not (_setting(st, "auto_update", True) or flow.forced):
        return False
    ok, why = flow.can_apply()
    if not ok:
        if flow.forced:
            flow.log(f"update {flow.version} not installed here: {why}")
            flow.forced = False
        return False
    if flow.staged is None or not Path(flow.staged).exists():
        control.status = control_mod.UPDATING
        if flow.prepare():                                  # failed: nothing was stopped
            control.update_version = flow.version
            return False
    # A worker started from the app window is not ours (`running` is False) but is just as busy. Until 1.2.17 the
    # service did not wait for it and swapped the program under a job in hand (found 2026-11-14).
    foreign = not runner.running and _busy(runner)
    if runner.running or foreign:
        if control.drain_reason != "update":
            if foreign:
                runner.drain_foreign()
            else:
                runner.request_drain()
            control.drain_reason, control.drain_since = "update", clock()
            control.drain_foreign = foreign
            flow.log(f"update {flow.version} is ready; waiting for the job in hand to finish"
                     + (" (a worker started from the app window)" if foreign else ""))
        elif clock() - control.drain_since > drain_limit:
            runner.clear_drain()
            control.drain_reason = None
            flow.log(f"update {flow.version}: the job did not finish in time, trying again later")
            flow.give_up()
            control.update_version = None
        return False
    # the window's worker is the window's to start again, so no resume marker for it
    was_working = control.drain_reason == "update" and not getattr(control, "drain_foreign", False)
    control.drain_reason = None
    control.drain_foreign = False
    control.status = control_mod.UPDATING
    flow.log(f"update {flow.version}: restarting as the new version")
    clear_latches(runner)                       # the new version may fix what stopped the worker
    if was_working and flow.before_swap:
        flow.before_swap()                      # the restarted service starts a worker at once
    note = flow.apply()
    if was_working and flow.swap_failed:
        flow.swap_failed()                      # still here: the swap did not happen, so no resume marker
    flow.forced = False
    flow.log(note)
    control.update_version = flow.version
    return True


def make_tray_actions(install, control, st, flow, open_board=tray_mod.open_board, open_folder=tray_mod.open_folder):
    def toggle(key):
        def run():
            reload = getattr(st, "reload", None)
            if reload:
                reload()
            st[key] = not st[key]
        return run

    def logs():
        d = Path(install) / "work" / "logs"
        d.mkdir(parents=True, exist_ok=True)
        open_folder(d)
    def pause_for(minutes):
        def run():
            until = time.time() + minutes * 60 if minutes else None
            control.pause(until)
            st["paused_until"] = until or 0          # a timed pause is kept, so it survives a restart or an update
            if until is None and install:
                write_pause_flag(install)            # so an app window that opens knows (only while this service runs)
        return run

    def resume():
        control.set_paused(False)
        st["paused_until"] = 0
        if install:
            clear_pause_flag(install)
            clear_latches(install=install)       # also lets a worker that "could not make lines" start again
    acts = {k: pause_for(m) for k, _label, m in tray_mod.PAUSE_CHOICES}
    return {**acts, "resume": resume,
            "block_fullscreen": toggle("block_fullscreen"), "block_on_battery": toggle("block_on_battery"),
            "auto_update": toggle("auto_update"), "board": lambda: open_board(interactive_command()),
            "addons": lambda: open_board(interactive_command() + ["--addons"]),
            "check": control.request_check, "update_now": control.request_check, "logs": logs,
            "quit": control.request_quit}


def tray_state_reader(control, st, install=""):
    def read():
        alert = ""
        if install:
            try:
                alert = addons.addon_alerts(install, st)["summary"]
            except Exception:
                alert = ""
        return {"status": control.status, "paused": control.paused, "paused_until": control.paused_until,
                "label": identity.label_of(install),
                "settings": {k: _setting(st, k) for k, _ in tray_mod.TOGGLES},
                "update_version": control.update_version,
                "addon_alert": alert}
    return read


def restore_pause(control, st, now=None):
    """At start: a timed pause still running is picked up again; an expired one is cleared."""
    now = now or time.time()
    until = _setting(st, "paused_until", 0) or 0
    if until > now:
        control.pause(until)
    elif until:
        st["paused_until"] = 0


def pause_expiry_step(control, st, now=None):
    """A timed pause ends by itself; the next tick then lets the worker start again."""
    if control.pause_expired(now or time.time()):
        control.set_paused(False)
        st["paused_until"] = 0
        return True
    return False


class ExitNote:
    """Why the background mode ended, written once to background.log. Set the first reason that applies; `write` is
    safe to call from a signal handler or the console-close handler and never raises."""

    def __init__(self, install, version=__version__):
        self.install, self.version, self.reason, self.done, self.updating = install, version, None, False, False

    def set(self, reason):
        if self.reason is None:
            self.reason = reason

    def write(self):
        if self.done:
            return
        self.done = True
        try:
            log_background_error(self.install, f"background {self.version} ended: {self.reason or 'unknown'}")
        except Exception:
            pass


_SUMMARY_MEMO = {}
SUMMARY_MEMO_SECONDS = 2.0


def _log_summaries(install, workers=1, now=None):
    """One summary per worker log folder. The background loop asks for the running state, the job's lines and the idle
    reason one after another; each used to read and summarize every log again, so the answer is kept until a log
    changes (or, with no `now` given, for SUMMARY_MEMO_SECONDS)."""
    dirs = [Path(install) / "work" / "logs"] + ([Path(install) / "work_2" / "logs"] if workers == 2 else [])
    stamp = []
    for d in dirs:
        try:
            for f in sorted(d.glob("worker_*.log"))[-3:]:
                st = f.stat()
                stamp.append((str(f), st.st_size, st.st_mtime_ns))
        except OSError:
            pass
    t = time.time() if now is None else now
    key = (str(install), workers, tuple(stamp), now)
    hit = _SUMMARY_MEMO.get("last")
    if hit and hit[0] == key and (now is not None or 0 <= t - hit[1] < SUMMARY_MEMO_SECONDS):
        return hit[2]
    sums = [stats.summarize(stats.read_events(d), t) for d in dirs]
    _SUMMARY_MEMO["last"] = (key, t, sums)
    return sums


def job_lines_now(install, workers=1, now=None):
    """Lines in the job the log shows in hand (0 when none): the tray's line for a worker started in the app window."""
    try:
        s = stats.merge_summaries(_log_summaries(install, workers, now))
        return int(s.get("job_lines", 0)) if s.get("making") else 0
    except Exception:
        return 0


def job_running_now(install, workers=1, now=None):
    """True when the log shows a claimed job that has not finished (drives the tray's 'Working' line)."""
    try:
        return any(s["making"] for s in _log_summaries(install, workers, now))
    except Exception:
        return False


def idle_reason_now(install, workers=1, now=None):
    """Why the log shows the worker idle (yield, vram, update_required, none), or None when it is not idle."""
    try:
        return stats.merge_summaries(_log_summaries(install, workers, now)).get("idle_reason")
    except Exception:
        return None


def other_background(install, me=None, alive=locking.pid_alive, table=None, sleep=time.sleep, wait=15.0):
    """pid of ANOTHER background program that is running for this data folder, or None. Two were seen at once on the
    owner's PC (2026-11-14): the first took 40 seconds to show its tray icon, "install" was chosen again, and a second
    copy started beside it with a second icon. A copy that is just leaving (an update or a restart hands over to us)
    is given `wait` seconds to go. Windows reuses process numbers, so the number must also belong to this program.
    Never raises."""
    try:
        me = os.getpid() if me is None else me
        end = time.monotonic() + wait
        while True:
            pid = service.background_pid(install)
            if not pid or pid == me or not alive(pid):
                return None
            if sys.platform == "win32" or table is not None:
                t = update._process_table() if table is None else table
                mine = (t.get(me) or (None, ""))[1].lower()
                theirs = (t.get(pid) or (None, ""))[1].lower()
                if t and mine and theirs != mine:
                    return None                      # the number now belongs to some other program
            if time.monotonic() >= end:
                return pid
            sleep(1.0)
    except Exception:
        return None


def background(install, st, flow=None, tray_start=tray_mod.start, making=job_running_now, other=None):
    """The service. Whatever ends it, one line in background.log says why (a hard kill cannot be logged)."""
    there = (other or other_background)(install)
    if there:
        log_background_error(install, f"a background program is already running (process {there}); not starting a second")
        return 0
    note = ExitNote(install)
    trim_background_log(Path(install) / "work" / "logs" / "background.log")
    log_background_error(install, f"background {__version__} started")
    write_background_pid(install)
    try:
        code = _background(install, st, note, flow, tray_start, making)
        note.set("setup not finished" if code == 2 else "stopped")
        return code
    except SystemExit as e:
        note.set("update (restarting as the new version)" if note.updating else f"exit {e.code} (task ended / signal)")
        raise
    except BaseException as e:
        note.set(f"error: {type(e).__name__}: {e}")
        raise
    finally:
        note.write()
        drop_background_pid(install)


def wake_service(install, installed=None, running=None, start=None, log=None):
    """Opening the window brings the background service back when it is installed but not running. The tray's
    "Quit" stops the service until the next sign-in; a person who then opened the app had a working program and no
    tray icon, and no service to carry on once the window was closed (owner, 2026-11-14). -> True when it asked the
    service to start. Never raises."""
    try:
        if os.environ.get("SSW_NO_SERVICE_WAKE") and start is None:     # tests: never touch the real service
            return False
        if not (installed or service.is_installed)():
            return False
        if (running or service.background_running)(install):
            return False
        ok = bool((start or service.start)())
        (log or (lambda text: log_background_error(install, text)))(
            "the service was installed but not running; started it" if ok else
            "the service was installed but not running, and could not be started")
        return ok
    except Exception:
        return False


def write_background_pid(install):
    """So that "remove the service" can tell whether this program is still running. Best effort."""
    try:
        Path(install).mkdir(parents=True, exist_ok=True)
        (Path(install) / service.BACKGROUND_PID).write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def drop_background_pid(install):
    """Only our own number: a restart after an update may already have written its own."""
    p = Path(install) / service.BACKGROUND_PID
    try:
        if p.read_text(encoding="utf-8").strip() == str(os.getpid()):
            p.unlink()
    except OSError:
        pass


def take_quit_request(install, control):
    """service.uninstall() writes QUIT_SERVICE in the data folder (Scheduled Task removal does not end this program).
    Found: quit exactly as the tray's Quit does (the worker hands its job back), and delete the file. -> True if found."""
    p = Path(install) / service.QUIT_FILE
    try:
        if not p.exists():
            return False
        p.unlink()
    except OSError:
        pass
    control.request_quit()
    return True


def _background(install, st, note, flow, tray_start, making, job_lines=None, idle_reason=None):
    job_lines = job_lines or job_lines_now
    idle_reason = idle_reason or idle_reason_now
    hide_console()
    set_title(window_title("background"))
    lines_on = _setting(st, "make_lines", True)
    if lines_on and setup.is_set_up(install) and not setup.extras_cached(install):
        setup.forget_extras(install)
        try:
            setup.run_setup(setup.Env(install, paths.resource_dir(), run=setup.real_run), only=("extras",))
        except setup.SetupError:
            return 2
    if lines_on and not setup.is_set_up(install):
        return 2
    if setup.worker_files_ok(install) or setup.is_set_up(install):
        setup.sync_worker_files(install, paths.resource_dir())
    log = lambda text: log_background_error(install, text)
    tray_box = [None]
    # Settings [W]: send the add-on's captured text from WoW now and then (does nothing while the setting is off).
    # Settings [A]/[M]/[N]: before each look, update installed SpeakStone add-ons and check for missing/new add-ons
    # when due (updates run first, so the send rewrites WorkerReceipt.lua after an update put back the empty shipped copy).
    wowtext.start_auto(
        install, st, paths.api_base, lambda: identity.read_key(install), log=log,
        before=lambda: addons.maybe_update(
            install, st, log=log,
            on_alert=lambda msg: tray_box[0].notify(msg, "SpeakStone Add-ons") if tray_box[0] else None,
        ),
    )
    flow = flow or update.UpdateFlow(log=log, app_exe=paths.app_exe())
    flow.args = ["--background"]               # after an update the new process carries on as the service
    update.cleanup_old(flow.exe)
    control = control_mod.Control()
    clear_pause_flag(install)                    # an 'until I resume' pause does not outlive the service process
    restore_pause(control, st)
    if consume_resume_marker(install):           # an update restarted us while a worker was making lines
        control.force_start_until = time.time() + RESUME_VALID_SECONDS
        log("restarted after an update; starting the worker at once")
    flow.before_swap = lambda: write_resume_marker(install)
    flow.swap_failed = lambda: clear_resume_marker(install)
    runner = WorkerGroup(install, st["workers"])

    def on_close():                              # console closed, log-off, shutdown, SIGTERM/SIGBREAK/SIGHUP
        note.set("task ended / signal")
        note.write()                             # now: the process may be ended within seconds
        runner.shutdown_fast()
    install_close_handlers(on_close)
    gate = RestartGates()
    rejoiner = make_rejoiner(install, log)        # a key the site turned off after 30 idle days: join again (rejoin.py)
    key_memo = {}
    guard = oomguard.Guard(install)               # two workers on a card without room for them: one (oomguard.py)
    follow = {"looked": time.time()}
    tray = tray_start(__version__, tray_state_reader(control, st, install), make_tray_actions(install, control, st, flow),
                      paths.assets_dir() / "icon.png", log)
    tray_box[0] = tray
    pair_workers_soon(install)
    last_making, making_now, next_label, lines_now, reason_now = 0.0, False, 0.0, 0, None
    try:
        while not control.quit:
            try:
                if take_quit_request(install, control):
                    note.set("service removed")
                    log("the service was removed: quitting")
                    break
                reload = getattr(st, "reload", None)
                if reload:
                    reload()
                apply_worker_count(runner, st)
                if guard.step(runner, st):
                    log(oomguard.NOTE)
                    if tray:
                        tray.notify(oomguard.NOTE)
                if time.time() >= next_label:         # the label for the tray: once a day, every 30 minutes while unknown
                    next_label = time.time() + (identity.REFRESH_SECONDS if worker_label(install) else identity.RETRY_SECONDS)
                    ask_site_for_label(install)
                pause_expiry_step(control, st)
                lines_on = _setting(st, "make_lines", True)
                if lines_on and control.drain_reason == "lines_off":     # turned on again before the job ended
                    runner.clear_drain()
                    control.drain_reason = None
                if lines_on:
                    rejoin_mod.note_running(install, runner, key_memo)
                    if not control.paused:
                        rejoiner.step(runner)
                    if rejoiner.take_rejoined():            # a new key: the 30-minute wait after "key refused" is over
                        gate.release_all()
                        clear_latches(runner, install)
                    background_tick(runner, st, gate=gate, control=control)    # first: claim at once when the rules allow
                else:                                   # Settings [G] off: finish a job in hand, take no new one
                    lines_off_tick(runner, control)
                foreign = not runner.running and _busy(runner)      # making lines, but started in the app window
                service_follow_step(flow, runner, follow, install, note)     # the window updated the program: follow it
                try:
                    if not follow.get("draining"):
                        update_step(flow, control, st, runner, allow=not foreign)
                except SystemExit:                  # a swap on Windows ends the process this way
                    note.updating = True
                    raise
                if (runner.running or foreign) and time.time() - last_making > 10:
                    making_now, last_making = making(install, st["workers"]), time.time()
                    lines_now = job_lines(install, st["workers"]) if foreign else 0
                    reason_now = idle_reason(install, st["workers"]) if not making_now else None
                if lines_on:                            # off: lines_off_tick has set the status
                    control.status = control_mod.status_for(runner.running or foreign, making_now and (runner.running or foreign),
                                                            control.paused, drain=control.drain_reason,
                                                            until=control.paused_until, foreign=foreign, lines=lines_now,
                                                            idle_reason=reason_now,
                                                            broken=BROKEN_SENTENCE if latched_now(runner, gate) else
                                                            (rejoin_mod.REFUSED_TRAY if rejoiner.state in ("refused", "failed")
                                                             else None))
            except Exception as e:                  # one odd tick must not end the service
                log(f"tick failed: {type(e).__name__}: {e}")
            time.sleep(5)
    except KeyboardInterrupt:
        note.set("interrupted (Ctrl+C)")
    finally:
        if control.quit:
            note.set("quit from the tray")
        clear_pause_flag(install)
        if tray:
            tray.stop()
        if runner.running:
            runner.stop_and_wait()
    return 0


# ---------------------------------------------------------------- main
def auto_start_wanted(menu, start, st, install, is_set_up=None, read_key=None):
    """A plain start (no arguments) on a finished setup that has a key goes straight to making lines. --menu or the
    Settings toggle turns it off; --start is its own explicit request."""
    if menu or start or not _setting(st, "start_on_open", True) or not _setting(st, "make_lines", True):
        return False
    return bool((is_set_up or setup.is_set_up)(install) and (read_key or identity.read_key)(install))


def no_error_boxes():
    """Windows only: a crashing program must not open a modal error box nobody is there to click (the job would sit
    behind it for ever). Children inherit the setting. Never raises."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX
        ctypes.windll.kernel32.SetErrorMode(0x0001 | 0x0002 | 0x8000)
    except Exception:
        pass


def trust_bundled_certificates(ssl_module=None, where=None):
    """Windows hands Python only the certificates it already has in its store, and fetches missing ones lazily for
    browsers but not for us: on some PCs every other connection to the release page failed with "unable to get issuer
    certificate", so the program could not update (seen 2026-11-13). Every HTTPS connection this process makes now
    trusts the system store AND the certificate list shipped with the program. Nothing is trusted less than before.
    -> True when the list was added. Never raises."""
    try:
        import ssl as _ssl
        ssl_module = ssl_module or _ssl
        if where is None:
            import certifi
            where = certifi.where()
        make = ssl_module.create_default_context

        def context(*a, **kw):
            ctx = make(*a, **kw)
            try:
                ctx.load_verify_locations(cafile=where)
            except Exception:
                pass
            return ctx
        ssl_module._create_default_https_context = context
        return True
    except Exception:
        return False


def main(argv=None):
    no_error_boxes()
    trust_bundled_certificates()
    ap = argparse.ArgumentParser(prog="speakstone_worker", description=APP_NAME)
    ap.add_argument("--background", action="store_true", help="run when the PC is idle (used by the service)")
    ap.add_argument("--start", action="store_true", help="skip the menu and start now")
    ap.add_argument("--menu", action="store_true", help="open the menu without starting")
    ap.add_argument("--addons", action="store_true", help="open the SpeakStone add-ons manager")
    ap.add_argument("--version", action="store_true")
    a = ap.parse_args(argv)
    if a.version:
        print(f"{APP_NAME} {__version__}")
        return 0
    install, st = paths.data_dir(), Settings()
    if a.background:
        if update.heal_spinning_host(["--background"]):      # started by an old version's restart: see update.py
            log_background_error(install, "the hidden console host was using a whole processor core; restarted the service cleanly")
            return 0
        return background(install, st)
    console = make_console()
    set_title(window_title())
    threading.Thread(target=lambda: wake_service(install), daemon=True).start()
    flow = update.UpdateFlow(log=lambda text: log_background_error(install, text), app_exe=paths.app_exe(), args=[])
    flow.say = lambda text: console.print(escape(text))     # this window says the new one is coming, then waits for it
    update.cleanup_old(flow.exe)
    looker = None
    labeller = threading.Thread(target=lambda: identity.refresh(install, paths.api_base()), daemon=True)
    labeller.start()                                   # the worker's label, when it is not known yet
    pair_workers_soon(install)
    if not update.disabled():                          # a short, silent look in the background; never blocks the menu
        looker = threading.Thread(target=lambda: safe_check(flow, install), daemon=True)
        looker.start()
    if firstrun.wanted(st, setup.is_set_up(install)):      # a new PC: pick the jobs before anything is downloaded
        fresh_screen(console)
        console.print("Looking at this PC's graphics card...")
        picked = firstrun.run(console, st, KeyReader, clear=fresh_screen)
        if picked.get("update_addons"):
            firstrun.offer_initial_install(console, install, st, KeyReader,
                                           open_manager=manage_addons_menu, clear=fresh_screen)
    else:
        picked = None
    auto_tried = False
    keep = {"runner": None}                            # the worker a window keeps while the menu is showing
    # a plain start on a finished setup with a key goes straight to making lines; --menu or the setting turns it off
    auto = auto_start_wanted(a.menu or a.addons, a.start, st, install)
    first = a.start or auto                            # the first start respects a pause set from the tray
    try:
        choice = "5" if a.addons else ("1" if (a.start or auto) else None)
        if picked is not None and not a.menu and not a.addons:  # straight on with what was chosen in the first-start menu
            choice = firstrun.next_choice(picked, service.is_installed())
        while True:
            if choice is None:
                if looker:
                    looker.join(1.5)                   # the first menu waits a moment for the answer, no longer
                    labeller.join(0.5)
                    looker = None
                working = keep["runner"] is not None and keep["runner"].running
                if flow.release and not auto_tried and st["auto_update"] and flow.can_apply()[0] and not working:
                    auto_tried = True
                    console.print(f"Updating to {flow.version}...")
                    console.print(flow.apply())        # does not return when it worked
                    time.sleep(2)
                fresh_screen(console)
                try:
                    addon_alert = addons.addon_alerts(install, st)["summary"]
                except Exception:
                    addon_alert = ""
                console.print(board.menu_panel(service.is_installed(), flow.version, worker_label(install), addon_alert,
                                               identity.NAME_HINT if identity.name_hidden(install) else ""))
                with KeyReader() as keys:
                    choice = keys.wait()
            if choice == "u" and flow.release:
                if keep["runner"] is not None and keep["runner"].running:
                    console.print("Open the board: it updates after the job in hand.")
                else:
                    console.print(flow.apply())
                time.sleep(2.5)
            elif choice == "1":
                if start_now(console, install, st, flow, keep=keep, respect_pause=first) == "exit":
                    return 0
                first = False
            elif choice == "2":
                if service.is_installed():
                    gone = service.uninstall(data_dir=install)
                    console.print(gone.sentence("Could not remove the service."))
                    if not gone:
                        time.sleep(8)                    # the explanation is long: give it time to be read
                elif ensure_setup(console, install, st):
                    if _setting(st, "make_lines", True):
                        add_wanted_second_worker(console, install, st)
                    ok = service.install(install)
                    console.print(ok.sentence(st["idle_minutes"]) if hasattr(ok, "sentence") else (
                        f"Installed. It starts when your PC has been idle for {st['idle_minutes']} minutes." if ok else
                        "Could not install the service (the program could not be copied into its own folder, "
                        "or the task was refused)."))
                    if not ok:
                        time.sleep(6)                    # the explanation is long: give it time to be read
                time.sleep(2)
            elif choice == "3":
                if settings_menu(console, install, st, flow,
                                 lambda: keep["runner"] is not None and keep["runner"].running) == "exit":
                    return 0
            elif choice == "4":
                send_wow_text_now(console, install, st)
            elif choice == "5":
                try:
                    manage_addons_menu(console, install, st)
                except Exception as e:
                    import traceback
                    log_background_error(install, f"add-ons manager failed: {traceback.format_exc().strip()}")
                    console.print(f"\n[{board.AMBER}]Add-ons manager hit an error ({type(e).__name__}: {escape(str(e)[:160])}).[/]")
                    console.print("[dim]Details were saved to work/logs/background.log.[/]")
                    console.show_cursor(True)
                    try:
                        input("Press Enter to go back to the menu. ")
                    except EOFError:
                        pass
            elif choice in ("q", "\x1b"):
                return 0
            choice = None
    except KeyboardInterrupt:
        return 0
    finally:
        kept = keep["runner"]
        if kept is not None and kept.running:          # leaving the app stops the worker this window started
            console.print("Giving the current job back before stopping...")
            kept.stop_and_wait()
