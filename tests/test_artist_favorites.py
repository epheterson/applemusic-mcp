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


class TestFindCatalogArtists:
    """The real ID/name matching, with only the HTTP layer faked."""

    @staticmethod
    def http(monkeypatch, by_id=None, found=()):
        class R:
            def __init__(self, code, body):
                self.status_code, self._b = code, body
            def json(self):
                return self._b
            def raise_for_status(self):
                pass
        calls = []

        def get(url, **kw):
            calls.append(url)
            if "/artists/" in url:
                aid = url.rsplit("/", 1)[1]
                if by_id and aid in by_id:
                    return R(200, {"data": [{"id": aid, "attributes": by_id[aid]}]})
                return R(404, {})
            return R(200, {"results": {"artists": {"data": [
                {"id": i, "attributes": {"name": n, "genreNames": [g]}} for i, n, g in found]}}})

        monkeypatch.setattr(server.requests, "get", get)
        monkeypatch.setattr(server, "get_headers", lambda: {})
        return calls

    def test_id_is_looked_up_directly(self, monkeypatch):
        calls = self.http(monkeypatch, by_id={"657515": {"name": "Radiohead", "genreNames": ["Alt"]}})
        assert server._find_catalog_artists("657515") == [("657515", "Radiohead", "Alt")]
        assert len(calls) == 2  # the ID, and the name search that rules out a same-named band

    def test_digit_name_falls_through_to_search(self, monkeypatch):
        self.http(monkeypatch, found=[("1", "311", "Rock"), ("2", "3111", "Pop")])
        assert server._find_catalog_artists("311") == [("1", "311", "Rock")]

    def test_only_exact_names_count_and_case_is_ignored(self, monkeypatch):
        self.http(monkeypatch, found=[("1", "Air", "Electronic"), ("2", "AIR", "Devotional"), ("3", "Airiel", "Rock")])
        assert [m[0] for m in server._find_catalog_artists("air")] == ["1", "2"]

    def test_no_exact_match_is_empty(self, monkeypatch):
        self.http(monkeypatch, found=[("3", "Airiel", "Rock")])
        assert server._find_catalog_artists("Air") == []


# --- PR #93 review findings ---


def test_digit_name_that_is_also_an_id_is_ambiguous(monkeypatch):
    """The band 311 and some artist whose catalog ID is 311: refuse, don't guess."""
    TestFindCatalogArtists.http(
        monkeypatch,
        by_id={"311": {"name": "Somebody Else", "genreNames": ["Pop"]}},
        found=[("999", "311", "Rock")],
    )
    got = server._find_catalog_artists("311")
    assert sorted(m[0] for m in got) == ["311", "999"]


def test_id_lookup_failure_other_than_not_found_is_reported(monkeypatch):
    import requests

    class R:
        status_code = 500
        def json(self):
            return {}
        def raise_for_status(self):
            raise requests.exceptions.HTTPError("500 Server Error")

    monkeypatch.setattr(server.requests, "get", lambda *a, **k: R())
    monkeypatch.setattr(server, "get_headers", lambda: {})
    with pytest.raises(requests.exceptions.HTTPError):
        server._find_catalog_artists("657515")


def test_search_looks_at_the_most_results_apple_allows(monkeypatch):
    seen = {}

    class R:
        status_code = 200
        def json(self):
            return {"results": {"artists": {"data": []}}}
        def raise_for_status(self):
            pass

    monkeypatch.setattr(server.requests, "get", lambda url, **k: seen.update(k.get("params", {})) or R())
    monkeypatch.setattr(server, "get_headers", lambda: {})
    server._find_catalog_artists("Air")
    assert seen["limit"] == 25


def test_artist_details_ask_for_favorite_status_without_an_extra_request(monkeypatch):
    calls = []

    class R:
        status_code = 200
        def json(self):
            return {"data": [{"id": "1", "attributes": {"name": "Air", "genreNames": ["E"], "inFavorites": False}}]}
        def raise_for_status(self):
            pass

    monkeypatch.setattr(server.requests, "get", lambda url, **k: calls.append((url, k.get("params"))) or R())
    monkeypatch.setattr(server, "get_headers", lambda: {})
    out = server._catalog_artist_details("1")
    assert "Favorite: No" in out
    assert calls[0][1] == {"extend": "inFavorites"} and len(calls) == 2  # artist + albums


def test_unreadable_favorite_state_logs_the_status(monkeypatch):
    seen = []
    class R:
        status_code = 429
        text = "slow down"
    monkeypatch.setattr(server.amp_api.requests, "get", lambda *a, **k: R())
    monkeypatch.setattr(server.amp_api, "_headers", lambda: {})
    monkeypatch.setattr(server.amp_api, "_err", lambda r, a: seen.append((r.status_code, a)) or "x")
    assert server.amp_api.artist_in_favorites("1") is None and seen == [(429, "artist_in_favorites")]


def test_a_bad_header_never_echoes_the_token():
    import requests
    e = requests.exceptions.InvalidHeader("Invalid return character or leading space in header: Music-User-Token SECRET")
    out = server._api_error(e)
    assert "SECRET" not in out and "token" in out.lower()
