"""A key the website turned off (idle revoke after 30 days, 2026-12-21: a helper back after six weeks saw only
"Stopped.") is replaced by itself; a key turned off on purpose waits for the person."""
import io
import json
import urllib.error

from speakstone_worker import board, rejoin


class FakeRunner:
    def __init__(self, install, index=1, exit_code=3, running=False):
        self.index, self.exit_code, self.running = index, exit_code, running
        self.config_path = install / ("worker_config.json" if index == 1 else f"worker_config_{index}.json")


class FakeGroup:
    def __init__(self, *runners):
        self.runners = list(runners)
        self.active = self.runners


def write_key(install, name="worker_config.json", key="sswk_old0000"):
    (install / name).write_text(json.dumps({"worker_key": key}), encoding="utf-8")


def make(install, prober=lambda base, key: 401, enroll_first=None, enroll_second=None, text_key=None, clock=None):
    calls = []

    def first(i):
        calls.append(("first", i))
        write_key(i, key="sswk_new1111")
        return "Worker 103"

    def second(i):
        calls.append(("second", i))
        write_key(i, "worker_config_2.json", key="sswk_new2222")
        return ""
    rj = rejoin.Rejoiner(install, "https://example.test", enroll_first or first, enroll_second or second,
                         prober=prober, text_key=text_key, clock=clock or (lambda: 10_000_000.0),
                         spawn=lambda fn: fn())
    return rj, calls


def test_idle_revoked_key_joins_again_by_itself(tmp_path):
    write_key(tmp_path)
    rj, calls = make(tmp_path)
    group = FakeGroup(FakeRunner(tmp_path))
    assert rj.step(group) is not None
    assert calls == [("first", tmp_path)]
    assert rj.label == "Worker 103"
    assert json.loads((tmp_path / "worker_config.refused.json").read_text())["worker_key"] == "sswk_old0000"
    assert json.loads((tmp_path / "worker_config.json").read_text())["worker_key"] == "sswk_new1111"
    assert rejoin.last_ok(tmp_path) == 10_000_000.0          # the idle clock starts again with the new key
    assert rj.take_rejoined() is True
    assert rj.take_rejoined() is False


def test_key_that_worked_recently_waits_for_the_person(tmp_path):
    write_key(tmp_path)
    rejoin.record_ok(tmp_path, 10_000_000.0 - 3 * 86400)    # three days ago: not the 30-day idle revoke
    rj, calls = make(tmp_path)
    group = FakeGroup(FakeRunner(tmp_path))
    assert rj.step(group) == "refused" or rj.state == "refused"
    assert calls == []
    assert rj.sentence() == rejoin.REFUSED_SENTENCE and "[J]" in rj.sentence()
    rj.step(group)                                           # not asked again by itself
    assert calls == []
    rj.step(group, force=True)                               # [J]
    assert calls == [("first", tmp_path)] and rj.take_rejoined()


def test_old_record_counts_as_idle(tmp_path):
    write_key(tmp_path)
    rejoin.record_ok(tmp_path, 10_000_000.0 - 29 * 86400)
    rj, calls = make(tmp_path)
    rj.step(FakeGroup(FakeRunner(tmp_path)))
    assert calls == [("first", tmp_path)]


def test_unreachable_site_never_costs_the_key(tmp_path):
    write_key(tmp_path)
    rj, calls = make(tmp_path, prober=lambda base, key: None)
    rj.step(FakeGroup(FakeRunner(tmp_path)))
    assert calls == [] and rj.state is None and rj.sentence() is None
    assert (tmp_path / "worker_config.json").exists()


def test_key_accepted_again_is_left_alone(tmp_path):
    write_key(tmp_path)
    rj, calls = make(tmp_path, prober=lambda base, key: 200)
    rj.step(FakeGroup(FakeRunner(tmp_path)))
    assert calls == [] and rj.state is None


def test_other_exits_and_running_workers_are_not_checked(tmp_path):
    write_key(tmp_path)
    asked = []
    rj, calls = make(tmp_path, prober=lambda base, key: asked.append(key) or 401)
    rj.step(FakeGroup(FakeRunner(tmp_path, exit_code=7)))
    rj.step(FakeGroup(FakeRunner(tmp_path, exit_code=None, running=True)))
    assert asked == [] and calls == []


def test_text_only_key_is_not_replaced(tmp_path):
    write_key(tmp_path)
    rj, calls = make(tmp_path, text_key=lambda install: True)
    rj.step(FakeGroup(FakeRunner(tmp_path)))
    assert calls == []


def test_second_worker_joins_again_too(tmp_path):
    write_key(tmp_path)
    write_key(tmp_path, "worker_config_2.json", key="sswk_old2222")
    rj, calls = make(tmp_path)
    rj.step(FakeGroup(FakeRunner(tmp_path, 1, exit_code=None, running=True), FakeRunner(tmp_path, 2)))
    assert calls == [("second", tmp_path)]
    assert (tmp_path / "worker_config_2.refused.json").exists()


def test_failed_join_tries_again_after_the_wait(tmp_path):
    write_key(tmp_path)
    now = [10_000_000.0]

    def boom(install):
        raise RuntimeError("site down")
    rj, _ = make(tmp_path, enroll_first=boom, clock=lambda: now[0])
    group = FakeGroup(FakeRunner(tmp_path))
    rj.step(group)
    assert rj.state == "failed" and "site down" in rj.sentence()
    now[0] += 60
    write_key(tmp_path)                                      # set aside by the failed try; the old key comes back
    assert rj.step(group) == "failed"                        # too soon
    now[0] += rejoin.RETRY_SECONDS
    rj.enroll_first = lambda install: (write_key(install, key="sswk_new"), "Worker 104")[1]
    rj.step(group)
    assert rj.take_rejoined() and rj.label == "Worker 104"


def test_running_two_minutes_records_a_working_key(tmp_path):
    memo = {}
    r = FakeRunner(tmp_path, exit_code=None, running=True)
    assert rejoin.note_running(tmp_path, r, memo, now=1000.0) is False
    assert rejoin.note_running(tmp_path, r, memo, now=1000.0 + rejoin.RUNNING_PROOF_SECONDS) is True
    assert rejoin.last_ok(tmp_path) == 1000.0 + rejoin.RUNNING_PROOF_SECONDS
    assert rejoin.note_running(tmp_path, r, memo, now=1300.0) is False      # hourly at most
    r.running = False
    rejoin.note_running(tmp_path, r, memo, now=1400.0)
    assert memo["since"] == {}


def test_key_status_reads_401_and_hides_network_faults():
    def refused(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"{}"))

    def down(req, timeout):
        raise OSError("no route")

    class Ok:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    assert rejoin.key_status("https://example.test", "k", opener=refused) == 401
    assert rejoin.key_status("https://example.test", "k", opener=down) is None
    assert rejoin.key_status("https://example.test", "k", opener=lambda req, timeout: Ok()) == 200


def test_board_shows_the_reason_instead_of_a_bare_stopped():
    from test_cli import plain, sample_state
    view = sample_state()
    view.update({"state": "stopped", "making": False, "stop_note": rejoin.REFUSED_SENTENCE})
    out = plain(board.render_board(view))
    assert "no longer accepts this worker's key" in out
    assert "Stopped." not in out.replace("Stopped:", "")
