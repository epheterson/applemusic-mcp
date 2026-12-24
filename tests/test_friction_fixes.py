"""Problems found in a real listening session (Dec 21, 2026)."""

import re
import types
from unittest.mock import MagicMock

import pytest
import responses

from applemusic_mcp import applescript, safari_player, server

from .fake_music_app import track

STORY = {"name": "Story", "artistName": "Ann", "albumName": "Right Album"}
OTHER = {"name": "Other", "artistName": "Bob", "albumName": "B Sides"}


def _song(sid, attrs, library_id="", library_attrs=None):
    copy = {"id": library_id, "type": "library-songs", "attributes": library_attrs or attrs}
    data = [copy] if library_id else []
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

        def find(name, artist="", playlist=None):
            in_library = [(name, alb) for alb, at in local.get(name, []) if clock.now >= at]
            albums = [alb for n, alb in (attached if playlist else in_library) if n == name]
            return True, [track(name, artist, alb) | {"id": f"{name}|{alb}"} for alb in albums]

        def add(playlist, name, track_id):
            attached.append(tuple(track_id.split("|")))
            return True, f"Added {name}"

        asc = MagicMock()
        asc.get_playlist_names.return_value = (True, ["Test"])
        asc.track_exists_in_playlist.side_effect = lambda p, n, a=None: (
            True,
            any(n == name for name, _ in attached),
        )
        asc.find_tracks.side_effect = find
        asc.add_track_to_playlist.side_effect = add
        asc.update_cloud_library.return_value = (True, "")
        monkeypatch.setattr(server, "asc", asc)

        with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
            songs = f"{server.BASE_URL}/catalog/us/songs"
            http.get(f"{songs}/1110000001", json={"data": [_song("1110000001", STORY)]})
            http.get(f"{songs}/2220000001", json={"data": [_song("2220000001", OTHER, "i.2220000001")]})
            http.get(re.compile(r"https://[^/]+/v1/me/library/playlists"), json={"data": []})
            http.get(f"{server.BASE_URL}/me/library/search", json={"results": {}})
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
        server.asc.find_tracks.side_effect = lambda name, artist, playlist=None: (
            (False, "Music timed out") if playlist else (True, [])
        )
        report = server._playlist_add_report("Test", track, auto_add=True)
        result = server._render_add(report)
        assert "check it for duplicates" in result and "Music timed out" in result
        assert not report.landed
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

    def test_owned_song_the_user_retagged_is_found_by_its_new_tags(self, rig):
        rig.http.replace(
            "GET",
            f"{server.BASE_URL}/catalog/us/songs/2220000001",
            json={
                "data": [
                    _song("2220000001", OTHER, "i.2", {**OTHER, "albumName": "Retitled"}),
                ]
            },
        )
        rig.local["Other"] = [("B Sides", 0.0), ("Retitled", 0.0)]
        report = server._playlist_add_report("Test", "2220000001", auto_add=True)
        assert rig.attached == [("Other", "Retitled")]
        assert "Added 1 track(s)" in server._render_add(report)
        assert report.landed  # a swap must read this as added

    def test_same_id_twice_is_added_once(self, rig):
        self._add("2220000001,2220000001")
        assert rig.attached == [("Other", "B Sides")]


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


class TestPlaylistAddChecksTheSongItFound:
    COVER = _song("1440400", {"name": "Hurt", "artistName": "Some Cover Band"})
    CASH = _song("1440401", {"name": "Hurt", "artistName": "Johnny Cash"})
    DUET = _song("1440405", {"name": "Don’t Give Up", "artistName": "Peter Gabriel & Kate Bush"})
    DUET_LIVE = _song("1440406", {"name": "Don’t Give Up (Live)", "artistName": "Peter Gabriel"})
    TRIBUTE = _song(
        "1440402", {"name": "Hurt (Johnny Cash Cover)", "artistName": "Some Cover Band"}
    )
    MIA_WRAY = _song("1440403", {"name": "Hurt", "artistName": "Mia Wray"})
    MIA = _song("1440404", {"name": "Hurt", "artistName": "M.I.A."})
    MIA_PLAIN = _song("1440407", {"name": "Hurt", "artistName": "Mia"})
    BYRDS = _song("1440500", {"name": "Renaissance Fair", "artistName": "The Byrds"})
    BEATLES = _song("1440501", {"name": "Yesterday (Remastered 2009)", "artistName": "The Beatles"})
    BEATLES_TRIBUTE = _song(
        "1440502", {"name": "Yesterday", "artistName": "The Beatles Revival Band"}
    )
    CHK_CHK_CHK = _song("1440503", {"name": "Hurt", "artistName": "!!!"})
    QUEEN = _song("1440800", {"name": "Don’t Stop Me Now", "artistName": "Queen"})
    QUEEN_TRIBUTE = _song(
        "1440801", {"name": "Don't Stop Me Now", "artistName": "Queen Tribute Band"}
    )
    HALO = _song("1440600", {"name": "Halo", "artistName": "Beyoncé"})
    HALO_TRIBUTE = _song("1440601", {"name": "Halo", "artistName": "Beyonce Tribute Band"})
    ACOUSTIC = _song("1440900", {"name": "Fast Car (Acoustic)", "artistName": "Real Singer"})
    ACOUSTIC_COVER = _song("1440901", {"name": "Fast Car", "artistName": "Acoustic Covers"})
    LOVE_HATE = _song("1440902", {"name": "Love/Hate", "artistName": "Foo"})
    CRASH = _song("1440903", {"name": "Crash Into Me", "artistName": "Dave Matthews Band"})
    CRASH_LIVE = _song(
        "1440904", {"name": "Crash Into Me (Live)", "artistName": "Dave Matthews & Tim Reynolds"}
    )
    KANSAS = _song("1440905", {"name": "Kansas (Live)", "artistName": "The Devil Wears Prada"})
    BY_KANSAS = _song("1440906", {"name": "Song for America (Live)", "artistName": "Kansas"})
    SILENCE = _song(
        "1440907", {"name": "The Sound of Silence", "artistName": "Simon & Garfunkel"}
    )
    SILENCE_COVER = _song("1440908", {"name": "The Sound of Silence", "artistName": "Disturbed"})
    ZEPPELIN = _song("1440700", {"name": "Rock and Roll", "artistName": "Led Zeppelin"})

    @pytest.fixture(
        params=[(True, "Mix"), (True, "p.1"), (False, "Mix")],
        ids=["macos by name", "macos by id", "elsewhere"],
    )
    def add(self, request, mock_config_dir, monkeypatch):
        """Returns add(found, **request) -> (output, IDs of the songs written, preview)."""
        on_macos, playlist = request.param
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", on_macos)
        monkeypatch.setattr(server, "get_headers", lambda: {})
        monkeypatch.setattr(server, "get_storefront", lambda: "us")
        monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
        monkeypatch.setattr(server, "_verify_track_in_playlist", lambda *a: True)
        monkeypatch.setattr(server.amp_api, "_headers", lambda: {})
        asc = MagicMock()
        asc.add_track_to_playlist.return_value = (False, "Track not found")
        asc.get_playlist_names.return_value = (True, ["Mix"])
        asc.track_exists_in_playlist.return_value = (True, False)
        monkeypatch.setattr(server, "asc", asc)
        mix = {"id": "p.1", "attributes": {"name": "Mix", "canEdit": True}}

        def run(found, **kw):
            with responses.RequestsMock(assert_all_requests_are_fired=False) as http:
                http.get(
                    re.compile(r"https://[^/]+/v1/catalog/us/search"),
                    json={"results": {"songs": {"data": found}}},
                )
                for song in found:
                    owned = _song(song["id"], song["attributes"], f"i.{song['id']}")
                    http.get(
                        f"{server.BASE_URL}/catalog/us/songs/{song['id']}", json={"data": [owned]}
                    )
                http.get(re.compile(r".*/me/library/playlists/p\.1/tracks"), json={"data": []})
                http.get(re.compile(r".*/me/library/playlists(\?|$)"), json={"data": [mix]})
                http.post(re.compile(r".*/me/library(\?|$)"), status=202)
                http.post(re.compile(r".*/me/library/playlists/p\.1/tracks"), status=204)
                call = {"action": "add", "playlist": playlist, "auto_add": True, **kw}
                preview = server.playlist(**call, dry_run=True)
                assert not [c for c in http.calls if c.request.method == "POST"]
                out = server.playlist(**call)
                written = set()
                for c in http.calls:
                    if c.request.method != "POST":
                        continue
                    written.update(re.findall(r"songs%5D=(\d+)", c.request.url))
                    body = (c.request.body or b"").decode()
                    written.update(re.findall(r'"id": "(?:i\.)?(\d+)"', body))
            return out, written, preview

        return run

    @pytest.mark.parametrize(
        "found, track, artist, missing",
        [
            (COVER, "Hurt", "Johnny Cash", "Johnny Cash"),
            (COVER, "Hurt", "!!!", "!!!"),
            (COVER, "Hurt - Johnny Cash", "", "Johnny Cash"),
            (TRIBUTE, "Hurt - Johnny Cash", "", "Johnny Cash"),
            (TRIBUTE, "Hurt - Johnny Cash", " ", "Johnny Cash"),
            (TRIBUTE, "Hurt – Johnny Cash", "", "Johnny Cash"),
            (COVER, "Hurt - Me", "", "Me"),
            (COVER, "Hurt", "The Some Cover Band", "The Some Cover Band"),
        ],
    )
    def test_another_artists_song_is_refused_and_offered_by_id(
        self, add, found, track, artist, missing
    ):
        out, written, preview = add([found], track=track, artist=artist)
        assert written == set()
        for text in (out, preview):
            assert f"{track}: not found by {missing}" in text
            assert "by Some Cover Band" in text and found["id"] in text
        assert "Would fail (1)" in preview and "Would add" not in preview

    @pytest.mark.parametrize(
        "found, track", [(COVER, "Hurts So Good"), (BY_KANSAS, "Kansas - Live")]
    )
    def test_a_song_with_another_title_is_refused(self, add, found, track):
        _, written, preview = add([found], track=track)
        assert written == set()
        assert "Would fail (1)" in preview

    @pytest.mark.parametrize(
        "found, track, artist, wanted",
        [
            ([COVER, CASH], "Hurt", "Johnny Cash", CASH),
            ([COVER, CASH], "Hurt - Johnny Cash", "", CASH),
            ([COVER, CASH], "Johnny Cash - Hurt", "", CASH),
            ([DUET_LIVE, DUET], "Don't Give Up", "Peter Gabriel", DUET),
            ([MIA_WRAY, MIA], "Hurt", "M.I.A.", MIA),
            ([MIA_PLAIN, MIA], "Hurt", "M.I.A.", MIA),
            ([CRASH_LIVE, CRASH], "Crash Into Me", "Dave Matthews", CRASH),
            ([BY_KANSAS, KANSAS], "Kansas - Live", "", KANSAS),
            ([SILENCE_COVER, SILENCE], "Sound of Silence - Simon & Garfunkel", "", SILENCE),
            ([BYRDS, BEATLES], "Yesterday", "The Beatles", BEATLES),
            ([BYRDS, BEATLES], "Yesterday - Remastered 2009", "", BEATLES),
            ([BEATLES_TRIBUTE, BEATLES], "Yesterday", "Beatles", BEATLES),
            ([BEATLES_TRIBUTE, BEATLES], "Yesterday - The Beatles", "", BEATLES),
            ([CASH, CHK_CHK_CHK], "Hurt", "", CASH),
            ([HALO, HALO_TRIBUTE], "Halo", "Beyonce", HALO),
            ([QUEEN, QUEEN_TRIBUTE], "Don't Stop Me Now", "Queen", QUEEN),
            ([QUEEN, QUEEN_TRIBUTE], "Don't Stop Me Now", "", QUEEN),
            ([ZEPPELIN], "Rock & Roll", "Led Zeppelin", ZEPPELIN),
            ([ACOUSTIC, ACOUSTIC_COVER], "Fast Car - Acoustic", "", ACOUSTIC),
            ([LOVE_HATE], "Love Hate", "Foo", LOVE_HATE),
        ],
    )
    def test_the_requested_song_is_added(self, add, found, track, artist, wanted):
        _, written, preview = add(found, track=track, artist=artist)
        assert written == {wanted["id"]}
        assert f"  {wanted['id']}\n" in preview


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
