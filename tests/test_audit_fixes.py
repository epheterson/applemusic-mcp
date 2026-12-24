"""Regression tests for the pre-1.0 release-audit findings."""

from __future__ import annotations

import json

import pytest

import applemusic_mcp.server as server

from .adding import add_over_the_web, report
from .fake_music_app import FakeMusicApp, track

# -- HIGH: destructive web ops must not destroy the wrong playlist ----------


def test_playlist_delete_ambiguous_refuses(monkeypatch):
    monkeypatch.setattr(
        server.amp_api,
        "list_playlists",
        lambda: [{"id": "p.1", "name": "Jazz Favorites"}, {"id": "p.2", "name": "Jazz Vibes"}],
    )
    monkeypatch.setattr(server.amp_api, "delete_playlist", lambda pid: (True, ""))
    out = server._playlist_delete_api("Jazz")  # no exact match → 2 substring matches
    assert out.startswith("Error") and "multiple" in out.lower()
    assert "Jazz Favorites" in out and "Jazz Vibes" in out


def test_playlist_delete_echoes_resolved_name(monkeypatch):
    deleted = {}
    monkeypatch.setattr(
        server.amp_api, "list_playlists", lambda: [{"id": "p.1", "name": "Jazz Favorites"}]
    )
    monkeypatch.setattr(
        server.amp_api, "delete_playlist", lambda pid: deleted.update(pid=pid) or (True, "")
    )
    out = server._playlist_delete_api("Jazz")  # single substring match
    assert deleted["pid"] == "p.1"
    assert "Deleted playlist: Jazz Favorites" in out  # the RESOLVED name, not "Jazz"


def test_playlist_delete_exact_wins(monkeypatch):
    monkeypatch.setattr(
        server.amp_api,
        "list_playlists",
        lambda: [{"id": "p.1", "name": "Jazz"}, {"id": "p.2", "name": "Jazz Favorites"}],
    )
    monkeypatch.setattr(server.amp_api, "delete_playlist", lambda pid: (True, ""))
    out = server._playlist_delete_api("Jazz")
    assert "Deleted playlist: Jazz" in out and "Favorites" not in out


def test_playlist_rename_ambiguous_refuses(monkeypatch):
    monkeypatch.setattr(
        server.amp_api,
        "list_playlists",
        lambda: [{"id": "p.1", "name": "Workout A"}, {"id": "p.2", "name": "Workout B"}],
    )
    monkeypatch.setattr(server.amp_api, "rename_playlist", lambda pid, n: (True, ""))
    out = server._playlist_rename_api("Workout", "New")
    assert out.startswith("Error") and "multiple" in out.lower()


# -- HIGH: in-MCP signin must offer the macOS Safari path -------------------


def test_signin_prefers_safari_on_macos(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    from applemusic_mcp import auth, safari

    saved = {}
    monkeypatch.setattr(safari, "media_user_token", lambda: (True, "TOK"))
    monkeypatch.setattr(auth, "save_user_token", lambda t: saved.setdefault("t", t))
    out = server._auth_action("signin")
    assert saved["t"] == "TOK"
    assert "Safari" in out and out.startswith("✓")  # signed in via Safari, no Chrome flow


def test_signin_safari_fail_no_playwright_guides_to_safari(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    from applemusic_mcp import browser, safari

    monkeypatch.setattr(safari, "media_user_token", lambda: (False, "Safari blocked."))
    monkeypatch.setattr(browser, "is_available", lambda: False)  # no Playwright
    out = server._auth_action("signin")
    assert "Apple Events" in out and "browser" in out.lower()  # Safari fix + [browser] option


# -- MEDIUM: off-macOS playlist add must de-dup + honor auto_add -------------

import types  # noqa: E402


def _ri(input_type, value, artist="", error=None):
    return types.SimpleNamespace(input_type=input_type, value=value, artist=artist, error=error)


def test_playlist_add_api_dedup(monkeypatch):
    monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.1", None))
    monkeypatch.setattr(
        server.amp_api,
        "get_tracks",
        lambda pid: [{"catalog_id": "123", "name": "Africa", "artist": "Toto"}],
    )
    monkeypatch.setattr(
        server, "_resolve_track", lambda t, a="": [_ri(server.InputType.CATALOG_ID, "123")]
    )
    calls = {}
    monkeypatch.setattr(
        server.amp_api, "add_tracks", lambda pid, items: calls.update(items=items) or (True, "")
    )
    out = add_over_the_web("Mix", "123")  # already present
    assert "items" not in calls  # add_tracks NOT called — de-duped
    assert "already in the playlist" in out.lower()


@pytest.mark.parametrize(
    "track, allow_duplicates, sent",
    [
        ("i.owned", False, []),
        ("i.new,i.new", False, ["i.new"]),
        ("1110000001,i.new", False, ["i.new"]),
        ("i.new,1110000001", False, ["i.new"]),
        ("Rosanna,i.new", False, ["1110000001"]),
        ("i.owned,i.new,i.new", True, ["i.owned", "i.new", "i.new"]),
        ("Rosanna,Rosanna", True, ["1110000001", "1110000001"]),
    ],
)
def test_playlist_add_api_dedups_by_library_id(track, allow_duplicates, sent, monkeypatch):
    in_playlist = {"relationship_id": "i.owned", "catalog_id": "123", "name": "Africa"}
    rosanna = {"id": "i.new", "catalog_id": "1110000001", "name": "Rosanna", "artist": "Toto"}
    monkeypatch.setattr(server.amp_api, "get_tracks", lambda pid: [in_playlist])
    monkeypatch.setattr(server.amp_api, "search_library_songs", lambda q, n=25: [rosanna])
    monkeypatch.setattr(
        server,
        "_look_up_catalog_song",
        lambda cid: (server._CatalogSong(cid, server._Edition("Rosanna"), "i.new"), ""),
    )
    posted = []
    monkeypatch.setattr(
        server.amp_api, "add_tracks", lambda pid, items: posted.extend(items) or (True, "")
    )
    out = add_over_the_web("p.1", track, allow_duplicates=allow_duplicates, auto_add=False)
    assert [i[0] if isinstance(i, tuple) else i for i in posted] == sent
    assert ("already in the playlist" in out) is not allow_duplicates


def test_playlist_add_api_auto_add_off_skips_catalog(monkeypatch):
    monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.1", None))
    monkeypatch.setattr(server.amp_api, "get_tracks", lambda pid: [])
    monkeypatch.setattr(
        server, "_resolve_track", lambda t, a="": [_ri(server.InputType.NAME, "New Song")]
    )
    monkeypatch.setattr(server.amp_api, "search_library_songs", lambda q, n=1: [])  # not in library
    searched = {}
    monkeypatch.setattr(
        server.amp_api,
        "search_catalog_songs",
        lambda q, n=1: searched.update(hit=1) or [{"id": "999", "name": "New Song", "artist": "X"}],
    )
    monkeypatch.setattr(server.amp_api, "add_tracks", lambda pid, items: (True, ""))
    out = add_over_the_web("Mix", "New Song", auto_add=False)
    assert "hit" not in searched  # did NOT catalog-search when opted out
    assert "auto_add=True" in out


def test_playlist_add_api_auto_add_on_searches_catalog(monkeypatch):
    monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.1", None))
    monkeypatch.setattr(server.amp_api, "get_tracks", lambda pid: [])
    monkeypatch.setattr(
        server, "_resolve_track", lambda t, a="": [_ri(server.InputType.NAME, "New Song")]
    )
    monkeypatch.setattr(
        server.amp_api,
        "search_catalog_songs",
        lambda q, n=1: [{"id": "999", "name": "New Song", "artist": "X"}],
    )
    added = {}
    monkeypatch.setattr(
        server.amp_api, "add_tracks", lambda pid, items: added.update(items=items) or (True, "")
    )
    out = add_over_the_web("Mix", "New Song", auto_add=True)
    assert added["items"] == ["999"] and "New Song" in out


HURT_NIN = {"id": "i.nin", "catalog_id": "1440837096", "name": "Hurt", "artist": "Nine Inch Nails"}
HURT_CASH = {"id": "i.cash", "catalog_id": "1440650428", "name": "Hurt", "artist": "Johnny Cash"}


@pytest.mark.parametrize("auto_add", [True, False])
@pytest.mark.parametrize(
    "in_playlist, wanted, sent",
    [
        ([HURT_NIN], [HURT_CASH], [HURT_CASH["catalog_id"]]),
        ([], [HURT_NIN, HURT_CASH], [HURT_NIN["catalog_id"], HURT_CASH["catalog_id"]]),
        ([{**HURT_NIN, "catalog_id": "1422648512"}], [HURT_NIN], []),
    ],
    ids=["other artist in playlist", "two artists in one add", "same artist, other edition"],
)
def test_playlist_add_off_macos_compares_title_and_artist(
    in_playlist, wanted, sent, auto_add, monkeypatch
):
    songs = [HURT_NIN, HURT_CASH]
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
    monkeypatch.setattr(server.amp_api, "get_tracks", lambda pid: in_playlist)
    monkeypatch.setattr(server.amp_api, "search_library_songs", lambda q, n=25: songs)
    monkeypatch.setattr(
        server.amp_api,
        "search_catalog_songs",
        lambda q, n=5: [{**s, "id": s["catalog_id"]} for s in songs],
    )
    monkeypatch.setattr(
        server,
        "_search_catalog_songs",
        lambda q, limit=5: [
            {
                "id": s["catalog_id"],
                "attributes": {"name": s["name"], "artistName": s["artist"]},
            }
            for s in songs
        ],
    )
    posted = []
    monkeypatch.setattr(
        server.amp_api, "add_tracks", lambda pid, items: posted.extend(items) or (True, "")
    )
    add = {
        "action": "add",
        "playlist": "p.1",
        "track": json.dumps([{"name": s["name"], "artist": s["artist"]} for s in wanted]),
        "auto_add": auto_add,
    }

    preview = server.playlist(**add, dry_run=True)
    assert posted == []
    server.playlist(**add)

    assert posted == sent
    assert [s["catalog_id"] for s in songs if s["catalog_id"] in preview] == sent


# -- MEDIUM: native catalog->playlist attach must `duplicate` AT MOST ONCE ---


class _Resp:
    def __init__(self, code, js):
        self.status_code = code
        self._js = js

    def json(self):
        return self._js


def _stub_attach(monkeypatch, add_calls, verify):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server, "get_storefront", lambda: "us")
    monkeypatch.setattr(server, "_VERIFY_DELAY_S", 0)
    monkeypatch.setattr(server, "_SYNC_POLL_BUDGET_S", 5)
    monkeypatch.setattr(server, "_SYNC_POLL_INTERVAL_S", 0)
    monkeypatch.setattr(server, "_SYNC_NUDGE_AFTER_S", 999)
    monkeypatch.setattr(
        server.requests,
        "get",
        lambda *a, **k: _Resp(
            200,
            {
                "results": {
                    "songs": {
                        "data": [
                            {"id": "123", "attributes": {"name": "Africa", "artistName": "Toto"}}
                        ]
                    }
                }
            },
        ),
    )
    monkeypatch.setattr(server.requests, "post", lambda *a, **k: _Resp(202, {}))
    monkeypatch.setattr(server.asc, "find_library_track", lambda n, a: (True, {}))  # synced
    monkeypatch.setattr(
        server.amp_api, "resolve_playlist", lambda n, **k: {"id": "p.user", "canEdit": True}
    )
    monkeypatch.setattr(server.amp_api, "playlist_kind", lambda pl: "user")

    def fake_add(pl, nm, ar, al):
        add_calls.append(1)
        return True, "added", None

    monkeypatch.setattr(server, "_smart_as_add_track_to_playlist", fake_add)
    monkeypatch.setattr(server, "_verify_track_in_playlist", verify)


def test_native_attach_adds_once_when_verify_never_confirms(monkeypatch):
    add_calls = []
    _stub_attach(monkeypatch, add_calls, lambda *a, **k: False)  # verify never confirms
    ok, msg, _steps = server._auto_search_and_add_to_playlist("Africa", "Toto", "My User PL")
    assert len(add_calls) == 1  # added EXACTLY once (old loop added up to 4x)
    assert not ok and ("did not persist" in msg.lower() or "reopen music" in msg.lower())


def test_native_attach_adds_once_then_verify_lag_succeeds(monkeypatch):
    add_calls = []
    seen = []

    def verify(*a, **k):
        seen.append(1)
        return len(seen) >= 2  # confirms on the 2nd poll (propagation lag)

    _stub_attach(monkeypatch, add_calls, verify)
    ok, msg, _steps = server._auto_search_and_add_to_playlist("Africa", "Toto", "My User PL")
    assert len(add_calls) == 1 and ok  # added once, then verified on retry


# -- task #6: native control confirms real state (no false "paused") --------


def test_pause_that_doesnt_stick_is_honest(monkeypatch):
    """If Music is still 'playing' after a pause, say so + point at the all-engines
    view — don't claim 'Playback: pause' (the old false-success / 'won't stay paused')."""
    monkeypatch.setattr(server.asc, "pause", lambda: (True, ""))
    monkeypatch.setattr(server.asc, "get_current_track", lambda: (True, {"state": "playing"}))
    out = server._playback_control("pause")
    assert "still playing" in out.lower() and "now_playing" in out


def test_pause_that_sticks_reports_paused(monkeypatch):
    monkeypatch.setattr(server.asc, "pause", lambda: (True, ""))
    monkeypatch.setattr(server.asc, "get_current_track", lambda: (True, {"state": "paused"}))
    out = server._playback_control("pause")
    assert "Playback: pause" in out and "paused" in out


# -- dev-session: transactional swap never loses the old track --------------


def test_swap_aborts_when_add_not_confirmed(monkeypatch):
    """If the new track's add can't be confirmed (Music.app revert), the OLD track is
    NOT removed — the Coltrane data-loss case."""
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    old = track("Old Song", "Somebody")
    FakeMusicApp([], playlist=[old]).install(monkeypatch, server.asc)
    monkeypatch.setattr(server, "_resolve_playlist", lambda p: _fake_resolved())
    monkeypatch.setattr(
        server, "_playlist_add_report", lambda *a, **k: report(("failed", "did not persist (revert)"))
    )
    removed = []
    monkeypatch.setattr(server, "_playlist_remove", lambda *a, **k: removed.append(k) or "removed")
    out = server.playlist(action="add", playlist="Jazz", track="Coltrane", replace="Old Song")
    assert "aborted" in out.lower() and removed == []  # old track kept


def test_swap_removes_old_only_after_add_confirms(monkeypatch):
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    old = track("Old Song", "Somebody")
    music = FakeMusicApp([], playlist=[old]).install(monkeypatch, server.asc)
    monkeypatch.setattr(
        server, "_playlist_add_report", lambda *a, **k: report(("added", "Coltrane (via Music.app)"))
    )
    monkeypatch.setattr(server, "_resolve_playlist", lambda p: _fake_resolved())
    monkeypatch.setattr(server, "_confirm_swap_track", lambda *a, **k: True)
    out = server.playlist(action="add", playlist="Jazz", track="Coltrane", replace="Old Song")
    assert "Swapped" in out and music.playlist == []


def test_swap_aborts_when_strict_confirm_fails(monkeypatch):
    """The add reports success but the STRICT confirm can't find the exact track (a
    reverted add hiding behind a similar title) → old track kept. The substring-verify
    data-loss fix."""
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    old = track("Old Song", "Somebody")
    FakeMusicApp([], playlist=[old]).install(monkeypatch, server.asc)
    monkeypatch.setattr(
        server, "_playlist_add_report", lambda *a, **k: report(("added", "One (via Music.app)"))
    )
    monkeypatch.setattr(server, "_resolve_playlist", lambda p: _fake_resolved())
    monkeypatch.setattr(server, "_confirm_swap_track", lambda *a, **k: False)
    removed = []
    monkeypatch.setattr(server, "_playlist_remove", lambda p, t, ar: removed.append(t) or "Removed")
    out = server.playlist(action="add", playlist="Jazz", track="One", replace="Old Song")
    assert "aborted" in out.lower() and removed == []


@pytest.mark.parametrize(
    "landed, results",
    [
        (True, [("added", "X (via Music.app)")]),
        (True, [("added", "Error, Not Found and Skipped"), ("added", "Reign of Terror")]),
        (False, []),
        (False, [("added", "A"), ("failed", "Could not find 'B' on 'X' in library or catalog")]),
        (False, [("added", "A"), ("not owned", "B")]),
        (False, [("added", "A"), ("duplicate", "B")]),
        (False, [("dropped", "A")]),
        (False, [("unconfirmed", "A")]),
    ],
)
def test_a_swap_goes_ahead_only_when_every_song_landed(landed, results):
    """Whatever the songs are called: the wording of a result never decides a removal."""
    assert report(*results, playlist="Not Added Yet").landed is landed


def test_an_error_never_counts_as_landed():
    failed = report(("added", "A"))
    failed.error = "API Error: reset"
    assert not failed.landed


# -- off-mac (Win/Linux) swap: API read-back guards the destructive remove --------


def _fake_resolved(api_id="p.1", name="Jazz"):
    return server.ResolvedPlaylist(raw_input=name, api_id=api_id, applescript_name=name)


@pytest.mark.parametrize("track", ["Coltrane", "i.abc"])
def test_offmac_swap_aborts_when_confirm_fails(track, monkeypatch):
    """Off-mac there's no native verify; if the strict confirm can't find the exact
    track, the old track is NOT removed."""
    store = _WebPlaylistStore(monkeypatch, ("i.old", "1", "Old Song", "Somebody"))

    def add(*args, **kwargs):
        store._add("p.1", ["2"])
        return report(("added", "Coltrane"))

    asked = []
    monkeypatch.setattr(server, "_playlist_add_report", add)
    monkeypatch.setattr(server, "_confirm_swap_track", lambda *a, **k: asked.append(a) or False)
    removed = []
    monkeypatch.setattr(server, "_playlist_remove_api", lambda p, t, **k: removed.append(t) or "rm")
    out = server.playlist(action="add", playlist="Jazz", track=track, replace="Old Song")
    assert "aborted" in out.lower() and removed == [] and asked


def test_offmac_swap_removes_old_after_confirm(monkeypatch):
    store = _WebPlaylistStore(monkeypatch, ("i.old", "1", "Old Song", "Somebody"))

    def add(*args, **kwargs):
        store._add("p.1", ["2"])
        return report(("added", "Coltrane"))

    monkeypatch.setattr(server, "_playlist_add_report", add)
    monkeypatch.setattr(server, "_confirm_swap_track", lambda *a, **k: True)
    removed = []
    monkeypatch.setattr(server, "_playlist_remove_api", lambda p, t, **k: removed.append(t) or "rm")
    out = server.playlist(action="add", playlist="Jazz", track="Coltrane", replace="Old Song")
    assert "Swapped" in out and removed == ["Old Song"]


class _WebPlaylistStore:
    """A playlist behind the web player API; every catalog song exists."""

    def __init__(self, monkeypatch, *rows):
        self.rows = [dict(zip(("relationship_id", "catalog_id", "name", "artist"), r)) for r in rows]
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
        monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.1", None))
        monkeypatch.setattr(server.amp_api, "resolve_playlist_id", lambda n, **k: "p.1")
        monkeypatch.setattr(server.amp_api, "get_tracks", lambda pid: [dict(r) for r in self.rows])
        monkeypatch.setattr(server.amp_api, "add_tracks", self._add)
        monkeypatch.setattr(server.amp_api, "remove_track", self._remove)
        monkeypatch.setattr(
            server,
            "_get_playlist_track_names",
            lambda pid: (True, [{**r, "id": r["relationship_id"]} for r in self.rows]),
        )

    def _add(self, pid, items):
        self.rows += [
            {"relationship_id": f"i.{i}", "catalog_id": i, "name": "Hurt", "artist": "Johnny Cash"}
            for i in items
        ]
        return True, ""

    def _remove(self, pid, song_id):
        self.rows = [r for r in self.rows if r["relationship_id"] != song_id]
        return True, ""


@pytest.mark.parametrize(
    "old, replace",
    [("Hurt (Live)", "Hurt"), ("Hurt", "Hurt"), ("Hurt (Live)", "Hurt (Live)")],
)
@pytest.mark.parametrize("new", ["1440650428", "Hurt"])
def test_offmac_swap_never_removes_the_song_it_just_added(new, old, replace, monkeypatch):
    store = _WebPlaylistStore(monkeypatch, ("i.old", "1", old, "Nine Inch Nails"))
    hurt = {"id": "1440650428", "name": "Hurt", "artist": "Johnny Cash"}
    monkeypatch.setattr(server.amp_api, "search_catalog_songs", lambda q, n=5: [hurt])
    out = server.playlist(
        action="add",
        playlist="Mix",
        track=new,
        artist="" if new.isdigit() else "Johnny Cash",
        replace=replace,
        auto_add=True,
    )
    assert "Swapped" in out
    assert [r["relationship_id"] for r in store.rows] == ["i.1440650428"]


@pytest.mark.parametrize(
    "in_playlist, replace",
    [
        ([("Africa", "Toto")], "Hurt"),
        ([("Love Story", "Taylor Swift"), ("Love Me Do", "The Beatles")], "Love"),
        ([("Hurt", "Nine Inch Nails"), ("Hurt", "Leona Lewis")], "Hurt"),
    ],
    ids=["missing", "part-of-two-titles", "two-artists"],
)
def test_offmac_swap_changes_nothing_when_the_old_song_is_unclear(
    in_playlist, replace, monkeypatch
):
    rows = [(f"i.{n}", str(n), *song) for n, song in enumerate(in_playlist)]
    store = _WebPlaylistStore(monkeypatch, *rows)
    swap = {"action": "add", "playlist": "Mix", "track": "1440650428", "replace": replace}
    monkeypatch.setattr(
        server,
        "_resolve_playlist",
        lambda p: server.ResolvedPlaylist(raw_input=p, api_id="p.1", applescript_name=p),
    )
    assert "Would not start the swap" in server.playlist(**swap, auto_add=True, dry_run=True)
    assert "Swap not started" in server.playlist(**swap, auto_add=True)
    assert [(r["name"], r["artist"]) for r in store.rows] == in_playlist


def test_offmac_swap_takes_the_exact_title_over_a_longer_one(monkeypatch):
    rows = [("i.0", "0", "Hurt (Live)", "Leona Lewis"), ("i.1", "1", "Hurt", "Nine Inch Nails")]
    store = _WebPlaylistStore(monkeypatch, *rows)
    out = server.playlist(
        action="add", playlist="Mix", track="1440650428", replace="Hurt", auto_add=True
    )
    assert "Swapped" in out
    assert [r["relationship_id"] for r in store.rows] == ["i.0", "i.1440650428"]


def test_offmac_swap_keeps_a_song_swapped_for_itself(monkeypatch):
    """Apple can accept a second copy without storing one; the first must not pass for it."""
    store = _WebPlaylistStore(monkeypatch, ("i.old", "1440650428", "Hurt", "Johnny Cash"))
    monkeypatch.setattr(server.amp_api, "add_tracks", lambda pid, items: (True, ""))
    out = server.playlist(
        action="add",
        playlist="Mix",
        track="1440650428",
        replace="Hurt",
        auto_add=True,
        allow_duplicates=True,
    )
    assert "Swap aborted" in out
    assert [r["relationship_id"] for r in store.rows] == ["i.old"]


@pytest.mark.parametrize("reads_behind, landed", [(1, True), (99, False)], ids=["late", "dropped"])
def test_offmac_add_waits_for_a_song_apple_lists_late(reads_behind, landed, monkeypatch):
    """#118: one early read called a song that landed "NOT added"."""
    store = _WebPlaylistStore(monkeypatch, ("i.old", "1", "Africa", "Toto"))
    before = list(store.rows)
    reads = []

    def get_tracks(pid):
        if len(store.rows) == len(before):
            return before
        reads.append(1)
        return before if len(reads) <= reads_behind else store.rows

    monkeypatch.setattr(server.amp_api, "get_tracks", get_tracks)
    out = server.playlist(action="add", playlist="Mix", track="1440650428", auto_add=True)
    assert ("Added 1 track(s)" in out) is landed
    assert ("NOT added" in out) is not landed


OTHER_VERSION = "a similar song was already in the playlist: Hurt (Live) - Johnny Cash (ID i.old)"


@pytest.mark.parametrize("allow_duplicates", [False, True])
def test_offmac_add_flags_another_version_and_its_id_removes_it(allow_duplicates, monkeypatch):
    rows = [("i.x", "1", "Hurt", "Leona Lewis"), ("i.old", "2", "Hurt (Live)", "Johnny Cash")]
    store = _WebPlaylistStore(monkeypatch, *rows)
    monkeypatch.setattr(server, "_write_rail", lambda a: "web")
    add = {"action": "add", "playlist": "Mix", "track": "1440650428", "auto_add": True}

    out = server.playlist(**add, allow_duplicates=allow_duplicates)

    assert "Added 1 track(s)" in out
    assert (OTHER_VERSION in out) is not allow_duplicates  # asked for, so no surprise
    assert "Leona Lewis" not in out
    if not allow_duplicates:
        assert "Hurt - Johnny Cash (ID i.1440650428)" in out
        assert "action='remove', playlist='p.1'" in out
    server.playlist(action="remove", playlist="p.1", track="i.1440650428")
    assert [r["relationship_id"] for r in store.rows] == ["i.x", "i.old"]


def test_a_flagged_add_still_counts_as_landed(monkeypatch):
    """Swapping one version for another must not be blocked by the flag."""
    store = _WebPlaylistStore(monkeypatch, ("i.old", "2", "Hurt (Live)", "Johnny Cash"))
    out = server.playlist(
        action="add", playlist="Mix", track="1440650428", replace="Hurt (Live)", auto_add=True
    )
    assert "Swapped" in out
    assert [r["relationship_id"] for r in store.rows] == ["i.1440650428"]


def test_confirm_swap_track_requires_exact_name(monkeypatch):
    """The strict confirm must NOT accept a substring collision — adding 'One' while
    'One More Time' is present must return False (the data-loss fix)."""
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
    listing = (True, [{"name": "One More Time", "artist": "Daft Punk"}])
    monkeypatch.setattr(server, "_get_playlist_track_names", lambda pid: listing)
    assert server._confirm_swap_track("One", "", api_id="p.1") is False
    exact = (True, [{"name": "One", "artist": "Metallica"}])
    monkeypatch.setattr(server, "_get_playlist_track_names", lambda pid: exact)
    assert server._confirm_swap_track("One", "", api_id="p.1") is True


# -- config dir: clean error instead of a raw traceback when unwritable -----------


def test_get_config_dir_raises_clean_error(monkeypatch):
    """An unwritable APPLEMUSIC_MCP_HOME (or root-owned mount) should give an
    actionable message, not a raw OSError traceback."""
    import applemusic_mcp.auth as auth

    def boom(*a, **k):
        raise PermissionError("Permission denied")

    monkeypatch.setattr("pathlib.Path.mkdir", boom)
    with pytest.raises(RuntimeError, match="config directory"):
        auth.get_config_dir()


def test_env_var_user_token_injection(monkeypatch):
    """APPLEMUSIC_USER_TOKEN is the headless/container injection path (for an Apple ID
    that requires a hardware key that can't reach the box)."""
    import applemusic_mcp.auth as auth

    monkeypatch.setenv("APPLEMUSIC_USER_TOKEN", "INJECTED-TOK")
    assert auth.get_user_token() == "INJECTED-TOK"
    assert auth.has_user_token() is True
