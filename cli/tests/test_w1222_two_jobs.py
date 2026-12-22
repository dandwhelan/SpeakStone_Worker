"""Two workers on one card: the board gives each its own "Now making" row (it showed only the newest job)."""
import time

import pytest

from speakstone_worker import board, cli
from test_cli import plain, sample_state

A, B = "aaaaaaaa-1", "bbbbbbbb-2"


def write_log(install, work, *events):
    d = install / work / "logs"
    d.mkdir(parents=True)
    (d / "worker_x.log").write_text("".join(
        time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)) + f" {text}\n" for ts, text in events), encoding="utf-8")


def clips(install, work, job, n):
    out = install / work / "jobs" / job / "out"
    out.mkdir(parents=True)
    for i in range(n):
        (out / f"{i}.ogg").write_bytes(b"x")


def rows(install, now, workers=2, state="idle", **kw):
    s = sample_state() | cli.board_state(install, None, None, state, now, now=now, workers=workers)
    text = plain(board.render_board(s | kw.pop("view", {})), **kw)
    return [ln for ln in text.split("\n") if "> " in ln], text


def test_both_jobs_are_shown_with_their_own_progress(tmp_path):
    now = time.time()
    write_log(tmp_path, "work", (now - 300, f"claim job={A} lines=33"))
    write_log(tmp_path, "work_2", (now - 100, f"claim job={B} lines=40"))
    clips(tmp_path, "work", A, 22)
    clips(tmp_path, "work_2", B, 10)
    got, _ = rows(tmp_path, now)
    assert len(got) == 2
    assert "Worker 1  Job aaaaaaaa - 22 of 33 lines" in got[0] and "67%" in got[0]
    assert "Worker 2  Job bbbbbbbb - 10 of 40 lines" in got[1] and "25%" in got[1]


@pytest.mark.parametrize("idle,said", [("none", "No job right now"), ("vram", "Waiting: the graphics card's memory")])
def test_a_worker_without_a_job_says_so_beside_the_busy_one(tmp_path, idle, said):
    now = time.time()
    write_log(tmp_path, "work", (now - 60, f"idle reason={idle}"))
    write_log(tmp_path, "work_2", (now - 100, f"claim job={B} lines=40"))
    got, _ = rows(tmp_path, now)
    assert "Worker 1  " + said in got[0] and "Worker 2  Job bbbbbbbb" in got[1]


def test_one_worker_none_busy_and_paused_look_as_before(tmp_path):
    now = time.time()
    write_log(tmp_path, "work", (now - 300, f"claim job={A} lines=33"))
    write_log(tmp_path, "work_2", (now - 60, "idle reason=none"))
    got, _ = rows(tmp_path, now, workers=1)
    assert len(got) == 1 and "> Job aaaaaaaa" in got[0] and "Worker 1" not in got[0]
    got, _ = rows(tmp_path, now, state="paused")
    assert len(got) == 1 and "Paused" in got[0]
    got, _ = rows(tmp_path / "nothing", now)
    assert len(got) == 1 and "Waiting for work" in got[0]


@pytest.mark.parametrize("width,view", [(80, {}), (100, {"watching": True})])
def test_two_rows_fit_a_small_window_whatever_the_reason(tmp_path, width, view):
    now = time.time()
    write_log(tmp_path, "work", (now - 60, "idle reason=model_mismatch"))     # the longest sentence there is
    write_log(tmp_path, "work_2", (now - 100, f"claim job={B} lines=40"))
    got, text = rows(tmp_path, now, width=width, height=24, view=view)
    assert len(got) == 2 and "Job bbbbbbbb" in got[1]
    assert "RECENT EVENTS" in text and "[M] menu" in text
    assert len(text.rstrip("\n").split("\n")) <= 24
