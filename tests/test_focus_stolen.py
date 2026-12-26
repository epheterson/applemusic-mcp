"""Another app coming to the front while Music is being driven.

Keystrokes and mouse events go to whatever is in front, not to Music, so typing on
regardless would press Enter in someone's chat window. Every one of them checks that
Music is in front, brings it back once, and otherwise says what happened.
"""

import re
import shutil
import subprocess
import types
from pathlib import Path

import pytest

from applemusic_mcp import applescript as asc

STOLEN = (False, "execution error: MUSIC_NOT_FRONTMOST (-2700)")


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(asc.time, "sleep", lambda *_: None)
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_ui_denied", lambda *_: None)
    monkeypatch.setattr(asc, "is_screen_locked", lambda: False)
    monkeypatch.setattr(asc, "_get_search_field", lambda: "FIELD")


@pytest.fixture
def music(monkeypatch):
    """Music, with another app in front until it has been activated ``needs`` times."""
    state = types.SimpleNamespace(needs=1, refocused=0, sent=[])

    def in_front():
        return state.refocused >= state.needs

    def run(script, *_, **__):
        if script.startswith('tell application "Music" to activate'):
            state.refocused += 1
            return True, ""
        if "MUSIC_NOT_FRONTMOST" in script and not in_front():
            return STOLEN
        state.sent.append(script)
        return True, ""

    def osascript(cmd, **_):
        script = cmd[-1]
        guard = '!== "com.apple.Music") return "MUSIC_NOT_FRONTMOST"'
        assert -1 < script.find(guard) < script.index("CGEventPost(")
        if in_front():
            state.sent.append(script)
        out = "ok" if in_front() else "MUSIC_NOT_FRONTMOST"
        return types.SimpleNamespace(returncode=0, stdout=out + "\n", stderr="")

    monkeypatch.setattr(asc, "run_applescript", run)
    monkeypatch.setattr(asc.subprocess, "run", osascript)
    return state


MOUSE = [
    asc._jxa_mouse_move,
    asc._jxa_mouse_click,
    asc._jxa_mouse_double_click,
    asc._jxa_scroll_down,
]


@pytest.mark.parametrize("act", MOUSE)
def test_the_mouse_waits_for_music_to_be_back_in_front(music, act):
    assert act(10, 20) is True
    assert music.refocused == 1 and music.sent


@pytest.mark.parametrize("act", MOUSE)
def test_the_mouse_is_not_used_on_another_app(music, act):
    music.needs = 99
    with pytest.raises(asc.FocusLost):
        act(10, 20)
    assert music.refocused == 1 and music.sent == []


def test_scrolling_checks_before_every_step(music):
    music.needs = 0
    asc._jxa_scroll_down(1, 2, amount=4)
    wheel = [s.count("CGEventCreateScrollWheelEvent") for s in music.sent]
    assert wheel == [0, 1, 1, 1, 1] and not any("for (" in s for s in music.sent)


def test_a_search_is_typed_again_once_music_is_back(music):
    assert asc._focus_search_field("Creep") == (True, "")
    assert music.refocused == 1 and "Creep" in music.sent[0]


def test_a_search_that_keeps_losing_focus_says_so(music):
    music.needs = 99
    ok, results, why = asc.ui_search_catalog("Creep")
    assert (ok, results) == (False, []) and "another app" in why.lower()
    assert music.sent == [] and music.refocused == 1


def test_search_play_that_loses_focus_says_so(monkeypatch):
    def stolen(*_):
        raise asc.FocusLost()

    cleared = []
    card = {"name": "S", "type": "Song", "artist": "A", "index": 1, "id": "1"}
    monkeypatch.setattr(asc, "ui_search_catalog", lambda q: (True, [card], ""))
    monkeypatch.setattr(asc, "ui_clear_search", lambda: cleared.append(1))
    monkeypatch.setattr(asc, "_play_search_card", stolen)
    ok, why = asc.ui_play_result_by_query("S")
    assert ok is False and "another app" in why.lower() and cleared


def _open_page(monkeypatch, plays):
    monkeypatch.setattr(asc, "open_catalog_song", lambda url: (True, "Opened"))
    monkeypatch.setattr(asc, "_check_playing", lambda: False)
    clock = iter(range(0, 1000, 5))
    monkeypatch.setattr(asc.time, "time", lambda: next(clock))
    left, tries = list(plays), []

    def play(*_):
        tries.append(1)
        result = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(asc, "_play_specific_track", play)
    monkeypatch.setattr(asc, "_click_play_or_shuffle", play)
    return tries


@pytest.mark.parametrize("query", ["", "?i=2"])
def test_a_page_that_keeps_losing_focus_does_not_blame_accessibility(monkeypatch, query):
    tries = _open_page(monkeypatch, [asc.FocusLost()])
    url = "https://music.apple.com/us/album/x/1" + query
    ok, why = asc.open_catalog_and_play(url, track_name="T")
    assert ok is False and "another app" in why.lower() and "Accessibility" not in why
    assert len(tries) == 1, "kept pulling the user back to Music"


def test_a_locked_screen_is_not_called_another_app(monkeypatch):
    monkeypatch.setattr(asc, "is_screen_locked", lambda: True)
    assert "locked" in str(asc.FocusLost()) and "another app" not in str(asc.FocusLost()).lower()


def test_no_key_is_pressed_without_checking_what_is_in_front():
    lines = [line.strip() for line in Path(asc.__file__).read_text().splitlines()]
    pressed = re.compile(r"(if .* then )?(keystroke|key code) ")
    keys = [i for i, line in enumerate(lines) if pressed.match(line)]
    assert len(keys) >= 7
    checked = ("if frontmost then", "{_IN_FRONT}")
    assert [i + 1 for i in keys if not any(c in lines[i - 1] + lines[i] for c in checked)] == []
    assert "to key code" not in "\n".join(lines) and "to keystroke" not in "\n".join(lines)


@pytest.mark.skipif(not shutil.which("osacompile"), reason="needs macOS")
def test_the_checks_compile(music, tmp_path):
    music.needs = 0
    asc._focus_search_field('Say "Hi"')
    asc._open_search_popover("q")
    asc.ui_clear_search()
    typed = dict.fromkeys(s.replace("FIELD", asc._SEARCH_FIELD_TOOLBAR) for s in music.sent)
    scripts = [(s, "AppleScript") for s in [*typed, asc._PRESS_ENTER]]
    music.sent.clear()
    for act in MOUSE:
        act(1, 2)
    scripts += [(s, "JavaScript") for s in music.sent]
    assert len(scripts) >= 7
    for i, (script, language) in enumerate(scripts):
        done = subprocess.Popen(
            ["osacompile", "-l", language, "-o", str(tmp_path / f"{i}.scpt"), "-"],
            stdin=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, err = done.communicate(script)
        assert done.returncode == 0, err
