"""2026-12-12 second review: arrow keys on a Linux terminal no longer act as letters, an odd time from the site no longer
stops the board, the label file has a temp name per writer, and the voice engine is fetched by its full commit."""
import json
import os
import sys
import threading

import pytest

from speakstone_worker import identity, keys, setup, stats


# ---- keys: an arrow is no key
@pytest.mark.parametrize("data, want", [
    (b"a", "a"), (b"Q", "q"), (b"\x1b", "\x1b"), (b"\x1b[A", None), (b"\x1b[C", None), (b"\x1bOP", None),
    (b"\x1b[15~", None), (b"", None), (b"\xc3\xa9", "\xe9"), (b"\xff", None), (b"ab", "a"),
])
def test_key_from(data, want):
    assert keys.key_from(data) == want


class _Tty:
    """sys.stdin stand-in on one end of a pseudo-terminal."""
    def __init__(self, fd):
        self.fd = fd

    def fileno(self):
        return self.fd

    def isatty(self):
        return True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
def test_arrow_keys_on_a_terminal_never_reach_a_screen_as_letters(monkeypatch):
    master, slave = os.openpty()
    try:
        monkeypatch.setattr(sys, "stdin", _Tty(slave))
        got = []
        with keys.KeyReader() as reader:                    # single keys, as every menu screen reads them
            for sent in (b"\x1b[A", b"\x1b[C", b"\x1b[D", b"x", b"\x1b"):
                os.write(master, sent)
                got.append(reader.poll(0.5))
            assert reader.poll(0.05) is None                 # nothing left over for the next screen
        assert got == [None, None, None, "x", "\x1b"]
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX terminal")
def test_an_escape_sequence_split_over_two_reads_is_still_dropped(monkeypatch):
    master, slave = os.openpty()
    try:
        monkeypatch.setattr(sys, "stdin", _Tty(slave))
        with keys.KeyReader() as reader:
            os.write(master, b"\x1b")
            threading.Timer(0.01, lambda: os.write(master, b"[B")).start()
            assert reader.poll(0.5) is None
            os.write(master, b"y")
            assert reader.poll(0.5) == "y"
    finally:
        threading.Event().wait(0.05)
        os.close(master)
        os.close(slave)


# ---- the board's time left
class _Answer:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def read(self, n):
        return self.body


@pytest.mark.parametrize("eta, want", [(120, 120), (90.5, 90.5), (0, 0), (None, None), ("120", None), ([1], None),
                                       (-5, None), (True, None), (1e400, None)])
def test_only_a_real_time_from_the_site_reaches_the_board(eta, want):
    body = {"queue": {"queued_lines": 3}, "eta_seconds": eta, "totals": {}}
    q = stats.fetch_queue("https://x", opener=lambda url, timeout=None: _Answer(body))
    assert q["eta_seconds"] == want
    stats.format_duration(stats.time_left(q, 0, 0))          # never raises


# ---- the label file
def test_label_file_is_written_through_a_temp_name_of_its_own(tmp_path, monkeypatch):
    names = []
    real = os.replace
    monkeypatch.setattr(identity.os, "replace", lambda a, b: (names.append(str(a)), real(a, b)))
    identity.save(tmp_path, {"label": "Calm Heron", "tier": "public"}, now=1.0)
    assert names and f".{os.getpid()}." in names[0] and names[0].endswith(".tmp")
    assert identity.cached(tmp_path)["label"] == "Calm Heron"
    assert not list(tmp_path.glob("*.tmp"))


def test_a_failed_label_write_leaves_no_temp_file(tmp_path, monkeypatch):
    def refuse(a, b):
        raise PermissionError("in use")
    monkeypatch.setattr(identity.os, "replace", refuse)
    identity.save(tmp_path, {"label": "Calm Heron"}, now=1.0)
    assert not list(tmp_path.iterdir())


# ---- the voice engine by its full commit
def test_voice_engine_is_fetched_by_its_full_commit():
    assert len(setup.INDEX_TTS_COMMIT) == 40 and setup.INDEX_TTS_COMMIT.startswith("830f6f8")
    assert setup.INDEX_TTS_URL.endswith(f"/archive/{setup.INDEX_TTS_COMMIT}.zip")
