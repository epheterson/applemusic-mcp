"""A playlist link for a playlist already in the library plays it from the
library (Music.app, no UI clicks), before trying the catalog page."""

from unittest.mock import MagicMock

import pytest

from applemusic_mcp import server

LIB = [
    {"id": "p.LIB1", "attributes": {"name": "Road Trip", "playParams": {"globalId": "pl.u-abc"}}},
    {"id": "p.LIB2", "attributes": {"name": "Gym"}},
]


@pytest.fixture
def lib(monkeypatch):
    page = MagicMock(status_code=200)
    page.json.return_value = {"data": LIB}
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
    monkeypatch.setattr(server.requests, "get", MagicMock(return_value=page))
    mock_asc = MagicMock()
    mock_asc.play_playlist.return_value = (True, "Playing playlist: Road Trip")
    mock_asc.get_playlist_names.return_value = (True, ["Road Trip", "Gym"])
    mock_asc.open_catalog_and_play.return_value = (True, "Playing via catalog page")
    monkeypatch.setattr(server, "asc", mock_asc)
    return mock_asc


def test_catalog_playlist_in_library_plays_natively(lib):
    out = server._playback_play(url="https://music.apple.com/us/playlist/road-trip/pl.u-abc")
    assert "Road Trip" in out
    lib.play_playlist.assert_called_once_with("Road Trip", False)
    lib.open_catalog_and_play.assert_not_called()


def test_library_link_plays_natively(lib):
    server._playback_play(url="https://music.apple.com/library/playlist/p.LIB2", shuffle=True)
    lib.play_playlist.assert_called_once_with("Gym", True)
    lib.open_catalog_and_play.assert_not_called()


def test_playlist_not_in_library_uses_catalog_page(lib):
    server._playback_play(url="https://music.apple.com/us/playlist/other/pl.zzz")
    lib.play_playlist.assert_not_called()
    lib.open_catalog_and_play.assert_called_once()


def test_without_sign_in_uses_catalog_page(lib, monkeypatch):
    monkeypatch.setattr(server, "_can_use_library_api", lambda: False)
    server._playback_play(url="https://music.apple.com/us/playlist/road-trip/pl.u-abc")
    lib.play_playlist.assert_not_called()
    lib.open_catalog_and_play.assert_called_once()


def test_link_to_a_duplicated_name_skips_the_shortcut(lib):
    """Playing by name would pick whichever 'Road Trip' Music.app finds first."""
    lib.get_playlist_names.return_value = (True, ["Road Trip", "road trip", "Gym"])
    server._playback_play(url="https://music.apple.com/us/playlist/road-trip/pl.u-abc")
    lib.play_playlist.assert_not_called()
    lib.open_catalog_and_play.assert_called_once()
