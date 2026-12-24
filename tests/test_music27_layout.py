"""Music on macOS 27 moved search results into labelled cards and track lists into tables."""

import shutil
import subprocess

import pytest

from applemusic_mcp import applescript as asc

SEP = " · "


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(asc.time, "sleep", lambda *_: None)
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_ui_denied", lambda *_: None)


def _scripts(monkeypatch, *answers):
    """Answer each AppleScript in turn (the last answer repeats) and record them."""
    seen, left = [], list(answers)

    def run(script, *_, **__):
        seen.append(script)
        return left.pop(0) if len(left) > 1 else left[0]

    monkeypatch.setattr(asc, "run_applescript", run)
    return seen


def test_search_cards_are_split_into_name_type_and_artist():
    raw = "\n".join(
        [
            f"1|||Bohemian Rhapsody, Song{SEP}Queen||||||Music.shelfItem.TopSearchLockup[id=6781024437,parentId=top-search-section-top]",
            "2|||Queen, Artist||||||3296287",
            f"3|||September, Song{SEP}Earth, Wind & Fire||||||111",
            f"4|||Me, Myself & I, Song{SEP}De La Soul||||||222",
            f"5|||Live · Loud, Song{SEP}Band||||||333",
        ]
    )
    assert asc._parse_top_results(raw) == [
        {
            "name": "Bohemian Rhapsody",
            "type": "Song",
            "artist": "Queen",
            "index": 1,
            "id": "6781024437",
        },
        {"name": "Queen", "type": "Artist", "artist": "", "index": 2, "id": "3296287"},
        {
            "name": "September",
            "type": "Song",
            "artist": "Earth, Wind & Fire",
            "index": 3,
            "id": "111",
        },
        {
            "name": "Me, Myself & I",
            "type": "Song",
            "artist": "De La Soul",
            "index": 4,
            "id": "222",
        },
        {"name": "Live · Loud", "type": "Song", "artist": "Band", "index": 5, "id": "333"},
    ]


def test_older_search_rows_still_parse():
    assert asc._parse_top_results("1|||Creep|||Song\u2004·\u2004Radiohead") == [
        {"name": "Creep", "type": "Song", "artist": "Radiohead", "index": 1}
    ]


def test_a_song_row_with_a_play_button_is_pressed(monkeypatch):
    _scripts(monkeypatch, (True, "PRESSED"))
    monkeypatch.setattr(asc, "_verify_track_playing", lambda *a, **k: (True, "T"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    monkeypatch.setattr(asc, "_jxa_mouse_double_click", lambda *_: pytest.fail("no mouse needed"))
    assert asc._play_specific_track("T") == (True, "Playing: T")


def test_a_visible_row_without_a_play_button_is_double_clicked(monkeypatch):
    _scripts(monkeypatch, (True, "10.0,20.0"))
    monkeypatch.setattr(asc, "_verify_track_playing", lambda *a, **k: (True, "T"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    clicks = []
    monkeypatch.setattr(asc, "_jxa_mouse_double_click", lambda x, y: clicks.append((x, y)) or True)
    assert asc._play_table_row("T") == (True, "Playing: T")
    assert clicks == [(10.0, 20.0)]


@pytest.mark.parametrize("answer", ["NOT_FOUND", "HIDDEN", "junk"])
def test_a_row_that_cannot_be_clicked_safely_is_left_alone(monkeypatch, answer):
    _scripts(monkeypatch, (True, answer))
    monkeypatch.setattr(asc, "_jxa_mouse_double_click", lambda *_: pytest.fail("clicked"))
    assert asc._play_table_row("T")[0] is False


def test_pressing_play_is_not_success_while_another_song_plays(monkeypatch):
    _scripts(monkeypatch, (True, "PRESSED"))
    monkeypatch.setattr(asc, "_verify_track_playing", lambda *a, **k: (False, "Other"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    assert asc._play_table_row("T")[0] is False


SONG = {"name": "S", "type": "Song", "artist": "A", "index": 1, "id": "123"}


def test_a_search_card_is_pressed_by_its_id(monkeypatch):
    monkeypatch.setattr(asc, "ui_search_catalog", lambda q: (True, [SONG], ""))
    monkeypatch.setattr(asc, "ui_clear_search", lambda: None)
    seen = _scripts(monkeypatch, (True, "PRESSED"))
    monkeypatch.setattr(asc, "_verify_track_playing", lambda *a, **k: (True, "S"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    assert asc.ui_play_result_by_query("S A") == (True, "Playing: S")
    assert "TopSearchLockup[id=123," in seen[0]


def test_an_artist_or_album_card_is_not_played_as_a_song(monkeypatch):
    monkeypatch.setattr(
        asc, "ui_search_catalog", lambda q: (True, [{**SONG, "type": "Artist"}], "")
    )
    monkeypatch.setattr(asc, "ui_clear_search", lambda: None)
    monkeypatch.setattr(asc, "run_applescript", lambda *_: pytest.fail("pressed the card"))
    assert asc.ui_play_result_by_query("S") == (False, "No song found for 'S'")


def test_a_card_that_opens_the_album_plays_the_song_from_there(monkeypatch):
    _scripts(monkeypatch, (True, "PRESSED"))
    monkeypatch.setattr(asc, "_verify_track_playing", lambda *a, **k: (False, ""))
    monkeypatch.setattr(asc, "_check_playing", lambda: False)
    monkeypatch.setattr(asc, "_play_table_row", lambda name: (True, f"Playing: {name}"))
    assert asc._play_search_card(SONG) == (True, "Playing: S")


def test_the_shuffle_button_is_found_by_its_description():
    """Music 27's Shuffle button has a description and no name."""
    assert 'description of kk as text) is "Shuffle"' in asc._header_button_lookup("Shuffle", "")


@pytest.mark.skipif(not shutil.which("osacompile"), reason="needs macOS")
def test_the_new_scripts_compile(monkeypatch, tmp_path):
    seen = _scripts(monkeypatch, (True, "NOT_FOUND"))
    asc._play_table_row('Say "Hi"')
    asc._play_search_card(SONG)
    for i, script in enumerate(
        [*seen, asc._PARSE_TOP_RESULTS_QUERY, asc._header_button_lookup("Shuffle", "")]
    ):
        done = subprocess.run(
            ["osacompile", "-o", str(tmp_path / f"{i}.scpt"), "-"],
            input=script,
            capture_output=True,
            text=True,
        )
        assert done.returncode == 0, done.stderr


def _page_with_music_playing(monkeypatch, started):
    """An album page opened while another song plays; pressing Play returns ``started``."""
    state = {"playing": True, "log": []}

    def set_playing(value, name):
        state["playing"] = value
        state["log"].append(name)
        return True, ""

    monkeypatch.setattr(asc, "open_catalog_song", lambda url: (True, "Opened"))
    monkeypatch.setattr(asc, "_check_playing", lambda: state["playing"])
    monkeypatch.setattr(asc, "pause", lambda: set_playing(False, "pause"))
    monkeypatch.setattr(asc, "play", lambda: set_playing(True, "resume"))
    monkeypatch.setattr(asc, "_click_play_or_shuffle", lambda s: started)
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(asc.time, "time", lambda: next(clock))
    return state["log"]


def test_a_song_already_playing_is_not_mistaken_for_the_album(monkeypatch):
    log = _page_with_music_playing(monkeypatch, (True, "Playing the album"))
    url = "https://music.apple.com/us/album/x/1"
    assert asc.open_catalog_and_play(url) == (True, "Playing the album")
    assert log == ["pause"]


def test_a_song_that_will_not_pause_is_not_reported_as_the_album(monkeypatch):
    _page_with_music_playing(monkeypatch, (True, "Playing the album"))
    monkeypatch.setattr(asc, "pause", lambda: (False, "no"))
    ok, why = asc.open_catalog_and_play("https://music.apple.com/us/album/x/1")
    assert ok is False and "pause" in why


def test_the_song_that_was_playing_comes_back_if_the_album_will_not_play(monkeypatch):
    log = _page_with_music_playing(monkeypatch, (False, "no button"))
    assert asc.open_catalog_and_play("https://music.apple.com/us/album/x/1")[0] is False
    assert log == ["pause", "resume"]
