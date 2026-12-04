"""Security / performance review 2026-12-04: uv checksum, tar filter, link names that resolve to this network,
incremental log parsing."""
import hashlib
import io
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import net_worker as nw  # noqa: E402
from speakstone_worker import setup, stats  # noqa: E402


# ---- check_url: a host NAME that resolves to this machine or its network is refused
def test_name_resolving_to_loopback_is_refused(monkeypatch):
    nw.set_transfer_policy("https://site.example.com")
    monkeypatch.setattr(nw, "_resolve_ips", lambda h: ["127.0.0.1"])
    with pytest.raises(nw.NetError):
        nw.check_url("https://127.0.0.1.nip.io/x")


def test_name_resolving_to_private_net_is_refused(monkeypatch):
    nw.set_transfer_policy("https://site.example.com")
    monkeypatch.setattr(nw, "_resolve_ips", lambda h: ["93.184.216.34", "192.168.1.1"])
    with pytest.raises(nw.NetError):
        nw.check_url("https://evil.example.net/x")


def test_public_name_and_unresolvable_name_pass(monkeypatch):
    nw.set_transfer_policy("https://site.example.com")
    monkeypatch.setattr(nw, "_resolve_ips", lambda h: ["93.184.216.34"])
    assert nw.check_url("https://r2.example.net/x")
    monkeypatch.setattr(nw, "_resolve_ips", lambda h: [])
    assert nw.check_url("https://r2.example.net/x")


def test_the_site_host_itself_is_not_resolved(monkeypatch):
    nw.set_transfer_policy("https://site.example.com")
    monkeypatch.setattr(nw, "_resolve_ips", lambda h: pytest.fail("resolved the site's own host"))
    assert nw.check_url("https://site.example.com/api/worker/claim")


# ---- uv is only used when it matches its published checksum
def _uv_env(tmp_path, sha_text):
    def download(url, dest, cb):
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if url.endswith(".sha256"):
            dest.write_text(sha_text(dest.parent), encoding="utf-8")
            return
        with zipfile.ZipFile(dest, "w") as z:
            z.writestr("uv.exe", "x" * 1000)
    return setup.Env(tmp_path / "inst", tmp_path / "res", download=download, run=None, enroll=None,
                     gpu_total_mib=lambda: 0, progress=lambda *a: None, is_win=True)


def test_uv_with_matching_checksum_is_installed(tmp_path):
    name = setup.UV_URLS["win"].rsplit("/", 1)[1]
    env = _uv_env(tmp_path, lambda d: hashlib.sha256((d / "uv.zip").read_bytes()).hexdigest() + "  " + name + "\n")
    env.tools.mkdir(parents=True)
    setup.step_uv(env)
    assert env.uv.exists()


def test_uv_with_wrong_checksum_is_refused_and_removed(tmp_path):
    name = setup.UV_URLS["win"].rsplit("/", 1)[1]
    env = _uv_env(tmp_path, lambda d: "0" * 64 + "  " + name + "\n")
    env.tools.mkdir(parents=True)
    with pytest.raises(setup.SetupError, match="checksum"):
        setup.step_uv(env)
    assert not env.uv.exists() and not (env.tools / "uv.zip").exists()


# ---- tar archives: only plain files and folders
def test_tar_with_a_device_or_fifo_is_refused(tmp_path):
    arc = tmp_path / "a.tar.gz"
    with tarfile.open(arc, "w:gz") as t:
        info = tarfile.TarInfo("x/fifo")
        info.type = tarfile.FIFOTYPE
        t.addfile(info)
    with pytest.raises(setup.SetupError):
        setup._extract(arc, tmp_path / "out")


def test_tar_with_plain_files_extracts(tmp_path):
    arc = tmp_path / "a.tar.gz"
    with tarfile.open(arc, "w:gz") as t:
        data = b"hello"
        info = tarfile.TarInfo("x/bin/uv")
        info.size = len(data)
        info.mode = 0o4755                         # setuid is dropped by the data filter where it exists
        t.addfile(info, io.BytesIO(data))
    setup._extract(arc, tmp_path / "out")
    assert (tmp_path / "out" / "x" / "bin" / "uv").read_bytes() == b"hello"


# ---- logs: a growing file is parsed from where the last read stopped
def test_growing_log_parses_only_new_complete_lines(tmp_path, monkeypatch):
    d = tmp_path / "logs"
    d.mkdir()
    f = d / "worker_2026-12-04.log"
    f.write_text("2026-12-04T10:00:00Z claim job=a lines=3\n2026-12-04T10:00:01Z run_st", encoding="utf-8")
    parsed = []
    real = stats.parse_line
    monkeypatch.setattr(stats, "parse_line", lambda ln: parsed.append(ln) or real(ln))
    stats._PARSED.clear()
    assert [e[1] for e in stats.read_events(d)] == ["claim"]          # the half-written line waits
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("art job=a run=1\n")
    assert [e[1] for e in stats.read_events(d)] == ["claim", "run_start"]
    assert len(parsed) == 2


def test_a_log_that_shrank_is_parsed_again(tmp_path):
    d = tmp_path / "logs"
    d.mkdir()
    f = d / "worker_2026-12-04.log"
    f.write_text("2026-12-04T10:00:00Z claim job=a lines=3\n2026-12-04T10:00:01Z complete job=a ok=3\n")
    stats._PARSED.clear()
    assert len(stats.read_events(d)) == 2
    f.write_text("2026-12-04T11:00:00Z idle reason=x\n")
    assert [e[1] for e in stats.read_events(d)] == ["idle"]


# ---- keep-alive: http_request reuses one connection for calls close together
import threading  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402


class _KeepAlive(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    peers = []

    def _answer(self):
        n = int(self.headers.get("Content-Length") or 0)
        got = self.rfile.read(n) if n else b""
        _KeepAlive.peers.append((self.command, self.client_address[1], got, self.headers.get("Content-Type")))
        body = b'{"ok":true}' if self.path != "/big" else b"x" * 5000
        self.send_response(302 if self.path == "/redir" else 200)
        if self.path == "/redir":
            self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Retry-After", "7")
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_PUT = do_POST = _answer

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    _KeepAlive.peers = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAlive)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    nw.set_transfer_policy(f"http://127.0.0.1:{srv.server_port}")
    nw._POOL.close_all()
    yield f"http://127.0.0.1:{srv.server_port}"
    nw._POOL.close_all()
    srv.shutdown()


def test_calls_close_together_share_one_connection(server):
    opened = nw._POOL.opened
    h = {}
    assert nw.http_request("POST", server + "/api/worker/upload-urls", data=b"{}", resp_headers=h) == (200, b'{"ok":true}')
    assert h["retry-after"] == "7"
    for _ in range(5):
        assert nw.http_request("PUT", server + "/clip", headers={"Content-Type": "audio/ogg"}, data=b"ogg")[0] == 200
    assert nw._POOL.opened - opened == 1
    assert len({port for _, port, _, _ in _KeepAlive.peers}) == 1
    assert _KeepAlive.peers[1][2:] == (b"ogg", "audio/ogg")
    assert _KeepAlive.peers[0][3] == "application/x-www-form-urlencoded"        # urllib's default, kept


def test_redirect_is_returned_not_followed(server):
    s, _ = nw.http_request("GET", server + "/redir")
    assert s == 302 and [p[0] for p in _KeepAlive.peers] == ["GET"]


def test_too_long_answer_is_refused_and_connection_dropped(server):
    with pytest.raises(nw.NetError):
        nw.http_request("GET", server + "/big", max_bytes=100)
    opened = nw._POOL.opened
    nw.http_request("GET", server + "/x")
    assert nw._POOL.opened - opened == 1                     # the cut-short connection was not reused


def test_idle_connection_is_not_reused_after_idle_limit(server, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(nw._POOL, "clock", lambda: t[0])
    nw.http_request("GET", server + "/x")
    t[0] += nw.ConnPool.IDLE_SECONDS + 1
    opened = nw._POOL.opened
    nw.http_request("GET", server + "/x")
    assert nw._POOL.opened - opened == 1


def test_connection_closed_by_server_is_replaced_once(server):
    nw.http_request("GET", server + "/x")
    for lst in nw._POOL._idle.values():                      # the server drops it while it sits idle
        for c, _ in lst:
            c.sock.shutdown(2)
    assert nw.http_request("PUT", server + "/clip", data=b"a")[0] == 200


def test_connection_refused_is_a_net_error():
    nw.set_transfer_policy("http://127.0.0.1:1")
    with pytest.raises(nw.NetError):
        nw.http_request("GET", "http://127.0.0.1:1/x", timeout=2)


# ---- the background loop's three log questions read the logs once
def test_log_summaries_are_shared_until_a_log_changes(tmp_path, monkeypatch):
    from speakstone_worker import cli
    d = tmp_path / "work" / "logs"
    d.mkdir(parents=True)
    f = d / "worker_2026-12-04.log"
    f.write_text("2026-12-04T10:00:00Z claim job=a lines=12\n", encoding="utf-8")
    calls = []
    real = stats.summarize
    monkeypatch.setattr(stats, "summarize", lambda *a, **k: calls.append(1) or real(*a, **k))
    cli._SUMMARY_MEMO.clear()
    now = stats._epoch("2026-12-04T10:00:30")
    assert cli.job_running_now(tmp_path, now=now) is True
    assert cli.job_lines_now(tmp_path, now=now) == 12
    assert cli.idle_reason_now(tmp_path, now=now) is None
    assert len(calls) == 1
    with open(f, "a", encoding="utf-8") as fh:
        fh.write("2026-12-04T10:00:40Z complete job=a ok=12 held=0\n")
    assert cli.job_running_now(tmp_path, now=now) is False
    assert len(calls) == 2
