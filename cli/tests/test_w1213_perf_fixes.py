"""Tests for 2026-12-13 worker bug fixes and performance improvements:
- parallel + keep-alive reference downloads (ensure_refs / download_verified)
- merged nvidia-smi query_gpu -> _telemetry_cache and cached GPU name in build_manifest
- Windows OpenProcess _pid_alive (no tasklist.exe subprocess)
- short-TTL DNS cache in _resolve_ips
- upload_all does not hold url_lock across 403 refresh network I/O
"""
import hashlib
import http.server
import os
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import net_worker as nw  # noqa: E402


def _make_worker(tmp_path):
    cfg = nw.Config()
    cfg.api_base = "http://127.0.0.1:9"
    cfg.worker_key = "sswk_" + "a" * 43
    cfg.work_dir = tmp_path / "work"
    cfg.model_dir = str(tmp_path / "model")
    cfg.machine_name = "testbox"
    return nw.Worker(cfg, log=nw.Log(tmp_path / "logs", echo=False),
                     gpu_query=lambda: {"name": "RTX Test", "vram_total_mib": 8192,
                                        "vram_free_mib": 7000, "gpu_mem_used_mib": 1192, "gpu_util": 5})


def test_download_verified_reuses_keepalive_connection():
    payload_a = b"ref clip alpha " * 100
    payload_b = b"ref clip bravo " * 100
    blobs = {"/a": payload_a, "/b": payload_b}

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/big":
                self.send_response(200)
                self.send_header("Content-Length", str(10_000_000))
                self.end_headers()
                return
            data = blobs.get(self.path)
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        nw.set_transfer_policy(f"http://127.0.0.1:{port}")
        nw._POOL.close_all()
        before = nw._POOL.opened
        n1, h1, b1 = nw.download_verified(f"http://127.0.0.1:{port}/a", len(payload_a),
                                          hashlib.sha256(payload_a).hexdigest())
        n2, h2, b2 = nw.download_verified(f"http://127.0.0.1:{port}/b", len(payload_b),
                                          hashlib.sha256(payload_b).hexdigest())
        assert n1 == len(payload_a) and h1 == hashlib.sha256(payload_a).hexdigest() and bytes(b1) == payload_a
        assert n2 == len(payload_b) and h2 == hashlib.sha256(payload_b).hexdigest() and bytes(b2) == payload_b
        assert nw._POOL.opened - before == 1

        # Oversized Content-Length is refused before reading
        n3, h3, b3 = nw.download_verified(f"http://127.0.0.1:{port}/big", 100, "0" * 64)
        assert n3 == 10_000_000 and h3 == "" and b3 == b""
    finally:
        nw._POOL.close_all()
        srv.shutdown()
        srv.server_close()


def test_ensure_refs_fetches_in_parallel(tmp_path, monkeypatch):
    w = _make_worker(tmp_path)
    refs_data = []
    ref_urls = {}
    for i in range(4):
        raw = f"voice-sample-{i}-".encode() * 20
        sha = hashlib.sha256(raw).hexdigest()
        refs_data.append({"sha256": sha, "ext": "ogg", "bytes": len(raw), "text": ""})
        ref_urls[sha] = {"url": f"http://127.0.0.1:9/ref/{i}"}

    active = 0
    peak = 0
    lock = threading.Lock()
    barrier = threading.Barrier(4, timeout=5)

    def fake_download(url, expected_bytes, expected_sha, timeout=60):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait()
        idx = int(url.rsplit("/", 1)[1])
        raw = f"voice-sample-{idx}-".encode() * 20
        with lock:
            active -= 1
        return len(raw), hashlib.sha256(raw).hexdigest(), bytearray(raw)

    monkeypatch.setattr(nw, "download_verified", fake_download)
    ctx = nw.JobCtx("11111111-1111-1111-1111-111111111111", "lease", 1,
                    {"refs": refs_data, "lines": []}, tmp_path / "job")
    ctx.worker = w
    w.ensure_refs(ctx, ref_urls)
    assert peak == 4
    assert len(ctx.refs) == 4


def test_query_gpu_populates_telemetry_cache_and_manifest_caches_name(tmp_path, monkeypatch):
    calls = []

    class R:
        returncode = 0
        stdout = "RTX 3070 Ti, 8192, 6000, 2192, 42, 68, 185.5\n"

    monkeypatch.setattr(nw.subprocess, "run", lambda cmd, **kw: (calls.append(cmd), R())[1])
    nw._telemetry_cache["t"], nw._telemetry_cache["v"] = None, None
    g = nw.query_gpu()
    assert g["name"] == "RTX 3070 Ti" and g["vram_free_mib"] == 6000
    assert len(calls) == 1

    # read_telemetry hits the cache populated by query_gpu without calling nvidia-smi again
    tel = nw.read_telemetry(runner=lambda *a, **k: pytest.fail("should have used cached telemetry"))
    assert tel == {"gpu_temp_c": 68, "gpu_mem_used_mib": 2192, "gpu_mem_total_mib": 8192,
                   "gpu_util_pct": 42, "gpu_power_w": 185.5}

    # Worker caches GPU name from claim_body so build_manifest does not call gpu_query again
    q_count = 0

    def counting_gpu():
        nonlocal q_count
        q_count += 1
        return {"name": "RTX 3070 Ti", "vram_total_mib": 8192, "vram_free_mib": 6000,
                "gpu_mem_used_mib": 2192, "gpu_util": 42}

    w = _make_worker(tmp_path)
    w.gpu_query = counting_gpu
    w.claim_body([])
    assert q_count == 1
    ctx = nw.JobCtx("11111111-1111-1111-1111-111111111111", "lease", 1,
                    {"settings": {"bitrate": "32k"}, "lines": []}, tmp_path / "job")
    m = w.build_manifest(ctx, {}, time.time())
    assert m["gpu"] == "RTX 3070 Ti"
    assert q_count == 1


def test_pid_alive_fast_path_no_tasklist(monkeypatch):
    if os.name == "nt":
        monkeypatch.setattr(nw.subprocess, "run", lambda *a, **k: pytest.fail("should not spawn tasklist"))
    assert nw._pid_alive(os.getpid()) is True
    assert nw._pid_alive("not-a-pid") is False
    assert nw._pid_alive(-1) is False
    assert nw._pid_alive(99999999) is False


def test_resolve_ips_uses_ttl_cache(monkeypatch):
    lookups = []

    def fake_getaddrinfo(host, port, proto=0):
        lookups.append(host)
        return [(0, 0, 0, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(nw.socket, "getaddrinfo", fake_getaddrinfo)
    with nw._dns_lock:
        nw._dns_cache.clear()
    nw.set_transfer_policy("https://site.example.com")
    assert nw.check_url("https://r2-cache-test.example.net/1")
    assert nw.check_url("https://r2-cache-test.example.net/2")
    assert nw.check_url("https://r2-cache-test.example.net/3")
    assert lookups == ["r2-cache-test.example.net"]


def test_upload_all_refresh_does_not_block_other_threads(tmp_path, monkeypatch):
    w = _make_worker(tmp_path)
    w.sleep_impl = lambda s, ctx=None: None
    jobdir = tmp_path / "job"
    jobdir.mkdir()
    st = {}
    for i in (0, 1):
        p = jobdir / f"L{i:03d}.ogg"
        p.write_bytes(b"oggdata" + bytes([i]))
        st[i] = {"path": p}

    in_refresh = threading.Event()
    other_done = threading.Event()
    seen_0 = [0]

    def fake_req_urls(ctx, files):
        if len(files) == 1 and files[0]["index"] == 0:
            in_refresh.set()
            assert other_done.wait(timeout=5), "other upload thread was blocked by url_lock during refresh"
            return {0: {"url": "http://127.0.0.1:9/up/0-fresh", "key": "k0"}}
        return {f["index"]: {"url": f"http://127.0.0.1:9/up/{f['index']}", "key": f"k{f['index']}"} for f in files}

    def fake_http(method, url, headers=None, data=None, timeout=30, **kw):
        if url.endswith("/up/0"):
            seen_0[0] += 1
            return 403, b""
        if url.endswith("/up/1"):
            assert in_refresh.wait(timeout=5)
            other_done.set()
            return 200, b""
        return 200, b""

    monkeypatch.setattr(w, "request_upload_urls", fake_req_urls)
    monkeypatch.setattr(nw, "http_request", fake_http)
    ctx = nw.JobCtx("11111111-1111-1111-1111-111111111111", "lease", 1,
                    {"settings": {"bitrate": "32k"}, "lines": [{}, {}]}, jobdir)
    ctx.worker = w
    w.upload_all(ctx, st)
    assert st[0]["key"] == "k0" and st[1]["key"] == "k1" and seen_0[0] == 1


def test_ensure_refs_wipes_inflight_clip_and_waits_on_failure(tmp_path, monkeypatch):
    w = _make_worker(tmp_path)
    raw_ok = b"good voice clip data " * 20
    sha_ok = hashlib.sha256(raw_ok).hexdigest()
    raw_bad = b"bad voice clip data " * 20
    sha_bad = hashlib.sha256(raw_bad).hexdigest()

    refs_data = [
        {"sha256": sha_bad, "ext": "ogg", "bytes": len(raw_bad), "text": ""},
        {"sha256": sha_ok, "ext": "ogg", "bytes": len(raw_ok), "text": ""},
    ]
    ref_urls = {
        sha_bad: {"url": "http://127.0.0.1:9/ref/bad"},
        sha_ok: {"url": "http://127.0.0.1:9/ref/ok"},
    }
    captured = {}
    bad_started = threading.Event()
    ok_started = threading.Event()
    ok_finished = threading.Event()

    def fake_download(url, expected_bytes, expected_sha, timeout=60):
        if url.endswith("/bad"):
            bad_started.set()
            ok_started.wait(timeout=5)
            # mismatch triggers JobFail immediately
            return len(raw_bad), "0" * 64, bytearray(raw_bad)
        ok_started.set()
        bad_started.wait(timeout=5)
        time.sleep(0.15)                 # finish slightly after /bad raises JobFail
        buf = bytearray(raw_ok)
        captured["buf"] = buf
        ok_finished.set()
        return len(raw_ok), sha_ok, buf

    monkeypatch.setattr(nw, "download_verified", fake_download)
    ctx = nw.JobCtx("11111111-1111-1111-1111-111111111111", "lease", 1,
                    {"refs": refs_data, "lines": []}, tmp_path / "job")
    ctx.worker = w
    with pytest.raises(nw.JobFail) as ei:
        w.ensure_refs(ctx, ref_urls)
    assert ei.value.reason == "ref_mismatch"
    assert ok_finished.is_set()          # ensure_refs waited for the in-flight thread to exit
    assert ctx.refs == {}                # late thread did not insert into ctx.refs after cancel
    assert all(b == 0 for b in captured["buf"])   # late clip was wiped

