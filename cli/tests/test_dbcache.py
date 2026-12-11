"""The game's DBCache.bin: BroadcastText rows read from it and sent to the site (dbcache.py)."""
import base64
import struct

import pytest

from speakstone_worker import dbcache, wowtext

OTHER_TABLE = 0x11111111


def bt_row(text, female="", rid=1):
    """A BroadcastText hotfix row in the 12.x layout: two C strings, then ID and the fixed fields."""
    tail = struct.pack("<iiiHiIi2I3H3H", rid, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)
    return text.encode() + b"\0" + female.encode() + b"\0" + tail


def entry(table, record, data, status=1, push=-1, version=9):
    if version == 9:
        head = struct.pack("<IiiiIiiB3x", dbcache.MAGIC, 3, push, 7, table, record, len(data), status)
    elif version == 8:
        head = struct.pack("<IiiIiiB3x", dbcache.MAGIC, push, 7, table, record, len(data), status)
    else:
        head = struct.pack("<IiIiiB3x", dbcache.MAGIC, push, table, record, len(data), status)
    return head + data


def cache(entries, version=9, build=71401):
    return struct.pack("<Iii", dbcache.MAGIC, version, build) + b"\0" * 32 + b"".join(entries)


def sample(version=9):
    return cache([
        entry(dbcache.BROADCAST_TEXT, 500, bt_row("Well met, $n.", "Well met, $n.", 500), version=version),
        entry(OTHER_TABLE, 9, b"item bytes", version=version),                       # another table: never sent
        entry(dbcache.BROADCAST_TEXT, 501, bt_row("Gone."), status=2, version=version),  # deleted: not sent
        entry(dbcache.BROADCAST_TEXT, 502, bt_row("Mind the gap.", rid=502), push=1234, version=version),
    ], version=version)


@pytest.mark.parametrize("version", [9, 8, 7])
def test_parse_keeps_only_valid_broadcast_text(version):
    v, build, rows = dbcache.parse(sample(version))
    assert (v, build) == (version, 71401)
    assert [r["id"] for r in rows] == [500, 502]
    assert rows[0]["data"].startswith(b"Well met, $n.\0")
    assert rows[1]["push"] == 1234


def test_parse_stops_at_a_torn_tail_and_keeps_what_came_before():
    raw = sample()
    torn = raw + entry(dbcache.BROADCAST_TEXT, 503, bt_row("Half"))[:-5]
    assert [r["id"] for r in dbcache.parse(torn)[2]] == [500, 502]
    garbage = raw + b"not an entry at all, just bytes"
    assert [r["id"] for r in dbcache.parse(garbage)[2]] == [500, 502]


def test_parse_refuses_what_is_not_a_hotfix_cache():
    with pytest.raises(dbcache.CacheError):
        dbcache.parse(b"SpeakStone_MainDB = {}")
    with pytest.raises(dbcache.CacheError):
        dbcache.parse(struct.pack("<Iii", dbcache.MAGIC, 4, 1) + b"\0" * 32)


def make_install(tmp_path, game="_retail_", locale="enUS", raw=None):
    root = tmp_path / "World of Warcraft"
    adb = root / game / "Cache" / "ADB" / locale
    adb.mkdir(parents=True)
    (root / game / "WTF").mkdir(parents=True, exist_ok=True)
    (adb / "DBCache.bin").write_bytes(raw if raw is not None else sample())
    return root


def test_find_caches_is_retail_and_forever_only(tmp_path):
    root = make_install(tmp_path)
    make_install(tmp_path / "other", game="_classic_era_")
    make_install(tmp_path / "third", game="_forever_")
    games = wowtext.find_games([root, tmp_path / "other" / "World of Warcraft", tmp_path / "third" / "World of Warcraft"])
    found = dbcache.find_caches(games)
    assert sorted((g.name, loc, [f.name for f in fs]) for g, loc, fs in found) == [
        ("_forever_", "enUS", ["DBCache.bin"]), ("_retail_", "enUS", ["DBCache.bin"])]


def test_forever_is_sent_as_its_own_flavour_and_retail_prints_are_unchanged(tmp_path):
    # 1.2.38: Forever reuses retail's ids, so the same id and bytes from each game are two different lines
    root = make_install(tmp_path)
    (root / "_forever_" / "WTF").mkdir(parents=True)
    forever = root / "_forever_" / "Cache" / "ADB" / "enUS"
    forever.mkdir(parents=True)
    (forever / "DBCache.bin").write_bytes(sample())
    install = tmp_path / "app"
    install.mkdir()
    post = Poster()
    dbcache.collect_and_send(install, "https://x", "k", wowtext.find_games([root]), poster=post, say=lambda *_: None)
    assert sorted(p["flavour"] for p in post.calls) == ["forever", "retail"]
    assert len({len(p["rows"]) for p in post.calls}) == 1
    row = {"id": 5, "data": b"Hi"}
    assert dbcache.row_print("enUS", row) == dbcache.row_print("enUS", row, "retail")
    assert dbcache.row_print("enUS", row, "forever") != dbcache.row_print("enUS", row)


def test_session_tmp_files_are_read_and_the_newest_build_wins(tmp_path):
    root = make_install(tmp_path)
    folder = root / "_retail_" / "Cache" / "ADB" / "enUS"
    newer = cache([entry(dbcache.BROADCAST_TEXT, 500, bt_row("Well met, traveller.", rid=500)),
                   entry(dbcache.BROADCAST_TEXT, 600, bt_row("Only in this session.", rid=600))], build=71500)
    (folder / "DBCache.bin3.tmp").write_bytes(newer)
    (folder / "DBCache.bin4.tmp").write_bytes(b"XFTH half-writ")      # being written: skipped quietly
    (folder / "Other.bin").write_bytes(newer)                          # not a text cache: never read
    install = tmp_path / "app"
    install.mkdir()
    post = Poster()
    s = dbcache.collect_and_send(install, "https://x", "k", wowtext.find_games([root]), poster=post,
                                 say=lambda *_: None)
    assert s["errors"] == []
    by_build = {p["build"]: sorted(r["id"] for r in p["rows"]) for p in post.calls}
    assert by_build == {71401: [502], 71500: [500, 600]}
    sent500 = next(r for p in post.calls for r in p["rows"] if r["id"] == 500)
    assert base64.b64decode(sent500["data"]).startswith(b"Well met, traveller.")


class Poster:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, base, key, payload):
        self.calls.append(payload)
        return (True, {"new": len(payload["rows"])}) if self.ok else (False, "The site is down.")


def test_send_once_then_only_what_changed(tmp_path):
    root = make_install(tmp_path)
    install = tmp_path / "app"
    install.mkdir()
    games = wowtext.find_games([root])
    post = Poster()
    s = dbcache.collect_and_send(install, "https://x", "k", games, poster=post, say=lambda *_: None)
    assert s["sent"] == 2 and s["new"] == 2
    p = post.calls[0]
    assert (p["locale"], p["build"], p["flavour"]) == ("enUS", 71401, "retail")
    assert base64.b64decode(p["rows"][0]["data"]).startswith(b"Well met")

    dbcache.collect_and_send(install, "https://x", "k", games, poster=post, say=lambda *_: None)
    assert len(post.calls) == 1                         # nothing new: nothing sent

    changed = cache([entry(dbcache.BROADCAST_TEXT, 500, bt_row("Well met, friend.", rid=500))])
    (root / "_retail_" / "Cache" / "ADB" / "enUS" / "DBCache.bin").write_bytes(changed)
    dbcache.collect_and_send(install, "https://x", "k", games, poster=post, say=lambda *_: None)
    assert [r["id"] for r in post.calls[-1]["rows"]] == [500]


def test_a_failed_send_keeps_everything_for_next_time(tmp_path):
    root = make_install(tmp_path)
    install = tmp_path / "app"
    install.mkdir()
    games = wowtext.find_games([root])
    s = dbcache.collect_and_send(install, "https://x", "k", games, poster=Poster(ok=False), say=lambda *_: None)
    assert s["sent"] == 0 and s["errors"]
    post = Poster()
    dbcache.collect_and_send(install, "https://x", "k", games, poster=post, say=lambda *_: None)
    assert len(post.calls[0]["rows"]) == 2


def test_the_wow_text_send_also_sends_the_cache_even_without_the_add_on(tmp_path):
    root = make_install(tmp_path)
    install = tmp_path / "app"
    install.mkdir()
    post = Poster()
    s = wowtext.collect_and_send(install, "https://x", "k", roots=[root], say=lambda *_: None,
                                 poster=lambda *a: pytest.fail("no add-on text to send"), poster_caches=post)
    assert s["files"] == 0 and s["cacheLines"] == 2


def test_test_realm_caches_are_never_sent(tmp_path):
    root = make_install(tmp_path, game="_ptr_")
    install = tmp_path / "app"
    install.mkdir()
    post = Poster()
    wowtext.collect_and_send(install, "https://x", "k", roots=[root], say=lambda *_: None, poster_caches=post)
    assert post.calls == []
