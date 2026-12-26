"""When Music can't play a link, the web player takes over, and only one of them plays."""

import pytest

from applemusic_mcp import server


@pytest.fixture
def players(monkeypatch):
    """Music with a song playing, and a web player that answers ``web``."""
    state = {"running": True, "music": True, "web": "Playing in Safari"}
    monkeypatch.setattr(server.asc, "open_catalog_and_play", lambda *a, **k: (False, "no"))
    monkeypatch.setattr(server.asc, "_check_playing", lambda: state["music"])
    monkeypatch.setattr(server.asc, "_music_running", lambda: state["running"])
    monkeypatch.setattr(server.asc, "pause", lambda: state.update(music=False) or (True, ""))
    monkeypatch.setattr(server.asc, "play", lambda: state.update(music=True) or (True, ""))
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server, "_mode_pinned_native", lambda: False)
    monkeypatch.setattr(server, "has_user_token", lambda: True)
    monkeypatch.setattr(server, "_playback_engine", lambda *a, **k: "safari")
    monkeypatch.setattr(server, "_web_player", lambda engine: None)
    monkeypatch.setattr(server, "_library_playlist_for_link", lambda url: None)

    def browser(*_, **__):
        state["music_during_web"] = state["music"]
        return state["web"]

    monkeypatch.setattr(server, "_browser_play", browser)
    return state


URL = "https://music.apple.com/us/album/x/1?i=2"
PLAY = [
    lambda: server._catalog_miss_play("S", "A", URL, False),
    lambda: server._playback_play("", "", "", "", False, False, False, URL),
]


@pytest.mark.parametrize("play", PLAY, ids=["song", "link"])
def test_music_is_paused_when_the_web_player_takes_over(players, play):
    assert "Playing in Safari" in play()
    assert players["music_during_web"] is False and players["music"] is False


def test_music_is_not_launched_to_ask_if_it_is_playing(players, monkeypatch):
    players["running"] = False
    monkeypatch.setattr(server.asc, "_check_playing", lambda: pytest.fail("launched Music"))
    assert "Playing in Safari" in PLAY[1]()


@pytest.mark.parametrize("play", PLAY, ids=["song", "link"])
def test_music_carries_on_when_the_web_player_fails_too(players, play):
    players["web"] = "Error: not signed in"
    play()
    assert players["music"] is True


@pytest.mark.parametrize("play", PLAY, ids=["song", "link"])
def test_the_web_player_does_not_start_over_music_that_will_not_pause(players, monkeypatch, play):
    monkeypatch.setattr(server.asc, "pause", lambda: (False, "no"))
    assert "Playing in Safari" not in play()
    assert "music_during_web" not in players


def test_music_carries_on_when_the_web_player_crashes(players, monkeypatch):
    def crash(*_, **__):
        raise ValueError("Invalid IPv6 URL")

    monkeypatch.setattr(server, "_browser_play", crash)
    with pytest.raises(ValueError):
        PLAY[1]()
    assert players["music"] is True
