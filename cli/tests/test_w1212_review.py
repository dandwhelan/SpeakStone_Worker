"""2026-12-12 review: fixes for an add-on that could be deleted when a swap failed twice, service commands that could
crash on a non-English Windows or hang, the worker's low priority set without preexec_fn, an odd count from the site
stopping the WoW-text send, and saved-variables integers past 2^53."""
import json
import os
import subprocess
import sys

import pytest

from speakstone_worker import addons, control, dbcache, runner, service, wowtext

from test_w1124_addon_update import FakeGitHub, make_game, version_of
from test_wowtext import make_wow


# ---- the add-on is never deleted with a failed swap's job folder
def test_a_failed_swap_and_failed_put_back_keeps_the_addon_for_recover(tmp_path, monkeypatch):
    g = make_game(tmp_path, {"SpeakStone_Main": "6.1.2"})
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3"})
    install = tmp_path / "app"
    install.mkdir()
    addon = g / "Interface" / "AddOns" / "SpeakStone_Main"
    real_rename = os.rename
    calls = []

    def flaky(src, dst):                       # 1st: old out (works); 2nd: new in (fails); 3rd: old back (fails)
        calls.append((src, dst))
        if len(calls) >= 2:
            raise PermissionError("locked")
        return real_rename(src, dst)
    monkeypatch.setattr(addons.os, "rename", flaky)
    real_swap = addons.swap_in
    monkeypatch.setattr(addons, "swap_in", lambda new, target, old, safe: real_swap(new, target, old, safe, flaky))
    with pytest.raises(addons.UpdateError):
        addons.update_one(install, g, "SpeakStone_Main", addon, gh.latest("SpeakStone_Main"), running=lambda _g: False,
                          download=gh.download)
    assert not addon.exists()
    kept = [p for p in (install / addons.STAGE_NAME).iterdir() if (p / "old" / "SpeakStone_Main").is_dir()]
    assert len(kept) == 1                                                  # the only copy is still on disk
    monkeypatch.setattr(addons.os, "rename", real_rename)
    addons.recover(install, [g])                                           # the next run puts it back
    assert version_of(g, "SpeakStone_Main") == "6.1.2" and not kept[0].exists()


def test_recover_keeps_the_job_when_the_folder_cannot_be_put_back_yet(tmp_path, monkeypatch):
    g = make_game(tmp_path, {"SpeakStone_Main": "6.1.2"})
    install = tmp_path / "app"
    job = install / addons.STAGE_NAME / "SpeakStone_Main-1-2"
    (job / "old").mkdir(parents=True)
    addon = g / "Interface" / "AddOns" / "SpeakStone_Main"
    os.rename(addon, job / "old" / "SpeakStone_Main")
    (job / addons.JOB_NAME).write_text(json.dumps({"addons": str(addon.parent), "name": "SpeakStone_Main"}),
                                       encoding="utf-8")
    real_rename = os.rename

    def locked(src, dst):
        raise PermissionError("in use")
    monkeypatch.setattr(addons.os, "rename", locked)
    addons.recover(install, [g])
    assert (job / "old" / "SpeakStone_Main").is_dir()                     # not deleted with the job folder
    monkeypatch.setattr(addons.os, "rename", real_rename)
    addons.recover(install, [g])
    assert version_of(g, "SpeakStone_Main") == "6.1.2" and not job.exists()


def test_a_successful_update_still_clears_its_job_folder(tmp_path):
    g = make_game(tmp_path, {"SpeakStone_Main": "6.1.2"})
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3"})
    install = tmp_path / "app"
    install.mkdir()
    addon = g / "Interface" / "AddOns" / "SpeakStone_Main"
    assert addons.update_one(install, g, "SpeakStone_Main", addon, gh.latest("SpeakStone_Main"),
                             running=lambda _g: False, download=gh.download) == "6.1.3"
    assert not any((install / addons.STAGE_NAME).iterdir())


# ---- service commands: never crash on an undecodable byte, never hang
def test_service_commands_decode_with_replacement_and_have_a_timeout():
    seen = {}

    class R:
        returncode, stdout, stderr = 0, "", ""

    def runner_(cmd, **kw):
        seen.update(kw)
        return R()
    assert service._ok(runner_, ["schtasks"])
    assert seen.get("errors") == "replace" and seen.get("timeout") == service.CMD_TIMEOUT


@pytest.mark.parametrize("exc", [UnicodeDecodeError("cp1252", b"\x81", 0, 1, "undefined"),
                                 subprocess.TimeoutExpired(["schtasks"], 60)])
def test_service_commands_never_raise(exc):
    def boom(cmd, **kw):
        raise exc
    assert service._ok(boom, ["schtasks"]) is False
    ok, said = service._run_text(boom, ["schtasks"])
    assert ok is False and isinstance(said, str)
    r = service.uninstall(runner=boom, platform="win32", data_dir=None)
    assert not r.removed


# ---- the worker's low priority, and never killing our own process group
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX priority")
def test_nice_worker_is_lowered_after_start_without_preexec_fn(tmp_path, monkeypatch):
    got, lowered = {}, []

    class P:
        pid = 4242

        def poll(self):
            return None

    def popen(cmd, **kw):
        got.update(kw)
        return P()
    monkeypatch.setattr(runner.os, "setpriority", lambda which, who, prio: lowered.append((which, who, prio)),
                        raising=False)
    r = runner.WorkerRunner(tmp_path, popen=popen, nice=True)
    assert r.start()
    assert "preexec_fn" not in got and got.get("start_new_session") is True
    assert lowered == [(os.PRIO_PROCESS, 4242, 10)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
def test_kill_pid_tree_never_ends_our_own_group(monkeypatch):
    killed, groups = [], []
    monkeypatch.setattr(runner.os, "getpgid", lambda pid: os.getpgrp())
    monkeypatch.setattr(runner.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    monkeypatch.setattr(runner.os, "killpg", lambda pg, sig: groups.append((pg, sig)))
    runner.kill_pid_tree(999999)
    assert killed == [(999999, 9)] and groups == []


def test_group_stop_and_wait_uses_the_given_sleep(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.time, "sleep", lambda s: pytest.fail("real sleep"))
    slept = []
    runner.WorkerGroup(tmp_path).stop_and_wait(sleep=slept.append)
    assert slept == [2]


# ---- the site's counts, and exact integers from saved variables
@pytest.mark.parametrize("value,want", [(5, 5), ("7", 7), (3.9, 3), (None, 0), ("x", 0), (True, 0), (-2, 0),
                                        (float("nan"), 0), (float("inf"), 0), ([1], 0)])
def test_count_of_never_raises(value, want):
    assert dbcache.count_of({"new": value}, "new") == want
    assert wowtext.count_of is dbcache.count_of


def test_an_odd_count_does_not_stop_the_send_or_the_receipt(tmp_path):
    root = make_wow(tmp_path)
    receipt = root / "_retail_" / "Interface" / "AddOns" / "SpeakStone_Main" / wowtext.RECEIPT_NAME
    receipt.write_text("", encoding="utf-8")                     # an add-on that reads receipts (6.1.3+)
    install = tmp_path / "app"
    install.mkdir()
    s = wowtext.collect_and_send(install, "https://site", "k", roots=[root], say=lambda *_: None,
                                 poster=lambda b, k, src: (True, {"new": "lots", "known": None}),
                                 poster_caches=lambda *a: (True, {"counts": {}}))
    assert s["uploads"] == 1 and s["entries"] == 2 and s["new"] == 0 and not s["errors"]
    assert s["receipts"] == 1 and "SpeakStone_WorkerReceipt" in receipt.read_text(encoding="utf-8")


def test_large_lua_integers_are_exact():
    big = 2 ** 63 - 25
    out = wowtext.parse_saved_variables(f"X = {{ a = {big}, b = -{big}, c = 1.5, d = 1e3, e = 0x10 }}\n")["X"]
    assert out["a"] == big and out["b"] == -big and out["c"] == 1.5 and out["d"] == 1000.0 and out["e"] == 16
    assert isinstance(out["a"], int) and isinstance(out["d"], float)


def test_toggle_pause_drops_an_old_timed_end():
    c = control.Control()
    c.pause(until=1.0)                    # a timed pause, long over
    c.toggle_pause()                      # resume
    c.toggle_pause()                      # pause again, untimed
    assert c.paused and c.paused_until is None and not c.pause_expired(10.0)
