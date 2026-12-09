"""Every copy of a song in a playlist shares its library-song id, and Apple's
web API delete removes all of them. Removing one copy must keep the others.
Fix and tests ported from zongwei-tang's fork (d920f9e3)."""

from applemusic_mcp import amp_api, server


def _playlist(monkeypatch, entries, after_add=None):
    state = {"tracks": list(entries), "adds": []}
    monkeypatch.setattr(amp_api, "resolve_playlist_id", lambda n, api_created_only=False: "p.T")
    monkeypatch.setattr(amp_api, "get_tracks", lambda pid: list(state["tracks"]))

    def remove(pid, rid):
        # Apple's real behavior: every copy sharing the id goes.
        state["tracks"] = [t for t in state["tracks"] if t["relationship_id"] != rid]
        return True, "Removed"

    def add(pid, items):
        state["adds"].append(items)
        if after_add is None:
            rid = items[0][0]
            src = next(t for t in entries if t["relationship_id"] == rid)
            state["tracks"].append(dict(src))
        return True, "Added 1 track(s)"

    monkeypatch.setattr(amp_api, "remove_track", remove)
    monkeypatch.setattr(amp_api, "add_tracks", add)
    monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: None)
    return state


IDOL = {"relationship_id": "i.X", "name": "Idol", "artist": "YOASOBI", "catalog_id": "1"}


def test_removing_one_copy_keeps_the_others(monkeypatch):
    other = {"relationship_id": "i.Y", "name": "Blue", "artist": "YOASOBI", "catalog_id": "2"}
    state = _playlist(monkeypatch, [IDOL, other, dict(IDOL), dict(IDOL)])
    out = server._playlist_remove_api("T", "Idol", "YOASOBI")
    assert "It was in the playlist 3 times" in out and "other 2 were added back" in out
    assert [t["relationship_id"] for t in state["tracks"]].count("i.X") == 2
    assert state["adds"] == [[("i.X", "library-songs")]] * 2
    assert "other track(s) also matched" not in out  # copies aren't "other tracks"


def test_single_copy_needs_no_restore(monkeypatch):
    state = _playlist(monkeypatch, [IDOL])
    out = server._playlist_remove_api("T", "Idol")
    assert out.startswith("Removed Idol - YOASOBI") and "added back" not in out
    assert state["adds"] == [] and state["tracks"] == []


def test_failed_restore_is_reported_not_hidden(monkeypatch):
    _playlist(monkeypatch, [IDOL, dict(IDOL)], after_add="nothing lands")
    out = server._playlist_remove_api("T", "Idol")
    assert out.startswith("Warning:") and "left 0 in the playlist" in out


def test_distinct_other_matches_still_noted(monkeypatch):
    a = {"relationship_id": "i.A", "name": "Love", "artist": "X", "catalog_id": "1"}
    b = {"relationship_id": "i.B", "name": "Love Song", "artist": "X", "catalog_id": "2"}
    _playlist(monkeypatch, [a, b])
    out = server._playlist_remove_api("T", "Love")
    assert "1 other track(s) also matched 'Love'" in out


def test_resolve_playlist_accepts_a_library_id(monkeypatch):
    pls = [
        {"id": "p.AAA", "name": "MCP Test", "canEdit": True},
        {"id": "p.BBB", "name": "Other", "canEdit": True},
    ]
    monkeypatch.setattr(amp_api, "list_playlists", lambda: pls)
    monkeypatch.setattr(amp_api, "is_api_created", lambda pl: True)
    assert amp_api.resolve_playlist_id("p.BBB", api_created_only=False) == "p.BBB"
    assert amp_api.resolve_playlist_id(" p.AAA ") == "p.AAA"
    assert amp_api.resolve_playlist_id("p.aaa") is None  # ids are case-sensitive
