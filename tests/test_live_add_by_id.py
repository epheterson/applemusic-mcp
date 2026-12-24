"""Live gate: add songs by catalog ID to a playlist made in the Music app, then play one.

Covers what mocks can't: Apple's sync delay, the order after it, and that Music
attaches the edition asked for. Runs with ``make preflight-ui`` (``TEST_UI=1``). It
needs no screen clicks, so a locked screen is fine. Volume is set to 0 and checked
before anything plays.

The song it adds is removed by its exact library ID, and only a song that isn't owned is
used, so it can't remove one of the user's own. The test fails if the song is left behind.
"""

import os
import time

import pytest

from applemusic_mcp import amp_api, auth, paths, server
from applemusic_mcp import applescript as asc

pytestmark = [pytest.mark.ui_live]

# Read at import, before conftest's fixtures replace them for the mocked suite.
_REAL_HARVEST = auth.harvest_developer_token
_REAL_WAITS = {n: getattr(server, n) for n in ("_VERIFY_DELAY_S", "_ROLLBACK_SETTLE_S")}
# Elizabeth Cotten, each sold on more than one album: "Freight Train", with an 8 digit ID,
# and "Shake Sugaree" for when that one is owned.
_NEW_SONGS = ("85122616", "151051485")


def _tell(line: str) -> str:
    ok, out = asc.run_applescript(f'tell application "Music" to {line}')
    assert ok, out
    return out.strip()


@pytest.fixture
def muted(monkeypatch):
    if not os.environ.get("TEST_UI"):
        pytest.skip("live UI gate is opt-in; run with TEST_UI=1")
    # conftest points these at an empty throwaway home; this gate needs the real sign-in.
    monkeypatch.delenv("APPLEMUSIC_MCP_HOME", raising=False)
    monkeypatch.setattr(auth, "DEFAULT_CONFIG_DIR", paths.config_dir())
    for name, seconds in _REAL_WAITS.items():
        monkeypatch.setattr(server, name, seconds)
    monkeypatch.delenv("APPLEMUSIC_NO_KEYRING", raising=False)
    monkeypatch.setattr(auth, "harvest_developer_token", _REAL_HARVEST)
    if not server.APPLESCRIPT_AVAILABLE or not server._can_use_library_api():
        pytest.skip("needs macOS and a signed-in account")
    if _tell("get player state as text") == "playing":
        pytest.skip("something is playing; not interrupting it")
    before = _tell("get sound volume")
    _tell("set sound volume to 0")
    assert _tell("get sound volume") == "0"
    try:
        yield
    finally:
        asc.run_applescript('tell application "Music" to stop')
        _tell(f"set sound volume to {before}")


def _owned_song() -> server._CatalogSong:
    page = server.requests.get(
        f"{server.BASE_URL}/me/library/songs",
        headers=server.get_headers(),
        params={"limit": 100},
        timeout=server.REQUEST_TIMEOUT,
    )
    for row in page.json().get("data", []):
        catalog_id = row["attributes"].get("playParams", {}).get("catalogId")
        song = server._look_up_catalog_song(catalog_id)[0] if catalog_id else None
        if song and song.library_id:
            return song
    pytest.skip("no owned song that is still in the catalog")


def _new_song() -> server._CatalogSong:
    problem = ""
    for song_id in _NEW_SONGS:
        song, problem = server._look_up_catalog_song(song_id)
        if song and not song.library_id:
            return song
    pytest.skip(problem or "every probe song is already in the library")


def _remove_from_library(catalog_id: str) -> bool:
    """Remove the song this test added, and see it stay gone: Apple can take a moment to
    list a new song, and can accept a removal without doing it. Never raises."""
    clear = 0
    for _ in range(20):
        song, problem = server._look_up_catalog_song(catalog_id)
        if song and song.library_id:
            clear = 0
            print("removing the added song:", amp_api.remove_from_library(song.library_id))
        elif not problem:
            clear += 1
            if clear == 5:
                return True
        time.sleep(2)
    return False


def test_add_by_id_syncs_in_order_and_plays(muted):
    new = _new_song()
    owned = _owned_song()
    playlist = f"_UI_TEST_ADD_BY_ID_{time.time_ns()}"
    ok, playlist_id = asc.create_playlist(playlist)
    assert ok, playlist_id
    try:
        started = time.monotonic()
        result = server.playlist(
            action="add", playlist=playlist, track=f"{new.catalog_id},{owned.catalog_id}", auto_add=True
        )
        print(f"\nadd took {time.monotonic() - started:.1f}s\n{result}")
        assert "Added 2 track(s)" in result
        ok, rows = asc.get_playlist_tracks(playlist)
        assert ok, rows
        print([(r["name"], r["album"]) for r in rows])
        assert [r["name"] for r in rows] == [new.edition.name, owned.edition.name]
        assert rows[0]["album"] == new.edition.album

        ok, said = asc.play_track(owned.edition.name, owned.edition.artist)
        print(said, "| volume", _tell("get sound volume"))
        assert ok and said.startswith("Now playing"), said
        assert _tell("get name of current track") in said
    finally:
        # Nothing here may raise, or the added song would be left behind.
        asc.run_applescript('tell application "Music" to stop')
        asc.delete_playlist_by_id(playlist_id)
        gone = _remove_from_library(new.catalog_id)
    assert gone, f"{new.label} is still in the library: delete it in the Music app"
