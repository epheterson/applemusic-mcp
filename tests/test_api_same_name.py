"""Two library playlists with the same exact name on the API rail: refuse and
list their IDs, as the Music.app rail does, instead of acting on the first."""

from unittest.mock import MagicMock

import pytest

from applemusic_mcp import server

from .adding import add_over_the_web


@pytest.fixture
def two_mixes(monkeypatch):
    page = MagicMock(status_code=200)
    page.json.return_value = {
        "data": [
            {"id": "p.AAA", "attributes": {"name": "Mix"}},
            {"id": "p.BBB", "attributes": {"name": "mix"}},
            {"id": "p.CCC", "attributes": {"name": "Mix Tape"}},
        ]
    }
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server.requests, "get", MagicMock(return_value=page))
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)


def test_resolve_refuses_and_lists_ids(two_mixes):
    r = server._resolve_playlist("Mix")
    assert r.error and "p.AAA" in r.error and "p.BBB" in r.error
    assert r.api_id is None


def test_unique_name_still_resolves(two_mixes):
    assert server._resolve_playlist("Mix Tape").api_id == "p.CCC"


def test_api_add_refuses(two_mixes, monkeypatch):
    post = MagicMock()
    monkeypatch.setattr(server.requests, "post", post)
    out = add_over_the_web("Mix", track="Song")
    assert "p.AAA" in out and "p.BBB" in out
    post.assert_not_called()


def test_web_play_refuses(two_mixes):
    wp = MagicMock()
    out = server._browser_play(wp, playlist="Mix")
    assert "p.AAA" in out
    wp.play_descriptor.assert_not_called()


def test_swap_with_same_name_playlists_refuses_before_adding(two_mixes, monkeypatch):
    added = []
    monkeypatch.setattr(server, "_playlist_add", lambda *a, **k: added.append(1) or "Added")
    out = server._playlist_swap("Mix", "New Song", "", "", "Old Song", False, None)
    assert "p.AAA" in out and "p.BBB" in out
    assert not added
