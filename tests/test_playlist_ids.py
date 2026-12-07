"""Picking playlists by Music.app persistent ID, and the 0.23.0 playlist minors."""

import pytest

from applemusic_mcp import applescript as asc
from applemusic_mcp import server

PID = "1A2B3C4D5E6F7A8B"


class Recorder:
    def __init__(self, text=""):
        self.text = text
        self.calls = []

    def __call__(self, script, *a, **k):
        self.calls.append(script)
        return True, self.text


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(asc, "run_applescript", r)
    return r


# --- AppleScript finders: an ID is matched exactly, before any name ---------


@pytest.mark.parametrize(
    "finder", ["_find_playlist_applescript", "_unambiguous_playlist_applescript"]
)
def test_finders_try_the_id_before_any_name(finder):
    script = getattr(asc, finder)(PID)
    by_id = script.index(f'first playlist whose persistent ID is "{PID}"')
    # A playlist whose NAME is 16 hex digits still resolves, by name, after the ID.
    assert by_id < script.index(f'name is "{PID}"')
    assert "if targetPlaylist is missing value then" in script


def test_destructive_lookup_by_id_still_refuses_built_ins():
    script = asc._unambiguous_playlist_applescript(PID)
    assert script.rstrip().endswith("end if")
    assert script.index("persistent ID is") < script.index("special kind of targetPlaylist")


@pytest.mark.parametrize(
    "finder", ["_find_playlist_applescript", "_unambiguous_playlist_applescript"]
)
def test_finders_treat_other_text_as_a_name(finder):
    script = getattr(asc, finder)("Road Trip")
    assert "persistent ID is" not in script
    assert 'name is "Road Trip"' in script


def test_lowercase_id_is_matched_too():
    assert f'persistent ID is "{PID}"' in asc._find_playlist_applescript(PID.lower())


def test_play_by_id(rec):
    asc.play_playlist(PID)
    assert f'persistent ID is "{PID}"' in rec.calls[0]


# --- Ambiguity names each candidate's ID -----------------------------------


def test_same_name_refusal_lists_ids_counts_and_folders(rec):
    rec.text = (
        "ERROR:AMBIGUOUS_EXACT:2:\n1111111111111111|||12|||Road; Trip\n2222222222222222|||0|||"
    )
    ok, msg = asc.delete_playlist("Mix")
    assert ok is False
    assert msg == (
        "2 playlists are named exactly 'Mix'; refusing to delete any of them. "
        "Pass one's ID instead: 1111111111111111 (12 songs, in folder 'Road; Trip'), "
        "2222222222222222 (0 songs, top level)."
    )


def test_same_name_script_reports_ids(rec):
    asc.rename_playlist("Mix", "Mix 2")
    script = rec.calls[0]
    assert "persistent ID of" in script and "parent" in script


def test_server_resolve_takes_an_id_and_keeps_its_name(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server.asc, "playlist_name_by_id", lambda pid: "Road Trip")
    monkeypatch.setattr(
        server, "_find_api_playlist_by_name", lambda n: pytest.fail("looked up by name")
    )
    r = server._resolve_playlist(PID.lower())
    assert (r.persistent_id, r.applescript_name, r.name, r.api_id, r.error) == (
        PID,
        PID,
        "Road Trip",
        None,
        None,
    )


def test_server_resolve_treats_a_hex_name_that_is_no_id_as_a_name(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server.asc, "playlist_name_by_id", lambda pid: None)
    monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.hex", None))
    assert server._resolve_playlist(PID).api_id == "p.hex"


def test_subscription_check_and_name_lookup_by_id(rec):
    asc.is_subscription_playlist(PID.lower())
    assert f'(persistent ID is "{PID}" or name is "{PID.lower()}")' in rec.calls[0]
    rec.text = "Replay 2018"
    assert asc.playlist_name_by_id(PID) == "Replay 2018"
    assert asc.playlist_name_by_id("Replay 2018") is None


def test_moving_an_apple_music_playlist_by_id_uses_the_api_with_its_name(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
    monkeypatch.setattr(server.asc, "is_subscription_playlist", lambda n: n == PID)
    monkeypatch.setattr(server.asc, "playlist_name_by_id", lambda pid: "Replay 2018")
    monkeypatch.setattr(
        server, "_playlist_move_to_root", lambda *a: pytest.fail("recreated the playlist")
    )
    calls = []
    monkeypatch.setattr(
        server, "_playlist_move_api", lambda *a, **k: calls.append((a, k)) or "Moved"
    )
    server.playlist(action="move", playlist=PID, allow_duplicates=True)
    assert calls == [(("Replay 2018", "root"), {"apple_music": True})]


def test_server_same_name_refusal_lists_ids(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.1", object()))
    monkeypatch.setattr(server.asc, "get_playlist_names", lambda: (True, ["Mix", "Mix"]))
    monkeypatch.setattr(
        server.asc,
        "get_playlists",
        lambda: (
            True,
            [
                {"name": "Mix", "id": "1111111111111111", "track_count": 12},
                {"name": "Mix", "id": "2222222222222222", "track_count": 0},
                {"name": "Other", "id": "3333333333333333", "track_count": 5},
            ],
        ),
    )
    r = server._resolve_playlist("Mix")
    assert r.error == (
        "Error: 2 playlists in Music.app are named 'Mix'. Pass one's ID instead: "
        "1111111111111111 (12 songs), 2222222222222222 (0 songs)."
    )


# --- Copy: a copy that reuses a name says how to tell them apart -----------


@pytest.fixture
def copy_env(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(
        server,
        "_resolve_playlist",
        lambda s: server.ResolvedPlaylist(raw_input=s, applescript_name=s),
    )
    monkeypatch.setattr(server.asc, "get_playlist_tracks_page", lambda *a: (True, [{}], 3))
    monkeypatch.setattr(server.asc, "get_playlist_persistent_id", lambda n: (True, PID))
    monkeypatch.setattr(server.asc, "create_playlist", lambda n, d: (True, "9999999999999999"))
    monkeypatch.setattr(server.asc, "copy_playlist_tracks", lambda s, d: (True, (3, 3, [])))
    monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: None)
    return monkeypatch


def test_copy_to_a_name_in_use_warns_with_the_new_id(copy_env):
    copy_env.setattr(server.asc, "get_playlist_names", lambda: (True, ["Mix", "Road"]))
    out = server._playlist_copy("Road", "Mix")
    assert out.startswith("Created 'Mix' (ID: 9999999999999999) with 3 tracks")
    assert out.endswith(
        "Another playlist is already named 'Mix'; use the ID 9999999999999999 to pick this one."
    )


def test_copy_to_a_new_name_has_no_warning(copy_env):
    copy_env.setattr(server.asc, "get_playlist_names", lambda: (True, ["Road"]))
    assert "already named" not in server._playlist_copy("Road", "Mix")


def test_api_copy_to_a_name_in_use_warns_too(monkeypatch):
    import responses

    monkeypatch.setattr(
        server,
        "_resolve_playlist",
        lambda s: server.ResolvedPlaylist(raw_input=s, api_id="p.src", applescript_name=s),
    )
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server.amp_api, "list_playlists", lambda: [{"name": "Mix"}])
    monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: None)
    with responses.RequestsMock() as rs:
        rs.get(server.BASE_URL + "/me/library/playlists/p.src/tracks", json={"data": []})
        rs.post(server.BASE_URL + "/me/library/playlists", json={"data": [{"id": "p.new"}]})
        out = server._playlist_copy("Road", "Mix")
    assert out.endswith(
        "Another playlist is already named 'Mix'; use the ID p.new to pick this one."
    )


def test_copy_failure_still_warns_about_the_name(copy_env):
    copy_env.setattr(server.asc, "get_playlist_names", lambda: (True, ["Mix"]))
    copy_env.setattr(server.asc, "copy_playlist_tracks", lambda s, d: (False, "boom"))
    assert "use the ID 9999999999999999" in server._playlist_copy("Road", "Mix")


# --- Copy script minors -----------------------------------------------------


def test_copy_reads_range_ids_as_a_list(rec):
    rec.text = "1,1"
    asc.copy_playlist_tracks(PID, "9999999999999999")
    assert "persistent ID of tracks pos thru endPos of targetPlaylist) as list" in rec.calls[0]


def test_copy_treats_a_repeated_track_as_an_unknown_stop(rec):
    rec.text = "1,1"
    asc.copy_playlist_tracks(PID, "9999999999999999")
    assert "if hits > 1 then set stopAt to 0" in rec.calls[0]


def test_copy_never_recopies_when_it_cant_tell_where_it_stopped(rec):
    rec.text = "1,1"
    asc.copy_playlist_tracks(PID, "9999999999999999")
    script = rec.calls[0]
    assert "if stopAt is 0 then set stopAt to landed" not in script
    # Unknown stop point: skip the rest of the range and name it, never copy it again.
    assert "if stopAt is 0 then" in script and "set pos to endPos + 1" in script


# --- Messages ---------------------------------------------------------------


def test_web_add_message_does_not_claim_a_library_add():
    import inspect

    src = inspect.getsource(server)
    assert "added to library + playlist" not in src
    assert "(in your library and the playlist, via the Apple Music web API)" in src
    assert "(in your library and the playlist, via the Apple Music API)" in src


def test_chrome_hints_give_a_uvx_command_that_runs():
    import inspect

    from applemusic_mcp import browser, cli

    for mod in (browser, cli, server):
        src = inspect.getsource(mod)
        assert "uvx --with 'applemusic-mcp[browser]' applemusic-mcp" in src
        # Every uvx form runs a subcommand: serve or login.
        for line in src.splitlines():
            if "uvx --with 'applemusic-mcp[browser]' applemusic-mcp" in line:
                tail = line.split("applemusic-mcp[browser]' applemusic-mcp", 1)[1]
                assert tail.lstrip(" `\"").startswith(("serve", "login")), line


def test_delete_and_rename_by_id_log_the_real_name(monkeypatch):
    logged = []
    monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: logged.append((a, k)))
    monkeypatch.setattr(server.asc, "get_playlist_tracks_page", lambda *a: (True, [], 0))
    monkeypatch.setattr(server.asc, "delete_playlist", lambda n: (True, "Deleted playlist: Mix"))
    server._playlist_delete(PID)
    monkeypatch.setattr(server.asc, "rename_playlist", lambda n, m: (True, "Renamed: Mix → Mix 2"))
    server._playlist_rename(PID, "Mix 2")
    assert logged[0][0][1]["name"] == "Mix"
    assert logged[1][0][1]["old_name"] == "Mix"
    assert logged[1][1]["undo_info"]["note"] == "Rename back to 'Mix'"


def test_rename_log_handles_an_arrow_in_the_new_name(monkeypatch):
    logged = []
    monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: logged.append(a))
    monkeypatch.setattr(server.asc, "rename_playlist", lambda n, m: (True, f"Renamed: Mix → {m}"))
    server._playlist_rename(PID, "A → B")
    assert logged[0][1]["old_name"] == "Mix"
