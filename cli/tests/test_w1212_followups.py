"""2026-12-12 follow-ups: the "already sent" lists stop growing for ever, every add-on state write is under the add-on
lock, \\ddd escapes in saved variables are bytes, and the self-update download has a size limit."""
import io
import json
import threading
import time
from pathlib import Path

import pytest

from speakstone_worker import addons, dbcache, sentlog, update, wowtext

from test_dbcache import Poster, make_install
from test_update_tray import GOOD, PAYLOAD, fetch_with, release_json
from test_w1124_addon_update import FakeGitHub, make_game
from test_wowtext import make_wow

DAY = 86400


# ---- sentlog: the file format, old and new
def test_an_old_list_file_is_read_as_seen_today(tmp_path):
    p = tmp_path / "sent.json"
    p.write_text(json.dumps({"sent": ["a", "b"], "last_run": 1}), encoding="utf-8")
    s = sentlog.load(p, now=100 * DAY)
    assert set(s) == {"a", "b"} and s.days == {"a": 100, "b": 100}


def test_the_new_file_still_reads_in_an_older_version(tmp_path):
    p = tmp_path / "sent.json"
    s = sentlog.SentSet(now=100 * DAY)
    s.update(["a", "b"])
    sentlog.save(p, s, last=5)
    d = json.loads(p.read_text(encoding="utf-8"))
    assert set(d.get("sent", [])) == {"a", "b"} and d["last_run"] == 5       # what 1.2.38 and before do
    assert not s.changed and not list(tmp_path.glob("*.tmp"))


def test_a_plain_set_still_saves(tmp_path):
    p = tmp_path / "sent.json"
    sentlog.save(p, {"x"})
    assert set(sentlog.load(p)) == {"x"}


@pytest.mark.parametrize("raw", ["", "nope", "[1, 2]", '{"sent": 5}', '{"sent": {"a": "x", "b": true}}'])
def test_a_bad_file_never_raises(tmp_path, raw):
    p = tmp_path / "sent.json"
    p.write_text(raw, encoding="utf-8")
    s = sentlog.load(p, now=10 * DAY)
    assert all(d == 10 for d in s.days.values())


def test_a_lookup_marks_seen_and_prune_drops_only_the_unseen():
    s = sentlog.SentSet({"old": 1, "seen": 1, "recent": 300 - 10}, now=300 * DAY)
    assert "seen" in s and "missing" not in s
    assert s.days["seen"] == 300 and s.changed
    assert s.prune() == 1
    assert set(s) == {"seen", "recent"}


# ---- dbcache: prune after a clean run only, write only on a change
def _dbcache_run(tmp_path, post):
    root = tmp_path / "World of Warcraft"
    if not root.exists():
        make_install(tmp_path)
    install = tmp_path / "app"
    install.mkdir(exist_ok=True)
    return install, dbcache.collect_and_send(install, "https://x", "k", wowtext.find_games([root]), poster=post,
                                             say=lambda *_: None)


def _age(path, fp, days_ago):
    d = json.loads(path.read_text(encoding="utf-8"))
    d["sent"][fp] = sentlog.day_of() - days_ago
    path.write_text(json.dumps(d), encoding="utf-8")


def test_dbcache_drops_long_unseen_prints_after_a_clean_run(tmp_path):
    install, _ = _dbcache_run(tmp_path, Poster())
    path = install / dbcache.STATE_NAME
    _age(path, "gone-from-the-cache", 400)
    _, s = _dbcache_run(tmp_path, Poster())
    assert s["errors"] == []
    left = json.loads(path.read_text(encoding="utf-8"))["sent"]
    assert "gone-from-the-cache" not in left and len(left) == 2


def test_dbcache_keeps_old_prints_when_a_post_fails(tmp_path):
    install, _ = _dbcache_run(tmp_path, Poster())
    path = install / dbcache.STATE_NAME
    _age(path, "gone-from-the-cache", 400)
    cache = tmp_path / "World of Warcraft" / "_retail_" / "Cache" / "ADB" / "enUS" / "DBCache.bin"
    cache.write_bytes(cache.read_bytes()[:-4] + b"\x01\x02\x03\x04")     # a changed row, so there is a post to fail
    _dbcache_run(tmp_path, Poster(ok=False))
    assert "gone-from-the-cache" in json.loads(path.read_text(encoding="utf-8"))["sent"]


def test_dbcache_does_not_rewrite_an_unchanged_list(tmp_path, monkeypatch):
    _dbcache_run(tmp_path, Poster())
    saves = []
    real = sentlog.save
    monkeypatch.setattr(sentlog, "save", lambda *a, **k: (saves.append(a), real(*a, **k)))
    post = Poster()
    _dbcache_run(tmp_path, post)
    assert post.calls == [] and saves == []


# ---- wowtext: prune after every file read, not after a read error
def _wow_run(tmp_path, root):
    install = tmp_path / "app"
    install.mkdir(exist_ok=True)
    poster = lambda base, key, src: (True, {"new": 2, "known": 0})
    return install, wowtext.collect_and_send(install, "https://site", "k", poster=poster, roots=[root],
                                             say=lambda *_: None)


def test_wowtext_drops_long_unseen_prints_after_a_clean_run(tmp_path):
    root = make_wow(tmp_path)
    install, _ = _wow_run(tmp_path, root)
    path = install / wowtext.STATE_NAME
    before = set(json.loads(path.read_text(encoding="utf-8"))["sent"])
    _age(path, "cleared-by-the-addon", 400)
    _wow_run(tmp_path, root)
    assert set(json.loads(path.read_text(encoding="utf-8"))["sent"]) == before


def test_wowtext_keeps_old_prints_when_a_file_cannot_be_read(tmp_path):
    root = make_wow(tmp_path)
    install, _ = _wow_run(tmp_path, root)
    path = install / wowtext.STATE_NAME
    _age(path, "cleared-by-the-addon", 400)
    next(root.rglob("SpeakStone_Main.lua")).write_text("SpeakStone_MainDB = {", encoding="utf-8")
    _, s = _wow_run(tmp_path, root)
    assert s["errors"]
    assert "cleared-by-the-addon" in json.loads(path.read_text(encoding="utf-8"))["sent"]


# ---- \ddd escapes are bytes
@pytest.mark.parametrize("lua, want", [
    (r'"caf\195\169!"', "café!"),
    (r'"\226\128\148ok"', "—ok"),
    (r'"a\195"', "a�"),                         # half a character: replaced, never an error
    (r'"\72\105\n\195\169"', "Hi\né"),
])
def test_decimal_escapes_are_utf8_bytes(lua, want):
    assert wowtext.parse_saved_variables(f"X = {lua}")["X"] == want


# ---- every add-on state write is under the add-on lock
def _hold_in_thread(install):
    """Hold the lock from another thread until the returned event is set."""
    got, release = threading.Event(), threading.Event()

    def hold():
        with addons.exclusive(install) as held:
            assert held
            got.set()
            release.wait(5)
    t = threading.Thread(target=hold)
    t.start()
    assert got.wait(5)
    return release, t


def test_the_lock_nests_in_one_thread_and_is_refused_to_another(tmp_path):
    with addons.exclusive(tmp_path) as a:
        with addons.exclusive(tmp_path) as b:
            assert a and b
        res = []
        t = threading.Thread(target=lambda: res.append(addons.exclusive(tmp_path).__enter__()))
        t.start()
        t.join()
        assert res == [False]
    with addons.exclusive(tmp_path) as again:                          # released after the outer block
        assert again


def test_menu_actions_give_up_when_a_check_runs_past_the_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(addons, "MENU_WAIT", 0.05)
    g = make_game(tmp_path, {"SpeakStone_Main": "6.1.2"})
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.2", "SpeakStone_Pack_Legion": "1.0.0"})
    install = tmp_path / "app"
    install.mkdir()
    release, t = _hold_in_thread(install)
    try:
        res = addons.install_addons(install, g, ["SpeakStone_Pack_Legion"], latest=gh.latest,
                                    running=lambda _g: False)
        assert res["problems"] == [addons.BUSY] and res["installed"] == []
        assert not (g / "Interface" / "AddOns" / "SpeakStone_Pack_Legion").exists()
        assert addons.uninstall_addons(install, g, ["SpeakStone_Main"], running=lambda _g: False)["problems"] == [
            addons.BUSY]
        assert (g / "Interface" / "AddOns" / "SpeakStone_Main").is_dir()
        assert addons.repair_addons(install, g, [])["problems"] == [addons.BUSY]
        assert addons.replace_retired(install, g, [])["problems"] == [addons.BUSY]
        assert addons.check_and_update(install, roots=[]) is None
    finally:
        release.set()
        t.join()


def test_background_run_writes_state_only_while_holding_the_lock(tmp_path, monkeypatch):
    install = tmp_path / "app"
    install.mkdir()
    folder = tmp_path / "wow" / "_retail_"
    folder.mkdir(parents=True)
    state = {"last_check": 0, "games": {"_retail_": {"folder": str(folder), "new_addons": ["SpeakStone_Pack_New"],
                                                     "missing": ["SpeakStone_Pack_Gone"]}}}
    addons.save_state(install, state)
    writes, installs = [], []
    real_save = addons.save_state

    def save(inst, st):
        writes.append(getattr(addons._HELD, "depth", 0))
        real_save(inst, st)
    monkeypatch.setattr(addons, "save_state", save)
    monkeypatch.setattr(addons, "_check_and_update", lambda *a, **k: {"games": {}, "updated_base": False, "errors": 0})

    def auto(inst, game, names, ensure_base=False, log=None):
        installs.append(getattr(addons._HELD, "depth", 0))
        addons._update_state_after_install(inst, "_retail_", names)
        return {"installed": names}
    settings = {"wow_folder": "", "update_addons": True, "detect_missing_addons": True, "detect_new_addons": True,
                "auto_install_new_addons": True}
    addons.maybe_update(install, settings, auto_installer=auto, on_alert=lambda m: None)
    assert installs == [2] or installs == [1]                          # inside maybe_update's hold (nested or not)
    assert writes and all(d >= 1 for d in writes)                      # the auto-install and last_notified saves
    assert "last_notified" in addons.load_state(install)
    assert getattr(addons._HELD, "depth", 0) == 0


def test_a_menu_action_waits_for_a_check_that_ends_soon_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(addons, "MENU_WAIT", 5)
    monkeypatch.setattr(addons, "LOCK_POLL", 0.02)
    g = make_game(tmp_path, {"SpeakStone_Main": "6.1.2"})
    install = tmp_path / "app"
    install.mkdir()
    release, t = _hold_in_thread(install)
    threading.Timer(0.3, release.set).start()
    said = []
    res = addons.uninstall_addons(install, g, ["SpeakStone_Main"], running=lambda _g: False, log=said.append)
    t.join()
    assert res["removed"] == ["SpeakStone_Main"] and res["problems"] == []
    assert said[0] == addons.WAITING and said.count(addons.WAITING) == 1


def test_a_free_lock_is_taken_at_once_without_a_waiting_line(tmp_path):
    g = make_game(tmp_path, {"SpeakStone_Main": "6.1.2"})
    install = tmp_path / "app"
    install.mkdir()
    said = []
    res = addons.uninstall_addons(install, g, ["SpeakStone_Main"], running=lambda _g: False, log=said.append)
    assert res["removed"] == ["SpeakStone_Main"] and addons.WAITING not in said


def test_background_run_skips_while_a_menu_action_holds_the_lock(tmp_path, monkeypatch):
    install = tmp_path / "app"
    install.mkdir()
    ran = []
    monkeypatch.setattr(addons, "_check_and_update", lambda *a, **k: ran.append(1))
    release, t = _hold_in_thread(install)
    try:
        started = time.monotonic()
        assert addons.maybe_update(install, {"wow_folder": ""}) is False
        assert time.monotonic() - started < 1                        # the background run never waits
    finally:
        release.set()
        t.join()
    assert ran == []


# ---- the self-update download has a size limit
class _Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def test_download_stops_past_the_limit_and_keeps_a_small_one(tmp_path, monkeypatch):
    class Opener:
        def open(self, req, timeout=None):
            return _Body(b"x" * 3_000_000)
    monkeypatch.setattr(update, "_opener", lambda: Opener())
    with pytest.raises(update.UpdateError):
        update.http_download(GOOD + "a.exe", tmp_path / "big", max_bytes=2_000_000)
    update.http_download(GOOD + "a.exe", tmp_path / "ok", max_bytes=4_000_000)
    assert (tmp_path / "ok").stat().st_size == 3_000_000


def test_release_size_is_read_and_a_huge_one_refused():
    data = release_json()
    for a in data["assets"]:
        a["size"] = 1234
    assert update.pick_release(data, "linux").size == 1234
    for a in data["assets"]:
        a["size"] = update.MAX_BYTES + 1
    with pytest.raises(update.UpdateError):
        update.pick_release(data, "linux")
    for a in data["assets"]:
        a["size"] = "lots"
    assert update.pick_release(data, "linux").size is None


def test_a_download_of_the_wrong_size_is_deleted(tmp_path, monkeypatch):
    real = update.Release
    monkeypatch.setattr(update, "Release", lambda *a: real(*a, size=len(PAYLOAD) + 1))
    err, exe, ran = fetch_with(tmp_path)
    assert isinstance(err, update.UpdateError) and "size" in str(err)
    assert not list(Path(exe).parent.glob("*.new*")) and ran == []
