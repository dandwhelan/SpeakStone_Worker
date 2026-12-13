"""A dropped connection during the upload must not throw the job's clips away (2026-12-13: rented boxes in Vietnam logged
"Connection reset by peer" on uploads several times an hour, and each one failed a whole job). Files that do not go up
in the parallel round get a second round, one at a time, with longer waits. No network: the PUTs are fakes."""
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from test_net_worker_core import JOB1, FakeApi, make_ctx, make_worker, nw  # noqa: E402


def _setup(tmp_path, monkeypatch, n, fails):
    """fails: index -> how many PUTs of that file fail with a connection reset before one succeeds."""
    w, _ = make_worker(tmp_path, monkeypatch, FakeApi())
    slept = []
    w.sleep_impl = lambda s, ctx=None: slept.append(s)
    tries = {}
    lock = threading.Lock()

    def fake_http(method, url, headers=None, data=None, timeout=30, **kw):
        idx = int(url.split("/")[3])
        with lock:
            tries[idx] = tries.get(idx, 0) + 1
            if tries[idx] <= fails.get(idx, 0):
                raise nw.NetError("ConnectionResetError: [Errno 104] Connection reset by peer")
        return 200, b""
    monkeypatch.setattr(nw, "http_request", fake_http)
    ctx = make_ctx(w, JOB1, n=n)
    for i in range(n):
        (ctx.out / f"L{i:03d}.ogg").write_bytes(b"OggS" + bytes([i]) * 50)
    st = {i: {"kind": "ok", "path": ctx.out / f"L{i:03d}.ogg"} for i in range(n)}
    return w, ctx, st, tries, slept


def test_a_file_that_fails_three_times_goes_up_in_the_second_round(tmp_path, monkeypatch):
    w, ctx, st, tries, slept = _setup(tmp_path, monkeypatch, 4, {2: 3})
    w.upload_all(ctx, st)
    assert all(v["key"] == f"k/{i}" for i, v in st.items())
    assert tries[2] == 4 and all(tries[i] == 1 for i in (0, 1, 3))
    assert slept == [2, 4, 5]                 # the parallel round's waits, then the first one-at-a-time wait


def test_a_file_that_never_goes_up_still_fails_the_job(tmp_path, monkeypatch):
    w, ctx, st, tries, slept = _setup(tmp_path, monkeypatch, 3, {1: 99})
    with pytest.raises(nw.JobFail) as e:
        w.upload_all(ctx, st)
    assert e.value.reason == "upload_failed" and e.value.retryable
    assert "upload of line 1 failed" in e.value.message and "reset by peer" in e.value.message
    assert tries[1] == 1 + len(nw.UPLOAD_WAITS) + len(nw.UPLOAD_SERIAL_WAITS)
    assert slept == list(nw.UPLOAD_WAITS) + list(nw.UPLOAD_SERIAL_WAITS)


def test_several_failed_files_each_get_their_own_second_round(tmp_path, monkeypatch):
    w, ctx, st, tries, slept = _setup(tmp_path, monkeypatch, 5, {0: 3, 4: 4})
    w.upload_all(ctx, st)
    assert tries[0] == 4 and tries[4] == 5
    assert all("key" in v for v in st.values())


def test_no_failure_means_no_second_round(tmp_path, monkeypatch):
    w, ctx, st, tries, slept = _setup(tmp_path, monkeypatch, 3, {})
    w.upload_all(ctx, st)
    assert slept == [] and all(n == 1 for n in tries.values())


# ------------------------------------------------------------------ the slow round runs while the next job is made
def _job_worker(tmp_path, monkeypatch, fails, jobs=()):
    from test_net_worker_core import job
    api = FakeApi([job(j) for j in jobs])
    w, _ = make_worker(tmp_path, monkeypatch, api)
    gate = threading.Event()
    # a retry wait of a job delivering in the background holds until the test opens the gate
    w.sleep_impl = lambda s, ctx=None: gate.wait(5) if ctx is not None and ctx.background else None
    tries = {}
    lock = threading.Lock()

    def fake_http(method, url, headers=None, data=None, timeout=30, **kw):
        idx = int(url.split("/")[3])
        with lock:
            tries[idx] = tries.get(idx, 0) + 1
            if tries[idx] <= fails.get(idx, 0):
                raise nw.NetError("ConnectionResetError: [Errno 104] Connection reset by peer")
        return 200, b""
    monkeypatch.setattr(nw, "http_request", fake_http)
    return w, api, gate, tries


def test_failed_upload_finishes_in_the_background(tmp_path, monkeypatch):
    from test_net_worker_core import job
    w, api, gate, tries = _job_worker(tmp_path, monkeypatch, {1: 4})
    try:
        w.handle_job(job(JOB1))                       # returns with line 1 still to go up
        assert JOB1 in w.delivering() and "complete" not in api.routes()
        assert JOB1 not in w.scan_resume()            # never offered back to the site nor deleted while it uploads
        assert (w.jobs_dir / JOB1).is_dir()
        gate.set()                                    # the slow round may run now
        w.wait_deliveries()
        assert "complete" in api.routes() and "fail" not in api.routes()
        assert not w.delivering() and not (w.jobs_dir / JOB1).exists()
        assert tries[1] == 5 and tries[0] == 1        # only the file that failed went up again
    finally:
        gate.set()
        w.engine_shutdown("test")


def test_a_second_failed_job_does_its_slow_round_itself(tmp_path, monkeypatch):
    from test_net_worker_core import job
    w, api, gate, tries = _job_worker(tmp_path, monkeypatch, {1: 4})
    try:
        w.handle_job(job(JOB1))
        assert JOB1 in w.delivering()
        assert not w.can_background()                 # one background delivery at a time
    finally:
        gate.set()
        w.wait_deliveries()
        w.engine_shutdown("test")


def test_claim_that_hands_back_the_uploading_job_waits_for_it(tmp_path, monkeypatch):
    from test_net_worker_core import job
    w, api, gate, tries = _job_worker(tmp_path, monkeypatch, {1: 4})
    try:
        w.handle_job(job(JOB1))
        api.jobs.append(job(JOB1))                    # max_leases 1: the site gives the held job back
        real_post = api.post

        def post(route, body):
            if route == "claim":                      # the upload is still stuck when the claim answers
                assert JOB1 in w.delivering()
                threading.Timer(0.3, gate.set).start()
            return real_post(route, body)
        api.post = post
        w.cycle()
        assert not w.delivering()
        assert api.routes().count("complete") == 1    # delivered once, not made a second time
        assert [r for r in api.routes() if r == "claim"] == ["claim"]
    finally:
        gate.set()
        w.engine_shutdown("test")


def test_background_delivery_can_be_turned_off(tmp_path, monkeypatch):
    from test_net_worker_core import job
    monkeypatch.setattr(nw, "BG_DELIVERY", False)
    w, api, gate, tries = _job_worker(tmp_path, monkeypatch, {1: 4})
    gate.set()
    try:
        w.handle_job(job(JOB1))
        assert not w.delivering() and "complete" in api.routes()
    finally:
        w.engine_shutdown("test")
