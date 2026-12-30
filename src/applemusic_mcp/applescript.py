"""AppleScript integration for Music.app on macOS.

This module provides direct control of the Music app via AppleScript,
enabling capabilities not available through the REST API like playback
control, deleting tracks from playlists, and deleting playlists.

Only available on macOS with the Music app installed.

Security Notes:
    - All user input (track names, playlist names, etc.) is escaped via
      _escape_for_applescript() which escapes backslashes first, then quotes,
      before embedding in AppleScript strings. This prevents injection attacks.
    - Scripts are executed via subprocess.run() with capture_output=True
      and a 30-second timeout to prevent hangs.
    - The osascript binary location is verified via shutil.which() before use.
"""

import os
import re
import subprocess
from urllib.parse import urlparse
import sys
import shutil
import time
from typing import Any, Callable, Optional

from . import macperms


def is_available() -> bool:
    """Check if AppleScript is available (macOS with osascript)."""
    return sys.platform == "darwin" and shutil.which("osascript") is not None


def _escape_for_applescript(s: str) -> str:
    """Escape a string for safe use in AppleScript.

    Backslashes must be escaped first, then quotes, to prevent
    injection attacks and handle edge cases like 'Playlist\\Test'.

    Also strips control characters (newlines, tabs, carriage returns)
    which could break out of AppleScript string literals. osascript
    accepts literal newlines inside quoted strings, so an unescaped
    newline followed by '& do shell script "..."' is a real injection
    vector — the shell command executes even if the overall expression
    errors out.
    """
    # Strip control characters that could break out of string literals
    s = s.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("\t", " ")
    return s.replace("\\", "\\\\").replace('"', '\\"')


# "Smart punctuation" the iTunes Store / typesetting interchanges with ASCII.
# Music.app stores many titles with typographic glyphs — the right single
# quote (U+2019, "That's a No No"), curly double quotes, or a one-character
# ellipsis (U+2026, "Wait…") — while users and the model type the ASCII forms
# ("That's", '"', "Wait..."). AppleScript's `contains` is glyph-exact for
# punctuation — there is no "ignoring punctuation" — so a literal
# `name contains "Wait..."` misses a title stored as "Wait…", and vice versa.
# We sidestep the character entirely by splitting on every ambiguous form.
#
# Deliberately EXCLUDED: hyphens / en- & em-dashes. Hyphens are far too common
# in ordinary titles ("Peek-A-Boo") — splitting on them would shatter the query
# into tiny fragments that false-match unrelated tracks. The apostrophe,
# double-quote, and ellipsis families above are the high-value, low-risk set.
# See issue #26.
_AMBIGUOUS_PUNCT = [
    "...",  # multi-char first so it's preferred over any single char below
    "'",
    "’",
    "‘",
    "ʼ",
    "‛",  # apostrophe family: U+0027 U+2019 U+2018 U+02BC U+201B
    '"',
    "“",
    "”",  # double-quote family: U+0022 U+201C U+201D
    "…",  # horizontal ellipsis U+2026 (ASCII equivalent is the "..." above)
]
_AMBIGUOUS_PUNCT_RE = re.compile("|".join(re.escape(p) for p in _AMBIGUOUS_PUNCT))


def _name_contains_clause(track_name: str) -> str:
    """Build a ``name contains …`` AppleScript clause robust to smart punctuation.

    For a title containing punctuation that the store may have typeset, we never
    match the punctuation glyph itself; instead we split on every ambiguous form
    and require the name to contain each non-empty surrounding fragment::

        "That's a No No" -> (name contains "That" and name contains "s a No No")
        "Wait..."        -> name contains "Wait"   # also matches stored "Wait…"

    That matches whether Music stored the ASCII form or the typographic one
    (curly apostrophe/quotes, one-char ellipsis), and is also immune to the
    glyph being normalized in transit between the client and this server.
    Titles with no ambiguous punctuation produce the simple single-``contains``
    clause unchanged.

    The fragments are ANDed together (and, at the call sites, further ANDed
    with an ``artist contains`` filter), so short fragments like ``"s"`` can't
    cause a false match on their own.
    """
    fragments = [f for f in _AMBIGUOUS_PUNCT_RE.split(track_name) if f.strip()]
    # No usable fragment (title was only punctuation/whitespace) — fall back to
    # the original so we still produce a valid, if glyph-exact, clause.
    if not fragments:
        return f'name contains "{_escape_for_applescript(track_name)}"'
    clauses = [f'name contains "{_escape_for_applescript(f)}"' for f in fragments]
    # One surviving fragment (no ambiguous punctuation, or it was only at the
    # edges) needs no parens; build from the FRAGMENT, not the original — the
    # original may still carry the stripped glyph (e.g. "Wait..." -> "Wait").
    if len(clauses) == 1:
        return clauses[0]
    return "(" + " and ".join(clauses) + ")"


# Music.app persistent IDs: 16 hex digits, as `playlist(action="list")` shows them.
_PERSISTENT_ID_RE = re.compile(r"^[0-9A-Fa-f]{16}$")


def _id_first(safe_name: str, by_name: str) -> str:
    """When the input looks like a persistent ID, find exactly that playlist
    (any kind) first; the name lookup runs only if no playlist has that ID, so
    a playlist whose name happens to be 16 hex digits is still reachable."""
    if not _PERSISTENT_ID_RE.match(safe_name):
        return by_name
    return f"""
        set targetPlaylist to missing value
        try
            set targetPlaylist to first playlist whose persistent ID is "{safe_name.upper()}"
        end try
        if targetPlaylist is missing value then
{by_name}
        end if"""


def _find_playlist_applescript(safe_name: str) -> str:
    """Generate AppleScript code to find a playlist by name.

    Tries an exact user playlist, then an exact Apple Music (subscription)
    playlist such as Replay, then a partial user playlist, then folder
    playlists (exact, then partial match).

    Args:
        safe_name: Already-escaped playlist name

    Returns:
        AppleScript code snippet that sets targetPlaylist variable
    """
    return _id_first(safe_name, _find_playlist_by_name_applescript(safe_name))


def _find_playlist_by_name_applescript(safe_name: str) -> str:
    return f"""
        try
            -- Try exact match on user playlists
            set targetPlaylist to first user playlist whose name is "{safe_name}"
        on error
          try
            -- Exact match on Apple Music playlists in the library (Replay and
            -- other subscription playlists) beats a partial match on the user's
            set targetPlaylist to first subscription playlist whose name is "{safe_name}"
          on error
            try
                -- Partial match on user playlists
                set targetPlaylist to first user playlist whose name contains "{safe_name}"
            on error
                try
                    -- Exact match on folder playlists
                    set targetPlaylist to first folder playlist whose name is "{safe_name}"
                on error
                    try
                        -- Partial match on folder playlists
                        set targetPlaylist to first folder playlist whose name contains "{safe_name}"
                    on error
                        return "ERROR:Playlist not found"
                    end try
                end try
            end try
          end try
        end try"""


def _parse_explicit(raw: str) -> str:
    """Map Music.app's explicit property to Yes / No / Unknown.

    Music.app leaves `explicit` unset on many cloud tracks, and the scripts
    emit "unknown" when reading it raises. Collapsing that to "No" is the
    dangerous direction: it turns "I could not tell" into "this is clean",
    which is the one answer a caller filtering for clean content must never
    be given without it being true. Only a literal true/false is trusted.
    """
    v = (raw or "").strip().lower()
    if v == "true":
        return "Yes"
    if v == "false":
        return "No"
    return "Unknown"


def _parse_library_track_line(line: str) -> Optional[dict]:
    """Parse one ``|||``-delimited library track line into a dict.

    Format produced by the AppleScript blocks in get_library_songs /
    get_library_songs_page / search_library:
        name|||artist|||album|||duration_seconds|||genre|||year|||id|||explicit
    Returns None when the line is malformed (skipped by callers).
    The 8th `explicit` field is recent; older outputs may stop at 7 fields.
    """
    if "|||" not in line:
        return None
    parts = line.split("|||")
    if len(parts) < 7:
        return None
    try:
        dur_sec = float(parts[3])
        minutes = int(dur_sec) // 60
        seconds = int(dur_sec) % 60
        duration = f"{minutes}:{seconds:02d}"
    except (ValueError, TypeError):
        duration = ""
    explicit = "Unknown"
    if len(parts) >= 8:
        explicit = _parse_explicit(parts[7])
    return {
        "name": parts[0],
        "artist": parts[1],
        "album": parts[2],
        "duration": duration,
        "genre": parts[4],
        "year": parts[5],
        "id": parts[6],
        "explicit": explicit,
    }


def _track_filter_clause(
    track_name: str = "", artist: Optional[str] = None, track_id: Optional[str] = None
) -> Optional[str]:
    """Build the ``whose ...`` AppleScript clause that selects one track.

    Used by remove_track_from_playlist / remove_from_library — both want
    "match by persistent ID exactly, or fall back to name (+ optional
    artist) contains".

    Returns the clause (without leading/trailing space) or None when the
    caller didn't provide anything to match on.
    """
    if track_id:
        return f'whose persistent ID is "{_escape_for_applescript(track_id)}"'
    if track_name:
        name_clause = _name_contains_clause(track_name)
        if artist:
            safe_artist = _escape_for_applescript(artist)
            return f'whose {name_clause} and artist contains "{safe_artist}"'
        return f"whose {name_clause}"
    return None


def _exact_track_filter_clause(
    track_name: str = "", artist: Optional[str] = None, track_id: Optional[str] = None
) -> Optional[str]:
    """Like :func:`_track_filter_clause` but matches the title EXACTLY.

    Used to disambiguate in one Apple Event. Iterating the substring matches and
    reading `name of t` per item is one round-trip each: on this library
    `name contains "a"` returns 8478 tracks and the loop took ~10s, so a broad
    term hit the 30s osascript timeout and reported a timeout instead of the
    candidate list -- failing exactly in the high-ambiguity case the guard is
    for. AppleScript's `is` on text ignores case unless `considering case`.
    """
    if track_id:
        return f'whose persistent ID is "{_escape_for_applescript(track_id)}"'
    if track_name:
        safe = _escape_for_applescript(track_name)
        if artist:
            safe_artist = _escape_for_applescript(artist)
            return f'whose name is "{safe}" and artist contains "{safe_artist}"'
        return f'whose name is "{safe}"'
    return None


def _library_track_query(track_name: str, artist: Optional[str] = None) -> str:
    """Build the AppleScript fragment that resolves a single library track.

    Used by play/love/dislike/rating/reveal — all of them want the same
    "first track in library playlist 1 matching name (and optionally artist)"
    selector. Centralizing avoids drift between callers.

    Both inputs are escaped here; callers pass raw user-supplied strings.
    """
    name_clause = _name_contains_clause(track_name)
    if artist:
        safe_artist = _escape_for_applescript(artist)
        return (
            f"first track of library playlist 1 whose {name_clause} "
            f'and artist contains "{safe_artist}"'
        )
    return f"first track of library playlist 1 whose {name_clause}"


def _resolve_library_track_applescript(track_name: str, artist: Optional[str] = None) -> str:
    """Emit AppleScript that resolves ``targetTrack`` from library playlist 1.

    Two-stage matcher (issue #26), embedded inside a
    ``tell application "Music" … end tell`` block:

    1. **Fast pass** — a glyph-exact ``whose`` filter (punctuation-robust via
       :func:`_name_contains_clause`). Music resolves this in-engine at C speed
       with no data transfer, so the common case never pays for stage 2.
    2. **Fold fallback** — only on a miss. Bulk-fetch every track name (and
       artist, when given) in a SINGLE Apple Event, then match in-memory under
       ``ignoring punctuation and diacriticals``. That uses Apple's own Unicode
       equivalence tables, so curly quotes, ellipses, and accents (é≈e) all
       match their ASCII forms — generic, no hand-maintained glyph list.

       The bulk-fetch is the crux: ``name of t`` *inside* a repeat is one Apple
       Event per track (~17s on a 12k library), while ``get name of every
       track`` is one event for the whole list (~0s). Music ignores AppleScript's
       ``ignoring`` context inside a ``whose`` filter, so the fold must happen in
       this in-memory loop, not in stage 1.

    Emits ``set targetTrack to …`` on success, or
    ``return "ERROR:Track not found: …"`` on a total miss. The returned snippet
    is indented to sit directly under the ``tell`` line.
    """
    safe_track = _escape_for_applescript(track_name)
    fast_query = _library_track_query(track_name, artist)
    if artist:
        safe_artist = _escape_for_applescript(artist)
        artist_fetch = "\n            set allArtists to (get artist of every track of lib)"
        match_cond = (
            f'(((item i of allNames) as text) contains "{safe_track}") '
            f'and (((item i of allArtists) as text) contains "{safe_artist}")'
        )
    else:
        artist_fetch = ""
        match_cond = f'((item i of allNames) as text) contains "{safe_track}"'
    return f"""        try
            set targetTrack to {fast_query}
        on error
            set lib to library playlist 1
            set allNames to (get name of every track of lib){artist_fetch}
            set idx to 0
            ignoring punctuation and diacriticals
                repeat with i from 1 to (count of allNames)
                    if {match_cond} then
                        set idx to i
                        exit repeat
                    end if
                end repeat
            end ignoring
            if idx is 0 then return "ERROR:Track not found: {safe_track}"
            set targetTrack to track idx of library playlist 1
        end try"""


# A System Events script that drives another app's UI (needs Accessibility).
# Checking whether Music is running uses System Events without any of these.
_UI_SCRIPTING = re.compile(
    r'application "System Events".*\b(tell process|keystroke|key code|click|perform action)\b',
    re.DOTALL,
)


def run_applescript(script: str) -> tuple[bool, str]:
    """Execute AppleScript and return (success, output/error).

    Args:
        script: AppleScript code to execute

    Returns:
        Tuple of (success: bool, output: str)
        On success, output is the script's return value.
        On failure, output is the error message.
    """
    if _UI_SCRIPTING.search(script) and (denied := _ui_denied("Scripting the Music app's UI")):
        return False, denied
    try:
        result = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, timeout=30
        )
        if result.returncode == 0:
            return True, result.stdout.strip()
        else:
            return False, result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, "AppleScript timed out after 30 seconds"
    except Exception as e:
        return False, str(e)


# AppleScript error categories. Used to map osascript stderr text to a
# stable category so callers can produce actionable user-facing messages
# without each callsite re-matching the same regexes.
ERROR_MUSIC_NOT_RUNNING = "music_not_running"
ERROR_AUTOMATION_DENIED = "automation_denied"
ERROR_TIMEOUT = "timeout"
ERROR_SYNTAX = "syntax"
ERROR_UNKNOWN = "unknown"


def classify_error(text: str) -> str:
    """Categorize an AppleScript error string.

    The osascript stderr surface is messy: error wording shifts across macOS
    versions, but the numeric error codes (-609, -1728, -1743, etc.) and a
    handful of stable phrases ("Not authorized", "isn't running") are
    reliable. Match those first; fall through to ``unknown`` so callers can
    still surface the raw text.

    Categories:
      - music_not_running: Music.app isn't running or has crashed (-609,
        -10810, "isn't running", "Connection is invalid")
      - automation_denied: parent process lacks Automation permission for
        Music.app (-1743, "Not authorized", "not allowed assistive access")
      - timeout: our 30s subprocess timeout fired
      - syntax: AppleScript itself rejected the script (developer bug)
      - unknown: anything else — caller should surface raw error
    """
    if not text:
        return ERROR_UNKNOWN
    t = text.lower()

    # Timeout is our own message — match exactly.
    if "applescript timed out" in t:
        return ERROR_TIMEOUT

    # Automation permissions denied. -1743 is the canonical code; phrasings
    # vary across macOS versions but consistently mention authorization.
    # NOTE: bare "not allowed" is too broad — Music.app emits "operation
    # not allowed on smart playlists" and similar logic-level errors.
    # Match the full Automation-denial phrases instead.
    if (
        "-1743" in t
        or "not authorized" in t
        or "not allowed assistive" in t
        or "assistive access" in t
        or "not authorised" in t  # British English variant in some locales
    ):
        return ERROR_AUTOMATION_DENIED

    # Music.app not running / connection invalid. -609 is "Connection is
    # invalid"; -10810 is "Application isn't running"; phrasing variants
    # cover both startup-time and mid-session crashes.
    if (
        "-609" in t
        or "-10810" in t
        or "isn't running" in t
        or "is not running" in t
        or "connection is invalid" in t
        or "can't get application" in t
    ):
        return ERROR_MUSIC_NOT_RUNNING

    # AppleScript-level syntax errors (means we have a bug, not the user).
    # Parens explicit so future readers don't have to remember Python's
    # `and` > `or` precedence rule.
    if ("syntax error" in t) or ("expected" in t and "but found" in t):
        return ERROR_SYNTAX

    # Note: -1728 ("can't get") deliberately classifies as ERROR_UNKNOWN.
    # It's a logic-level error (track/playlist doesn't exist) rather than
    # an environmental one, so callers with legitimate API fallback paths
    # should still cascade. v0.9.3 handled the broken-track iteration
    # case at the AppleScript level, not via this classifier.
    return ERROR_UNKNOWN


# =============================================================================
# Playback Control
# =============================================================================


def play() -> tuple[bool, str]:
    """Start or resume playback."""
    return run_applescript('tell application "Music" to play')


def pause() -> tuple[bool, str]:
    """Pause playback."""
    return run_applescript('tell application "Music" to pause')


def playpause() -> tuple[bool, str]:
    """Toggle play/pause."""
    return run_applescript('tell application "Music" to playpause')


def stop() -> tuple[bool, str]:
    """Stop playback."""
    return run_applescript('tell application "Music" to stop')


def next_track() -> tuple[bool, str]:
    """Skip to next track."""
    return run_applescript('tell application "Music" to next track')


def previous_track() -> tuple[bool, str]:
    """Go to previous track."""
    return run_applescript('tell application "Music" to previous track')


def get_player_state() -> tuple[bool, str]:
    """Get current player state (playing, paused, stopped)."""
    return run_applescript('tell application "Music" to get player state as string')


def get_current_track() -> tuple[bool, dict]:
    """Get info about currently playing track.

    Returns:
        Tuple of (success, track_info_dict or error_string)
    """
    script = """
    tell application "Music"
        if player state is stopped then
            return "STOPPED"
        end if
        set t to current track
        set output to ""
        if player state is paused then
            set output to output & "state:paused" & "\\n"
        else if player state is playing then
            set output to output & "state:playing" & "\\n"
        else
            set output to output & "state:" & (player state as text) & "\\n"
        end if
        set output to output & "name:" & (name of t) & "\\n"
        set output to output & "artist:" & (artist of t) & "\\n"
        set output to output & "album:" & (album of t) & "\\n"
        set output to output & "duration:" & (duration of t) & "\\n"
        set output to output & "position:" & (player position) & "\\n"
        try
            set output to output & "genre:" & (genre of t) & "\\n"
        end try
        try
            set output to output & "year:" & (year of t) & "\\n"
        end try
        return output
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output
    if output == "STOPPED":
        return True, {"state": "stopped"}

    # Parse key:value pairs (state is included in the output now — paused tracks
    # were previously misreported as "playing" because it was hardcoded here).
    track_info: dict = {}
    for line in output.split("\n"):
        if ":" in line:
            key, value = line.split(":", 1)
            track_info[key.strip()] = value.strip()
    track_info.setdefault("state", "playing")
    return True, track_info


def _music_running() -> bool:
    """Whether Music.app is running, without launching it. A process lookup
    needs no permission; asking System Events would need Automation access to
    System Events, which only UI scripting should require."""
    try:
        r = subprocess.run(
            ["pgrep", "-x", "-U", str(os.getuid()), "Music"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return r.returncode == 0


def now_playing_if_running() -> Optional[dict]:
    """Native now-playing, but ONLY if Music.app is already running — checked by
    process name so this never launches the app just to peek. Returns a dict
    ({state, name, artist, album, ...}) when Music is up, or None when it isn't
    running / nothing is playing / the read fails. Used to surface a web/native
    engine split without side effects."""
    if not _music_running():
        return None
    ok, info = get_current_track()
    if not ok or not isinstance(info, dict):
        return None
    if info.get("state") == "stopped":
        return None
    return info


def get_volume() -> tuple[bool, int | str]:
    """Get current volume (0-100).

    Returns:
        Tuple of (success, volume 0-100 or error message string)
    """
    success, output = run_applescript('tell application "Music" to get sound volume')
    if success:
        try:
            return True, int(output)
        except ValueError:
            return False, f"Invalid volume value: {output}"
    return False, output


def set_volume(volume: int) -> tuple[bool, str]:
    """Set volume (0-100)."""
    volume = max(0, min(100, volume))
    return run_applescript(f'tell application "Music" to set sound volume to {volume}')


_last_cloud_nudge = 0.0
_CLOUD_NUDGE_MIN_INTERVAL = 4.0  # seconds — don't re-foreground Music more than ~once/4s


def _ui_denied(feature: str) -> str | None:
    """Accessibility UI scripting (clicks, keystrokes, menus) is opt-in once a
    permission level is set. Returns the refusal text, or None if allowed."""
    from . import capabilities

    if capabilities.current().ui:
        return None
    return capabilities.denied_message(feature, "ui")


# Keystrokes and mouse events go to the app in front, whichever that is. Each script
# checks right before it sends one, so nothing is typed or clicked in another app.
_NOT_IN_FRONT = "MUSIC_NOT_FRONTMOST"
_IN_FRONT = f'if not frontmost then error "{_NOT_IN_FRONT}"'


class FocusLost(Exception):
    """Another app was in front, and still was after bringing Music back once."""

    def __str__(self) -> str:
        if is_screen_locked():
            return "The screen is locked, and controlling Music's window needs it unlocked."
        return (
            "Another app came to the front while Music was being controlled, so it was "
            "stopped. Try again and leave Music in front until it finishes."
        )


def _with_music_in_front(act: Callable[[], tuple[bool, str]]) -> tuple[bool, str]:
    """Run ``act``; if Music wasn't in front, bring it back and run it once more."""
    ok, out = act()
    if _NOT_IN_FRONT not in out:
        return ok, out
    run_applescript('tell application "Music" to activate\ndelay 0.5')
    ok, out = act()
    if _NOT_IN_FRONT in out:
        raise FocusLost()
    return ok, out


def update_cloud_library(min_interval: float = _CLOUD_NUDGE_MIN_INTERVAL) -> tuple[bool, str]:
    """Nudge an iCloud Music Library sync via File > Library > Update Cloud Library,
    so a track just added to the library over the API shows up in the LOCAL
    Music.app sooner (needed before AppleScript can attach it to a playlist).

    Rate-limited: each click briefly foregrounds Music, so a batch of adds (or
    rapid retries) must not stomp on it. Calls within ``min_interval`` seconds of
    the last one are skipped, returning (False, "throttled") — the caller just
    keeps polling.

    Clicks a single, fixed menu item — far more stable than the result-row UI
    automation we retired — but it still needs Accessibility permission, and the
    item only exists when Sync Library is enabled. Returns (False, ...) if the menu
    isn't reachable; callers treat that as "couldn't nudge" and just poll.

    The menu click is an Accessibility action, not a mouse move, but macOS only
    exposes the frontmost app's menu bar, so we briefly activate Music and then
    restore the previously-frontmost app so the user's focus isn't stolen."""
    if denied := _ui_denied("Nudging the iCloud Music Library sync"):
        return False, denied
    global _last_cloud_nudge
    now = time.monotonic()
    if now - _last_cloud_nudge < min_interval:
        return False, "throttled (nudged recently)"
    _last_cloud_nudge = now
    script = """
    set priorApp to ""
    try
        tell application "System Events" to set priorApp to ¬
            name of first application process whose frontmost is true
    end try
    tell application "Music" to activate
    delay 0.3
    set clickErr to ""
    try
        tell application "System Events" to tell process "Music"
            click menu item "Update Cloud Library" of menu 1 of ¬
                (menu item "Library" of menu 1 of menu bar item "File" of menu bar 1)
        end tell
    on error errMsg
        set clickErr to errMsg
    end try
    -- Always restore the user's focus, even if the menu item was unreachable
    -- (e.g. Sync Library disabled) — otherwise we'd steal focus and not give it back.
    if priorApp is not "" and priorApp is not "Music" then
        try
            tell application "System Events"
                -- Not if the user has already switched to something else.
                if frontmost of process "Music" then set frontmost of process priorApp to true
            end tell
        end try
    end if
    if clickErr is not "" then
        error clickErr
    end if
    return "ok"
    """
    return run_applescript(script)


def get_shuffle() -> tuple[bool, bool | str]:
    """Get shuffle state.

    Returns:
        Tuple of (success, shuffle enabled bool or error message string)
    """
    success, output = run_applescript('tell application "Music" to get shuffle enabled')
    if success:
        return True, output.lower() == "true"
    return False, output


def set_shuffle(enabled: bool) -> tuple[bool, str]:
    """Set shuffle on/off."""
    value = "true" if enabled else "false"
    return run_applescript(f'tell application "Music" to set shuffle enabled to {value}')


def get_repeat() -> tuple[bool, str]:
    """Get repeat mode (off, one, all)."""
    return run_applescript('tell application "Music" to get song repeat as string')


def set_repeat(mode: str) -> tuple[bool, str]:
    """Set repeat mode (off, one, all). Accepts ``none`` as a synonym for ``off``
    so the cross-platform ``playback`` contract matches the browser engine, which
    uses ``none``/``one``/``all`` (MusicKit's vocabulary)."""
    if mode == "none":
        mode = "off"
    if mode not in ("off", "one", "all"):
        return False, f"Invalid repeat mode: {mode}. Use 'off'/'none', 'one', or 'all'"
    return run_applescript(f'tell application "Music" to set song repeat to {mode}')


def seek(position: float) -> tuple[bool, str]:
    """Seek to position in seconds."""
    return run_applescript(f'tell application "Music" to set player position to {position}')


# =============================================================================
# Playlist Operations
# =============================================================================


# Playlist rows end with this character (record separator) rather than a newline,
# and put the description last: a description can hold line breaks and "|||".
_ROW_END = "\x1e"

# Apple Music playlists the user added (Replay and other subscription
# playlists) are not in `every user playlist`. Same row format; never smart.
# No try around the collection read: if it fails, the bulk script fails and
# get_playlists falls back to the slow path, rather than dropping them all.
_SUBSCRIPTION_ROWS = """
        set subProps to properties of every subscription playlist
        repeat with r in subProps
            set pName to name of r
            try
                set pCount to count of tracks of subscription playlist id (id of r)
            on error
                set pCount to 0
            end try
            try
                set pDesc to description of r
                if pDesc is missing value then set pDesc to ""
            on error
                set pDesc to ""
            end try
            if pName is not "" then
                set pRow to pName & "|||" & (persistent ID of r) & "|||false"
                set output to output & pRow & "|||" & pCount & "|||" & (time of r) & "|||" & pDesc & rowEnd
            end if
        end repeat"""

# The slow path's version: every property guarded, so one playlist that can't
# answer (-1728 mid-sync) costs only its own fields, as for user playlists.
_SUBSCRIPTION_ROWS_SLOW = """
        repeat with p in subscription playlists
            try
                set pName to name of p
            on error
                set pName to ""
            end try
            try
                set pId to persistent ID of p
            on error
                set pId to ""
            end try
            try
                set pCount to count of tracks of p
            on error
                set pCount to 0
            end try
            try
                set pTime to time of p
            on error
                set pTime to "0:00"
            end try
            try
                set pDesc to description of p
                if pDesc is missing value then set pDesc to ""
            on error
                set pDesc to ""
            end try
            if pName is not "" then
                set output to output & pName & "|||" & pId & "|||false|||" & pCount & "|||" & pTime & "|||" & pDesc & rowEnd
            end if
        end repeat"""


def _get_playlists_bulk() -> tuple[bool, str]:
    """Read every user playlist's properties in one Apple Event (fast path).

    The per-playlist path costs five Apple Events per playlist, each resolving
    ``item i of user playlists`` afresh: on a 738-playlist library it ran past
    the 30s osascript deadline, so ``playlist(action="list")`` could only time
    out. ``properties of every user playlist`` is a single event (~0.3s there),
    which leaves the track count -- not a playlist property -- as the only
    per-playlist read, addressed by id so it cannot drift from its row.
    """
    script = f"""
    set rowEnd to character id {ord(_ROW_END)}
    tell application "Music"
        set allProps to properties of every user playlist
        set output to ""
        repeat with r in allProps
            set pName to name of r
            try
                set pCount to count of tracks of user playlist id (id of r)
            on error
                set pCount to 0
            end try
            try
                set pDesc to description of r
                if pDesc is missing value then set pDesc to ""
            on error
                set pDesc to ""
            end try
            if pName is not "" then
                set pRow to pName & "|||" & (persistent ID of r) & "|||" & (smart of r)
                set output to output & pRow & "|||" & pCount & "|||" & (time of r) & "|||" & pDesc & rowEnd
            end if
        end repeat
{_SUBSCRIPTION_ROWS}
        return output
    end tell
    """
    return run_applescript(script)


def _get_playlists_slow() -> tuple[bool, str]:
    """Read playlists one property at a time (fallback path)."""
    # Each property is read defensively: a single playlist that can't return,
    # say, its persistent ID (cloud playlists mid-sync raise -1728) must not
    # abort the whole listing. We still emit the row by name so it stays
    # addressable, just with whatever fields it would give up.
    script = f"""
    set rowEnd to character id {ord(_ROW_END)}
    tell application "Music"
        set output to ""
        repeat with p in user playlists
            try
                set pName to name of p
            on error
                set pName to ""
            end try
            try
                set pId to persistent ID of p
            on error
                set pId to ""
            end try
            try
                set pSmart to smart of p
            on error
                set pSmart to false
            end try
            try
                set pCount to count of tracks of p
            on error
                set pCount to 0
            end try
            try
                set pTime to time of p
            on error
                set pTime to "0:00"
            end try
            try
                set pDesc to description of p
                if pDesc is missing value then set pDesc to ""
            on error
                set pDesc to ""
            end try
            if pName is not "" then
                set output to output & pName & "|||" & pId & "|||" & pSmart & "|||" & pCount & "|||" & pTime & "|||" & pDesc & rowEnd
            end if
        end repeat
{_SUBSCRIPTION_ROWS_SLOW}
        return output
    end tell
    """
    return run_applescript(script)


def get_playlists() -> tuple[bool, list[dict]]:
    """Get all user playlists with details.

    Returns:
        Tuple of (success, list of playlist dicts or error string)
    """
    success, output = _get_playlists_bulk()

    # One playlist that can't give up a property (-1728, e.g. a cloud playlist
    # mid-sync) fails the whole bulk read; that logic-level failure is what the
    # per-playlist try/catch path survives. Environmental failures (timeout,
    # automation denied, Music not running) are not retried -- same rule as
    # get_playlist_tracks.
    if not success and classify_error(output) == ERROR_UNKNOWN:
        success, output = _get_playlists_slow()

    if not success:
        return False, output

    playlists = []
    for line in output.split(_ROW_END):
        if "|||" in line:
            parts = line.split("|||", 5)
            if len(parts) >= 5:
                playlists.append(
                    {
                        "name": parts[0],
                        "id": parts[1],
                        "smart": parts[2].lower() == "true",
                        "track_count": int(parts[3]) if parts[3].isdecimal() else 0,
                        "duration": parts[4],
                        "description": parts[5] if len(parts) > 5 else "",
                    }
                )
    return True, playlists


def get_playlist_names() -> tuple[bool, list[str] | str]:
    """Names of every user playlist, in one Apple Event.

    Name resolution needs nothing else, and ``get_playlists`` still reads each
    playlist's track count separately (~12s for 738 playlists). Same fallback
    rule as ``get_playlists``: a logic-level failure falls back to the full
    read, an environmental one is returned as is.
    """
    script = """
    tell application "Music" to set pNames to name of every user playlist
    set AppleScript's text item delimiters to linefeed
    return pNames as text
    """
    success, output = run_applescript(script)
    if success:
        return True, [n for n in output.split("\n") if n]
    if classify_error(output) != ERROR_UNKNOWN:
        return False, output
    success, playlists = get_playlists()
    if not success:
        return False, playlists
    return True, [p["name"] for p in playlists]


def is_subscription_playlist(name: str) -> bool:
    """Whether an Apple Music (subscription) playlist named exactly ``name`` is
    in the library. Music.app scripting can't move these."""
    safe = _escape_for_applescript(name)
    # A 16-hex input is tried as an ID and as a name, as the finders do.
    test = f'name is "{safe}"'
    if _PERSISTENT_ID_RE.match(name):
        test = f'(persistent ID is "{safe.upper()}" or name is "{safe}")'
    ok, out = run_applescript(
        f'tell application "Music" to return (count of (every subscription playlist '
        f"whose {test})) > 0"
    )
    return ok and out.strip() == "true"


def playlist_name_by_id(persistent_id: str) -> Optional[str]:
    """The name of the playlist with this persistent ID, or None if there is none."""
    if not _PERSISTENT_ID_RE.match(persistent_id):
        return None
    ok, out = run_applescript(
        f'tell application "Music" to return name of (first playlist whose persistent ID '
        f'is "{persistent_id.upper()}")'
    )
    return out if ok and out and not out.startswith("ERROR") else None


def get_playlist_names_starting_with(prefix: str) -> tuple[bool, list[str] | str]:
    """Names of every playlist starting with ``prefix``, of any kind.

    Unlike ``get_playlist_names`` this includes Apple Music (subscription)
    playlists such as "Replay 2025", which ``every user playlist`` leaves out."""
    script = f"""
    tell application "Music" to set pNames to name of every playlist whose name starts with "{_escape_for_applescript(prefix)}"
    set AppleScript's text item delimiters to linefeed
    return pNames as text
    """
    success, output = run_applescript(script)
    if not success:
        return False, output
    return True, [n for n in output.split("\n") if n]


_BAD_LIMIT = "limit must be an integer"


def _clamp_track_limit(limit: int) -> Optional[int]:
    """Coerce `limit` to a non-negative int, or None if it isn't a number.

    Both track-fetch paths interpolate this straight into AppleScript, so it
    has to be a number before it gets there. Negatives must not survive
    either: an AppleScript range counts a negative bound back from the END
    (`tracks 1 thru -3` means "through the third-from-last"), so a negative
    `limit` would read nearly the whole playlist -- the opposite of a bound.
    """
    try:
        return max(0, int(limit))
    except (TypeError, ValueError):
        return None


_BAD_OFFSET = "offset must be an integer"

_PLAYLIST_CHANGED = "The playlist changed while it was being read; please try again."

# Pass as `limit` to get_playlist_tracks_page() to read from `offset` to the end of
# the playlist (still a page at a time). Within what AppleScript treats as an integer.
ALL_TRACKS = 2**31 - 1

# The `total:<N>` first line of the playlist read scripts (the whole line).
_TOTAL_LINE = re.compile(r"total:(\d+)")

# Tracks read per Music.app round trip when a caller wants more than one page
# (the whole playlist, or every match for a filter). A 500-track page takes
# about a second; the whole playlist in one call can hit the 30s osascript
# timeout on a 10k+ track playlist.
_PLAYLIST_PAGE_SIZE = 500
# Tracks copied one at a time when a refused range copy's stop point is unclear.
_ONE_BY_ONE_STRETCH = 50


def _clamp_track_offset(offset: int) -> Optional[int]:
    """Coerce `offset` to a non-negative int, or None if it isn't a number.

    Interpolated into the script like `limit`, so the same two rules apply:
    it must be a number, and a negative must not reach an AppleScript range.
    """
    try:
        return max(0, int(offset))
    except (TypeError, ValueError):
        return None


def _get_playlist_tracks_bulk(safe_name: str, limit: int, offset: int = 0) -> tuple[bool, str]:
    """Try bulk property fetch for playlist tracks (fast path).

    Reads at most `limit` tracks starting after the first `offset` tracks.
    The output starts with a `total:<N>` line holding the playlist's real
    track count, so a caller can tell a page from the whole playlist.

    Returns (success, output) where output is raw AppleScript output or error.
    """
    safe_limit = _clamp_track_limit(limit)
    if safe_limit is None:
        return False, f"{_BAD_LIMIT}, got {limit!r}"
    safe_offset = _clamp_track_offset(offset)
    if safe_offset is None:
        return False, f"{_BAD_OFFSET}, got {offset!r}"

    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_name)}

        set trackCount to count of tracks of targetPlaylist
        set output to "total:" & trackCount & "\\n"
        if trackCount is 0 then return output

        -- Bound the range to the requested page BEFORE reading any properties,
        -- so cost is O(page) instead of O(playlist size) -- large playlists
        -- must not pay for tracks beyond what was requested. Every clamp is
        -- load-bearing: an empty range (`tracks 1 thru 0`) and a range past
        -- the end are each an AppleScript error (-1728), not an empty result.
        set startPos to {safe_offset} + 1
        if startPos > trackCount then return output
        set maxTracks to {safe_offset + safe_limit}
        if maxTracks > trackCount then set maxTracks to trackCount
        if maxTracks < startPos then return output

        -- One Apple Event per property, addressed as a range of
        -- targetPlaylist. This must NOT go through an intermediate
        -- `set allTracks to tracks of targetPlaylist`: that materializes a
        -- plain AppleScript list, and `<property> of <plain list>` does not
        -- distribute -- Music raises -1728 ("Can't get name of {{...}}") and
        -- names every track in the message. `as list` because a 1-track
        -- range returns a bare value, so `item 1 of` would otherwise index
        -- into the string and yield its first character.
        set allNames to (get name of tracks startPos thru maxTracks of targetPlaylist) as list
        set allArtists to (get artist of tracks startPos thru maxTracks of targetPlaylist) as list
        set allAlbums to (get album of tracks startPos thru maxTracks of targetPlaylist) as list
        set allDurations to (get duration of tracks startPos thru maxTracks of targetPlaylist) as list
        set allGenres to (get genre of tracks startPos thru maxTracks of targetPlaylist) as list
        set allYears to (get year of tracks startPos thru maxTracks of targetPlaylist) as list
        set allIds to (get persistent ID of tracks startPos thru maxTracks of targetPlaylist) as list

        -- Combine into output (after the `total:` line already in `output`)
        repeat with i from 1 to (maxTracks - startPos + 1)
            set tName to item i of allNames
            set tArtist to item i of allArtists
            set tAlbum to item i of allAlbums
            set tDuration to item i of allDurations
            set tGenre to item i of allGenres
            set tYear to item i of allYears
            set tId to item i of allIds
            set output to output & tName & "|||" & tArtist & "|||" & tAlbum & "|||" & tDuration & "|||" & tGenre & "|||" & tYear & "|||" & tId & "\\n"
        end repeat
        return output
    end tell
    """
    return run_applescript(script)


def _get_playlist_tracks_slow(safe_name: str, limit: int, offset: int = 0) -> tuple[bool, str]:
    """Per-track iteration fallback for playlists with shared tracks (slow path).

    Optimized for shared tracks: skips genre/year (saves ~33% time).
    Same page and `total:<N>` first line as the bulk path.
    Returns (success, output) where output is raw AppleScript output or error.
    """
    safe_limit = _clamp_track_limit(limit)
    if safe_limit is None:
        return False, f"{_BAD_LIMIT}, got {limit!r}"
    safe_offset = _clamp_track_offset(offset)
    if safe_offset is None:
        return False, f"{_BAD_OFFSET}, got {offset!r}"

    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_name)}

        set trackCount to count of tracks of targetPlaylist
        set output to "total:" & trackCount & "\\n"
        if trackCount is 0 then return output

        -- Per-track iteration (slower but handles shared tracks)
        -- Optimized: skip genre/year to reduce try/catch overhead
        set startPos to {safe_offset} + 1
        if startPos > trackCount then return output
        set maxTracks to {safe_offset + safe_limit}
        if trackCount < maxTracks then set maxTracks to trackCount
        if maxTracks < startPos then return output

        -- Take just this page of the playlist before walking it, so a long
        -- playlist read page by page does not re-load every track each time.
        -- `as list` because a 1-track range returns a bare value.
        set pageTracks to (tracks startPos thru maxTracks of targetPlaylist) as list
        repeat with i from 1 to (maxTracks - startPos + 1)
            set t to item i of pageTracks
            try
                set tName to name of t
                set tArtist to artist of t
                set tAlbum to album of t
                set tDuration to duration of t
                set tId to persistent ID of t
                -- Skip genre/year for speed (shared tracks typically have them but try/catch is expensive)
                set output to output & tName & "|||" & tArtist & "|||" & tAlbum & "|||" & tDuration & "|||||||||" & tId & "\\n"
            on error
                -- Skip tracks that can't be read (extremely rare)
            end try
        end repeat
        return output
    end tell
    """
    return run_applescript(script)


def _parse_playlist_track_line(line: str) -> Optional[dict]:
    """Parse one `|||`-separated track line from the playlist read scripts."""
    if "|||" not in line:
        return None
    parts = line.split("|||")
    if len(parts) < 7:
        return None

    # Format duration
    try:
        dur_sec = float(parts[3])
        minutes = int(dur_sec) // 60
        seconds = int(dur_sec) % 60
        duration = f"{minutes}:{seconds:02d}"
    except (ValueError, TypeError):
        duration = ""

    # Music reports an unset year as 0, and the bulk read has no
    # per-track try/catch to turn that into "". Passing "0"
    # through would have a consumer report a release year of 0 --
    # report it as unknown, the same as the slow path does.
    year = "" if parts[5].strip() == "0" else parts[5]

    return {
        "name": parts[0],
        "artist": parts[1],
        "album": parts[2],
        "duration": duration,
        "genre": parts[4],
        "year": year,
        "id": parts[6],
    }


def _read_playlist_tracks_page(
    playlist_name: str, offset: int, limit: int
) -> tuple[bool, Any, int]:
    """Read one range of a playlist's tracks in a single Music.app call.

    Callers go through get_playlist_tracks_page(), which keeps each call to one
    page so that none of them nears the 30s osascript timeout.
    """
    if _clamp_track_limit(limit) is None:
        return False, f"{_BAD_LIMIT}, got {limit!r}", 0
    if _clamp_track_offset(offset) is None:
        return False, f"{_BAD_OFFSET}, got {offset!r}", 0

    safe_name = _escape_for_applescript(playlist_name)

    # Try bulk fetch first (~10x faster, and the only path that returns
    # genre/year -- the slow path deliberately skips them).
    success, output = _get_playlist_tracks_bulk(safe_name, limit, offset)

    # Retry per-track only for a logic-level failure -- a track whose
    # properties the bulk read cannot get (-1728), which is the case the
    # per-track try/catch exists to survive. classify_error() files that
    # under `unknown` precisely so callers with a fallback cascade here.
    #
    # It replaces a `"Can" in output and "get" in output` test that was both
    # too narrow and too broad: English-only, and it matches "Cannot connect
    # to target" ("tar-get"). Retrying an environmental failure is worse than
    # not retrying -- the slow path sends ~7x more Apple Events, so a Music
    # that timed out or refused automation fails it again at double the wait.
    if not success and classify_error(output) == ERROR_UNKNOWN:
        success, output = _get_playlist_tracks_slow(safe_name, limit, offset)

    if not success:
        return False, output, 0
    if output.startswith("ERROR:"):
        return False, output[6:], 0

    tracks = []
    total: Optional[int] = None
    lines = output.split("\n")
    # The header is the script's first line and nowhere else. Track titles are
    # untrusted text: one that starts with "total:", or contains a newline and a
    # line of its own that looks like the header, is data and must stay data.
    header = _TOTAL_LINE.fullmatch(lines[0].strip())
    if header:
        total = int(header.group(1))
        lines = lines[1:]
    for line in lines:
        track = _parse_playlist_track_line(line)
        if track is not None:
            tracks.append(track)
    if total is None:
        # No total line (an older script, or a stubbed run): the best we can
        # say is that the playlist reaches at least the end of this page.
        total = max(0, int(offset)) + len(tracks)
    return True, tracks, total


def get_playlist_tracks_page(
    playlist_name: str, offset: int = 0, limit: int = _PLAYLIST_PAGE_SIZE
) -> tuple[bool, Any, int]:
    """Get a range of a playlist's tracks, plus the playlist's real size.

    Uses fast bulk fetch when possible, falls back to per-track iteration
    for tracks whose properties the bulk read cannot get. A range longer than
    one page (500 tracks) is read a page at a time, so a large `limit` costs
    several short Music.app calls and not one that can hit the 30s timeout.

    Args:
        playlist_name: Name of the playlist
        offset: Zero-based index of the first track to return
        limit: Maximum number of tracks to return. A limit below 1 yields an
            empty page (the total is still reported).

    Returns:
        Tuple of (success, tracks or error string, total_tracks). `total_tracks`
        is the number of tracks in the whole playlist, not in the page; it is
        0 when the call failed.
    """
    safe_limit = _clamp_track_limit(limit)
    if safe_limit is None:
        return False, f"{_BAD_LIMIT}, got {limit!r}", 0
    safe_offset = _clamp_track_offset(offset)
    if safe_offset is None:
        return False, f"{_BAD_OFFSET}, got {offset!r}", 0

    success, tracks, total = _read_playlist_tracks_page(
        playlist_name, safe_offset, min(safe_limit, _PLAYLIST_PAGE_SIZE)
    )
    first_total = total
    position = safe_offset + _PLAYLIST_PAGE_SIZE
    remaining = safe_limit - _PLAYLIST_PAGE_SIZE
    while success and remaining > 0 and position < total:
        step = min(remaining, _PLAYLIST_PAGE_SIZE)
        success, page, total = _read_playlist_tracks_page(playlist_name, position, step)
        if success and total != first_total:
            # Tracks were added or removed between pages, so this page no longer
            # lines up with the ones before it. Fail rather than splice two states.
            return False, _PLAYLIST_CHANGED, 0
        if success:
            tracks.extend(page)
        else:
            tracks = page
        position += step
        remaining -= step
    if not success:
        return False, tracks, 0
    return True, tracks, total


def get_playlist_tracks(
    playlist_name: str, limit: int = _PLAYLIST_PAGE_SIZE, offset: int = 0
) -> tuple[bool, Any]:
    """Get tracks in a playlist by name.

    Args:
        playlist_name: Name of the playlist
        limit: Maximum number of tracks to return (default 500). A limit
            below 1 yields an empty list. To read a whole playlist use
            get_all_playlist_tracks(); to also learn the playlist's real
            size use get_playlist_tracks_page().
        offset: Zero-based index of the first track to return

    Returns:
        Tuple of (success, list of track dicts or error string)
    """
    success, result, _total = get_playlist_tracks_page(playlist_name, offset, limit)
    return success, result


def get_all_playlist_tracks(playlist_name: str) -> tuple[bool, Any]:
    """Get every track in a playlist, however long it is.

    Reads in pages of 500 so that no single Music.app call is long enough to
    hit the 30s osascript timeout. For callers that need the whole playlist
    (copying one); a listing should page with get_playlist_tracks_page().

    Returns:
        Tuple of (success, list of track dicts or error string)
    """
    success, tracks, total = get_playlist_tracks_page(playlist_name, 0, _PLAYLIST_PAGE_SIZE)
    if not success:
        return False, tracks
    first_total = total
    # Advance by the page size, not by the rows returned: the per-track fallback
    # skips a track it cannot read, so a page can hold fewer rows than it covers,
    # and stepping by len(tracks) would read the same tracks twice. `total` is
    # re-read each time, so a playlist that shrinks ends the loop.
    position = _PLAYLIST_PAGE_SIZE
    while position < total:
        success, page, total = get_playlist_tracks_page(
            playlist_name, position, _PLAYLIST_PAGE_SIZE
        )
        if not success:
            return False, page
        if total != first_total:
            # Tracks were added or removed between pages, so later pages no longer
            # line up with earlier ones. Fail rather than hand back (or copy) a
            # playlist stitched together from two different states.
            return False, _PLAYLIST_CHANGED
        tracks.extend(page)
        position += _PLAYLIST_PAGE_SIZE
    return True, tracks


def get_playlist_tracks_matching(
    playlist_name: str,
    predicate: Callable[[dict], bool],
    offset: int = 0,
    limit: int = 0,
) -> tuple[bool, Any, Optional[int]]:
    """Get the tracks of a playlist that satisfy `predicate`, one page at a time.

    Reads the playlist in pages of 500, filters each page, and keeps going
    until `limit` matches are collected (or the playlist ends). Cost scales
    with how far into the playlist the matches are, not with its size.

    Args:
        playlist_name: Name of the playlist
        predicate: Called with each track dict; return True to keep it
        offset: Number of matching tracks to skip before collecting
        limit: Maximum matches to return; below 1 means all of them

    Returns:
        Tuple of (success, matching tracks or error string, total_matches).
        `total_matches` is the number of tracks in the whole playlist that
        match, or None when the scan stopped at `limit` with more of the
        playlist unread (so more matches may exist).
    """
    collected: list[dict] = []
    to_skip = max(0, int(offset))
    skipped = 0
    position = 0
    first_total = None
    while True:
        success, page, total = get_playlist_tracks_page(
            playlist_name, position, _PLAYLIST_PAGE_SIZE
        )
        if not success:
            return False, page, None
        if first_total is None:
            first_total = total
        elif total != first_total:
            # Same guard as get_all_playlist_tracks: a shrunk playlist would end
            # the scan early and pass a short count off as the whole.
            return False, _PLAYLIST_CHANGED, None
        # Step by the page size, not the rows returned (see get_all_playlist_tracks).
        position += _PLAYLIST_PAGE_SIZE
        for track in page:
            if not predicate(track):
                continue
            if skipped < to_skip:
                skipped += 1
                continue
            if limit > 0 and len(collected) >= limit:
                # A match beyond the page we were asked for: more exist.
                return True, collected, None
            collected.append(track)
        if position >= total:
            return True, collected, skipped + len(collected)
        if limit > 0 and len(collected) >= limit:
            # Page limit reached; the rest of the playlist is unread.
            return True, collected, None


def get_playlist_persistent_id(playlist_name: str) -> tuple[bool, str]:
    """Persistent ID of the playlist a name resolves to (as the readers find it)."""
    safe_name = _escape_for_applescript(playlist_name)
    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_name)}
        return persistent ID of targetPlaylist
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def copy_playlist_tracks(source_id: str, dest_id: str) -> tuple[bool, Any]:
    """Copy every track of a playlist into another, in source order.

    Duplicates the source's own track references a page at a time, so each
    Music.app call stays far under the 30s osascript timeout (about half a
    second per 500 tracks). Copying used to look every track up again by name,
    one call each: slow, and it could pick a different version of the song.
    A track Music.app refuses is skipped and named, not fatal.

    Args:
        source_id: Persistent ID of the playlist to copy from. By ID, because
            by name it could be the new copy itself when the names are the same.
        dest_id: Persistent ID of the playlist to copy into

    Returns:
        (True, (tracks_in_destination, tracks_in_source, refused_names))
        or (False, error).
    """
    safe_source = _escape_for_applescript(source_id)
    safe_dest = _escape_for_applescript(dest_id)
    first_total = None
    position = 1
    refused: list[str] = []
    while True:
        script = f"""
    tell application "Music"
        try
            set targetPlaylist to first playlist whose persistent ID is "{safe_source}"
        on error
            return "ERROR:Source playlist not found"
        end try
        try
            set destPlaylist to first user playlist whose persistent ID is "{safe_dest}"
        on error
            return "ERROR:Destination playlist not found"
        end try
        set trackCount to count of tracks of targetPlaylist
        set skipped to ""
        set startPos to {position}
        if trackCount >= startPos then
            set endPos to startPos + {_PLAYLIST_PAGE_SIZE - 1}
            if endPos > trackCount then set endPos to trackCount
            set pos to startPos
            repeat while pos is less than or equal to endPos
                set countBefore to count of tracks of destPlaylist
                try
                    duplicate (tracks pos thru endPos of targetPlaylist) to destPlaylist
                    set pos to endPos + 1
                on error
                    -- A range copy stops at the first track Music.app refuses,
                    -- with the tracks before it already copied. Copying the range
                    -- again duplicates them, so find where it stopped: the last
                    -- track that landed, by persistent ID, in the source range.
                    -- (The count that landed isn't enough: Music.app also drops
                    -- some tracks without an error.)
                    set countNow to count of tracks of destPlaylist
                    set landed to countNow - countBefore
                    set oneByOne to false
                    if landed > 0 then
                        set lastID to persistent ID of track countNow of destPlaylist
                        -- `as list`: a one-track range gives a bare string otherwise
                        set rangeIDs to (persistent ID of tracks pos thru endPos of targetPlaylist) as list
                        set stopAt to 0
                        -- At least `landed` source tracks were processed, so start
                        -- there; that also skips an earlier copy of the same track.
                        -- A track that repeats in the range makes the stop point a
                        -- guess, so only a single match counts.
                        set hits to 0
                        repeat with i from landed to count of rangeIDs
                            if item i of rangeIDs is lastID then
                                if hits is 0 then set stopAt to i
                                set hits to hits + 1
                            end if
                        end repeat
                        if hits > 1 then set stopAt to 0
                        if stopAt is 0 then
                            -- Can't tell where it stopped, and guessing could
                            -- copy tracks twice. Take back what this attempt
                            -- added, then copy the next stretch one track at a
                            -- time, which shows exactly which one is refused.
                            -- (A stretch, not the whole range: single copies
                            -- are slow, and the range copy resumes after it.)
                            repeat with k from countNow to (countBefore + 1) by -1
                                delete track k of destPlaylist
                            end repeat
                            set singleEnd to pos + {_ONE_BY_ONE_STRETCH - 1}
                            if singleEnd > endPos then set singleEnd to endPos
                            repeat with j from pos to singleEnd
                                try
                                    duplicate track j of targetPlaylist to destPlaylist
                                on error
                                    try
                                        set skipped to skipped & linefeed & (name of track j of targetPlaylist)
                                    on error
                                        set skipped to skipped & linefeed & "track " & j
                                    end try
                                end try
                            end repeat
                            set pos to singleEnd + 1
                            set oneByOne to true
                        else
                            set pos to pos + stopAt
                        end if
                    end if
                    if not oneByOne and pos is less than or equal to endPos then
                        try
                            set skipped to skipped & linefeed & (name of track pos of targetPlaylist)
                        on error
                            set skipped to skipped & linefeed & "track " & pos
                        end try
                        set pos to pos + 1
                    end if
                end try
            end repeat
        end if
        return (trackCount as text) & "," & ((count of tracks of destPlaylist) as text) & skipped
    end tell
    """
        success, output = run_applescript(script)
        if not success:
            return False, output
        if output.startswith("ERROR:"):
            return False, output[6:]
        header, *names = output.split("\n")
        try:
            total, copied = (int(n) for n in header.split(","))
        except ValueError:
            return False, f"Unexpected reply from Music.app: {output[:80]}"
        refused.extend(names)
        if first_total is None:
            first_total = total
        elif total != first_total:
            return False, _PLAYLIST_CHANGED
        position += _PLAYLIST_PAGE_SIZE
        if position > total:
            return True, (copied, total, refused)


def create_playlist(name: str, description: str = "") -> tuple[bool, str]:
    """Create a new playlist.

    Args:
        name: Playlist name
        description: Optional description

    Returns:
        Tuple of (success, playlist_id or error)
    """
    safe_name = _escape_for_applescript(name)
    safe_desc = _escape_for_applescript(description)

    if description:
        script = f"""
        tell application "Music"
            set newPlaylist to make new user playlist with properties {{name:"{safe_name}", description:"{safe_desc}"}}
            return persistent ID of newPlaylist
        end tell
        """
    else:
        script = f"""
        tell application "Music"
            set newPlaylist to make new user playlist with properties {{name:"{safe_name}"}}
            return persistent ID of newPlaylist
        end tell
        """
    return run_applescript(script)


# Re-raises only errors where Music itself failed: not running, timed out, Automation denied.
_RETHROW_IF_MUSIC_FAILED = (
    "            on error errMsg number errNum\n"
    "                if errNum is in {-600, -609, -1712, -1743, -10810} then "
    "error errMsg number errNum"
)


def _folder_path_applescript(path: str, *, create_missing: bool) -> str:
    """Generate AppleScript that walks a slash-separated folder path into `targetFolder`.

    e.g. "Summer/Chill/Deep" is the "Deep" folder inside "Chill" inside the top-level
    "Summer". A one-part path prefers a top-level folder but falls back to a nested one
    of that name. A level naming several folders returns an "ERROR:" string, as does a
    missing level unless `create_missing` is set, which creates it.
    """
    parts = [p.strip() for p in path.split("/") if p.strip()]
    if not parts:
        return '        return "ERROR:Empty folder path"'

    # Music has no `folder playlist of <folder>` element, so a child is found by
    # comparing each same-named folder's parent with the folder above it.
    blocks = []
    for depth, part in enumerate(_escape_for_applescript(p) for p in parts):
        find = f"""        set namedFolders to every folder playlist whose name is "{part}"
        set matches to {{}}
"""
        make = f'set targetFolder to make new folder playlist with properties {{name:"{part}"}}'
        if depth == 0:
            find += f"""        repeat with f in namedFolders
            try
                get parent of f
{_RETHROW_IF_MUSIC_FAILED}
                set end of matches to contents of f
            end try
        end repeat"""
            if len(parts) == 1:
                find += """
        if matches is {} then set matches to namedFolders"""
            not_found = f"Folder not found: {part}"
        else:
            find += f"""        set parentFolder to targetFolder
        set parentID to persistent ID of parentFolder
        repeat with f in namedFolders
            try
                if persistent ID of parent of f is parentID then set end of matches to contents of f
{_RETHROW_IF_MUSIC_FAILED}
            end try
        end repeat"""
            # `move <folder> to <folder>` reports success but doesn't stick, so
            # a missing level is made inside its parent directly.
            make = (
                f"set targetFolder to make new folder playlist at parentFolder "
                f'with properties {{name:"{part}"}}'
            )
            not_found = f"Subfolder not found: {part}"
        remedy = "Use its full path or rename one." if len(parts) == 1 else "Rename one."
        refusal = f"folders named {part} match; refusing to pick one. {remedy}"
        missing = make if create_missing else f'return "ERROR:{not_found}"'
        blocks.append(
            f"""{find}
        if (count of matches) > 1 then return "ERROR:" & (count of matches) & " {refusal}"
        if matches is {{}} then
            {missing}
        else
            set targetFolder to item 1 of matches
        end if"""
        )
    script = "\n".join(blocks)
    if len(parts) == 1 and _PERSISTENT_ID_RE.match(parts[0]):
        # A folder's persistent ID, like the playlist inputs; a folder that
        # happens to be named like an ID still resolves by name.
        indented = "\n".join("    " + line if line else line for line in script.split("\n"))
        script = f"""        set targetFolder to missing value
        try
            set targetFolder to first folder playlist whose persistent ID is "{parts[0]}"
        end try
        if targetFolder is missing value then
{indented}
        end if"""
    return script


def _resolve_folder_path_applescript(path: str) -> str:
    """Generate AppleScript that sets `targetFolder` to an existing folder path."""
    return _folder_path_applescript(path, create_missing=False)


def get_folder_tree() -> tuple[bool, str]:
    """The folder hierarchy as indented text, at any depth.

    One script reads every folder and playlist with its parent's persistent ID;
    the tree is built here. Matching parents by name put the playlists of one
    folder under another folder of the same name.
    """
    script = """
    tell application "Music"
        set rows to {}
        set folderIDs to {}
        repeat with f in (every folder playlist)
            set fid to persistent ID of f
            set end of folderIDs to fid
            set pid to ""
            try
                set pid to persistent ID of parent of f
            end try
            set end of rows to "F" & tab & fid & tab & pid & tab & name of f
        end repeat
        repeat with p in ((every user playlist) & (every subscription playlist))
            set ppid to persistent ID of p
            if folderIDs does not contain ppid then
                set pid to ""
                try
                    set pid to persistent ID of parent of p
                end try
                set end of rows to "P" & tab & ppid & tab & pid & tab & name of p
            end if
        end repeat
        -- Rows end with character id 30 (record separator), so a name with
        -- a line break can't split a row.
        set AppleScript's text item delimiters to (character id 30)
        return rows as text
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return success, output

    folders: dict[str, str] = {}
    children: dict[str, list[tuple[str, str, str]]] = {}
    order: list[tuple[str, str, str, str]] = []
    for line in output.split("\x1e"):
        fields = line.split("\t", 3)
        if len(fields) != 4:
            continue
        kind, item_id, parent_id, name = fields
        name = " ".join(name.split("\n")).strip("\r")
        order.append((kind, item_id, parent_id, name))
        if kind == "F":
            folders[item_id] = name
    for kind, item_id, parent_id, name in order:
        # A parent we can't see (shouldn't happen) is treated as top level.
        key = parent_id if parent_id in folders else ""
        children.setdefault(key, []).append((kind, item_id, name))

    out: list[str] = []

    def walk(folder_id: str, depth: int) -> None:
        kids = children.get(folder_id, [])
        pad = "  " * depth
        for kind, _, name in kids:
            if kind == "P":
                out.append(pad + name)
        for kind, item_id, name in kids:
            if kind == "F":
                out.append(f"{pad}[{name}]")
                walk(item_id, depth + 1)

    top = children.get("", [])
    for kind, item_id, name in top:
        if kind == "F":
            out.append(f"[{name}]")
            walk(item_id, 1)
    for kind, _, name in top:
        if kind == "P":
            out.append(name)
    return True, "\n".join(out)


def create_folder_path(path: str) -> tuple[bool, str]:
    """Create a folder path, creating intermediate folders as needed.

    e.g. "Summer/Chill/Deep" creates Summer, then Chill inside it, then Deep inside that.

    Args:
        path: Slash-separated folder path

    Returns:
        Tuple of (success, leaf folder ID or error)
    """
    if not any(p.strip() for p in path.split("/")):
        return False, "Empty folder path"

    script = f"""
    tell application "Music"
{_folder_path_applescript(path, create_missing=True)}
        return persistent ID of targetFolder
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def create_folder(name: str) -> tuple[bool, str]:
    """Create a new folder playlist.

    Args:
        name: Folder name

    Returns:
        Tuple of (success, folder_id or error)
    """
    safe_name = _escape_for_applescript(name)
    script = f"""
    tell application "Music"
        set newFolder to make new folder playlist with properties {{name:"{safe_name}"}}
        return persistent ID of newFolder
    end tell
    """
    return run_applescript(script)


def move_to_folder(item_name: str, folder_path: str) -> tuple[bool, str]:
    """Move a playlist or folder into a folder.

    Args:
        item_name: Name of the playlist or folder to move
        folder_path: Target folder name or slash-separated path (e.g. "Summer/Chill")

    Returns:
        Tuple of (success, message or error)
    """
    safe_item = _escape_for_applescript(item_name)
    script = f"""
    tell application "Music"
{_resolve_folder_path_applescript(folder_path)}
{_unambiguous_playlist_applescript(safe_item)}
        -- Music reports success moving a folder into a folder, but the move
        -- doesn't stick. Refuse rather than claim it worked.
        if class of targetPlaylist is folder playlist then return "ERROR:Music.app can't move a folder into another folder by script. Drag it there in Music.app, or create the folder path you want and move the playlists into it."
        move targetPlaylist to targetFolder
        return "Moved '" & name of targetPlaylist & "' to folder '" & name of targetFolder & "'"
    end tell
    """
    success, output = run_applescript(script)
    ambiguous = _ambiguous_message(output, item_name, "move")
    if ambiguous:
        return False, ambiguous
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def move_to_root(item_name: str) -> tuple[bool, str]:
    """Move a playlist out of its parent folder to the top level.

    Note: Music.app's AppleScript interface does not support moving playlists
    out of folders. This recreates the playlist at root with the same tracks.
    The playlist's persistent ID will change.

    Args:
        item_name: Name of the playlist to move to root

    Returns:
        Tuple of (success, message or error)
    """
    safe_item = _escape_for_applescript(item_name)
    # This is a delete-and-recreate, not a move: the original playlist is
    # deleted and the persistent ID changes. Resolving it by partial match
    # meant move_to_root("Alice") could destroy "Alice & Bob".
    script = f"""
    tell application "Music"
{_unambiguous_playlist_applescript(safe_item)}
        try
            set pParent to parent of targetPlaylist
        on error
            return "ERROR:Playlist is already at top level"
        end try
        set origName to name of targetPlaylist
        set tempName to origName & " _MOVING_"
        set newPlaylist to make new user playlist with properties {{name:tempName}}
        set wanted to count of tracks of targetPlaylist
        repeat with t in tracks of targetPlaylist
            try
                duplicate t to newPlaylist
            end try
        end repeat
        -- Delete the original only if every song made it into the copy.
        set got to count of tracks of newPlaylist
        if got is not wanted then
            delete newPlaylist
            return "ERROR:Music.app copied " & got & " of " & wanted & " songs, so '" & origName & "' was left where it is (nothing lost)."
        end if
        delete targetPlaylist
        set name of newPlaylist to origName
        return "Moved '" & origName & "' to top level (playlist recreated)"
    end tell
    """
    success, output = run_applescript(script)
    ambiguous = _ambiguous_message(output, item_name, "move")
    if ambiguous:
        return False, ambiguous
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def get_playlist_path(playlist_name: str) -> tuple[bool, str]:
    """Get the full folder path of a playlist or folder.

    Args:
        playlist_name: Name of the playlist or folder

    Returns:
        Tuple of (success, slash-separated path or error)
        e.g. "Summer/Chill/Road Trip" or just "Road Trip" if at root
    """
    safe_name = _escape_for_applescript(playlist_name)
    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_name)}
        set pathParts to {{name of targetPlaylist}}
        set current to targetPlaylist
        repeat
            try
                set current to parent of current
                set beginning of pathParts to name of current
            on error
                exit repeat
            end try
        end repeat
        set AppleScript's text item delimiters to "/"
        return pathParts as text
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def delete_folder(folder_path: str) -> tuple[bool, str]:
    """Delete a folder by name or slash-separated path.

    Args:
        folder_path: Folder name or path (e.g. "Summer" or "Summer/Chill")

    Returns:
        Tuple of (success, message or error)
    """
    script = f"""
    tell application "Music"
{_resolve_folder_path_applescript(folder_path)}
        set folderName to name of targetFolder
        delete targetFolder
        return "Deleted folder: " & folderName
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def _unambiguous_playlist_applescript(safe_name: str) -> str:
    """Resolve a playlist for a DESTRUCTIVE operation, refusing ambiguity.

    `_find_playlist_applescript` falls back to `name contains`, which is fine
    for reads but means `delete "Work"` can destroy "Workout". An exact
    (case-insensitive) name wins; otherwise exactly one partial match is
    required. The API rail already behaves this way and lists the candidates
    when it refuses -- this is that contract on the native rail.
    """
    return _id_first(safe_name, _unambiguous_by_name_applescript(safe_name)) + _NOT_BUILT_IN


def _unambiguous_by_name_applescript(safe_name: str) -> str:
    return f"""
        -- Exact beats partial, and that has to hold ACROSS kinds: folders are
        -- not returned by `every user playlist`, so checking them only after
        -- partial user matches would let `delete "Rock"` destroy the playlist
        -- "Rock Classics" while a folder named exactly "Rock" sat there.
        set exactMatches to (every user playlist whose name is "{safe_name}")
        set folderMatches to (every folder playlist whose name is "{safe_name}")
        set exactTotal to (count of exactMatches) + (count of folderMatches)
        if exactTotal > 1 then
            -- Each one's ID, song count and folder, so the caller can pick by ID.
            set candidates to ""
            repeat with p in (exactMatches & folderMatches)
                set pFolder to ""
                try
                    set pFolder to name of parent of p
                end try
                set candidates to candidates & linefeed & (persistent ID of p) & "|||" & (count of tracks of p) & "|||" & pFolder
            end repeat
            return "ERROR:AMBIGUOUS_EXACT:" & exactTotal & ":" & candidates
        else if (count of exactMatches) is 1 then
            set targetPlaylist to item 1 of exactMatches
        else if (count of folderMatches) is 1 then
            set targetPlaylist to item 1 of folderMatches
        else
            set partialMatches to (every user playlist whose name contains "{safe_name}")
            if (count of partialMatches) is 0 then
                return "ERROR:Playlist not found"
            else if (count of partialMatches) is 1 then
                set targetPlaylist to item 1 of partialMatches
            else
                set candidates to ""
                set shown to (count of partialMatches)
                if shown > 10 then set shown to 10
                repeat with i from 1 to shown
                    set candidates to candidates & (name of (item i of partialMatches) as text) & "; "
                end repeat
                return "ERROR:AMBIGUOUS_PL:" & (count of partialMatches) & ":" & candidates
            end if
        end if"""


# Runs after every destructive lookup, by name or by ID. Built-ins like "Music"
# are your whole library: deleting a track from one deletes the song. Folders
# have special kind `folder` and pass.
_NOT_BUILT_IN = """
        set sk to special kind of targetPlaylist
        if sk is not none and sk is not folder then
            return "ERROR:'" & (name of targetPlaylist as text) & "' is a built-in Music.app playlist; refusing to change it."
        end if"""


def _ambiguous_message(output: str, name: str, verb: str) -> Optional[str]:
    """Turn the script's AMBIGUOUS marker into an actionable refusal."""
    if output.startswith("ERROR:AMBIGUOUS_EXACT:"):
        _, _, rest = output.partition("ERROR:AMBIGUOUS_EXACT:")
        count, _, rows = rest.partition(":")
        # Music.app allows duplicate names, so "pass the exact name" is advice
        # the user has already followed. The ID tells them apart.
        picks = []
        for row in filter(None, rows.splitlines()):
            pid, _, more = row.partition("|||")
            songs, _, folder = more.partition("|||")
            where = f"in folder {folder!r}" if folder else "top level"
            picks.append(f"{pid} ({songs} songs, {where})")
        return (
            f"{count} playlists are named exactly {name!r}; refusing to {verb} any of them. "
            f"Pass one's ID instead: {', '.join(picks)}."
        )
    if not output.startswith("ERROR:AMBIGUOUS_PL:"):
        return None
    _, _, rest = output.partition("ERROR:AMBIGUOUS_PL:")
    count, _, candidates = rest.partition(":")
    return (
        f"{count} playlists match {name!r} — refusing to {verb} any of them. "
        f"Matches: {candidates.strip().rstrip(';')}. Pass the exact name."
    )


def delete_playlist(playlist_name: str) -> tuple[bool, str]:
    """Delete a playlist by name.

    Args:
        playlist_name: Name of the playlist to delete

    Returns:
        Tuple of (success, message or error)
    """
    safe_name = _escape_for_applescript(playlist_name)
    script = f"""
    tell application "Music"
{_unambiguous_playlist_applescript(safe_name)}
        set playlistName to name of targetPlaylist
        delete targetPlaylist
        return "Deleted playlist: " & playlistName
    end tell
    """
    success, output = run_applescript(script)
    ambiguous = _ambiguous_message(output, playlist_name, "delete")
    if ambiguous:
        return False, ambiguous
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def rename_playlist(playlist_name: str, new_name: str) -> tuple[bool, str]:
    """Rename a playlist.

    Args:
        playlist_name: Current name of the playlist
        new_name: New name for the playlist

    Returns:
        Tuple of (success, message or error)
    """
    safe_old = _escape_for_applescript(playlist_name)
    safe_new = _escape_for_applescript(new_name)
    script = f"""
    tell application "Music"
{_unambiguous_playlist_applescript(safe_old)}
        set oldName to name of targetPlaylist
        set name of targetPlaylist to "{safe_new}"
        return "Renamed: " & oldName & " → {safe_new}"
    end tell
    """
    success, output = run_applescript(script)
    ambiguous = _ambiguous_message(output, playlist_name, "rename")
    if ambiguous:
        return False, ambiguous
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def track_exists_in_playlist(
    playlist_name: str, track_name: str, artist: Optional[str] = None
) -> tuple[bool, bool | str]:
    """Quick check if a track exists in a playlist.

    Args:
        playlist_name: Playlist to check
        track_name: Track name to look for
        artist: Optional artist to match

    Returns:
        Tuple of (success, exists: bool | error: str)
        On success, second element is True/False for exists.
        On failure, second element is error message.
    """
    safe_playlist = _escape_for_applescript(playlist_name)
    name_clause = _name_contains_clause(track_name)

    if artist:
        safe_artist = _escape_for_applescript(artist)
        track_filter = f'whose {name_clause} and artist contains "{safe_artist}"'
    else:
        track_filter = f"whose {name_clause}"

    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_playlist)}
        set matchingTracks to (every track of targetPlaylist {track_filter})
        if (count of matchingTracks) > 0 then
            return "FOUND:" & name of (item 1 of matchingTracks) & " - " & artist of (item 1 of matchingTracks)
        else
            return "NOT_FOUND"
        end if
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output
    if output.startswith("ERROR:"):
        return False, output[6:]
    if output.startswith("FOUND:"):
        return True, output[6:]  # Return the matched track info
    return True, False  # NOT_FOUND


_FOUND_TRACK_FIELDS = ("id", "name", "artist", "album", "disc", "track", "milliseconds")


def find_tracks(
    track_name: str = "",
    artist: str = "",
    playlist_name: Optional[str] = None,
    track_id: Optional[str] = None,
) -> tuple[bool, Any]:
    """Every track whose title and artist contain these, in a playlist or the library.

    Args:
        track_name: Track name to look for (partial match)
        artist: Artist to look for (partial match); empty matches any
        playlist_name: Playlist to look in; None looks in the library
        track_id: Optional persistent ID (exact match, overrides name/artist)

    Returns:
        (True, rows), each {id, name, artist, album, disc, track, milliseconds}
        with the persistent ID as id and 0 for an unset number, or (False, error).
    """
    if playlist_name is None:
        find_playlist = "        set targetPlaylist to library playlist 1"
    else:
        find_playlist = _find_playlist_applescript(_escape_for_applescript(playlist_name))
    track_filter = _track_filter_clause(track_name, artist, track_id)
    if track_filter is None:
        return False, "Must provide track_name or track_id"
    script = f"""
    tell application "Music"
{find_playlist}
        set us to (character id 31)
        set rows to {{}}
        repeat with t in (every track of targetPlaylist {track_filter})
            try
                set ms to ((duration of t) * 1000) as integer
            on error
                set ms to 0
            end try
            set who to (persistent ID of t) & us & (name of t) & us & (artist of t)
            set what to (album of t) & us & (disc number of t) & us & (track number of t)
            set end of rows to who & us & what & us & ms
        end repeat
        set AppleScript's text item delimiters to (character id 30)
        return rows as text
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output
    if output.startswith("ERROR:"):
        return False, output[6:]
    rows = []
    for line in filter(None, output.split("\x1e")):
        fields = line.split("\x1f")
        if len(fields) != len(_FOUND_TRACK_FIELDS):
            return False, f"Unexpected reply from Music.app: {line[:80]}"
        row: dict[str, Any] = dict(zip(_FOUND_TRACK_FIELDS, fields))
        for number in ("disc", "track", "milliseconds"):
            row[number] = int(row[number])
        rows.append(row)
    return True, rows


def add_track_to_playlist(
    playlist_name: str,
    track_name: str,
    artist: Optional[str] = None,
    album: Optional[str] = None,
    track_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Add a track from library to a playlist.

    Args:
        playlist_name: Target playlist name
        track_name: Name of the track to add (partial match supported)
        artist: Optional artist name to disambiguate (prefers exact match, falls back to contains)
        album: Optional album name to disambiguate (partial match supported)
        track_id: Optional persistent ID (exact match, overrides name/artist/album)

    Returns:
        Tuple of (success, message or error)
    """
    safe_playlist = _escape_for_applescript(playlist_name)
    safe_track = _escape_for_applescript(track_name)

    # Primary query uses `artist is` (exact); fallback (when artist is given)
    # relaxes to `artist contains` so partial matches still resolve.
    name_clause = _name_contains_clause(track_name)
    conditions = [name_clause]
    if artist:
        safe_artist = _escape_for_applescript(artist)
        conditions.append(f'artist is "{safe_artist}"')
    if album:
        safe_album = _escape_for_applescript(album)
        conditions.append(f'album contains "{safe_album}"')

    track_query = f'first track of library playlist 1 whose {" and ".join(conditions)}'
    if track_id:
        by_id = _track_filter_clause(track_id=track_id)
        track_query = f"first track of library playlist 1 {by_id}"

    fallback_query = None
    if artist and not track_id:
        fallback_conditions = [name_clause, f'artist contains "{safe_artist}"']
        if album:
            fallback_conditions.append(f'album contains "{safe_album}"')
        fallback_query = (
            f'first track of library playlist 1 whose {" and ".join(fallback_conditions)}'
        )

    if fallback_query:
        script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_playlist)}
        try
            set targetTrack to {track_query}
        on error
            try
                set targetTrack to {fallback_query}
            on error
                return "ERROR:Track not found: {safe_track}"
            end try
        end try
        duplicate targetTrack to targetPlaylist
        return "Added " & name of targetTrack & " (" & album of targetTrack & ") by " & artist of targetTrack & " to " & name of targetPlaylist
    end tell
    """
    else:
        script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_playlist)}
        try
            set targetTrack to {track_query}
        on error
            return "ERROR:Track not found: {safe_track}"
        end try
        duplicate targetTrack to targetPlaylist
        return "Added " & name of targetTrack & " (" & album of targetTrack & ") by " & artist of targetTrack & " to " & name of targetPlaylist
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def remove_track_from_playlist(
    playlist_name: str,
    track_name: str = "",
    artist: Optional[str] = None,
    track_id: Optional[str] = None,
) -> tuple[bool, str]:
    """Remove a track from a playlist (not from library).

    Args:
        playlist_name: Playlist to remove from
        track_name: Name of the track to remove (partial match supported)
        artist: Optional artist name to disambiguate (partial match)
        track_id: Optional persistent ID (exact match, overrides name/artist)

    Returns:
        Tuple of (success, message or error)
    """
    safe_playlist = _escape_for_applescript(playlist_name)
    track_filter = _track_filter_clause(track_name, artist, track_id)
    if track_filter is None:
        return False, "Must provide track_name or track_id"

    # Same hazard as remove_from_library, doubled: the playlist was resolved by
    # partial match too, so an ambiguous call could delete the wrong track from
    # the wrong playlist. Resolve the playlist exactly, then enumerate.
    exact_filter = _exact_track_filter_clause(track_name, artist, track_id)
    script = f"""
    tell application "Music"
{_unambiguous_playlist_applescript(safe_playlist)}
        set matches to (every track of targetPlaylist {track_filter})
        set matchCount to (count of matches)
        if matchCount is 0 then return "ERROR:Track not found in playlist"

        set targetTrack to missing value
        if matchCount is 1 then
            set targetTrack to item 1 of matches
        else
            set exacts to (every track of targetPlaylist {exact_filter})
            if (count of exacts) is 1 then set targetTrack to item 1 of exacts
        end if

        if targetTrack is missing value then
            set candidates to ""
            set shown to matchCount
            if shown > 10 then set shown to 10
            repeat with i from 1 to shown
                set t to item i of matches
                set candidates to candidates & (name of t as text) & " - " & (artist of t as text) & "; "
            end repeat
            return "ERROR:AMBIGUOUS:" & matchCount & ":" & candidates
        end if

        set trackName to name of targetTrack
        set trackArtist to artist of targetTrack
        delete targetTrack
        return "Removed " & trackName & " by " & trackArtist & " from {safe_playlist}"
    end tell
    """
    success, output = run_applescript(script)
    playlist_ambiguous = _ambiguous_message(output, playlist_name, "remove tracks from")
    if playlist_ambiguous:
        return False, playlist_ambiguous
    if output.startswith("ERROR:AMBIGUOUS:"):
        _, _, rest = output.partition("ERROR:AMBIGUOUS:")
        count, _, candidates = rest.partition(":")
        return False, (
            f"{count} tracks in {playlist_name!r} match {track_name!r} — refusing to remove any. "
            f"Matches: {candidates.strip().rstrip(';')}. Pass the exact title or use track_id."
        )
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def remove_from_library(
    track_name: str = "", artist: Optional[str] = None, track_id: Optional[str] = None
) -> tuple[bool, str]:
    """Remove a track from the library entirely.

    Args:
        track_name: Name of the track to remove (partial match)
        artist: Optional artist name to disambiguate (partial match)
        track_id: Optional persistent ID (exact match, overrides name/artist)

    Returns:
        Tuple of (success, message or error)
    """
    track_filter = _track_filter_clause(track_name, artist, track_id)
    if track_filter is None:
        return False, "Must provide track_name or track_id"

    # Deleting from the library is irreversible and the filter is a SUBSTRING
    # match, so `first track whose name contains "Love"` deletes whichever track
    # happens to sort first. Enumerate, and act only when the target is
    # unambiguous: an exact (case-insensitive) title match wins, otherwise a
    # single substring match is required. The API rail already refuses ambiguous
    # deletes and lists the candidates; this gives the native rail the same
    # contract.
    exact_filter = _exact_track_filter_clause(track_name, artist, track_id)
    script = f"""
    tell application "Music"
        set matches to (every track of library playlist 1 {track_filter})
        set matchCount to (count of matches)
        if matchCount is 0 then return "ERROR:Track not found in library"

        set targetTrack to missing value
        if matchCount is 1 then
            set targetTrack to item 1 of matches
        else
            -- An exact title match disambiguates; AppleScript's `is` on text
            -- ignores case unless `considering case` is requested.
            set exacts to (every track of library playlist 1 {exact_filter})
            if (count of exacts) is 1 then set targetTrack to item 1 of exacts
        end if

        if targetTrack is missing value then
            set candidates to ""
            set shown to matchCount
            if shown > 10 then set shown to 10
            repeat with i from 1 to shown
                set t to item i of matches
                set candidates to candidates & (name of t as text) & " - " & (artist of t as text) & "; "
            end repeat
            return "ERROR:AMBIGUOUS:" & matchCount & ":" & candidates
        end if

        set trackName to name of targetTrack
        set trackArtist to artist of targetTrack
        delete targetTrack
        return "Removed from library: " & trackName & " by " & trackArtist
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:AMBIGUOUS:"):
        _, _, rest = output.partition("ERROR:AMBIGUOUS:")
        count, _, candidates = rest.partition(":")
        return False, (
            f"{count} library tracks match {track_name!r} — refusing to delete any of them. "
            f"Matches: {candidates.strip().rstrip(';')}. "
            "Pass the exact title, add artist=, or use track_id for an exact match."
        )
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def search_playlist(playlist_name: str, query: str) -> tuple[bool, list[dict]]:
    """Search for tracks in a playlist using native AppleScript search.

    Uses Music app's native search (same as typing in search field).
    Much faster than manually iterating through all tracks.

    Args:
        playlist_name: Name of the playlist to search
        query: Search term (matches name, artist, album, etc.)

    Returns:
        Tuple of (success, list of matching tracks or error message)
    """
    safe_name = _escape_for_applescript(playlist_name)
    safe_query = _escape_for_applescript(query)

    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_name)}
        set foundTracks to search targetPlaylist for "{safe_query}"
        set output to ""
        repeat with t in foundTracks
            try
                set trackName to name of t
                set trackArtist to artist of t
                set trackAlbum to album of t
                set trackId to persistent ID of t
                try
                    set trackExplicit to explicit of t
                on error
                    set trackExplicit to "unknown"
                end try
                set output to output & trackName & "|||" & trackArtist & "|||" & trackAlbum & "|||" & trackId & "|||" & trackExplicit & "\\n"
            on error
                -- skip inaccessible tracks (broken file references, error -1728)
            end try
        end repeat
        return output
    end tell
    """
    success, output = run_applescript(script)

    if not success:
        return False, output

    if output.startswith("ERROR:"):
        return False, output[6:]

    # Parse results
    tracks = []
    for line in output.strip().split("\n"):
        if not line:
            continue
        parts = line.split("|||")
        if len(parts) >= 4:
            # Parse explicit field (added in 5th position)
            explicit = "Unknown"
            if len(parts) >= 5:
                explicit = _parse_explicit(parts[4])

            tracks.append(
                {
                    "name": parts[0],
                    "artist": parts[1],
                    "album": parts[2],
                    "id": parts[3],
                    "explicit": explicit,
                }
            )

    return True, tracks


def download_tracks(track_ids: str = "", playlist_name: str = "") -> tuple[bool, str]:
    """Download cloud tracks or playlist for offline playback.

    Args:
        track_ids: Comma-separated persistent IDs to download
        playlist_name: Name of playlist to download all tracks from

    Returns:
        Tuple of (success, message or error)
    """
    if track_ids and playlist_name:
        return False, "Error: Provide either track_ids or playlist_name, not both"
    if not track_ids and not playlist_name:
        return False, "Error: Provide track_ids or playlist_name"

    if playlist_name:
        # Download entire playlist
        safe_name = _escape_for_applescript(playlist_name)
        script = f"""
        tell application "Music"
{_find_playlist_applescript(safe_name)}
            download targetPlaylist
            return "Downloading playlist: " & name of targetPlaylist
        end tell
        """
    else:
        # Download individual tracks by ID
        ids = [tid.strip() for tid in track_ids.split(",") if tid.strip()]
        if not ids:
            return False, "Error: No valid track IDs provided"

        # Build AppleScript to download each track
        download_cmds = []
        for track_id in ids:
            safe_id = _escape_for_applescript(track_id)
            download_cmds.append(
                f'download (first track of library playlist 1 whose persistent ID is "{safe_id}")'
            )

        script = f"""
        tell application "Music"
            {chr(10).join(f"            {cmd}" for cmd in download_cmds)}
            return "Downloading {len(ids)} track(s)"
        end tell
        """

    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def play_playlist(playlist_name: str, shuffle: bool = False) -> tuple[bool, str]:
    """Start playing a playlist.

    Args:
        playlist_name: Name of the playlist to play
        shuffle: Whether to shuffle the playlist

    Returns:
        Tuple of (success, message or error)
    """
    safe_name = _escape_for_applescript(playlist_name)
    shuffle_cmd = "set shuffle enabled to true" if shuffle else "set shuffle enabled to false"

    script = f"""
    tell application "Music"
{_find_playlist_applescript(safe_name)}
        {shuffle_cmd}
        play targetPlaylist
        return "Now playing: " & name of targetPlaylist
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def find_library_track(name: str, artist: str = "") -> tuple[bool, str]:
    """Direct lookup of a library track by name (+ optional artist), via the
    Music object model.

    Unlike :func:`search_library` (which runs Music's native ``search`` command
    and depends on the search index), this is a ``whose name contains`` object
    query, so it finds a track the instant it lands in the library — without
    waiting for the index to update after a UI add. Used to verify add-to-library
    succeeded. Apostrophe/quote-robust via :func:`_name_contains_clause`.

    Returns (True, "name|||artist") on a match, else (False, "").
    """
    if not name.strip():
        return False, ""
    cond = _name_contains_clause(name)
    if artist:
        cond = f'{cond} and artist contains "{_escape_for_applescript(artist)}"'
    ok, out = run_applescript(
        f"""
    tell application "Music"
        try
            set t to (first track of library playlist 1 whose {cond})
            return (name of t) & "|||" & (artist of t)
        on error
            return "NOT_FOUND"
        end try
    end tell"""
    )
    if ok and "|||" in out.strip():
        return True, out.strip()
    return False, ""


def play_track(track_name: str, artist: Optional[str] = None) -> tuple[bool, str]:
    """Play a specific track from library.

    Args:
        track_name: Name of the track to play
        artist: Optional artist name to disambiguate

    Returns:
        Tuple of (success, message or error)
    """
    track_resolve = _resolve_library_track_applescript(track_name, artist)

    script = f"""
    tell application "Music"
{track_resolve}
        play targetTrack
        set wanted to (name of targetTrack) & " by " & (artist of targetTrack)
        repeat 15 times
            try
                if persistent ID of current track is persistent ID of targetTrack then
                    return "Now playing: " & wanted
                end if
            end try
            delay 0.2
        end repeat
        return "PENDING:" & wanted
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    if output.startswith("PENDING:"):
        return True, (
            f"Asked Music to play {output[8:]}, but it hasn't switched to it yet. "
            "Check with playback(action='now_playing')."
        )
    return success, output


_HOSTNAME_RE = re.compile(r"^[a-z0-9.-]+$")


def open_catalog_song(song_url: str) -> tuple[bool, str]:
    """Open a catalog song's page in the Music app (does not start playback).

    AppleScript has no verb to play a non-library catalog track, but the page
    can be deep-linked and then played via UI automation — see
    ``open_catalog_and_play``. This function only reveals the page.

    Args:
        song_url: The song URL from Apple Music API (https://music.apple.com/...)

    Returns:
        Tuple of (success, message or error)
    """
    import subprocess

    # Validate URL format - must be an Apple Music URL
    if not song_url or not isinstance(song_url, str):
        return False, "Invalid URL: empty or not a string"

    # Validate by HOST, never by prefix. A `startswith` check accepts
    # "https://music.apple.com.attacker.tld/..." (suffix host) and
    # "https://music.apple.com@attacker.tld/..." (the real host is the part
    # after the @), and this value is handed to `open`, which will launch a
    # browser at whatever it names. Track and playlist titles are
    # attacker-influenceable text that reaches the model, so a URL-open
    # primitive here is an outbound channel, not just a bad link.
    # browser.py and safari_player.py already gate on hostname; this is the
    # same check applied to the native rail.
    scheme, _, rest = song_url.partition("://")
    scheme = scheme.lower()
    if not rest or scheme not in ("music", "https"):
        return False, f"Invalid URL format: {song_url}"

    # A backslash is not an authority delimiter to urlparse but IS normalised to
    # "/" by browsers and the WHATWG URL parser, so "evil.tld\.music.apple.com"
    # parses with a host that passes a suffix test here and then resolves to
    # evil.tld once `open` hands it to a browser. Reject it before parsing.
    if "\\" in rest:
        return False, f"Not an Apple Music URL: {song_url}"

    try:
        host = (urlparse(f"https://{rest}").hostname or "").lower()
    except ValueError:
        # e.g. "https://[evil" -> "Invalid IPv6 URL". This function's contract
        # is (ok, message); it must not raise out of a rejection path.
        return False, f"Invalid URL format: {song_url}"

    # Hostnames are letters, digits, dots and hyphens. Anything else means the
    # authority is not what it appears to be, so refuse rather than reason about
    # which parser wins.
    if not host or not _HOSTNAME_RE.match(host):
        return False, f"Not an Apple Music URL: {song_url}"
    if host != "music.apple.com" and not host.endswith(".music.apple.com"):
        return False, f"Not an Apple Music URL: {song_url}"

    # Rebuild both schemes from the validated remainder rather than string
    # replacement, so the host that was checked is the host that is opened.
    music_url = f"music://{rest}"
    https_url = f"https://{rest}"

    # Try music:// scheme first - opens directly in Music app
    try:
        subprocess.run(["open", music_url], check=True, capture_output=True)
        return True, "Opened in Music"
    except subprocess.CalledProcessError:
        pass

    # Fallback: https:// opens in browser which redirects to Music
    try:
        subprocess.run(["open", https_url], check=True, capture_output=True)
        return True, "Opened via browser"
    except subprocess.CalledProcessError:
        return False, f"Failed to open: {song_url}"


# =============================================================================
# UI Path Constants
# =============================================================================
# Centralized UI element paths for Music.app System Events automation.
# These paths are used by multiple functions to interact with the Music UI.

_SCROLL_AREA = 'scroll area 2 of splitter group 1 of window "Music"'

# macOS 15: search field lives in the sidebar outline hierarchy
# macOS 26 (Tahoe): search field moved to the window toolbar group
_SEARCH_FIELD_SIDEBAR = (
    "text field 1 of UI element 1 of row 1 of outline 1"
    ' of scroll area 1 of splitter group 1 of window "Music"'
)
_SEARCH_FIELD_TOOLBAR = 'text field 1 of group 1 of toolbar 1 of window "Music"'
# macOS 26 build variant: some builds put the text field directly under the
# toolbar with no wrapping group element.
_SEARCH_FIELD_TOOLBAR_FLAT = 'text field 1 of toolbar 1 of window "Music"'

_search_field_cache: str | None = None


def _get_search_field() -> str:
    """Return the correct search field path for the running Music.app version.

    macOS 15: toolbar search field is always visible — probe succeeds immediately.
    macOS 26: search field only appears in the toolbar after the Search sidebar
    item is clicked, so we navigate there on a probe miss before retrying.

    Tries multiple toolbar element-path variants (some macOS 26 builds skip
    the wrapping `group 1`), then falls back to the sidebar layout. Only
    caches when a toolbar path is confirmed — never caches the sidebar
    fallback so a transient cold-start miss won't permanently pin the wrong
    path.
    """
    global _search_field_cache
    if _search_field_cache is not None:
        return _search_field_cache

    def _probe() -> str | None:
        """Return the first toolbar variant that exists, or None."""
        ok, result = run_applescript(
            f"""
tell application "System Events"
    tell process "Music"
        if exists ({_SEARCH_FIELD_TOOLBAR}) then
            return "grouped"
        end if
        if exists ({_SEARCH_FIELD_TOOLBAR_FLAT}) then
            return "flat"
        end if
        return "none"
    end tell
end tell"""
        )
        if not ok:
            return None
        kind = result.strip()
        if kind == "grouped":
            return _SEARCH_FIELD_TOOLBAR
        if kind == "flat":
            return _SEARCH_FIELD_TOOLBAR_FLAT
        return None

    found = _probe()
    if found:
        _search_field_cache = found
        return found

    # Toolbar search field not yet visible — send Cmd+F to activate search mode.
    # On macOS 26, Cmd+F from the Search view activates the toolbar text field.
    run_applescript(
        """
tell application "System Events"
    tell process "Music"
        try
            if frontmost then keystroke "f" using command down
            delay 0.5
        end try
    end tell
end tell"""
    )

    found = _probe()
    if found:
        _search_field_cache = found
        return found

    # Neither probe succeeded — return sidebar path without caching so the next
    # call retries (handles transient Music.app startup / accessibility timing).
    return _SEARCH_FIELD_SIDEBAR


_GITHUB_ISSUES = "https://github.com/epheterson/applemusic-mcp/issues"


def _classify_as_error(error_text: str) -> str:
    """Map a raw AppleScript error string to a human-readable, actionable message."""
    if "-1743" in error_text:
        return (
            "Automation permission not granted. Open System Settings → Privacy & Security → "
            "Automation and turn on System Events and Music under your terminal/MCP host."
        )
    if "assistive access" in error_text:
        pane = macperms.ui_permission()
        return (
            f"{pane} permission not granted. Open System Settings → Privacy & Security → "
            f"{pane} and enable your terminal/MCP host."
        )
    if "-1728" in error_text:
        return (
            f"Music.app UI element not found — the layout may have changed after a macOS "
            f"update. Please file a bug at {_GITHUB_ISSUES} with your macOS version and "
            f"Music.app version."
        )
    snippet = error_text.strip()[:100]
    return (
        f"Unexpected UI automation error: {snippet}. "
        f"If this persists, please file a bug at {_GITHUB_ISSUES}."
    )


def is_screen_locked() -> Optional[bool]:
    """Whether the login session's screen is locked / not on the active console.

    UI automation fundamentally cannot work on a locked screen: the window
    server stops vending app windows, so System Events reports zero windows,
    the AX tree collapses, menu items go disabled, and window captures come
    back blank. Detecting this up front turns those confusing, flaky, hang-prone
    symptoms into one clear, actionable error.

    Uses Quartz ``CGSessionCopyCurrentDictionary`` — the canonical, instant
    signal (``CGSSessionScreenIsLocked``), far more reliable than probing the
    loginwindow process via AppleScript (which the old heuristic did and which
    breaks across macOS versions).

    Returns True if locked / fast-user-switched away / no GUI session,
    False if unlocked and on-console, and None if Quartz isn't available
    (caller should fall back to a heuristic rather than assume either way).
    """
    try:
        import Quartz
    except Exception:
        return None
    d = Quartz.CGSessionCopyCurrentDictionary()
    if not d:
        # No GUI session dictionary at all — not an automatable desktop.
        return True
    if d.get("CGSSessionScreenIsLocked", 0):
        return True
    # Session exists but isn't the active console session (fast-user-switched
    # to another login) — UI automation would target a background session.
    on_console = d.get("kCGSSessionOnConsoleKey", 1)
    return not on_console


def check_ui_accessible() -> tuple[bool, str]:
    """Check whether Music.app's UI windows are accessible via System Events.

    Returns (True, "") when UI automation can proceed. Returns (False, reason)
    with a concrete, actionable explanation when it cannot — distinguishing
    locked screen from missing Accessibility permission from no open window.
    """
    # Cleanest signal first: a locked / inactive session can't be automated at
    # all, and probing it via AppleScript just produces misleading errors.
    if is_screen_locked() is True:
        return False, (
            "Screen is locked (or no active desktop session). UI automation "
            "requires the Mac to be unlocked and logged in on the active "
            "display. Unlock the screen and try again."
        )
    ok, result = run_applescript(
        'tell application "System Events" to tell process "Music" to return count of windows'
    )
    if not ok:
        return False, _classify_as_error(result)
    if result.strip() != "0":
        return True, ""
    # No visible windows — best-effort check for locked screen via loginwindow.
    # On macOS 10–15 the lock screen runs as a window of the loginwindow process.
    # On macOS 26+ this may live elsewhere (e.g., ScreenSaver.engine) — if the
    # heuristic misses, the user just gets the generic "no visible windows"
    # message instead of "screen is locked", which is degraded but not wrong.
    ok2, lock_result = run_applescript(
        'tell application "System Events" to tell process "loginwindow" '
        "to return (count of windows) > 0"
    )
    if ok2 and lock_result.strip() == "true":
        return False, (
            "Music.app window not accessible — screen is locked. "
            "UI automation requires an unlocked screen."
        )
    return False, "Music.app has no visible windows. Open Music.app or unminimize its window."


def _check_playing() -> bool:
    """Check if Music is currently playing."""
    ok, state = run_applescript('tell application "Music" to get player state')
    return ok and state.strip() == "playing"


def _playback_fingerprint() -> str:
    """What is playing right now, as a comparable string.

    "Is it playing?" is not enough to prove an activation worked: if Music was
    already playing something, every strategy looks successful while doing
    nothing. Pair the state with the current track so we can require an
    observed CHANGE instead.
    """
    # `st` is NOT available as a variable name: AppleScript reserves it as an
    # ordinal suffix (as in "1st"), so `set st to ...` is a syntax error. It
    # parses on some versions and not others, which is the worst kind of trap —
    # here it failed only on Music 1.5, where the unreadable fingerprint made
    # every activation strategy look like a no-op.
    ok, res = run_applescript(
        """
tell application "Music"
    set pstate to (player state as text)
    try
        return pstate & "|" & (persistent ID of current track)
    on error
        return pstate & "|none"
    end try
end tell"""
    )
    if not ok:
        # Returning a placeholder would make every before/after comparison
        # equal, i.e. silently report that nothing ever works.
        return ""
    return res.strip()


# Where the header controls live has already moved once (macOS 26 wrapped the
# album header in an AXUnknown), so find the button by SEARCHING the tree for
# its name rather than by a fixed path. The known paths stay as a fallback.
#
# The walk is iterative on purpose. A recursive AppleScript handler does not
# work here: handlers do not inherit the caller's `tell` context, so the
# element references resolve in the wrong scope and every lookup silently
# returns nothing — which reads exactly like "button not present".
_HEADER_BUTTON_PATHS = (
    'button "{name}" of UI element 1 of list 1 of list 1 of {sa}',
    'button "{name}" of group 1 of {sa}',
)

_MAX_HEADER_DEPTH = 8


def _header_button_lookup(button_name: str, tail: str) -> str:
    """Build a script that binds `b` to the header button, then runs `tail`.

    Search first, fixed paths second. `contents of` is required on the loop
    variables: they are references, and passing one on without dereferencing
    is the other way this search quietly finds nothing.
    """
    fallbacks = "\n".join(
        f"""        if b is missing value then
            try
                set b to {path.format(name=button_name, sa="sa")}
            end try
        end if"""
        for path in _HEADER_BUTTON_PATHS
    )
    return f"""
tell application "System Events"
    tell process "Music"
        set sa to {_SCROLL_AREA}
        set b to missing value

        set theQueue to {{sa}}
        set depth to 0
        repeat while (count of theQueue) > 0 and depth < {_MAX_HEADER_DEPTH} and b is missing value
            set nextLevel to {{}}
            repeat with node in theQueue
                try
                    set kids to UI elements of (contents of node)
                on error
                    set kids to {{}}
                end try
                repeat with k in kids
                    set kk to contents of k
                    try
                        if (role of kk as text) is "AXButton" and ¬
                           ((name of kk as text) is "{button_name}" or ¬
                            (description of kk as text) is "{button_name}") then
                            set b to kk
                            exit repeat
                        end if
                    end try
                    set end of nextLevel to kk
                end repeat
                if b is not missing value then exit repeat
            end repeat
            set theQueue to nextLevel
            set depth to depth + 1
        end repeat

{fallbacks}
        if b is missing value then return "NOT_FOUND"
{tail}
    end tell
end tell"""


def _find_header_button(button_name: str) -> tuple[bool, str]:
    """Return "x,y" for the centre of a header button."""
    ok, res = run_applescript(
        _header_button_lookup(
            button_name,
            """        set p to position of b
        set z to size of b
        return (((item 1 of p) + (item 1 of z) / 2) as text) & "," & ¬
               (((item 2 of p) + (item 2 of z) / 2) as text)""",
        )
    )
    return (ok and bool(res) and res.strip() != "NOT_FOUND"), res.strip()


def _press_button_axpress(button_name: str, _center: str) -> bool:
    """Activate via the accessibility API. Works on Music 26, no-ops on 1.5."""
    ok, res = run_applescript(
        _header_button_lookup(button_name, '        click b\n        return "PRESSED"')
    )
    return ok and res.strip() == "PRESSED"


def _press_button_coregraphics(_button_name: str, center: str) -> bool:
    """Activate with a real mouse event. Works on Music 1.5, no-ops on 26."""
    try:
        cx, cy = (float(v) for v in center.split(","))
    except ValueError:
        return False
    return _jxa_mouse_click(cx, cy)


# Ordered cheapest/most-supported first. Each returns "did I manage to fire
# something", never "did playback start" -- that is decided by observation.
_ACTIVATIONS = (
    ("AXPress", _press_button_axpress),
    ("click", _press_button_coregraphics),
)

# Remembering the winner keeps the common case to one attempt. It is only ever
# a hint: every attempt is still verified, so a stale hint costs one retry.
_activation_hint: Optional[str] = None


def _click_play_or_shuffle(shuffle: bool = False) -> tuple[bool, str]:
    """Start playback from the page header, whichever way this Music build wants.

    Which activation works is a property of the Music version and has already
    inverted once:

      Music 1.5 (macOS 15)  AXPress silently no-ops; a real mouse event works.
      Music 26  (macOS 26)  the header was rebuilt; AXPress works and the
                            synthetic click no-ops.

    Both report success either way, so neither return value is evidence. We try
    each in turn and believe only an observed change in what is playing.
    """
    global _activation_hint
    button_name = "Shuffle" if shuffle else "Play"
    mode = "shuffling" if shuffle else "playing"

    _ensure_music_frontmost()
    found, center = _find_header_button(button_name)
    if not found:
        return False, f"Could not find {button_name} button"

    before = _playback_fingerprint()
    if not before:
        return False, "Could not read player state to verify playback"
    order = sorted(_ACTIVATIONS, key=lambda a: a[0] != _activation_hint)
    tried = []
    for label, activate in order:
        tried.append(label)
        if not activate(button_name, center):
            continue
        time.sleep(1)
        after = _playback_fingerprint()
        # Require a CHANGE. Music already playing something else would make
        # "is it playing?" true for a strategy that did nothing at all.
        if after and after != before and after.startswith("playing"):
            _activation_hint = label
            return True, f"Playing ({mode} via {label})"

    return False, (
        f"Found the {button_name} button but nothing started playing "
        f"(tried: {', '.join(tried)})"
    )


def _ensure_music_frontmost() -> None:
    """Bring Music.app to the foreground with a visible main-library window.

    Recovers from three observed states: process not running, zero windows
    (user closed the last one; background playback keeps the process alive),
    and window-without-splitter-group (song-detail/album page where UI
    primitives that hardcode ``splitter group 1 of window 1`` fail with
    "Can't get splitter group 1 of window Music of").
    """
    try:
        subprocess.run(["open", "-a", "Music"], check=False, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        pass
    # Cold launches can take 1-3s before the Music process exists.
    for _ in range(20):
        try:
            r = subprocess.run(
                ["pgrep", "-x", "-U", str(os.getuid()), "Music"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if r.returncode == 0:
                break
        except (subprocess.TimeoutExpired, OSError):
            pass
        time.sleep(0.15)

    run_applescript(
        """
tell application "Music" to activate
delay 0.5
tell application "System Events"
    tell process "Music"
        set frontmost to true
        delay 0.3
        set needsRestore to false
        if (count of windows) is 0 then
            set needsRestore to true
        else
            try
                get splitter group 1 of window 1
            on error
                set needsRestore to true
            end try
        end if
        if needsRestore then
            try
                click menu item "Music" of menu "Window" of menu bar 1
            end try
            delay 1
            try
                get splitter group 1 of window 1
            on error
                if frontmost then keystroke "1" using command down
                delay 1
            end try
        end if
    end tell
end tell"""
    )


def _post_mouse(events: str) -> bool:
    """Post CoreGraphics mouse events (JXA) if Music is in front.

    Real mouse events trigger what AppleScript's ``click`` can't: hover effects,
    double-clicks, and controls that ignore AXPress. Returns True if they were sent;
    raises FocusLost if another app stayed in front.
    """
    if _ui_denied("Moving or clicking the mouse"):
        return False
    script = f'''ObjC.import("CoreGraphics");
ObjC.import("AppKit");
function run() {{
var front = $.NSWorkspace.sharedWorkspace.frontmostApplication;
if (front.isNil() || front.bundleIdentifier.js !== "com.apple.Music") return "{_NOT_IN_FRONT}";
{events}
return "ok";
}}'''

    def post() -> tuple[bool, str]:
        try:
            result = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", script],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return result.returncode == 0, result.stdout or ""
        except Exception:
            return False, ""

    return _with_music_in_front(post)[0]


def _jxa_mouse_move(x: float, y: float) -> bool:
    """Move the mouse cursor, which reveals hover-only controls (like the per-track
    play checkbox)."""
    # 0.05s lets the OS commit the CGEvent before osascript exits.
    return _post_mouse(f"""var p = $.CGPointMake({x}, {y});
var e = $.CGEventCreateMouseEvent($(), $.kCGEventMouseMoved, p, 0);
$.CGEventPost($.kCGHIDEventTap, e);
delay(0.05);""")


def _jxa_mouse_click(x: float, y: float) -> bool:
    """Left-click at coordinates. Bypasses AppleScript's element resolution, useful
    when re-finding an element by description is unreliable (duplicate descriptions,
    re-ordered elements)."""
    # 0.05s down→up gap is the minimum that registers as a click (lower
    # is treated as separate down/up events).
    return _post_mouse(f"""var p = $.CGPointMake({x}, {y});
var down = $.CGEventCreateMouseEvent($(), $.kCGEventLeftMouseDown, p, $.kCGMouseButtonLeft);
$.CGEventPost($.kCGHIDEventTap, down);
delay(0.05);
var up = $.CGEventCreateMouseEvent($(), $.kCGEventLeftMouseUp, p, $.kCGMouseButtonLeft);
$.CGEventPost($.kCGHIDEventTap, up);""")


def _jxa_mouse_double_click(x: float, y: float) -> bool:
    """Double-click at coordinates.

    A single click on a Music.app track row only *selects* it; playback needs a
    real double-click. AppleScript's ``click`` (AXPress) doesn't fire these
    custom rows at all, so we post two down/up pairs with the click-state event
    field (1) set to 1 then 2 so the OS coalesces them into a double-click.
    Verified live: double-clicking a track row plays that specific track.
    """
    return _post_mouse(f"""var p = $.CGPointMake({x}, {y});
for (var i = 1; i <= 2; i++) {{
  var d = $.CGEventCreateMouseEvent($(), $.kCGEventLeftMouseDown, p, $.kCGMouseButtonLeft);
  var u = $.CGEventCreateMouseEvent($(), $.kCGEventLeftMouseUp, p, $.kCGMouseButtonLeft);
  $.CGEventSetIntegerValueField(d, 1, i);
  $.CGEventSetIntegerValueField(u, 1, i);
  $.CGEventPost($.kCGHIDEventTap, d);
  delay(0.05);
  $.CGEventPost($.kCGHIDEventTap, u);
  delay(0.05);
}}""")


def _hover_with_nudge(cx: float, cy: float) -> bool:
    """Move to target with a 2-pixel nudge first to guarantee a mouseMoved event.

    On macOS 26, posting a CGEventMouseMoved to the same coordinates as the
    previous position can be silently dropped. Moving to (cx+2, cy) first forces
    a real delta and ensures hover-dependent buttons (Add to Library, play
    checkbox) are revealed before the 1.5-second dwell.
    """
    _jxa_mouse_move(cx + 2, cy)
    return _jxa_mouse_move(cx, cy)


def _jxa_scroll_down(x: float, y: float, amount: int = 10) -> bool:
    """Move the mouse to a position and scroll down there, to bring off-screen
    track rows into view. Each step is its own script so each one checks that
    Music is still in front."""
    if not _jxa_mouse_move(x, y):
        return False
    time.sleep(0.3)
    for _ in range(amount):
        if not _post_mouse("""var s = $.CGEventCreateScrollWheelEvent($(), 0, 1, -3);
$.CGEventPost($.kCGHIDEventTap, s);
delay(0.05);"""):
            return False
    time.sleep(0.5)
    return True


def _find_highlighted_track_position() -> Optional[tuple[float, float, str]]:
    """Find the track row highlighted by ?i= parameter (has Favorite button).

    Searches all track groups across disc sections for a group containing
    a button with description "Favorite" — Music.app adds this to the
    track highlighted by the ?i= URL parameter.

    Returns (center_x, center_y, track_name) or None if not found.
    """
    ok, result = run_applescript(
        """
tell application "System Events"
    tell process "Music"
        set sg to splitter group 1 of window "Music"
        set sa to scroll area 2 of sg
        repeat with subList in (every list of list 1 of sa)
            repeat with g in (every group of subList)
                try
                    repeat with b in (every button of g)
                        if description of b is "Favorite" then
                            set {x, y} to position of g
                            set {w, h} to size of g
                            set cx to (x + w / 2)
                            set cy to (y + h / 2)
                            return (cx as text) & "," & (cy as text) & "," & description of g
                        end if
                    end repeat
                end try
            end repeat
        end repeat
        return "NOT_FOUND"
    end tell
end tell"""
    )
    if not ok or not result or result.strip() == "NOT_FOUND":
        return None
    parts = result.strip().split(",", 2)
    if len(parts) < 3:
        return None
    try:
        return float(parts[0]), float(parts[1]), parts[2]
    except ValueError:
        return None


def _get_window_bottom() -> Optional[float]:
    """Get the bottom y-coordinate of the Music window."""
    ok, result = run_applescript(
        """
tell application "System Events"
    tell process "Music"
        set {wx, wy} to position of window "Music"
        set {ww, wh} to size of window "Music"
        return ((wy + wh) as text)
    end tell
end tell"""
    )
    if ok and result:
        try:
            return float(result.strip())
        except ValueError:
            pass
    return None


def _play_by_track_name(track_name: str) -> tuple[bool, str]:
    """Find a track row by its name in the open album/playlist and double-click
    it (real CoreGraphics double-click — a single click only selects the row,
    and AXPress doesn't fire these rows at all). Verified live: plays the exact
    requested track, not the whole album.

    This is the primary specific-track strategy because matching the visible row
    text is far more robust across Music.app versions than the hover-reveal
    per-track checkbox (whose 'Favorite button' highlight marker isn't present on
    every Music build).
    """
    if not track_name.strip():
        return False, "No track name to match"

    safe = _escape_for_applescript(track_name)
    sa = _SCROLL_AREA
    # Walk the content list's child lists (header list + track list), find the
    # row whose static text matches the track name, return its screen center.
    locate = f"""
tell application "System Events"
    tell process "Music"
        set sa to {sa}
        repeat with subList in (every UI element of list 1 of sa)
            try
                repeat with r in (every UI element of subList)
                    try
                        repeat with t in (every static text of r)
                            if (value of t) is "{safe}" then
                                set p to position of r
                                set s to size of r
                                return (((item 1 of p) + (item 1 of s) / 2) as text) & "," & ¬
                                       (((item 2 of p) + (item 2 of s) / 2) as text)
                            end if
                        end repeat
                    end try
                end repeat
            end try
        end repeat
        return "NOT_FOUND"
    end tell
end tell"""

    _ensure_music_frontmost()
    ok, res = run_applescript(locate)
    if not ok or not res or res.strip() == "NOT_FOUND":
        return False, f"Track row not found by name: {track_name}"
    try:
        cx, cy = (float(v) for v in res.strip().split(","))
    except ValueError:
        return False, f"Invalid track row position: {res}"

    if not _jxa_mouse_double_click(cx, cy):
        return False, "CoreGraphics double-click failed"
    time.sleep(1)
    if _check_playing():
        return True, f"Playing: {track_name}"
    return False, f"Double-clicked '{track_name}' but playback did not start"


def _play_table_row(track_name: str) -> tuple[bool, str]:
    """Play a song from the open album or playlist page on macOS 27, where the
    track list is a table.

    The row a ?i= link points at shows its own Play button, which works even when
    the row is off screen. Other rows are double-clicked, but only if visible: the
    player bar floats over the bottom of the page and would take the click.
    """
    if not track_name.strip():
        return False, "No track name to match"
    ok, res = run_applescript(
        f"""
tell application "System Events"
    tell process "Music"
        set sa to {_SCROLL_AREA}
        if not (exists table 1 of sa) then return "NOT_FOUND"
        set found to missing value
        repeat with r in (rows of table 1 of sa)
            set labels to {{}}
            repeat with c in (UI elements of r)
                try
                    set labels to labels & (value of static texts of c)
                end try
            end repeat
            if labels contains "{_escape_for_applescript(track_name)}" then
                repeat with c in (UI elements of r)
                    repeat with b in (buttons of c)
                        if (description of b as text) is "Play" then
                            click b
                            return "PRESSED"
                        end if
                    end repeat
                end repeat
                if found is missing value then set found to contents of r
            end if
        end repeat
        if found is missing value then return "NOT_FOUND"
        set {{x, y}} to position of found
        set {{w, h}} to size of found
        set {{ax, ay}} to position of sa
        set {{aw, ah}} to size of sa
        set cy to y + h / 2
        if cy < ay or cy > ay + ah then return "HIDDEN"
        return ((x + w / 2) as text) & "," & (cy as text)
    end tell
end tell"""
    )
    res = (res or "").strip()
    if not ok or res in ("", "NOT_FOUND", "HIDDEN"):
        return False, f"No playable row for: {track_name}"
    if res != "PRESSED":
        try:
            cx, cy = (float(v) for v in res.split(","))
        except ValueError:
            return False, f"Invalid track row position: {res}"
        if not _jxa_mouse_double_click(cx, cy):
            return False, "CoreGraphics double-click failed"
    if _verify_track_playing(track_name, timeout=4.0)[0] and _check_playing():
        return True, f"Playing: {track_name}"
    return False, f"Clicked '{track_name}' but playback did not start"


def _play_specific_track(track_name: str = "") -> tuple[bool, str]:
    """Play the track highlighted by a ?i= URL parameter.

    Primary path: match the row by ``track_name`` and double-click it (robust
    across Music.app versions). Fallback: find the highlighted row (marked with
    a Favorite button), scroll it into view, hover via CoreGraphics to reveal
    the per-track play checkbox, and click it.

    Requires Accessibility permissions for System Events.

    Returns:
        Tuple of (success, message or error)
    """
    # Primary: name-match + double-click (no dependence on the hover-checkbox UI)
    if track_name:
        for play in (_play_table_row, _play_by_track_name):
            ok, msg = play(track_name)
            if ok:
                return True, msg

    # Fallback: highlighted-row hover + checkbox click
    # Ensure Music is frontmost before any CoreGraphics interaction
    _ensure_music_frontmost()

    # Find the highlighted track
    pos = _find_highlighted_track_position()
    if pos is None:
        return False, "Could not find highlighted track row"
    cx, cy, track_name = pos

    # Scroll into view if off-screen
    win_bottom = _get_window_bottom()
    if win_bottom and cy > win_bottom - 30:
        _ensure_music_frontmost()
        _jxa_scroll_down(cx, win_bottom - 200, amount=10)
        # Re-find position after scroll
        pos = _find_highlighted_track_position()
        if pos is None:
            return False, "Lost track row after scrolling"
        cx, cy, track_name = pos

    # Ensure Music is still frontmost (user may have clicked away during scroll)
    _ensure_music_frontmost()

    # Hover to reveal the play checkbox (nudge first to guarantee mouseMoved on macOS 26)
    if not _hover_with_nudge(cx, cy):
        return False, "Failed to move mouse for hover"
    time.sleep(1.5)

    # Click the play checkbox that appears on hover
    ok, result = run_applescript(
        """
tell application "System Events"
    tell process "Music"
        set sg to splitter group 1 of window "Music"
        set sa to scroll area 2 of sg
        repeat with subList in (every list of list 1 of sa)
            repeat with g in (every group of subList)
                try
                    repeat with b in (every button of g)
                        if description of b is "Favorite" then
                            click checkbox 1 of g
                            return description of g
                        end if
                    end repeat
                end try
            end repeat
        end repeat
        return "NOT_FOUND"
    end tell
end tell"""
    )
    if ok and result and result.strip() != "NOT_FOUND":
        time.sleep(1)
        if _check_playing():
            return True, f"Playing: {result.strip()}"

    return False, f"Hover+click attempted on {track_name} but playback did not start"


def open_catalog_and_play(
    url: str, shuffle: bool = False, timeout: float = 15.0, track_name: str = ""
) -> tuple[bool, str]:
    """Open an Apple Music URL and attempt to start playback via UI scripting.

    Supports albums, playlists (editorial and personal), and specific tracks
    via ?i= parameter. Uses multiple UI automation strategies depending on
    the URL type and page layout.

    For albums/playlists: CoreGraphics-clicks the Play (or Shuffle) button.
    For ?i= song URLs: matches the track row by name (``track_name``) and
    double-clicks it via CoreGraphics so only that track plays. (AXPress
    doesn't fire Music.app's custom Play controls / track rows — real mouse
    events do.)

    Uses adaptive polling — checks every second and attempts playback as soon
    as the page loads, rather than waiting fixed delays. Fast networks get
    fast response, slow networks get up to `timeout` seconds.

    Requires Accessibility permissions for System Events.
    Song URLs (/song/name/id) are not supported via deep link — the server
    layer converts them to album URLs with ?i= via API when available.

    Args:
        url: Apple Music URL (https://music.apple.com/... or music://...)
        shuffle: If True, click Shuffle instead of Play (albums/playlists only)
        timeout: Maximum seconds to wait for content to load (default 15)

    Returns:
        Tuple of (success, message or error)
    """
    if denied := _ui_denied("Playing a catalog item that isn't in your library"):
        return False, denied
    # Reject /song/ URLs — they show "Something went wrong" in Music.app
    url_stripped = url.strip()
    if "/song/" in url_stripped and "?i=" not in url_stripped:
        return False, (
            "Song URLs (/song/id) are not supported by Music.app via deep link. "
            "Use an album URL with ?i= parameter instead: "
            "/album/name/albumId?i=songId"
        )

    # Detect if this is a specific track request
    has_track_param = "?i=" in url_stripped

    # Reuse existing URL opening logic
    open_ok, open_msg = open_catalog_song(url)
    if not open_ok:
        return False, open_msg

    # Pause what's playing: every check below asks "is Music playing?", and the
    # old song would pass for the new one.
    was_playing = _check_playing()
    if was_playing:
        paused, why = pause()
        if not paused:
            return False, f"Opened the page in Music but couldn't pause the current song: {why}"

    # Adaptive polling: check frequently, attempt playback as soon as page loads
    # Initial wait for Music.app to start loading content
    time.sleep(2)
    deadline = time.time() + timeout
    attempt = 0
    gave_up = ""

    while time.time() < deadline:
        # Check if Music already started playing on its own
        if _check_playing():
            return True, "Playing (auto-started after opening URL)"

        try:
            if has_track_param:
                ok, msg = _play_specific_track(track_name)
            else:
                ok, msg = _click_play_or_shuffle(shuffle)
            if ok:
                return True, msg
        except FocusLost as lost:
            gave_up = f"Opened the page in Music but couldn't play it. {lost}"
            break

        # Wait before retrying — longer gaps on early attempts (content loading),
        # shorter gaps on later attempts (UI may just need another try)
        attempt += 1
        wait = 2.0 if attempt <= 2 else 1.0
        time.sleep(wait)

    if was_playing:
        play()
    if gave_up:
        return False, gave_up

    # Opened the page but couldn't start playback within the window. Report
    # failure (not success) so callers can fall back instead of claiming a play
    # that never happened. Accessibility permission is the usual culprit.
    pane = macperms.ui_permission()
    hint = (
        f"could not start playback — grant {pane} (System Settings → "
        f"Privacy & Security → {pane}) for your terminal/MCP host, or play it manually"
    )
    if has_track_param:
        return False, f"Opened the track in Music but {hint}."
    return False, f"Opened it in Music but {hint}."


# =============================================================================
# Library Search
# =============================================================================


def get_library_songs(limit: int = 100) -> tuple[bool, list[dict]]:
    """Get songs from the library (no search query required).

    Args:
        limit: Maximum number of songs to return (default 100, 0 for all)

    Returns:
        Tuple of (success, list of track dicts or error)

    Note: Large libraries (10,000+ tracks) with limit=0 may timeout (30s).
    """
    if limit < 0:
        return False, "limit must be >= 0 (use 0 for all songs)"
    limit_clause = f"if resultCount >= {limit} then exit repeat" if limit > 0 else ""

    script = f"""
    tell application "Music"
        set output to ""
        set resultCount to 0
        repeat with t in tracks of library playlist 1
            {limit_clause}
            try
                set tName to name of t
                set tArtist to artist of t
                set tAlbum to album of t
                set tDuration to duration of t
                set tId to persistent ID of t
                try
                    set tGenre to genre of t
                on error
                    set tGenre to ""
                end try
                try
                    set tYear to year of t as string
                on error
                    set tYear to ""
                end try
                try
                    set tExplicit to explicit of t
                on error
                    set tExplicit to "unknown"
                end try
                set output to output & tName & "|||" & tArtist & "|||" & tAlbum & "|||" & tDuration & "|||" & tGenre & "|||" & tYear & "|||" & tId & "|||" & tExplicit & "\\n"
                set resultCount to resultCount + 1
            on error
                -- skip inaccessible tracks (broken file references, error -1728)
            end try
        end repeat
        return output
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output

    tracks = [t for t in (_parse_library_track_line(line) for line in output.split("\n")) if t]
    return True, tracks


def get_loved_songs(limit: int = 0) -> tuple[bool, list[dict]]:
    """Get loved / Favorite songs from the library.

    Music.app renamed "Loved" to "Favorite" and the corresponding track
    property changed accordingly: newer versions expose ``favorited`` while
    older ones use ``loved``. Worse, even where ``loved`` works for direct
    access (``set loved of t to true``), using it inside a ``whose`` filter
    can fail at runtime with "The variable loved is not defined" depending on
    the Music.app version.

    To stay robust across versions we try, in order:
      1. ``whose favorited is true`` (fast, native; modern property)
      2. ``whose loved is true`` (fast, native; legacy property)
      3. a manual scan reading ``favorited``/``loved`` per track (slow but
         works when neither property is filterable)
    Each step is wrapped in ``try`` so an unsupported property falls through
    instead of aborting the whole script.

    Args:
        limit: Maximum number of songs to return (default 0 for all)

    Returns:
        Tuple of (success, list of track dicts or error)
    """
    if limit < 0:
        return False, "limit must be >= 0 (use 0 for all songs)"
    limit_clause = f"if resultCount >= {limit} then exit repeat" if limit > 0 else ""

    script = f"""
    tell application "Music"
        set output to ""
        set resultCount to 0
        set lovedTracks to {{}}
        try
            set lovedTracks to (every track of library playlist 1 whose favorited is true)
        on error
            try
                set lovedTracks to (every track of library playlist 1 whose loved is true)
            on error
                -- whose-filter unsupported for both property names; scan manually
                set lovedTracks to {{}}
                repeat with t in (every track of library playlist 1)
                    set isFav to false
                    try
                        set isFav to favorited of t
                    on error
                        try
                            set isFav to loved of t
                        end try
                    end try
                    if isFav then set end of lovedTracks to t
                end repeat
            end try
        end try
        repeat with t in lovedTracks
            {limit_clause}
            try
                set tName to name of t
                set tArtist to artist of t
                set tAlbum to album of t
                set tDuration to duration of t
                set tId to persistent ID of t
                try
                    set tGenre to genre of t
                on error
                    set tGenre to ""
                end try
                try
                    set tYear to year of t as string
                on error
                    set tYear to ""
                end try
                try
                    set tExplicit to explicit of t
                on error
                    set tExplicit to "unknown"
                end try
                set output to output & tName & "|||" & tArtist & "|||" & tAlbum & "|||" & tDuration & "|||" & tGenre & "|||" & tYear & "|||" & tId & "|||" & tExplicit & "\\n"
                set resultCount to resultCount + 1
            on error
                -- skip inaccessible tracks (broken file references, error -1728)
            end try
        end repeat
        return output
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output

    tracks = [t for t in (_parse_library_track_line(line) for line in output.split("\n")) if t]
    return True, tracks


def get_library_songs_page(offset: int, limit: int) -> tuple[bool, list[dict], int, str]:
    """Get a single page of songs from the library using O(limit) range access.

    Args:
        offset: Zero-based starting position
        limit: Number of songs to return (must be > 0)

    Returns:
        Tuple of (success, tracks, total_count, error)
    """
    if limit <= 0:
        return False, [], 0, "limit must be > 0"
    start_pos = offset + 1
    end_pos = offset + limit

    script = f"""
    tell application "Music"
        set total to count of tracks of library playlist 1
        set output to "total:" & total & "\\n"
        if total is 0 or {offset} >= total then
            return output
        end if
        set endPos to {end_pos}
        if endPos > total then set endPos to total
        set trackList to tracks of library playlist 1
        repeat with t in items {start_pos} through endPos of trackList
            try
                set tName to name of t
                set tArtist to artist of t
                set tAlbum to album of t
                set tDuration to duration of t
                set tId to persistent ID of t
                try
                    set tGenre to genre of t
                on error
                    set tGenre to ""
                end try
                try
                    set tYear to year of t as string
                on error
                    set tYear to ""
                end try
                try
                    set tExplicit to explicit of t
                on error
                    set tExplicit to "unknown"
                end try
                set output to output & tName & "|||" & tArtist & "|||" & tAlbum & "|||" & tDuration & "|||" & tGenre & "|||" & tYear & "|||" & tId & "|||" & tExplicit & "\\n"
            on error
                -- skip inaccessible tracks (broken file references, error -1728)
            end try
        end repeat
        return output
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, [], 0, output

    total = 0
    tracks = []
    for line in output.split("\n"):
        if line.startswith("total:"):
            try:
                total = int(line[6:].strip())
            except ValueError:
                pass
            continue
        parsed = _parse_library_track_line(line)
        if parsed:
            tracks.append(parsed)
    return True, tracks, total, ""


def _library_search_source(query: str, types: str) -> str:
    """Build the AppleScript expression that yields the ``searchResults`` list.

    For ``types="genre"`` we filter on the track's genre field directly. Music.app's
    ``search … for`` full-text command never looks at the genre field, so routing a
    genre name through it would false-match tracks merely *named* after the genre
    (e.g. searching "Rock" returning a pop song titled "Rock Your Body"). The other
    types keep the existing full-text search with its kind modifier.

    Args:
        query: Search query (genre name for ``types="genre"``)
        types: "all", "artists", "albums", "songs", or "genre"

    Returns:
        An AppleScript expression assignable to ``searchResults``.
    """
    safe = _escape_for_applescript(query)
    if types == "genre":
        return f'(every track of library playlist 1 whose genre contains "{safe}")'

    # Map search types to AppleScript full-text search kinds
    search_map = {
        "all": "",
        "artists": "only artists",
        "albums": "only albums",
        "songs": "only songs",
    }
    modifier = search_map.get(types, "")
    return f'search library playlist 1 for "{safe}" {modifier}'


def search_library_page(
    query: str, types: str = "all", offset: int = 0, limit: int = 100
) -> tuple[bool, list[dict], int, str]:
    """Search the local library, returning one offset/limit page plus the total hit count.

    Mirrors :func:`get_library_songs_page`: Music runs its native search (or the
    genre filter), then we slice the result list with O(limit) range access
    (``items start through end``) so paging past the first screenful of hits is
    cheap. The legacy path capped output at the first 100 hits with no way to
    reach the rest.

    Args:
        query: Search query (genre name for ``types="genre"``)
        types: "all", "artists", "albums", "songs", or "genre"
        offset: Zero-based starting position
        limit: Number of hits to return (must be > 0)

    Returns:
        Tuple of (success, tracks, total_count, error)
    """
    if limit <= 0:
        return False, [], 0, "limit must be > 0"

    start_pos = offset + 1
    end_pos = offset + limit
    script = f"""
    tell application "Music"
        set searchResults to {_library_search_source(query, types)}
        set total to count of searchResults
        set output to "total:" & total & "\\n"
        if total is 0 or {offset} >= total then
            return output
        end if
        set endPos to {end_pos}
        if endPos > total then set endPos to total
        repeat with t in items {start_pos} through endPos of searchResults
            try
                set tName to name of t
                set tArtist to artist of t
                set tAlbum to album of t
                set tDuration to duration of t
                set tId to persistent ID of t
                try
                    set tGenre to genre of t
                on error
                    set tGenre to ""
                end try
                try
                    set tYear to year of t as string
                on error
                    set tYear to ""
                end try
                try
                    set tExplicit to explicit of t
                on error
                    set tExplicit to "unknown"
                end try
                set output to output & tName & "|||" & tArtist & "|||" & tAlbum & "|||" & tDuration & "|||" & tGenre & "|||" & tYear & "|||" & tId & "|||" & tExplicit & "\\n"
            on error
                -- skip inaccessible tracks (broken file references, error -1728)
            end try
        end repeat
        return output
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, [], 0, output

    total = 0
    tracks = []
    for line in output.split("\n"):
        if line.startswith("total:"):
            try:
                total = int(line[6:].strip())
            except ValueError:
                pass
            continue
        parsed = _parse_library_track_line(line)
        if parsed:
            tracks.append(parsed)
    return True, tracks, total, ""


def search_library(query: str, types: str = "all") -> tuple[bool, list[dict]]:
    """Search the local library (first 100 hits).

    Thin wrapper over :func:`search_library_page` for callers that only need
    matches to resolve or verify a track and never page. Preserves the
    ``(success, tracks)`` shape that existing callers unpack.

    Args:
        query: Search query
        types: Type of search - "all", "artists", "albums", "songs", "genre"

    Returns:
        Tuple of (success, list of track dicts or error message string)
    """
    success, tracks, _total, error = search_library_page(query, types, offset=0, limit=100)
    if not success:
        return False, error
    return True, tracks


# =============================================================================
# Track Metadata
# =============================================================================


def love_track(track_name: str, artist: Optional[str] = None) -> tuple[bool, str]:
    """Mark a track as loved.

    Args:
        track_name: Name of the track (partial match supported)
        artist: Optional artist name to disambiguate (partial match supported)

    Returns:
        Tuple of (success, message or error)
    """
    track_resolve = _resolve_library_track_applescript(track_name, artist)

    script = f"""
    tell application "Music"
{track_resolve}
        set loved of targetTrack to true
        set disliked of targetTrack to false
        return "Loved: " & name of targetTrack
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def dislike_track(track_name: str, artist: Optional[str] = None) -> tuple[bool, str]:
    """Mark a track as disliked.

    Args:
        track_name: Name of the track (partial match supported)
        artist: Optional artist name to disambiguate (partial match supported)

    Returns:
        Tuple of (success, message or error)
    """
    track_resolve = _resolve_library_track_applescript(track_name, artist)

    script = f"""
    tell application "Music"
{track_resolve}
        set disliked of targetTrack to true
        set loved of targetTrack to false
        return "Disliked: " & name of targetTrack
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def get_rating(track_name: str, artist: Optional[str] = None) -> tuple[bool, int | str]:
    """Get track rating (0-100, where 20=1 star, 40=2 stars, etc).

    Args:
        track_name: Name of the track (partial match supported)
        artist: Optional artist name to disambiguate (partial match supported)

    Returns:
        Tuple of (success, rating 0-100 or error message string)
    """
    track_resolve = _resolve_library_track_applescript(track_name, artist)

    script = f"""
    tell application "Music"
{track_resolve}
        return rating of targetTrack as integer
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    try:
        return True, int(output)
    except (ValueError, TypeError):
        return False, f"Invalid rating value: {output}"


def set_rating(track_name: str, rating: int, artist: Optional[str] = None) -> tuple[bool, str]:
    """Set track rating (0-100, where 20=1 star, 40=2 stars, etc).

    Args:
        track_name: Name of the track (partial match supported)
        rating: Rating value 0-100
        artist: Optional artist name to disambiguate (partial match supported)

    Returns:
        Tuple of (success, message or error)
    """
    rating = max(0, min(100, rating))
    track_resolve = _resolve_library_track_applescript(track_name, artist)

    script = f"""
    tell application "Music"
{track_resolve}
        set rating of targetTrack to {rating}
        return "Set rating to {rating} for: " & name of targetTrack
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


# =============================================================================
# AirPlay
# =============================================================================


def get_airplay_devices() -> tuple[bool, list[str]]:
    """Get list of available AirPlay devices."""
    script = """
    tell application "Music"
        set deviceNames to name of every AirPlay device
        set output to ""
        repeat with d in deviceNames
            set output to output & d & "\\n"
        end repeat
        return output
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output

    devices = [d.strip() for d in output.split("\n") if d.strip()]
    return True, devices


def set_airplay_device(device_name: str) -> tuple[bool, str]:
    """Switch audio output to a specific AirPlay device.

    Args:
        device_name: Name of the AirPlay device (or partial match)

    Returns:
        Tuple of (success, message or error)
    """
    safe_name = _escape_for_applescript(device_name)

    script = f"""
    tell application "Music"
        try
            set targetDevice to first AirPlay device whose name contains "{safe_name}"
        on error
            return "ERROR:Device not found: {safe_name}"
        end try
        set current AirPlay devices to {{targetDevice}}
        return "Switched to: " & name of targetDevice
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


# =============================================================================
# Utilities
# =============================================================================


def reveal_track(track_name: str, artist: Optional[str] = None) -> tuple[bool, str]:
    """Reveal a track in the Music app window.

    Args:
        track_name: Name of the track
        artist: Optional artist name to disambiguate

    Returns:
        Tuple of (success, message or error)
    """
    track_resolve = _resolve_library_track_applescript(track_name, artist)

    script = f"""
    tell application "Music"
{track_resolve}
        reveal targetTrack
        activate
        return "Revealed: " & name of targetTrack
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def get_library_stats() -> tuple[bool, dict]:
    """Get library statistics."""
    script = """
    tell application "Music"
        set trackCount to count of tracks of library playlist 1
        set playlistCount to count of user playlists
        set playerState to player state as string
        set shuffleState to shuffle enabled
        set repeatState to song repeat as string
        set vol to sound volume

        return (trackCount as text) & "|||" & playlistCount & "|||" & playerState & "|||" & shuffleState & "|||" & repeatState & "|||" & vol
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output

    parts = output.split("|||")
    if len(parts) >= 6:
        return True, {
            "track_count": int(parts[0]) if parts[0].isdigit() else 0,
            "playlist_count": int(parts[1]) if parts[1].isdigit() else 0,
            "player_state": parts[2],
            "shuffle": parts[3].lower() == "true",
            "repeat": parts[4],
            "volume": int(parts[5]) if parts[5].isdigit() else 0,
        }
    return False, "Failed to parse library stats"


# =============================================================================
# UI Catalog Automation (no API required)
# =============================================================================
# These functions control Music.app through its UI (System Events + CoreGraphics)
# to provide catalog search, add-to-library, and play functionality without
# needing an Apple Developer account or API token.
#
# Requirements: macOS, Accessibility permissions for System Events,
# Music.app visible (not minimized), display attached (not headless).
#
# Architecture: every public ui_* entrypoint is a thin composition of the
# private primitives below. Each macOS-specific quirk (toolbar layout
# variants, autocomplete popover dismissal, hover-then-click row mismatches)
# gets fixed in exactly one place.

# -----------------------------------------------------------------------------
# Internal primitives — do not call directly from server.py.
# -----------------------------------------------------------------------------


def _focus_search_field(query: str) -> tuple[bool, str]:
    """Navigate to Search view, activate the search field, type query, commit.

    Single consolidated AppleScript so window state can't drift between calls.
    On macOS 26 the sidebar click switches context from playlist→Search and
    Cmd+F makes the toolbar text field appear; on macOS 15 the toolbar field
    is always visible so the sidebar click and Cmd+F are harmless no-ops.

    Returns (ok, error). On error, environmental causes (locked screen,
    Accessibility) are checked first so the user gets the right diagnosis.
    """
    if not query or not query.strip():
        return False, "Empty query"

    _ensure_music_frontmost()

    # Errors meaning "cached UI path no longer resolves" (vs environmental
    # causes like locked screen / missing Accessibility) — invalidate + retry.
    PATH_ERROR_MARKERS = ("Can't get", "AppleEvent handler failed", "-10000", "-1728")

    def _emit(field_path: str) -> tuple[bool, str]:
        script = f"""
tell application "System Events"
    tell process "Music"
        try
            set sg to splitter group 1 of window 1
            click UI element 1 of row 1 of outline 1 of scroll area 1 of sg
            delay 0.4
        end try
        {_IN_FRONT}
        keystroke "f" using command down
        delay 0.5
        set searchField to {field_path}
        set focused of searchField to true
        delay 0.2
        set value of searchField to "{_escape_for_applescript(query)}"
        delay 1.0
        -- Two Enters: first commits the search (navigates to results page);
        -- second dismisses the autocomplete popover that lingers and blocks
        -- subsequent hover-to-click on result rows. Eric's manual workflow
        -- requires two Enters to clear the popover; mirroring that here.
        {_IN_FRONT}
        key code 36
        delay 0.4
        {_IN_FRONT}
        key code 36
    end tell
end tell"""
        return _with_music_in_front(lambda: run_applescript(script))

    ok, err = _emit(_get_search_field())
    if not ok and any(m in err for m in PATH_ERROR_MARKERS):
        global _search_field_cache
        _search_field_cache = None
        ok, err = _emit(_get_search_field())
    if ok:
        return True, ""

    accessible, access_reason = check_ui_accessible()
    if not accessible:
        return False, access_reason
    return False, _classify_as_error(err)


# macOS 27: results are cards in the first shelf of the page. A card is one element
# labelled "Name, Type · Artist" whose identifier holds the Apple Music ID. Cards are
# matched by identifier because the shelf titles are translated.
_SEARCH_CARD_ID = "Music.shelfItem.TopSearchLockup[id="


def _search_cards_script(body: str, card_id: str = "") -> str:
    """AppleScript lines that run ``body`` for each card ``e`` with identifier ``eid``
    (only the card with ``card_id`` if given), and set ``onNewPage`` when the
    macOS 27 page is showing."""
    return f"""
        set onNewPage to false
        repeat with g in (groups of splitter group 1 of window "Music")
            try
                set page to scroll area 1 of g
                if (value of attribute "AXIdentifier" of page) starts with "Music.page" then
                    set onNewPage to true
                    repeat with holder in (UI elements of group 1 of group 1 of page)
                        repeat with e in (UI elements of holder)
                            set eid to ""
                            try
                                set eid to value of attribute "AXIdentifier" of e
                            end try
                            if eid starts with "{_SEARCH_CARD_ID}{card_id}" then
{body}
                            end if
                        end repeat
                    end repeat
                end if
            end try
        end repeat"""


_READ_SEARCH_CARD = """
                                set lbl to ""
                                try
                                    set lbl to (description of e) as text
                                end try
                                if lbl does not contain ", " then set lbl to (value of attribute "AXTitle" of e) as text
                                set idx to idx + 1
                                set r to r & idx & "|||" & lbl & "||||||" & eid & linefeed"""

_PARSE_TOP_RESULTS_QUERY = f"""
tell application "System Events"
    tell process "Music"
        set r to ""
        set idx to 0
{_search_cards_script(_READ_SEARCH_CARD)}
        if r is not "" then return r
        if onNewPage then return "NO_RESULTS"
        set sa to {_SCROLL_AREA}
        set resultList to list 1 of sa
        try
            set topResults to list 1 of resultList
        on error
            return "NO_RESULTS"
        end try
        set ec to every UI element of topResults
        set r to ""
        set idx to 0
        repeat with e in ec
            try
                set c to class of e as text
                if c is "UI element" then
                    set d to description of e
                    if d is not "Top Results" and d is not "group" then
                        set idx to idx + 1
                        -- macOS 26 prepends an empty static text, so search instead of using item 2
                        set typeLine to ""
                        set stTexts to every static text of e
                        repeat with stEl in stTexts
                            set stName to name of stEl
                            if stName contains "·" then
                                set typeLine to stName
                                exit repeat
                            end if
                        end repeat
                        set r to r & idx & "|||" & d & "|||" & typeLine & return
                    end if
                end if
            end try
        end repeat
        return r
    end tell
end tell"""


_PRESS_ENTER = f"""
tell application "System Events"
    tell process "Music"
        {_IN_FRONT}
        key code 36
    end tell
end tell"""


def _wait_for_top_results(timeout: float = 5.0) -> tuple[bool, str]:
    """Poll for Top Results to render. Returns (ok, raw_text_or_error).

    If results don't appear within ~1.2s the autocomplete popover may still
    be covering them; sends one recovery Enter to dismiss it (matches the
    manual "two Enters" pattern Eric observed). On AppleScript failure,
    classifies environmental causes (locked screen, Accessibility) before
    blaming the element path. On clean timeout with no results, returns
    (True, "") to signal an empty result set rather than an error.
    """
    ok, raw = False, ""
    start = time.monotonic()
    second_enter_sent = False
    while time.monotonic() - start < timeout:
        ok, raw = run_applescript(_PARSE_TOP_RESULTS_QUERY)
        if ok and raw and raw.strip() != "NO_RESULTS":
            return True, raw
        if not second_enter_sent and time.monotonic() - start > 1.2:
            _with_music_in_front(lambda: run_applescript(_PRESS_ENTER))
            second_enter_sent = True
        time.sleep(0.3)
    if not ok:
        accessible, access_reason = check_ui_accessible()
        if not accessible:
            return False, access_reason
        return False, _classify_as_error(raw)
    return True, ""


# Type-line separators Apple uses inside strings like "Song · Radiohead".
# U+2004 (three-per-em space) is the current macOS form; regular ASCII space
# is kept as a fallback for forward/backward-compat across macOS versions.
_TYPE_LINE_SEPS = (" · ", " · ")


def _parse_search_card(index: int, label: str, identifier: str) -> dict:
    """Split a macOS 27 card label, "Name, Type · Artist" (or "Name, Artist")."""
    song = re.match(r"(.*), ([^,·]+)\s·\s(.*)", label)
    name, kind, artist = song.groups() if song else (*label.rpartition(", ")[::2], "")
    return {
        "name": name or kind,
        "type": kind if name else "",
        "artist": artist.strip(),
        "index": index,
        "id": identifier.removeprefix(_SEARCH_CARD_ID).split(",")[0],
    }


def _parse_top_results(raw: str) -> list[dict]:
    """Parse the '|||'-delimited output from _wait_for_top_results into dicts."""
    results = []
    for line in raw.strip().split("\n"):
        line = line.strip()
        if not line or "|||" not in line:
            continue
        parts = line.split("|||")
        if len(parts) < 3:
            continue
        if len(parts) > 3:
            results.append(_parse_search_card(int(parts[0]), parts[1], parts[3]))
            continue
        name = parts[1].strip()
        type_line = parts[2].strip()
        # Music.app's "No results for X. Try a new search." placeholder uses
        # the row pattern with an empty type-line — skip so callers see [].
        if not type_line and name.lower().startswith("no results for"):
            continue
        result_type = type_line
        artist = ""
        for sep in _TYPE_LINE_SEPS:
            if sep in type_line:
                result_type, artist = type_line.split(sep, 1)
                break
        results.append(
            {
                "name": name,
                "type": result_type.strip(),
                "artist": artist.strip(),
                "index": int(parts[0]),
            }
        )
    return results


def _find_top_result_position(name: str) -> Optional[tuple[float, float]]:
    """Find the row in Top Results matching `name` (by description) and
    return its center (cx, cy). Returns None if not found.
    """
    safe_name = _escape_for_applescript(name)
    ok, pos_str = run_applescript(
        f"""
tell application "System Events"
    tell process "Music"
        set sa to {_SCROLL_AREA}
        set resultList to list 1 of sa
        try
            set topResults to list 1 of resultList
        on error
            return "NOT_FOUND"
        end try
        repeat with e in (every UI element of topResults)
            try
                if description of e is "{safe_name}" then
                    set {{x, y}} to position of e
                    set {{w, h}} to size of e
                    return ((x + w / 2) as text) & "," & ((y + h / 2) as text)
                end if
            end try
        end repeat
        return "NOT_FOUND"
    end tell
end tell"""
    )
    if not ok or not pos_str or pos_str.strip() in ("NOT_FOUND", "NO_RESULTS"):
        return None
    try:
        cx, cy = [float(v) for v in pos_str.strip().split(",")]
        return cx, cy
    except ValueError:
        return None


def _hover_then_click_subelement(
    name: str,
    inner_setter: str,
    max_wait: float = 1.5,
) -> tuple[bool, str]:
    """Hover the result row matching `name`, poll for an inner sub-element to
    become queryable, then CoreGraphics-click its center.

    CoreGraphics is used (not AppleScript `click`) because re-finding a row
    by description in a separate AppleScript can land on the wrong row when
    descriptions are similar — the play-checkbox row-mismatch bug.

    Args:
        name: result name (matched against description in Top Results).
        inner_setter: AppleScript fragment that, in the scope where `e` is
            the row UI element, sets the variable `inner` to the target
            sub-element. Examples:
              ``"set inner to checkbox 1 of e"``
              ``'set inner to (first button of e whose description is "Add to Library")'``
        max_wait: max seconds to poll for the inner element after hover.

    Returns:
        (True, "") on successful click; (False, error) otherwise. The error
        string ``"sub-element not visible after hover"`` is reserved for the
        common "row found but inner element didn't appear" case so callers
        can map it to a domain-specific message.
    """
    pos = _find_top_result_position(name)
    if pos is None:
        return False, f"Could not find '{name}' in search results"
    cx, cy = pos

    _ensure_music_frontmost()
    if not _hover_with_nudge(cx, cy):
        return False, "Failed to hover"

    safe_name = _escape_for_applescript(name)
    poll_query = f"""
tell application "System Events"
    tell process "Music"
        set sa to {_SCROLL_AREA}
        set resultList to list 1 of sa
        try
            set topResults to list 1 of resultList
        on error
            return "NOT_FOUND"
        end try
        repeat with e in (every UI element of topResults)
            try
                if description of e is "{safe_name}" then
                    {inner_setter}
                    set {{ix, iy}} to position of inner
                    set {{iw, ih}} to size of inner
                    return ((ix + iw / 2) as text) & "," & ((iy + ih / 2) as text)
                end if
            end try
        end repeat
        return "NOT_FOUND"
    end tell
end tell"""
    inner_pos = ""
    deadline = time.monotonic() + max_wait
    found = False
    rehover_at = time.monotonic() + (max_wait / 2)  # re-hover halfway through
    while time.monotonic() < deadline:
        ok, inner_pos = run_applescript(poll_query)
        if ok and inner_pos and inner_pos.strip() not in ("NOT_FOUND", "NO_RESULTS"):
            found = True
            break
        # If the first hover didn't take (macOS 26 sometimes drops mouseMoved
        # events even with the nudge), try once more partway through the
        # polling window. This is the difference between a flaky test and a
        # reliable one — the button reveal is hover-event-dependent and a
        # single hover isn't always enough.
        if time.monotonic() > rehover_at:
            _hover_with_nudge(cx, cy)
            rehover_at = float("inf")  # only retry once
        time.sleep(0.1)
    if not found:
        return False, "sub-element not visible after hover"

    try:
        ix, iy = [float(v) for v in inner_pos.strip().split(",")]
    except ValueError:
        return False, f"Invalid sub-element position: {inner_pos}"

    if not _jxa_mouse_click(ix, iy):
        return False, "CoreGraphics click failed"
    return True, ""


def _verify_track_playing(name: str, timeout: float = 2.0) -> tuple[bool, str]:
    """Poll for Music.app's current track name to contain `name` (case-insensitive).

    Returns (True, current_track_name) on match; (False, last_known_name) on
    timeout. The (False, ...) case lets callers distinguish "playing the
    wrong track" from "not playing at all" via a follow-up _check_playing().
    """
    target = name.lower()
    now_playing = ""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ok, now_playing = run_applescript('tell application "Music" to get name of current track')
        if ok and now_playing and target in now_playing.lower():
            return True, now_playing.strip()
        time.sleep(0.15)
    return False, now_playing.strip() if now_playing else ""


# -----------------------------------------------------------------------------
# Popover-canonical-match primitives (validate-before-act flow)
# -----------------------------------------------------------------------------
#
# When you type into Music.app's search field, an autocomplete pop-over
# appears at the PROCESS level (not inside any window) with structured
# rows. Each row exposes:
#   - text[0] = result name (e.g. "Holocene")
#   - text[1] = "{Type} · {Artist}" (e.g. "Song · Bon Iver", "Album · X")
#
# This is THE canonical match path: we walk the popover rows, find the one
# whose name and artist match exactly, click it via CoreGraphics — Music.app
# navigates to the song detail page where the per-row "Add to Library"
# button is reliably labeled.
#
# This bypasses Top Results' opaque ranking and the row-substitution bugs
# that hardened ui_add_to_playlist with strict matching but couldn't fully
# eliminate.


def _open_search_popover(query: str) -> tuple[bool, str]:
    """Activate Music, navigate to Search, type the query, validate the
    autocomplete pop-over appeared.

    Validate-before-act: returns (True, "") only when the pop-over is
    confirmed visible. Caller can then walk it via _find_popover_song_row.
    """
    if not query or not query.strip():
        return False, "Empty query"

    _ensure_music_frontmost()

    # Errors meaning "the cached search-field UI path no longer resolves in this
    # view state" (vs environmental causes like a locked screen). When we see
    # one, invalidate the cache and re-navigate once — the same self-heal the
    # results-page search path (_run_search) uses. Without it, a stale cache
    # (e.g. after a prior op left Music on a playlist/detail view) makes the
    # `click {field}` hard-fail with "Can't get group 1 of toolbar 1…".
    _PATH_ERROR_MARKERS = ("Can't get", "AppleEvent handler failed", "-10000", "-1728")

    def _navigate_and_type() -> tuple[bool, str]:
        # Step 1: navigate to Search context FIRST. Sidebar click forces global
        # Search (so Cmd+F opens catalog search, not a per-playlist filter).
        run_applescript(
            """
tell application "System Events"
    tell process "Music"
        try
            set sg to splitter group 1 of window 1
            click UI element 1 of row 1 of outline 1 of scroll area 1 of sg
            delay 0.4
        end try
        if frontmost then keystroke "f" using command down
        delay 0.6
    end tell
end tell"""
        )
        # Step 2: resolve the search field path (cached after first success).
        search_field_path = _get_search_field()
        # Step 3: focus + type via keystroke (not `set value of`, which updates
        # the field without triggering the autocomplete suggestions provider).
        script = f"""
tell application "System Events"
    tell process "Music"
        click {search_field_path}
        delay 0.3
        {_IN_FRONT}
        keystroke "{_escape_for_applescript(query)}"
    end tell
end tell"""
        return _with_music_in_front(lambda: run_applescript(script))

    ok, err = _navigate_and_type()
    if not ok and any(m in err for m in _PATH_ERROR_MARKERS):
        global _search_field_cache
        _search_field_cache = None
        ok, err = _navigate_and_type()
    if not ok:
        accessible, access_reason = check_ui_accessible()
        if not accessible:
            return False, access_reason
        return False, _classify_as_error(err)

    # Validate: poll for pop-over to appear (up to ~2.5s — Apple's autocomplete
    # is usually <1s but can lag on cold queries).
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        ok, has = run_applescript(
            'tell application "System Events" to tell process "Music" '
            "to return (exists (first pop over))"
        )
        if ok and has.strip() == "true":
            return True, ""
        time.sleep(0.1)
    return False, "Search popover did not appear within 2.5s"


def _find_popover_song_row(name: str, artist: str = "") -> Optional[tuple[int, str]]:
    """Walk the autocomplete pop-over and pick the best canonical Song match.

    Score-and-pick over Song rows only. Album rows are rejected — clicking
    them navigates to an album page (extra hop, brittle row layout); when
    Apple's pop-over doesn't surface a Song row that matches, that's itself
    a signal the request is ambiguous and we fail loudly instead.

    Score tiers (per Song row):
        2000  EXACT title match (canonical track)
        1700  Canonical-marker parenthetical
              (e.g. "Brown Sugar (Remaster)" — parens are editorial metadata,
              not a different recording)
         800  Non-canonical parenthetical
              (e.g. "Brown Sugar (Soul Inside 808 Mix)" — remix variant)
         400  Title contains the requested name elsewhere
        None  Wrong artist, no name overlap, or non-Song row

    Within a tier, lower row index wins (Apple's relevance signal).

    Returns (row_index_1based, resolved_artist) on a match. None if nothing
    qualifies — caller surfaces a clear "no match" error.
    """
    safe_name = name.lower()
    safe_artist = artist.lower()
    ok, raw = run_applescript(
        """
tell application "System Events"
    tell process "Music"
        try
            set t to table 1 of scroll area 1 of (first pop over)
        on error
            return "NO_POPOVER"
        end try
        set acc to ""
        set i to 0
        repeat with r in (rows of t)
            set i to i + 1
            try
                set cell to UI element 1 of r
                set txts to (every static text of cell)
                if (count of txts) >= 2 then
                    set v1 to (value of (item 1 of txts)) as text
                    set v2 to (value of (item 2 of txts)) as text
                    set acc to acc & i & "|||" & v1 & "|||" & v2 & linefeed
                end if
            end try
        end repeat
        return acc
    end tell
end tell"""
    )
    if not ok or not raw or raw.strip() == "NO_POPOVER":
        return None

    # Apple's "Type · Artist" labels use U+00B7 surrounded by U+2004
    # (THREE-PER-EM SPACE), sometimes U+00A0 (NBSP). Normalize to ASCII.
    SONG_PREFIX = "song · "
    CANONICAL_PAREN_MARKERS = (
        "original",
        "album version",
        "remaster",
        "stereo",
        "mono",
        "single version",
        "radio edit",
        "studio version",
    )

    # Parse rows into (idx, v1_lower, v2_lower, v2_norm).
    candidates = []
    for line in raw.strip().split("\n"):
        parts = line.split("|||")
        if len(parts) < 3:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        v1_lower = parts[1].replace("￼", "").strip().lower()
        v2_norm = parts[2].replace(" ", " ").replace(" ", " ").strip()
        v2_lower = v2_norm.lower()
        candidates.append((idx, v1_lower, v2_lower, v2_norm))

    def _score(row) -> Optional[tuple[int, int, int]]:
        idx, v1_lower, v2_lower, _v2_norm = row
        if not v2_lower.startswith(SONG_PREFIX):
            return None  # Album/Artist/MusicVideo/Playlist all rejected
        if safe_artist and safe_artist not in v2_lower:
            return None
        if v1_lower == safe_name:
            tier = 2000
        elif v1_lower.startswith(safe_name + " ("):
            rest = v1_lower[len(safe_name) + 2 :]
            tier = 1700 if any(rest.startswith(m) for m in CANONICAL_PAREN_MARKERS) else 800
        elif safe_name in v1_lower:
            tier = 400
        else:
            return None
        rank_bonus = max(0, 11 - min(idx, 11))
        return (tier, rank_bonus, idx)

    scored = [(s, row) for row in candidates if (s := _score(row)) is not None]
    if not scored:
        return None
    scored.sort(key=lambda x: (-x[0][0], -x[0][1], x[0][2]))
    _best_score, best_row = scored[0]
    idx, _v1, _v2l, v2_norm = best_row
    return idx, v2_norm[len(SONG_PREFIX) :].strip()


def _click_popover_row(idx: int) -> tuple[bool, str]:
    """CoreGraphics-click the center of pop-over row ``idx`` (1-based).

    AppleScript's ``click row N`` has been observed to behave differently
    than a real human click on this UI — CoreGraphics events match the
    real-click behavior of NAVIGATING to the song page (rather than
    starting playback).
    """
    ok, pos = run_applescript(
        f"""
tell application "System Events"
    tell process "Music"
        try
            set t to table 1 of scroll area 1 of (first pop over)
            set rp to position of (row {idx} of t)
            set rs to size of (row {idx} of t)
            set cx to (item 1 of rp) + (item 1 of rs) / 2
            set cy to (item 2 of rp) + (item 2 of rs) / 2
            return (cx as text) & "," & (cy as text)
        on error
            return "ERR"
        end try
    end tell
end tell"""
    )
    if not ok or pos.strip() == "ERR":
        return False, f"Could not get position of pop-over row {idx}"
    try:
        cx, cy = [float(v) for v in pos.strip().split(",")]
    except ValueError:
        return False, f"Invalid row position: {pos}"
    if not _jxa_mouse_click(cx, cy):
        return False, "CoreGraphics click failed"
    return True, ""


def _wait_for_song_page(name: str, timeout: float = 5.0) -> Optional[str]:
    """After clicking a pop-over Song row, poll for the song detail page
    to render — confirmed by the presence of a track group whose description
    matches ``name`` inside the album-context list.

    Returns the AppleScript path to the matched track group, or None on
    timeout. The path is suitable for subsequent position/hover queries.
    """
    safe_name = _escape_for_applescript(name)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        # Section index varies by page layout (sometimes album section is
        # list 1, sometimes list 2 with header sections preceding it).
        # Search every list and return the index of the one containing our
        # track. Returns "0" if no section has the track yet.
        ok, found_idx = run_applescript(
            f"""
tell application "System Events"
    tell process "Music"
        try
            set lst to list 1 of scroll area 2 of splitter group 1 of window 1
            set sectionCount to count of lists of lst
            repeat with i from 1 to sectionCount
                try
                    set sec to list i of lst
                    if exists (first group of sec whose description is "{safe_name}") then
                        return i as text
                    end if
                end try
            end repeat
            return "0"
        on error
            return "0"
        end try
    end tell
end tell"""
        )
        if ok and found_idx.strip().isdigit() and int(found_idx.strip()) > 0:
            i = int(found_idx.strip())
            return (
                f"first group of list {i} of list 1 of scroll area 2 of "
                f'splitter group 1 of window 1 whose description is "{safe_name}"'
            )
        time.sleep(0.2)
    return None


# -----------------------------------------------------------------------------
# Public ui_* entrypoints — thin compositions of the primitives above.
# -----------------------------------------------------------------------------


def ui_search_catalog(query: str) -> tuple[bool, list[dict], str]:
    """Search the Apple Music catalog via Music.app's search field.

    Types the query into the search field, submits it, and parses
    the "Top Results" section from the results page.

    Wraps the search flow in a single transparent retry: if the first
    attempt fails (transient UI flake — popover state, focus jitter,
    user moved the mouse mid-flow, cached search-field path went stale),
    sleep ~1s and try once more. Two attempts total. Real users WILL
    interact with the keyboard/mouse during automation; this absorbs
    the most common interference modes without surfacing as a hard fail.

    Args:
        query: Search query (e.g. "Radiohead Creep", "Taylor Swift")

    Returns:
        Tuple of (success, results, error).
        Each result dict has: name, type ("Song", "Album", "Artist", etc.),
        artist (if applicable), and index (position in results).
        error is an empty string on success; a human-readable message otherwise.
    """
    if denied := _ui_denied("Searching the catalog without an API sign-in"):
        return False, [], denied
    if not query or not query.strip():
        return False, [], "Empty query"

    last_err = ""
    for attempt in range(2):
        if attempt > 0:
            time.sleep(1.0)
        try:
            ok, err = _focus_search_field(query)
            if not ok:
                last_err = err
                continue
            ok, raw = _wait_for_top_results()
        except FocusLost as lost:
            return False, [], str(lost)
        if not ok:
            last_err = raw
            continue
        if not raw:
            return True, [], ""
        return True, _parse_top_results(raw), ""
    return False, [], last_err


def ui_clear_search() -> None:
    """Clear the Music.app search field and dismiss search."""
    if _ui_denied("Clearing Music's search field"):
        return
    run_applescript(
        f"""
tell application "System Events"
    tell process "Music"
        set searchField to {_get_search_field()}
        set focused of searchField to true
        delay 0.2
        set value of searchField to ""
        delay 0.2
        if frontmost then key code 53
    end tell
end tell"""
    )


def ui_play_result(result_name: str) -> tuple[bool, str]:
    """Play a catalog item from search results via Music.app UI.

    Must be called after ui_search_catalog() with results visible.
    Hovers over the result to reveal the play checkbox and clicks it.

    Args:
        result_name: Exact name of the result to play (as returned by ui_search_catalog)

    Returns:
        Tuple of (success, message)
    """
    ok, err = _hover_then_click_subelement(
        result_name,
        "set inner to checkbox 1 of e",
    )
    if not ok:
        if err == "sub-element not visible after hover":
            return False, f"Play checkbox not visible after hover for '{result_name}'"
        return False, err

    playing, now_playing = _verify_track_playing(result_name)
    if playing:
        return True, f"Playing: {result_name}"
    if _check_playing():
        return False, f"Clicked play but got '{now_playing}' instead of '{result_name}'"
    return False, f"Clicked play on '{result_name}' but playback didn't start"


def _play_search_card(card: dict) -> tuple[bool, str]:
    """Play a macOS 27 search card. Pressing one may play the song or open its
    album, so if nothing starts, play the song from the page that opened."""
    name = card["name"]
    press = """
                                click e
                                return "PRESSED\""""
    ok, res = run_applescript(
        f"""
tell application "System Events"
    tell process "Music"
{_search_cards_script(press, card["id"] + ",")}
        return "NOT_FOUND"
    end tell
end tell"""
    )
    if not ok or res.strip() != "PRESSED":
        return False, f"Could not find '{name}' in search results"
    if _verify_track_playing(name, timeout=4.0)[0] and _check_playing():
        return True, f"Playing: {name}"
    return _play_table_row(name)


def ui_play_result_by_query(query: str) -> tuple[bool, str]:
    """Search catalog via UI and play the first song result.

    Convenience function that combines ui_search_catalog + ui_play_result.

    Args:
        query: Search query (e.g. "Radiohead Creep")

    Returns:
        Tuple of (success, message)
    """
    if denied := _ui_denied("Playing a catalog item that isn't in your library"):
        return False, denied
    ok, results, why = ui_search_catalog(query)
    if not ok or not results:
        ui_clear_search()
        return False, why or f"No results found for '{query}'"

    # Find first song result
    target = None
    for r in results:
        if r["type"] == "Song":
            target = r
            break
    if target is None:
        target = results[0]
        if target.get("id"):
            ui_clear_search()
            return False, f"No song found for '{query}'"

    try:
        ok, msg = _play_search_card(target) if target.get("id") else ui_play_result(target["name"])
    except FocusLost as lost:
        ok, msg = False, str(lost)
    ui_clear_search()
    return ok, msg


def library_snapshot() -> tuple[bool, dict]:
    """Capture a full snapshot of the Music library for integrity checking.

    Returns a dict with:
        - track_count: total library tracks
        - playback: dict with player state, volume, shuffle, repeat, current track
        - playlists: dict mapping playlist name -> list of {name, artist, album}

    This is intentionally thorough (captures full track lists) so diffs can
    detect any accidental additions, removals, or reorders.
    """
    # Get total track count
    ok, count_str = run_applescript(
        'tell application "Music" to return (count of tracks of library playlist 1) as text'
    )
    if not ok:
        return False, {"error": f"Failed to count tracks: {count_str}"}
    try:
        track_count = int(count_str.strip())
    except ValueError:
        return False, {"error": f"Invalid track count: {count_str}"}

    # Get playback state
    ok, pb_str = run_applescript(
        """
tell application "Music"
    set ps to player state as text
    set v to (sound volume) as text
    set sh to (shuffle enabled) as text
    set rp to song repeat as text
    set ct to ""
    set ca to ""
    set calb to ""
    try
        set ct to name of current track
        set ca to artist of current track
        set calb to album of current track
    end try
    return ps & return & v & return & sh & return & rp & return & ct & return & ca & return & calb
end tell"""
    )
    playback_state = {}
    if ok and pb_str:
        lines = pb_str.strip().split("\n")
        playback_state = {
            "player_state": lines[0] if len(lines) > 0 else "unknown",
            "volume": int(lines[1]) if len(lines) > 1 and lines[1].strip().isdigit() else 0,
            "shuffle": lines[2].strip() == "true" if len(lines) > 2 else False,
            "repeat": lines[3].strip() if len(lines) > 3 else "unknown",
            "current_track": lines[4].strip() if len(lines) > 4 and lines[4].strip() else None,
            "current_artist": lines[5].strip() if len(lines) > 5 and lines[5].strip() else None,
            "current_album": lines[6].strip() if len(lines) > 6 and lines[6].strip() else None,
        }

    # Get all user playlists and their contents, with folder paths
    ok, playlist_data = run_applescript(
        """
tell application "Music"
    set r to ""
    repeat with p in user playlists
        set pName to name of p
        set pKind to smart of p
        if pKind is false and pName is not "Music" and pName is not "Music Videos" then
            -- Build folder path
            set folderPath to ""
            try
                set current to p
                set pathParts to {}
                repeat
                    try
                        set current to parent of current
                        set beginning of pathParts to name of current
                    on error
                        exit repeat
                    end try
                end repeat
                if (count of pathParts) > 0 then
                    set AppleScript's text item delimiters to "/"
                    set folderPath to pathParts as text
                    set AppleScript's text item delimiters to ""
                end if
            end try
            set r to r & "PLAYLIST:" & pName & "|||FOLDER:" & folderPath & return
            repeat with t in tracks of p
                try
                    set r to r & name of t & "|||" & artist of t & "|||" & album of t & return
                on error
                    -- skip inaccessible tracks (broken file references, error -1728)
                end try
            end repeat
        end if
    end repeat
    -- Also list folder playlists
    repeat with f in folder playlists
        set fPath to ""
        try
            set current to f
            set pathParts to {}
            repeat
                try
                    set current to parent of current
                    set beginning of pathParts to name of current
                on error
                    exit repeat
                end try
            end repeat
            if (count of pathParts) > 0 then
                set AppleScript's text item delimiters to "/"
                set fPath to pathParts as text
                set AppleScript's text item delimiters to ""
            end if
        end try
        set r to r & "FOLDER:" & name of f & "|||PATH:" & fPath & return
    end repeat
    return r
end tell"""
    )
    if not ok:
        return False, {"error": f"Failed to get playlists: {playlist_data}"}

    playlists = {}
    folders = {}
    current_playlist = None
    for line in playlist_data.strip().split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("PLAYLIST:"):
            # Format: PLAYLIST:name|||FOLDER:path
            parts = line.split("|||FOLDER:")
            pl_name = parts[0][9:]
            folder_path = parts[1] if len(parts) > 1 else ""
            full_path = f"{folder_path}/{pl_name}" if folder_path else pl_name
            current_playlist = full_path
            playlists[full_path] = {"folder": folder_path, "tracks": []}
        elif line.startswith("FOLDER:"):
            # Format: FOLDER:name|||PATH:parent_path
            current_playlist = None  # Folder lines end any playlist track context
            parts = line.split("|||PATH:")
            f_name = parts[0][7:]
            parent_path = parts[1] if len(parts) > 1 else ""
            full_path = f"{parent_path}/{f_name}" if parent_path else f_name
            folders[full_path] = {"name": f_name, "parent": parent_path}
        elif current_playlist is not None and "|||" in line:
            parts = line.split("|||")
            if len(parts) >= 3:
                playlists[current_playlist]["tracks"].append(
                    {
                        "name": parts[0],
                        "artist": parts[1],
                        "album": parts[2],
                    }
                )

    return True, {
        "track_count": track_count,
        "playback": playback_state,
        "playlists": playlists,
        "folders": folders,
    }


def library_diff(before: dict, after: dict) -> dict:
    """Compare two library snapshots and return differences.

    Args:
        before: snapshot dict from library_snapshot()
        after: snapshot dict from library_snapshot()

    Returns:
        Dict with:
            - track_count_change: int (positive = added, negative = removed)
            - playback_changes: dict of changed playback settings
            - playlists_added: list of playlist names
            - playlists_removed: list of playlist names
            - playlists_changed: dict of {name: {added: [...], removed: [...]}}
            - is_clean: True if no library changes detected (playback state changes are tracked separately)
    """
    # Compare playback state
    before_pb = before.get("playback", {})
    after_pb = after.get("playback", {})
    playback_changes = {}
    for key in ["player_state", "volume", "shuffle", "repeat", "current_track", "current_artist"]:
        if before_pb.get(key) != after_pb.get(key):
            playback_changes[key] = {"before": before_pb.get(key), "after": after_pb.get(key)}

    result = {
        "track_count_change": after.get("track_count", 0) - before.get("track_count", 0),
        "playback_changes": playback_changes,
        "playlists_added": [],
        "playlists_removed": [],
        "playlists_changed": {},
        "is_clean": True,
    }

    before_pl = before.get("playlists", {})
    after_pl = after.get("playlists", {})

    # Find added/removed playlists
    for name in after_pl:
        if name not in before_pl:
            result["playlists_added"].append(name)
    for name in before_pl:
        if name not in after_pl:
            result["playlists_removed"].append(name)

    # Compare track lists for playlists that exist in both
    # Handle both old format (list) and new format (dict with "tracks" key)
    def _get_tracks(pl_entry):
        if isinstance(pl_entry, list):
            return pl_entry
        if isinstance(pl_entry, dict):
            return pl_entry.get("tracks", [])
        return []

    for name in before_pl:
        if name in after_pl:
            before_tracks = {f"{t['name']}|{t['artist']}" for t in _get_tracks(before_pl[name])}
            after_tracks = {f"{t['name']}|{t['artist']}" for t in _get_tracks(after_pl[name])}
            added = after_tracks - before_tracks
            removed = before_tracks - after_tracks
            if added or removed:
                result["playlists_changed"][name] = {
                    "added": list(added),
                    "removed": list(removed),
                }

    # Compare folders
    before_folders = set(before.get("folders", {}).keys())
    after_folders = set(after.get("folders", {}).keys())
    result["folders_added"] = list(after_folders - before_folders)
    result["folders_removed"] = list(before_folders - after_folders)

    # Determine if clean (library changes only — playback state changes don't count)
    if (
        result["track_count_change"] != 0
        or result["playlists_added"]
        or result["playlists_removed"]
        or result["playlists_changed"]
        or result["folders_added"]
        or result["folders_removed"]
    ):
        result["is_clean"] = False

    return result


# --- playlist sort --------------------------------------------------------

_SORT_ROWS_FIELDS = ("name", "artist", "album", "disc", "track", "year")


def get_playlist_sort_rows(persistent_id: str) -> tuple[bool, Any]:
    """The playlist's kind ("user", "smart" or "subscription") and one row per
    track, in playlist order: {name, artist, album, disc, track, year}.

    Each field is one Apple Event for the whole playlist, so this stays fast
    on long playlists. Returns (True, (kind, rows)) or (False, error)."""
    safe = _escape_for_applescript(persistent_id)
    script = f"""
    tell application "Music"
        try
            set p to first playlist whose persistent ID is "{safe}"
        on error
            return "ERROR:Playlist not found"
        end try
        set plKind to "user"
        if class of p is subscription playlist then
            set plKind to "subscription"
        else if class of p is not user playlist then
            set plKind to "other"
        else if smart of p then
            set plKind to "smart"
        end if
        set c to count of tracks of p
        if c is 0 then return plKind
        set f1 to name of every track of p
        set f2 to artist of every track of p
        set f3 to album of every track of p
        set f4 to disc number of every track of p
        set f5 to track number of every track of p
        set f6 to year of every track of p
        set rows to {{plKind}}
        set us to (character id 31)
        repeat with i from 1 to c
            set end of rows to (item i of f1) & us & (item i of f2) & us & (item i of f3) & us & ((item i of f4) as text) & us & ((item i of f5) as text) & us & ((item i of f6) as text)
        end repeat
        set AppleScript's text item delimiters to (character id 30)
        return rows as text
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output
    if output.startswith("ERROR:"):
        return False, output[6:]
    kind, *lines = output.split("\x1e")
    rows = []
    for line in lines:
        fields = line.split("\x1f")
        if len(fields) != len(_SORT_ROWS_FIELDS):
            return False, f"Unexpected reply from Music.app: {line[:80]}"
        rows.append(dict(zip(_SORT_ROWS_FIELDS, fields)))
    return True, (kind.strip(), rows)


# Tracks copied per osascript call when copying in a given order.
_ORDERED_COPY_PAGE = 50


def copy_tracks_in_order(
    source_id: str, dest_id: str, indices: list[int], expected_count: int
) -> tuple[bool, Any]:
    """Duplicate source tracks into dest in the order of ``indices`` (1-based
    track positions in the source). Each page checks the source still has
    ``expected_count`` tracks, since positions are only valid if it hasn't
    changed. A track Music.app refuses is skipped and named.

    Returns (True, (tracks_in_destination, refused_names)) or (False, error)."""
    safe_source = _escape_for_applescript(source_id)
    safe_dest = _escape_for_applescript(dest_id)
    refused: list[str] = []
    copied = 0
    for start in range(0, len(indices), _ORDERED_COPY_PAGE):
        page = indices[start : start + _ORDERED_COPY_PAGE]
        listed = ", ".join(str(int(i)) for i in page)
        script = f"""
    tell application "Music"
        try
            set src to first playlist whose persistent ID is "{safe_source}"
            set dest to first user playlist whose persistent ID is "{safe_dest}"
        on error
            return "ERROR:Playlist not found"
        end try
        if (count of tracks of src) is not {int(expected_count)} then return "ERROR:CHANGED"
        set skipped to ""
        repeat with i in {{{listed}}}
            set n to contents of i
            try
                duplicate track n of src to dest
            on error
                try
                    set skipped to skipped & linefeed & (name of track n of src)
                on error
                    set skipped to skipped & linefeed & "track " & n
                end try
            end try
        end repeat
        return ((count of tracks of dest) as text) & skipped
    end tell
    """
        success, output = run_applescript(script)
        if not success:
            return False, output
        if output == "ERROR:CHANGED":
            return False, _PLAYLIST_CHANGED
        if output.startswith("ERROR:"):
            return False, output[6:]
        header, *names = output.split("\n")
        try:
            copied = int(header)
        except ValueError:
            return False, f"Unexpected reply from Music.app: {output[:80]}"
        refused.extend(names)
    return True, (copied, refused)


def clear_playlist(persistent_id: str) -> tuple[bool, Any]:
    """Remove every track from a user playlist (the songs stay in the library),
    in ranges from the end. Returns (True, tracks_left) or (False, error)."""
    safe = _escape_for_applescript(persistent_id)
    script = f"""
    tell application "Music"
        try
            set p to first user playlist whose persistent ID is "{safe}"
        on error
            return "ERROR:Playlist not found"
        end try
        if smart of p then return "ERROR:Smart playlists can't be edited"
        repeat 400 times
            set n to count of tracks of p
            if n is 0 then exit repeat
            set a to n - 499
            if a < 1 then set a to 1
            delete (tracks a thru n of p)
        end repeat
        return (count of tracks of p) as text
    end tell
    """
    success, output = run_applescript(script)
    if not success:
        return False, output
    if output.startswith("ERROR:"):
        return False, output[6:]
    try:
        return True, int(output)
    except ValueError:
        return False, f"Unexpected reply from Music.app: {output[:80]}"


def delete_playlist_by_id(persistent_id: str) -> tuple[bool, str]:
    """Delete exactly the user playlist with this persistent ID; no name fallback."""
    safe = _escape_for_applescript(persistent_id)
    script = f"""
    tell application "Music"
        try
            set p to first user playlist whose persistent ID is "{safe}"
        on error
            return "ERROR:Playlist not found"
        end try
        set nm to name of p
        delete p
        return "Deleted playlist: " & nm
    end tell
    """
    success, output = run_applescript(script)
    if output.startswith("ERROR:"):
        return False, output[6:]
    return success, output


def playlist_track_count(persistent_id: str) -> Optional[int]:
    """Number of tracks in the playlist with this persistent ID, or None."""
    safe = _escape_for_applescript(persistent_id)
    ok, out = run_applescript(
        f'tell application "Music" to count tracks of (first playlist whose persistent ID is "{safe}")'
    )
    try:
        return int(out) if ok else None
    except ValueError:
        return None
