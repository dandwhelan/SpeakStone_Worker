"""Two workers on a card that keeps running out of memory go back to one by themselves (2026-12-22: one 16 GB PC failed
60 of 116 jobs with two)."""
import time

import pytest

from speakstone_worker import board, cli, oomguard
from speakstone_worker.settings import Settings
from test_a1216_restart import make_group
from test_cli import plain, sample_state

NOW = 1_797_900_000.0


def log(install, work, *events):
    """events: (seconds before NOW, 'name job=.. k=v')"""
    d = install / work / "logs"
    d.mkdir(parents=True, exist_ok=True)
    for ago, text in events:
        t = time.gmtime(NOW - ago)
        with open(d / f"worker_{time.strftime('%Y-%m-%d', t)}.log", "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', t)} {text}\n")


def oom(job, ago=600):
    return ago, f"oom job={job} run=1 todo=4"


@pytest.fixture
def two(tmp_path):
    g, _ = make_group(tmp_path, 2)
    g.start()
    st = Settings(tmp_path / "cli.json")
    st["workers"] = 2
    return tmp_path, g, st, oomguard.Guard(tmp_path, clock=lambda: NOW)


def test_three_jobs_out_of_memory_leave_one_worker(two):
    install, g, st, guard = two
    log(install, "work", oom("a"), oom("b"))
    log(install, "work_2", oom("c"))
    assert guard.step(g, st) is True
    assert g.count == 1 and g.runners[0].running
    assert (g.runners[1].work_dir / "STOP_AFTER_JOB").exists()              # it finishes the job in hand
    assert not (g.runners[0].work_dir / "STOP_AFTER_JOB").exists()
    saved = Settings(install / "cli.json")                                  # kept for the next start
    assert saved["workers"] == 1 and saved["workers_dropped_at"] == NOW
    assert guard.step(g, st) is False                                       # said once


@pytest.mark.parametrize("first, second", [
    ([oom("a"), oom("b")], [(60, "claim job=x lines=3")]),                                    # two jobs: bad luck
    ([oom("a"), oom("a", 500), (400, "fail job=a reason=gpu_oom")], [oom("a")]),              # one very long job
    ([oom("a"), oom("b"), oom("c", 7 * 3600)], [(60, "claim job=x lines=3")]),                # too long ago
    ([oom("a"), oom("b"), oom("c")], []),                                                     # it ran alone
    ([(60, f"fail job={j} reason=line_failed") for j in "abc"], [(60, "claim job=x lines=3")]),    # another fault
])
def test_two_workers_stay_two(two, first, second):
    install, g, st, guard = two
    log(install, "work", *first)
    log(install, "work_2", *second)
    assert guard.step(g, st) is False
    assert g.count == 2 and st["workers"] == 2


def test_choosing_two_again_counts_from_then(two):
    install, g, st, guard = two
    log(install, "work", oom("a"), oom("b"), oom("c"))
    log(install, "work_2", (60, "claim job=x lines=3"))
    oomguard.chosen(st, 2, now=NOW - 300)
    assert guard.step(g, st) is False and st["workers"] == 2
    log(install, "work_2", oom("d", 200), oom("e", 150), oom("f", 100))
    guard.next = 0
    assert guard.step(g, st) is True and st["workers"] == 1


def test_it_leaves_workers_of_another_program_alone(two):
    install, _, st, guard = two
    log(install, "work", oom("a"), oom("b"))
    log(install, "work_2", oom("c"))
    idle, _ = make_group(install, 2)                                        # nothing started here
    assert guard.step(idle, st) is False and st["workers"] == 2


def test_the_board_says_why_for_a_day(tmp_path):
    st = Settings(tmp_path / "cli.json")
    assert oomguard.note(st) is None and oomguard.note({"workers": 1}) is None
    st["workers_dropped_at"] = NOW
    s = sample_state()
    s["workers_note"] = oomguard.note(st, NOW + 60)
    out = plain(board.render_board(s), width=140)
    assert oomguard.NOTE in out and "Settings [5]" in out and "[P]" in out and "stop and exit" in out
    assert oomguard.note(st, NOW + 25 * 3600) is None
    oomguard.chosen(st, 2, now=NOW)
    assert oomguard.note(st, NOW + 60) is None and st["workers"] == 2


def test_the_service_says_it_once_in_the_tray(tmp_path, monkeypatch):
    from speakstone_worker import setup
    for name, value in (("hide_console", lambda: None), ("set_title", lambda t: None),
                        ("install_close_handlers", lambda f: None)):
        monkeypatch.setattr(cli, name, value)
    monkeypatch.setattr(setup, "is_set_up", lambda i: True)
    monkeypatch.setattr(setup, "extras_cached", lambda i: True)
    monkeypatch.setattr(setup, "sync_worker_files", lambda *a: None)
    monkeypatch.setattr(cli.time, "sleep", lambda s: None)
    g, _ = make_group(tmp_path, 2)
    g.start()
    monkeypatch.setattr(cli, "WorkerGroup", lambda install, n: g)
    monkeypatch.setattr(oomguard, "oom_jobs", lambda install, since: ({"a", "b", "c"}, True))
    said, ticks, actions = [], [], {}

    def tray_start(version, get_state, acts, icon, log):
        actions.update(acts)
        return type("T", (), {"stop": lambda self: None, "notify": lambda self, m, t=None: said.append(m)})()

    def tick(runner, st, gate=None, control=None):
        ticks.append(runner.count)
        if len(ticks) == 3:
            actions["quit"]()

    monkeypatch.setattr(cli, "background_tick", tick)
    monkeypatch.setattr(g, "stop_and_wait", lambda *a, **k: None)
    flow = type("F", (), {"exe": None, "args": [], "version": None})()
    monkeypatch.setattr(cli.update, "cleanup_old", lambda exe: None)
    monkeypatch.setattr(cli, "update_step", lambda *a, **k: False)
    monkeypatch.setattr(cli, "service_follow_step", lambda *a, **k: None)
    st = {"workers": 2, "auto_update": True, "block_fullscreen": True, "block_on_battery": True}
    assert cli.background(tmp_path, st, flow=flow, tray_start=tray_start, making=lambda *a: False) == 0
    assert said == [oomguard.NOTE] and ticks == [1, 1, 1] and st["workers"] == 1
