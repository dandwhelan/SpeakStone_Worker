"""1.2.33: the app suggests choosing a name while the site lists this PC by number (Hall of Fame, network page)."""
import io
import json
import sys
from pathlib import Path

from rich.console import Console

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from speakstone_worker import board, cli, identity  # noqa: E402
from test_identity import KEY, Opener, with_key  # noqa: E402


def enrolled(tmp_path, **info):
    (tmp_path / "enrolled.json").write_text(json.dumps(info))


def test_the_site_saying_private_or_public_is_saved_and_decides(tmp_path):
    with_key(tmp_path)
    identity.refresh(tmp_path, "https://s.test", opener=Opener({"worker": {"label": "Bob's PC", "tier": "friend",
                                                                           "label_public": False}}))
    assert json.loads((tmp_path / "enrolled.json").read_text())["label_public"] is False
    assert identity.name_hidden(tmp_path)
    identity.refresh(tmp_path, "https://s.test", force=True,
                     opener=Opener({"worker": {"label": "Bob's PC", "tier": "friend", "label_public": True}}))
    assert not identity.name_hidden(tmp_path)


def test_an_older_site_that_does_not_say_hints_only_for_worker_n(tmp_path):
    enrolled(tmp_path, label="Worker 12", tier="public")
    assert identity.name_hidden(tmp_path)
    enrolled(tmp_path, label="Dusk Hollow", tier="public")
    assert not identity.name_hidden(tmp_path)


def test_no_hint_without_a_label_or_for_rented_cards(tmp_path):
    assert not identity.name_hidden(tmp_path)
    enrolled(tmp_path, label="pod:p01", tier="rented", label_public=False)
    assert not identity.name_hidden(tmp_path)


def test_a_text_upload_key_gets_the_hint_too(tmp_path):
    # 1.2.34: the site credits the WoW text a worker sends under its chosen name, so a text-only install has a reason
    enrolled(tmp_path, label="Worker 3", tier="public", purpose="text", label_public=False)
    assert identity.name_hidden(tmp_path)
    enrolled(tmp_path, label="Quiet Reader", tier="public", purpose="text", label_public=True)
    assert not identity.name_hidden(tmp_path)


def test_a_rename_marks_the_name_shown(tmp_path):
    with_key(tmp_path)
    enrolled(tmp_path, worker_id="w1", label="Worker 12", tier="public", label_public=False)
    op = Opener({"worker": {"label": "Dusk Hollow", "tier": "public"}})
    ok, msg = identity.rename(tmp_path, "https://s.test", "Dusk Hollow", opener=op)
    assert ok and not identity.name_hidden(tmp_path)
    saved = json.loads((tmp_path / "enrolled.json").read_text())
    assert saved["worker_id"] == "w1" and saved["label_public"] is True and KEY not in json.dumps(saved)


def test_menu_shows_the_hint_on_settings_and_still_fits_80_by_24():
    menu = board.menu_screen(False, None, "Worker 12", name_hint=identity.NAME_HINT).plain
    assert "[3] Settings (choose a name to be credited in the Hall of Fame)" in menu
    assert "Hall of Fame" not in board.menu_screen(False, None, "Dusk Hollow").plain
    con = Console(width=80, height=24, record=True, file=io.StringIO())
    con.print(board.menu_panel(False, None, "Worker 12", "", identity.NAME_HINT))
    lines = con.export_text().rstrip("\n").split("\n")
    assert len(lines) <= 24 and all(len(ln) <= 80 for ln in lines)
    for bad in (" ai ", "clone", "generated", "synthesis"):
        assert bad not in menu.lower()


def test_rename_flow_explains_why_while_hidden(tmp_path):
    enrolled(tmp_path, label="Worker 12", tier="public", label_public=False)
    con = Console(width=200, record=True, file=io.StringIO())
    assert cli.rename_flow(con, tmp_path, ask=lambda p: "", renamer=None) == "Kept the current name."
    out = con.export_text()
    assert "Hall of Fame" in out and "lists this PC by number" in out
    enrolled(tmp_path, label="Dusk Hollow", tier="public", label_public=True)
    con = Console(width=200, record=True, file=io.StringIO())
    cli.rename_flow(con, tmp_path, ask=lambda p: "", renamer=None)
    assert "Hall of Fame" not in con.export_text()
