"""Fast, fully-mocked unit tests for applemusic_mcp.applescript.

These tests NEVER shell out to osascript or launch Music.app. Every I/O
boundary (run_applescript, subprocess.run, the JXA/CoreGraphics helpers, the
Quartz lock probe) is monkeypatched, so coverage is hardware-independent and
runs in well under a second.

They are deliberately NOT marked `slow` so they run in the default fast subset.
The companion file tests/test_applescript.py keeps the live/slow integration
tests; this file only exercises parsing, formatting, and control-flow.
"""

import re
import sys
import types

import pytest

from applemusic_mcp import applescript as asc
from applemusic_mcp import safari
from tests import conftest

# Keep a handle to the real implementation so its own logic can still be tested
# in isolation (with subprocess mocked). The conftest session sweep runs only for
# the live gates, so we do NOT stub run_applescript globally — that would
# leak into the live tests in tests/test_applescript.py. Instead every test here
# defaults to a no-op via the function-scoped autouse fixture below.
_real_run_applescript = asc.run_applescript


@pytest.fixture(autouse=True)
def _default_stub_run_applescript(monkeypatch):
    """Default every test in THIS module to a no-op run_applescript, overridden
    per-test by a Router/Seq. monkeypatch auto-reverts, so it never leaks into
    other modules' live tests."""
    monkeypatch.setattr(asc, "run_applescript", lambda script: (False, ""))


@pytest.mark.parametrize("gate, sweeps", [(None, False), ("TEST_API", True), ("TEST_UI", True)])
def test_debris_sweep_touches_music_only_for_a_live_gate(monkeypatch, gate, sweeps):
    scripts = []
    monkeypatch.setattr(asc, "is_available", lambda: True)
    monkeypatch.setattr(asc, "run_applescript", lambda s: scripts.append(s) or (True, ""))
    monkeypatch.delenv("TEST_API", raising=False)
    monkeypatch.delenv("TEST_UI", raising=False)
    if gate:
        monkeypatch.setenv(gate, "1")

    conftest._sweep_test_debris()

    assert bool(scripts) is sweeps


def _applescript_is_refused():
    try:
        safari.run_applescript("return 1")
    except pytest.fail.Exception:
        return True
    return False


@pytest.fixture(scope="module")
def refused_outside_a_test():
    return _applescript_is_refused()


def test_a_mocked_test_cannot_run_applescript():
    assert _applescript_is_refused()


@pytest.mark.skipif(conftest.live_gate_set(), reason="a live gate allows AppleScript here")
def test_class_and_module_hooks_cannot_run_applescript(refused_outside_a_test):
    assert refused_outside_a_test


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
class Router:
    """Route run_applescript calls to canned (ok, text) by substring match."""

    def __init__(self, rules, default=(True, "")):
        self.rules = rules
        self.default = default
        self.calls = []

    def __call__(self, *args):
        script = args[0] if args else ""
        self.calls.append(script)
        for sub, resp in self.rules:
            if sub in script:
                return resp
        return self.default


class Seq:
    """Return queued responses in order; default once exhausted.

    Accepts zero-arg calls so it doubles as a fake time.monotonic/time.time.
    """

    def __init__(self, responses, default=(True, "")):
        self.responses = list(responses)
        self.default = default
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args[0] if args else None)
        if self.responses:
            return self.responses.pop(0)
        return self.default


class Recorder:
    """run_applescript stub that records every script and returns a constant."""

    def __init__(self, ok, text=""):
        self.resp = (ok, text)
        self.calls = []

    def __call__(self, *args):
        self.calls.append(args[0] if args else "")
        return self.resp


def const(ok, text=""):
    return lambda *args: (ok, text)


def code_only(script):
    """Strip `--` comment lines so assertions test generated code, not prose.

    Without this, a comment explaining which idiom to avoid trips any test
    asserting that idiom is absent.
    """
    return "\n".join(ln for ln in script.splitlines() if not ln.strip().startswith("--"))


def proc(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _fast_env(monkeypatch):
    """Kill real sleeps and reset the module-level search-field cache."""
    monkeypatch.setattr(asc.time, "sleep", lambda *a, **k: None)
    monkeypatch.setattr(asc, "_search_field_cache", None, raising=False)
    yield


def setrun(monkeypatch, fake):
    monkeypatch.setattr(asc, "run_applescript", fake)
    return fake


# ===========================================================================
# Pure string / parsing helpers
# ===========================================================================
def test_is_available(monkeypatch):
    monkeypatch.setattr(asc.sys, "platform", "darwin")
    monkeypatch.setattr(asc.shutil, "which", lambda _: "/usr/bin/osascript")
    assert asc.is_available() is True
    monkeypatch.setattr(asc.shutil, "which", lambda _: None)
    assert asc.is_available() is False
    monkeypatch.setattr(asc.sys, "platform", "linux")
    assert asc.is_available() is False


def test_escape_for_applescript():
    # control chars stripped, backslash then quote escaped
    out = asc._escape_for_applescript('a\r\nb\tc"d\\e')
    assert "\n" not in out and "\t" not in out and "\r" not in out
    assert '\\"' in out and "\\\\" in out


def test_name_contains_clause_variants():
    # Title that is only punctuation -> fallback single clause from original
    only_punct = asc._name_contains_clause("...")
    assert only_punct.startswith("name contains")
    # Single surviving fragment -> no parens
    single = asc._name_contains_clause("Wait...")
    assert single == 'name contains "Wait"'
    # Multiple fragments -> parenthesized AND
    multi = asc._name_contains_clause("That's a No No")
    assert multi.startswith("(") and " and " in multi


@pytest.mark.parametrize(
    "line,expected_name",
    [
        ("no delimiter here", None),
        ("a|||b|||c", None),  # < 7 parts
    ],
)
def test_parse_library_track_line_rejects(line, expected_name):
    assert asc._parse_library_track_line(line) is None


def test_parse_library_track_line_full():
    d = asc._parse_library_track_line("N|||Ar|||Al|||125|||Rock|||2020|||PID|||true")
    assert d["name"] == "N" and d["duration"] == "2:05" and d["explicit"] == "Yes"
    # bad duration -> empty; only 7 fields -> Unknown explicit
    d2 = asc._parse_library_track_line("N|||Ar|||Al|||xx|||Rock|||2020|||PID")
    assert d2["duration"] == "" and d2["explicit"] == "Unknown"
    # explicit false -> No
    d3 = asc._parse_library_track_line("N|||Ar|||Al|||10|||G|||Y|||P|||false")
    assert d3["explicit"] == "No"


def test_track_filter_clause():
    assert asc._track_filter_clause(track_id="X").startswith("whose persistent ID")
    assert "artist contains" in asc._track_filter_clause("Song", artist="A")
    assert asc._track_filter_clause("Song").startswith("whose ")
    assert asc._track_filter_clause() is None


def test_library_track_query_and_resolve():
    assert "artist contains" in asc._library_track_query("S", "A")
    assert asc._library_track_query("S").startswith("first track")
    with_artist = asc._resolve_library_track_applescript("S", "A")
    assert "allArtists" in with_artist
    no_artist = asc._resolve_library_track_applescript("S")
    assert "allArtists" not in no_artist and "targetTrack" in no_artist


# ===========================================================================
# run_applescript (the real implementation) + classify_error
# ===========================================================================
def test_run_applescript_paths(monkeypatch):
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: proc(0, " hi \n"))
    assert _real_run_applescript("x") == (True, "hi")

    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: proc(1, "", " boom "))
    assert _real_run_applescript("x") == (False, "boom")

    def _timeout(*a, **k):
        raise asc.subprocess.TimeoutExpired(cmd="osascript", timeout=30)

    monkeypatch.setattr(asc.subprocess, "run", _timeout)
    ok, msg = _real_run_applescript("x")
    assert ok is False and "timed out" in msg

    def _boom(*a, **k):
        raise RuntimeError("nope")

    monkeypatch.setattr(asc.subprocess, "run", _boom)
    ok, msg = _real_run_applescript("x")
    assert ok is False and "nope" in msg


@pytest.mark.parametrize(
    "text,expected",
    [
        ("", asc.ERROR_UNKNOWN),
        ("AppleScript timed out after 30 seconds", asc.ERROR_TIMEOUT),
        ("error -1743 Not authorized", asc.ERROR_AUTOMATION_DENIED),
        ("not authorised", asc.ERROR_AUTOMATION_DENIED),
        ("Music isn't running (-10810)", asc.ERROR_MUSIC_NOT_RUNNING),
        ("syntax error: expected end but found x", asc.ERROR_SYNTAX),
        ("can't get track 99", asc.ERROR_UNKNOWN),
    ],
)
def test_classify_error(text, expected):
    assert asc.classify_error(text) == expected


# ===========================================================================
# Playback one-liners
# ===========================================================================
def test_playback_oneliners(monkeypatch):
    r = setrun(monkeypatch, Recorder(True, "ok"))
    for fn in (
        asc.play,
        asc.pause,
        asc.playpause,
        asc.stop,
        asc.next_track,
        asc.previous_track,
        asc.get_player_state,
        asc.get_repeat,
    ):
        assert fn() == (True, "ok")
    assert asc.seek(12.5) == (True, "ok")
    assert asc.set_volume(250) == (True, "ok")  # clamped, no raise
    assert asc.set_shuffle(True) == (True, "ok")
    assert "tell application" in r.calls[-1]


def test_get_current_track(monkeypatch):
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_current_track() == (False, "err")

    setrun(monkeypatch, const(True, "STOPPED"))
    assert asc.get_current_track() == (True, {"state": "stopped"})

    setrun(monkeypatch, const(True, "name:Song\nartist:A\nbad-line\nyear:2020"))
    ok, info = asc.get_current_track()
    assert ok and info["state"] == "playing" and info["name"] == "Song" and info["year"] == "2020"


def test_get_volume(monkeypatch):
    setrun(monkeypatch, const(True, "42"))
    assert asc.get_volume() == (True, 42)
    setrun(monkeypatch, const(True, "loud"))
    ok, msg = asc.get_volume()
    assert ok is False and "Invalid volume" in msg
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_volume() == (False, "err")


def test_get_shuffle(monkeypatch):
    setrun(monkeypatch, const(True, "true"))
    assert asc.get_shuffle() == (True, True)
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_shuffle() == (False, "err")


def test_set_repeat(monkeypatch):
    r = setrun(monkeypatch, Recorder(True, "ok"))
    assert asc.set_repeat("none") == (True, "ok")  # synonym -> off
    assert "to off" in r.calls[-1]
    assert asc.set_repeat("one") == (True, "ok")
    ok, msg = asc.set_repeat("bogus")
    assert ok is False and "Invalid repeat" in msg


# ===========================================================================
# Playlist operations
# ===========================================================================
def test_get_playlists(monkeypatch):
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_playlists() == (False, "err")
    setrun(monkeypatch, const(True, "P|||ID|||true|||5|||3:00|||\x1eshort|||line"))
    ok, pls = asc.get_playlists()
    assert ok and len(pls) == 1 and pls[0]["smart"] is True and pls[0]["track_count"] == 5


def test_get_playlists_bulk_path_is_one_script(monkeypatch):
    seq = Seq([(True, "P|||ID|||false|||2|||1:00")])
    setrun(monkeypatch, seq)
    ok, pls = asc.get_playlists()
    assert ok and pls[0]["id"] == "ID" and pls[0]["track_count"] == 2
    assert len(seq.calls) == 1 and "properties of every user playlist" in seq.calls[0]


def test_get_playlists_unreadable_property_falls_back_to_slow(monkeypatch):
    seq = Seq(
        [
            (False, "Music got an error: Can’t get persistent ID of user playlist 7. (-1728)"),
            (True, "P|||ID|||true|||5|||3:00"),
        ]
    )
    setrun(monkeypatch, seq)
    ok, pls = asc.get_playlists()
    assert ok and pls[0]["name"] == "P"
    assert len(seq.calls) == 2 and "repeat with p in user playlists" in seq.calls[1]


def test_get_playlists_timeout_is_not_retried(monkeypatch):
    seq = Seq([(False, "AppleScript timed out after 30 seconds")])
    setrun(monkeypatch, seq)
    assert asc.get_playlists() == (False, "AppleScript timed out after 30 seconds")
    assert len(seq.calls) == 1


# Captured at import, before conftest's autouse stub replaces it per test.
_real_get_playlist_names = asc.get_playlist_names


def test_get_playlist_names_is_one_script(monkeypatch):
    seq = Seq([(True, "🤟👶🎸 Alice & Bob\nJazz Mix")])
    setrun(monkeypatch, seq)
    assert _real_get_playlist_names() == (True, ["🤟👶🎸 Alice & Bob", "Jazz Mix"])
    assert len(seq.calls) == 1 and "name of every user playlist" in seq.calls[0]
    assert "count of tracks" not in seq.calls[0]


def test_playlist_names_starting_with_includes_apple_music_playlists(monkeypatch):
    # Replay playlists are subscription playlists: `every user playlist` misses them.
    seq = Seq([(True, "Replay 2025\nReplay All Time")])
    setrun(monkeypatch, seq)
    assert asc.get_playlist_names_starting_with("Replay ") == (
        True,
        ["Replay 2025", "Replay All Time"],
    )
    assert 'name of every playlist whose name starts with "Replay "' in seq.calls[0]


def test_playlist_names_starting_with_escapes_and_reports_errors(monkeypatch):
    seq = Seq([(False, "Not authorized (-1743)")])
    setrun(monkeypatch, seq)
    assert asc.get_playlist_names_starting_with('a"b') == (False, "Not authorized (-1743)")
    assert 'starts with "a\\"b"' in seq.calls[0]


def test_find_playlist_prefers_an_exact_apple_music_playlist_over_a_partial_own_one():
    script = asc._find_playlist_applescript("Replay 2018")
    exact_sub = script.index('first subscription playlist whose name is "Replay 2018"')
    assert script.index('first user playlist whose name is "Replay 2018"') < exact_sub
    assert exact_sub < script.index('first user playlist whose name contains "Replay 2018"')


def test_is_subscription_playlist(monkeypatch):
    seq = Seq([(True, "true")])
    setrun(monkeypatch, seq)
    assert asc.is_subscription_playlist('Replay "2018"') is True
    assert 'every subscription playlist whose name is "Replay \\"2018\\""' in seq.calls[0]
    setrun(monkeypatch, Seq([(False, "-1743")]))
    assert asc.is_subscription_playlist("Replay 2018") is False


def test_bulk_list_reads_apple_music_playlists_without_hiding_errors(monkeypatch):
    seq = Seq([(True, "")])
    setrun(monkeypatch, seq)
    asc._get_playlists_bulk()
    assert "properties of every subscription playlist" in seq.calls[0]
    # A failed read must fail the bulk script (so the slow path runs), not
    # quietly drop every Apple Music playlist.
    assert "set subProps to {}" not in seq.calls[0]


def test_slow_list_reads_apple_music_playlists_one_property_at_a_time(monkeypatch):
    seq = Seq([(True, "")])
    setrun(monkeypatch, seq)
    asc._get_playlists_slow()
    script = seq.calls[0]
    assert "repeat with p in subscription playlists" in script
    sub = script[script.index("repeat with p in subscription playlists") :]
    assert sub.count("on error") == 5  # name, ID, count, time, description each guarded


def test_get_playlists_parses_apple_music_rows(monkeypatch):
    seq = Seq([(True, "Mine|||A1|||false|||3|||9:00|||\x1eReplay 2025|||B2|||false|||100|||6:12:00|||")])
    setrun(monkeypatch, seq)
    ok, rows = asc.get_playlists()
    assert ok and [r["name"] for r in rows] == ["Mine", "Replay 2025"]
    assert rows[1]["track_count"] == 100 and rows[1]["smart"] is False


def test_get_playlists_keeps_a_description_with_line_breaks_and_delimiters(monkeypatch):
    out = "Mine|||A1|||false|||3|||9:00|||Alice\nBob ||| Carol\x1eNext|||B2|||false|||1|||3:00|||"
    seq = Seq([(True, out)])
    setrun(monkeypatch, seq)
    ok, rows = asc.get_playlists()
    assert ok and [r["name"] for r in rows] == ["Mine", "Next"]
    assert rows[0]["description"] == "Alice\nBob ||| Carol"
    assert rows[1]["description"] == ""
    assert len(seq.calls) == 1  # no extra call for the description


def test_both_playlist_reads_ask_for_the_description_and_guard_it(monkeypatch):
    for read, ref in ((asc._get_playlists_bulk, "r"), (asc._get_playlists_slow, "p")):
        seq = Seq([(True, "")])
        setrun(monkeypatch, seq)
        read()
        script = seq.calls[0]
        assert "set rowEnd to character id 30" in script
        own, apple_music = script.split("subscription playlist", 1)
        for loop in (own, apple_music):
            assert loop.count(f"set pDesc to description of {ref}") == 1
            assert loop.count("if pDesc is missing value then") == 1
            assert loop.count("& pDesc & rowEnd") == 1


def test_bulk_list_reads_each_kind_of_playlist_into_a_variable_once(monkeypatch):
    # Looping over `(properties of every ...)` directly may send an event per property read.
    seq = Seq([(True, "")])
    setrun(monkeypatch, seq)
    asc._get_playlists_bulk()
    assert "set allProps to properties of every user playlist" in seq.calls[0]
    assert "set subProps to properties of every subscription playlist" in seq.calls[0]
    assert "repeat with r in subProps" in seq.calls[0]


def test_folder_tree_includes_apple_music_playlists(monkeypatch):
    seq = Seq([(True, "")])
    setrun(monkeypatch, seq)
    asc.get_folder_tree()
    assert "(every user playlist) & (every subscription playlist)" in seq.calls[0]


def test_get_playlist_names_logic_error_falls_back_to_full_read(monkeypatch):
    seq = Seq(
        [
            (False, "Music got an error: Can’t get name of user playlist 7. (-1728)"),
            (True, "P|||ID|||false|||2|||1:00"),
        ]
    )
    setrun(monkeypatch, seq)
    assert _real_get_playlist_names() == (True, ["P"])
    assert len(seq.calls) == 2


def test_get_playlist_names_timeout_is_not_retried(monkeypatch):
    seq = Seq([(False, "AppleScript timed out after 30 seconds")])
    setrun(monkeypatch, seq)
    assert _real_get_playlist_names() == (False, "AppleScript timed out after 30 seconds")
    assert len(seq.calls) == 1


def test_get_playlist_tracks_bulk_and_slow(monkeypatch):
    # bulk fails with Can't get -> slow fallback succeeds
    seq = Seq([(False, "Can't get foo"), (True, "N|||Ar|||Al|||bad|||||||||PID")])
    setrun(monkeypatch, seq)
    ok, tracks = asc.get_playlist_tracks("PL")
    assert ok and tracks[0]["duration"] == "" and tracks[0]["id"] == "PID"
    assert len(seq.calls) == 2  # both bulk + slow ran

    # ERROR: prefix
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    ok, msg = asc.get_playlist_tracks("PL")
    assert ok is False and msg == "Playlist not found"

    # both paths failing reports the error rather than hanging on
    setrun(monkeypatch, const(False, "boom"))
    assert asc.get_playlist_tracks("PL") == (False, "boom")


@pytest.mark.parametrize(
    "bulk_error, retries, why",
    [
        (
            "Music got an error: Can't get name of {x}. (-1728)",
            True,
            "logic-level: the case the per-track loop survives",
        ),
        ("Cannot connect to target", True, "unclassified -> cascade, as classify_error intends"),
        (
            "AppleScript timed out after 30 seconds",
            False,
            "slow path sends ~7x more events; it would time out too",
        ),
        (
            "Not authorized to send Apple events to Music. (-1743)",
            False,
            "permission denied is not per-track",
        ),
        ("Music got an error: Application isn't running. (-600)", False, "nothing to talk to"),
        (
            "syntax error: Expected end of line but found identifier.",
            False,
            "our bug; retrying hides it",
        ),
    ],
)
def test_get_playlist_tracks_retries_only_logic_level_failures(
    monkeypatch, bulk_error, retries, why
):
    """Only a failure that could plausibly be per-track earns the slow path.

    What changed is the axis of the decision. The old gate matched English
    error text (`"Can" in output and "get" in output`) -- so it retried a
    timeout never (no such words) and "Cannot connect to target" always
    ("tar-get"), neither for a reason connected to the failure. The gate is
    now the error's CLASS: an environmental failure is not retried, because
    the slow path issues ~7x more Apple Events, so a Music that already
    timed out fails again and the user waits 60s for the same error.
    Unclassified errors still cascade, which is what classify_error's
    `unknown` category exists for.
    """
    seq = Seq([(False, bulk_error), (True, "N|||Ar|||Al|||125|||G|||2020|||PID")])
    setrun(monkeypatch, seq)
    ok, result = asc.get_playlist_tracks("PL")

    assert len(seq.calls) == (2 if retries else 1), why
    if retries:
        assert ok and result[0]["id"] == "PID"
    else:
        assert (ok, result) == (False, bulk_error)


def test_get_playlist_tracks_bulk_rejects_non_numeric_limit(monkeypatch):
    """`limit` is interpolated into the script, so it must be an int -- but a
    bad one has to come back as (False, message), not raise out of a function
    whose whole contract is a tuple."""
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    ok, msg = asc._get_playlist_tracks_bulk("PL", "; do evil")
    assert ok is False and "must be an integer" in msg
    assert recorder.calls == [], "nothing should reach osascript"

    # success bulk with good duration
    setrun(monkeypatch, const(True, "N|||Ar|||Al|||125|||G|||2020|||PID"))
    ok, tracks = asc.get_playlist_tracks("PL")
    assert ok and tracks[0]["duration"] == "2:05"

    # Music reports an unset year as 0. The bulk read has no per-track
    # try/catch to blank it, and ~12% of a real library hits this, so a
    # passthrough would have consumers reporting a release year of 0.
    setrun(monkeypatch, const(True, "N|||Ar|||Al|||125|||G|||0|||PID"))
    ok, tracks = asc.get_playlist_tracks("PL")
    assert ok and tracks[0]["year"] == ""
    setrun(monkeypatch, const(True, "N|||Ar|||Al|||125|||G|||2020|||PID"))
    assert asc.get_playlist_tracks("PL")[1][0]["year"] == "2020", "real years survive"


def test_get_playlist_tracks_bulk_limits_property_fetch_to_slice(monkeypatch):
    """Regression test: the bulk fast-path must bound its property reads to
    (at most) `limit` tracks, not pull properties for the whole playlist.

    Before the fix, `_get_playlist_tracks_bulk` unconditionally read every
    property (name/artist/album/duration/genre/year/persistent ID) for
    *all* tracks in the playlist via `<property> of allTracks`, and only
    applied `limit` afterward when formatting the output string. That makes
    the AppleScript call cost O(playlist size) instead of O(limit), which is
    what caused timeouts on multi-thousand-track playlists even when only a
    handful of tracks were requested.
    """
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)

    asc._get_playlist_tracks_bulk("PL", 5)

    assert len(recorder.calls) == 1
    script = recorder.calls[0]

    # None of the bulk property reads should be taken against the full,
    # unsliced `allTracks` list -- they must be bounded to (at most) `limit`
    # tracks first.
    for prop in ("name", "artist", "album", "duration", "genre", "year", "persistent ID"):
        assert f"{prop} of allTracks" not in script, (
            f"bulk fetch reads '{prop}' from the full playlist track list "
            "instead of a slice bounded by `limit` -- this is O(playlist "
            "size) instead of O(limit) and will time out on large playlists"
        )


def test_get_playlist_tracks_bulk_uses_reference_form(monkeypatch):
    """The bulk read must address the tracks as a range OF THE PLAYLIST.

    `set allTracks to tracks of targetPlaylist` materializes a plain
    AppleScript list, and `<property> of <plain list>` does not distribute:
    Music raises -1728 and names every track in the error, so the fast path
    failed 100% of the time on Music 1.5.6 and every call silently served
    from the slow path (which skips genre/year). Only the collection-reference
    form -- `name of tracks 1 thru N of targetPlaylist` -- is evaluated by the
    app, and it is the idiom SKILL.md has documented all along.
    """
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    asc._get_playlist_tracks_bulk("PL", 5)
    script = code_only(recorder.calls[0])

    for prop in ("name", "artist", "album", "duration", "genre", "year", "persistent ID"):
        assert f"{prop} of tracks startPos thru maxTracks of targetPlaylist" in script, (
            f"'{prop}' must be read as a range of targetPlaylist; reading it off an "
            "intermediate list variable raises -1728 and kills the fast path"
        )
        # A 1-track range returns a bare value rather than a 1-item list, so
        # without the coercion `item 1 of allNames` indexes into the string
        # and yields its first CHARACTER ("T" instead of "Take On Me").
        assert (
            f"(get {prop} of tracks startPos thru maxTracks of targetPlaylist) as list" in script
        ), f"'{prop}' must be coerced `as list` or limit=1 returns one character"

    assert "set allTracks to" not in script


@pytest.mark.parametrize(
    "limit, expected",
    [
        (5, "set maxTracks to 5"),
        (0, "set maxTracks to 0"),
        (-3, "set maxTracks to 0"),  # negative would count back from the END
    ],
)
def test_get_playlist_tracks_bulk_clamps_limit(monkeypatch, limit, expected):
    """Both range clamps are load-bearing -- each bad bound is an AppleScript
    error, not an empty result.

    `tracks 1 thru 0` raises -1728, and its message enumerates the entire
    playlist (1,096,166 bytes on a 12,457-track playlist). A negative limit is
    worse than useless: `tracks 1 thru -3` means "through the third-from-last",
    i.e. nearly the whole playlist -- the exact cost this bound exists to avoid.
    """
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    asc._get_playlist_tracks_bulk("PL", limit)
    script = recorder.calls[0]

    assert expected in script
    assert "if maxTracks < startPos then return output" in script, (
        "an empty page must return before the range"
    )
    assert "if maxTracks > trackCount then set maxTracks to trackCount" in script, (
        "a range past the end of the playlist is an error, not a truncation"
    )


def _track_lines(start, count):
    """`count` track lines, numbered from `start`, as the read scripts emit them."""
    return "".join(f"T{i}|||Ar|||Al|||60|||G|||2020|||ID{i}\n" for i in range(start, start + count))


def _page_output(total, start, count):
    return f"total:{total}\n" + _track_lines(start, count)


def test_get_playlist_tracks_bulk_offsets_the_range(monkeypatch):
    """A page starts after `offset` tracks and ends `limit` tracks later."""
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    asc._get_playlist_tracks_bulk("PL", 5, 10)
    script = code_only(recorder.calls[0])

    assert "set startPos to 10 + 1" in script
    assert "set maxTracks to 15" in script
    assert "tracks startPos thru maxTracks of targetPlaylist" in script
    assert "if startPos > trackCount then return output" in script, (
        "an offset past the end must return the total, not raise -1728"
    )


def test_get_playlist_tracks_slow_offsets_the_range(monkeypatch):
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    asc._get_playlist_tracks_slow("PL", 5, 10)
    script = code_only(recorder.calls[0])

    assert "set startPos to 10 + 1" in script
    assert "set maxTracks to 15" in script
    assert "set pageTracks to (tracks startPos thru maxTracks of targetPlaylist) as list" in script
    assert "repeat with i from 1 to (maxTracks - startPos + 1)" in script
    assert "allTracks" not in script, "the whole playlist must not be loaded for one page"


@pytest.mark.parametrize("fetch", ["_get_playlist_tracks_bulk", "_get_playlist_tracks_slow"])
def test_playlist_track_scripts_report_the_real_total(monkeypatch, fetch):
    """Both read scripts lead with `total:<N>`, so a page is never mistaken
    for the playlist: this is what lets a caller say `1-500 of 2253`."""
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    getattr(asc, fetch)("PL", 5)
    script = code_only(recorder.calls[0])

    assert 'set output to "total:" & trackCount' in script
    assert "if trackCount is 0 then return output" in script


@pytest.mark.parametrize("fetch", ["_get_playlist_tracks_bulk", "_get_playlist_tracks_slow"])
def test_playlist_track_scripts_reject_non_numeric_offset(monkeypatch, fetch):
    recorder = Recorder(True, "")
    setrun(monkeypatch, recorder)
    ok, msg = getattr(asc, fetch)("PL", 5, "; do evil")
    assert ok is False and "offset must be an integer" in msg
    assert recorder.calls == [], "nothing should reach osascript"


def test_get_playlist_tracks_page_returns_the_playlist_total(monkeypatch):
    """The reported total is the playlist's size, not the page's."""
    setrun(monkeypatch, const(True, _page_output(2253, 500, 3)))
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 500, 3)

    assert ok
    assert [t["id"] for t in tracks] == ["ID500", "ID501", "ID502"]
    assert total == 2253


def test_get_playlist_tracks_page_past_the_end_is_empty_with_total(monkeypatch):
    setrun(monkeypatch, const(True, "total:40\n"))
    assert asc.get_playlist_tracks_page("PL", 100, 10) == (True, [], 40)


def test_get_playlist_tracks_page_empty_playlist(monkeypatch):
    setrun(monkeypatch, const(True, "total:0\n"))
    assert asc.get_playlist_tracks_page("PL", 0, 10) == (True, [], 0)


def test_get_playlist_tracks_page_without_a_total_line_is_a_lower_bound(monkeypatch):
    """Output with no `total:` line (a stubbed run) can only say the playlist
    reaches the end of this page."""
    setrun(monkeypatch, const(True, _track_lines(0, 2)))
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 10, 5)
    assert ok and len(tracks) == 2 and total == 12


def test_get_playlist_tracks_page_failures_carry_a_zero_total(monkeypatch):
    setrun(monkeypatch, const(False, "boom"))
    assert asc.get_playlist_tracks_page("PL", 0, 10) == (False, "boom", 0)
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.get_playlist_tracks_page("PL", 0, 10) == (False, "Playlist not found", 0)
    ok, msg, total = asc.get_playlist_tracks_page("PL", "x", 10)
    assert (ok, total) == (False, 0) and "offset must be an integer" in msg


def test_get_playlist_tracks_page_slow_fallback_keeps_the_offset(monkeypatch):
    seq = Seq([(False, "Can't get foo"), (True, "total:900\nN|||Ar|||Al|||60|||||||||PID")])
    setrun(monkeypatch, seq)
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 500, 100)

    assert ok and total == 900 and tracks[0]["id"] == "PID"
    assert len(seq.calls) == 2
    assert "set startPos to 500 + 1" in seq.calls[1]


def test_get_playlist_tracks_passes_the_offset_through(monkeypatch):
    recorder = Recorder(True, "total:3\n")
    setrun(monkeypatch, recorder)
    assert asc.get_playlist_tracks("PL", 2, 1) == (True, [])
    assert "set startPos to 1 + 1" in recorder.calls[0]
    assert "set maxTracks to 3" in recorder.calls[0]


def test_get_all_playlist_tracks_reads_every_page(monkeypatch):
    """A 1200-track playlist is read in three calls and comes back whole -- the
    old default stopped it at 500, so copying it silently dropped 700 tracks."""
    seq = Seq(
        [
            (True, _page_output(1200, 0, 500)),
            (True, _page_output(1200, 500, 500)),
            (True, _page_output(1200, 1000, 200)),
        ]
    )
    setrun(monkeypatch, seq)
    ok, tracks = asc.get_all_playlist_tracks("PL")

    assert ok and len(tracks) == 1200
    assert [t["id"] for t in tracks] == [f"ID{i}" for i in range(1200)]
    assert len(seq.calls) == 3
    assert "set startPos to 500 + 1" in seq.calls[1]
    assert "set startPos to 1000 + 1" in seq.calls[2]


def test_get_all_playlist_tracks_short_playlist_is_one_call(monkeypatch):
    seq = Seq([(True, _page_output(3, 0, 3))])
    setrun(monkeypatch, seq)
    ok, tracks = asc.get_all_playlist_tracks("PL")
    assert ok and len(tracks) == 3 and len(seq.calls) == 1


def test_get_all_playlist_tracks_reports_a_failing_page(monkeypatch):
    # A timeout is environmental, so it is reported rather than retried.
    timeout = "AppleScript timed out after 30 seconds"
    seq = Seq([(True, _page_output(1200, 0, 500)), (False, timeout)])
    setrun(monkeypatch, seq)
    assert asc.get_all_playlist_tracks("PL") == (False, timeout)


def test_get_all_playlist_tracks_fails_if_the_playlist_changes_between_pages(monkeypatch):
    """Tracks added or removed between pages shift every later page, so the read
    fails instead of handing back (or copying) a playlist stitched together from
    two different states."""
    seq = Seq([(True, _page_output(1200, 0, 500)), (True, "total:500\n")])
    setrun(monkeypatch, seq)
    ok, message = asc.get_all_playlist_tracks("PL")

    assert ok is False and "changed while it was being read" in message
    assert len(seq.calls) == 2


def test_get_all_playlist_tracks_does_not_re_read_after_an_unreadable_track(monkeypatch):
    """The per-track fallback skips a track it cannot read, so a page can hold
    fewer rows than it covers. The next page must start where the last one
    ended, not at the row count, or the overlap comes back twice (and a copy
    adds each duplicate to the new playlist)."""
    short_page = "total:1000\n" + _track_lines(0, 499)  # row 499 was unreadable
    seq = Seq([(True, short_page), (True, _page_output(1000, 500, 500))])
    setrun(monkeypatch, seq)
    ok, tracks = asc.get_all_playlist_tracks("PL")

    ids = [t["id"] for t in tracks]
    assert ok and len(ids) == len(set(ids)) == 999
    assert "ID499" not in ids
    assert "set startPos to 500 + 1" in seq.calls[1]


def test_get_all_playlist_tracks_keeps_going_past_a_page_of_unreadable_tracks(monkeypatch):
    """An all-unreadable page comes back empty with the playlist still longer;
    the read must carry on to the pages after it."""
    seq = Seq(
        [
            (True, _page_output(1200, 0, 500)),
            (True, "total:1200\n"),
            (True, _page_output(1200, 1000, 200)),
        ]
    )
    setrun(monkeypatch, seq)
    ok, tracks = asc.get_all_playlist_tracks("PL")

    assert ok and len(tracks) == 700
    assert len(seq.calls) == 3
    assert "set startPos to 1000 + 1" in seq.calls[2]


def test_get_playlist_tracks_page_keeps_a_track_titled_like_the_header(monkeypatch):
    """Track titles are untrusted text. One that starts with "total:" is a track
    row, not the header, and must not be swallowed (or hide a track from a copy)."""
    output = "total:3\n" + "total: 5|||Ar|||Al|||60|||G|||2020|||IDX\n" + _track_lines(1, 2)
    setrun(monkeypatch, const(True, output))
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 0, 10)

    assert ok and total == 3
    assert [t["id"] for t in tracks] == ["IDX", "ID1", "ID2"]
    assert tracks[0]["name"] == "total: 5"


def test_get_playlist_tracks_page_ignores_a_malformed_total_line(monkeypatch):
    """Only a whole `total:<digits>` line is the header; anything else is data."""
    setrun(monkeypatch, const(True, "total:abc\n" + _track_lines(0, 2)))
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 0, 10)
    assert ok and len(tracks) == 2 and total == 2  # lower bound, no header found


def test_get_playlist_tracks_matching_does_not_re_read_after_an_unreadable_track(monkeypatch):
    """Same stepping rule for a filtered read: no track is matched twice."""
    short_page = "total:1000\n" + _track_lines(0, 499)
    seq = Seq([(True, short_page), (True, _page_output(1000, 500, 500))])
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching("PL", lambda t: True, 0, 0)

    ids = [t["id"] for t in matches]
    assert ok and len(ids) == len(set(ids)) == 999 and total == 999
    assert "set startPos to 500 + 1" in seq.calls[1]


def test_get_playlist_tracks_matching_keeps_going_past_an_empty_page(monkeypatch):
    seq = Seq(
        [
            (True, _page_output(1200, 0, 500)),
            (True, "total:1200\n"),
            (True, _page_output(1200, 1000, 200)),
        ]
    )
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching("PL", lambda t: True, 0, 0)
    assert ok and len(matches) == 700 and total == 700


def test_get_playlist_tracks_page_only_trusts_the_first_line_as_the_header(monkeypatch):
    """A title with an embedded newline can put a `total:<N>` line of its own in
    the middle of the output. Only the script's first line is the header, so it
    cannot spoof the playlist's size."""
    output = "total:3\nA\ntotal:99\n" + _track_lines(0, 2)
    setrun(monkeypatch, const(True, output))
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 0, 10)

    assert ok and total == 3
    assert [t["id"] for t in tracks] == ["ID0", "ID1"]


def test_get_playlist_tracks_page_reads_a_long_range_a_page_at_a_time(monkeypatch):
    """limit=1200 is three short Music.app calls, not one that can hit the 30s
    osascript timeout, and the tracks come back in order."""
    seq = Seq(
        [
            (True, _page_output(2000, 100, 500)),
            (True, _page_output(2000, 600, 500)),
            (True, _page_output(2000, 1100, 200)),
        ]
    )
    setrun(monkeypatch, seq)
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 100, 1200)

    assert ok and total == 2000
    assert [t["id"] for t in tracks] == [f"ID{i}" for i in range(100, 1300)]
    assert len(seq.calls) == 3
    assert "set maxTracks to 600" in seq.calls[0]
    assert "set startPos to 600 + 1" in seq.calls[1] and "set maxTracks to 1100" in seq.calls[1]
    assert "set startPos to 1100 + 1" in seq.calls[2] and "set maxTracks to 1300" in seq.calls[2]


def test_get_playlist_tracks_page_long_range_stops_at_the_end_of_the_playlist(monkeypatch):
    seq = Seq([(True, _page_output(700, 0, 500)), (True, _page_output(700, 500, 200))])
    setrun(monkeypatch, seq)
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 0, 5000)
    assert ok and len(tracks) == 700 and total == 700
    assert len(seq.calls) == 2, "must not keep asking past the last track"


def test_get_playlist_tracks_page_all_tracks_reads_to_the_end(monkeypatch):
    """ALL_TRACKS reads from the offset to the end, a page at a time, and the total
    is the playlist's, even when a page comes back short."""
    seq = Seq(
        [
            (True, "total:1000\n" + _track_lines(0, 499)),  # one unreadable track
            (True, _page_output(1000, 500, 500)),
        ]
    )
    setrun(monkeypatch, seq)
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 0, asc.ALL_TRACKS)

    assert ok and total == 1000 and len(tracks) == 999
    assert len(seq.calls) == 2


def test_get_playlist_tracks_page_long_range_fails_if_the_playlist_changes(monkeypatch):
    """limit=0 reads a long range as several calls. If the playlist's size differs
    between them, tracks were added or removed and the pages no longer line up, so
    the read fails instead of splicing two states of the playlist."""
    seq = Seq([(True, _page_output(2000, 0, 500)), (True, _page_output(2001, 500, 500))])
    setrun(monkeypatch, seq)
    ok, message, total = asc.get_playlist_tracks_page("PL", 0, asc.ALL_TRACKS)

    assert ok is False and "changed while it was being read" in message
    assert total == 0


def test_get_playlist_tracks_page_short_range_is_one_call(monkeypatch):
    seq = Seq([(True, _page_output(2000, 0, 500))])
    setrun(monkeypatch, seq)
    ok, tracks, total = asc.get_playlist_tracks_page("PL", 0, 500)
    assert ok and len(tracks) == 500 and len(seq.calls) == 1


def test_get_playlist_tracks_page_long_range_reports_a_failing_chunk(monkeypatch):
    timeout = "AppleScript timed out after 30 seconds"
    seq = Seq([(True, _page_output(2000, 0, 500)), (False, timeout)])
    setrun(monkeypatch, seq)
    assert asc.get_playlist_tracks_page("PL", 0, 1200) == (False, timeout, 0)


def _even(track):
    return int(track["id"][2:]) % 2 == 0


def test_get_playlist_tracks_matching_stops_once_the_limit_is_met(monkeypatch):
    """It stops reading pages as soon as it has `limit` matches, and says the
    total is unknown (None) because the rest of the playlist was not read."""
    seq = Seq([(True, _page_output(2000, 0, 500))])
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching("PL", _even, 0, 10)

    assert ok and [t["id"] for t in matches] == [f"ID{i}" for i in range(0, 20, 2)]
    assert total is None
    assert len(seq.calls) == 1, "must not read the other 1500 tracks"


def test_get_playlist_tracks_matching_keeps_paging_until_the_limit(monkeypatch):
    """Matches sit past the first page: filter each page, keep accumulating."""
    seq = Seq(
        [
            (True, _page_output(1000, 0, 500)),
            (True, _page_output(1000, 500, 500)),
        ]
    )
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching(
        "PL", lambda t: int(t["id"][2:]) >= 990, 0, 5
    )

    assert ok and [t["id"] for t in matches] == [f"ID{i}" for i in range(990, 995)]
    assert total is None  # five were asked for; five more match
    assert len(seq.calls) == 2


def test_get_playlist_tracks_matching_scanning_to_the_end_knows_the_total(monkeypatch):
    seq = Seq([(True, _page_output(600, 0, 500)), (True, _page_output(600, 500, 100))])
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching("PL", _even, 0, 0)

    assert ok and len(matches) == 300
    assert total == 300


def test_get_playlist_tracks_matching_exact_fit_at_the_end_is_complete(monkeypatch):
    """Exactly `limit` matches and nothing after them: the total is known."""
    seq = Seq([(True, _page_output(10, 0, 10))])
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching("PL", _even, 0, 5)
    assert ok and len(matches) == 5 and total == 5


def test_get_playlist_tracks_matching_offset_skips_matches_not_tracks(monkeypatch):
    seq = Seq([(True, _page_output(20, 0, 20))])
    setrun(monkeypatch, seq)
    ok, matches, total = asc.get_playlist_tracks_matching("PL", _even, 3, 2)

    assert ok and [t["id"] for t in matches] == ["ID6", "ID8"]
    assert total is None  # ID10 and later still match


def test_get_playlist_tracks_matching_reports_a_failing_page(monkeypatch):
    timeout = "AppleScript timed out after 30 seconds"
    setrun(monkeypatch, const(False, timeout))
    assert asc.get_playlist_tracks_matching("PL", _even, 0, 0) == (False, timeout, None)


def test_get_playlist_tracks_matching_fails_if_the_playlist_changes(monkeypatch):
    """A filtered scan reads page after page. If the playlist shrinks between them,
    the scan would end early and report a short total as complete."""
    seq = Seq([(True, _page_output(1500, 0, 500)), (True, _page_output(900, 500, 400))])
    setrun(monkeypatch, seq)
    ok, message, total = asc.get_playlist_tracks_matching("PL", _even, 0, 0)

    assert ok is False and "changed while it was being read" in message
    assert total is None


def test_copy_playlist_tracks_duplicates_in_chunks(monkeypatch):
    """Copying hands Music.app the source's own tracks a range at a time, so a
    1200-track copy is three calls, not 1200 name lookups."""
    seq = setrun(monkeypatch, Seq([(True, "1200,500"), (True, "1200,1000"), (True, "1200,1200")]))

    assert asc.copy_playlist_tracks("SRC9", "ABC123") == (True, (1200, 1200, []))
    assert len(seq.calls) == 3
    scripts = [code_only(s) for s in seq.calls]
    # Both ends by persistent ID: the source by name could be the new copy itself
    # when it has the same name (Sourcery, PR #81).
    assert all('first playlist whose persistent ID is "SRC9"' in s for s in scripts)
    assert all('first user playlist whose persistent ID is "ABC123"' in s for s in scripts)
    assert [("set startPos to %d" % n) in s for n, s in zip((1, 501, 1001), scripts)] == [True] * 3
    for s in scripts:
        # Each call copies from where it is to the end of its own 500-track range.
        assert "set endPos to startPos + 499" in s
        assert "if endPos > trackCount then set endPos to trackCount" in s
        assert "duplicate (tracks pos thru endPos of targetPlaylist) to destPlaylist" in s
        assert "set pos to endPos + 1" in s


def test_copy_playlist_tracks_names_refused_tracks(monkeypatch):
    """A track Music.app refuses is counted and named, not hidden."""
    setrun(monkeypatch, Seq([(True, "600,499\nBlue"), (True, "600,598\nGreen")]))

    assert asc.copy_playlist_tracks("PL", "ABC") == (True, (598, 600, ["Blue", "Green"]))


def test_copy_playlist_tracks_resumes_after_a_refused_track(monkeypatch):
    """A range copy stops at the first refused track with the ones before it
    already copied. Copying the range again would duplicate them (live: a
    12,466-track copy came out with 14,685)."""
    recorder = setrun(monkeypatch, Recorder(True, "1,1"))
    asc.copy_playlist_tracks("PL", "ABC")
    script = code_only(recorder.calls[0])

    # Where the copy stopped comes from the last track that landed, found in the
    # source by persistent ID. The count of tracks that landed alone is wrong when
    # Music.app also dropped a track silently in the same range (cubic, PR #81).
    assert "persistent ID of track countNow of destPlaylist" in script
    assert "persistent ID of tracks pos thru endPos of targetPlaylist" in script
    assert "set pos to pos + ((count of tracks of destPlaylist) - countBefore)" not in script
    # The error path always moves past the refused track, so it can't loop on it.
    error_path = script[script.index("on error") :]
    assert "set pos to pos + stopAt" in error_path
    assert error_path.index("set pos to pos + 1") > error_path.index("set pos to pos + stopAt")
    # A track whose name can't be read is still listed, by position.
    assert '"track " & pos' in script


def test_copy_playlist_tracks_fails_if_the_source_changes(monkeypatch):
    setrun(monkeypatch, Seq([(True, "1200,500"), (True, "900,900")]))

    assert asc.copy_playlist_tracks("PL", "ABC") == (False, asc._PLAYLIST_CHANGED)


def test_copy_playlist_tracks_passes_errors_through(monkeypatch):
    setrun(monkeypatch, Seq([(True, "ERROR:Playlist not found: PL")]))
    assert asc.copy_playlist_tracks("PL", "ABC") == (False, "Playlist not found: PL")

    timeout = "AppleScript timed out after 30 seconds"
    setrun(monkeypatch, Seq([(False, timeout)]))
    assert asc.copy_playlist_tracks("PL", "ABC") == (False, timeout)


def test_get_playlist_persistent_id(monkeypatch):
    rec = setrun(monkeypatch, Recorder(True, "ABCDEF0123"))
    assert asc.get_playlist_persistent_id('Mix "1"') == (True, "ABCDEF0123")
    assert "return persistent ID of targetPlaylist" in rec.calls[0]

    setrun(monkeypatch, const(True, "ERROR:Playlist not found: Mix"))
    assert asc.get_playlist_persistent_id("Mix") == (False, "Playlist not found: Mix")


def test_create_playlist(monkeypatch):
    r = setrun(monkeypatch, Recorder(True, "PID"))
    assert asc.create_playlist("X") == (True, "PID")
    assert "description" not in r.calls[-1]
    asc.create_playlist("X", "desc")
    assert "description" in r.calls[-1]


def test_resolve_folder_path_applescript():
    assert "Empty folder path" in asc._resolve_folder_path_applescript("  /  ")
    assert "Folder not found" in asc._resolve_folder_path_applescript("Solo")
    multi = asc._resolve_folder_path_applescript("A/B/C")
    assert "Subfolder not found: B" in multi and "Subfolder not found: C" in multi


def test_get_folder_tree(monkeypatch):
    setrun(monkeypatch, const(True, "F\tf1\t\tFolder\x1eP\tp1\tf1\tChild"))
    assert asc.get_folder_tree() == (True, "[Folder]\n  Child")


def test_create_folder_path(monkeypatch):
    assert asc.create_folder_path("  ") == (False, "Empty folder path")
    r = setrun(monkeypatch, Recorder(True, "LEAF"))
    assert asc.create_folder_path("A") == (True, "LEAF")
    asc.create_folder_path("A/B")
    assert "make new folder playlist at parentFolder" in r.calls[-1]
    refusal = "2 folders named A match; refusing to pick one. Rename one."
    setrun(monkeypatch, const(True, f"ERROR:{refusal}"))
    assert asc.create_folder_path("A/B") == (False, refusal)


def test_create_folder(monkeypatch):
    setrun(monkeypatch, const(True, "FID"))
    assert asc.create_folder("F") == (True, "FID")


def test_move_to_folder(monkeypatch):
    setrun(monkeypatch, const(True, "Moved"))
    assert asc.move_to_folder("PL", "Dest") == (True, "Moved")
    setrun(monkeypatch, const(True, "ERROR:Folder not found: Dest"))
    assert asc.move_to_folder("PL", "Dest") == (False, "Folder not found: Dest")


def test_move_to_root(monkeypatch):
    setrun(monkeypatch, const(True, "Moved 'X' to top level (playlist recreated)"))
    ok, msg = asc.move_to_root("X")
    assert ok and "top level" in msg
    setrun(monkeypatch, const(True, "ERROR:Playlist is already at top level"))
    assert asc.move_to_root("X") == (False, "Playlist is already at top level")


def test_get_playlist_path(monkeypatch):
    setrun(monkeypatch, const(True, "A/B/PL"))
    assert asc.get_playlist_path("PL") == (True, "A/B/PL")
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.get_playlist_path("PL") == (False, "Playlist not found")


def test_delete_folder_and_playlist_and_rename(monkeypatch):
    setrun(monkeypatch, const(True, "Deleted folder: F"))
    assert asc.delete_folder("F") == (True, "Deleted folder: F")
    setrun(monkeypatch, const(True, "ERROR:Folder not found: F"))
    assert asc.delete_folder("F") == (False, "Folder not found: F")

    setrun(monkeypatch, const(True, "Deleted playlist: P"))
    assert asc.delete_playlist("P") == (True, "Deleted playlist: P")
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.delete_playlist("P") == (False, "Playlist not found")

    setrun(monkeypatch, const(True, "Renamed: A -> B"))
    assert asc.rename_playlist("A", "B")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.rename_playlist("A", "B") == (False, "Playlist not found")


def test_track_exists_in_playlist(monkeypatch):
    setrun(monkeypatch, const(False, "boom"))
    assert asc.track_exists_in_playlist("PL", "T") == (False, "boom")
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.track_exists_in_playlist("PL", "T") == (False, "Playlist not found")
    setrun(monkeypatch, const(True, "FOUND:T - A"))
    assert asc.track_exists_in_playlist("PL", "T", artist="A") == (True, "T - A")
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    assert asc.track_exists_in_playlist("PL", "T") == (True, False)


def test_add_track_to_playlist(monkeypatch):
    # with artist -> fallback query branch + album
    r = setrun(monkeypatch, Recorder(True, "Added"))
    assert asc.add_track_to_playlist("PL", "T", artist="A", album="Al") == (True, "Added")
    assert "artist contains" in r.calls[-1]  # fallback path present
    # without artist -> simple branch
    r = setrun(monkeypatch, Recorder(True, "Added"))
    asc.add_track_to_playlist("PL", "T")
    assert "artist contains" not in r.calls[-1]
    # ERROR
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.add_track_to_playlist("PL", "T") == (False, "Track not found: T")


def test_find_tracks_reads_a_recorded_reply(monkeypatch):
    reply = (
        "CB42D7AAF48B3099\x1fSong\x1fVM Artist\x1fAlbum\x1f1\x1f1\x1f5067\x1e"
        "CF81C5B7CB016E1A\x1fSong (Live)\x1fVM Artist\x1fAlbum\x1f1\x1f1\x1f9064"
    )
    setrun(monkeypatch, const(True, reply))
    ok, rows = asc.find_tracks("Song", "VM Artist", "PL")
    assert ok
    assert [(r["id"], r["name"], r["milliseconds"]) for r in rows] == [
        ("CB42D7AAF48B3099", "Song", 5067),
        ("CF81C5B7CB016E1A", "Song (Live)", 9064),
    ]
    setrun(monkeypatch, const(True, ""))
    assert asc.find_tracks("Song") == (True, [])
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.find_tracks("Song", playlist_name="PL") == (False, "Playlist not found")


def test_add_track_by_id_never_falls_back_to_the_name(monkeypatch):
    r = setrun(monkeypatch, Recorder(True, "Added"))
    asc.add_track_to_playlist("PL", "Song", artist="A", track_id="CB42D7AAF48B3099")
    assert 'persistent ID is "CB42D7AAF48B3099"' in r.calls[-1]
    assert "name contains \"Song\"" not in r.calls[-1]


def test_remove_track_from_playlist(monkeypatch):
    assert asc.remove_track_from_playlist("PL") == (False, "Must provide track_name or track_id")
    setrun(monkeypatch, const(True, "Removed T by A from PL"))
    assert asc.remove_track_from_playlist("PL", "T")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Track not found in playlist"))
    assert asc.remove_track_from_playlist("PL", track_id="X") == (
        False,
        "Track not found in playlist",
    )


def test_remove_from_library(monkeypatch):
    assert asc.remove_from_library() == (False, "Must provide track_name or track_id")
    setrun(monkeypatch, const(True, "Removed from library: T by A"))
    assert asc.remove_from_library("T")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Track not found in library"))
    assert asc.remove_from_library(track_id="X") == (False, "Track not found in library")


def test_search_playlist(monkeypatch):
    setrun(monkeypatch, const(False, "boom"))
    assert asc.search_playlist("PL", "q") == (False, "boom")
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.search_playlist("PL", "q") == (False, "Playlist not found")
    setrun(monkeypatch, const(True, "N|||Ar|||Al|||PID|||true\n\nN2|||Ar2|||Al2|||PID2"))
    ok, tracks = asc.search_playlist("PL", "q")
    assert ok and tracks[0]["explicit"] == "Yes" and tracks[1]["explicit"] == "Unknown"


def test_download_tracks(monkeypatch):
    assert asc.download_tracks("1", "PL")[0] is False  # both
    assert asc.download_tracks()[0] is False  # neither
    setrun(monkeypatch, const(True, "Downloading playlist: PL"))
    assert asc.download_tracks(playlist_name="PL")[0] is True
    assert asc.download_tracks(track_ids=" , ")[0] is False  # no valid ids
    r = setrun(monkeypatch, Recorder(True, "Downloading 2 track(s)"))
    assert asc.download_tracks(track_ids="a,b")[0] is True
    assert "download (first track" in r.calls[-1]
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.download_tracks(playlist_name="PL") == (False, "Playlist not found")


def test_play_playlist(monkeypatch):
    r = setrun(monkeypatch, Recorder(True, "Now playing: PL"))
    asc.play_playlist("PL", shuffle=True)
    assert "shuffle enabled to true" in r.calls[-1]
    asc.play_playlist("PL")
    assert "shuffle enabled to false" in r.calls[-1]
    setrun(monkeypatch, const(True, "ERROR:Playlist not found"))
    assert asc.play_playlist("PL") == (False, "Playlist not found")


def test_find_library_track(monkeypatch):
    assert asc.find_library_track("  ") == (False, "")
    setrun(monkeypatch, const(True, "Name|||Artist"))
    assert asc.find_library_track("Name", artist="Artist") == (True, "Name|||Artist")
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    assert asc.find_library_track("Name") == (False, "")


def test_play_track(monkeypatch):
    setrun(monkeypatch, const(True, "Now playing: T by A"))
    assert asc.play_track("T")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.play_track("T") == (False, "Track not found: T")


# ===========================================================================
# open_catalog_song (subprocess-backed)
# ===========================================================================
def test_open_catalog_song(monkeypatch):
    assert asc.open_catalog_song("")[0] is False
    assert asc.open_catalog_song(123)[0] is False  # not a str
    assert asc.open_catalog_song("https://example.com")[0] is False  # non-apple https
    assert asc.open_catalog_song("ftp://x")[0] is False  # bare/other

    # music:// success on first try
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: proc(0))
    assert asc.open_catalog_song("music://music.apple.com/x") == (True, "Opened in Music")

    # https apple, music:// fails -> https fallback succeeds
    calls = {"n": 0}

    def _run(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asc.subprocess.CalledProcessError(1, a[0])
        return proc(0)

    monkeypatch.setattr(asc.subprocess, "run", _run)
    assert asc.open_catalog_song("https://music.apple.com/x") == (True, "Opened via browser")

    # both fail
    def _fail(*a, **k):
        raise asc.subprocess.CalledProcessError(1, a[0])

    monkeypatch.setattr(asc.subprocess, "run", _fail)
    ok, msg = asc.open_catalog_song("https://music.apple.com/x")
    assert ok is False and "Failed to open" in msg


# ===========================================================================
# Search-field resolution + UI accessibility / lock
# ===========================================================================
def test_get_search_field(monkeypatch):
    # cache hit
    monkeypatch.setattr(asc, "_search_field_cache", "CACHED")
    assert asc._get_search_field() == "CACHED"

    # probe grouped
    monkeypatch.setattr(asc, "_search_field_cache", None)
    setrun(monkeypatch, const(True, "grouped"))
    assert asc._get_search_field() == asc._SEARCH_FIELD_TOOLBAR

    # probe flat
    monkeypatch.setattr(asc, "_search_field_cache", None)
    setrun(monkeypatch, const(True, "flat"))
    assert asc._get_search_field() == asc._SEARCH_FIELD_TOOLBAR_FLAT

    # none -> cmd+f -> grouped
    monkeypatch.setattr(asc, "_search_field_cache", None)
    setrun(monkeypatch, Seq([(True, "none"), (True, ""), (True, "grouped")]))
    assert asc._get_search_field() == asc._SEARCH_FIELD_TOOLBAR

    # probe not ok (returns None) twice -> sidebar fallback, no caching
    monkeypatch.setattr(asc, "_search_field_cache", None)
    setrun(monkeypatch, Seq([(False, "x"), (True, ""), (False, "y")]))
    assert asc._get_search_field() == asc._SEARCH_FIELD_SIDEBAR
    assert asc._search_field_cache is None


def test_classify_as_error():
    assert "Automation permission" in asc._classify_as_error("err -1743 here")
    assert "UI element not found" in asc._classify_as_error("err -1728 here")
    assert "Unexpected UI automation error" in asc._classify_as_error("weird thing")


def test_is_screen_locked(monkeypatch):
    # Quartz import fails -> None
    monkeypatch.setitem(sys.modules, "Quartz", None)
    assert asc.is_screen_locked() is None

    def fake_quartz(d):
        return types.SimpleNamespace(CGSessionCopyCurrentDictionary=lambda: d)

    # No dict -> True
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz(None))
    assert asc.is_screen_locked() is True
    # Locked flag -> True
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz({"CGSSessionScreenIsLocked": 1}))
    assert asc.is_screen_locked() is True
    # Not on console -> True
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz({"kCGSSessionOnConsoleKey": 0}))
    assert asc.is_screen_locked() is True
    # Unlocked + on console -> False
    monkeypatch.setitem(sys.modules, "Quartz", fake_quartz({"kCGSSessionOnConsoleKey": 1}))
    assert asc.is_screen_locked() is False


def test_check_ui_accessible(monkeypatch):
    # locked
    monkeypatch.setattr(asc, "is_screen_locked", lambda: True)
    ok, reason = asc.check_ui_accessible()
    assert ok is False and "locked" in reason.lower()

    monkeypatch.setattr(asc, "is_screen_locked", lambda: False)
    # run_applescript not ok -> classified
    setrun(monkeypatch, const(False, "err -1743"))
    ok, reason = asc.check_ui_accessible()
    assert ok is False and "Automation" in reason

    # windows > 0 -> accessible
    setrun(monkeypatch, const(True, "2"))
    assert asc.check_ui_accessible() == (True, "")

    # zero windows, loginwindow has windows -> locked message
    setrun(monkeypatch, Seq([(True, "0"), (True, "true")]))
    ok, reason = asc.check_ui_accessible()
    assert ok is False and "screen is locked" in reason.lower()

    # zero windows, loginwindow false -> generic no windows
    setrun(monkeypatch, Seq([(True, "0"), (True, "false")]))
    ok, reason = asc.check_ui_accessible()
    assert ok is False and "no visible windows" in reason


def test_check_playing(monkeypatch):
    setrun(monkeypatch, const(True, "playing"))
    assert asc._check_playing() is True
    setrun(monkeypatch, const(True, "paused"))
    assert asc._check_playing() is False


# ===========================================================================
# CoreGraphics / JXA helpers (subprocess-backed)
# ===========================================================================
def test_jxa_helpers_success(monkeypatch):
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: proc(0))
    assert asc._jxa_mouse_move(1, 2) is True
    assert asc._jxa_mouse_click(1, 2) is True
    assert asc._jxa_mouse_double_click(1, 2) is True
    assert asc._jxa_scroll_down(1, 2) is True
    # _hover_with_nudge delegates to _jxa_mouse_move
    assert asc._hover_with_nudge(3, 4) is True


def test_jxa_helpers_failure(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(asc.subprocess, "run", _boom)
    assert asc._jxa_mouse_move(1, 2) is False
    assert asc._jxa_mouse_click(1, 2) is False
    assert asc._jxa_mouse_double_click(1, 2) is False
    assert asc._jxa_scroll_down(1, 2) is False


def test_ensure_music_frontmost(monkeypatch):
    # open raises (caught), process check returns true -> break, then run_applescript
    calls = {"n": 0}

    def _run(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asc.subprocess.TimeoutExpired(cmd="open", timeout=5)
        return proc(0, "true")

    monkeypatch.setattr(asc.subprocess, "run", _run)
    setrun(monkeypatch, const(True, ""))
    asc._ensure_music_frontmost()  # should not raise

    # process check always raises OSError -> loop exhausts, still completes
    def _run2(*a, **k):
        raise OSError("no")

    monkeypatch.setattr(asc.subprocess, "run", _run2)
    setrun(monkeypatch, const(True, ""))
    asc._ensure_music_frontmost()


# ===========================================================================
# Click-to-play orchestration
# ===========================================================================
def _play_router(find="100,200", press="PRESSED", states=None):
    """Route the three scripts _click_play_or_shuffle issues.

    `states` is the sequence of playback fingerprints returned, letting a test
    say "nothing changed" (activation no-oped) or "it started".
    """
    seq = list(states or [])

    def run(script, *_a):
        if "position of b" in script:
            return (True, find)
        if "click b" in script:
            return (True, press)
        if "player state as text" in script:
            return (True, seq.pop(0) if seq else "paused|none")
        return (True, "")

    return run


def test_click_play_or_shuffle_reports_missing_button(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    setrun(monkeypatch, _play_router(find="NOT_FOUND"))
    ok, msg = asc._click_play_or_shuffle()
    assert ok is False and "Could not find Play" in msg


def test_click_play_or_shuffle_uses_axpress_when_it_works(monkeypatch):
    """Music 26 activates via AXPress; the mouse event must not be needed."""
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_activation_hint", None, raising=False)
    clicked = []
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: clicked.append((x, y)) or True)
    setrun(monkeypatch, _play_router(states=["paused|A", "playing|B"]))

    ok, msg = asc._click_play_or_shuffle()
    assert ok and "AXPress" in msg
    assert clicked == [], "AXPress worked; no synthetic click should be posted"


def test_click_play_or_shuffle_falls_back_to_the_mouse_event(monkeypatch):
    """Music 1.5 no-ops AXPress, so an unchanged fingerprint must fall through."""
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_activation_hint", None, raising=False)
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: True)
    # before, after-AXPress (unchanged), after-click (changed)
    setrun(monkeypatch, _play_router(states=["paused|A", "paused|A", "playing|B"]))

    ok, msg = asc._click_play_or_shuffle()
    assert ok and "click" in msg


def test_click_play_or_shuffle_will_not_claim_success_for_music_already_playing(monkeypatch):
    """The fail-open this replaced: `_check_playing()` alone is true when Music
    was already playing something else, so a strategy that did nothing at all
    looked like it worked."""
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_activation_hint", None, raising=False)
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: True)
    # Already playing track A, and nothing changes: no strategy did anything.
    setrun(monkeypatch, _play_router(states=["playing|A"] * 4))

    ok, msg = asc._click_play_or_shuffle()
    assert ok is False, "unchanged playback is not evidence of activation"
    assert "AXPress" in msg and "click" in msg, "should say what it tried"


def test_click_play_or_shuffle_remembers_what_worked(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_activation_hint", None, raising=False)
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: True)
    setrun(monkeypatch, _play_router(states=["paused|A", "paused|A", "playing|B"]))
    asc._click_play_or_shuffle()
    assert asc._activation_hint == "click"

    # Next call tries the remembered winner first: one activation, one check.
    setrun(monkeypatch, _play_router(states=["paused|B", "playing|C"]))
    ok, msg = asc._click_play_or_shuffle()
    assert ok and "click" in msg


def test_find_highlighted_track_position(monkeypatch):
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    assert asc._find_highlighted_track_position() is None
    setrun(monkeypatch, const(True, "1,2"))  # < 3 parts
    assert asc._find_highlighted_track_position() is None
    setrun(monkeypatch, const(True, "x,y,Name"))  # ValueError
    assert asc._find_highlighted_track_position() is None
    setrun(monkeypatch, const(True, "10.0,20.0,My Track"))
    assert asc._find_highlighted_track_position() == (10.0, 20.0, "My Track")


def test_get_window_bottom(monkeypatch):
    setrun(monkeypatch, const(True, "500.0"))
    assert asc._get_window_bottom() == 500.0
    setrun(monkeypatch, const(True, "nope"))
    assert asc._get_window_bottom() is None
    setrun(monkeypatch, const(False, ""))
    assert asc._get_window_bottom() is None


def test_play_by_track_name(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    assert asc._play_by_track_name("  ") == (False, "No track name to match")

    setrun(monkeypatch, const(True, "NOT_FOUND"))
    assert asc._play_by_track_name("T")[0] is False

    setrun(monkeypatch, const(True, "bad,pos,extra"))
    ok, msg = asc._play_by_track_name("T")
    assert ok is False and "Invalid track row position" in msg

    setrun(monkeypatch, const(True, "10.0,20.0"))
    monkeypatch.setattr(asc, "_jxa_mouse_double_click", lambda x, y: False)
    assert asc._play_by_track_name("T")[0] is False

    monkeypatch.setattr(asc, "_jxa_mouse_double_click", lambda x, y: True)
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    assert asc._play_by_track_name("T") == (True, "Playing: T")
    monkeypatch.setattr(asc, "_check_playing", lambda: False)
    assert asc._play_by_track_name("T")[0] is False


def test_play_specific_track(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)

    # primary name-match succeeds
    monkeypatch.setattr(asc, "_play_by_track_name", lambda n: (True, "Playing: " + n))
    assert asc._play_specific_track("T") == (True, "Playing: T")

    # primary fails -> fallback; highlighted not found
    monkeypatch.setattr(asc, "_play_by_track_name", lambda n: (False, "no"))
    monkeypatch.setattr(asc, "_find_highlighted_track_position", lambda: None)
    assert asc._play_specific_track("T")[0] is False

    # fallback with scroll branch, lost after scroll
    seq_pos = Seq([])
    positions = [(10.0, 600.0, "T"), None]

    def _find():
        return positions.pop(0)

    monkeypatch.setattr(asc, "_find_highlighted_track_position", _find)
    monkeypatch.setattr(asc, "_get_window_bottom", lambda: 500.0)  # cy>bottom-30 triggers scroll
    monkeypatch.setattr(asc, "_jxa_scroll_down", lambda *a, **k: True)
    assert asc._play_specific_track("T") == (False, "Lost track row after scrolling")

    # full fallback success: no scroll needed, hover ok, checkbox click playing
    monkeypatch.setattr(asc, "_find_highlighted_track_position", lambda: (10.0, 100.0, "T"))
    monkeypatch.setattr(asc, "_get_window_bottom", lambda: 500.0)
    monkeypatch.setattr(asc, "_hover_with_nudge", lambda x, y: True)
    setrun(monkeypatch, const(True, "T"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    ok, msg = asc._play_specific_track("T")
    assert ok is True and msg == "Playing: T"

    # hover fails
    monkeypatch.setattr(asc, "_hover_with_nudge", lambda x, y: False)
    assert asc._play_specific_track("T") == (False, "Failed to move mouse for hover")

    # hover ok, checkbox NOT_FOUND -> failure tail
    monkeypatch.setattr(asc, "_hover_with_nudge", lambda x, y: True)
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    assert asc._play_specific_track("T")[0] is False


def test_play_specific_track_scroll_success(monkeypatch):
    """Off-screen row: scroll, re-find a valid position, hover+click, play."""
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_play_by_track_name", lambda n: (False, "no"))
    finds = [(10.0, 600.0, "T"), (10.0, 120.0, "T2")]
    monkeypatch.setattr(asc, "_find_highlighted_track_position", lambda: finds.pop(0))
    monkeypatch.setattr(asc, "_get_window_bottom", lambda: 500.0)  # 600 > 470 -> scroll
    monkeypatch.setattr(asc, "_jxa_scroll_down", lambda *a, **k: True)
    monkeypatch.setattr(asc, "_hover_with_nudge", lambda x, y: True)
    setrun(monkeypatch, const(True, "T2"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    ok, msg = asc._play_specific_track("T")
    assert ok is True and msg == "Playing: T2"


def test_open_catalog_and_play(monkeypatch):
    # /song/ without ?i= rejected
    ok, msg = asc.open_catalog_and_play("https://music.apple.com/song/x")
    assert ok is False and "not supported" in msg

    # open fails
    monkeypatch.setattr(asc, "open_catalog_song", lambda url: (False, "openfail"))
    assert asc.open_catalog_and_play("https://music.apple.com/album/x") == (False, "openfail")

    monkeypatch.setattr(asc, "open_catalog_song", lambda url: (True, "opened"))
    monkeypatch.setattr(asc.time, "time", lambda: 0.0)

    # auto-started: nothing playing before, playing once the page opened
    monkeypatch.setattr(asc, "_check_playing", Seq([False], default=True))
    ok, msg = asc.open_catalog_and_play("https://music.apple.com/album/x")
    assert ok is True and "auto-started" in msg

    # track param play success
    monkeypatch.setattr(asc, "_check_playing", lambda: False)
    monkeypatch.setattr(asc, "_play_specific_track", lambda n: (True, "trackplay"))
    ok, msg = asc.open_catalog_and_play("https://music.apple.com/album/x?i=1", track_name="T")
    assert ok and msg == "trackplay"

    # non-track click success
    monkeypatch.setattr(asc, "_click_play_or_shuffle", lambda s: (True, "clicked"))
    ok, msg = asc.open_catalog_and_play("https://music.apple.com/album/x")
    assert ok and msg == "clicked"

    # timeout failure paths: run the retry/wait body once, then exit past deadline
    monkeypatch.setattr(asc, "_check_playing", lambda: False)
    monkeypatch.setattr(asc, "_play_specific_track", lambda n: (False, "no"))
    monkeypatch.setattr(asc, "_click_play_or_shuffle", lambda s: (False, "no"))

    monkeypatch.setattr(asc.time, "time", Seq([0.0, 0.0], default=999.0))
    ok, msg = asc.open_catalog_and_play("https://music.apple.com/album/x?i=1", track_name="T")
    assert ok is False and "Opened the track" in msg

    monkeypatch.setattr(asc.time, "time", Seq([0.0, 0.0], default=999.0))
    ok, msg = asc.open_catalog_and_play("https://music.apple.com/album/x")
    assert ok is False and "Opened it in Music" in msg


# ===========================================================================
# Library search / listing
# ===========================================================================
def test_get_library_songs(monkeypatch):
    assert asc.get_library_songs(limit=-1)[0] is False
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_library_songs() == (False, "err")
    setrun(monkeypatch, const(True, "N|||Ar|||Al|||60|||G|||2020|||P|||true\nbad"))
    ok, tracks = asc.get_library_songs(limit=5)
    assert ok and len(tracks) == 1 and tracks[0]["duration"] == "1:00"


def test_get_loved_songs(monkeypatch):
    assert asc.get_loved_songs(limit=-1)[0] is False
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_loved_songs() == (False, "err")
    setrun(monkeypatch, const(True, "N|||Ar|||Al|||60|||G|||2020|||P|||false"))
    ok, tracks = asc.get_loved_songs(limit=10)
    assert ok and tracks[0]["explicit"] == "No"


def test_get_library_songs_page(monkeypatch):
    assert asc.get_library_songs_page(0, 0) == (False, [], 0, "limit must be > 0")
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_library_songs_page(0, 10) == (False, [], 0, "err")
    setrun(monkeypatch, const(True, "total:bad\ntotal:3\nN|||Ar|||Al|||60|||G|||2020|||P|||true"))
    ok, tracks, total, err = asc.get_library_songs_page(0, 10)
    assert ok and total == 3 and len(tracks) == 1 and err == ""


def test_library_search_source():
    assert "genre contains" in asc._library_search_source("Rock", "genre")
    assert "only songs" in asc._library_search_source("q", "songs")
    assert asc._library_search_source("q", "all").endswith('"q" ')


def test_search_library_page_and_wrapper(monkeypatch):
    assert asc.search_library_page("q", limit=0) == (False, [], 0, "limit must be > 0")
    setrun(monkeypatch, const(False, "err"))
    assert asc.search_library_page("q") == (False, [], 0, "err")
    setrun(monkeypatch, const(True, "total:bad\ntotal:1\nN|||Ar|||Al|||60|||G|||2020|||P|||true"))
    ok, tracks, total, err = asc.search_library_page("q")
    assert ok and total == 1 and tracks[0]["name"] == "N"

    # wrapper success + failure
    setrun(monkeypatch, const(True, "total:0\n"))
    assert asc.search_library("q") == (True, [])
    setrun(monkeypatch, const(False, "boom"))
    assert asc.search_library("q") == (False, "boom")


# ===========================================================================
# Track metadata
# ===========================================================================
def test_love_dislike(monkeypatch):
    setrun(monkeypatch, const(True, "Loved: T"))
    assert asc.love_track("T")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.love_track("T") == (False, "Track not found: T")
    setrun(monkeypatch, const(True, "Disliked: T"))
    assert asc.dislike_track("T", artist="A")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.dislike_track("T") == (False, "Track not found: T")


def test_rating(monkeypatch):
    setrun(monkeypatch, const(True, "60"))
    assert asc.get_rating("T") == (True, 60)
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.get_rating("T") == (False, "Track not found: T")
    setrun(monkeypatch, const(True, "notanint"))
    ok, msg = asc.get_rating("T")
    assert ok is False and "Invalid rating" in msg

    setrun(monkeypatch, const(True, "Set rating to 100 for: T"))
    assert asc.set_rating("T", 250)[0] is True  # clamped
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.set_rating("T", 40) == (False, "Track not found: T")


# ===========================================================================
# AirPlay / utilities / stats
# ===========================================================================
def test_airplay(monkeypatch):
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_airplay_devices() == (False, "err")
    setrun(monkeypatch, const(True, "Living Room\n\nKitchen"))
    assert asc.get_airplay_devices() == (True, ["Living Room", "Kitchen"])

    setrun(monkeypatch, const(True, "Switched to: Living Room"))
    assert asc.set_airplay_device("Living")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Device not found: X"))
    assert asc.set_airplay_device("X") == (False, "Device not found: X")


def test_reveal_track(monkeypatch):
    setrun(monkeypatch, const(True, "Revealed: T"))
    assert asc.reveal_track("T")[0] is True
    setrun(monkeypatch, const(True, "ERROR:Track not found: T"))
    assert asc.reveal_track("T") == (False, "Track not found: T")


def test_no_script_returns_a_list_by_starting_with_a_number():
    """In AppleScript, number & text makes a list, so osascript prints stray
    commas into the fields. A returned count needs ``as text`` first."""
    with open(asc.__file__, encoding="utf-8") as f:
        source = f.read()
    counts = set(re.findall(r"set (\w+) to \(?count of", source))
    assert "trackCount" in counts
    assert [n for n in counts if re.search(rf"return {n} &", source)] == []


def test_get_library_stats(monkeypatch):
    setrun(monkeypatch, const(False, "err"))
    assert asc.get_library_stats() == (False, "err")
    setrun(monkeypatch, const(True, "100|||5|||playing|||true|||all|||50"))
    ok, stats = asc.get_library_stats()
    assert ok and stats["track_count"] == 100 and stats["shuffle"] is True
    setrun(monkeypatch, const(True, "only|||three|||parts"))
    assert asc.get_library_stats()[0] is False


# ===========================================================================
# UI catalog automation primitives
# ===========================================================================
def test_focus_search_field(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_get_search_field", lambda: "FIELD")
    assert asc._focus_search_field("  ") == (False, "Empty query")

    # success
    setrun(monkeypatch, const(True, ""))
    assert asc._focus_search_field("q") == (True, "")

    # path error -> retry (invalidate cache), then success
    seq = Seq([(False, "Can't get group 1"), (True, "")])
    setrun(monkeypatch, seq)
    assert asc._focus_search_field("q") == (True, "")
    assert len(seq.calls) == 2

    # failure not accessible
    setrun(monkeypatch, const(False, "boom"))
    monkeypatch.setattr(asc, "check_ui_accessible", lambda: (False, "locked"))
    assert asc._focus_search_field("q") == (False, "locked")

    # failure accessible -> classify
    monkeypatch.setattr(asc, "check_ui_accessible", lambda: (True, ""))
    setrun(monkeypatch, const(False, "weird -1743"))
    ok, msg = asc._focus_search_field("q")
    assert ok is False and "Automation" in msg


def test_wait_for_top_results(monkeypatch):
    # immediate results
    setrun(monkeypatch, const(True, "1|||Name|||Song · A"))
    ok, raw = asc._wait_for_top_results()
    assert ok and "Name" in raw

    # timeout with NO_RESULTS, triggers second enter, clean empty -> (True, "")
    clock = Seq([0.0, 0.0, 1.5, 1.6], default=99.0)
    monkeypatch.setattr(asc.time, "monotonic", clock)
    setrun(monkeypatch, const(True, "NO_RESULTS"))
    ok, raw = asc._wait_for_top_results(timeout=5.0)
    assert ok is True and raw == ""

    # not ok at the end -> not accessible
    clock2 = Seq([0.0, 0.0], default=99.0)
    monkeypatch.setattr(asc.time, "monotonic", clock2)
    setrun(monkeypatch, const(False, "boom"))
    monkeypatch.setattr(asc, "check_ui_accessible", lambda: (False, "locked"))
    assert asc._wait_for_top_results(timeout=1.0) == (False, "locked")

    # not ok -> accessible -> classify
    clock3 = Seq([0.0, 0.0], default=99.0)
    monkeypatch.setattr(asc.time, "monotonic", clock3)
    setrun(monkeypatch, const(False, "err -1743"))
    monkeypatch.setattr(asc, "check_ui_accessible", lambda: (True, ""))
    ok, msg = asc._wait_for_top_results(timeout=1.0)
    assert ok is False and "Automation" in msg


def test_parse_top_results():
    raw = (
        "1|||Holocene|||Song · Bon Iver\n"
        "bad line no delim\n"
        "2|||short\n"
        "3|||No results for zzz|||\n"
        "4|||Some Album|||Album\n"
    )
    results = asc._parse_top_results(raw)
    names = {r["name"] for r in results}
    assert "Holocene" in names and "No results for zzz" not in names
    holo = next(r for r in results if r["name"] == "Holocene")
    assert holo["type"] == "Song" and holo["artist"] == "Bon Iver"
    album = next(r for r in results if r["name"] == "Some Album")
    assert album["type"] == "Album" and album["artist"] == ""


def test_find_top_result_position(monkeypatch):
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    assert asc._find_top_result_position("X") is None
    setrun(monkeypatch, const(True, "10.0,20.0"))
    assert asc._find_top_result_position("X") == (10.0, 20.0)
    setrun(monkeypatch, const(True, "a,b"))
    assert asc._find_top_result_position("X") is None


def test_hover_then_click_subelement(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)

    # row not found
    monkeypatch.setattr(asc, "_find_top_result_position", lambda n: None)
    ok, msg = asc._hover_then_click_subelement("X", "set inner to checkbox 1 of e")
    assert ok is False and "Could not find" in msg

    monkeypatch.setattr(asc, "_find_top_result_position", lambda n: (10.0, 20.0))

    # hover fails
    monkeypatch.setattr(asc, "_hover_with_nudge", lambda x, y: False)
    assert asc._hover_then_click_subelement("X", "s")[1] == "Failed to hover"

    monkeypatch.setattr(asc, "_hover_with_nudge", lambda x, y: True)

    # poll never finds -> sub-element not visible (force time past deadline)
    clock = Seq([0.0, 0.0], default=99.0)
    monkeypatch.setattr(asc.time, "monotonic", clock)
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    ok, msg = asc._hover_then_click_subelement("X", "s", max_wait=1.5)
    assert ok is False and msg == "sub-element not visible after hover"

    # found, invalid pos
    monkeypatch.setattr(asc.time, "monotonic", Seq([0.0, 0.0], default=0.5))
    setrun(monkeypatch, const(True, "a,b"))
    ok, msg = asc._hover_then_click_subelement("X", "s", max_wait=10)
    assert ok is False and "Invalid sub-element position" in msg

    # found, click fails
    monkeypatch.setattr(asc.time, "monotonic", Seq([0.0, 0.0], default=0.5))
    setrun(monkeypatch, const(True, "5.0,6.0"))
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: False)
    assert asc._hover_then_click_subelement("X", "s", max_wait=10)[1] == "CoreGraphics click failed"

    # found, click ok -> success
    monkeypatch.setattr(asc.time, "monotonic", Seq([0.0, 0.0], default=0.5))
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: True)
    assert asc._hover_then_click_subelement("X", "s", max_wait=10) == (True, "")


def test_hover_then_click_rehover(monkeypatch):
    """Exercise the mid-poll re-hover branch."""
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_find_top_result_position", lambda n: (10.0, 20.0))
    hovers = {"n": 0}

    def _hover(x, y):
        hovers["n"] += 1
        return True

    monkeypatch.setattr(asc, "_hover_with_nudge", _hover)
    # monotonic: start=0; deadline=0+1.5; rehover_at=0+0.75.
    # iter1 check 0<1.5, time 0 not > 0.75; iter2 time 1.0 > 0.75 -> rehover;
    # then deadline check at 2.0 -> exit -> not found.
    monkeypatch.setattr(asc.time, "monotonic", Seq([0.0, 0.0, 0.0, 1.0, 1.0, 2.0], default=99.0))
    setrun(monkeypatch, const(True, "NOT_FOUND"))
    ok, msg = asc._hover_then_click_subelement("X", "s", max_wait=1.5)
    assert ok is False and hovers["n"] >= 2


def test_verify_track_playing(monkeypatch):
    setrun(monkeypatch, const(True, "My Song"))
    assert asc._verify_track_playing("my song") == (True, "My Song")
    # timeout, returns last seen
    clock = Seq([0.0, 0.0], default=99.0)
    monkeypatch.setattr(asc.time, "monotonic", clock)
    setrun(monkeypatch, const(True, "Other"))
    ok, last = asc._verify_track_playing("nomatch", timeout=1.0)
    assert ok is False and last == "Other"


def test_open_search_popover(monkeypatch):
    monkeypatch.setattr(asc, "_ensure_music_frontmost", lambda: None)
    monkeypatch.setattr(asc, "_get_search_field", lambda: "FIELD")
    assert asc._open_search_popover("  ") == (False, "Empty query")

    # navigate ok, popover appears
    setrun(monkeypatch, Router([("exists (first pop over)", (True, "true"))], default=(True, "")))
    assert asc._open_search_popover("q") == (True, "")

    # navigate path error -> retry then popover appears
    seq = Seq(
        [
            (True, ""),  # nav step 1
            (False, "Can't get group 1"),  # type step fails -> retry
            (True, ""),  # nav step 1 (retry)
            (True, ""),  # type step ok
            (True, "true"),  # popover exists
        ]
    )
    setrun(monkeypatch, seq)
    assert asc._open_search_popover("q") == (True, "")

    # navigate fails, not accessible
    setrun(monkeypatch, Seq([(True, ""), (False, "boom")], default=(False, "boom")))
    monkeypatch.setattr(asc, "check_ui_accessible", lambda: (False, "locked"))
    assert asc._open_search_popover("q") == (False, "locked")

    # navigate fails, accessible -> classify
    setrun(monkeypatch, Seq([(True, ""), (False, "err -1743")], default=(False, "err -1743")))
    monkeypatch.setattr(asc, "check_ui_accessible", lambda: (True, ""))
    ok, msg = asc._open_search_popover("q")
    assert ok is False and "Automation" in msg

    # navigate ok but popover never appears -> poll body runs once, then timeout
    monkeypatch.setattr(asc.time, "monotonic", Seq([0.0, 0.0], default=99.0))
    setrun(monkeypatch, Router([("exists (first pop over)", (True, "false"))], default=(True, "")))
    ok, msg = asc._open_search_popover("q")
    assert ok is False and "did not appear" in msg


def test_find_popover_song_row(monkeypatch):
    setrun(monkeypatch, const(True, "NO_POPOVER"))
    assert asc._find_popover_song_row("X") is None

    # mix of rows: exact song wins; album & wrong-artist rejected
    raw = (
        "1|||Brown Sugar (Soul Inside 808 Mix)|||Song · The Rolling Stones\n"
        "2|||Brown Sugar|||Song · The Rolling Stones\n"
        "3|||Brown Sugar (Remastered)|||Song · The Rolling Stones\n"
        "4|||Brown Sugar|||Album · The Rolling Stones\n"
        "badrow\n"
        "x|||y|||z\n"  # idx not int
    )
    setrun(monkeypatch, const(True, raw))
    idx, artist = asc._find_popover_song_row("Brown Sugar", artist="Rolling Stones")
    assert idx == 2 and "Rolling Stones" in artist

    # contains-tier match (400) when no exact
    setrun(monkeypatch, const(True, "1|||Sugar Brown Live|||Song · X\n"))
    res = asc._find_popover_song_row("Sugar Brown", artist="X")
    assert res is not None and res[0] == 1

    # no song rows -> None
    setrun(monkeypatch, const(True, "1|||Thing|||Album · X\n"))
    assert asc._find_popover_song_row("Thing") is None

    # wrong artist filter -> None
    setrun(monkeypatch, const(True, "1|||Song|||Song · Real\n"))
    assert asc._find_popover_song_row("Song", artist="Other") is None

    # song row, artist matches, but title has no name overlap -> _score else None
    setrun(monkeypatch, const(True, "1|||Totally Different|||Song · X\n"))
    assert asc._find_popover_song_row("Brown Sugar", artist="X") is None


def test_click_popover_row(monkeypatch):
    setrun(monkeypatch, const(True, "ERR"))
    assert asc._click_popover_row(1)[0] is False
    setrun(monkeypatch, const(True, "a,b"))
    ok, msg = asc._click_popover_row(1)
    assert ok is False and "Invalid row position" in msg
    setrun(monkeypatch, const(True, "5.0,6.0"))
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: False)
    assert asc._click_popover_row(1) == (False, "CoreGraphics click failed")
    monkeypatch.setattr(asc, "_jxa_mouse_click", lambda x, y: True)
    assert asc._click_popover_row(1) == (True, "")


def test_wait_for_song_page(monkeypatch):
    setrun(monkeypatch, const(True, "2"))
    path = asc._wait_for_song_page("T")
    assert path is not None and "list 2" in path
    # never found -> poll body runs once (sleep), then None on timeout
    monkeypatch.setattr(asc.time, "monotonic", Seq([0.0, 0.0], default=99.0))
    setrun(monkeypatch, const(True, "0"))
    assert asc._wait_for_song_page("T") is None


# ===========================================================================
# Public ui_* entrypoints
# ===========================================================================
def test_ui_search_catalog(monkeypatch):
    assert asc.ui_search_catalog("  ") == (False, [], "Empty query")

    # focus fails both attempts
    monkeypatch.setattr(asc, "_focus_search_field", lambda q: (False, "focuserr"))
    assert asc.ui_search_catalog("q") == (False, [], "focuserr")

    # focus ok, wait fails both
    monkeypatch.setattr(asc, "_focus_search_field", lambda q: (True, ""))
    monkeypatch.setattr(asc, "_wait_for_top_results", lambda: (False, "waiterr"))
    assert asc.ui_search_catalog("q") == (False, [], "waiterr")

    # focus ok, empty raw -> []
    monkeypatch.setattr(asc, "_wait_for_top_results", lambda: (True, ""))
    assert asc.ui_search_catalog("q") == (True, [], "")

    # focus ok, raw parsed
    monkeypatch.setattr(asc, "_wait_for_top_results", lambda: (True, "1|||N|||Song · A"))
    ok, results, err = asc.ui_search_catalog("q")
    assert ok and results[0]["name"] == "N" and err == ""


def test_ui_clear_search(monkeypatch):
    monkeypatch.setattr(asc, "_get_search_field", lambda: "FIELD")
    r = setrun(monkeypatch, Recorder(True, ""))
    assert asc.ui_clear_search() is None
    assert "key code 53" in r.calls[-1]


def test_ui_play_result(monkeypatch):
    # hover -> sub-element not visible
    monkeypatch.setattr(
        asc,
        "_hover_then_click_subelement",
        lambda n, s: (False, "sub-element not visible after hover"),
    )
    ok, msg = asc.ui_play_result("X")
    assert ok is False and "Play checkbox not visible" in msg

    # hover -> other error
    monkeypatch.setattr(asc, "_hover_then_click_subelement", lambda n, s: (False, "other"))
    assert asc.ui_play_result("X") == (False, "other")

    # hover ok, verify playing
    monkeypatch.setattr(asc, "_hover_then_click_subelement", lambda n, s: (True, ""))
    monkeypatch.setattr(asc, "_verify_track_playing", lambda n: (True, n))
    assert asc.ui_play_result("X") == (True, "Playing: X")

    # hover ok, wrong track playing
    monkeypatch.setattr(asc, "_verify_track_playing", lambda n: (False, "Other"))
    monkeypatch.setattr(asc, "_check_playing", lambda: True)
    ok, msg = asc.ui_play_result("X")
    assert ok is False and "instead of" in msg

    # hover ok, nothing playing
    monkeypatch.setattr(asc, "_check_playing", lambda: False)
    ok, msg = asc.ui_play_result("X")
    assert ok is False and "didn't start" in msg


def test_ui_play_result_by_query(monkeypatch):
    monkeypatch.setattr(asc, "ui_clear_search", lambda: None)

    # no results
    monkeypatch.setattr(asc, "ui_search_catalog", lambda q: (False, [], "why"))
    assert asc.ui_play_result_by_query("q") == (False, "why")

    # results found, song target
    monkeypatch.setattr(
        asc,
        "ui_search_catalog",
        lambda q: (True, [{"type": "Album", "name": "A"}, {"type": "Song", "name": "S"}], ""),
    )
    monkeypatch.setattr(asc, "ui_play_result", lambda name: (True, "Playing: " + name))
    assert asc.ui_play_result_by_query("q") == (True, "Playing: S")

    # results found, no song -> fallback to first
    monkeypatch.setattr(
        asc, "ui_search_catalog", lambda q: (True, [{"type": "Album", "name": "A"}], "")
    )
    assert asc.ui_play_result_by_query("q") == (True, "Playing: A")


# ===========================================================================
# library_snapshot / library_diff
# ===========================================================================
def test_library_snapshot_failures(monkeypatch):
    setrun(monkeypatch, const(False, "countfail"))
    ok, d = asc.library_snapshot()
    assert ok is False and "Failed to count" in d["error"]

    setrun(monkeypatch, const(True, "notanint"))
    ok, d = asc.library_snapshot()
    assert ok is False and "Invalid track count" in d["error"]

    # count ok, playback ok, playlist fetch fails
    setrun(
        monkeypatch,
        Router(
            [
                ("count of tracks of library playlist 1) as text", (True, "100")),
                ("set ps to player state", (True, "playing\n50\ntrue\nall\nSong\nArtist\nAlbum")),
                ("repeat with p in user playlists", (False, "plfail")),
            ]
        ),
    )
    ok, d = asc.library_snapshot()
    assert ok is False and "Failed to get playlists" in d["error"]


def test_library_snapshot_success(monkeypatch):
    playlist_data = (
        "PLAYLIST:My List|||FOLDER:\n"
        "T1|||A1|||Alb1\n"
        "PLAYLIST:Nested|||FOLDER:Summer\n"
        "T2|||A2|||Alb2\n"
        "FOLDER:Summer|||PATH:\n"
        "\n"
        "shortline\n"
    )
    setrun(
        monkeypatch,
        Router(
            [
                ("count of tracks of library playlist 1) as text", (True, "100")),
                ("set ps to player state", (True, "playing\n50\ntrue\nall\nSong\nArtist\nAlbum")),
                ("repeat with p in user playlists", (True, playlist_data)),
            ]
        ),
    )
    ok, snap = asc.library_snapshot()
    assert ok and snap["track_count"] == 100
    assert snap["playback"]["volume"] == 50 and snap["playback"]["shuffle"] is True
    assert "My List" in snap["playlists"]
    assert snap["playlists"]["My List"]["tracks"][0]["name"] == "T1"
    assert "Summer/Nested" in snap["playlists"]
    assert "Summer" in snap["folders"]


def test_library_snapshot_empty_playback(monkeypatch):
    """Playback query returns not-ok -> playback_state stays {}."""
    setrun(
        monkeypatch,
        Router(
            [
                ("count of tracks of library playlist 1) as text", (True, "5")),
                ("set ps to player state", (False, "pbfail")),
                ("repeat with p in user playlists", (True, "")),
            ]
        ),
    )
    ok, snap = asc.library_snapshot()
    assert ok and snap["playback"] == {} and snap["playlists"] == {}


def test_library_diff():
    before = {
        "track_count": 10,
        "playback": {"player_state": "stopped", "volume": 40},
        "playlists": {
            "Keep": {"tracks": [{"name": "T1", "artist": "A1"}]},
            "Gone": [{"name": "X", "artist": "Y"}],  # old list format
            "ListBoth": [{"name": "L1", "artist": "LA"}],  # list format, in both
            "Weird": None,  # neither list nor dict -> _get_tracks returns []
        },
        "folders": {"OldFolder": {}},
    }
    after = {
        "track_count": 12,
        "playback": {"player_state": "playing", "volume": 40},
        "playlists": {
            "Keep": {"tracks": [{"name": "T1", "artist": "A1"}, {"name": "T2", "artist": "A2"}]},
            "New": {"tracks": []},
            "ListBoth": [{"name": "L1", "artist": "LA"}, {"name": "L2", "artist": "LB"}],
            "Weird": None,
        },
        "folders": {"NewFolder": {}},
    }
    diff = asc.library_diff(before, after)
    assert diff["track_count_change"] == 2
    assert "player_state" in diff["playback_changes"]
    assert "New" in diff["playlists_added"] and "Gone" in diff["playlists_removed"]
    assert "Keep" in diff["playlists_changed"]
    assert "NewFolder" in diff["folders_added"] and "OldFolder" in diff["folders_removed"]
    assert diff["is_clean"] is False

    # clean case
    same = {"track_count": 1, "playback": {}, "playlists": {}, "folders": {}}
    assert asc.library_diff(same, same)["is_clean"] is True


# ===========================================================================
# GHSA-82fm-fh3q-54fj
# ===========================================================================
@pytest.mark.parametrize(
    "url",
    [
        "https://music.apple.com.attacker.tld/album/x/1?i=2",  # suffix host
        "https://music.apple.com@attacker.tld/album/x/1",  # userinfo; real host is attacker.tld
        "music://attacker.tld/anything",  # music:// used to accept anything
        "https://evil.tld/x",
        "HTTPS://MUSIC.APPLE.COM.evil.tld/x",
        "notaurl",
        # A backslash is not an authority delimiter to urlparse but IS
        # normalised to "/" by browsers, so this parses with a host that
        # passes a suffix test and then resolves to evil.tld once opened.
        "https://evil.tld\\.music.apple.com/x",
        "https://music.apple.com\\@evil.tld/x",
        # urlparse raises ValueError here; a rejection path must not crash.
        "https://[evil",
        "https://music.apple.com /x",
    ],
)
def test_open_catalog_song_rejects_non_apple_hosts(monkeypatch, url):
    """The value reaches `open`, so a prefix check is not enough: it accepts
    both a suffix host and a userinfo-prefixed host whose real authority is the
    attacker's. Titles and playlist names are attacker-influenceable text that
    reaches the model, so a URL-open primitive is an outbound channel."""
    ran = []
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: ran.append(a))

    ok, msg = asc.open_catalog_song(url)

    assert ok is False, msg
    assert ran == [], f"nothing may be handed to `open` for {url!r}"


@pytest.mark.parametrize(
    "url",
    [
        "https://music.apple.com/us/album/x/1?i=2",
        "music://music.apple.com/us/album/x/1",
        "https://beta.music.apple.com/us/album/x/1",
    ],
)
def test_open_catalog_song_still_opens_real_apple_urls(monkeypatch, url):
    calls = []
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: calls.append(a[0][1]))
    ok, _ = asc.open_catalog_song(url)
    assert ok and calls and calls[0].startswith("music://")


def test_remove_from_library_refuses_an_ambiguous_match(monkeypatch):
    """`whose name contains` plus `first track` deleted whichever track sorted
    first. Deletion is irreversible, so ambiguity must refuse."""
    setrun(monkeypatch, const(True, "ERROR:AMBIGUOUS:376:At Your Best - Aaliyah; Crazy Love - X; "))
    ok, msg = asc.remove_from_library(track_name="Love")
    assert ok is False
    assert "376" in msg and "refusing to delete" in msg
    assert "Aaliyah" in msg, "the candidates must be named"


def test_delete_playlist_refuses_an_ambiguous_match(monkeypatch):
    """`delete "Alice"` could destroy "Alice & Bob"."""
    setrun(
        monkeypatch,
        const(True, "ERROR:AMBIGUOUS_PL:3:Alice & Bob; Alice in Chains; Alice's Birthday; "),
    )
    ok, msg = asc.delete_playlist("Alice")
    assert ok is False and "refusing to delete" in msg and "Alice & Bob" in msg


def test_rename_playlist_refuses_an_ambiguous_match(monkeypatch):
    setrun(monkeypatch, const(True, "ERROR:AMBIGUOUS_PL:2:Work; Workout; "))
    ok, msg = asc.rename_playlist("Work", "New")
    assert ok is False and "refusing to rename" in msg


def test_destructive_playlist_ops_do_not_use_the_partial_match_resolver(monkeypatch):
    """The read-path resolver falls back to `name contains`, which is fine for
    reads and unacceptable for delete/rename."""
    for fn, args in ((asc.delete_playlist, ("X",)), (asc.rename_playlist, ("X", "Y"))):
        r = setrun(monkeypatch, Recorder(True, ""))
        fn(*args)
        script = code_only(r.calls[0])
        assert "ERROR:AMBIGUOUS" in script, fn.__name__
        assert "first user playlist whose name contains" not in script, fn.__name__


def test_remove_track_from_playlist_refuses_both_kinds_of_ambiguity(monkeypatch):
    """This path was ambiguous twice over: the playlist was resolved by partial
    match AND the track was `first ... whose name contains`, so it could delete
    the wrong track from the wrong playlist. The two are reported distinctly."""
    setrun(monkeypatch, const(True, "ERROR:AMBIGUOUS_PL:3:Alice & Bob; Alice in Chains; "))
    ok, msg = asc.remove_track_from_playlist("Alice", track_name="Love")
    assert ok is False and "playlists match" in msg

    setrun(monkeypatch, const(True, "ERROR:AMBIGUOUS:16:What the World Needs Now Is Love - Burt; "))
    ok, msg = asc.remove_track_from_playlist("Alice & Bob", track_name="Love")
    assert ok is False and "tracks in" in msg and "16" in msg


def test_move_to_root_refuses_an_ambiguous_match(monkeypatch):
    """move_to_root deletes the playlist and recreates it -- the persistent ID
    changes -- so a partial match here is a destructive operation wearing the
    name of a move."""
    setrun(monkeypatch, const(True, "ERROR:AMBIGUOUS_PL:3:Alice & Bob; Alice in Chains; "))
    ok, msg = asc.move_to_root("Alice")
    assert ok is False and "refusing to move" in msg


def test_every_destructive_native_path_enumerates_first(monkeypatch):
    """Guard against a new destructive path shipping with the old shape."""
    cases = [
        (asc.delete_playlist, ("X",)),
        (asc.rename_playlist, ("X", "Y")),
        (asc.move_to_root, ("X",)),
        (asc.remove_track_from_playlist, ("X",), {"track_name": "T"}),
        (asc.remove_from_library, (), {"track_name": "T"}),
    ]
    for case in cases:
        fn, args = case[0], case[1]
        kwargs = case[2] if len(case) > 2 else {}
        r = setrun(monkeypatch, Recorder(True, ""))
        fn(*args, **kwargs)
        script = code_only(r.calls[0])
        assert "AMBIGUOUS" in script, f"{fn.__name__} does not enumerate before acting"


def test_exact_disambiguation_is_one_apple_event_not_one_per_match(monkeypatch):
    """Reading `name of t` per match is a round-trip each: 8478 matches took
    ~10s and a broad term hit the 30s timeout, failing precisely in the
    high-ambiguity case the guard exists for."""
    r = setrun(monkeypatch, Recorder(True, ""))
    asc.remove_from_library(track_name="Love")
    script = code_only(r.calls[0])
    assert "repeat with t in matches" not in script, "must not iterate matches"
    assert 'whose name is "Love"' in script, "a single exact query instead"


def test_exact_disambiguation_queries_the_right_container(monkeypatch):
    """The library path must query the library and the playlist path the
    playlist; swapping them yields 'variable targetPlaylist is not defined'."""
    r = setrun(monkeypatch, Recorder(True, ""))
    asc.remove_from_library(track_name="T")
    assert "every track of library playlist 1 whose name is" in code_only(r.calls[0])

    r = setrun(monkeypatch, Recorder(True, ""))
    asc.remove_track_from_playlist("PL", track_name="T")
    assert "every track of targetPlaylist whose name is" in code_only(r.calls[0])


# -- Accessibility UI scripting needs --allow-ui when a level is set ---------


@pytest.mark.parametrize(
    "call",
    [
        lambda: asc.update_cloud_library(min_interval=0),
        lambda: asc.open_catalog_and_play("https://music.apple.com/us/album/x/1"),
        lambda: asc.ui_play_result_by_query("song artist"),
    ],
    ids=["cloud_nudge", "catalog_play", "ui_play"],
)
def test_ui_scripting_refused_without_flag(monkeypatch, call):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "web")
    ran = []
    monkeypatch.setattr(asc, "run_applescript", lambda *a, **k: ran.append(a) or (True, ""))
    ok, msg = call()
    assert ok is False and "--allow-ui" in msg and ran == []


def test_ui_search_refused_without_flag(monkeypatch):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "music")
    monkeypatch.setattr(asc, "run_applescript", lambda *a, **k: pytest.fail("ran AppleScript"))
    ok, results, why = asc.ui_search_catalog("q")
    assert (ok, results) == (False, []) and "--allow-ui" in why


def test_ui_scripting_allowed_with_flag(monkeypatch):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "music")
    monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", "1")
    assert asc._ui_denied("x") is None


def test_ui_scripting_allowed_unrestricted():
    assert asc._ui_denied("x") is None


def test_ui_clear_search_skipped_without_flag(monkeypatch):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    monkeypatch.setattr(asc, "run_applescript", lambda *a, **k: pytest.fail("ran AppleScript"))
    assert asc.ui_clear_search() is None


# -- backstop: no UI-scripting verb reaches osascript without --allow-ui -----


@pytest.mark.parametrize(
    "script",
    [
        'tell application "System Events" to tell process "Music" to click menu item 1',
        'tell application "System Events"\n    keystroke "f" using command down\nend tell',
        'tell application "System Events" to key code 53',
        'tell application "System Events" to perform action "AXPress" of button 1',
    ],
)
def test_run_applescript_refuses_ui_verbs_without_flag(monkeypatch, script):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "web")
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: pytest.fail("osascript ran"))
    ok, msg = _real_run_applescript(script)
    assert ok is False and "--allow-ui" in msg


def test_run_applescript_allows_music_scripts_at_level(monkeypatch):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "music")
    monkeypatch.setattr(
        asc.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    script = 'tell application "System Events" to get name of every process'
    assert _real_run_applescript(script) == (True, "ok")
    assert _real_run_applescript('tell application "Music" to play') == (True, "ok")


def test_run_applescript_ui_verbs_allowed_with_flag(monkeypatch):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "music")
    monkeypatch.setenv("APPLEMUSIC_ALLOW_UI", "1")
    monkeypatch.setattr(
        asc.subprocess,
        "run",
        lambda *a, **k: types.SimpleNamespace(returncode=0, stdout="ok", stderr=""),
    )
    assert _real_run_applescript('tell application "System Events" to key code 53') == (True, "ok")


@pytest.mark.parametrize(
    "fn",
    [
        lambda: asc._jxa_mouse_move(1, 1),
        lambda: asc._jxa_mouse_click(1, 1),
        lambda: asc._jxa_mouse_double_click(1, 1),
        lambda: asc._jxa_scroll_down(1, 1),
    ],
    ids=["move", "click", "double_click", "scroll"],
)
def test_jxa_mouse_refused_without_flag(monkeypatch, fn):
    monkeypatch.setenv("APPLEMUSIC_LEVEL", "api")
    monkeypatch.setattr(asc.subprocess, "run", lambda *a, **k: pytest.fail("osascript ran"))
    assert fn() is False


def test_destructive_playlist_ops_refuse_music_apps_built_in_playlists(monkeypatch):
    """Music.app's built-in "Music" playlist is a `user playlist` with a special
    kind, and it is your whole library: removing a track from it removes the
    song from the library. Name resolution can now return it (an exact
    Music.app name beats a loose web-API match), so every destructive path
    refuses a playlist with a special kind. Folders have the special kind
    `folder` and stay allowed."""
    cases = [
        (asc.delete_playlist, ("Music",), {}, "delete targetPlaylist"),
        (asc.rename_playlist, ("Music", "Y"), {}, "set name of targetPlaylist"),
        (asc.move_to_root, ("Music",), {}, "make new user playlist"),
        (asc.move_to_folder, ("Music", "F"), {}, "move targetPlaylist to targetFolder"),
        (asc.remove_track_from_playlist, ("Music",), {"track_name": "T"}, "delete targetTrack"),
    ]
    for fn, args, kwargs, act in cases:
        r = setrun(monkeypatch, Recorder(True, ""))
        fn(*args, **kwargs)
        script = code_only(r.calls[0])
        guard = "if sk is not none and sk is not folder then"
        assert guard in script, fn.__name__
        assert script.index(guard) < script.index(act), f"{fn.__name__} acts before the guard"


def test_built_in_playlist_refusal_reaches_the_caller(monkeypatch):
    setrun(monkeypatch, const(True, "ERROR:'Music' is a built-in Music.app playlist"))
    ok, msg = asc.remove_track_from_playlist("Music", track_name="T")
    assert ok is False and msg == "'Music' is a built-in Music.app playlist"


def test_get_playlists_survives_a_count_field_that_is_a_digit_but_not_a_number(monkeypatch):
    """`"²".isdigit()` is True and `int("²")` raises, so a name containing `|||`
    could shift the fields and crash the listing (CodeRabbit, PR #82)."""
    setrun(monkeypatch, const(True, "P|||ID|||true|||²|||3:00"))
    ok, pls = asc.get_playlists()
    assert ok and pls[0]["track_count"] == 0


def test_move_to_folder_refuses_an_ambiguous_match(monkeypatch):
    """It resolved by `name contains`, so moving "Rock" could move "Rock Classics"
    (cubic, PR #82)."""
    setrun(monkeypatch, const(True, "ERROR:AMBIGUOUS_PL:2:Rock Classics; Rock Mix; "))
    ok, msg = asc.move_to_folder("Rock", "F")
    assert ok is False and "refusing to move" in msg and "Rock Classics" in msg


def test_music_running_asks_pgrep_not_system_events(monkeypatch):
    monkeypatch.setattr(asc.os, "getuid", lambda: 501, raising=False)
    calls = []

    def run(cmd, **k):
        calls.append(cmd)
        return types.SimpleNamespace(returncode=0, stdout="123\n", stderr="")

    monkeypatch.setattr(asc.subprocess, "run", run)
    assert asc._music_running() is True
    assert calls == [["pgrep", "-x", "-U", "501", "Music"]]


def test_music_running_false_and_errors(monkeypatch):
    monkeypatch.setattr(asc.os, "getuid", lambda: 501, raising=False)
    monkeypatch.setattr(
        asc.subprocess, "run", lambda cmd, **k: types.SimpleNamespace(returncode=1, stdout="")
    )
    assert asc._music_running() is False

    def boom(cmd, **k):
        raise OSError("no pgrep")

    monkeypatch.setattr(asc.subprocess, "run", boom)
    assert asc._music_running() is False


def test_now_playing_if_running_skips_when_music_is_closed(monkeypatch):
    monkeypatch.setattr(asc, "_music_running", lambda: False)
    monkeypatch.setattr(asc, "run_applescript", lambda *a, **k: pytest.fail("scripted"))
    monkeypatch.setattr(asc, "get_current_track", lambda: pytest.fail("read Music"))
    assert asc.now_playing_if_running() is None


def test_no_script_asks_system_events_whether_music_runs():
    import inspect

    src = inspect.getsource(asc)
    assert "processes whose name" not in src and "name of processes" not in src


def test_copy_playlist_tracks_unclear_stop_copies_one_by_one(monkeypatch):
    """When a repeated track hides where a refused range copy stopped, the
    copy takes back what that attempt added and copies the next stretch one
    track at a time, instead of skipping the rest of the 500-track range."""
    recorder = setrun(monkeypatch, Recorder(True, "1,1"))
    asc.copy_playlist_tracks("PL", "ABC")
    script = code_only(recorder.calls[0])
    assert 'set skipped to skipped & linefeed & "tracks " & pos' not in script
    unclear = script[script.index("if stopAt is 0 then") :]
    assert "delete track k of destPlaylist" in unclear
    assert "duplicate track j of targetPlaylist to destPlaylist" in unclear
    assert unclear.index("delete track k") < unclear.index("duplicate track j")
