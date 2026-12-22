"""Problems found in a real listening session (Dec 21, 2026)."""

import re
import types
from unittest.mock import MagicMock

import pytest
import responses

from applemusic_mcp import applescript, safari_player, server

STORY = {"name": "Story", "artistName": "Ann", "albumName": "Right Album"}
OTHER = {"name": "Other", "artistName": "Bob", "albumName": "B Sides"}


def _song(sid, attrs, library_id=""):
    data = [{"id": library_id, "type": "library-songs"}] if library_id else []
    return {"id": sid, "attributes": attrs, "relationships": {"library": {"data": data}}}


class TestAddByIdWaitsForSync:
    @pytest.fixture
    def rig(self, mock_config_dir, monkeypatch):
        """Song 1110000001 isn't owned; 2220000001 is. Music.app is a fake with a settable library."""
        clock = types.SimpleNamespace(now=0.0)
        monkeypatch.setattr(server.time, "monotonic", lambda: clock.now)
        monkeypatch.setattr(
            server.time, "sleep", lambda s: setattr(clock, "now", clock.now + max(s, 0.1))
        )
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
        monkeypatch.setattr(server, "get_headers", lambda: {})
        monkeypatch.setattr(server, "get_storefront", lambda: "us")
        monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
        monkeypatch.setattr(server.amp_api, "_headers", lambda: {})

        # title -> list of (album, time it shows up in Music.app)
        local = {"Story": [("Right Album", 8.0)], "Other": [("B Sides", 0.0)]}
        attached = []

        def find(name, artist="", album=""):
            hit = any(clock.now >= at and album in ("", alb) for alb, at in local.get(name, []))
            return hit, name if hit else ""

        def add(playlist, name, artist=None, album=None, exact=False):
            for alb, at in local.get(name, []):
                same = album == alb if exact else (album or "") in alb
                if clock.now >= at and same:
                    attached.append((name, alb))
                    return True, f"Added {name} ({alb}) by {artist} to {playlist}"
            return False, f"Track not found: {name}"

        asc = MagicMock()
        asc.get_playlist_names.return_value = (True, ["Test"])
        asc.track_exists_in_playlist.side_effect = lambda p, n, a=None: (
            True,
            any(n == name for name, _ in attached),
        )
        asc.find_library_track.side_effect = find
        asc.add_track_to_playlist.side_effect = add
        asc.update_cloud_library.return_value = (True, "")
        monkeypatch.setattr(server, "asc", asc)

        with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
            songs = f"{server.BASE_URL}/catalog/us/songs"
            http.get(f"{songs}/1110000001", json={"data": [_song("1110000001", STORY)]})
            http.get(f"{songs}/2220000001", json={"data": [_song("2220000001", OTHER, "i.2220000001")]})
            http.get(re.compile(r"https://[^/]+/v1/me/library/playlists"), json={"data": []})
            http.post(f"{server.BASE_URL}/me/library", status=202)
            yield types.SimpleNamespace(local=local, attached=attached, clock=clock, http=http)

    def _add(self, track, **kw):
        return server.playlist(action="add", playlist="Test", track=track, auto_add=True, **kw)

    def test_waits_for_a_new_song_and_keeps_the_order(self, rig):
        result = self._add("1110000001,2220000001")
        assert "Added 2 track(s)" in result
        assert [n for n, _ in rig.attached] == ["Story", "Other"]

    def test_never_attaches_another_edition_while_waiting(self, rig):
        rig.local["Story"][:0] = [("Wrong Album", 0.0), ("Right Album (Deluxe)", 0.0)]
        self._add("1110000001")
        assert rig.attached == [("Story", "Right Album")]

    def test_never_attaches_another_edition_when_the_sync_never_comes(self, rig):
        rig.local["Story"] = [("Right Album (Deluxe)", 0.0)]
        assert "Re-run" in self._add("1110000001")
        assert rig.attached == []

    @pytest.mark.parametrize("track", ["1110000001", "Story"])
    def test_a_failed_duplicate_check_adds_nothing(self, track, rig):
        server.asc.track_exists_in_playlist.side_effect = lambda *a: (False, "Music timed out")
        result = self._add(track)
        assert "check it for duplicates" in result and "Music timed out" in result
        assert not server._add_landed(result)
        assert rig.attached == []
        assert not [c for c in rig.http.calls if c.request.method == "POST"]

    def test_one_wait_covers_the_whole_call(self, rig):
        third = {"name": "Third", "artistName": "Cy", "albumName": "C"}
        rig.http.get(
            f"{server.BASE_URL}/catalog/us/songs/3330000001",
            json={"data": [_song("3330000001", third)]},
        )
        rig.local["Story"] = []  # neither new song ever syncs
        result = self._add("1110000001,3330000001,2220000001")
        assert result.count("Re-run") == 2
        assert rig.attached == [("Other", "B Sides")]
        assert rig.clock.now < server._SYNC_POLL_BUDGET_S + 10

    def test_owned_song_under_another_album_name_is_attached_and_reported(self, rig):
        rig.local["Other"] = [("Retitled", 0.0)]
        result = self._add("2220000001")
        assert rig.attached == [("Other", "Retitled")]
        assert "Added 1 track(s)" in result
        assert "Retitled" in result
        assert server._add_landed(result)  # a swap must read this as added

    def test_same_id_twice_is_added_once(self, rig):
        self._add("2220000001,2220000001")
        assert rig.attached == [("Other", "B Sides")]


def test_exact_lookups_never_match_part_of_a_title_or_album(monkeypatch):
    seen = []
    monkeypatch.setattr(applescript, "run_applescript", lambda s: seen.append(s) or (True, "Added"))
    applescript.add_track_to_playlist("P", "Story", "Ann", "Right Album", exact=True)
    applescript.find_library_track("Story", "Ann", "Right Album")
    for script in seen:
        assert 'name is "Story"' in script and 'album is "Right Album"' in script
        assert 'name contains "Story"' not in script and "album contains" not in script


class TestWrongArtistIsNotExact:
    @pytest.fixture(autouse=True)
    def catalog(self, mock_config_dir, monkeypatch):
        row = {
            "id": "9",
            "attributes": {"name": "The Moon", "artistName": "Someone Else", "albumName": "X"},
        }
        monkeypatch.setattr(server, "_search_catalog_songs", lambda q, limit=5: [row])

    def test_resolve_flags_it(self):
        out = server._catalog_match_tracks("The Moon", "Teresa Teng")
        assert "== The Moon" not in out
        assert "other_artist" in out
        assert "!! 1 match" in out

    def test_library_add_refuses_and_offers_the_id(self, monkeypatch):
        monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
        monkeypatch.setattr(
            server, "_add_to_library_api", lambda *a: pytest.fail("added the wrong artist")
        )
        out = server.library(action="add", track="The Moon", artist="Teresa Teng")
        assert "Someone Else" in out and "9" in out


class TestPlayerMessages:
    @pytest.mark.parametrize("action", ["set", "play_next", "play_last"])
    def test_queue_error_names_the_music_app(self, action, mock_config_dir, monkeypatch):
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
        wp = MagicMock()
        for f in (wp.queue_set, wp.queue_play_next, wp.queue_play_later):
            f.return_value = (False, "Not signed into Apple Music in Safari")
        monkeypatch.setattr(server, "_web_player", lambda e: wp)
        out = server.queue(action=action, track="123")
        assert out.startswith("Error: Not signed into")
        assert "playlist" in out and "engine='native'" in out

    def test_chrome_is_only_offered_when_it_can_run(self, mock_config_dir, monkeypatch):
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
        monkeypatch.setattr(server, "find_spec", lambda name: None)
        assert "chrome" not in server._platform_players()
        monkeypatch.setattr(server, "find_spec", lambda name: object())
        assert "chrome" in server._platform_players()

    def test_music_app_playback_has_no_safari_tab_note(self, mock_config_dir, monkeypatch):
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
        monkeypatch.setattr(server, "_playback_now_playing", lambda: "State: playing")
        monkeypatch.setattr(safari_player, "now_playing_if_running", lambda: None)
        monkeypatch.setattr(safari_player, "music_tab_count", lambda: 2)
        assert "tabs are open" not in server.playback(action="now_playing", engine="native")

    def test_play_reports_when_music_has_not_switched(self, monkeypatch):
        monkeypatch.setattr(
            applescript, "run_applescript", lambda s: (True, "PENDING:Good Times by Chic")
        )
        ok, msg = applescript.play_track("Good Times", "Chic")
        assert ok
        assert "Now playing" not in msg
        assert "Good Times by Chic" in msg


@pytest.mark.parametrize("song_id", ["2472787", "85122616", "912929549", "1444020053"])
def test_ids_from_the_early_store_are_ids_not_titles(song_id):
    [r] = server._resolve_track(song_id)
    assert r.input_type == server.InputType.CATALOG_ID
    assert server._is_catalog_id(song_id)


@pytest.mark.parametrize("title", ["505", "1979", "24601"])
def test_short_numbers_are_still_titles(title):
    [r] = server._resolve_track(title)
    assert r.input_type == server.InputType.NAME
