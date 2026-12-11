"""library(action="rate") on an artist: Favorite / un-favorite / is it one."""

import pytest

from applemusic_mcp import server


class FakeApple:
    """Stands in for the catalog lookup and the favorites endpoints."""

    def __init__(self, artists):
        self.artists = artists  # id -> (name, genre)
        self.fav = set()
        self.writes = []

    def lookup(self, artist):
        """-> list of (id, name, genre) the name or ID matches."""
        if artist in self.artists:
            n, g = self.artists[artist]
            return [(artist, n, g)]
        return [(i, n, g) for i, (n, g) in self.artists.items() if n.lower() == artist.lower()]

    def in_favorites(self, aid, storefront="us"):
        return aid in self.fav

    def favorite(self, aid, on=True):
        self.writes.append((aid, on))
        (self.fav.add if on else self.fav.discard)(aid)
        return True, "ok"


@pytest.fixture
def apple(monkeypatch):
    fake = FakeApple({"657515": ("Radiohead", "Alternative"), "111": ("Air", "Electronic"),
                      "222": ("Air", "Hip-Hop/Rap"), "311": ("311", "Rock")})
    monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
    monkeypatch.setattr(server, "_find_catalog_artists", fake.lookup)
    monkeypatch.setattr(server.amp_api, "artist_in_favorites", fake.in_favorites)
    monkeypatch.setattr(server.amp_api, "favorite_artist", fake.favorite)
    monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: None)
    return fake


def rate(action, artist, track=""):
    return server._library_rate(action, track, artist)


def test_love_an_artist_by_name(apple):
    out = rate("love", "Radiohead")
    assert "Radiohead" in out and "Favorited" in out and apple.fav == {"657515"}


def test_love_by_catalog_id(apple):
    assert "Radiohead" in rate("love", "657515") and apple.fav == {"657515"}


def test_all_digit_name_still_resolves(apple):
    assert "311" in rate("love", "311") and apple.fav == {"311"}


def test_clear_removes_the_favorite(apple):
    apple.fav.add("657515")
    out = rate("clear", "Radiohead")
    assert "Removed" in out and apple.fav == set()


def test_get_reports_the_state(apple):
    assert "not a favorite" in rate("get", "Radiohead")
    apple.fav.add("657515")
    assert "Favorite" in rate("get", "Radiohead") and "not" not in rate("get", "Radiohead")


def test_ambiguous_name_refuses_and_lists_ids(apple):
    out = rate("love", "Air")
    assert out.startswith("Error") and "111" in out and "222" in out and apple.writes == []


def test_unknown_artist(apple):
    out = rate("love", "Nobody At All")
    assert out.startswith("Error") and "No artist" in out and apple.writes == []


def test_artists_cannot_be_disliked_or_starred(apple):
    for action in ("dislike", "set"):
        out = rate(action, "Radiohead")
        assert out.startswith("Error") and "loved" in out
    assert apple.writes == []


def test_needs_the_sign_in(apple, monkeypatch):
    monkeypatch.setattr(server, "_can_use_library_api", lambda: False)
    out = rate("love", "Radiohead")
    assert out.startswith("Error") and "applemusic-mcp login" in out and apple.writes == []


def test_write_that_does_not_show_up_is_reported(apple, monkeypatch):
    monkeypatch.setattr(server.amp_api, "favorite_artist", lambda a, on=True: (True, "ok"))
    out = rate("love", "Radiohead")
    assert "doesn't show" in out


def test_api_failure_is_an_error(apple, monkeypatch):
    monkeypatch.setattr(server.amp_api, "favorite_artist", lambda a, on=True: (False, "HTTP 401"))
    assert rate("love", "Radiohead").startswith("Error")


def test_with_a_track_artist_still_just_narrows_the_song(monkeypatch):
    seen = {}
    monkeypatch.setattr(server, "_resolve_track", lambda t, a: seen.update(t=t, a=a) or [])
    server._library_rate("love", "Idioteque", "Radiohead")
    assert seen == {"t": "Idioteque", "a": "Radiohead"}


def test_clear_on_a_song_says_artists_only(monkeypatch):
    out = server._library_rate("clear", "Idioteque", "Radiohead")
    assert out.startswith("Error") and "artist" in out.lower()


def test_tool_reaches_artist_rating(apple):
    out = server.library(action="rate", rate_action="love", artist="Radiohead")
    assert "Favorited" in out


def test_artist_details_show_favorite_status_when_present(monkeypatch):
    class R:
        status_code = 200
        def json(self):
            return {"data": [{"id": "1", "attributes": {"name": "Air", "genreNames": ["Electronic"], "inFavorites": True}}]}
        def raise_for_status(self): pass
    monkeypatch.setattr(server.requests, "get", lambda *a, **k: R())
    monkeypatch.setattr(server, "get_headers", lambda: {})
    assert "Favorite: Yes" in server._catalog_artist_details("1")
