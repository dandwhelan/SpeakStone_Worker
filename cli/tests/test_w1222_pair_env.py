"""net_worker.py links itself to the first worker on its card when told which one (pair_with / SSW_PAIR_WITH, or
SSW_FIRST_WORKER_KEY), so launchers other than the app show two workers as one helper. No network, no real waits."""
import json
import threading

import pytest

from test_net_worker_core import FakeApi, events, make_worker, nw
from speakstone_worker import identity

OWN = "sswk_" + "a" * 43
FIRST = "sswk_" + "b" * 43
OTHER = "sswk_" + "c" * 43
FIRST_ID = "33333333-3333-3333-3333-333333333333"
OK = (200, {"worker_id": "x", "paired_to": FIRST_ID})


class PairApi(FakeApi):
    def __init__(self, *answers):
        super().__init__()
        self.answers = list(answers) or [OK]

    def post(self, route, body):
        if route != "pair":
            return super().post(route, body)
        self.calls.append((route, body))
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a

    def asked(self):
        return [b for r, b in self.calls if r == "pair"]


def worker(tmp_path, monkeypatch, api=None, first=FIRST, pair_with=""):
    w, _ = make_worker(tmp_path, monkeypatch, api or PairApi())
    w.cfg.worker_key, w.cfg.first_worker_key, w.cfg.pair_with = OWN, first, pair_with
    w.work.mkdir(parents=True, exist_ok=True)
    w.waits = []
    w.pair_wait = w.waits.append         # returns None: not stopping, go on
    return w


def outcome(tmp_path):
    lines = events(tmp_path, "pair")
    assert len(lines) == 1, lines
    return lines[0]


def no_key_anywhere(tmp_path):
    for f in tmp_path.rglob("*"):
        if f.is_file() and f.parent.name in ("logs", "work"):
            text = f.read_text(encoding="utf-8", errors="replace")
            for key in (OWN, FIRST, OTHER):
                assert key not in text, f.name


def test_asks_once_with_own_key_as_bearer_and_the_first_in_the_body(tmp_path, monkeypatch):
    w = worker(tmp_path, monkeypatch)
    sent = []

    def fake_http(method, url, headers=None, data=None, timeout=30, **kw):
        sent.append((method, url, headers, json.loads(data)))
        return 200, json.dumps(OK[1]).encode()
    monkeypatch.setattr(nw, "http_request", fake_http)
    w.api = nw.Api(w.cfg.api_base, OWN)                 # the real request path, down to the wire
    w.pair_with_first()
    assert len(sent) == 1
    method, url, headers, body = sent[0]
    assert method == "POST" and url == nw.DEFAULT_API_BASE + "/api/worker/pair"
    assert headers["Authorization"] == f"Bearer {OWN}" and body == {"first_key": FIRST, "protocol": nw.PROTOCOL}
    assert "state=paired" in outcome(tmp_path) and FIRST_ID in outcome(tmp_path)
    no_key_anywhere(tmp_path)


@pytest.mark.parametrize("problem", [nw.NetError("HTTP 503"), nw.NetError("URLError: offline")])
def test_unreachable_is_tried_again_with_the_apps_waits(tmp_path, monkeypatch, problem):
    api = PairApi(problem, problem, OK)
    w = worker(tmp_path, monkeypatch, api)
    w.pair_with_first()
    assert len(api.asked()) == 3 and w.waits == list(nw.PAIR_WAITS[:2])
    assert "state=paired" in outcome(tmp_path)
    assert nw.PAIR_WAITS == identity.PAIR_WAITS


def test_gives_up_after_five_tries(tmp_path, monkeypatch):
    api = PairApi(nw.NetError("HTTP 503"))
    w = worker(tmp_path, monkeypatch, api)
    w.pair_with_first()
    assert len(api.asked()) == 5 and w.waits == list(nw.PAIR_WAITS)
    assert "state=unreachable" in outcome(tmp_path)
    assert not (w.work / nw.PAIR_FILE).exists()


def test_a_stop_ends_the_retries(tmp_path, monkeypatch):
    api = PairApi(nw.NetError("HTTP 503"))
    w = worker(tmp_path, monkeypatch, api)
    w.pair_wait = lambda s: True
    w.pair_with_first()
    assert len(api.asked()) == 1 and not events(tmp_path, "pair")


@pytest.mark.parametrize("status,code", [(409, "tier_mismatch"), (409, "chained"), (404, "not_found"),
                                         (403, "worker_inactive"), (400, "bad_request")])
def test_a_refusal_is_final_and_names_the_sites_code(tmp_path, monkeypatch, status, code):
    api = PairApi((status, {"code": code, "error": f"echo {FIRST}"}))
    w = worker(tmp_path, monkeypatch, api)
    w.pair_with_first()
    assert len(api.asked()) == 1 and not w.waits
    line = outcome(tmp_path)
    assert "state=refused" in line and f"status={status}" in line and f"code={code}" in line
    assert ("both keys" in line) == (code == "tier_mismatch")
    assert not (w.work / nw.PAIR_FILE).exists()
    no_key_anywhere(tmp_path)


@pytest.mark.parametrize("answer", [(200, {}), (409, {"code": FIRST}), nw.ExitRun(nw.EXIT_KEY, "key refused"),
                                    RuntimeError(f"boom {FIRST}")])
def test_odd_answers_never_raise_or_log_a_key(tmp_path, monkeypatch, answer):
    api = PairApi(answer)
    w = worker(tmp_path, monkeypatch, api)
    w.pair_with_first()
    assert len(api.asked()) == 1
    outcome(tmp_path)
    no_key_anywhere(tmp_path)


def test_own_key_is_ignored(tmp_path, monkeypatch):
    api = PairApi()
    w = worker(tmp_path, monkeypatch, api, first=OWN)
    w.pair_with_first()
    assert not api.asked() and "state=ignored" in outcome(tmp_path)
    no_key_anywhere(tmp_path)


def test_marker_stops_a_repeat_and_a_new_key_asks_again(tmp_path, monkeypatch):
    api = PairApi()
    worker(tmp_path, monkeypatch, api).pair_with_first()
    worker(tmp_path, monkeypatch, api).pair_with_first()                 # a restart
    assert len(api.asked()) == 1 and "already_paired" in events(tmp_path, "pair")[-1]
    worker(tmp_path, monkeypatch, api, first=OTHER).pair_with_first()    # the first was re-enrolled
    assert len(api.asked()) == 2 and api.asked()[-1] == {"first_key": OTHER}
    w = worker(tmp_path, monkeypatch, api, first=OTHER)                  # this worker was re-enrolled
    w.cfg.worker_key = FIRST
    w.pair_with_first()
    assert len(api.asked()) == 3
    (w.work / nw.PAIR_FILE).write_text("[not json", encoding="utf-8")
    w.pair_with_first()
    assert len(api.asked()) == 4
    no_key_anywhere(tmp_path)


def test_key_comes_from_the_firsts_config_file(tmp_path, monkeypatch):
    nw.write_config(tmp_path / "first.json", {"worker_key": FIRST})
    api = PairApi()
    worker(tmp_path, monkeypatch, api, first="", pair_with=str(tmp_path / "first.json")).pair_with_first()
    assert api.asked() == [{"first_key": FIRST}]
    no_key_anywhere(tmp_path)


@pytest.mark.parametrize("content", [None, "{broken " + FIRST, "[1]", "{}", '{"worker_key": "sswk_short"}'])
def test_a_missing_or_broken_file_does_not_stop_the_worker(tmp_path, monkeypatch, content):
    path = tmp_path / "first.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    api = PairApi()
    w = worker(tmp_path, monkeypatch, api, first="", pair_with=str(path))
    w.pair_with_first()
    assert not api.asked() and "state=ignored" in outcome(tmp_path)
    no_key_anywhere(tmp_path)


def run_worker(tmp_path, monkeypatch, w):
    (tmp_path / "config.yaml").write_text("x", encoding="utf-8")      # the model folder make_worker points at
    w.max_cycles = 1
    monkeypatch.setattr(w, "shrink_model", lambda mdir: None)
    monkeypatch.setattr(nw, "cleanup_after_update", lambda *a, **k: 0)
    monkeypatch.setattr(nw, "compute_model_hash", lambda *a, **k: "0" * 64)
    return w.run()


def test_run_is_not_delayed_by_a_slow_pairing(tmp_path, monkeypatch):
    release, asking = threading.Event(), threading.Event()

    class Slow(PairApi):
        def post(self, route, body):
            if route == "pair":
                asking.set()
                release.wait(10)
            return super().post(route, body)
    api = Slow()
    w = worker(tmp_path, monkeypatch, api)
    try:
        assert run_worker(tmp_path, monkeypatch, w) == nw.EXIT_OK
        assert asking.wait(10) and "claim" in api.routes() and not events(tmp_path, "pair")
    finally:
        release.set()
        for t in threading.enumerate():
            if t.name == "pair":
                t.join(10)
    assert "state=paired" in outcome(tmp_path)


def test_nothing_happens_without_the_setting(tmp_path, monkeypatch):
    api = PairApi()
    w = worker(tmp_path, monkeypatch, api, first="")
    started = []
    monkeypatch.setattr(w, "pair_with_first", lambda: started.append(1))
    assert run_worker(tmp_path, monkeypatch, w) == nw.EXIT_OK
    assert not started and not api.asked() and not events(tmp_path, "pair") and not (w.work / nw.PAIR_FILE).exists()


def test_settings_are_read_and_the_first_key_never_reaches_the_engine(tmp_path, monkeypatch):
    base = {"worker_key": OWN, "model_dir": str(tmp_path), "pair_with": "from-file.json"}
    nw.write_config(tmp_path / "c.json", base)
    c = nw.load_config(tmp_path / "c.json", env={})
    assert c.pair_with == "from-file.json" and c.first_worker_key == ""
    c = nw.load_config(tmp_path / "c.json", env={"SSW_PAIR_WITH": "env.json", "SSW_FIRST_WORKER_KEY": f" {FIRST}\n"})
    assert c.pair_with == "env.json" and c.first_worker_key == FIRST
    monkeypatch.setenv("SSW_FIRST_WORKER_KEY", FIRST)
    monkeypatch.setenv("LAUNCHER_COPY", FIRST)
    w = worker(tmp_path, monkeypatch)
    assert not any(FIRST in v for v in w.synth_env().values())


def test_init_writes_the_full_path(tmp_path, monkeypatch):
    monkeypatch.setenv("SSW_WORKER_KEY", OWN)
    monkeypatch.delenv("SSW_VERCEL_BYPASS", raising=False)
    monkeypatch.chdir(tmp_path)
    args = nw.build_parser().parse_args(["init", "--config", "second.json", "--pair-with", "first.json"])
    assert nw.cmd_init(args) == nw.EXIT_OK
    saved = json.loads((tmp_path / "second.json").read_text(encoding="utf-8"))
    assert saved["pair_with"] == str((tmp_path / "first.json").resolve())
