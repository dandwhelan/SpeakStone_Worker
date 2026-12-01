"""Add-on install, missing/new detection, ignore list, alerts, tray & Add-ons Manager UI. All network calls are fakes."""
import io
import os
import shutil
import zipfile
from pathlib import Path

import pytest
from rich.console import Console

from speakstone_worker import addons, board, cli, firstrun, settings, tray


def make_game(tmp_path, installed=None, game="_retail_"):
    g = tmp_path / "World of Warcraft" / game
    (g / "WTF").mkdir(parents=True, exist_ok=True)
    (g / "Interface" / "AddOns").mkdir(parents=True, exist_ok=True)
    for name, ver in (installed or {}).items():
        d = g / "Interface" / "AddOns" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{name}.toc").write_text(f"## Title: {name}\n## Version: {ver}\n", encoding="utf-8")
    return g


def make_zip(path, name, version):
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{name}/{name}.toc", f"## Title: {name}\n## Version: {version}\n")
        z.writestr(f"{name}/Core.lua", f"-- {name} {version}\n")
    return path


class FakeGitHub:
    def __init__(self, tmp_path, releases, repos=None):
        self.dir = tmp_path / "gh"
        self.dir.mkdir(exist_ok=True)
        self.releases = dict(releases)
        self.repos = repos if repos is not None else [{"name": n, "archived": False, "disabled": False} for n in releases]
        self.zips = {n: make_zip(self.dir / f"{n}-v{v}.zip", n, v) for n, v in releases.items()}
        self.downloads = []

    def get_repos(self, url):
        assert "/users/dandwhelan/repos" in url
        return list(self.repos)

    def latest(self, name):
        if name not in self.releases:
            return None
        ver = self.releases[name]
        return addons.pick_release(name, {"tag_name": f"v{ver}", "body": f"## Changes\n- Added voices for {name}\n", "assets": [
            {"name": f"{name}-v{ver}.zip", "size": self.zips[name].stat().st_size,
             "browser_download_url": f"https://github.com/dandwhelan/{name}/releases/download/v{ver}/{name}-v{ver}.zip"},
        ]})

    def download(self, url, dest, expected):
        self.downloads.append(url)
        name = url.rsplit("/", 1)[-1].split("-v")[0]
        shutil.copyfile(self.zips[name], dest)
        return os.path.getsize(dest)

    def install_one(self, install, game, name, rel, running=lambda g: False, log=lambda s: None):
        return addons.install_one(install, game, name, rel, running=running, download=self.download, log=log)


# ---- catalog discovery
def test_fetch_catalog_groups_and_filters(tmp_path):
    repos = [
        {"name": "SpeakStone_Pack_Legion", "archived": False, "disabled": False},
        {"name": "SpeakStone_Main", "archived": False, "disabled": False},
        {"name": "SpeakStone_Pack_Chatter", "archived": False, "disabled": False},          # retired
        {"name": "SpeakStone_Pack_OldArchived", "archived": True, "disabled": False},       # archived
        {"name": "SpeakStone_Forever_Audio_Pack1", "archived": False, "disabled": False},
        {"name": "SpeakStone_Forever_Main", "archived": False, "disabled": False},
        {"name": "SpeakStone_Worker", "archived": False, "disabled": False},                # not an add-on
    ]
    cat = addons.fetch_catalog(get=lambda url: repos)
    assert cat["_retail_"] == ["SpeakStone_Main", "SpeakStone_Pack_Legion"]
    assert cat["_forever_"] == ["SpeakStone_Forever_Main", "SpeakStone_Forever_Audio_Pack1"]


def test_catalog_or_fallback_uses_known_addons_when_offline():
    def fail(url):
        raise addons.UpdateError("could not reach GitHub")
    cat, live = addons.catalog_or_fallback(get=fail)
    assert live is False
    assert "SpeakStone_Main" in cat["_retail_"]
    assert "SpeakStone_Forever_Main" in cat["_forever_"]


# ---- missing & new detection + ignore list + settings
def test_missing_and_new_detection_and_ignore(tmp_path):
    g = make_game(tmp_path, installed={"SpeakStone_Main": "6.1.3"}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")

    cat1 = {"_retail_": ["SpeakStone_Main", "SpeakStone_Pack_Legion", "SpeakStone_Pack_Midnight"], "_forever_": []}
    det1 = addons.detect_catalog_changes([g], cat1, prev_state={}, ignored={})
    # First scan seeds seen_catalog so existing packs are "missing", not "new"
    assert det1["games"]["_retail_"]["missing"] == ["SpeakStone_Pack_Legion", "SpeakStone_Pack_Midnight"]
    assert det1["games"]["_retail_"]["new_addons"] == []
    assert det1["games"]["_retail_"]["missing_base"] is False

    # Second scan: a brand-new pack is published!
    prev_state = {"seen_catalog": det1["seen_catalog"], "games": det1["games"]}
    cat2 = {"_retail_": cat1["_retail_"] + ["SpeakStone_Pack_TheLastTitan"], "_forever_": []}
    det2 = addons.detect_catalog_changes([g], cat2, prev_state=prev_state, ignored={})
    assert det2["games"]["_retail_"]["new_addons"] == ["SpeakStone_Pack_TheLastTitan"]
    assert det2["games"]["_retail_"]["missing"] == ["SpeakStone_Pack_Legion", "SpeakStone_Pack_Midnight"]

    addons.save_state(install, {"last_check": 1000, "games": det2["games"], "seen_catalog": det2["seen_catalog"]})
    alerts = addons.addon_alerts(install, st)
    assert alerts["new"] == {"_retail_": ["SpeakStone_Pack_TheLastTitan"]}
    assert "1 new add-on available" in alerts["summary"]

    # Ignoring the new add-on clears the new alert immediately
    addons.ignore_addons(st, "_retail_", ["SpeakStone_Pack_TheLastTitan"])
    alerts2 = addons.addon_alerts(install, st)
    assert alerts2["new"] == {}
    assert "2 add-ons available to install" in alerts2["summary"]

    # Turning off detect_missing_addons silences missing alerts
    st["detect_missing_addons"] = False
    assert addons.addon_alerts(install, st)["summary"] == ""

    # Unignoring the new add-on brings back the new alert (detect_new_addons is still True)
    addons.unignore_addons(st, "_retail_", ["SpeakStone_Pack_TheLastTitan"])
    alerts3 = addons.addon_alerts(install, st)
    assert "1 new add-on available" in alerts3["summary"]

    # Turning off detect_new_addons silences new alerts too
    st["detect_new_addons"] = False
    assert addons.addon_alerts(install, st)["summary"] == ""


def test_missing_base_addon_alert(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")
    cat = {"_retail_": ["SpeakStone_Main", "SpeakStone_Pack_Legion"], "_forever_": []}
    det = addons.detect_catalog_changes([g], cat, prev_state={}, ignored={})
    addons.save_state(install, {"last_check": 1000, "games": det["games"], "seen_catalog": det["seen_catalog"]})
    alerts = addons.addon_alerts(install, st)
    assert alerts["missing_base"] == [("_retail_", "SpeakStone_Main")]
    assert "SpeakStone not installed in Retail" in alerts["summary"]


# ---- fresh install
def test_install_addons_installs_base_first_and_updates_state(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3"})
    addons.save_state(install, {
        "last_check": 1000,
        "games": {"_retail_": {"missing": ["SpeakStone_Main", "SpeakStone_Pack_Legion"],
                               "new_addons": [], "missing_base": True}},
    })
    # Requesting only a pack automatically installs the required base add-on first
    res = addons.install_addons(install, g, ["SpeakStone_Pack_Legion"],
                                latest=gh.latest, installer=gh.install_one, running=lambda game: False)
    assert res["installed_base"] is True
    assert res["installed"] == ["SpeakStone_Main 6.1.3", "SpeakStone_Pack_Legion 6.1.3"]
    assert res["problems"] == [] and res["waiting"] == []
    assert (g / "Interface" / "AddOns" / "SpeakStone_Main" / "SpeakStone_Main.toc").is_file()
    assert (g / "Interface" / "AddOns" / "SpeakStone_Pack_Legion" / "SpeakStone_Pack_Legion.toc").is_file()
    st_after = addons.load_state(install)["games"]["_retail_"]
    assert st_after["missing"] == [] and st_after["missing_base"] is False


def test_install_addons_waits_when_wow_is_running(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3"})
    res = addons.install_addons(install, g, ["SpeakStone_Main", "SpeakStone_Pack_Legion"],
                                latest=gh.latest, installer=gh.install_one, running=lambda game: True)
    assert res["installed"] == []
    assert res["waiting"] == ["SpeakStone_Main", "SpeakStone_Pack_Legion (after the base add-on)"]
    assert gh.downloads == []


def test_install_one_refuses_existing_and_dev_folders(tmp_path):
    g = make_game(tmp_path, installed={"SpeakStone_Main": "6.1.3"}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3"})
    with pytest.raises(addons.UpdateError, match="already installed"):
        gh.install_one(install, g, "SpeakStone_Main", gh.latest("SpeakStone_Main"))
    (g / "Interface" / "AddOns" / "SpeakStone_Main" / ".git").mkdir()
    with pytest.raises(addons.UpdateError, match="git folder"):
        gh.install_one(install, g, "SpeakStone_Main", gh.latest("SpeakStone_Main"))


# ---- background maybe_update alert deduplication
def test_maybe_update_alerts_once_per_fingerprint(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3"})
    alerts_seen = []

    # Monkeypatch check_and_update defaults via a thin wrapper? No, maybe_update checks `runner is check_and_update`,
    # so pass roots/catalog_get by patching find_games & http_json cleanly.
    orig_find = addons.catalog_or_fallback
    import speakstone_worker.wowtext as wt
    orig_games = wt.find_games
    wt.find_games = lambda roots: [g]
    addons.catalog_or_fallback = lambda get=None: ({"_retail_": ["SpeakStone_Main", "SpeakStone_Pack_Legion"], "_forever_": []}, True)
    try:
        addons.maybe_update(install, st, now=1e6, on_alert=alerts_seen.append)
        assert len(alerts_seen) == 1
        assert "SpeakStone not installed in Retail" in alerts_seen[0]
        # Next cycle with same state does NOT spam the same alert again
        addons.maybe_update(install, st, now=1e6 + addons.CHECK_EVERY + 10, on_alert=alerts_seen.append)
        assert len(alerts_seen) == 1
    finally:
        wt.find_games = orig_games
        addons.catalog_or_fallback = orig_find


# ---- tray & board & CLI helpers
def test_tray_and_board_show_addon_alert():
    items = tray.build_menu("1.2.26", "Working", False, {}, addon_alert="2 new add-ons available")
    by_k = {i.key: i for i in items if i.key}
    assert by_k["addons"].label == "Add-ons: 2 new add-ons available"

    quiet = tray.build_menu("1.2.26", "Working", False, {})
    by_kq = {i.key: i for i in quiet if i.key}
    assert by_kq["addons"].label == "Manage SpeakStone add-ons"

    menu = board.menu_screen(addon_alert="SpeakStone not installed in Retail").plain
    assert "[5] Manage SpeakStone add-ons" in menu
    assert "SpeakStone not installed in Retail" in menu


def test_parse_addon_selection():
    items = ["A", "B", "C", "D"]
    assert cli._parse_addon_selection("1,3", items) == ["A", "C"]
    assert cli._parse_addon_selection("2-4", items) == ["B", "C", "D"]
    assert cli._parse_addon_selection("all", items) == items
    assert cli._parse_addon_selection("base", items, base_name="A") == ["A"]
    assert cli._parse_addon_selection("", items) == []
    assert cli._parse_addon_selection("99,abc", items) == []


def test_manage_addons_menu_install_ignore_and_toggle(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3"})

    keys_seq = iter(["i", "x", "m", "n", "a", "b"])
    asks_seq = iter(["base", "y", "1"])

    class FakeKeys:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            pass
        def wait(self):
            return next(keys_seq)

    c = Console(file=io.StringIO(), width=120, color_system=None)
    cli.manage_addons_menu(
        c, install, st,
        find_games=lambda: [g],
        catalog_fetcher=lambda: ({"_retail_": ["SpeakStone_Main", "SpeakStone_Pack_Legion"], "_forever_": []}, True),
        previewer=lambda inst, game, names: addons.preview_install(inst, game, names, latest=gh.latest),
        installer=lambda inst, game, names, releases=None, log=lambda s: None: addons.install_addons(
            inst, game, names, latest=gh.latest, installer=gh.install_one, running=lambda gm: False,
            releases=releases, log=log),
        keys_factory=FakeKeys,
        ask=lambda prompt="": next(asks_seq),
        clear=lambda con: None,
    )
    assert (g / "Interface" / "AddOns" / "SpeakStone_Main" / "SpeakStone_Main.toc").is_file()
    assert "SpeakStone_Pack_Legion" in addons.ignored_for(st, "_retail_")
    assert st["detect_missing_addons"] is False
    assert st["detect_new_addons"] is False
    assert st["auto_install_new_addons"] is True


# ---- 1. Size & disk-space preview
def test_preview_install_and_confirm_cancel(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3"})
    pv = addons.preview_install(install, g, ["SpeakStone_Pack_Legion"], latest=gh.latest)
    # Automatically includes base add-on first
    assert [i["name"] for i in pv["items"]] == ["SpeakStone_Main", "SpeakStone_Pack_Legion"]
    assert pv["total_bytes"] > 0 and pv["needed_bytes"] > pv["total_bytes"]
    assert pv["enough_space"] is True
    assert "Added voices" in pv["items"][0]["notes"]

    # Cancelling at confirmation installs nothing
    c = Console(file=io.StringIO(), width=120, color_system=None)
    note = cli._confirm_and_install(
        c, install, g, ["SpeakStone_Main"],
        previewer=lambda inst, game, names: addons.preview_install(inst, game, names, latest=gh.latest),
        installer=lambda *a, **kw: pytest.fail("should not install when cancelled"),
        ask=lambda prompt="": "n",
    )
    assert "cancelled" in note.lower()


# ---- 2. Recommended presets (Retail & Forever)
def test_presets_for_retail_and_forever():
    r_starter = addons.preset_addons("_retail_", "starter")
    r_full = addons.preset_addons("_retail_", "full")
    assert "SpeakStone_Main" in r_starter and "SpeakStone_Pack_Midnight" in r_starter
    assert len(r_full) > len(r_starter) and r_full[0] == "SpeakStone_Main"

    f_starter = addons.preset_addons("_forever_", "starter")
    f_full = addons.preset_addons("_forever_", "full")
    assert f_starter == ["SpeakStone_Forever_Main", "SpeakStone_Forever_Audio_Pack1", "SpeakStone_Forever_Chatter"]
    assert len(f_full) >= len(f_starter) and f_full[0] == "SpeakStone_Forever_Main"


# ---- 3. Auto-install new packs opt-in
def test_auto_install_new_addons_opt_in(tmp_path):
    g = make_game(tmp_path, installed={"SpeakStone_Main": "6.1.3"}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")
    assert st["auto_install_new_addons"] is False   # off by default
    st["auto_install_new_addons"] = True
    st["update_addons"] = False

    # Seed seen_catalog so SpeakStone_Pack_NewExp is detected as brand new
    addons.save_state(install, {
        "last_check": 0,
        "seen_catalog": {"_retail_": ["SpeakStone_Main"]},
        "games": {"_retail_": {"folder": str(g), "missing": [], "new_addons": [], "missing_base": False}},
    })
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_NewExp": "6.1.3"})
    import speakstone_worker.wowtext as wt
    orig_games = wt.find_games
    orig_cat = addons.catalog_or_fallback
    wt.find_games = lambda roots: [g]
    addons.catalog_or_fallback = lambda get=None: ({"_retail_": ["SpeakStone_Main", "SpeakStone_Pack_NewExp"], "_forever_": []}, True)
    alerts = []
    try:
        addons.maybe_update(
            install, st, now=1e6, on_alert=alerts.append,
            auto_installer=lambda inst, game, names, ensure_base=False, log=lambda s: None: addons.install_addons(
                inst, game, names, latest=gh.latest, installer=gh.install_one, running=lambda gm: False,
                ensure_base=ensure_base, log=log),
        )
    finally:
        wt.find_games = orig_games
        addons.catalog_or_fallback = orig_cat
    assert (g / "Interface" / "AddOns" / "SpeakStone_Pack_NewExp" / "SpeakStone_Pack_NewExp.toc").is_file()
    assert any("Auto-installed 1 new add-on" in a for a in alerts)


# ---- 4. Health check & repair
def test_health_check_and_repair(tmp_path):
    # Pack without base, empty Sounds/, missing .toc
    g = make_game(tmp_path, installed={"SpeakStone_Pack_Legion": "6.1.3"}, game="_retail_")
    bad_toc = g / "Interface" / "AddOns" / "SpeakStone_Pack_Midnight"
    bad_toc.mkdir(parents=True)
    # Dev folder must be skipped
    dev_dir = g / "Interface" / "AddOns" / "SpeakStone_Pack_Classic_Part1"
    (dev_dir / ".git").mkdir(parents=True)

    issues = addons.check_health(g)
    codes = {(i["addon"], i["code"]) for i in issues}
    assert ("SpeakStone_Main", "missing_base") in codes
    assert ("SpeakStone_Pack_Legion", "empty_sounds") in codes
    assert ("SpeakStone_Pack_Midnight", "missing_toc") in codes
    assert not any(i["addon"] == "SpeakStone_Pack_Classic_Part1" for i in issues)

    # Also test outdated base paired with >= 6.1.1 pack
    g2 = make_game(tmp_path / "g2", installed={"SpeakStone_Main": "6.1.0", "SpeakStone_Pack_Legion": "6.1.3"}, game="_retail_")
    (g2 / "Interface" / "AddOns" / "SpeakStone_Pack_Legion" / "Sounds").mkdir()
    (g2 / "Interface" / "AddOns" / "SpeakStone_Pack_Legion" / "Sounds" / "a.ogg").write_bytes(b"OggS")
    issues2 = addons.check_health(g2)
    assert len(issues2) == 1 and issues2[0]["code"] == "outdated_base" and "long lines" in issues2[0]["message"]

    # Repair g
    install = tmp_path / "app"
    install.mkdir()
    gh = FakeGitHub(tmp_path, {"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3", "SpeakStone_Pack_Midnight": "6.1.3"})
    r = addons.repair_addons(
        install, g, issues, latest=gh.latest, installer=gh.install_one,
        updater=lambda inst, game, name, folder, rel, running, log: addons.update_one(
            inst, game, name, folder, rel, running=running, download=gh.download, log=log),
        running=lambda game: False,
    )
    assert len(r["repaired"]) == 3 and not r["problems"]
    assert (g / "Interface" / "AddOns" / "SpeakStone_Main" / "SpeakStone_Main.toc").is_file()


# ---- 5. Retired pack detection & replacement
def test_retired_pack_detect_alert_and_replace(tmp_path):
    g = make_game(tmp_path, installed={"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Chatter": "5.0.0"}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    assert addons.detect_retired(g) == [
        ("SpeakStone_Pack_Chatter", ("SpeakStone_Pack_Chatter_Part1", "SpeakStone_Pack_Chatter_Part2", "SpeakStone_Pack_Chatter_Part3"))
    ]
    gh = FakeGitHub(tmp_path, {
        "SpeakStone_Pack_Chatter_Part1": "6.1.3",
        "SpeakStone_Pack_Chatter_Part2": "6.1.3",
        "SpeakStone_Pack_Chatter_Part3": "6.1.3",
    })
    res = addons.replace_retired(install, g, latest=gh.latest, installer=gh.install_one, running=lambda gm: False)
    assert res["removed"] == ["SpeakStone_Pack_Chatter"]
    assert len(res["installed"]) == 3 and not res["problems"]
    assert not (g / "Interface" / "AddOns" / "SpeakStone_Pack_Chatter").exists()
    assert (g / "Interface" / "AddOns" / "SpeakStone_Pack_Chatter_Part1").is_dir()


# ---- 6. Uninstall & auto-ignore
def test_uninstall_addons_frees_space_and_ignores(tmp_path):
    g = make_game(tmp_path, installed={"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Legion": "6.1.3"}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")

    # Refuses when WoW is running
    r_run = addons.uninstall_addons(install, g, ["SpeakStone_Pack_Legion"], st=st, running=lambda gm: True)
    assert r_run["removed"] == [] and "WoW is running" in r_run["problems"][0]

    # Succeeds when WoW is closed and adds to ignored_addons
    r_ok = addons.uninstall_addons(install, g, ["SpeakStone_Pack_Legion"], st=st, running=lambda gm: False)
    assert r_ok["removed"] == ["SpeakStone_Pack_Legion"] and r_ok["freed_bytes"] > 0
    assert not (g / "Interface" / "AddOns" / "SpeakStone_Pack_Legion").exists()
    assert "SpeakStone_Pack_Legion" in addons.ignored_for(st, "_retail_")


# ---- 7. First-run onboarding prompt
def test_firstrun_offer_initial_install(tmp_path):
    g = make_game(tmp_path, installed={}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")
    opened = []

    class YesKeys:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def wait(self): return "y"

    class NoKeys:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def wait(self): return "n"

    c = Console(file=io.StringIO(), width=120, color_system=None)
    assert firstrun.offer_initial_install(c, install, st, NoKeys, find_games=lambda: [g],
                                          open_manager=lambda *a: opened.append(1)) is False
    assert opened == []
    assert firstrun.offer_initial_install(c, install, st, YesKeys, find_games=lambda: [g],
                                          open_manager=lambda *a: opened.append(1)) is True
    assert opened == [1]


# ---- 8. Release notes formatting
def test_format_release_notes():
    raw = "<!-- comment -->\n## v6.1.3\n- Fixed [quest](https://example.com) audio\n- Added 50 lines\n"
    out = addons.format_release_notes(raw)
    assert "comment" not in out
    assert "v6.1.3" in out and "Fixed quest audio" in out and "Added 50 lines" in out


def test_manage_addons_menu_renders_cleanly_on_cp850_console(tmp_path):
    """Regression: em-dash/bullet chars crashed classic UK/US Windows consoles (cp850/cp437)."""
    g = make_game(tmp_path, installed={"SpeakStone_Main": "6.1.3", "SpeakStone_Pack_Chatter": "5.0.0"}, game="_retail_")
    install = tmp_path / "app"
    install.mkdir()
    st = settings.Settings(install / "cli.json")

    class BackKeys:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def wait(self): return "b"

    buf = io.BytesIO()
    stream = io.TextIOWrapper(buf, encoding="cp850", errors="strict")
    c = Console(file=stream, width=100, color_system=None)
    cli.manage_addons_menu(
        c, install, st,
        find_games=lambda: [g],
        catalog_fetcher=lambda: (addons.KNOWN_ADDONS, False),
        keys_factory=BackKeys,
        clear=lambda con: None,
    )
    stream.flush()
    assert b"SPEAKSTONE ADD-ONS - Retail" in buf.getvalue()

