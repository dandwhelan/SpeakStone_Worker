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
