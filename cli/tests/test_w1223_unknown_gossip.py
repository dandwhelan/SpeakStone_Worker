"""Gossip text from a window whose NPC the client would not name (add-on section `unknownGossip`, 2026-12-23).

The Lorewalking instances hide the speaker's GUID and name but not the words. The add-on keeps such lines in a list of
their own and exports them under their own key. The app sends them like every other kind, with two differences:
- they count as sent only when the site's reply names the section, because a site older than it ignores the section,
  still answers "ok", and what counts as sent is cleared from the add-on;
- an entry's place in the list is not part of what it is remembered by.
"""
from speakstone_worker import wowtext

from test_w1124_wowtext_survey import _receipt_keys, _with_receipt
from test_wowtext import make_wow

EARTHEN = "The earthen are a synthesized race."
MATRIX = "It is one of the synthesis matrices."

SV = r'''
SpeakStone_MainDB = {
["harvest"] = {
["quests"] = {
[5650] = {
["completion"] = {
["text"] = "You have passed my test.",
["npcID"] = 3044,
},
},
},
["unknownGossip"] = {
{
["text"] = "The earthen are a synthesized race.",
["unit"] = "hidden",
["char"] = 1,
["seen"] = {
["count"] = 2,
["first"] = 1798000000,
["last"] = 1798000060,
},
["options"] = {
[131001] = "What is a 'subterranean being matrix?'",
},
["ctx"] = {
["map"] = 2248,
["instType"] = "scenario",
["quests"] = {
84370, -- [1]
},
},
}, -- [1]
{
["text"] = "It is one of the synthesis matrices.",
["unit"] = "hidden",
["char"] = 1,
["seen"] = {
["count"] = 1,
["first"] = 1798000100,
["last"] = 1798000100,
},
}, -- [2]
},
["chars"] = {
{
["playerClass"] = "PRIEST",
}, -- [1]
},
},
}
'''
ONLY_UNKNOWN = SV.replace('''["quests"] = {
[5650] = {
["completion"] = {
["text"] = "You have passed my test.",
["npcID"] = 3044,
},
},
},
''', "")
QUEST_KEY = wowtext.sent_key("q", 5650, "completion", "You have passed my test.")
QUIET = dict(say=lambda *_: None)


def _harvest(text=SV):
    return wowtext.parse_saved_variables(text)["SpeakStone_MainDB"]["harvest"]


def _new_site(*_):
    return True, {"new": 1, "unknownGossip": 2}


def _old_site(base, key, source):
    """A site from before the section: reads the rest, and calls an export with nothing else in it empty."""
    if '["quests"]' not in source:
        return False, "That export has no captured text in it yet."
    return True, {"new": 1, "known": 0}


def test_sent_key_matches_the_addon():
    # SentKey("u", text), checked against the add-on's own HashText (SpeakStone_Main.lua) on 2026-12-23
    assert wowtext.sent_key("u", EARTHEN) == 1947411078
    assert wowtext.sent_key("u", "Titan\u2019s word \u2014 \u00e9t\u00e9.\nSecond line.") == 2218043364
    h = _harvest()
    assert wowtext.entry_sent_keys("unknownGossip", 1, h["unknownGossip"][1]) == [wowtext.sent_key("u", EARTHEN)]
    assert wowtext.entry_sent_keys("unknownGossip", 1, {"unit": "hidden"}) == []          # no words, nothing to clear


def test_section_is_exported_under_its_own_key():
    batches, prints, skipped = wowtext.build_batches(_harvest(), {"locale": "enUS", "flavour": "retail"}, set(), "retail")
    assert len(batches) == 1 and len(prints[0]) == 3 and skipped == 0
    exp = wowtext.parse_saved_variables(batches[0])["SpeakStone_MainExport"]
    assert "gossip" not in exp                       # never inside gossip: the site reads those keys as creature IDs
    assert exp["unknownGossip"] == _harvest()["unknownGossip"]     # text, options, place and counts, unchanged
    assert exp["chars"][1]["playerClass"] == "PRIEST"              # `char` points into this list
    # after every other kind, so the lines travel with other entries when there are any
    assert batches[0].index('["quests"]') < batches[0].index('["unknownGossip"]')


def test_place_in_the_list_is_not_part_of_the_fingerprint():
    h = _harvest()
    _, prints, _ = wowtext.build_batches(h, {"locale": "enUS"}, set(), "retail")
    sent = set(prints[0])
    # the add-on cleared the first line: the second is now first, and is not sent again
    h["unknownGossip"] = {1: h["unknownGossip"][2]}
    batches, _, skipped = wowtext.build_batches(h, {"locale": "enUS"}, sent, "retail")
    assert batches == [] and skipped == 2
    # seen again: the entry changed, so it goes once more (as a gossip line does)
    h["unknownGossip"][1]["seen"]["count"] = 2
    batches, prints, _ = wowtext.build_batches(h, {"locale": "enUS"}, sent, "retail")
    assert len(batches) == 1 and len(prints[0]) == 1


def test_new_site_takes_them_and_the_receipt_clears_them(tmp_path):
    root = make_wow(tmp_path, SV)
    rec = _with_receipt(root)
    install = tmp_path / "app"
    install.mkdir()
    s = wowtext.collect_and_send(install, "https://site", "k", poster=_new_site, roots=[root], **QUIET)
    assert (s["entries"], s["waiting"], s["errors"]) == (3, 0, [])
    assert _receipt_keys(rec) == {QUEST_KEY, wowtext.sent_key("u", EARTHEN), wowtext.sent_key("u", MATRIX)}
    s = wowtext.collect_and_send(install, "https://site", "k", poster=_new_site, roots=[root], **QUIET)
    assert (s["uploads"], s["skipped"]) == (0, 3)


def test_older_site_leaves_them_in_the_game(tmp_path):
    root = make_wow(tmp_path, SV)
    rec = _with_receipt(root)
    install = tmp_path / "app"
    install.mkdir()
    said = []
    s = wowtext.collect_and_send(install, "https://site", "k", poster=_old_site, roots=[root], say=said.append)
    # the quest went and is cleared; the two lines are neither counted as sent nor cleared
    assert (s["entries"], s["waiting"], s["errors"]) == (1, 2, [])
    assert _receipt_keys(rec) == {QUEST_KEY}
    assert any("2 lines with no NPC named wait for a site update" in line for line in said)
    assert wowtext.survey(install, roots=[root])[0]["files"][0]["waiting"] == 2      # shown as waiting in Settings
    # next run: only those lines are left, the old site calls that export empty. Not an error, still waiting.
    s = wowtext.collect_and_send(install, "https://site", "k", poster=_old_site, roots=[root], **QUIET)
    assert (s["entries"], s["uploads"], s["waiting"], s["errors"]) == (0, 0, 2, [])
    assert _receipt_keys(rec) == {QUEST_KEY}
    log = "\n".join(wowtext.recent_uploads(install))
    assert "2 lines with no NPC named kept for later" in log and "NOT SENT" not in log
    # the site is updated: they go, once, and are cleared
    s = wowtext.collect_and_send(install, "https://site", "k", poster=_new_site, roots=[root], **QUIET)
    assert (s["entries"], s["waiting"]) == (2, 0)
    assert _receipt_keys(rec) == {QUEST_KEY, wowtext.sent_key("u", EARTHEN), wowtext.sent_key("u", MATRIX)}


def test_a_store_with_only_such_lines(tmp_path):
    root = make_wow(tmp_path, ONLY_UNKNOWN)
    rec = _with_receipt(root)
    install = tmp_path / "app"
    install.mkdir()
    # an "ok" that does not name the section (any reply but the new site's) confirms nothing
    s = wowtext.collect_and_send(install, "https://site", "k", poster=lambda *a: (True, {"new": 0}), roots=[root], **QUIET)
    assert (s["entries"], s["uploads"], s["waiting"]) == (0, 0, 2)
    assert _receipt_keys(rec) == set()
    # the new site says how many it took, 0 included (all known already): that is a confirmation
    s = wowtext.collect_and_send(install, "https://site", "k", poster=lambda *a: (True, {"unknownGossip": 0}),
                                 roots=[root], **QUIET)
    assert (s["entries"], s["waiting"]) == (2, 0)
    assert _receipt_keys(rec) == {wowtext.sent_key("u", EARTHEN), wowtext.sent_key("u", MATRIX)}


def test_a_real_failure_with_other_entries_is_still_an_error(tmp_path):
    root = make_wow(tmp_path, SV)
    install = tmp_path / "app"
    install.mkdir()
    s = wowtext.collect_and_send(install, "https://site", "k", poster=lambda *a: (False, "Could not reach the site."),
                                 roots=[root], **QUIET)
    assert s["entries"] == 0 and len(s["errors"]) == 1
