"""1.2.36: the board shows how many workers are online, from the /api/network/stats call it already makes."""
import io
import json

from rich.console import Console

from speakstone_worker import board, stats


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def opener_for(payload):
    def opener(url, timeout=None):
        assert url == "https://x/api/network/stats"
        return _Resp(json.dumps(payload).encode())
    return opener


SITE = {"eta_seconds": 600, "queue": {"queued_lines": 90, "in_progress_lines": 10},
        "totals": {"workers_active": 3, "workers_total": 5},
        "workers": [{"state": "working"}, {"state": "working"}, {"state": "idle"}, {"state": "offline"},
                    {"state": "offline"}]}


def plain(renderable, width=100, height=30):
    c = Console(file=io.StringIO(), width=width, height=height, force_terminal=False, color_system=None)
    c.print(renderable)
    return c.file.getvalue()


def state(queue):
    from test_cli import sample_state
    return sample_state() | {"queue": queue}


def test_the_site_count_and_busy_workers_are_read():
    q = stats.fetch_queue("https://x", opener=opener_for(SITE))
    assert q == {"queued_lines": 100, "eta_seconds": 600, "online": 3, "busy": 2}


def test_two_workers_on_one_card_count_as_two_when_the_site_says_so():
    site = SITE | {"totals": SITE["totals"] | {"workers_running": 5, "workers_working": 4}}
    q = stats.fetch_queue("https://x", opener=opener_for(site))
    assert (q["online"], q["busy"]) == (5, 4)
    assert board.online_text(q).plain == "5 workers, 4 busy"


def test_an_older_site_without_totals_reads_as_unknown_not_none_online():
    q = stats.fetch_queue("https://x", opener=opener_for({"queue": {"queued_lines": 5}, "eta_seconds": None}))
    assert q["queued_lines"] == 5 and q["online"] is None and q["busy"] is None


def test_the_board_shows_online_and_busy():
    out = plain(board.render_board(state({"queued_lines": 100, "eta_seconds": 600, "online": 12, "busy": 3})))
    assert "Online    12 workers, 3 busy" in out


def test_one_worker_none_busy_and_unknown():
    assert board.online_text({"online": 1, "busy": 0}).plain == "1 worker, 0 busy"
    assert board.online_text({"online": 4, "busy": None}).plain == "4 workers"
    assert board.online_text({"online": 0, "busy": 0}).plain == "0 workers"
    assert board.online_text({"online": 2, "busy": 5}).plain == "2 workers, 2 busy"
    assert board.online_text(None).plain == "-"
    assert board.online_text({"queued_lines": 3}).plain == "-"


def test_the_board_still_fits_a_small_window_with_the_extra_line():
    out = plain(board.render_board(state({"queued_lines": 100, "eta_seconds": 600, "online": 12, "busy": 3})),
                width=80, height=24)
    for needle in ("Online", "12 workers", "Waiting", "words / hour", "4.5/8 GB", "NOW MAKING", "RECENT EVENTS",
                   "[M] menu"):
        assert needle in out, needle
    assert len(out.rstrip("\n").split("\n")) <= 24
