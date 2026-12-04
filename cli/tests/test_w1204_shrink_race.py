"""1.2.31: two workers on one install converted gpt.pth together (2026-11-29). torch.save named the records inside after
the file it wrote (gpt.pth.<pid>.part), so the two runs made different bytes and the note could describe the other run's
file. The model hash then matched nothing on the queue and the worker sat at "waiting for work" for days."""
import json
import os
import sys
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import net_worker as nw  # noqa: E402
from test_net_worker_core import _load_engine_module  # noqa: E402


def _torch_zip(path, prefix, records):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        for name, data in records:
            z.writestr(f"{prefix}/{name}", data)


RECORDS = [("data.pkl", b"pickle"), ("data/0", b"\x01\x02" * 50), (".data/serialization_id", b"123")]


def test_content_hash_ignores_the_archive_folder_name(tmp_path):
    a, b = tmp_path / "a.pth", tmp_path / "b.pth"
    _torch_zip(a, "gpt.pth.111", RECORDS)
    _torch_zip(b, "gpt", list(reversed(RECORDS)))
    assert a.read_bytes() != b.read_bytes()
    assert nw.torch_zip_content_sha256(a) == nw.torch_zip_content_sha256(b) is not None
    _torch_zip(tmp_path / "c.pth", "gpt", RECORDS[:-1] + [(".data/serialization_id", b"124")])
    assert nw.torch_zip_content_sha256(tmp_path / "c.pth") != nw.torch_zip_content_sha256(a)
    (tmp_path / "d.pth").write_bytes(b"not a zip")
    assert nw.torch_zip_content_sha256(tmp_path / "d.pth") is None


def _model(tmp_path, prefix):
    d = tmp_path / "model"
    d.mkdir()
    (d / "config.yaml").write_text("x")
    _torch_zip(d / "gpt.pth", prefix, RECORDS)
    return d


def test_a_note_naming_the_other_runs_file_still_hashes_as_the_original(tmp_path, monkeypatch):
    # What the original float32 model hashes as: the same folder with the original's sha256 and size in place.
    orig_sha, orig_size = "b" * 64, 3000
    d = _model(tmp_path, "gpt.pth.222")              # the file this run left
    other = tmp_path / "other.pth"
    _torch_zip(other, "gpt.pth.111", RECORDS)        # the file the note was written for
    size = (d / "gpt.pth").stat().st_size
    assert other.stat().st_size == size
    note = {"gpt.pth": {"sha256": orig_sha, "size": orig_size, "fp16_sha256": nw.sha256_file(str(other)),
                        "fp16_size": size}}
    (d / nw.FP16_NOTE).write_text(json.dumps(note))
    good_note = dict(note["gpt.pth"], fp16_sha256=nw.sha256_file(str(d / "gpt.pth")))
    (tmp_path / "ref").mkdir()
    expected_dir = _model(tmp_path / "ref", "gpt.pth.222")
    (expected_dir / nw.FP16_NOTE).write_text(json.dumps({"gpt.pth": good_note}))
    expected = nw.compute_model_hash(expected_dir)

    monkeypatch.setattr(nw, "KNOWN_FP16_CONTENT", {})
    assert nw.compute_model_hash(d) != expected      # unknown content: never trusted
    monkeypatch.setattr(nw, "KNOWN_FP16_CONTENT",
                        {nw.torch_zip_content_sha256(d / "gpt.pth"): (orig_sha, orig_size)})
    assert nw.compute_model_hash(d) == expected      # known content: hashes as the original
    note["gpt.pth"]["sha256"] = "c" * 64             # a note that names another original is not overridden
    (d / nw.FP16_NOTE).write_text(json.dumps(note))
    assert nw.compute_model_hash(d) != expected


def test_the_shipped_constant_is_the_indextts2_conversion():
    (content, (sha, size)), = nw.KNOWN_FP16_CONTENT.items()
    assert nw.HASH_RE.match(content) and nw.HASH_RE.match(sha) and size == 3484663079


def _engine_model(tmp_path):
    d = tmp_path / "m"
    d.mkdir()
    (d / "gpt.pth").write_bytes(b"F" * 64)
    return d


def test_shrink_leaves_a_model_another_worker_is_converting(tmp_path, monkeypatch):
    m = _load_engine_module(monkeypatch)
    d = _engine_model(tmp_path)
    (d / m.SHRINK_LOCK).write_text("999 0")
    calls = []
    m.torch.load = lambda *a, **k: calls.append(a) or {}
    assert m.shrink_model(d) == 0
    assert calls == [] and (d / "gpt.pth").read_bytes() == b"F" * 64
    assert (d / m.SHRINK_LOCK).exists()              # the other worker's lock is not touched


def test_a_stale_lock_is_taken_and_everything_is_cleaned_up(tmp_path, monkeypatch):
    m = _load_engine_module(monkeypatch)
    d = _engine_model(tmp_path)
    lock = d / m.SHRINK_LOCK
    lock.write_text("999 0")
    old = time.time() - m.SHRINK_LOCK_STALE - 60
    os.utime(lock, (old, old))

    def boom(*a, **k):
        raise ValueError("no torch here")
    m.torch.load = boom
    assert m.shrink_model(d) == 1                    # the conversion itself failed (stub torch)...
    assert (d / "gpt.pth").read_bytes() == b"F" * 64 # ...leaving the float32 file as it was
    assert not lock.exists()
    assert not [p for p in d.iterdir() if p.name.startswith(".shrink.")]


def test_an_already_converted_model_takes_no_lock(tmp_path, monkeypatch):
    m = _load_engine_module(monkeypatch)
    d = _engine_model(tmp_path)
    (d / m.FP16_NOTE).write_text(json.dumps({"gpt.pth": {"fp16_size": 64}}))
    taken = []
    monkeypatch.setattr(m, "_take_shrink_lock", lambda dd: taken.append(dd))
    assert m.shrink_model(d) == 0 and taken == []


def _broken_install(tmp_path, this_prefix, other_prefix):
    """A model whose note describes another run's conversion, as two workers left it on 2026-11-29."""
    d = _model(tmp_path, this_prefix)
    other = tmp_path / "other.pth"
    _torch_zip(other, other_prefix, RECORDS)
    note = {"gpt.pth": {"sha256": "b" * 64, "size": 3000, "fp16_sha256": nw.sha256_file(str(other)),
                        "fp16_size": other.stat().st_size}}
    (d / nw.FP16_NOTE).write_text(json.dumps(note))
    return d


def _hash_of_a_good_install(tmp_path, prefix):
    (tmp_path / "ref").mkdir()
    g = _model(tmp_path / "ref", prefix)
    (g / nw.FP16_NOTE).write_text(json.dumps({"gpt.pth": {
        "sha256": "b" * 64, "size": 3000, "fp16_sha256": nw.sha256_file(str(g / "gpt.pth")),
        "fp16_size": (g / "gpt.pth").stat().st_size}}))
    return nw.compute_model_hash(g)


def test_a_cached_wrong_hash_does_not_survive_the_repair(tmp_path, monkeypatch):
    d = _broken_install(tmp_path, "gpt.pth.222", "gpt.pth.111")
    cache = tmp_path / "work" / "model_hash.json"
    monkeypatch.setattr(nw, "KNOWN_FP16_CONTENT", {})
    wrong = nw.compute_model_hash(d, cache)
    cache.write_text(json.dumps({"files": nw.list_model_files(d), "hash": wrong}))     # as 1.2.30 wrote it
    monkeypatch.setattr(nw, "KNOWN_FP16_CONTENT", {nw.torch_zip_content_sha256(d / "gpt.pth"): ("b" * 64, 3000)})
    right = _hash_of_a_good_install(tmp_path, "gpt.pth.222")
    assert wrong != right
    assert nw.compute_model_hash(d, cache) == right
    assert nw.compute_model_hash(d, cache) == right                                    # and the cache now holds it
    assert json.loads((d / nw.FP16_NOTE).read_text())["gpt.pth"]["fp16_sha256"] == nw.sha256_file(str(d / "gpt.pth"))


def test_a_note_for_a_file_of_another_size_is_repaired_too(tmp_path, monkeypatch):
    d = _broken_install(tmp_path, "gpt.pth.12345", "gpt.pth.9876")                    # pids of different lengths
    assert json.loads((d / nw.FP16_NOTE).read_text())["gpt.pth"]["fp16_size"] != (d / "gpt.pth").stat().st_size
    monkeypatch.setattr(nw, "KNOWN_FP16_CONTENT", {nw.torch_zip_content_sha256(d / "gpt.pth"): ("b" * 64, 3000)})
    assert nw.compute_model_hash(d) == _hash_of_a_good_install(tmp_path, "gpt.pth.12345")


def test_the_worker_repairs_the_note_before_deciding_to_convert(tmp_path, monkeypatch):
    from test_net_worker_core import make_worker
    w, _ = make_worker(tmp_path, monkeypatch)
    d = _broken_install(tmp_path, "gpt.pth.12345", "gpt.pth.9876")
    monkeypatch.setattr(nw, "KNOWN_FP16_CONTENT", {nw.torch_zip_content_sha256(d / "gpt.pth"): ("b" * 64, 3000)})
    ran = []
    monkeypatch.setattr(nw.subprocess, "run", lambda cmd, **kw: ran.append(cmd))
    w.shrink_model(d)
    assert ran == []                                                 # no 1.7 GB reload just to find it converted
    assert json.loads((d / nw.FP16_NOTE).read_text())["gpt.pth"]["fp16_size"] == (d / "gpt.pth").stat().st_size


def test_cleanup_removes_a_stopped_conversions_folder_unless_one_is_running(tmp_path):
    work, install = tmp_path / "work", tmp_path / "install"
    model = install / "IndexTTS-2"
    (model / ".shrink.4242").mkdir(parents=True)
    (model / ".shrink.4242" / "gpt.pth").write_bytes(b"h" * 1000)
    work.mkdir()
    (model / nw.SHRINK_LOCK).write_text("1 1")
    nw.cleanup_after_update(work, install, model)
    assert (model / ".shrink.4242").exists()                         # a conversion holds the lock: left alone
    (model / nw.SHRINK_LOCK).unlink()
    assert nw.cleanup_after_update(work, install, model) >= 1000
    assert not (model / ".shrink.4242").exists()


def test_a_worker_waits_while_another_converts(tmp_path, monkeypatch):
    from test_net_worker_core import make_worker
    w, _ = make_worker(tmp_path, monkeypatch)
    d = tmp_path / "m"
    d.mkdir()
    lock = d / nw.SHRINK_LOCK
    lock.write_text("1 1")
    slept = []

    def sleep(s):
        slept.append(s)
        if len(slept) == 3:
            lock.unlink()
    monkeypatch.setattr(nw.time, "sleep", sleep)
    w.wait_for_conversion(d)
    assert len(slept) == 3
    old = time.time() - nw.SHRINK_LOCK_STALE - 60
    lock.write_text("1 1")
    os.utime(lock, (old, old))
    slept.clear()
    w.wait_for_conversion(d)
    assert slept == []                                               # a stale lock is not waited on
