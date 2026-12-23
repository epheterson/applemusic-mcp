"""MCP server for Apple Music - Cross-platform playlist and library management.

On macOS, additional AppleScript-powered tools are available for playback control,
deleting tracks from playlists, and other operations not supported by the REST API.
"""

import csv
import functools
import io
import json
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass
from enum import Enum
from importlib.util import find_spec
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from urllib3.exceptions import MaxRetryError

# mcp 2.0 (2026-07-28) renamed the module and the class; everything we use of it
# — the constructor's positional name, `.tool(annotations=...)`, `.resource(uri)`,
# and `.run()` — is signature-compatible, so one alias covers both majors. Verified
# with a real JSON-RPC handshake against each: identical tool list, identical
# annotation wire format.
try:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP
except ModuleNotFoundError:  # mcp 2.x
    from mcp.server.mcpserver import MCPServer as FastMCP
from mcp.types import ToolAnnotations

from .auth import (
    get_developer_token,
    get_user_token,
    get_config_dir,
    get_user_preferences,
    resolve_developer_token,
    has_any_developer_token,
    can_generate_developer_token,
    developer_token_info,
    has_user_token,
    secret_get,
    secret_delete,
)
from . import applescript as asc
from . import amp_api
from .track_cache import get_track_cache, get_cache_dir
from . import audit_log
from . import __version__ as _pkg_version
from . import paths
from . import capabilities
from . import macperms
from . import playlist_sort

# Check if AppleScript is available (macOS only)
APPLESCRIPT_AVAILABLE = asc.is_available()

# Max characters for track listing output
MAX_OUTPUT_CHARS = 50000

# Minimum digits for a string to be considered a catalog ID (new ones have 10,
# songs from the early store 7 or 8)
MIN_CATALOG_ID_LENGTH = 7


class EntityType(Enum):
    """Types of Apple Music entities."""

    TRACK = "track"
    ALBUM = "album"
    ARTIST = "artist"
    PLAYLIST = "playlist"
    GENRE = "genre"


class InputType(Enum):
    """How the input was interpreted."""

    CATALOG_ID = "catalog_id"  # All digits, 9+ chars: "1440783617"
    LIBRARY_ID = "library_id"  # Starts with "i.": "i.ABC123"
    PLAYLIST_ID = "playlist_id"  # Starts with "p.": "p.ABC123"
    ALBUM_ID = "album_id"  # Starts with "l.": "l.ABC123"
    PERSISTENT_ID = "persistent_id"  # 12+ hex chars: "ABC123DEF456"
    NAME = "name"  # Plain name to search for
    JSON_OBJECT = "json_object"  # From JSON array


@dataclass
class ResolvedInput:
    """Result of resolving a user input to an entity reference."""

    input_type: InputType
    value: str  # The ID or name
    artist: str = ""  # Artist hint for disambiguation
    raw: str = ""  # Original input string
    error: str | None = None  # Error message if resolution failed


@dataclass
class FuzzyMatchResult:
    """Result of a fuzzy match operation."""

    matched_name: str  # The actual name that was matched
    query: str  # The original query
    normalized_query: str  # The normalized query used for matching
    normalized_match: str  # The normalized matched name
    transformations: list[str]  # List of transformations applied
    match_type: str  # "exact", "fuzzy", "fuzzy_partial", "partial" or "other_artist"
    wanted_artist: str = ""  # Set for "other_artist": the artist that wasn't found


@dataclass
class ResolvedPlaylist:
    """Result of resolving a playlist parameter.

    Contains all available identifiers for a playlist. Different functions
    need different identifiers:
    - API operations prefer api_id for performance
    - AppleScript operations require applescript_name
    - Some operations need persistent_id

    Resolution should populate as many as possible so callers can choose.
    """

    api_id: str | None = None  # API playlist ID (p.XXX) for REST calls
    applescript_name: str | None = None  # Playlist name for AppleScript operations
    persistent_id: str | None = None  # Hex ID from AppleScript (e.g., 583528883966122E)
    name: str | None = None  # The playlist's real name when picked by persistent ID

    @property
    def label(self) -> str | None:
        """The name to show people: the real name even when picked by ID."""
        return self.name or self.applescript_name
    raw_input: str = ""  # Original input from user
    error: str | None = None  # Error message if resolution failed
    fuzzy_match: FuzzyMatchResult | None = None  # Fuzzy match details if applicable


def truncate(s: str, max_len: int) -> str:
    """Truncate string with ellipsis if longer than max_len."""
    return s[:max_len] + "..." if len(s) > max_len else s


def _deduplicate_by_id(
    items: list[dict], id_key: str = "id", keep_no_id: bool = False
) -> list[dict]:
    """Remove duplicate items based on ID field.

    Args:
        items: List of dicts to deduplicate
        id_key: Key to use for ID lookup (default "id")
        keep_no_id: If True, keep items without an ID (default False)

    Returns:
        List with duplicates removed, preserving order
    """
    seen_ids: set[str] = set()
    unique = []
    for item in items:
        item_id = item.get(id_key, "")
        if item_id:
            if item_id not in seen_ids:
                seen_ids.add(item_id)
                unique.append(item)
        elif keep_no_id:
            unique.append(item)
    return unique


def _format_fuzzy_match(fuzzy: FuzzyMatchResult | None) -> str:
    """Format fuzzy match information for display.

    Args:
        fuzzy: Fuzzy match result or None

    Returns:
        Formatted string describing the fuzzy match, or empty string if None
    """
    if not fuzzy:
        return ""

    parts = [f"\n🔍 Fuzzy match: '{fuzzy.query}' → '{fuzzy.matched_name}'"]

    if fuzzy.match_type == "exact":
        return ""  # Don't show anything for exact matches

    if fuzzy.match_type == "partial":
        parts.append(f"   Match type: Partial substring match")
    elif fuzzy.match_type == "fuzzy":
        parts.append(f"   Match type: Fuzzy match")
        if fuzzy.transformations:
            trans_str = ", ".join(fuzzy.transformations)
            parts.append(f"   Transformations: {trans_str}")
    elif fuzzy.match_type == "fuzzy_partial":
        parts.append(f"   Match type: Fuzzy partial match")
        if fuzzy.transformations:
            trans_str = ", ".join(fuzzy.transformations)
            parts.append(f"   Transformations: {trans_str}")
    elif fuzzy.match_type == "other_artist":
        parts.append("   Match type: Title only, by a different artist")

    return "\n".join(parts)


def _normalize_for_match(s: Optional[str]) -> str:
    """Canonical normalizer for matching a user string against a candidate name.

    This is the single source of truth for "do these two strings match" across
    every comparison point (track/artist/album/playlist lookups). Both the user
    query and the candidate are run through it before comparison, so cosmetic
    differences never cause a miss. See :func:`_loose_contains`.

    Folds, in order:
      1. case (lowercase) and surrounding whitespace
      2. **diacritics** via NFD — ``café → cafe`` (must precede step 4, or the
         accented codepoint is stripped to nothing and ``café → caf`` instead)
      3. ``&`` → ``and`` (before step 4 strips it)
      4. all remaining punctuation — smart/straight quotes (U+2019 ≈ U+0027),
         ellipses, hyphens, emoji — to nothing (issue #26)
      5. collapsed internal whitespace
    """
    # None-safe: callers pass values straight from .get()/optional fields.
    if not s:
        return ""
    # 0. NFKC: full-width Latin and digits to ASCII ("ＡＢＣ１" → "ABC1"),
    #    half-width kana to full-width.
    s = unicodedata.normalize("NFKC", s)
    # 1. Lowercase and strip
    s = s.lower().strip()
    # 2. Fold Latin diacritics (café → cafe) BEFORE stripping punctuation below,
    #    so the accented letter collapses to its base form instead of vanishing.
    #    Only the Combining Diacritical Marks block is dropped: the kana voicing
    #    marks (U+3099/U+309A) carry meaning (が is not か) and are recomposed.
    s = _fold_latin_marks(s)
    # 3. Normalize ampersand to its word form before punctuation is stripped.
    s = s.replace("&", "and")
    # 4. Word-joiners (hyphen, en/em dash, slash, underscore) become spaces so
    #    tokens stay distinct: "Peek-A-Boo" → "peek a boo", NOT "peekaboo" —
    #    the latter would let a query like "kabo" cross the original hyphen
    #    boundary and false-match. Matches _normalize_with_tracking's hyphen
    #    handling.
    s = re.sub(r"[-–—/_]+", " ", s)
    # 5. Strip the remaining punctuation (quote variants, ellipsis, emoji) to
    #    nothing, so intra-word marks fold away ("don't" → "dont", not "don t")
    #    and smart vs straight punctuation cannot cause a mismatch.
    #    Letters and digits of every script stay: an ASCII-only class turned
    #    every Chinese, Japanese, Korean or Cyrillic title into "", so any two of
    #    them compared equal.
    s = _strip_symbols(s)
    # 6. Collapse multiple spaces
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _loose_contains(needle: Optional[str], haystack: Optional[str]) -> bool:
    """True if `needle` matches inside `haystack` after canonical normalization.

    The single comparison primitive that replaces ad-hoc
    ``needle.lower() in haystack.lower()`` checks. Normalizing both sides folds
    away smart quotes, accents, ``&``/``and`` and other cosmetic differences
    that plain substring matching misses (issue #26). An empty/normalizes-empty
    needle imposes no constraint (mirrors ``"" in x`` being True), so it is a
    drop-in for the existing ``if query and query.lower() not in name`` guards.
    """
    n = _normalize_for_match(needle)
    if not n:
        return True
    return n in _normalize_for_match(haystack)


def _loose_equals(a: Optional[str], b: Optional[str]) -> bool:
    """True if `a` and `b` are equal after canonical normalization."""
    return _normalize_for_match(a) == _normalize_for_match(b)


def _song_key(name: str, artist: Optional[str]) -> tuple[str, str]:
    return name.strip().lower(), _normalize_for_match(artist)


def _fold_latin_marks(s: str) -> str:
    """Drop Latin combining diacritics (café → cafe) but keep the kana voicing
    marks, which change the word (が is not か); recompose with NFC."""
    return unicodedata.normalize(
        "NFC",
        "".join(c for c in unicodedata.normalize("NFD", s) if not "\u0300" <= c <= "\u036f"),
    )


def _strip_symbols(s: str) -> str:
    """Remove punctuation and emoji, keeping letters and digits of every script.
    The modifier apostrophes (U+02B9–U+02BF) are letters to Unicode but quotes in
    a title ("Itʼs"), so they go too."""
    # Combining marks stay: in Devanagari or Thai a vowel sign is part of the
    # word, and dropping it would make different titles equal.
    return "".join(
        c for c in s
        if (c.isspace() or unicodedata.category(c)[0] in "LNM") and not "\u02b9" <= c <= "\u02bf"
    )


def _normalize_with_tracking(name: str) -> tuple[list[str], list[str]]:
    """Normalize a name for fuzzy matching and track transformations applied.

    Applies various normalization rules and returns normalized variations
    plus a list of which transformations were applied.

    Args:
        name: The name to normalize

    Returns:
        Tuple of (normalized_variations, transformations_applied)
    """
    transformations = []

    # Step 1: Lowercase and strip (NFKC first: full-width Latin → ASCII)
    name = unicodedata.normalize("NFKC", name).lower().strip()

    # Step 2: Remove diacritics (café → cafe)
    folded = _fold_latin_marks(name)
    if folded != name:
        name = folded
        transformations.append("removed diacritics")

    # Step 3: Strip leading articles (The Beatles → Beatles)
    for article in [r"\bthe\s+", r"\ban\s+", r"\ba\s+"]:
        if re.match(article, name):
            name = re.sub(f"^{article}", "", name)
            clean_article = article.replace(r"\b", "").replace(r"\s+", "").strip()
            transformations.append(f"removed article '{clean_article}'")
            break

    # Step 4: Normalize "and" / "&"
    if " and " in name:
        variations = [name, name.replace(" and ", " & ")]
        transformations.append("'and' ↔ '&'")
    elif " & " in name:
        variations = [name, name.replace(" & ", " and ")]
        transformations.append("'and' ↔ '&'")
    else:
        variations = [name]

    # Step 5: Normalize music-specific abbreviations
    abbrev_map = {
        r"\bfeat\.?\s": "ft ",
        r"\bfeaturing\s": "ft ",
        r"\bft\.?\s": "ft ",
        r"\bw/\s": "with ",
    }
    for pattern, replacement in abbrev_map.items():
        if re.search(pattern, name):
            name = re.sub(pattern, replacement, name)
            transformations.append(f"normalized '{pattern}' to '{replacement.strip()}'")

    # Step 6: Normalize apostrophes and quotes
    if any(char in name for char in ["'", "'", "`", '"', '"', '"']):
        name = name.replace("'", "").replace("'", "").replace("`", "")
        name = name.replace('"', "").replace('"', "").replace('"', "")
        transformations.append("removed quotes/apostrophes")

    # Step 7: Normalize hyphens to spaces
    if "-" in name:
        name = name.replace("-", " ")
        transformations.append("hyphens → spaces")

    # Step 8: Remove emojis and special characters (keep only alphanumeric and spaces)
    cleaned = _strip_symbols(name)
    if cleaned != name:
        transformations.append("removed special characters/emojis")
        name = cleaned

    # Step 9: Collapse multiple spaces
    if re.search(r"\s{2,}", name):
        name = re.sub(r"\s+", " ", name).strip()
        transformations.append("normalized whitespace")

    # Also generate variations for "and" / "&" substitution
    all_variations = []
    for variant in variations:
        # Apply all transformations to each variant
        v = _fold_latin_marks(variant)
        for article in [r"\bthe\s+", r"\ban\s+", r"\ba\s+"]:
            v = re.sub(f"^{article}", "", v)
        for pattern, replacement in abbrev_map.items():
            v = re.sub(pattern, replacement, v)
        v = v.replace("'", "").replace("'", "").replace("`", "")
        v = v.replace('"', "").replace('"', "").replace('"', "")
        v = v.replace("-", " ")
        v = _strip_symbols(v)
        v = re.sub(r"\s+", " ", v).strip()
        all_variations.append(v)

    return all_variations, transformations


def _fuzzy_match_entity(
    query: str,
    candidates: list[dict],
    name_extractor: Callable[[dict], str],
) -> tuple[dict | None, FuzzyMatchResult | None]:
    """Generic 3-pass fuzzy matching for any entity type.

    Matching priority:
    1. Exact match (case-insensitive) - fastest, no normalization
    2. Partial match (query contained in name) - fast, just substring
    3. Fuzzy match (normalized with transformations) - slowest, only if needed

    Args:
        query: The search query from the user
        candidates: List of candidate entities to match against
        name_extractor: Function to extract name string from a candidate dict

    Returns:
        Tuple of (matched_entity, fuzzy_match_result)
        - matched_entity: The dict from candidates that matched, or None
        - fuzzy_match_result: Details about the match if fuzzy/partial, None if exact
    """
    if not candidates:
        return None, None

    query_lower = query.lower()

    # PASS 1: Exact match (fastest - no normalization)
    for candidate in candidates:
        candidate_name = name_extractor(candidate)
        if query_lower == candidate_name.lower():
            return candidate, None  # Exact match, no fuzzy result

    # PASS 2: Partial match (fast - just substring check)
    partial_match = None
    partial_match_name = None
    for candidate in candidates:
        candidate_name = name_extractor(candidate)
        if query_lower in candidate_name.lower():
            partial_match = candidate
            partial_match_name = candidate_name
            break  # Take first partial match

    # PASS 3: Fuzzy match (slowest - only if no exact/partial). A query that
    # normalizes to nothing (emoji or symbols only) would match every name.
    if partial_match is None and _normalize_for_match(query):
        normalized_variations, transformations = _normalize_with_tracking(query)

        for candidate in candidates:
            candidate_name = name_extractor(candidate)
            candidate_variations, _ = _normalize_with_tracking(candidate_name)

            for query_variant in normalized_variations:
                for candidate_variant in candidate_variations:
                    # Check exact match after normalization
                    if query_variant == candidate_variant:
                        fuzzy_result = FuzzyMatchResult(
                            matched_name=candidate_name,
                            query=query,
                            normalized_query=query_variant,
                            normalized_match=candidate_variant,
                            transformations=transformations,
                            match_type="fuzzy",
                        )
                        return candidate, fuzzy_result
                    # Check partial match after normalization (query contained in candidate)
                    if query_variant in candidate_variant:
                        fuzzy_result = FuzzyMatchResult(
                            matched_name=candidate_name,
                            query=query,
                            normalized_query=query_variant,
                            normalized_match=candidate_variant,
                            transformations=transformations + ["partial normalized match"],
                            match_type="fuzzy_partial",
                        )
                        return candidate, fuzzy_result

    # Return partial match if found (after checking fuzzy didn't find better)
    if partial_match:
        fuzzy_result = FuzzyMatchResult(
            matched_name=partial_match_name,
            query=query,
            normalized_query=query_lower,
            normalized_match=partial_match_name.lower(),
            transformations=["partial substring match"],
            match_type="partial",
        )
        return partial_match, fuzzy_result

    return None, None


def get_timestamp() -> str:
    """Get timestamp for unique filenames (YYYYMMDD_HHMMSS)."""
    return time.strftime("%Y%m%d_%H%M%S")


_EXPORT_TTL_S = 7 * 24 * 3600  # exports older than this are GC'd on the next write
_EXPORT_MAX_FILES = 50  # hard cap on retained exports regardless of age


def _gc_exports(cache_dir: Path) -> None:
    """Keep the export dir bounded so artifacts never accumulate forever (release
    contract: "cleans up after itself"). Drops timestamped export files older than
    the TTL and caps the total count. Matches only ``prefix_timestamp`` exports
    (the ``*_*`` glob) so it never touches ``cache.json``, the audit log, or the
    snapshots subdir."""
    try:
        files = sorted(
            list(cache_dir.glob("*_*.csv")) + list(cache_dir.glob("*_*.json")),
            key=lambda f: f.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return
    now = time.time()
    for i, f in enumerate(files):
        try:
            if i >= _EXPORT_MAX_FILES or (now - f.stat().st_mtime) > _EXPORT_TTL_S:
                f.unlink()
        except OSError:
            pass


def format_duration(ms: int | None) -> str:
    """Format milliseconds as m:ss (e.g., 3:45).

    Args:
        ms: Duration in milliseconds. Returns empty string for None, 0, or negative values.

    Returns:
        Formatted duration string like "3:45" or empty string for invalid input.
    """
    if not ms or ms <= 0:
        return ""
    total_seconds = ms // 1000
    minutes = total_seconds // 60
    seconds = total_seconds % 60
    return f"{minutes}:{seconds:02d}"


def _rating_from_song_object(track: dict) -> str:
    """Three-state content rating for an Apple Music API song object.

    Catalog objects (`type: "songs"`) omit `contentRating` on clean tracks, so
    absent legitimately means "No" there. Library objects (`type:
    "library-songs"`) never carry the field at all -- the endpoint simply does
    not return it -- so reading absent as "No" reports every library track as
    clean without checking anything. That is the whole bug this exists to
    prevent, and on Windows/Linux the library API is the only source.
    """
    attrs = track.get("attributes", {})
    if attrs.get("contentRating") == "explicit":
        return "Yes"
    if track.get("type") == "library-songs" or str(track.get("id", "")).startswith("i."):
        return "Unknown"
    return "No"


def extract_track_data(track: dict, include_extras: bool = False) -> dict:
    """Extract track data from API response into standardized dict.

    Args:
        track: Raw track dict from Apple Music API response.
        include_extras: If True, include additional metadata (track_number, artwork, etc.)

    Returns:
        Dict with standardized keys: name, duration, artist, album, year, genre, id.
        If include_extras=True, also includes: track_number, disc_number, has_lyrics,
        catalog_id, composer, isrc, is_explicit, preview_url, artwork_url.
    """
    attrs = track.get("attributes", {})
    play_params = attrs.get("playParams", {})
    genres = attrs.get("genreNames", [])
    release_date = attrs.get("releaseDate", "") or ""

    track_id = track.get("id", "")
    name = attrs.get("name", "")
    artist = attrs.get("artistName", "")
    album = attrs.get("albumName", "")
    explicit = _rating_from_song_object(track)
    isrc = attrs.get("isrc", "")

    data = {
        "name": name,
        "duration": format_duration(attrs.get("durationInMillis", 0)),
        "artist": artist,
        "album": album,
        "year": release_date[:4] if release_date else "",
        "genre": genres[0] if genres else "",
        "explicit": explicit,
        "id": track_id,
        # Carried unconditionally: the rating verifier batches by catalog id,
        # and without it every library track falls back to a fuzzy search.
        "catalog_id": track_id if str(track_id).isdigit() else play_params.get("catalogId", ""),
    }

    if include_extras:
        previews = attrs.get("previews", [])
        data.update(
            {
                "track_number": attrs.get("trackNumber", ""),
                "disc_number": attrs.get("discNumber", ""),
                "has_lyrics": attrs.get("hasLyrics", False),
                "catalog_id": play_params.get("catalogId", ""),
                "composer": attrs.get("composerName", ""),
                "isrc": isrc,
                "is_explicit": explicit == "Yes",
                "preview_url": previews[0].get("url", "") if previews else "",
                "artwork_url": attrs.get("artwork", {})
                .get("url", "")
                .replace("{w}x{h}", "500x500"),
            }
        )

    # Cache track metadata for later ID lookups (e.g., removal by catalog ID)
    # Never cache a rating that was not actually established: the cache is
    # consulted as authoritative, and set_track_metadata refuses to overwrite,
    # so one unverified guess would become a permanent answer.
    if track_id and name and explicit in ("Yes", "No"):
        cache = get_track_cache()
        # Determine if this is a catalog or library ID
        catalog_id = track_id if track_id.isdigit() else play_params.get("catalogId", "")
        library_id = track_id if track_id.startswith("i.") else None
        cache.set_track_metadata(
            explicit=explicit,
            catalog_id=catalog_id or None,
            library_id=library_id,
            isrc=isrc or None,
            name=name,
            artist=artist,
            album=album,
        )

    return data


def write_tracks_csv(track_data: list[dict], csv_path: Path, include_extras: bool = False) -> None:
    """Write track data to CSV file.

    Args:
        track_data: List of track dicts from extract_track_data().
        csv_path: Path to write CSV file.
        include_extras: If True, include additional metadata columns.
    """
    csv_fields = ["name", "duration", "artist", "album", "year", "genre", "explicit", "id"]
    if include_extras:
        csv_fields += [
            "track_number",
            "disc_number",
            "has_lyrics",
            "catalog_id",
            "composer",
            "isrc",
            "is_explicit",
            "preview_url",
            "artwork_url",
        ]

    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(track_data)


def _format_full(t: dict) -> str:
    """Full format: Name - Artist (duration) Album [Year] Genre [Explicit] id"""
    year_str = f" [{t['year']}]" if t["year"] else ""
    genre_str = f" {t['genre']}" if t["genre"] else ""
    explicit_str = " [Explicit]" if t.get("explicit") == "Yes" else ""
    return f"{t['name']} - {t['artist']} ({t['duration']}) {t['album']}{year_str}{genre_str}{explicit_str} {t['id']}"


def _format_clipped(t: dict) -> str:
    """Clipped format: Truncated Name - Artist (duration) Album [Year] Genre [Explicit] id"""
    year_str = f" [{t['year']}]" if t["year"] else ""
    genre_str = f" {t['genre']}" if t["genre"] else ""
    explicit_str = " [Explicit]" if t.get("explicit") == "Yes" else ""
    return f"{truncate(t['name'], 35)} - {truncate(t['artist'], 22)} ({t['duration']}) {truncate(t['album'], 30)}{year_str}{genre_str}{explicit_str} {t['id']}"


def _format_compact(t: dict) -> str:
    """Compact format: Name - Artist (duration) id"""
    return f"{truncate(t['name'], 40)} - {truncate(t['artist'], 25)} ({t['duration']}) {t['id']}"


def _format_minimal(t: dict) -> str:
    """Minimal format: Name - Artist id"""
    return f"{truncate(t['name'], 30)} - {truncate(t['artist'], 20)} {t['id']}"


def format_track_list(track_data: list[dict]) -> tuple[list[str], str]:
    """Format track list with tiered display based on output size.

    Automatically selects the most detailed format that fits within MAX_OUTPUT_CHARS:
    - Full: Name - Artist (duration) Album [Year] Genre id
    - Clipped: Same as Full but with truncated Name/Artist/Album
    - Compact: Truncated Name - Artist (duration) id
    - Minimal: Truncated Name - Artist id

    Args:
        track_data: List of track dicts from extract_track_data().

    Returns:
        Tuple of (list of formatted strings, tier_name) where tier_name is
        "Full", "Clipped", "Compact", or "Minimal".
    """
    if not track_data:
        return [], "Full"

    def char_count(lines: list[str]) -> int:
        return sum(len(line) for line in lines) + max(0, len(lines) - 1)

    # Try full format first
    full_output = [_format_full(t) for t in track_data]
    if char_count(full_output) <= MAX_OUTPUT_CHARS:
        return full_output, "Full"

    # Try clipped (truncated but keeps all fields)
    clipped_output = [_format_clipped(t) for t in track_data]
    if char_count(clipped_output) <= MAX_OUTPUT_CHARS:
        return clipped_output, "Clipped"

    # Fall back to compact (drops album/year/genre)
    compact_output = [_format_compact(t) for t in track_data]
    if char_count(compact_output) <= MAX_OUTPUT_CHARS:
        return compact_output, "Compact"

    # Fall back to minimal
    return [_format_minimal(t) for t in track_data], "Minimal"


def format_output(
    items: list[dict],
    format: str = "text",
    export: str = "none",
    full: bool = False,
    file_prefix: str = "export",
    total_count: int = 0,
    offset: int = 0,
    extra_fields: tuple[str, ...] = (),
) -> str:
    """Format output with optional file export.

    Args:
        items: List of item dicts (tracks, albums, etc.)
        format: "text" for human-readable, "json", "csv", or "none" (export only)
        export: "none" (default), "csv", or "json" to write file
        full: Include all metadata in exports (extras like artwork, track numbers)
        file_prefix: Prefix for export filename
        total_count: Total items before pagination (0 = no pagination info)
        offset: Starting offset for pagination display
        extra_fields: Additional fields to keep in JSON and CSV

    Returns:
        Formatted string (text or JSON) with optional file path info
    """
    if not items:
        return "No results" if format != "json" else "[]"

    result_parts = []

    # Build response content (skip if format="none")
    if format == "json":
        # JSON response - include standard fields, optionally extras
        if full:
            result_parts.append(json.dumps(items, indent=2))
        else:
            # Filter to standard fields only
            standard_keys = {
                "name",
                "duration",
                "artist",
                "album",
                "year",
                "genre",
                "id",
                "track_count",
                "release_date",
                # Carried so a structured consumer can tell a verified-clean
                # track from one that could not be checked.
                "explicit",
            }
            standard_keys.update(extra_fields)
            filtered = [{k: v for k, v in item.items() if k in standard_keys} for item in items]
            result_parts.append(json.dumps(filtered, indent=2))
    elif format == "csv":
        # CSV response inline
        output = io.StringIO()
        if items and "duration" in items[0]:
            # `explicit` rides along so a clean_only export cannot read as
            # vetted while containing tracks that were never checked.
            csv_fields = ["name", "duration", "artist", "album", "year", "genre", "explicit", "id"]
            csv_fields.extend(extra_fields)
            if full:
                csv_fields += [
                    "track_number",
                    "disc_number",
                    "has_lyrics",
                    "catalog_id",
                    "composer",
                    "isrc",
                    "is_explicit",
                    "preview_url",
                    "artwork_url",
                ]
        else:
            csv_fields = list(items[0].keys()) if items else []
        writer = csv.DictWriter(output, fieldnames=csv_fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(items)
        result_parts.append(output.getvalue())
    elif format == "text":
        # Text response - use tiered formatting for tracks
        if items and "duration" in items[0]:
            # Track data - use tiered format
            formatted_lines, _tier = format_track_list(items)
            # Build header with pagination info if provided
            if total_count > 0 and total_count > len(items):
                start = offset + 1
                end = offset + len(items)
                result_parts.append(f"=== {start}-{end} of {total_count} tracks ===\n")
            else:
                result_parts.append(f"=== {len(items)} tracks ===\n")
            result_parts.append("\n".join(formatted_lines))
        else:
            # Non-track data (albums, artists, playlists) - simple format
            if total_count > 0 and total_count > len(items):
                start = offset + 1
                end = offset + len(items)
                result_parts.append(f"=== {start}-{end} of {total_count} items ===\n")
            else:
                result_parts.append(f"=== {len(items)} items ===\n")
            for item in items:
                if "artist" in item and "name" in item:
                    result_parts.append(
                        f"{item['name']} - {item.get('artist', '')} {item.get('id', '')}"
                    )
                elif "name" in item:
                    result_parts.append(f"{item['name']} {item.get('id', '')}")
    # format="none" - skip response body, only show export info

    # Handle file export
    if export in ("csv", "json"):
        cache_dir = get_cache_dir()
        _gc_exports(cache_dir)  # bound the export dir before writing another file
        timestamp = get_timestamp()

        if export == "csv":
            file_path = cache_dir / f"{file_prefix}_{timestamp}.csv"
            # Determine fields based on full flag
            if items and "duration" in items[0]:
                # `explicit` must ride along here too: the verification note is
                # suppressed for non-text formats on the grounds that each row
                # carries the rating, and an export file has no note at all.
                csv_fields = [
                    "name",
                    "duration",
                    "artist",
                    "album",
                    "year",
                    "genre",
                    "explicit",
                    "id",
                ]
                csv_fields.extend(extra_fields)
                if full:
                    csv_fields += [
                        "track_number",
                        "disc_number",
                        "has_lyrics",
                        "catalog_id",
                        "composer",
                        "isrc",
                        "is_explicit",
                        "preview_url",
                        "artwork_url",
                    ]
            else:
                csv_fields = list(items[0].keys()) if items else []

            with open(file_path, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=csv_fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(items)
        else:  # json
            file_path = cache_dir / f"{file_prefix}_{timestamp}.json"
            with open(file_path, "w", encoding="utf-8") as f:
                json.dump(
                    (
                        items
                        if full
                        else [
                            {
                                k: v
                                for k, v in item.items()
                                if k
                                in {
                                    "name",
                                    "duration",
                                    "artist",
                                    "album",
                                    "year",
                                    "genre",
                                    "id",
                                    "track_count",
                                    "release_date",
                                    "explicit",
                                }
                                or k in extra_fields
                            }
                            for item in items
                        ]
                    ),
                    f,
                    indent=2,
                )

        result_parts.append(f"Exported {len(items)} items: {file_path}")
        result_parts.append(f"Resource: exports://{file_path.name}")

    if not result_parts:
        return f"{len(items)} items (use export='csv' or 'json' to save)"

    return "\n".join(result_parts)


BASE_URL = "https://api.music.apple.com/v1"
DEFAULT_STOREFRONT = "us"
REQUEST_TIMEOUT = 30  # seconds

# play_track retry constants for iCloud sync
PLAY_TRACK_INITIAL_DELAY = 1.0  # seconds before first retry
PLAY_TRACK_RETRY_DELAY = 0.2  # seconds between retries
PLAY_TRACK_MAX_ATTEMPTS = 45  # total retry attempts (~10 seconds)

# auto-search-to-playlist tuning (API + UI flows)
_LIBRARY_SYNC_DEADLINE_S = 18.0  # max wait for API add-to-library to show up in local Music.app
_LIBRARY_SYNC_TICK_S = 0.5  # poll interval while waiting for sync
_VERIFY_ATTEMPTS = 3  # retries for post-add playlist verification
_VERIFY_DELAY_S = 1.0  # sleep between verification retries
# Catalog→Music.app-playlist add: how long to wait for the cloud→local iCloud sync
# before deferring (cap the caller's hold), how fast to poll, and when to fire the
# last-resort Update Cloud Library nudge if the natural fast sync hasn't landed.
_SYNC_POLL_BUDGET_S = 30.0
_SYNC_POLL_INTERVAL_S = 1.5
_SYNC_NUDGE_AFTER_S = 20.0


def get_storefront() -> str:
    """Get storefront from preferences, defaulting to 'us'."""
    prefs = get_user_preferences()
    return prefs.get("storefront", DEFAULT_STOREFRONT)


# `serverInfo.version` should be OUR version. mcp 1.x has no `version` parameter
# and reports the mcp library's own version there instead (a client would show
# "Apple Music 1.25.0"); 2.x accepts one but leaves it blank if unset. Pass it
# where it is supported.
try:
    mcp = FastMCP("Apple Music", version=_pkg_version)
except TypeError:  # mcp 1.x
    mcp = FastMCP("Apple Music")


def _tool(*args, **kwargs):
    """``mcp.tool`` that answers a permission-level refusal as tool text.

    A visible tool can still have an action its level can't run (an API-only
    browse at ``music``); the refusal raised deep inside becomes a normal
    "Error: ..." reply instead of a protocol error. The module-level name stays
    the plain function, so direct calls behave as before."""
    register = mcp.tool(*args, **kwargs)

    def decorate(fn):
        @functools.wraps(fn)
        def level_safe(*a, **kw):
            try:
                return fn(*a, **kw)
            except capabilities.CapabilityDenied as e:
                return f"Error: {e}"

        register(level_safe)
        return fn

    return decorate


# ============ MCP RESOURCES ============


@mcp.resource("exports://list")
def list_exports() -> str:
    """List all exported files in the cache directory."""
    cache_dir = get_cache_dir()
    files = sorted(cache_dir.glob("*.*"), key=lambda f: f.stat().st_mtime, reverse=True)
    if not files:
        return "No exports found"
    return "\n".join(f"{f.name} ({f.stat().st_size} bytes)" for f in files[:50])


@mcp.resource("exports://{filename}")
def read_export(filename: str) -> str:
    """Read an exported file from the cache directory."""
    # Containment must be checked on the RESOLVED path and before touching the
    # filesystem. `is_relative_to` is purely lexical: cache_dir/"../../.ssh/id_rsa"
    # satisfies it while resolving outside the cache entirely. What kept this
    # from being exploitable was the MCP SDK binding {filename} to a single path
    # segment -- a control this server does not own, so it is not one to rely on.
    cache_dir = get_cache_dir().resolve()
    candidate = Path(filename)
    if candidate.is_absolute() or ".." in candidate.parts:
        return "Invalid path"
    file_path = (cache_dir / candidate).resolve()
    if cache_dir not in file_path.parents:
        return "Invalid path"
    if not file_path.is_file():
        return f"File not found: {filename}"
    return file_path.read_text(encoding="utf-8")


def get_token_expiration_warning() -> str | None:
    """Heads-up for the GENERATED (Apple Developer) token only — it does NOT
    auto-refresh, so the user has to renew it. The harvested web-player token
    refreshes itself (re-fetched ~1 day before expiry), so it needs no warning.

    Escalates as expiry nears and stays silent until 14 days out so it doesn't
    nag: notice at ≤14 days, urgent at ≤7, and a hard error once expired."""
    data = developer_token_info()
    if data is None:
        return None  # web/harvested path auto-refreshes — nothing to warn about
    if can_generate_developer_token():
        return None  # the signing key is present — it auto-renews, no nudge needed
    days_left = (data.get("expires", 0) - time.time()) / 86400

    # Only reaches here for a keyless generated token (no .p8 to auto-renew), so
    # give plenty of runway given sparse use: notice ≤30 days, urgent ≤7.
    renew = "renew with `applemusic-mcp login --dev`"
    days = round(days_left)
    if days_left < 0:
        return f"⚠️ Apple Developer token EXPIRED — {renew} (issues a fresh 180-day token)."
    if days_left <= 7:
        return f"⚠️ Apple Developer token expires in {days} day(s) — {renew} now."
    if days_left <= 30:
        return f"ℹ️ Apple Developer token expires in {days} days — {renew} soon."
    return None

    return None


def get_headers() -> dict:
    """Get headers for API requests.

    Uses ``resolve_developer_token`` so the unified API path works with EITHER a
    generated (preferred) or harvested (fallback) developer token, plus the
    captured media-user-token.
    """
    return {
        "Authorization": f"Bearer {resolve_developer_token()}",
        "Music-User-Token": get_user_token(),
        "Content-Type": "application/json",
        # The harvested AMPWebPlay web-player token is origin-bound: api.music.apple.com
        # returns 401 without this header. Generated (paid) tokens ignore it, so it's
        # safe to send unconditionally.
        "Origin": "https://music.apple.com",
    }


def _has_developer_token() -> bool:
    """Probe whether a usable developer token is configured.

    Returns False on any exception from get_developer_token() — that
    includes missing/expired tokens AND environmental failures (config dir
    permissions, malformed JSON, etc). Only a generated token counts; a
    harvested web-player token does not.

    Set APPLEMUSIC_FORCE_TOKENLESS=1 to force the tokenless path for
    testing UI automation flows without touching your credentials.
    """
    if os.environ.get("APPLEMUSIC_FORCE_TOKENLESS") == "1":
        return False
    try:
        get_developer_token()
        return True
    except Exception:
        return False


def _has_user_token() -> bool:
    """True if a media-user-token is saved (captured via browser sign-in)."""
    try:
        return bool(get_user_token())
    except Exception:
        return False


def _forced_tokenless() -> bool:
    """True if APPLEMUSIC_FORCE_TOKENLESS=1 is set — a TEST flag that forces the
    tokenless path and so DISABLES every API write (catalog add, playlist edit,
    rating). It's easy to leave set in a host's environment and then wonder why
    adds silently fail, so status and the write-gate errors must call it out by
    name rather than blame missing auth."""
    return os.environ.get("APPLEMUSIC_FORCE_TOKENLESS") == "1"


_FORCED_TOKENLESS_MSG = (
    "APPLEMUSIC_FORCE_TOKENLESS=1 is set in this server's environment, which "
    "disables the API write path — catalog and library adds won't work. (On macOS, "
    "local Music.app playlist edits and ratings still work; off macOS, writes are "
    "blocked.) Unset it and restart the MCP server to re-enable API adds — signing "
    "in again won't help while it's set."
)


def _can_use_library_api() -> bool:
    """True if the unified API mutation path is usable: a developer token is
    obtainable (generated OR harvested) AND a media-user-token is saved.

    This is the gate that replaces UI automation for catalog-adds: when both
    tokens resolve, adds go through ``_add_to_library_api``; otherwise we fall
    back (AppleScript UI on macOS). Honors APPLEMUSIC_FORCE_TOKENLESS for testing.
    """
    if _forced_tokenless():
        return False
    return has_any_developer_token() and _has_user_token()


def _effective_mode(override: str = "") -> str:
    """The `mode` pref, or a per-call ``engine=``, clamped to the permission level.

    A stored mode the level doesn't allow resolves to ``auto`` (a preference saved
    before the user picked a level must not widen it); an override the level
    doesn't allow resolves to ``none`` so the caller reports no player."""
    sel = (override or get_user_preferences().get("mode") or "auto").strip().lower()
    if sel == "browser":  # legacy alias for the Chrome web player
        sel = "chrome"
    lvl = capabilities.current()
    if lvl.explicit and sel not in capabilities.MODES_BY_LEVEL[lvl.name]:
        return "none" if override else "auto"
    return sel


def _engine() -> str:
    """Resolve the active engine from the single ``mode`` preference:
    ``native`` (AppleScript / local Music.app) or ``api`` (the web API +
    Chrome web player, cross-platform).

    mode values: ``auto`` (default — native on macOS, web elsewhere), ``native``,
    or ``web``. ``api`` is accepted as a back-compat alias for ``web``.

    Playback follows the engine (see ``_use_browser_playback``); there is no
    separate playback knob. Honors APPLEMUSIC_FORCE_API_MODE for testing."""
    if os.environ.get("APPLEMUSIC_FORCE_API_MODE") == "1":
        return "api"
    if not capabilities.current().network:
        return "native"  # the music level never leaves Music.app
    mode = _effective_mode()
    # safari/chrome are PLAYBACK engines — their data still comes from the REST API.
    if mode in ("web", "api", "safari", "chrome"):
        return "api"
    # native or auto: native only when AppleScript is available; otherwise fall
    # back to the web engine so a non-macOS host never hits AppleScript.
    return "native" if APPLESCRIPT_AVAILABLE else "api"


def _playback_engine(engine_override: Optional[str] = None, for_queue: bool = False) -> str:
    """Resolve the playback engine within the permission level (see
    ``_playback_engine_unclamped`` for the routing itself). Below ``web`` the
    Safari/Chrome players are never chosen: auto falls back to Music.app for
    plain playback and to no engine for the queue."""
    sel = _effective_mode(engine_override or "")
    if sel == "none":
        return "none"
    eng = _playback_engine_unclamped(sel, for_queue)
    if eng in ("safari", "chrome") and not capabilities.current().web:
        return "native" if (APPLESCRIPT_AVAILABLE and not for_queue) else "none"
    return eng


def _playback_engine_unclamped(sel: str, for_queue: bool = False) -> str:
    """Route a selection (from ``_effective_mode``) to an engine:
    'native' | 'safari' | 'chrome' | 'none'.

    'none' means no player is available for this selection (the caller turns that
    into an actionable error). ``for_queue`` distinguishes Up Next (web-player only:
    Safari on macOS, Chrome off-mac) from plain playback (native on macOS).
    AppleScript availability is the macOS proxy (native + Safari both need it)."""
    if sel == "api":
        return "none"  # api mode has no player
    if sel == "native":
        return "native" if APPLESCRIPT_AVAILABLE else "none"
    if sel == "safari":
        return "safari" if APPLESCRIPT_AVAILABLE else "none"  # macOS-only
    if sel == "chrome":
        return "chrome"
    if sel == "web":  # "the web engine" — Safari on macOS, Chrome off-mac
        return "safari" if APPLESCRIPT_AVAILABLE else "chrome"
    # auto: Up Next is web-player only (Safari on macOS, else Chrome); plain
    # playback prefers the real Music.app on macOS.
    if for_queue:
        return "safari" if APPLESCRIPT_AVAILABLE else "chrome"
    return "native" if APPLESCRIPT_AVAILABLE else "chrome"


def _queue_engine(engine_override: Optional[str] = None) -> str:
    """Resolve the engine for Up Next ops. Native Music.app has no exposed queue,
    so a 'native' resolution collapses to 'none' (caller guides to safari/chrome)."""
    eng = _playback_engine(engine_override, for_queue=True)
    return "none" if eng == "native" else eng


def _web_player(engine: str):
    """Return the module that drives the given web engine ('safari' | 'chrome')."""
    capabilities.require("web", "The Safari/Chrome web player")
    if engine == "safari":
        from . import safari_player

        return safari_player
    from . import browser

    return browser


def _platform_players() -> str:
    """The playback engines that actually exist on THIS machine — so guidance names
    only options the user can use (native/safari are macOS-only; chrome is anywhere)."""
    if not capabilities.current().web:
        return "native"  # the web players are outside the permission level
    if not APPLESCRIPT_AVAILABLE:
        return "chrome"
    # Chrome needs Playwright, which a plain macOS install doesn't include.
    return "native, safari, or chrome" if find_spec("playwright") else "native or safari"


def _no_player_msg(engine_override: Optional[str] = None, for_queue: bool = False) -> str:
    """Actionable error when no playback/queue engine is available. System-aware: it
    names only the engines available on this platform."""
    lvl = capabilities.current()
    mode = (engine_override or get_user_preferences().get("mode") or "auto").lower()
    if lvl.explicit and not lvl.web:
        # Name the level only when it's what blocked a web player; a mode that
        # simply has no player (api) is fixed by changing the mode, not the level.
        wanted = _playback_engine_unclamped("chrome" if mode == "browser" else mode, for_queue)
        if wanted in ("safari", "chrome") or not APPLESCRIPT_AVAILABLE:
            return capabilities.denied_message(
                "Up Next" if for_queue else "Playing in a Safari/Chrome web player", "web"
            )
    if for_queue and mode == "native":
        # Only reachable on macOS (native needs AppleScript), so the macOS advice fits.
        return (
            "Up Next isn't available in native (Music.app) mode — it's a web-player "
            "feature. Set mode to safari or chrome (or pass engine='safari')."
        )
    if mode == "api":
        return (
            f"API mode has no player. Set mode to {_platform_players()} (or pass "
            "engine=) to play or queue."
        )
    if APPLESCRIPT_AVAILABLE:
        return (
            "No playback engine is available. Use native (Music.app) or safari — or "
            "install Google Chrome for the cross-platform web player."
        )
    return (
        "No playback engine is available. On Windows/Linux playback uses Google Chrome "
        "(the web player) — install Chrome and run `applemusic-mcp login` once to set "
        "it up."
    )


# Active-engine tracking — the engine that last played or queued. control /
# now_playing target it so a session that started native (Music.app) but then used
# Up Next (Safari) stays coherent: the queue pulls transport control into Safari.
_active_playback_engine = ""  # '' | 'native' | 'safari' | 'chrome'


def _set_active_playback(engine: str) -> None:
    global _active_playback_engine
    if engine in ("native", "safari", "chrome"):
        _active_playback_engine = engine


def _get_active_playback() -> str:
    """Engine for control / now_playing: the last-used one, else the auto default.
    A web engine outside the permission level is never returned."""
    if _active_playback_engine in ("safari", "chrome") and not capabilities.current().web:
        return _playback_engine()
    return _active_playback_engine or _playback_engine()


def _mode_pinned_native() -> bool:
    """True when the user explicitly pinned ``mode=native`` (so playback must
    stay in Music.app and never fall back to the browser). ``auto`` is NOT
    pinned, so it may use the browser as a playback safety net."""
    return _effective_mode() == "native"


def _use_browser_playback() -> bool:
    """Playback follows the engine: the web engine plays through the local Chrome
    web player, native plays through Music.app. There is no separate playback
    preference. Browser playback needs a signed-in session (a media-user-token)."""
    if os.environ.get("APPLEMUSIC_FORCE_BROWSER_PLAYBACK") == "1":
        return True
    return _engine() == "api"


# Writes choose their rail by CREDENTIAL + capability, independent of the playback
# `mode`. Choosing web *playback* must not force writes onto the grey rail when the
# user holds a developer token.
#
# Ops whose only non-web (legit) implementation is macOS AppleScript — off macOS
# the public API can't do them (delete 401s, move/rename have no public endpoint),
# so they fall to the web (amp-api) rail there.
_WEB_ONLY_OFF_MAC_OPS = {
    "delete",
    "remove",
    "rename",
    "move",
    "create_folder",
    "delete_folder",
    "rename_folder",
}

# Human labels for the suffix that tells the user which rail a write took.
_RAIL_LABELS = {
    "native": "via Music.app",
    "sanctioned": "via Apple Music API",
    "web": "via web player",
}


def _write_rail(op: str, *, catalog: bool = False) -> str:
    """Pick the write rail for ``op`` — INDEPENDENT of the playback mode.

    Returns one of:
      ``native``     – AppleScript on macOS (tokenless, local, fully legit)
      ``sanctioned`` – Apple Music API with a generated developer token (official)
      ``web``        – amp-api with the harvested web token (community path; used
                       only for ops the public API can't do, or with no dev token)

    Prefers the most official rail available. ``catalog=True`` marks an add of a
    song not already in the library (it needs the API even on macOS)."""
    if _forced_tokenless() and APPLESCRIPT_AVAILABLE:
        return "native"
    if APPLESCRIPT_AVAILABLE:
        # macOS: local Music.app handles tokenless writes. Only a catalog add (a
        # song not yet in the library) needs the API.
        if catalog and op in ("add", "library_add"):
            return "sanctioned" if _has_developer_token() else "web"
        return "native"
    # off macOS — no AppleScript:
    if op in _WEB_ONLY_OFF_MAC_OPS:
        return "web"
    return "sanctioned" if _has_developer_token() else "web"


def _label_write(result: str, rail: str) -> str:
    """Append a 'via <rail>' suffix to a successful write result so the user can
    see which path it took. Left untouched on error strings."""
    label = _RAIL_LABELS.get(rail)
    if not label or not result or result.lstrip().startswith("Error"):
        return result
    return f"{result} ({label})"


# --- playlist mutations over the API engine (cross-platform, no AppleScript) ---


def _playlist_create_api(name: str, description: str = "") -> str:
    ok, res = amp_api.create_playlist(name, description)
    if ok:
        audit_log.log_action("create_playlist", {"name": name, "via": "api"})
        return f"Created playlist '{name}' (ID: {res})"
    return f"Error: {res}"


def _resolve_playlist_for_write(name: str):
    """Resolve a playlist for a DESTRUCTIVE web op (delete/rename). Exact
    (case-insensitive) match wins; a SINGLE substring match is allowed; MULTIPLE
    substring matches are refused — never silently destroy the wrong playlist on a
    short/common name. Returns ``(pl_or_None, error_or_None)``; callers must echo
    ``pl['name']`` (the resolved name), not the requested one."""
    try:
        pls = amp_api.list_playlists()
    except Exception:
        pls = []
    if pls:
        tl = name.strip().lower()
        exact = [p for p in pls if p.get("name", "").strip().lower() == tl]
        if exact:
            return exact[0], None
        loose = [p for p in pls if tl in p.get("name", "").strip().lower()]
        if len(loose) == 1:
            return loose[0], None
        if len(loose) > 1:
            names = ", ".join(repr(p.get("name", "")) for p in loose[:6])
            return None, (
                f"Error: '{name}' matches multiple playlists ({names}) — "
                "use the exact name so the right one is affected."
            )
        return None, None  # genuinely not found — caller renders _resolve_failure_msg
    # No library listing available (offline / empty) — fall back to id resolution.
    pid = amp_api.resolve_playlist_id(name, api_created_only=False)
    return ({"id": pid, "name": name} if pid else None), None


def _playlist_delete_api(name: str) -> str:
    pl, err = _resolve_playlist_for_write(name)
    if err:
        return err
    if not pl:
        return _resolve_failure_msg(f"playlist {name!r} not found in your library")
    ok, msg = amp_api.delete_playlist(pl["id"])
    if ok:
        audit_log.log_action("delete_playlist", {"name": pl["name"], "via": "api"})
        return f"Deleted playlist: {pl['name']}"
    return f"Error: {msg}"


def _playlist_rename_api(name: str, new_name: str) -> str:
    pl, err = _resolve_playlist_for_write(name)
    if err:
        return err
    if not pl:
        return _resolve_failure_msg(f"playlist {name!r} not found in your library")
    ok, msg = amp_api.rename_playlist(pl["id"], new_name)
    return f"Renamed '{pl['name']}' to '{new_name}'" if ok else f"Error: {msg}"


_SESSION_EXPIRED_MSG = (
    "Error: your Apple Music session has expired — re-run `applemusic-mcp login` "
    "(browser) or `applemusic-mcp login --dev` (developer-token path)."
)
# Apple's throttle is a ROLLING ~60-minute window with no Retry-After header, so
# "wait a moment" was wrong advice: a short cooldown still 429s, and each retry
# adds to the very count keeping you throttled (#42).
_THROTTLED_REASON = (
    "Apple Music is rate-limiting requests (HTTP 429). Apple's window is rolling and "
    "up to ~60 minutes long — a short wait won't clear it, and retrying extends it. "
    "For bulk work (playlist imports, library migrations), `applemusic-mcp login --dev` "
    "uses your own Apple Developer token, which gets its own much larger quota instead "
    "of sharing Apple's public web-player one."
)
_SESSION_THROTTLED_MSG = f"Error: {_THROTTLED_REASON}"


def _unchecked_msg(name: str, reason: object) -> str:
    return (
        f"Not added: {name}. Couldn't check it for duplicates ({reason}). Try again, or pass "
        "allow_duplicates=True to add it anyway."
    )


def _throttled_at_msg(track_id: str) -> str:
    return (
        f"Stopped at {track_id}: it and anything still waiting after it were not added "
        f"to the playlist. {_THROTTLED_REASON}"
    )


def _search_failed_msg(name: str, reason: object) -> str:
    return f"Could not look up '{name}': {reason}"


def _api_error(e: Exception) -> str:
    """Render a failed ``requests`` call for the user, and record its status.

    A raw ``429 Client Error: Too Many Requests`` tells the user nothing useful
    and implies an immediate retry will work — it won't, and it makes things
    worse. Swap it for the real explanation, and note the 429 so the reads that
    swallow errors into empty lists can be attributed correctly (#42)."""
    if isinstance(e, requests.exceptions.InvalidHeader):
        # The message would quote the offending header, which can be the token.
        return "API Error: a saved sign-in token is malformed. Re-run `applemusic-mcp login`."
    resp = getattr(e, "response", None)
    code = getattr(resp, "status_code", None)
    if code is not None:
        amp_api.note_status(code, amp_api.API)
        if code == 429:
            return _SESSION_THROTTLED_MSG
    return f"API Error: {e}"


def _catalog_miss_reason(not_found_msg: str, rail: Optional[str] = None) -> str:
    """An empty catalog search normally means "no such song" — unless a 429 just
    came back, in which case the search never really ran and "not found" is a
    false negative (#42). Unlike ``_resolve_failure_msg`` this costs no request:
    on the miss path of a bulk loop, a probe per miss is exactly what you can't
    afford while throttled."""
    return _THROTTLED_REASON if amp_api.throttled_recently(rail=rail) else not_found_msg


def _resolve_failure_msg(not_found_msg: str) -> str:
    """A resolve/read came back empty. Disambiguate genuinely-not-found from an
    expired session or a 429 (which the swallow-and-return-empty reads hide) so
    the user sees the real cause and the right fix, not a misleading 'not found'."""
    st = amp_api.session_status()
    if st == "expired":
        return _SESSION_EXPIRED_MSG
    if st == "throttled":
        return _SESSION_THROTTLED_MSG
    return f"Error: {not_found_msg}"


def _unreadable_playlist_msg(playlist: str) -> str:
    """amp_api.get_tracks returned None: a page failed, so the contents are unknown."""
    st = amp_api.session_status()
    if st == "expired":
        return _SESSION_EXPIRED_MSG
    if st == "throttled":
        return _SESSION_THROTTLED_MSG
    return f"Error: Couldn't read the tracks of {playlist!r} from Apple Music; try again."


def _safe_single_match(matches: list[dict], term: str) -> tuple[dict, int]:
    """Pick exactly ONE match for a destructive op — an exact (case-insensitive)
    title match if present, else the first candidate. Returns (chosen, others).

    This is the guardrail that stops a short/common ``term`` (e.g. "Love") from
    fanning a delete across every substring match. It mirrors the native
    AppleScript path, which removes a single track, not all loose matches."""
    tl = term.strip().lower()
    exact = [m for m in matches if m.get("name", "").strip().lower() == tl]
    chosen = exact[0] if exact else matches[0]
    return chosen, len(matches) - 1


def _playlist_remove_api(playlist: str, track: str, artist: str = "") -> str:
    pid = amp_api.resolve_playlist_id(playlist, api_created_only=False)
    if not pid:
        return _resolve_failure_msg(f"playlist {playlist!r} not found in your library")
    tracks = amp_api.get_tracks(pid)
    if tracks is None:
        return _unreadable_playlist_msg(playlist)
    tl = track.lower()
    al = artist.lower()
    matches = [
        t for t in tracks if tl in t["name"].lower() and (not artist or al in t["artist"].lower())
    ]
    if not matches:
        # An EMPTY read can mean an expired/throttled session, not a genuinely
        # absent track — disambiguate instead of lying "not found".
        if not tracks:
            return _resolve_failure_msg(f"{track!r} not found in {playlist!r}")
        return f"Error: {track!r} not found in {playlist!r}"
    chosen, others = _safe_single_match(matches, track)
    ok, msg = amp_api.remove_track(pid, chosen["relationship_id"])
    if not ok:
        # Same 401/403 ambiguity as add: expired session vs a Music.app-made
        # playlist the web API can't modify. Surface the real cause, not a flat
        # "remove failed."
        if msg.startswith("status 401") or msg.startswith("status 403"):
            st = amp_api.session_status()
            if st == "throttled":
                return (
                    f"Error: {msg}. Can't tell whether your session expired or this "
                    "playlist just isn't writable over the web API — you're rate-limited "
                    "right now, so the check that would distinguish them can't run. "
                    "Retry once the window clears."
                )
            if st == "expired":
                return f"Error: your web session expired — re-run `applemusic-mcp login`. ({msg})"
            return (
                f"Error: couldn't remove from '{playlist}' over the web API ({msg}). This "
                "playlist was likely created in Music.app, which the web API can't modify "
                "(on macOS it's edited locally instead)."
            )
        return f"Error: remove failed for {track!r}: {msg}"
    audit_log.log_action("remove_track", {"playlist": playlist, "track": track, "via": "api"})

    # Every copy of a song in a playlist shares its library-song id, and Apple's
    # delete removes all of them. Removing one copy of a song that appears twice
    # must not cost the other, so put the extras back. (From zongwei-tang's fork.)
    rid = chosen["relationship_id"]
    copies = sum(1 for t in tracks if t["relationship_id"] == rid)
    restore_note = ""
    if copies > 1:
        restored = 0
        for _ in range(copies - 1):
            ok_add, _msg = amp_api.add_tracks(pid, [(rid, "library-songs")])
            restored += 1 if ok_add else 0
        after = amp_api.get_tracks(pid)
        left = None if after is None else sum(1 for t in after if t["relationship_id"] == rid)
        if left == copies - 1:
            restore_note = (
                f"\n(It was in the playlist {copies} times. Apple removes every copy at once, "
                f"so the other {copies - 1} {'was' if copies == 2 else 'were'} added back, "
                "now at the end of the playlist.)"
            )
        else:
            shown = "unknown" if left is None else str(left)
            return (
                f"Warning: removed {chosen['name']} - {chosen['artist']} from {playlist!r}, "
                f"but it was there {copies} times and Apple removes every copy at once. "
                f"Re-adding the other {copies - 1} left {shown} in the playlist "
                f"({restored} re-add(s) succeeded). Check it with playlist(action='tracks')."
            )

    out = f"Removed {chosen['name']} - {chosen['artist']} from {playlist!r}{restore_note}"
    # Other copies of the same song are handled above; count different songs only.
    others = len({t["relationship_id"] for t in matches} - {rid}) if others else 0
    if others:
        out += (
            f"\n({others} other track(s) also matched {track!r} — only that one was "
            f"removed; pass artist=… or a more exact title to target another.)"
        )
    return out


def _folder_create_api(name: str) -> str:
    ok, res = amp_api.create_folder(name)
    if ok:
        audit_log.log_action("create_folder", {"name": name, "via": "api"})
        return f"Created folder '{name}' (ID: {res})"
    return f"Error: {res}"


def _folder_delete_api(name: str) -> str:
    fid = amp_api.resolve_folder_id(name)
    if not fid:
        return f"Error: folder {name!r} not found"
    ok, msg = amp_api.delete_folder(fid)
    if ok:
        audit_log.log_action("delete_folder", {"name": name, "via": "api"})
        return f"Deleted folder: {name}"
    return f"Error: {msg}"


def _playlist_move_api(playlist: str, folder: str, apple_music: bool = False) -> str:
    """Move over the web API. ``apple_music`` moves only the Apple Music
    playlist (such as Replay) with exactly this name, never one of your own."""
    if apple_music:
        matches = [
            p
            for p in amp_api.list_playlists()
            if amp_api._loose_eq(p["name"], playlist) and amp_api.playlist_kind(p) == "apple"
        ]
        if len(matches) > 1:
            return (
                f"Error: {len(matches)} Apple Music playlists are named '{playlist}'; "
                "rename one in Music.app, then move it."
            )
        pid = matches[0]["id"] if matches else None
    else:
        pid = amp_api.resolve_playlist_id(playlist, api_created_only=False)
    if not pid:
        return _resolve_failure_msg(f"playlist {playlist!r} not found in your library")
    # Move to root when folder is empty/"root"; else into the folder (create it
    # if it doesn't exist yet, mirroring the native move-into-folder behavior).
    if not folder or folder.strip().lower() in ("root", ""):
        ok, msg = amp_api.move_playlist_to_folder(pid, amp_api.ROOT_FOLDER)
        return f"Moved '{playlist}' to top level" if ok else f"Error: {msg}"
    fid = amp_api.resolve_folder_id(folder)
    if not fid:
        cok, cres = amp_api.create_folder(folder)
        if not cok:
            return f"Error: could not create folder {folder!r}: {cres}"
        fid = cres
    ok, msg = amp_api.move_playlist_to_folder(pid, fid)
    if ok:
        audit_log.log_action(
            "move_playlist", {"playlist": playlist, "folder": folder, "via": "api"}
        )
        return f"Moved '{playlist}' into folder '{folder}'"
    if "Unable to set parent" in msg:
        # What Apple returns when the playlist is already in that folder.
        return f"Error: Apple Music couldn't move '{playlist}'. It may already be in '{folder}'."
    return f"Error: {msg}"


def _pick_resolved_song(
    candidates: list[dict], name: str, artist: str = "", strict_artist: bool = False
) -> tuple[Optional[dict], str]:
    """Pick a DEFENSIBLE match from resolver candidates, or nothing.

    Apple's library search is loose: `search_library_songs("Yesterday", limit=1)`
    returns "Renaissance Fair (Single Version)" by The Byrds — a title with no
    relationship to the query — and taking ``[0]`` blindly put that in the playlist.
    Silent wrong data, same class as the throttle reading as "not found" (#42).

    So: require the title to actually correspond, and honour an artist hint when one
    is given. Returning ``None`` (caller reports "not found") is strictly better than
    adding a song the user did not ask for.

    Candidates are the flat ``{name, artist, ...}`` dicts the amp_api searches return.
    Returns (chosen, confidence) where confidence is "exact" | "partial" | "".

    With ``strict_artist`` a given artist must match. Library searches go by title
    alone, so without it "Hey Jude" by Wilson Pickett would pick the Beatles' one.
    """
    nl = name.strip().lower()
    al = artist.strip().lower()

    def artist_ok(c: dict) -> bool:
        return not al or al in (c.get("artist", "") or "").strip().lower()

    for want_artist in ((True,) if strict_artist else (True, False)) if al else (False,):
        pool = [c for c in candidates if artist_ok(c)] if want_artist else candidates
        for c in pool:
            if (c.get("name", "") or "").strip().lower() == nl:
                return c, "exact"
        for c in pool:
            cn = (c.get("name", "") or "").strip().lower()
            if cn and (nl in cn or cn in nl):
                return c, "partial"
    return None, ""


def _dropped_songs_msg(dropped: list[str]) -> str:
    return (
        f"⚠️ {len(dropped)} track(s) were NOT added — Apple accepted the request "
        "but did not store them. This is Apple-side (an unavailable or region-locked "
        "recording), not a bad id, and it is silent unless checked:\n"
        + "\n".join(f"  ✗ {n}" for n in dropped)
    )


def _playlist_add_api(
    playlist: str,
    track: str,
    artist: str = "",
    allow_duplicates: bool = False,
    auto_add: Optional[bool] = None,
) -> str:
    """Add track(s) to a playlist entirely over the API (cross-platform): resolve
    the playlist's library id, resolve each track to a catalog id (direct id, or
    catalog search by name), and POST them. Adds to the library implicitly."""
    # A bare playlist id (p.XXXXX) is used directly; a name goes through the rich
    # 3-pass fuzzy matcher (handles &/and, emoji, accents).
    fuzzy = None
    if playlist.startswith("p.") and len(playlist) > 2 and playlist[2:].isalnum():
        pid = playlist
    else:
        try:
            pid, fuzzy = _find_api_playlist_by_name(playlist)
        except _SameNamePlaylists as exc:
            return str(exc)
        if not pid:
            pid = amp_api.resolve_playlist_id(playlist, api_created_only=False)
    if not pid:
        return _resolve_failure_msg(f"playlist {playlist!r} not found in your library")
    # Honor the auto_add preference (parity with the native path): when off, a bare
    # NAME isn't catalog-searched + added — the user opted out of that.
    if auto_add is None:
        auto_add = bool(get_user_preferences().get("auto_add"))
    # De-dup against what's already in the playlist (unless allow_duplicates), so a
    # repeated add doesn't silently stack copies — the native path does this too.
    existing_ids: set = set()
    existing_songs: set[tuple[str, str]] = set()
    if not allow_duplicates:
        current = amp_api.get_tracks(pid)
        if current is None:
            # Unknown contents: adding anyway could stack a duplicate. The bypass
            # only helps a one-off failure; on an expired session or a throttle
            # it would fail the same way, or add a write to a rate limit.
            msg = _unreadable_playlist_msg(playlist)
            if msg.startswith("Error: Couldn't read"):
                msg += " To add without checking for duplicates, pass allow_duplicates=True."
            return msg
        for t in current:
            existing_ids.update(
                str(t[key]) for key in ("catalog_id", "relationship_id") if t.get(key)
            )
            if t.get("name"):
                existing_songs.add(_song_key(t["name"], t.get("artist")))

    items: list = []  # str catalog id, or (id, "library-songs") for a library song
    added_names: list[str] = []
    errors: list[str] = []
    skipped: list[str] = []

    def _dup(*song_ids: Optional[str], song_key: Optional[tuple[str, str]] = None) -> bool:
        if allow_duplicates:
            return False
        return any(str(i) in existing_ids for i in song_ids) or song_key in existing_songs

    for r in _resolve_track(track, artist):
        if r.error:
            errors.append(r.error)
        elif r.input_type == InputType.CATALOG_ID:
            if _dup(r.value):
                skipped.append(f"track {r.value} (already in the playlist)")
                continue
            if not auto_add:
                song, problem = _look_up_catalog_song(r.value)
                if song is None:
                    if problem == _THROTTLED_REASON:
                        errors.append(_throttled_at_msg(r.value))
                        break
                    errors.append(problem)
                    continue
                if not song.library_id:
                    skipped.append(_not_in_library_msg(song))
                    continue
                if _dup(song.library_id):
                    skipped.append(f"track {r.value} (already in the playlist)")
                    continue
                items.append((song.library_id, "library-songs"))
                existing_ids.add(song.library_id)
            else:
                items.append(r.value)
            added_names.append(f"track {r.value}")
            existing_ids.add(str(r.value))
        elif r.input_type == InputType.LIBRARY_ID:
            if _dup(r.value):
                skipped.append(f"library track {r.value} (already in the playlist)")
                continue
            items.append((r.value, "library-songs"))
            added_names.append(f"library track {r.value}")
            existing_ids.add(r.value)
        elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
            # auto_add controls whether a name NOT already in your library is pulled
            # from the catalog (parity with native): off → only add it if it's already
            # in your library; on → search the catalog. Either way, de-dup.
            hit = None
            want_artist = r.artist or artist
            # Fetch several and pick one whose title actually corresponds, rather
            # than trusting the search's first row.
            try:
                if auto_add:
                    term = _catalog_search_term(r.value, want_artist)
                    songs = [
                        {
                            "id": s["id"],
                            "attributes": {"name": s["name"], "artistName": s["artist"]},
                        }
                        for s in amp_api.search_catalog_songs(term, 5)
                    ]
                    match, song_fuzzy = _match_catalog_song(songs, r.value, want_artist)
                    refusal = _other_artist_refusal(match, song_fuzzy)
                    if refusal:
                        errors.append(f"{r.value}: {refusal}")
                        continue
                    if match:
                        hit = {
                            "id": match["id"],
                            "name": _song_title(match),
                            "artist": _song_credit(match),
                        }
                else:
                    # By title alone: Apple's library search finds nothing for
                    # "title artist". The picker matches the artist on the results.
                    libs = amp_api.search_library_songs(r.value, 25)
                    pick, _conf = _pick_resolved_song(
                        libs, r.value, want_artist, strict_artist=True
                    )
                    if pick:
                        # The catalog id goes in "id"; the library id is kept for a song
                        # that has no catalog id.
                        hit = {**pick, "id": pick.get("catalog_id"), "library_id": pick.get("id")}
            except amp_api.SearchError as e:
                errors.append(_search_failed_msg(r.value, e))
                continue
            if hit is None:
                # A rate-limited search returns EMPTY, not an error — reporting
                # the song as missing here is how a throttle silently becomes
                # a run full of false negatives (#42). Name the real cause, and
                # stop resolving: more requests inside Apple's rolling window
                # only push the recovery further out.
                if amp_api.throttled_recently(rail=amp_api.WEB):
                    errors.append(_throttled_at_msg(r.value))
                    break
                if auto_add:
                    errors.append(f"{r.value}: not found in catalog")
                else:
                    skipped.append(
                        f"{r.value} (not in your library — set auto_add=True to add it from the catalog)"
                    )
            elif _dup(
                hit.get("id"),
                hit.get("library_id"),
                song_key=(song_key := _song_key(hit["name"], hit.get("artist"))),
            ):
                skipped.append(f"{hit.get('name')} - {hit.get('artist')} (already in the playlist)")
            else:
                cid = hit.get("id")
                items.append(cid if cid else (hit.get("library_id"), "library-songs"))
                added_names.append(f"{hit.get('name')} - {hit.get('artist')}")
                existing_ids.update(str(i) for i in (cid, hit.get("library_id")) if i)
                existing_songs.add(song_key)
        else:
            errors.append(f"{r.value}: unsupported id type for add")
    if not items:
        if skipped and not errors:
            return "Nothing added — all already in the playlist or skipped:\n  - " + "\n  - ".join(
                skipped
            )
        msg = "Error: nothing to add"
        if skipped:
            msg += "\nSkipped: " + ", ".join(skipped)
        if errors:
            msg += "\n" + "\n".join(errors)
        return msg
    notes = "".join(f"\n  ~ skipped: {s}" for s in skipped)
    notes += "".join(f"\n  - {e}" for e in errors)
    ok, msg = amp_api.add_tracks(pid, items)
    if not ok:
        # A 401/403 is ambiguous: either the web session expired, OR the playlist
        # was created in Music.app (the web API can't modify those). Disambiguate
        # with a cheap session probe before blaming origin — otherwise an expired
        # session gets the wrong cause and the wrong fix.
        if msg.startswith("status 401") or msg.startswith("status 403"):
            st = amp_api.session_status()
            if st == "throttled":
                return (
                    f"Error: {msg}. Can't tell whether your session expired or this "
                    "playlist just isn't writable over the web API — you're rate-limited "
                    "right now, so the check that would distinguish them can't run. "
                    "Retry once the window clears." + notes
                )
            if st == "expired":
                return (
                    f"Error: your web session expired — re-run `applemusic-mcp login`. ({msg})"
                    + notes
                )
            return (
                f"Error: couldn't add to '{playlist}' over the web API ({msg}). This "
                "playlist was likely created in Music.app, which the web API can't "
                "modify. On macOS it's edited locally instead; off macOS, add to an "
                "API-created playlist." + notes
            )
        # The amp-api tracks endpoint reliably 500s ("Unable to update tracks",
        # code 50001) for Music.app-made and Apple-curated playlists — the web API
        # genuinely can't write them (verified in-page and external, both id forms).
        # Say so honestly rather than surface a raw 500.
        if "Unable to update tracks" in msg or msg.startswith("status 500"):
            return (
                f"Error: '{playlist}' can't be modified over the Apple Music web API "
                "— it was created in Music.app (or is Apple-curated). On macOS the "
                "tool edits it locally through Music.app; off macOS, the API can't "
                "add to these playlists." + notes
            )
        return f"Error: {msg}{notes}"
    # Apple answers 2xx and SILENTLY DROPS ids it won't accept, so len(items) is a
    # request, not a receipt — reporting it as "Added N" is the #42 pattern again:
    # a failure presenting as success. Re-read and say what actually landed.
    # (One extra GET per add, not per track.)
    landed: list[str] = []
    dropped: list[str] = []
    reread = amp_api.get_tracks(pid)
    stored = {str(t.get(key)) for t in reread or [] for key in ("catalog_id", "relationship_id")}
    for it, nm in zip(items, added_names):
        if not reread:  # can be propagation lag; don't cry wolf on that
            landed.append(
                f"{nm} (accepted by Apple but not confirmed yet, via the Apple Music web API)"
            )
        elif str(it[0] if isinstance(it, tuple) else it) in stored:
            landed.append(f"{nm} (in your library and the playlist, via the Apple Music web API)")
        else:
            dropped.append(nm)

    # Surface the playlist fuzzy match (parity with the native path) so the user
    # knows if "Rock" landed in "Rock & Roll Classics".
    dest = fuzzy.matched_name if fuzzy and fuzzy.matched_name else playlist
    if landed:
        audit_log.log_action(
            "add_to_playlist", {"playlist": dest, "tracks": landed, "method": "api"}
        )
    out = f"Added {len(landed)} track(s) to '{dest}':\n" + "\n".join(f"  + {n}" for n in landed)
    if dropped:
        out += f"\n\n{_dropped_songs_msg(dropped)}"
    if reread is None:
        out += "\n\n(Couldn't confirm what landed: re-reading the playlist failed.)"
    if fuzzy:
        out += f"\n{_format_fuzzy_match(fuzzy)}"
    return out + notes


def _search_or_empty(search, *args) -> list[dict]:
    try:
        return search(*args)
    except amp_api.SearchError:
        return []


def _library_remove_api(track: str, artist: str = "") -> str:
    """Remove track(s) from the user's library over the API (cross-platform):
    find matching library songs, then DELETE each by its library-song id."""
    if not track:
        return "Error: Provide track parameter"
    # By title alone: Apple's library search finds nothing for "title artist".
    # The artist is matched on the results below.
    songs = _search_or_empty(amp_api.search_library_songs, track)
    tl = track.lower()
    al = artist.lower()
    matches = [
        s for s in songs if tl in s["name"].lower() and (not artist or al in s["artist"].lower())
    ]
    if not matches:
        return _resolve_failure_msg(f"{track!r} not found in your library")
    # Library removal is permanent and not cheaply reversible, so NEVER fan a
    # fuzzy term across many songs — remove exactly one (exact title preferred),
    # matching the native path, and tell the user what else matched.
    chosen, others = _safe_single_match(matches, track)
    ok, msg = amp_api.remove_from_library(chosen["id"])
    if not ok:
        return f"Error: {chosen['name']}: {msg}"
    audit_log.log_action("remove_from_library", {"track": track, "via": "api"})
    out = f"Removed from your library: {chosen['name']} - {chosen['artist']}"
    if others:
        out += (
            f"\n({others} other title(s) also matched {track!r} — nothing else was "
            f"removed; pass artist=… or a more exact title to target another.)"
        )
    return out


def _browser_play(
    wp,
    track: str = "",
    artist: str = "",
    url: str = "",
    playlist: str = "",
    album: str = "",
    shuffle: bool = False,
) -> str:
    """Play a track, playlist, album, or Apple Music URL in a web player. ``wp`` is
    the resolved engine module (safari_player or browser) — cross-platform parity
    with native macOS playback."""
    if url:
        ok, msg = wp.play_url(url, shuffle)
        return msg if ok else f"Error: {msg}"
    if playlist:
        try:
            pid, _ = _find_api_playlist_by_name(playlist)
        except _SameNamePlaylists as exc:
            return str(exc)
        if not pid:
            pid = amp_api.resolve_playlist_id(playlist, api_created_only=False)
        if not pid:
            return _resolve_failure_msg(f"playlist {playlist!r} not found in your library")
        ok, msg = wp.play_descriptor({"playlist": pid}, shuffle)
        return msg if ok else f"Error: {msg}"
    if album:
        alb, err, _ = _find_matching_catalog_album(album, artist)
        if not alb:
            return f"Error: {err or f'album {album!r} not found in catalog'}"
        ok, msg = wp.play_descriptor({"album": alb["id"]}, shuffle)
        return msg if ok else f"Error: {msg}"
    if track:
        resolved = _resolve_catalog_track_itunes(track, artist)
        if not resolved:
            return _catalog_miss_reason(f"Error: '{track}' not found in catalog")
        ok, msg = wp.play_url(resolved["url"], shuffle)
        return msg if ok else f"Error: {msg}"
    return "Error: provide track, playlist, album, or url"


def _format_applescript_error(raw: str, operation: str = "") -> str:
    """Translate a raw AppleScript error into an actionable user message.

    The MCP previously fell through to the API path when AppleScript
    failed, surfacing "Developer token not found" — even when the real
    cause was Music.app being closed or Automation permissions not granted.
    This helper picks the right user-facing message based on
    ``asc.classify_error`` so callers can stop misdirecting users to the
    token-setup CLI when that's not what's broken.

    Args:
        raw: stderr / message returned by ``run_applescript`` on failure
        operation: human-readable description of what was being attempted
            (e.g. "create playlist", "list playlists"). Embedded in the
            message so the user knows which call surfaced the problem.

    Returns:
        Single-line user-facing string. Includes the raw error in
        parentheses for the unknown category so users can still report it.
    """
    op = f" ({operation})" if operation else ""
    category = asc.classify_error(raw)

    if category == asc.ERROR_MUSIC_NOT_RUNNING:
        return (
            f"Music.app isn't running{op}. Open Music.app, then retry. "
            "(macOS playlist/library operations talk to Music.app via AppleScript "
            "— no developer token required, but the app needs to be running.)"
        )
    if category == asc.ERROR_AUTOMATION_DENIED:
        return (
            f"Automation permission denied{op}. Your MCP host (Claude Desktop, "
            "your terminal, etc.) hasn't been granted permission to control "
            "Music.app. Open System Settings → Privacy & Security → Automation, "
            "find the app running this MCP, and enable the 'Music' toggle."
        )
    if category == asc.ERROR_TIMEOUT:
        return (
            f"AppleScript timed out{op}. Music.app may be unresponsive — try "
            "quitting and reopening it, then retry."
        )
    if category == asc.ERROR_SYNTAX:
        return f"AppleScript syntax error{op} — please report this. Raw: {raw}"
    return f"AppleScript failed{op}: {raw}"


def _attach_error(name: str, raw: str) -> str:
    """Friendly per-track message for a playlist-attach failure. Catches the
    track-specific -10006 ("Can't set user playlist … to shared track …"), which
    means that library copy is a cloud/shared reference Music.app refuses to add to
    a playlist — a different version of the same song usually attaches fine."""
    if "-10006" in raw or ("shared track" in raw and "user playlist" in raw):
        return (
            f"{name}: this library copy is a cloud/shared reference that Music.app "
            "can't add to a playlist — try a different version of the track."
        )
    return f"{name}: {raw}"


def _play_after_add(label: str, last_err: str) -> str:
    """After adding a catalog track to the library, a failed play attempt is either
    transient (the track hasn't synced locally yet → honest "sync pending") OR a
    real break (Automation denied, Music not running, timeout). Surface the real
    cause instead of always blaming sync — otherwise the user waits forever on a
    "sync pending" that will never resolve."""
    cat = asc.classify_error(last_err or "")
    if cat in (asc.ERROR_AUTOMATION_DENIED, asc.ERROR_MUSIC_NOT_RUNNING, asc.ERROR_TIMEOUT):
        return _format_applescript_error(last_err, "play the just-added track")
    return f"[Catalog→Library] Added but sync pending: {label}"


# ============ INTERNAL HELPERS ============


def _apply_pagination(
    items: list,
    limit: int = 0,
    offset: int = 0,
) -> tuple[list, int, str | None]:
    """Apply offset/limit pagination to a list.

    Args:
        items: List of items to paginate
        limit: Max items to return (0 = all)
        offset: Skip first N items

    Returns:
        Tuple of (paginated_items, total_count, error_message)
        - On success: (items, total, None)
        - On error: ([], total, error message)
    """
    total_count = len(items)

    # offset == total_count means the caller has paged through everything and is
    # requesting the next (empty) page. Only error when offset exceeds the total.
    if offset > total_count and total_count > 0:
        return [], total_count, f"Offset {offset} exceeds {total_count} items"

    if offset > 0:
        items = items[offset:]
    if limit > 0:
        items = items[:limit]

    return items, total_count, None


def _detect_id_type(id_str: str) -> str:
    """Detect the type of an Apple Music ID.

    ID patterns:
    - Catalog: 7+ digits (e.g., "1440783617"; older songs have 7 or 8)
    - Library: starts with "i." (e.g., "i.ABC123XYZ")
    - Playlist: starts with "p." (e.g., "p.XYZ789ABC")
    - Persistent: 12+ hex chars (e.g., "ABC123DEF456")

    Args:
        id_str: The ID string to classify

    Returns:
        One of: "catalog", "library", "playlist", "persistent", "unknown"
    """
    id_str = id_str.strip()
    if id_str.startswith("i."):
        return "library"
    elif id_str.startswith("p."):
        return "playlist"
    elif id_str.isdigit() and len(id_str) >= MIN_CATALOG_ID_LENGTH:
        return "catalog"
    elif (
        len(id_str) >= 12 and re.match(r"^[A-Fa-f0-9]+$", id_str) and re.search(r"[A-Fa-f]", id_str)
    ):
        return "persistent"
    else:
        return "unknown"


class _SameNamePlaylists(Exception):
    """Several library playlists are named exactly the same: refuse to pick."""

    def __init__(self, name: str, ids: list[str]):
        super().__init__(
            f"Error: {len(ids)} playlists in your library are named {name!r}; "
            f"refusing to pick one. Pass one's ID instead: {', '.join(ids)}."
        )


def _find_api_playlist_by_name(name: str) -> tuple[str | None, FuzzyMatchResult | None]:
    """Find API playlist ID by name with fuzzy matching.

    Uses generic _fuzzy_match_entity for 3-pass matching:
    1. Exact match (case-insensitive)
    2. Partial match (query contained in playlist name)
    3. Fuzzy match (normalized with transformations)

    Args:
        name: Playlist name to search for

    Returns:
        Tuple of (playlist_id, fuzzy_match_result)
        - playlist_id: API playlist ID (p.XXX) if found, None otherwise
        - fuzzy_match_result: Details about the match if fuzzy/partial, None if exact
    """
    try:
        headers = get_headers()
        api_offset = 0

        # Collect all playlists first (for multi-pass matching)
        all_playlists = []
        while True:
            response = requests.get(
                f"{BASE_URL}/me/library/playlists",
                headers=headers,
                params={"limit": 100, "offset": api_offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code != 200:
                # A partial list can't prove a name is unique; resolve nothing.
                return None, None

            playlists = response.json().get("data", [])
            if not playlists:
                break

            all_playlists.extend(playlists)

            if len(playlists) < 100:
                break
            api_offset += 100

        # Use generic fuzzy matching
        def playlist_name_extractor(pl: dict) -> str:
            return pl.get("attributes", {}).get("name", "")

        wanted = name.strip().lower()
        same = [
            pl.get("id", "")
            for pl in all_playlists
            if playlist_name_extractor(pl).strip().lower() == wanted
        ]
        if len(same) < 2:
            matched, fuzzy_result = _fuzzy_match_entity(
                name, all_playlists, playlist_name_extractor
            )
            if matched:
                return matched.get("id"), fuzzy_result

    except Exception:
        return None, None  # Fall back to AppleScript

    if len(same) > 1:
        raise _SameNamePlaylists(name, same)
    return None, None


# A Music.app persistent ID, as playlist(action="list") shows it.
_PERSISTENT_ID_RE = re.compile(r"^[0-9A-Fa-f]{16}$")


def _same_name_error(name: str, count: int) -> str:
    """Several Music.app playlists share ``name``: list each one's ID to pick by."""
    ok, rows = asc.get_playlists()
    same = [r for r in rows if r.get("name", "").lower() == name.lower()] if ok else []
    if not same:
        return (
            f"Error: {count} playlists in Music.app are named {name!r}. "
            "Pass one's ID from playlist(action='list', filter=...) instead."
        )
    picks = ", ".join(f"{r['id']} ({r.get('track_count', 0)} songs)" for r in same)
    return (
        f"Error: {len(same)} playlists in Music.app are named {name!r}. "
        f"Pass one's ID instead: {picks}."
    )


def _resolve_playlist(playlist: str) -> ResolvedPlaylist:
    """Resolve a playlist parameter to all available identifiers.

    Populates as many identifiers as possible (API ID, name, persistent ID) so
    callers can use what they need. Different operations require different IDs:
    - API operations prefer api_id for performance
    - AppleScript operations require applescript_name

    Auto-detects based on pattern:
    - Matches "p." + alphanumeric only → playlist ID (e.g., p.ABC123xyz)
    - 16 hex digits naming a Music.app playlist (macOS) → its persistent ID
    - Otherwise → playlist name, tries to find API ID first for better performance

    Args:
        playlist: Either a playlist ID (p.XXX) or name

    Returns:
        ResolvedPlaylist with populated fields
    """
    playlist = playlist.strip()

    if not playlist:
        return ResolvedPlaylist(raw_input=playlist, error="Error: playlist parameter required")

    # Real playlist IDs are "p." followed by alphanumeric chars only (no spaces/punctuation)
    # This correctly treats "p.s. I love you" as a name, not an ID
    if playlist.startswith("p.") and len(playlist) > 2 and playlist[2:].isalnum():
        # User provided explicit ID
        # TODO: Could look up the name from API for completeness
        return ResolvedPlaylist(
            raw_input=playlist,
            api_id=playlist,
            applescript_name=None,  # Not available without lookup
        )

    # A Music.app persistent ID (from playlist list) names exactly one playlist.
    # The Music.app scripts take the ID itself, so a repeated name can't send
    # them to another playlist; the name is kept for messages and API lookups.
    # A 16-hex string that isn't an ID is resolved as a name below.
    if APPLESCRIPT_AVAILABLE and _PERSISTENT_ID_RE.match(playlist):
        real_name = asc.playlist_name_by_id(playlist)
        if real_name is not None:
            pid = playlist.upper()
            return ResolvedPlaylist(
                raw_input=playlist, persistent_id=pid, applescript_name=pid, name=real_name
            )

    # User provided a name - try to find API ID first (faster than AppleScript)
    try:
        api_id, fuzzy_match = _find_api_playlist_by_name(playlist)
    except _SameNamePlaylists as exc:
        return ResolvedPlaylist(raw_input=playlist, error=str(exc))

    # A loose API match must not beat an exact Music.app name: Music.app's own
    # playlists (e.g. "Music") aren't in the API listing, so "Music" would
    # otherwise resolve to "New Music". Exact API matches skip this check.
    if api_id and fuzzy_match and APPLESCRIPT_AVAILABLE:
        success, names = asc.get_playlist_names()
        if success:
            wanted = playlist.lower()
            exact = [n for n in names if n.lower() == wanted]
            if len(exact) > 1:
                return ResolvedPlaylist(raw_input=playlist, error=_same_name_error(playlist, len(exact)))
            if exact:
                return ResolvedPlaylist(raw_input=playlist, api_id=None, applescript_name=exact[0])

    if api_id:
        # Found via API - we have both ID and name
        # The matched name comes from fuzzy_match if it was fuzzy, otherwise it's exact
        matched_name = fuzzy_match.matched_name if fuzzy_match else playlist
        return ResolvedPlaylist(
            raw_input=playlist,
            api_id=api_id,
            applescript_name=matched_name,  # Use the actual matched name
            fuzzy_match=fuzzy_match,
        )

    # Not found via API - try AppleScript-based fuzzy matching if available
    if APPLESCRIPT_AVAILABLE:
        # Names only: matching needs nothing else, and get_playlists() also
        # reads every playlist's track count.
        success, names = asc.get_playlist_names()
        if success and names:
            matched, fuzzy_result = _fuzzy_match_entity(
                playlist, [{"name": n} for n in names], lambda pl: pl["name"]
            )
            if matched:
                matched_name = matched["name"]
                return ResolvedPlaylist(
                    raw_input=playlist,
                    api_id=None,
                    applescript_name=matched_name,  # Use actual matched name
                    fuzzy_match=fuzzy_result,
                )

    # Fall back to raw input for AppleScript
    return ResolvedPlaylist(
        raw_input=playlist, api_id=None, applescript_name=playlist  # Use as-is for AppleScript
    )


def _detect_input_type(value: str) -> InputType:
    """Detect what type of input a string represents.

    Detection order:
    1. Prefixed IDs (i., p., l.) - explicit type markers
    2. All digits AND length >= 9 - catalog ID
    3. 12+ hex chars, no spaces - persistent ID (AppleScript)
    4. Everything else - name

    Args:
        value: The input string to classify

    Returns:
        InputType enum value
    """
    value = value.strip()

    # Check prefix-based IDs first
    if value.startswith("i."):
        return InputType.LIBRARY_ID
    if value.startswith("p.") and len(value) > 2 and value[2:].isalnum():
        return InputType.PLAYLIST_ID
    if value.startswith("l."):
        return InputType.ALBUM_ID

    # Catalog IDs are 7+ digits
    if value.isdigit() and len(value) >= MIN_CATALOG_ID_LENGTH:
        return InputType.CATALOG_ID

    # Persistent IDs from AppleScript are 12+ hex chars with no spaces, must contain at least one letter
    if (
        len(value) >= 12
        and " " not in value
        and re.match(r"^[A-Fa-f0-9]+$", value)
        and re.search(r"[A-Fa-f]", value)
    ):
        return InputType.PERSISTENT_ID

    # Default to name
    return InputType.NAME


def _resolve_input(
    value: str,
    entity_type: EntityType,
    artist: str = "",
) -> list[ResolvedInput]:
    """Universal input resolution for any entity type.

    Accepts multiple formats and returns a list of resolved inputs:
    - JSON array: '[{"name":"Hey Jude","artist":"Beatles"}]'
    - CSV names: "Hey Jude, Let It Be"
    - Single ID: "1440783617" or "i.ABC123"
    - Single name: "Hey Jude"

    Detection order for single values:
    1. Starts with '[' → JSON array of objects
    2. Contains newline → one entry per line (safe for titles with commas)
    3. Contains comma → CSV of names
    4. Otherwise → single value (ID or name auto-detected)

    Args:
        value: Raw input - ID, name, CSV, or JSON
        entity_type: What kind of entity we're resolving (for context)
        artist: Artist name for disambiguation (used with names)

    Returns:
        List of ResolvedInput objects (single item for ID/name, multiple for CSV/JSON)
    """
    value = value.strip()
    if not value:
        return [ResolvedInput(input_type=InputType.NAME, value="", raw=value, error="Empty input")]

    results = []

    # 1. JSON array detection
    if value.startswith("["):
        try:
            items = json.loads(value)
            if not isinstance(items, list):
                return [  # pragma: no cover  # unreachable: json.loads of a '['-prefixed value always yields a list
                    ResolvedInput(
                        input_type=InputType.NAME,
                        value=value,
                        raw=value,
                        error="JSON must be an array",
                    )
                ]

            for item in items:
                if isinstance(item, dict):
                    name = item.get("name", "")
                    item_artist = item.get("artist", "") or artist
                    if not name:
                        results.append(
                            ResolvedInput(
                                input_type=InputType.JSON_OBJECT,
                                value="",
                                artist=item_artist,
                                raw=str(item),
                                error="Object missing 'name' field",
                            )
                        )
                    else:
                        results.append(
                            ResolvedInput(
                                input_type=InputType.JSON_OBJECT,
                                value=name,
                                artist=item_artist,
                                raw=str(item),
                            )
                        )
                elif isinstance(item, str):
                    # JSON array of strings treated as names
                    input_type = _detect_input_type(item)
                    results.append(
                        ResolvedInput(
                            input_type=input_type, value=item.strip(), artist=artist, raw=item
                        )
                    )
                else:
                    results.append(
                        ResolvedInput(
                            input_type=InputType.NAME,
                            value=str(item),
                            raw=str(item),
                            error="Invalid item type in array",
                        )
                    )

            return (
                results
                if results
                else [
                    ResolvedInput(
                        input_type=InputType.NAME, value="", raw=value, error="Empty JSON array"
                    )
                ]
            )

        except json.JSONDecodeError as e:
            return [
                ResolvedInput(
                    input_type=InputType.NAME, value=value, raw=value, error=f"Invalid JSON: {e}"
                )
            ]

    # 2. Newline-delimited detection (one entry per line).
    # Newlines are an unambiguous separator: unlike commas they never appear
    # inside a track/album title, so this is the safe way to batch names that
    # themselves contain commas (e.g. "Take Me Home, Country Roads"). A single
    # `artist` still applies to every line for disambiguation.
    if "\n" in value:
        for item in value.splitlines():
            item = item.strip()
            if item:
                input_type = _detect_input_type(item)
                results.append(
                    ResolvedInput(input_type=input_type, value=item, artist=artist, raw=item)
                )
        return (
            results
            if results
            else [
                ResolvedInput(
                    input_type=InputType.NAME, value="", raw=value, error="Empty newline list"
                )
            ]
        )

    # 3. CSV detection (contains comma, not JSON, and no artist specified)
    # When artist is provided the input is a single track/album name — commas
    # are part of the title (e.g. "Take Me Home, Country Roads"), not separators.
    if "," in value and not artist:
        for item in value.split(","):
            item = item.strip()
            if item:
                input_type = _detect_input_type(item)
                results.append(
                    ResolvedInput(input_type=input_type, value=item, artist=artist, raw=item)
                )
        return (
            results
            if results
            else [ResolvedInput(input_type=InputType.NAME, value="", raw=value, error="Empty CSV")]
        )

    # 4. Single value - detect type
    input_type = _detect_input_type(value)
    return [ResolvedInput(input_type=input_type, value=value, artist=artist, raw=value)]


def _resolve_track(track: str, artist: str = "") -> list[ResolvedInput]:
    """Convenience wrapper for track resolution."""
    return _resolve_input(track, EntityType.TRACK, artist)


def _resolve_album(album: str, artist: str = "") -> list[ResolvedInput]:
    """Convenience wrapper for album resolution."""
    return _resolve_input(album, EntityType.ALBUM, artist)


def _build_track_results(
    results: list[str],
    errors: list[str],
    success_prefix: str = "✓",
    error_prefix: str = "✗",
    success_verb: str = "processed",
    error_verb: str = "failed",
) -> str:
    """Build formatted results message from success/error lists.

    Args:
        results: List of success messages
        errors: List of error messages
        success_prefix: Prefix for success section (default: ✓)
        error_prefix: Prefix for error section (default: ✗)
        success_verb: Verb for success count (default: processed)
        error_verb: Verb for error count (default: failed)

    Returns:
        Formatted multi-line message, or "No tracks were processed" if empty
    """
    output = []

    if results:
        output.append(f"{success_prefix} {success_verb.capitalize()} {len(results)} track(s):")
        for r in results:
            output.append(f"  {r}")

    if errors:
        if output:
            output.append("")  # Blank line between sections
        output.append(f"{error_prefix} {error_verb.capitalize()} {len(errors)} track(s):")
        for e in errors:
            output.append(f"  {e}")

    if not output:
        return f"No tracks were {success_verb}"

    return "\n".join(output)


def _catalog_search_term(name: str, artist: str = "") -> str:
    return f"{name} {artist}" if artist else re.sub(r" [-–—] ", " ", name)


def _song_title(song: dict) -> str:
    return song.get("attributes", {}).get("name", "")


def _song_credit(song: dict) -> str:
    return song.get("attributes", {}).get("artistName", "")


def _same_name(a: str, b: str) -> bool:
    """Equal once normalized, or as typed for a name like "!!!" that normalizes to nothing."""
    if not _normalize_for_match(a):
        return a.strip().lower() == b.strip().lower()
    return _loose_equals(a, b)


def _as_typed(name: str) -> str:
    """Lowercased, without the accents and curly quotes people leave out when typing."""
    return re.sub("[‘’ʼ]", "'", re.sub("[“”]", '"', _fold_latin_marks(name.strip().lower())))


def _without_version(title: str) -> str:
    """"Yesterday" for "Yesterday (Remastered 2009)" or "Yesterday - Live"."""
    return re.sub(r"\([^)]*\)|\[[^\]]*\]| - .*", "", title).strip() or title


def _title_distance(name: str, title: str) -> int | None:
    """0 for the same title, 1 for a version such as "Yesterday (Remastered 2009)", else None."""
    if _same_name(name, title):
        return 0
    return 1 if _same_name(name, _without_version(title)) else None


_LONGER_NAME = 2


def _credit_distance(artist: str, credit: str) -> int | None:
    """0 for the artist alone, 1 for a joint credit such as "Queen & David Bowie",
    _LONGER_NAME for one such as "Queen Tribute Band", else None."""
    # Runs of parts, not single parts: "Earth, Wind & Fire" has separators of its own.
    parts = re.split(r"(\s*[,&+]\s*|\s+(?:and|feat\.?|featuring|with|x)\s+)", credit, flags=re.I)
    names = [
        "".join(parts[start:end])
        for start in range(0, len(parts), 2)
        for end in range(start + 1, len(parts) + 1, 2)
    ]
    # "Beatles" is The Beatles, but The Smile isn't Smile.
    named = [n for n in names if _same_name(artist, n) or _same_name(f"the {artist}", n)]
    if named:
        return 0 if credit in named else 1
    if _normalize_for_match(artist) and _loose_contains(artist, credit):
        return _LONGER_NAME
    return None


def _match_title(songs: list[dict], name: str) -> tuple[dict | None, FuzzyMatchResult | None]:
    """The first song with the same title, preferring one as typed, else the best partial match."""
    same = [s for s in songs if _same_name(name, _song_title(s))]
    if not same:
        return _fuzzy_match_entity(name, songs, _song_title)
    song = min(same, key=lambda s: _as_typed(name) != _as_typed(_song_title(s)))
    return song, _title_match(name, song, "fuzzy")


def _title_match(name: str, song: dict, match_type: str) -> FuzzyMatchResult | None:
    title = _song_title(song)
    if title.lower() == name.strip().lower():
        return None
    return FuzzyMatchResult(
        matched_name=title,
        query=name,
        normalized_query=_normalize_for_match(name),
        normalized_match=_normalize_for_match(title),
        transformations=[],
        match_type=match_type,
    )


def _match_catalog_song(
    songs: list[dict], name: str, artist: str = ""
) -> tuple[dict | None, FuzzyMatchResult | None]:
    """Pick the search result matching name and optional artist.

    The closest title and credit together win, and a closer title breaks a tie. A song
    by anyone else is marked "other_artist"; see _other_artist_refusal.

    A name like "Song - Artist", given without an artist, is matched as that, as
    "Artist - Song", and as a whole title such as "Yesterday - Remastered 2009".
    """
    artist = artist.strip()
    guesses = [] if artist else _split_track_artist_candidates(name)
    if not artist and not guesses:
        return _match_title(songs, name)

    readings = guesses or [(name, artist)]
    by_artist, ranked = [], []
    for title, by in readings:
        for song in songs:
            credit_off = _credit_distance(by, _song_credit(song))
            # A guess must be credited: "Life Goes On - Live" isn't by Oliver Tree.
            if credit_off is None or (guesses and credit_off == _LONGER_NAME):
                continue
            by_artist.append((credit_off, title, song))
            title_off = _title_distance(title, _song_title(song))
            if title_off is None:
                continue
            rank = (
                title_off + credit_off,
                title_off,
                _as_typed(by) != _as_typed(_song_credit(song)),
                _as_typed(title) != _as_typed(_song_title(song)),
            )
            ranked.append((rank, title, song))
    if ranked:
        rank, title, song = min(ranked, key=lambda r: r[0])
        return song, _title_match(title, song, "partial" if rank[1] else "fuzzy")

    # Only the same title: "Hurt (Johnny Cash Cover)" contains "Hurt - Johnny Cash".
    if guesses and any(_same_name(name, _song_title(s)) for s in songs):
        return _match_title(songs, name)

    by_artist.sort(key=lambda c: c[0])
    for title, _ in readings:
        theirs = [song for _, wanted, song in by_artist if wanted == title]
        if guesses:
            # "Kansas - Live" isn't "Song for America (Live)" by Kansas.
            core = _without_version(title)
            theirs = [s for s in theirs if _loose_contains(core, _without_version(_song_title(s)))]
        matched, fuzzy_result = _fuzzy_match_entity(title, theirs, _song_title)
        if matched:
            return matched, fuzzy_result

    closest = []
    for title, by in readings:
        others = [s for s in songs if _credit_distance(by, _song_credit(s)) in (None, _LONGER_NAME)]
        closest.append((title, by, _match_title(others, title)[0]))
    # The same title first, so "Johnny Cash - Hurt" isn't "not found by Hurt".
    title, by, song = min(
        closest, key=lambda c: (c[2] is None, not c[2] or not _same_name(c[0], _song_title(c[2])))
    )
    if not song:
        return None, None
    # Often a cover or another song of the same name, so never call it exact.
    # Returned, not dropped: Apple may list the artist in another script.
    return song, FuzzyMatchResult(
        matched_name=_song_title(song),
        query=title,
        normalized_query=title.lower(),
        normalized_match=_song_title(song).lower(),
        transformations=[],
        match_type="other_artist",
        wanted_artist=by,
    )


def _other_artist_refusal(song: dict | None, fuzzy: FuzzyMatchResult | None) -> str:
    """Why not to add a song matched by title alone, or "" when the artist matched."""
    if not song or not fuzzy or fuzzy.match_type != "other_artist":
        return ""
    attrs = song.get("attributes", {})
    return (
        f"not found by {fuzzy.wanted_artist}. Closest is {attrs.get('name', '')} by "
        f"{attrs.get('artistName', 'Unknown')}; if that's the one, add it by ID: {song.get('id')}"
    )


def _find_matching_catalog_song(
    name: str, artist: str = ""
) -> tuple[dict | None, str | None, FuzzyMatchResult | None]:
    """Search catalog and find a song matching name and optional artist.

    Args:
        name: Track name to search for
        artist: Artist name (optional, for filtering)

    Returns:
        Tuple of (song_dict, error_message, fuzzy_match_result)
        - On success: (song dict, None, fuzzy_result or None); see _match_catalog_song
        - On not found: (None, "Not found in catalog", None)
        - On a failed or rate-limited search: (None, the reason, None)
    """
    try:
        songs = _search_catalog_songs(_catalog_search_term(name, artist), limit=5)
    except amp_api.SearchError as e:
        return None, str(e), None
    if not songs:
        return None, _catalog_miss_reason("Not found in catalog", amp_api.API), None

    matched, fuzzy_result = _match_catalog_song(songs, name, artist)
    if not matched:
        return None, "Not found in catalog", None
    _cache_song_metadata(matched)
    return matched, None, fuzzy_result


def _cache_song_metadata(song: dict) -> None:
    """Cache song metadata for later ID lookups."""
    attrs = song.get("attributes", {})
    catalog_id = song.get("id", "")
    song_name = attrs.get("name", "")

    if catalog_id and song_name:
        cache = get_track_cache()
        cache.set_track_metadata(
            explicit="Yes" if attrs.get("contentRating") == "explicit" else "No",
            catalog_id=catalog_id,
            isrc=attrs.get("isrc") or None,
            name=song_name,
            artist=attrs.get("artistName", ""),
            album=attrs.get("albumName", ""),
        )


def _search_catalog_songs(query: str, limit: int = 5) -> list[dict]:
    """Search catalog for songs and return raw song data.

    Args:
        query: Search term
        limit: Max results (default 5)

    Returns:
        List of song dicts with 'id', 'attributes' (name, artistName, etc.)
        Empty list on a 429, which is recorded via ``amp_api.note_status`` so
        callers can say "rate limited" instead of the false "not found" an
        empty list would otherwise imply (#42).

    Raises:
        amp_api.SearchError: the search failed for any other reason.
    """
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/search",
            headers=headers,
            params={"term": query, "types": "songs", "limit": min(limit, 25)},
            timeout=REQUEST_TIMEOUT,
        )
        amp_api.note_status(response.status_code, amp_api.API)
        if response.status_code == 200:
            data = response.json()
            return data.get("results", {}).get("songs", {}).get("data", [])
    except capabilities.CapabilityDenied:
        raise  # a level refusal is not "not found"
    except Exception as e:
        raise amp_api.SearchError(f"catalog search failed: {_api_error(e)}") from e
    if response.status_code == 429:
        return []
    raise amp_api.SearchError(f"catalog search failed: status {response.status_code}")


def _search_catalog_albums(query: str, limit: int = 5) -> list[dict]:
    """Search catalog for albums and return raw album data.

    Args:
        query: Search term
        limit: Max results (default 5)

    Returns:
        List of album dicts with 'id', 'attributes' (name, artistName, etc.)
        Empty list on error.
    """
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/search",
            headers=headers,
            params={"term": query, "types": "albums", "limit": min(limit, 25)},
            timeout=REQUEST_TIMEOUT,
        )
        amp_api.note_status(response.status_code, amp_api.API)
        if response.status_code == 200:
            data = response.json()
            return data.get("results", {}).get("albums", {}).get("data", [])
    except capabilities.CapabilityDenied:
        raise  # a level refusal is not "not found"
    except Exception:
        pass
    return []


def _find_matching_catalog_album(
    name: str, artist: str = ""
) -> tuple[dict | None, str | None, FuzzyMatchResult | None]:
    """Search catalog and find an album matching name and optional artist.

    Uses _fuzzy_match_entity for 3-pass matching:
    1. Exact match (case-insensitive) on name, with artist filter
    2. Partial match (name in album_name), with artist filter
    3. Fuzzy match on name only (relaxes artist constraint)

    Args:
        name: Album name to search for
        artist: Artist name (optional, for filtering)

    Returns:
        Tuple of (album_dict, error_message, fuzzy_match_result)
        - On success: (album dict, None, fuzzy_result or None)
        - On not found: (None, "Not found in catalog", None)
    """
    search_term = f"{name} {artist}".strip() if artist else name
    albums = _search_catalog_albums(search_term, limit=5)

    if not albums:
        return None, "Not found in catalog", None

    # Filter by artist first if provided
    def artist_matches(album: dict) -> bool:
        if not artist:
            return True
        album_artist = album.get("attributes", {}).get("artistName", "")
        return _loose_contains(artist, album_artist)

    # Candidates that match artist filter
    artist_filtered = [a for a in albums if artist_matches(a)]

    # Use generic fuzzy matching on name
    def album_name_extractor(album: dict) -> str:
        return album.get("attributes", {}).get("name", "")

    # Try fuzzy match on artist-filtered albums first
    matched = None
    fuzzy_result = None
    if artist_filtered:
        matched, fuzzy_result = _fuzzy_match_entity(name, artist_filtered, album_name_extractor)
        if matched:
            return matched, None, fuzzy_result

    # If no match with artist filter, try all albums (relaxed matching)
    if artist and not matched:
        matched, fuzzy_result = _fuzzy_match_entity(name, albums, album_name_extractor)
        if matched:
            return matched, None, fuzzy_result

    return None, "Not found in catalog", None


def _search_library_songs(query: str, limit: int = 5) -> list[dict]:
    """Search library for songs and return raw song data.

    Args:
        query: Search term
        limit: Max results (default 5)

    Returns:
        List of song dicts with 'id', 'attributes' (name, artistName, etc.)
        Empty list on a 429.

    Raises:
        amp_api.SearchError: the search failed for any other reason.
    """
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/me/library/search",
            headers=headers,
            params={"term": query, "types": "library-songs", "limit": min(limit, 25)},
            timeout=REQUEST_TIMEOUT,
        )
        amp_api.note_status(response.status_code, amp_api.API)
        if response.status_code == 200:
            data = response.json()
            return data.get("results", {}).get("library-songs", {}).get("data", [])
    except Exception as e:
        raise amp_api.SearchError(f"library search failed: {_api_error(e)}") from e
    if response.status_code == 429:
        return []
    raise amp_api.SearchError(f"library search failed: status {response.status_code}")


def _is_from_album(album: str, song_album: str) -> bool:
    """Whether the song's album contains this name as whole words, with or without a possessive:
    "Sgt. Pepper" finds "Sgt. Pepper's Lonely Hearts Club Band"."""
    first, song_first = album.split()[:1], song_album.split()[:1]
    # Normalizing drops the symbols that name albums like "?" and "÷ (Deluxe)".
    if first and not _normalize_for_match(first[0]) and first != song_first:
        return False
    wanted, found = _normalize_for_match(album), _normalize_for_match(song_album)
    if wanted.isdigit():  # past the first word, "1" is a volume or a year
        return found.split(" ")[0] == wanted
    unpossessed = _normalize_for_match(re.sub(r"['’]s\b", "", song_album))
    return not wanted or any(f" {wanted} " in f" {name} " for name in (found, unpossessed))


def _pick_song(songs: list[dict], name: str, artist: str, album: str) -> dict | None:
    """The first song with this title, artist, and album. Given an album, an exact album name
    wins, then an exact title, since a deluxe album can hold several takes of one song."""
    matches = []
    for song in songs:
        attrs = song.get("attributes", {})
        if (
            _loose_contains(name, attrs.get("name", ""))
            and _loose_contains(artist, attrs.get("artistName", ""))
            and _is_from_album(album, attrs.get("albumName", ""))
        ):
            matches.append(song)
    if not album:
        return matches[0] if matches else None

    def exactness(song: dict) -> tuple[bool, bool]:
        attrs = song["attributes"]
        return (
            _loose_equals(album, attrs.get("albumName")),
            _loose_equals(name, attrs.get("name")),
        )

    return max(matches, key=exactness, default=None)


def _song_display(attrs: dict) -> str:
    display = f"{attrs.get('name', '')} - {attrs.get('artistName', '')}"
    album = attrs.get("albumName", "")
    return f"{display} ({album})" if album else display


def _find_track_id(
    name: str, artist: str = "", album: str = ""
) -> tuple[str | None, str | None, str]:
    """Find a track by name, searching library first then catalog.

    This is the canonical way to find a track - always prefers library
    (track is already added) over catalog (would need to add first).

    Args:
        name: Track name to search for (partial match)
        artist: Artist name (optional, improves matching)
        album: Album name (optional, picks between versions)

    Returns:
        Tuple of (library_id, catalog_id, display_name)
        - If in library: (library_id, None, "Name - Artist (Album)")
        - If in catalog only: (None, catalog_id, "Name - Artist (Album)")
        - If not found or rate-limited: (None, None, "")
        - If the catalog has only another artist's: (None, None, why it was refused)

    Raises:
        amp_api.SearchError: nothing matched, and at least one search failed.
    """
    # 1. Search library first, by title alone: Apple's library search finds
    # nothing for "title artist". The rest is matched on the results.
    failures = []
    try:
        song = _pick_song(_search_library_songs(name, limit=25), name, artist, album)
    except amp_api.SearchError as e:
        song = None
        failures.append(str(e))
    if song:
        return song.get("id", ""), None, _song_display(song["attributes"])
    if not failures and amp_api.throttled_recently(rail=amp_api.API):
        return None, None, ""

    # 2. Fall back to catalog. Apple can rank the album's version outside the
    # first few results even when the search names it.
    term = f"{_catalog_search_term(name, artist)} {album}".strip()
    try:
        songs = _search_catalog_songs(term, limit=25 if album else 5)
    except amp_api.SearchError as e:
        raise amp_api.SearchError("; ".join([*failures, str(e)])) from e
    if album:
        song, refusal = _pick_song(songs, name, artist, album), ""
    else:
        song, fuzzy = _match_catalog_song(songs, name, artist)
        refusal = _other_artist_refusal(song, fuzzy)
    if refusal:
        return None, None, refusal
    if song:
        _cache_song_metadata(song)
        display = _song_display(song["attributes"])
        return None, song["id"], display + (" (library search failed)" if failures else "")
    if failures:
        raise amp_api.SearchError("; ".join(failures))
    return None, None, ""


_LIBRARY_ADD_UNANSWERED = "Apple's reply never arrived, so the add may have gone through"


def _add_to_library_api(catalog_ids: list[str], content_type: str = "songs") -> tuple[bool, str]:
    """Add content to library by catalog ID.

    Args:
        catalog_ids: List of catalog IDs
        content_type: Type of content - "songs" (default) or "albums"

    Returns:
        Tuple of (success, message)
    """
    if not catalog_ids:
        return False, "No catalog IDs provided"

    # Map type to API parameter
    type_param = {
        "songs": "ids[songs]",
        "albums": "ids[albums]",
    }.get(content_type, "ids[songs]")

    type_label = "song" if content_type == "songs" else "album"

    try:
        headers = get_headers()
        response = requests.post(
            f"{BASE_URL}/me/library",
            headers=headers,
            params={type_param: ",".join(catalog_ids)},
            timeout=REQUEST_TIMEOUT,
        )
        amp_api.note_status(response.status_code, amp_api.API)
        if response.status_code == 429:
            return False, _THROTTLED_REASON
        if response.status_code in (200, 201, 202, 204):
            return True, f"Added {len(catalog_ids)} {type_label}(s) to library"
        if response.status_code in (401, 403):
            return False, (
                f"Not authorized (status {response.status_code}) — your session may have "
                "expired. Re-run `applemusic-mcp login` or `applemusic-mcp login --dev`."
            )
        return False, f"API returned status {response.status_code}"
    except (
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ConnectionError,
        requests.exceptions.ReadTimeout,
    ) as e:
        # Any other TLS error can come after Apple has read the request.
        never_sent = "CERTIFICATE_VERIFY_FAILED" in str(e) or (
            any(isinstance(arg, MaxRetryError) for arg in e.args)
            and not isinstance(e, requests.exceptions.SSLError)
        )
        return False, str(e) if never_sent else _LIBRARY_ADD_UNANSWERED
    except Exception as e:
        return False, str(e)


def _add_songs_to_library(catalog_ids: list[str]) -> tuple[bool, str]:
    """Add songs to library by catalog ID. (Legacy wrapper)"""
    return _add_to_library_api(catalog_ids, "songs")


# A matched or re-encoded copy runs slightly longer or shorter than Apple's.
_EDITION_LENGTH_SLACK_MS = 2000


@dataclass
class _Edition:
    """One version of a song, by the details Music.app shows. It shows no Apple Music IDs
    and nothing that tells a clean version from an explicit one."""

    name: str
    artist: str
    album: str
    disc: int
    track: int
    milliseconds: int

    @classmethod
    def from_attributes(cls, attrs: dict) -> "_Edition":
        return cls(
            name=attrs.get("name") or "",
            artist=attrs.get("artistName") or "",
            album=attrs.get("albumName") or "",
            disc=attrs.get("discNumber") or 0,
            track=attrs.get("trackNumber") or 0,
            milliseconds=attrs.get("durationInMillis") or 0,
        )

    @classmethod
    def from_music_app(cls, row: dict) -> "_Edition":
        return cls(**{key: value for key, value in row.items() if key != "id"})

    @property
    def label(self) -> str:
        return f"{self.name} (from {self.album!r})" if self.album else self.name

    def looks_like(self, other: "_Edition") -> bool:
        """Whether every detail this one has agrees with the other's."""
        length_gap = abs(self.milliseconds - other.milliseconds)
        return (
            _loose_equals(self.name, other.name)
            and (not self.artist or _loose_equals(self.artist, other.artist))
            and (not self.album or _loose_equals(self.album, other.album))
            and self.disc in (0, other.disc or 1)
            and self.track in (0, other.track)
            and (not self.milliseconds or length_gap <= _EDITION_LENGTH_SLACK_MS)
        )


def _find_copies(edition: _Edition, playlist_name: Optional[str] = None) -> tuple[list[str], str]:
    """Persistent IDs of the tracks in Music.app that look like this version, in a playlist
    or the library. Returns (IDs, "") or ([], error)."""
    success, rows = asc.find_tracks(edition.name, edition.artist, playlist_name)
    if not success:
        return [], rows
    return [r["id"] for r in rows if edition.looks_like(_Edition.from_music_app(r))], ""


def _lookalike_msg(edition: _Edition) -> str:
    return (
        f"{edition.label}: another version in your library looks the same in Music.app, as clean "
        "and explicit versions can, so this ID can't be told apart there. Pass the name instead "
        "to use whichever one Music.app finds first."
    )


def _not_in_music_app_msg(edition: _Edition) -> str:
    return (
        f"{edition.label}: not in Music.app on this Mac yet. Re-run this add in a moment to put "
        "it at the end of the playlist. If it never shows up, Apple may not offer it. To use "
        "another version you have, pass the name instead."
    )


@dataclass
class _CatalogSong:
    catalog_id: str
    edition: _Edition
    library_id: str  # empty when this edition isn't in the library

    @property
    def label(self) -> str:
        name, artist = self.edition.name, self.edition.artist
        return f"{name} - {artist}" if artist else name

    def is_same_song(self, other: "_CatalogSong") -> bool:
        return (self.library_id or self.catalog_id) == (other.library_id or other.catalog_id)


def _find_library_song(
    edition: _Edition, is_requested: Callable[[dict], bool]
) -> tuple[dict, bool, str]:
    """Search the library by title for the requested song.

    Returns (library song or {}, whether another one looks like it, error).
    Reading stops at the page with the requested song: the same title ranks alongside it."""
    page_size = 25
    offset = 0
    others: list[_Edition] = []
    while True:
        try:
            response = requests.get(
                f"{BASE_URL}/me/library/search",
                headers=get_headers(),
                params={
                    "term": edition.name,
                    "types": "library-songs",
                    "limit": page_size,
                    "offset": offset,
                },
                timeout=REQUEST_TIMEOUT,
            )
            amp_api.note_status(response.status_code, amp_api.API)
            if response.status_code == 429:
                return {}, False, _THROTTLED_REASON
            if response.status_code != 200:
                reason = f"Could not check your library for {edition.name}"
                return {}, False, f"{reason} (status {response.status_code})"
            page = response.json().get("results", {}).get("library-songs", {})
        except requests.exceptions.RequestException as e:
            return {}, False, f"Could not check your library for {edition.name}: {_api_error(e)}"
        requested: dict = {}
        for row in page.get("data", []):
            if is_requested(row):
                requested = row
            else:
                others.append(_Edition.from_attributes(row.get("attributes", {})))
        if requested or not page.get("next"):
            if requested:  # the library shows the user's own tags, as Music.app does
                edition = _Edition.from_attributes(requested.get("attributes", {}))
            return requested, any(edition.looks_like(other) for other in others), ""
        offset += page_size


def _look_up_catalog_song(catalog_id: str) -> tuple[Optional[_CatalogSong], str]:
    """Look up a catalog song and its copy in the library. Returns (song, "") or (None, reason)."""
    try:
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/songs/{catalog_id}",
            headers=get_headers(),
            params={"include": "library"},
            timeout=REQUEST_TIMEOUT,
        )
        amp_api.note_status(response.status_code, amp_api.API)
        if response.status_code == 429:
            return None, _THROTTLED_REASON
        if response.status_code != 200:
            return None, f"Could not get info for {catalog_id} (status {response.status_code})"
        data = response.json().get("data", [])
        attrs = data[0].get("attributes", {}) if data else {}
        name = attrs.get("name", "")
        if not name:
            return None, f"No name found for {catalog_id}"
        # Apple says which library copy this edition has. A title search misses about a
        # third of owned songs, so it's only used when the answer leaves that out.
        edition = _Edition.from_attributes(attrs)
        library = data[0].get("relationships", {}).get("library")
        if library is not None:
            library_song = next(iter(library.get("data") or []), {})
        else:
            library_song, _, problem = _find_library_song(
                edition, lambda row: _catalog_id_of(row) == catalog_id
            )
            if problem:
                return None, problem
        # The library shows the user's own tags, as Music.app does.
        if library_song.get("attributes"):
            edition = _Edition.from_attributes(library_song["attributes"])
        return _CatalogSong(catalog_id, edition, library_song.get("id", "")), ""
    except Exception as e:
        return None, f"Could not look up {catalog_id}: {_api_error(e)}"


def _find_song_in_music_app(song: _CatalogSong) -> tuple[str, str]:
    """This song's persistent ID in Music.app, empty when it isn't there, and why it can't
    be told apart or looked for, if so."""
    copies, problem = _find_copies(song.edition)
    if problem:
        return "", _attach_error(song.edition.name, problem)
    if len(copies) > 1:
        return "", _lookalike_msg(song.edition)
    return copies[0] if copies else "", ""


def _why_not_tellable_apart(song: _CatalogSong) -> str:
    """Why this song's ID can't be told from another version's in Music.app, or "".
    Checks the library too, since the other version may be the only one synced to this Mac."""
    copy_id, problem = _find_song_in_music_app(song)
    if problem:
        return problem
    library_song, has_lookalike, problem = _find_library_song(
        song.edition,
        lambda row: row.get("id") == song.library_id
        or bool(song.catalog_id and _catalog_id_of(row) == song.catalog_id),
    )
    if problem:
        return problem
    is_owned = song.library_id or library_song
    return _lookalike_msg(song.edition) if has_lookalike or (copy_id and not is_owned) else ""


def _look_up_library_song(library_id: str) -> tuple[Optional[_CatalogSong], str]:
    """Look up a song by its library ID. Returns (song, "") or (None, reason)."""
    try:
        response = requests.get(
            f"{BASE_URL}/me/library/songs/{library_id}",
            headers=get_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        amp_api.note_status(response.status_code, amp_api.API)
        if response.status_code == 429:
            return None, _THROTTLED_REASON
        data = response.json().get("data", []) if response.status_code == 200 else []
        if not data:
            return None, f"Could not get info for {library_id}"
        edition = _Edition.from_attributes(data[0].get("attributes", {}))
        if not edition.name:
            return None, f"No name found for {library_id}"
        return _CatalogSong(_catalog_id_of(data[0]), edition, library_id), ""
    except Exception as e:
        return None, f"Could not get info for {library_id}: {_api_error(e)}"


def _look_up_song(song_id: str) -> tuple[Optional[_CatalogSong], str]:
    """Look up a song by its catalog or library ID. Returns (song, "") or (None, reason)."""
    if _is_catalog_id(song_id):
        return _look_up_catalog_song(song_id)
    return _look_up_library_song(song_id)


def _not_in_library_msg(song: _CatalogSong) -> str:
    return (
        f"{song.label} ({song.catalog_id}): not in your library. Set auto_add=True to add it "
        "from the Apple Music catalog, or pass the name to use another version you already have."
    )


def _add_catalog_song_to_library(song: _CatalogSong) -> tuple[bool, str]:
    success, msg = _add_to_library_api([song.catalog_id])
    if success or msg == _LIBRARY_ADD_UNANSWERED:
        track = song.label if success else f"{song.label} (not confirmed: {msg})"
        audit_log.log_action("add_to_library", {"tracks": [track], "method": "api"})
    return success, msg


def _add_album_to_library(album_id: str) -> tuple[bool, str]:
    """Add album to library by catalog ID."""
    return _add_to_library_api([album_id], "albums")


def _split_track_artist_candidates(combined: str) -> list[tuple[str, str]]:
    """Split a free-form 'Track - Artist' string into candidate (name, artist) pairs.

    Users often paste tracks as "Song - Artist" in a single field. This splits
    on ' - ' and returns ordered candidates to try. Returns empty list if no
    plausible split exists (no ' - ' separator).

    Ordering rationale: forward form (Song - Artist) first since that's the
    conventional write order. Reverse form (Artist - Song) as a safety net for
    users who wrote it backwards. Last-dash variants cover multi-dash names
    like "Sgt. Pepper's Lonely Hearts Club Band - Reprise - The Beatles".
    """
    dashes = list(re.finditer(r" [-–—] ", combined))
    if not dashes:
        return []
    candidates: list[tuple[str, str]] = []
    # Forward form (Song - Artist) — the common convention
    first_idx = dashes[0].start()
    left = combined[:first_idx].strip()
    right = combined[first_idx + 3 :].strip()
    if left and right:
        candidates.append((left, right))
        # Reverse form (Artist - Song) in case user wrote it backwards
        candidates.append((right, left))
    # Last-dash split differs from first-dash when multiple ' - ' present
    last_idx = dashes[-1].start()
    if last_idx != first_idx:
        left_l = combined[:last_idx].strip()
        right_l = combined[last_idx + 3 :].strip()
        if left_l and right_l and (left_l, right_l) not in candidates:
            candidates.append((left_l, right_l))
    return candidates


def _smart_as_add_track_to_playlist(
    playlist_name: str,
    track_name: str,
    artist: Optional[str],
    album: Optional[str],
) -> tuple[bool, str, Optional[tuple[str, str]]]:
    """AppleScript add-to-playlist with open-ended-input recovery.

    Tries the inputs as given first. If that fails and the caller supplied only
    a combined ``track_name`` (no artist, no album), splits on ' - ' and retries
    each candidate. Returns the matched (name, artist) pair on split success so
    callers can report what actually resolved.
    """
    ok, result = asc.add_track_to_playlist(playlist_name, track_name, artist, album)
    if ok:
        return True, result, None

    # Only try splits for genuinely open-ended inputs — don't second-guess the
    # caller when they gave us an explicit artist or album filter.
    if artist or album or " - " not in track_name:
        return False, result, None
    if "Track not found" not in result:
        return False, result, None

    for cand_name, cand_artist in _split_track_artist_candidates(track_name):
        ok2, result2 = asc.add_track_to_playlist(playlist_name, cand_name, cand_artist, None)
        if ok2:
            # Verify the split-resolved track actually landed. We've already
            # second-guessed the caller's input by splitting it; if the wrong
            # track silently got added (UI raciness, propagation lag), we'd
            # rather fail loudly than claim a false success on a guess.
            if _verify_track_in_playlist(playlist_name, cand_name, cand_artist):
                return True, result2, (cand_name, cand_artist)
            # Verify failed after a successful add. Don't try the next
            # candidate — that would risk a second wrong-track add if the
            # first one really did land but verify is just slow (iCloud
            # propagation lag). Better one suspect add than two.
            return (
                False,
                f"Added '{cand_name}' but could not verify in '{playlist_name}' "
                f"(may have landed; check manually)",
                None,
            )
    return False, result, None


def _verify_track_not_in_playlist(
    playlist_name: str,
    track_name: str = "",
    artist: str = "",
    track_id: Optional[str] = None,
) -> bool:
    """Confirm a track is NOT in a playlist, with retries.

    Inverse of _verify_track_in_playlist — used after remove operations to
    catch the symmetric false-positive: AppleScript reports successful
    removal but the track is still there (server-side state didn't accept
    the local edit). Retries to absorb propagation lag in the success case
    where removal is genuine but the local query is stale.
    """
    if not APPLESCRIPT_AVAILABLE or not (track_name or track_id):
        return False
    for i in range(_VERIFY_ATTEMPTS):
        if i > 0:
            time.sleep(_VERIFY_DELAY_S)
        if track_id:
            ok, exists = asc.find_tracks(playlist_name=playlist_name, track_id=track_id)
        else:
            ok, exists = asc.track_exists_in_playlist(playlist_name, track_name, artist or None)
        if ok and not exists:
            return True
    return False


_ROLLBACK_SETTLE_S = 2.0  # wait for Music.app's local reconciliation (~1s observed)


def _confirm_swap_track(
    track_name: str,
    artist: str = "",
    *,
    applescript_name: Optional[str] = None,
    api_id: Optional[str] = None,
    ids_before: tuple[str, ...] = (),
) -> bool:
    """Strict, artist-aware confirmation that the SPECIFIC new track is in a playlist,
    used by swaps BEFORE the destructive remove. A copy that was there before the add
    (``ids_before``, one entry each) doesn't count.

    Unlike the general verify (substring `contains`, to tolerate punctuation), this
    requires a normalized-EXACT name match plus the artist when one is given — so a
    reverted add can't hide behind a similarly-named track already in the playlist
    (e.g. adding "One" while "One More Time" is present) and cost the old track. Reads
    native truth on macOS (AppleScript; the API lags local writes) and the API off-mac.
    Retries for read-after-write lag. Fails safe: any doubt → False → swap keeps the
    old track."""
    if not track_name:
        return False
    for i in range(_VERIFY_ATTEMPTS):
        if i > 0:
            time.sleep(_VERIFY_DELAY_S)
        rows = None
        if applescript_name and APPLESCRIPT_AVAILABLE:
            ok, res = asc.search_playlist(applescript_name, track_name)
            rows = res if ok and isinstance(res, list) else None
        elif api_id:
            ok, res = _get_playlist_track_names(api_id)
            rows = res if ok and isinstance(res, list) else None
        matches = [
            r.get("id")
            for r in rows or []
            if _loose_equals(track_name, r.get("name", ""))
            and (not artist or _loose_contains(artist, r.get("artist", "")))
        ]
        if any(matches.count(i) > ids_before.count(i) for i in matches):
            return True
    return False


def _verify_track_in_playlist(
    playlist_name: str,
    track_name: str,
    artist: str,
) -> bool:
    """Confirm a track matching (name, artist) is STABLY in a playlist.

    Catches three failure modes:

    - AppleScript add-to-playlist reports success but local state hasn't
      propagated yet (re-query after a short sleep).
    - UI automation adds the wrong track silently (e.g. clicked a non-Song
      result with stale search state). If what ends up in the playlist
      doesn't match what the caller asked for, verification fails.
    - **Music.app server-side rollback** (the J&N class of bug): some
      user-created playlists (e.g. those with `canEdit:false` in the
      Apple Music REST API metadata) accept AppleScript `duplicate`
      LOCALLY for ~1 second — track visible in the playlist UI — then
      the change reverts. A naive "is the track there now?" check
      returns True during the transient window and misses the rollback
      entirely. To catch this, sleep ~2s first (covers the observed
      ~1s revert window with headroom), THEN check. Mechanism unknown
      (Apple's local de-dup / auto-curation / canEdit enforcement —
      not iCloud sync, the timing is too fast); the symptom is what
      we're protecting against.

    Uses ``track_exists_in_playlist``'s ``name contains`` + ``artist contains``
    match, which tolerates mild name/artist punctuation differences.
    """
    if not APPLESCRIPT_AVAILABLE or not track_name:
        return False

    def is_there() -> bool:
        ok, result = asc.track_exists_in_playlist(playlist_name, track_name, artist or None)
        return bool(ok and result)

    return _stays_in_playlist(is_there)


def _stays_in_playlist(is_there: Callable[[], bool]) -> bool:
    # Settle delay first — covers the rollback window. Then a short retry
    # chain to absorb local-state propagation lag.
    time.sleep(_ROLLBACK_SETTLE_S)
    for i in range(_VERIFY_ATTEMPTS):
        if i > 0:
            time.sleep(_VERIFY_DELAY_S)
        if is_there():
            return True
    return False


def _unified_auto_search_to_playlist(
    track_name: str,
    artist: str,
    playlist_name: str,
) -> tuple[bool, str, list[str]]:
    """Find-and-add an out-of-library track to a playlist.

    API path is preferred when a developer token exists (fast, accurate catalog
    search). Otherwise falls back to UI automation, which uses Music.app's
    search field + hover-click add buttons — no API credentials needed.

    Splits open-ended "Song - Artist" input on ' - ' to check for the song
    afterwards. Post-validates each path via
    ``_verify_track_in_playlist`` so a claimed success that didn't actually
    land the expected track is caught and reported (or retried via the next
    path).

    Same return signature as ``_auto_search_and_add_to_playlist`` for drop-in
    use at call sites.
    """
    steps: list[str] = []

    # Only split when no artist was supplied — respect explicit caller intent.
    search_name = track_name
    search_artist = artist
    if not artist and " - " in track_name:
        candidates = _split_track_artist_candidates(track_name)
        if candidates:
            search_name, search_artist = candidates[0]
            steps.append(f"Split '{track_name}' → name='{search_name}' artist='{search_artist}'")

    # Catalog add-to-playlist runs over the unified API (dev token generated OR
    # harvested, plus a captured media-user-token). The fragile UI automation
    # that broke across macOS/Music.app versions (#37) has been removed — there is
    # no UI fallback. If the API path isn't available, tell the user how to enable
    # it rather than degrading to something unreliable.
    if not capabilities.current().network:
        return (False, capabilities.denied_message("Adding from the catalog", "api"), steps)
    if not _can_use_library_api():
        if _forced_tokenless():
            return (False, f"Catalog add disabled: {_FORCED_TOKENLESS_MSG}", steps)
        return (
            False,
            "Catalog add needs the API. Run `applemusic-mcp login` (browser sign-in, "
            "no Apple Developer account) or `applemusic-mcp login --dev`.",
            steps,
        )

    ok, result, api_steps = _auto_search_and_add_to_playlist(track_name, artist, playlist_name)
    steps.extend(api_steps)
    if ok and _verify_track_in_playlist(playlist_name, search_name, search_artist):
        return True, result, steps
    if ok:
        # API reported success but the track isn't visible in the playlist yet —
        # treat the API result as authoritative (cloud propagation can lag the
        # read), but surface the nuance.
        steps.append("API add succeeded; playlist read not yet reflecting it (propagation lag)")
        return True, result, steps
    return False, result, steps


def _wait_for_local_sync(is_here: Callable[[], bool], start: float, steps: list[str]) -> bool:
    """Wait for a song just added to the library to reach Music.app on this Mac.

    ``start`` is when the waiting began, so several songs can share one budget; each
    is still checked at least once. Nudges a slow sync once per call, noted in ``steps``."""
    nudge_note = (
        "Sync was slow, so I triggered Music's Update Cloud Library as a "
        "last resort (brief Music.app flash) to kick the iCloud sync"
    )
    nudged = nudge_note in steps
    while True:
        if is_here():
            return True
        waited = time.monotonic() - start
        if waited >= _SYNC_POLL_BUDGET_S:
            return False
        if not nudged and waited >= _SYNC_NUDGE_AFTER_S:
            nudged = True
            if asc.update_cloud_library()[0]:
                steps.append(nudge_note)
        time.sleep(_SYNC_POLL_INTERVAL_S)


def _auto_search_and_add_to_playlist(
    track_name: str,
    artist: str,
    playlist_name: str,
    playlist_id: str | None = None,
) -> tuple[bool, str, list[str]]:
    """Search catalog for track, add to library, add to playlist.

    Args:
        track_name: Track name to search for
        artist: Artist name (optional but helps matching)
        playlist_name: Playlist name for messaging
        playlist_id: Playlist ID for API add (optional, will look up if not provided)

    Returns:
        Tuple of (success, result_message, steps_log)
    """
    steps = []
    library_note = ""

    try:
        headers = get_headers()

        # Search catalog
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/search",
            headers=headers,
            params={
                "term": _catalog_search_term(track_name, artist),
                "types": "songs",
                "limit": 5,
            },
            timeout=REQUEST_TIMEOUT,
        )

        if response.status_code != 200:
            return False, f"Catalog search failed (status {response.status_code})", steps

        data = response.json()
        songs = data.get("results", {}).get("songs", {}).get("data", [])

        song, fuzzy = _match_catalog_song(songs, track_name, artist)
        if not song:
            return False, "Not found in library or catalog", steps
        refusal = _other_artist_refusal(song, fuzzy)
        if refusal:
            return False, refusal, steps

        catalog_id = song["id"]
        attrs = song.get("attributes", {})
        found_name = attrs.get("name", "")
        found_artist = attrs.get("artistName", "")

        steps.append(f"Found in catalog: {found_name} - {found_artist}")

        # Add to library via API
        found_song = _CatalogSong(catalog_id, _Edition.from_attributes(attrs), library_id="")
        success, msg = _add_catalog_song_to_library(found_song)
        if msg == _THROTTLED_REASON:
            return False, msg, steps
        if not success:
            return False, f"{found_song.label}: library add not confirmed: {msg}", steps
        library_note = (
            f"Added '{found_name}' to your library, but adding it to the playlist hit a problem: "
        )

        # Attach the now-in-library track to the playlist via the rail that can
        # ACTUALLY write that KIND of playlist (classified by origin):
        #   api    → sanctioned dev-token POST (works, no sync race).
        #   apple  → Apple-curated; NO rail can add — reject honestly.
        #   user   → the user's own Music.app playlist. The amp-api REST add 500s on
        #            these (verified), so on macOS (this path) attach via AppleScript;
        #            the track was just library-added to the cloud, so poll for it to
        #            sync into the local Music.app first.
        if playlist_id:
            pl = {"id": playlist_id, "canEdit": True}  # explicit id from caller
        else:
            pl = amp_api.resolve_playlist(playlist_name, api_created_only=False)
        if not pl:
            return (
                False,
                f"{library_note}Could not find playlist '{playlist_name}' in your library "
                "(a just-created playlist can take a moment to sync before it's addable)",
                steps,
            )
        playlist_id = pl["id"]
        kind = amp_api.playlist_kind(pl)

        if kind == "apple":
            return (
                False,
                f"{library_note}'{playlist_name}' is an Apple-curated playlist — you can't add "
                "your own tracks to it (it's Apple's content, not editable on any path).",
                steps,
            )

        if kind == "api":
            pl_add_response = requests.post(
                f"{BASE_URL}/me/library/playlists/{playlist_id}/tracks",
                headers=headers,
                json={"data": [{"id": catalog_id, "type": "songs"}]},
                timeout=REQUEST_TIMEOUT,
            )
            if pl_add_response.status_code in (200, 201, 204):
                return (
                    True,
                    f"{found_name} - {found_artist} "
                    "(in your library and the playlist, via the Apple Music API)",
                    steps,
                )
            return (
                False,
                f"{library_note}Failed to add to playlist (status {pl_add_response.status_code})",
                steps,
            )

        # kind == "user": macOS-only (off-mac never reaches here). The catalog track
        # was just library-added in the cloud; wait for it to sync down to the LOCAL
        # Music.app, then attach via AppleScript.
        if not APPLESCRIPT_AVAILABLE:  # pragma: no cover  # off-mac uses _playlist_add_api
            return (
                False,
                f"{library_note}'{playlist_name}' was created in Music.app; the web API can't "
                "modify it. Adding to it currently requires macOS.",
                steps,
            )
        # Don't nudge "Update Cloud Library" UP FRONT: measured A/B, nudging at t=0
        # didn't speed the cloud→local sync — a sample synced ~11s WITHOUT it vs ~90s
        # WITH (activating Music likely interrupts the in-flight sync), and it steals
        # focus + needs a menu item that's absent when Sync Library is off. So let the
        # natural (usually fast) sync run, polling the LOCAL library; only as a LAST
        # RESORT — if it still hasn't landed after _SYNC_NUDGE_AFTER_S — nudge once to
        # kick a stuck sync. Capped so we never hold the caller past ~30s.
        synced = _wait_for_local_sync(
            lambda: asc.find_library_track(found_name, found_artist or "")[0],
            time.monotonic(),
            steps,
        )
        if synced:
            # Synced locally — attach via AppleScript, then verify. CRITICAL: the
            # `duplicate` add must happen AT MOST ONCE. A successful add whose verify
            # lags (iCloud propagation) must NOT trigger a re-add — that's how the old
            # loop stacked up to 4 duplicate copies. So: retry the ADD only while it
            # keeps failing with "Track not found" (nothing landed yet); once an add
            # succeeds, stop adding and only re-poll the verify.
            added = False
            for _ in range(4):
                if not added:
                    ok2, res2, _split = _smart_as_add_track_to_playlist(
                        playlist_name, found_name, found_artist or None, None
                    )
                    if ok2:
                        added = True
                    elif "Track not found" not in res2:
                        return False, library_note + _attach_error(found_name, res2), steps
                    # else: not findable yet — safe to retry the add next loop
                if added and _verify_track_in_playlist(
                    playlist_name, found_name, found_artist or ""
                ):
                    steps.append("Attached via Music.app (native)")
                    return (
                        True,
                        f"{found_name} - {found_artist} "
                        "(added to library via the Apple Music API; "
                        "attached to playlist via Music.app)",
                        steps,
                    )
                time.sleep(_VERIFY_DELAY_S)
            if added:
                # The `duplicate` ran but native verify never confirmed it — treat as
                # NOT landed (no optimistic "likely landed"; that's exactly what misled
                # us when Music.app silently reverted the edit). This is the server-side
                # rollback state — the real fix is to relaunch Music.app.
                steps.append("Attach did not persist on native verify (likely a Music.app revert)")
                return (
                    False,
                    f"Added '{found_name}' to your library, but attaching it to "
                    f"'{playlist_name}' did not persist — Music.app silently reverted the "
                    "edit (an Apple bug; even a manual add fails in this state). Quit and "
                    "reopen Music.app, then re-run this add. (Re-adding without relaunching "
                    "won't stick.)",
                    steps,
                )
        # Not synced within the budget (Apple's iCloud sync is variable — usually
        # seconds, occasionally a minute+). The library-add succeeded; tell the model
        # exactly that and the one-step fix so the experience stays smooth.
        return (
            False,
            f"Added '{found_name}' to your library — but it hasn't finished syncing to "
            f"this Mac yet, so it's not in '{playlist_name}' yet. This is Apple's iCloud "
            f"sync (usually seconds, sometimes up to a minute). The track is safely in "
            f"your library; re-run this exact add in a moment and it'll attach instantly.",
            steps,
        )

    except Exception as e:
        return False, library_note + _api_error(e), steps


def _rate_song_api(song_id: str, rating: str) -> tuple[bool, str]:
    """Rate a song via API.

    Args:
        song_id: Catalog song ID
        rating: 'love' or 'dislike'

    Returns:
        Tuple of (success, message)
    """
    rating_value = {"love": 1, "dislike": -1}.get(rating.lower())
    if rating_value is None:
        return False, "rating must be 'love' or 'dislike'"

    try:
        headers = get_headers()
        body = {"type": "rating", "attributes": {"value": rating_value}}
        response = requests.put(
            f"{BASE_URL}/me/ratings/songs/{song_id}",
            headers=headers,
            json=body,
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code in (200, 201, 204):
            return True, f"Marked as {rating}"
        if response.status_code in (401, 403):
            return False, (
                f"Not authorized (status {response.status_code}) — your session may have "
                "expired. Re-run `applemusic-mcp login` or `applemusic-mcp login --dev`."
            )
        return False, f"API returned status {response.status_code}"
    except Exception as e:
        return False, str(e)


# ============ PLAYLIST MANAGEMENT ============


def _playlist_list(
    format: str = "text",
    export: str = "none",
    full: bool = False,
    filter: str = "",
    limit: int = 0,
    offset: int = 0,
) -> str:
    """Internal: Get playlists, optionally narrowed by name (loose match) and paged.

    limit=0 returns everything from offset onward. Paging metadata (the
    "a-b of N" range) appears only in text output; json and csv hold just the
    returned page.
    """
    if offset < 0:
        return f"Offset must be 0 or greater, got {offset}"
    playlist_data = []

    # Try AppleScript first (local, instant, no auth required)
    if APPLESCRIPT_AVAILABLE:
        success, as_playlists = asc.get_playlists()
        if success:
            if not as_playlists:
                return "No playlists in library"
            for p in as_playlists:
                playlist_data.append(
                    {
                        "id": p.get("id", ""),
                        "name": p.get("name", "Unknown"),
                        "track_count": p.get("track_count", 0),
                        "smart": p.get("smart", False),
                        "can_edit": True,  # AS can edit any playlist
                    }
                )
            if filter:
                playlist_data = [p for p in playlist_data if _loose_contains(filter, p["name"])]
                if not playlist_data:
                    return f"No playlists matching '{filter}'"
            playlist_data, total_count, error = _apply_pagination(playlist_data, limit, offset)
            if error:
                return error
            return format_output(
                playlist_data,
                format,
                export,
                full,
                "playlists",
                total_count=total_count,
                offset=offset,
            ) + _more_items_hint(format, len(playlist_data), offset, total_count, noun="playlists")
        # AppleScript failed on macOS — surface the actionable error
        # instead of cascading to API and leaking "Developer token not
        # found" when the real cause is Music.app not running or
        # Automation permissions denied.
        as_error = str(as_playlists) if as_playlists else "AppleScript get_playlists failed"
        return f"Error listing playlists: {_format_applescript_error(as_error, 'list playlists')}"

    # Fall back to API (non-macOS only)
    try:
        headers = get_headers()
        all_playlists = []
        api_offset = 0

        # Paginate to get all playlists
        while True:
            response = requests.get(
                f"{BASE_URL}/me/library/playlists",
                headers=headers,
                params={"limit": 100, "offset": api_offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            playlists = response.json().get("data", [])
            if not playlists:
                break
            all_playlists.extend(playlists)
            if len(playlists) < 100:
                break
            api_offset += 100

        # Extract playlist data
        for playlist in all_playlists:
            attrs = playlist.get("attributes", {})
            desc = attrs.get("description", {})

            playlist_data.append(
                {
                    "id": playlist.get("id", ""),
                    "name": attrs.get("name", "Unknown"),
                    "can_edit": attrs.get("canEdit", False),
                    "is_public": attrs.get("isPublic", False),
                    "date_added": attrs.get("dateAdded", ""),
                    "last_modified": attrs.get("lastModifiedDate", ""),
                    "description": (
                        desc.get("standard", "") if isinstance(desc, dict) else str(desc)
                    ),
                    "has_catalog": attrs.get("hasCatalog", False),
                }
            )

        if filter:
            playlist_data = [p for p in playlist_data if _loose_contains(filter, p["name"])]
            if not playlist_data:
                return f"No playlists matching '{filter}'"

        playlist_data, total_count, error = _apply_pagination(playlist_data, limit, offset)
        if error:
            return error

        # Add token warning if text format
        warning = get_token_expiration_warning()
        prefix = f"{warning}\n\n" if warning and format == "text" else ""

        return prefix + format_output(
            playlist_data,
            format,
            export,
            full,
            "playlists",
            total_count=total_count,
            offset=offset,
        ) + _more_items_hint(format, len(playlist_data), offset, total_count, noun="playlists")

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


# `playlist(action="tracks")` returns one page of this many tracks unless the
# caller passes a `limit` (0 means every track). It bounds the response for a
# playlist with thousands of tracks; the output says when it applies.
_PLAYLIST_TRACKS_DEFAULT_LIMIT = 500


def _read_playlist_window(
    playlist_name: str,
    offset: int,
    limit: int,
    predicate: Optional[Callable[[dict], bool]] = None,
) -> tuple[bool, Any, Optional[int]]:
    """Read the tracks `limit`/`offset` ask for from Music.app, and no others.

    With a `predicate` (the `filter`), pages are read and filtered until `limit`
    matches are found; `offset` then skips matches. Without one, a positive
    `limit` reads a single page and `limit=0` reads the rest of the playlist.

    Returns (success, tracks or error string, total). `total` is the number of
    tracks (matching tracks, with a predicate) in the whole playlist, or None
    when a filtered read stopped at `limit` before reaching the end.
    """
    offset = max(0, offset)
    if predicate is not None:
        return asc.get_playlist_tracks_matching(playlist_name, predicate, offset, limit)
    # limit=0 reads to the end, still a page at a time. The total comes from Music.app,
    # not from counting the tracks returned: the per-track fallback skips a track it
    # cannot read, and a count of what came back would undercount the playlist.
    return asc.get_playlist_tracks_page(
        playlist_name, offset, limit if limit > 0 else asc.ALL_TRACKS
    )


def _more_items_hint(
    format: str,
    shown: int,
    offset: int,
    total: Optional[int],
    covered: Optional[int] = None,
    noun: str = "tracks",
) -> str:
    """Tell the caller that a listing stopped short, and how to get the rest.

    `total` is None when it is unknown because a filtered read stopped at its
    limit. `covered` is how many playlist positions the read spanned, when that
    differs from the rows shown (the per-track fallback skips a track it cannot
    read); the next page starts after the positions covered, not after the rows.
    Only the text format gets a hint: json and csv stay pure data.
    """
    if format != "text" or shown <= 0:
        return ""
    next_offset = offset + (shown if covered is None else covered)
    if total is None:
        return (
            f"\n(More matching {noun} may follow: pass offset={next_offset} for the next "
            "page, or limit=0 for all of them.)"
        )
    if next_offset < total:
        return (
            f"\n({total - next_offset} more {noun}: pass offset={next_offset} for the next "
            "page, or limit=0 for all of them.)"
        )
    return ""


def _playlist_tracks(
    playlist: str = "",
    filter: str = "",
    limit: int = _PLAYLIST_TRACKS_DEFAULT_LIMIT,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    fetch_explicit: Optional[bool] = None,
) -> str:
    """Internal: Get playlist tracks."""
    start_time = time.time()
    query_stats = {"cache_hits": 0, "cache_misses": 0, "api_calls": 0}
    offset = max(0, offset)  # a negative offset would slice from the end and mislabel the page

    # Resolve playlist parameter
    resolved: ResolvedPlaylist = _resolve_playlist(playlist)
    if resolved.error:
        return resolved.error

    # Apply user preferences
    if fetch_explicit is None:
        prefs = get_user_preferences()
        fetch_explicit = prefs["fetch_explicit"]

    use_api = bool(resolved.api_id)
    use_applescript = bool(resolved.applescript_name)

    # Use AppleScript with name (only if we don't have API ID)
    if use_applescript and not use_api:
        if not APPLESCRIPT_AVAILABLE:
            return "Error: AppleScript (playlist_name) requires macOS"

        # Read only the window that was asked for. A listing used to fetch a fixed
        # 500 tracks and then page through those, so a longer playlist looked like
        # it ended at 500 and `offset` could not reach the rest.
        def matches_filter(t: dict) -> bool:
            return _loose_contains(filter, t["name"]) or _loose_contains(filter, t["artist"])

        predicate = matches_filter if filter else None
        success, result, total_count = _read_playlist_window(
            resolved.applescript_name, offset, limit, predicate
        )
        if not success:
            return f"Error: {_format_applescript_error(str(result), 'list playlist tracks')}"
        if total_count == 0 and not filter:
            return "Playlist is empty"
        if total_count and offset > total_count:
            return f"Offset {offset} exceeds {total_count} items"

        # Format AppleScript results
        track_data = []
        for t in result:
            track_data.append(
                {
                    "name": t.get("name", "Unknown"),
                    "artist": t.get("artist", "Unknown"),
                    "album": t.get("album", ""),
                    "duration": t.get("duration", "0:00"),
                    "genre": t.get("genre", ""),
                    "year": t.get("year", ""),
                    "explicit": "Unknown",  # Will be enriched below if fetch_explicit=True
                    "id": t.get("id", ""),
                }
            )

        # Enrich with explicit status via API if requested
        # Uses TrackCache for ID-based caching (persistent, library, catalog IDs)
        if fetch_explicit and track_data:
            try:
                cache = get_track_cache()

                # First pass: fill in what we know from cache (ID-based lookup only)
                unknown_tracks = []
                for track in track_data:
                    track_id = track.get("id", "")
                    if track_id:
                        cached_explicit = cache.get_explicit(track_id)
                        if cached_explicit:
                            track["explicit"] = cached_explicit
                            query_stats["cache_hits"] += 1
                            continue
                    query_stats["cache_misses"] += 1
                    unknown_tracks.append(track)

                # If we have unknown tracks, fetch from API
                if unknown_tracks:
                    headers = get_headers()

                    # Find the playlist in the API library by matching name
                    query_stats["api_calls"] += 1
                    response = requests.get(
                        f"{BASE_URL}/me/library/playlists",
                        headers=headers,
                        params={"limit": 100},
                        timeout=REQUEST_TIMEOUT,
                    )

                    if response.status_code == 200:
                        playlists = response.json().get("data", [])
                        api_playlist_id = None

                        # Find matching playlist by name
                        for pl in playlists:
                            pl_name = pl.get("attributes", {}).get("name", "")
                            wanted = resolved.label
                            if _loose_equals(pl_name, wanted) or _loose_contains(wanted, pl_name):
                                api_playlist_id = pl.get("id")
                                break

                        # If found, fetch all tracks from API with explicit info
                        if api_playlist_id:
                            all_api_tracks = []
                            api_offset = 0

                            while True:
                                query_stats["api_calls"] += 1
                                track_response = requests.get(
                                    f"{BASE_URL}/me/library/playlists/{api_playlist_id}/tracks",
                                    headers=headers,
                                    params={"limit": 100, "offset": api_offset},
                                    timeout=REQUEST_TIMEOUT,
                                )
                                if track_response.status_code != 200:
                                    break

                                tracks = track_response.json().get("data", [])
                                if not tracks:
                                    break

                                all_api_tracks.extend(tracks)
                                if len(tracks) < 100:
                                    break
                                api_offset += 100

                            # Build temporary maps for matching (normalized keys -> API data)
                            # Multiple keys for fallback matching: name+artist+album, name+artist, name
                            api_track_map_full = {}  # name+artist+album
                            api_track_map_partial = {}  # name+artist (for fallback)
                            api_track_map_name = {}  # name only (for last resort, only if unique)
                            api_track_name_counts = {}  # count occurrences of each name

                            for api_track in all_api_tracks:
                                attrs = api_track.get("attributes", {})
                                play_params = attrs.get("playParams", {})
                                library_id = api_track.get("id", "")
                                catalog_id = play_params.get("catalogId", "")
                                isrc = attrs.get("isrc", "")
                                track_name = _normalize_for_match(attrs.get("name", ""))
                                track_artist = _normalize_for_match(attrs.get("artistName", ""))
                                track_album = _normalize_for_match(attrs.get("albumName", ""))
                                explicit = (
                                    "Yes" if attrs.get("contentRating") == "explicit" else "No"
                                )

                                api_data = {
                                    "library_id": library_id,
                                    "catalog_id": catalog_id,
                                    "isrc": isrc,
                                    "explicit": explicit,
                                }

                                # Full match key (name+artist+album)
                                full_key = f"{track_name}|||{track_artist}|||{track_album}"
                                api_track_map_full[full_key] = api_data

                                # Partial match key (name+artist) for fallback
                                partial_key = f"{track_name}|||{track_artist}"
                                if partial_key not in api_track_map_partial:
                                    api_track_map_partial[partial_key] = api_data

                                # Name-only map (only use if name is unique)
                                api_track_name_counts[track_name] = (
                                    api_track_name_counts.get(track_name, 0) + 1
                                )
                                api_track_map_name[track_name] = api_data

                            # Match AppleScript tracks to API tracks and cache
                            for track in track_data:
                                if track["explicit"] != "Unknown":
                                    continue

                                persistent_id = track.get("id", "")
                                norm_name = _normalize_for_match(track["name"])
                                norm_artist = _normalize_for_match(track["artist"])
                                norm_album = _normalize_for_match(track["album"])

                                # Try full match first
                                full_key = f"{norm_name}|||{norm_artist}|||{norm_album}"
                                api_data = api_track_map_full.get(full_key)

                                # Fallback to partial match (name+artist)
                                if not api_data:
                                    partial_key = f"{norm_name}|||{norm_artist}"
                                    api_data = api_track_map_partial.get(partial_key)

                                # Last resort: name only (if unique in playlist)
                                if not api_data and api_track_name_counts.get(norm_name, 0) == 1:
                                    api_data = api_track_map_name.get(norm_name)

                                if api_data:
                                    track["explicit"] = api_data["explicit"]

                                    # Cache by all IDs for this track
                                    cache.set_track_metadata(
                                        explicit=api_data["explicit"],
                                        persistent_id=persistent_id,
                                        library_id=api_data["library_id"],
                                        catalog_id=api_data["catalog_id"],
                                        isrc=api_data["isrc"] or None,
                                        name=track["name"],
                                        artist=track["artist"],
                                        album=track.get("album", ""),
                                    )
                                else:
                                    # Cache unmatched track as Unknown to avoid re-fetching
                                    if persistent_id:
                                        cache.set_track_metadata(
                                            explicit="Unknown",
                                            persistent_id=persistent_id,
                                        )

            except Exception:
                pass  # API not available - explicit stays "Unknown"

        safe_name = "".join(c if c.isalnum() else "_" for c in resolved.label)
        result = format_output(
            track_data,
            format,
            export,
            full,
            f"playlist_{safe_name}",
            total_count=total_count or 0,
            offset=offset,
        )
        # An unfiltered window spans `limit` positions even if a track in it was
        # unreadable and left out; a filtered one counts matches, which are rows.
        covered = None
        if not filter and total_count is not None:
            to_end = max(0, total_count - offset)
            covered = min(limit, to_end) if limit > 0 else to_end  # limit=0 reads to the end
        result += _more_items_hint(format, len(track_data), offset, total_count, covered)

        # Add timing and stats
        elapsed = time.time() - start_time
        stats_line = f"\n\n⏱️ {elapsed:.2f}s | Cache: {query_stats['cache_hits']} hits, {query_stats['cache_misses']} misses | API calls: {query_stats['api_calls']}"

        # Log to audit
        if fetch_explicit:
            audit_log.log_action(
                "playlist_query",
                {
                    "playlist": resolved.label,
                    # Unknown (None) when a filtered read stopped at its limit: log the
                    # matches seen so far, a lower bound, not a misleading 0.
                    "track_count": (
                        total_count if total_count is not None else offset + len(track_data)
                    ),
                    "duration_sec": round(elapsed, 2),
                    "cache_hits": query_stats["cache_hits"],
                    "cache_misses": query_stats["cache_misses"],
                    "api_calls": query_stats["api_calls"],
                },
            )

        fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
        return result + fuzzy_info + stats_line

    # Use API with ID
    try:
        headers = get_headers()
        all_tracks = []

        # Optimization: if no filter and limit specified, only fetch what we need
        # Use playlist_track_count for total if available
        can_optimize = not filter and limit > 0
        if can_optimize:
            # Fetch only offset+limit tracks. Capture meta.total from the
            # first response so the header can show "1-200 of 436" rather
            # than masking truncation when limit is set. The library-playlists
            # endpoint omits trackCount, but the /tracks endpoint returns
            # meta.total on every page — no extra API call needed.
            true_total = None
            needed = offset + limit
            api_offset = 0
            while len(all_tracks) < needed:
                batch_limit = min(100, needed - len(all_tracks))
                query_stats["api_calls"] += 1
                response = requests.get(
                    f"{BASE_URL}/me/library/playlists/{resolved.api_id}/tracks",
                    headers=headers,
                    params={"limit": batch_limit, "offset": api_offset},
                    timeout=REQUEST_TIMEOUT,
                )
                if response.status_code == 404:
                    break
                response.raise_for_status()
                payload = response.json()
                if true_total is None:
                    meta_total = payload.get("meta", {}).get("total")
                    if isinstance(meta_total, int) and meta_total >= 0:
                        true_total = meta_total
                tracks = payload.get("data", [])
                if not tracks:
                    break
                all_tracks.extend(tracks)
                if len(tracks) < batch_limit:
                    break
                api_offset += batch_limit

            if not all_tracks:
                return "Playlist is empty"

            total_count = true_total if true_total is not None else len(all_tracks)
            if total_count and offset > total_count:
                return f"Offset {offset} exceeds {total_count} items"

            track_data = [extract_track_data(t, full) for t in all_tracks]

            # Apply pagination locally (skip offset, take limit)
            if offset > 0:
                track_data = track_data[offset:]
            track_data = track_data[:limit]

            safe_id = resolved.api_id.replace(".", "_")
            result = format_output(
                track_data,
                format,
                export,
                full,
                f"playlist_{safe_id}",
                total_count=total_count,
                offset=offset,
            )
            result += _more_items_hint(format, len(track_data), offset, total_count)

            # Add stats line
            elapsed = time.time() - start_time
            stats_line = f"\n\n⏱️ {elapsed:.2f}s | API calls: {query_stats['api_calls']}"
            # The fuzzy-match note belongs here too: the default limit now routes
            # a plain `tracks` call through this path, which used to drop it.
            fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
            return result + fuzzy_info + stats_line

        # Full fetch path (filter specified or no limit)
        api_offset = 0
        while True:
            query_stats["api_calls"] += 1
            response = requests.get(
                f"{BASE_URL}/me/library/playlists/{resolved.api_id}/tracks",
                headers=headers,
                params={"limit": 100, "offset": api_offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            tracks = response.json().get("data", [])
            if not tracks:
                break
            all_tracks.extend(tracks)
            if len(tracks) < 100:
                break
            api_offset += 100

        if not all_tracks:
            return "Playlist is empty"

        track_data = [extract_track_data(t, full) for t in all_tracks]

        # Apply filter
        if filter:
            track_data = [
                t
                for t in track_data
                if _loose_contains(filter, t["name"]) or _loose_contains(filter, t["artist"])
            ]

        # Apply pagination
        track_data, total_count, error = _apply_pagination(track_data, limit, offset)
        if error:
            return error

        safe_id = resolved.api_id.replace(".", "_")
        result = format_output(
            track_data,
            format,
            export,
            full,
            f"playlist_{safe_id}",
            total_count=total_count,
            offset=offset,
        )
        result += _more_items_hint(format, len(track_data), offset, total_count)

        # Add stats line
        elapsed = time.time() - start_time
        stats_line = f"\n\n⏱️ {elapsed:.2f}s | API calls: {query_stats['api_calls']}"
        fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
        return result + fuzzy_info + stats_line

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _playlist_search(
    query: str,
    playlist: str = "",
) -> str:
    """Internal: Search playlist tracks."""
    # Resolve playlist parameter
    resolved: ResolvedPlaylist = _resolve_playlist(playlist)
    if resolved.error:
        return resolved.error

    use_api = bool(resolved.api_id)
    use_applescript = bool(resolved.applescript_name)

    matches = []

    if use_applescript and not use_api and not APPLESCRIPT_AVAILABLE:
        return "Error: playlist_name requires macOS"

    # Prefer native AppleScript on macOS — it's the GROUND TRUTH. The API/cache path
    # lags native writes by minutes (showed just-removed tracks as present and new
    # ones as absent right after edits), so on a Mac read Music.app directly.
    if use_applescript and APPLESCRIPT_AVAILABLE:
        # Use native AppleScript search (fast, same as Music app search field)
        success, result = asc.search_playlist(resolved.applescript_name, query)
        if not success:
            return f"Error: {_format_applescript_error(str(result), 'search playlist')}"
        for t in result:
            track_id = t.get("id", "")
            matches.append({"name": t["name"], "artist": t["artist"], "id": track_id})
    elif use_api:
        # API path: manually filter tracks (cross-platform; off-mac, or no native).
        success, tracks = _get_playlist_track_names(resolved.api_id)
        if not success:
            return f"Error: {tracks}"
        for t in tracks:
            name = t.get("name", "")
            artist = t.get("artist", "")
            album = t.get("album", "")
            track_id = t.get("id", "")
            if (
                _loose_contains(query, name)
                or _loose_contains(query, artist)
                or _loose_contains(query, album)
            ):
                matches.append({"name": name, "artist": artist, "id": track_id})

    fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)

    if not matches:
        return f"No matches for '{query}'{fuzzy_info}"

    def format_match(m: dict) -> str:
        return f"{m['name']} by {m['artist']} {m['id']}"

    if len(matches) == 1:
        return f"Found: {format_match(matches[0])}{fuzzy_info}"

    output = f"Found {len(matches)} matches:\n"
    output += "\n".join(f"  - {format_match(m)}" for m in matches[:10])
    if len(matches) > 10:
        output += f"\n  ...and {len(matches) - 10} more"
    return output + fuzzy_info


def _is_catalog_id(track_id: str) -> bool:
    """Check if an ID is a catalog ID (numeric) vs library ID (prefixed or hex).

    Catalog IDs are purely numeric (e.g., "1440783617").
    Library IDs are either prefixed (i.XXX, l.XXX, p.XXX) or hexadecimal strings.

    Uses _detect_id_type() internally for consistent ID classification.
    """
    return _detect_id_type(track_id) == "catalog"


def _get_playlist_track_names(playlist_id: str) -> tuple[bool, list[dict] | str]:
    """Get track names from a playlist for duplicate checking."""
    try:
        headers = get_headers()
        all_tracks = []
        offset = 0

        while True:
            response = requests.get(
                f"{BASE_URL}/me/library/playlists/{playlist_id}/tracks",
                headers=headers,
                params={"limit": 100, "offset": offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            tracks = response.json().get("data", [])
            if not tracks:
                break
            all_tracks.extend(tracks)
            if len(tracks) < 100:
                break
            offset += 100

        return True, [
            {
                "id": t.get("id", ""),
                "catalog_id": _catalog_id_of(t),
                "name": t.get("attributes", {}).get("name", ""),
                "artist": t.get("attributes", {}).get("artistName", ""),
            }
            for t in all_tracks
        ]
    except Exception as e:
        return False, _api_error(e)


def _catalog_id_of(library_song: dict) -> str:
    """The Apple Music ID of a library song; empty for one that isn't from there."""
    play_params = library_song.get("attributes", {}).get("playParams", {})
    return str(play_params.get("catalogId") or "")


def _find_track_in_list(tracks: list[dict], track_name: str, artist: str = "") -> list[str]:
    """Find matching tracks in a list by name/artist."""
    matches = []

    for t in tracks:
        if _loose_contains(track_name, t["name"]):
            if artist:
                if _loose_contains(artist, t["artist"]):
                    matches.append(f"{t['name']} - {t['artist']}")
            else:
                matches.append(f"{t['name']} - {t['artist']}")

    return matches


def _playlist_create(name: str, description: str = "") -> str:
    """Internal: Create playlist."""
    # Try AppleScript first (local, instant, no auth required)
    if APPLESCRIPT_AVAILABLE:
        success, result = asc.create_playlist(name, description)
        if success:
            audit_log.log_action(
                "create_playlist",
                {"name": name, "playlist_id": result, "method": "applescript"},
                undo_info={"playlist_name": name, "playlist_id": result},
            )
            return f"Created playlist '{name}' (ID: {result})"
        # AppleScript failed on macOS. Don't cascade to the API path —
        # that leaks "Developer token not found" when the real cause is
        # Music.app not running or Automation permissions denied. Surface
        # the actionable AS error directly. Falling back to API would only
        # help if the user has a token configured AND wants to bypass AS;
        # they can opt in by running on a non-darwin host.
        return f"Error creating playlist: {_format_applescript_error(result, 'create playlist')}"

    # Fall back to API (non-macOS only)
    try:
        headers = get_headers()

        body = {"attributes": {"name": name, "description": description}}

        response = requests.post(
            f"{BASE_URL}/me/library/playlists",
            headers=headers,
            json=body,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        playlist_id = data.get("data", [{}])[0].get("id")
        audit_log.log_action(
            "create_playlist",
            {"name": name, "playlist_id": playlist_id, "method": "api"},
            undo_info={"playlist_name": name, "playlist_id": playlist_id},
        )
        return f"Created playlist '{name}' (ID: {playlist_id})"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _macos_only(action_name: str) -> Optional[str]:
    """Return the standard "requires macOS" error if AppleScript isn't available.

    Used by playlist() / library() dispatcher branches as a one-line gate:
    ``if (err := _macos_only("remove")): return err``.
    """
    if not APPLESCRIPT_AVAILABLE:
        return f"Error: {action_name} action requires macOS"
    return None


def _playlist_create_folder(path: str) -> str:
    """Internal: Create a folder or folder path. Supports slash-separated paths.

    e.g. "Summer/Chill/Deep" creates all three levels, nesting each.
    """
    if APPLESCRIPT_AVAILABLE:
        if "/" in path:
            # Multi-level path
            success, result = asc.create_folder_path(path)
        else:
            success, result = asc.create_folder(path)
        if success:
            audit_log.log_action(
                "create_folder",
                {"path": path, "folder_id": result, "method": "applescript"},
            )
            return f"Created folder path '{path}' (ID: {result})"
        return f"Error creating folder: {result}"

    # API fallback: POST /v1/me/library/playlist-folders (single level only)
    if "/" in path:
        return "Error: Nested folder paths require macOS. API only supports single-level folders."
    try:
        headers = get_headers()
        response = requests.post(
            f"{BASE_URL}/me/library/playlist-folders",
            headers={**headers, "Content-Type": "application/json"},
            json={"attributes": {"name": path}},
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code in (200, 201):
            data = response.json().get("data", [{}])
            folder_id = data[0].get("id", "") if data else ""
            audit_log.log_action(
                "create_folder",
                {"path": path, "folder_id": folder_id, "method": "api"},
            )
            return f"Created folder '{path}' (ID: {folder_id})"
        return f"Error creating folder via API: HTTP {response.status_code}"
    except FileNotFoundError:
        return "Error: API credentials required for folder creation on non-macOS"
    except requests.exceptions.RequestException as e:
        return _api_error(e)


def _playlist_tree() -> str:
    """Internal: Show folder hierarchy."""
    if not APPLESCRIPT_AVAILABLE:
        return "Error: tree view requires macOS"
    success, result = asc.get_folder_tree()
    if success:
        return result if result.strip() else "No folders found."
    return f"Error: {result}"


def _playlist_path(name: str) -> str:
    """Internal: Get the full folder path of a playlist or folder."""
    if not APPLESCRIPT_AVAILABLE:
        return "Error: path lookup requires macOS"
    if not name:
        return "Error: playlist or folder name required"
    success, result = asc.get_playlist_path(name)
    if success:
        return result
    return f"Error: {result}"


def _playlist_move(playlist_name: str, folder_name: str) -> str:
    """Internal: Move a playlist into a folder via AppleScript."""
    success, result = asc.move_to_folder(playlist_name, folder_name)
    if success:
        audit_log.log_action(
            "move_to_folder",
            {"playlist": playlist_name, "folder": folder_name, "method": "applescript"},
        )
        return result
    return f"Error moving playlist: {result}"


def _playlist_move_to_root(playlist_name: str) -> str:
    """Internal: Move a playlist out of its folder to the top level."""
    success, result = asc.move_to_root(playlist_name)
    if success:
        audit_log.log_action(
            "move_to_root",
            {"playlist": playlist_name, "method": "applescript"},
        )
        return result
    return f"Error: {result}"


def _playlist_create_in_folder(name: str, folder: str, description: str = "") -> str:
    """Internal: Create a playlist inside a folder. Creates the folder if it doesn't exist."""
    # Off-mac there's no AppleScript — route through the web API (folder create +
    # playlist create + move). The native branch below would silently fail every
    # osascript call and then falsely claim the playlist was removed.
    if not APPLESCRIPT_AVAILABLE:
        _folder_create_api(folder)  # ok if it already exists
        create_result = _playlist_create_api(name, description)
        if "Error" in create_result:
            return create_result
        move_result = _playlist_move_api(name, folder)
        if "Error" in move_result:
            return (
                f"Created playlist '{name}', but couldn't move it into '{folder}': "
                f"{move_result}. It's in your library at the top level (NOT removed) — "
                f"move it manually or retry."
            )
        return f"Created playlist '{name}' in folder '{folder}'"

    folder_ok, folder_result = asc.create_folder_path(folder)
    if not folder_ok:
        return f"Error creating folder '{folder}': {folder_result}"

    # Create the playlist
    create_result = _playlist_create(name, description)
    if "Error" in create_result:
        return create_result

    # Move it into the folder
    move_result = _playlist_move(name, folder)
    if "Error" in move_result:
        # Rollback: delete the orphaned playlist. The delete can legitimately
        # refuse -- Music.app allows duplicate names, and if one already existed
        # the rollback now sees two and will not guess which to remove. Report
        # what actually happened rather than asserting a cleanup that did not
        # occur, so the user knows an orphan is sitting there.
        removed, removal_detail = asc.delete_playlist(name)
        if removed:
            outcome = "Playlist was removed."
        else:
            outcome = f"The playlist was left in place ({removal_detail}) — remove it manually."
        return (
            f"Error: Created playlist '{name}' but failed to move to folder "
            f"'{folder}': {move_result}. {outcome}"
        )

    return f"Created playlist '{name}' in folder '{folder}'"


def _playlist_delete_folder(folder_name: str) -> str:
    """Internal: Delete a folder via AppleScript."""
    if not folder_name:
        return "Error: folder name required"
    success, result = asc.delete_folder(folder_name)
    if success:
        audit_log.log_action(
            "delete_folder",
            {"name": folder_name, "method": "applescript"},
        )
        return result
    return f"Error: {result}"


def _playlist_rename_folder(folder_name: str, new_name: str) -> str:
    """Internal: Rename a folder via AppleScript."""
    if not folder_name:
        return "Error: folder name required"
    if not new_name:
        return "Error: new_name required"
    # Use the generic rename which now falls back to folder playlists
    success, result = asc.rename_playlist(folder_name, new_name)
    if success:
        audit_log.log_action(
            "rename_folder",
            {"old_name": folder_name, "new_name": new_name, "method": "applescript"},
        )
        return result
    return f"Error: {result}"


def _playlist_add_preview(
    playlist: str,
    track: str,
    artist: str = "",
    auto_add: Optional[bool] = None,
    allow_duplicates: bool = False,
    replace: str = "",
    album: str = "",
) -> str:
    """``dry_run=True``: what would this add put in the playlist? Writes nothing.

    Deliberately scoped to RESOLUTION and DUPLICATES — the two things that go wrong
    silently. It does NOT claim to predict whether the write itself succeeds: on
    macOS the native path library-adds a catalog track over the API and only then
    attaches it, so the attach genuinely isn't knowable without performing the
    library add first. Predicting it would be a guess dressed as a preview.

    One implementation for both rails, because resolution is rail-independent —
    only the write mechanism differs.
    """
    if not playlist.strip():
        return "Error: playlist parameter required"
    if not track.strip():
        return "Error: dry_run needs `track` (album previews aren't supported yet)"

    if auto_add is None:
        auto_add = get_user_preferences().get("auto_add", False)

    resolved = _resolve_playlist(playlist.strip())
    if resolved.error:
        return resolved.error
    dest = resolved.label or resolved.api_id or playlist.strip()
    attaches_in_music_app = APPLESCRIPT_AVAILABLE and bool(resolved.applescript_name)
    heading = f"=== DRY RUN for {dest!r} — nothing was added ==="
    if replace and APPLESCRIPT_AVAILABLE:
        _, problem = _pin_tracks_to_replace(resolved.applescript_name, replace)
        if problem:
            return f"{heading}\n\nWould not start the swap. {problem}"

    # Existing contents, so "already there" is reported rather than discovered at
    # write time. Best-effort: without an api_id we simply can't diff, and saying
    # so is better than implying the playlist is empty.
    existing_ids: set[str] = set()
    existing_songs: set[tuple[str, str]] = set()
    dup_known = False
    if resolved.api_id:
        current = amp_api.get_tracks(resolved.api_id)
        dup_known = current is not None  # [] is an empty playlist, None a failed read
        for t in current or []:
            existing_ids.update(
                str(t[key]) for key in ("catalog_id", "relationship_id") if t.get(key)
            )
            if t.get("name"):
                existing_songs.add(_song_key(t["name"], t.get("artist")))

    def _dup(song_ids: set[str], name: str, found_artist: str, *, asked_artist: str) -> bool:
        if song_ids & existing_ids:
            return True
        song_key = _song_key(name, found_artist)
        if not APPLESCRIPT_AVAILABLE:
            return song_key in existing_songs
        # The macOS add skips any credit containing the artist, and any artist if none was given.
        wanted = asked_artist if resolved.applescript_name else found_artist
        return any(
            title == song_key[0] and _loose_contains(wanted, credit)
            for title, credit in existing_songs
        )

    would_add: list[dict] = []
    would_skip: list[str] = []
    problems: list[str] = []

    all_inputs = _resolve_track(track, artist)
    considered, deferred = all_inputs[:_MATCH_DEFAULT_CAP], all_inputs[_MATCH_DEFAULT_CAP:]
    for r in considered:
        if r.error:
            problems.append(f"{r.raw or r.value}: {r.error}")
            continue
        if r.input_type == InputType.CATALOG_ID:
            if not allow_duplicates and str(r.value) in existing_ids:
                would_skip.append(f"track {r.value} (already in {dest!r})")
                continue
            if attaches_in_music_app or not auto_add:
                catalog_song, problem = _look_up_catalog_song(r.value)
                if catalog_song and not catalog_song.library_id and not auto_add:
                    would_skip.append(_not_in_library_msg(catalog_song))
                    continue
                if catalog_song and attaches_in_music_app:
                    problem = _why_not_tellable_apart(catalog_song)
                if problem == _THROTTLED_REASON:
                    problems.append(_throttled_at_msg(r.value))
                    break
                if catalog_song is None or problem:
                    problems.append(problem)
                    continue
                if catalog_song.library_id:
                    if not allow_duplicates and catalog_song.library_id in existing_ids:
                        would_skip.append(f"track {r.value} (already in {dest!r})")
                        continue
                    existing_ids.add(catalog_song.library_id)
            would_add.append({"input": r.value, "id": r.value, "confidence": "id"})
            existing_ids.add(str(r.value))
            continue
        if r.input_type == InputType.LIBRARY_ID:
            if not allow_duplicates and r.value in existing_ids:
                would_skip.append(f"track {r.value} (already in {dest!r})")
                continue
            would_add.append({"input": r.value, "id": r.value, "confidence": "id"})
            existing_ids.add(r.value)
            continue
        if r.input_type not in (InputType.NAME, InputType.JSON_OBJECT):
            problems.append(f"{r.raw or r.value}: {r.input_type.value} can't be name-matched")
            continue

        if not auto_add:
            # Mirror the real add: with auto_add off it attaches only what's ALREADY
            # in your library and never pulls from the catalog. Searching the catalog
            # here would promise adds that the real run skips.
            # By title alone, as the real add does (see _playlist_add_api).
            try:
                libs = amp_api.search_library_songs(r.value, 25)
            except amp_api.SearchError as e:
                problems.append(_search_failed_msg(r.value, e))
                continue
            pick, lib_conf = _pick_resolved_song(
                libs, r.value, r.artist or artist, strict_artist=True
            )
            libs = [pick] if pick else []
            if not libs:
                if amp_api.throttled_recently(rail=amp_api.WEB):
                    problems.append(_throttled_at_msg(r.value))
                    break
                would_skip.append(
                    f"{r.value} (not in your library — set auto_add=True to add it "
                    "from the catalog)"
                )
                continue
            name = libs[0].get("name", r.value)
            cid = libs[0].get("catalog_id") or libs[0].get("id", "")
            song_ids = {str(libs[0][key]) for key in ("catalog_id", "id") if libs[0].get(key)}
            if not allow_duplicates and _dup(
                song_ids, name, libs[0].get("artist", ""), asked_artist=r.artist or artist
            ):
                would_skip.append(f"{name} - {libs[0].get('artist', '')} (already in {dest!r})")
                continue
            existing_ids.update(song_ids)
            would_add.append(
                {
                    "input": r.value,
                    "id": cid,
                    "name": name,
                    "artist": libs[0].get("artist", ""),
                    "album": "",
                    "confidence": lib_conf or "partial",
                }
            )
            continue

        song, err, fuzzy = _find_matching_catalog_song(r.value, r.artist or artist)
        if song is None:
            if err == _THROTTLED_REASON:
                problems.append(_throttled_at_msg(r.value))
                break
            problems.append(f"{r.value}: {err or 'Not found in catalog'}")
            continue
        refusal = _other_artist_refusal(song, fuzzy)
        if refusal:
            problems.append(f"{r.value}: {refusal}")
            continue
        attrs = song.get("attributes", {})
        name = attrs.get("name", "")
        cid = song.get("id", "")
        if not allow_duplicates and _dup(
            {str(cid)}, name, attrs.get("artistName", ""), asked_artist=r.artist or artist
        ):
            would_skip.append(f"{name} - {attrs.get('artistName', '')} (already in {dest!r})")
            continue
        existing_ids.add(str(cid))
        would_add.append(
            {
                "input": r.value,
                "id": cid,
                "name": name,
                "artist": attrs.get("artistName", ""),
                "album": attrs.get("albumName", ""),
                "confidence": fuzzy.match_type if fuzzy else "exact",
            }
        )

    lines = [heading]
    if replace:
        lines.append(
            f"(Swap preview: {replace!r} would be removed ONLY after the add is "
            "confirmed to have landed. Nothing is removed by this dry run.)"
        )
    if would_add:
        lines.append(f"\nWould add ({len(would_add)}):")
        for m in would_add:
            if m["confidence"] == "id":
                lines.append(f"  + track {m['id']}")
                continue
            mark = "=" if m["confidence"] == "exact" else "?"
            lines.append(
                f"  {mark} {m['input']!r} -> {m['name']} - {m['artist']} "
                f"[{m['album']}]  {m['id']}"
            )
    if would_skip:
        lines.append(f"\nWould skip ({len(would_skip)}):")
        lines.extend(f"  ~ {s}" for s in would_skip)
    if problems:
        lines.append(f"\nWould fail ({len(problems)}):")
        lines.extend(f"  x {p}" for p in problems)
    if deferred:
        lines.append(
            f"\nNot previewed ({len(deferred)}): capped at {_MATCH_DEFAULT_CAP} because this "
            "costs one request per track. Resolve large lists with "
            "catalog(action='resolve', isrcs=...) instead."
        )
    if auto_add and would_add:
        lines.append("\nauto_add=True — songs not in your library would be added to it too.")
    if allow_duplicates:
        lines.append("\nallow_duplicates=True — duplicates are NOT being filtered out.")
    if album:
        lines.append(f"\nNote: this preview ignores album={album!r}, so the versions may differ.")
    if not dup_known:
        lines.append(
            "\nNote: couldn't read the playlist's current contents, so songs already in it "
            "aren't accounted for above."
        )
    inexact = [m for m in would_add if m["confidence"] not in ("exact", "id")]
    if inexact:
        lines.append(
            f"\n!! {len(inexact)} of these didn't match the title outright — a missing "
            "apostrophe or a title without an artist can land on a different act, and one "
            "title often maps to several catalog editions:"
        )
        lines.extend(f"   {m['input']!r} -> {m['name']} - {m['artist']}" for m in inexact)
    lines.append(
        "\nThis previews matching and duplicates only; it does not predict whether the "
        "write itself succeeds. Re-run without dry_run to apply."
    )
    return "\n".join(lines)


def _playlist_add(
    playlist: str = "",
    track: str = "",
    album: str = "",
    artist: str = "",
    allow_duplicates: bool = False,
    verify: bool = True,
    auto_add: Optional[bool] = None,
    target: Optional[ResolvedPlaylist] = None,
) -> str:
    """Internal: Add to playlist. ``target`` is ``playlist`` when already resolved."""
    steps = []  # Track what we did for verbose output

    if not playlist.strip():
        return "Error: playlist parameter required"

    if not track and not album:
        return "Error: Provide track or album parameter"

    # Convert resolved inputs to internal format
    ids_list = []
    names_list = []

    # Resolve track input - handles ID, name, CSV, JSON
    if track:
        resolved_tracks = _resolve_track(track, artist)
        for r in resolved_tracks:
            if r.error:
                return f"Error parsing track input: {r.error}"
            if r.input_type in (
                InputType.CATALOG_ID,
                InputType.LIBRARY_ID,
                InputType.PERSISTENT_ID,
            ):
                ids_list.append(r.value)
            elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
                names_list.append({"name": r.value, "artist": r.artist})

    # Resolve playlist with fuzzy matching
    # Always resolve first to get fuzzy-matched name, then decide API vs AppleScript mode
    playlist_str = playlist.strip()
    resolved: ResolvedPlaylist
    if playlist_str.startswith("p.") and len(playlist_str) > 2 and playlist_str[2:].isalnum():
        # Explicit playlist ID - use API mode only (no fuzzy matching needed)
        resolved = ResolvedPlaylist(
            raw_input=playlist_str,
            api_id=playlist_str,
            applescript_name=None,  # Not available for ID-only input
        )
    else:
        # Resolve playlist with fuzzy matching
        resolved = target or _resolve_playlist(playlist_str)
        if resolved.error:
            return resolved.error

        # If we have tracks (names or IDs) and AppleScript is available, prefer AppleScript mode
        # But use the fuzzy-matched applescript_name, not the raw input!
        if APPLESCRIPT_AVAILABLE and (names_list or ids_list) and resolved.applescript_name:
            # Clear api_id to force AppleScript mode (searches library directly)
            resolved = ResolvedPlaylist(
                raw_input=resolved.raw_input,
                api_id=None,
                applescript_name=resolved.applescript_name,
                fuzzy_match=resolved.fuzzy_match,
            )

    # Resolve album input - get all tracks from album(s)
    # When track is also provided, album acts as disambiguation filter (not "add whole album")
    if album and not track:
        # Album resolution requires the catalog API — there's no AppleScript
        # equivalent for fetching an album's tracklist by name. Without a
        # token we'd leak "Developer token not found" (same class as the
        # ID-guard below). Tell the user clearly what's needed.
        if not capabilities.current().network:
            return "Error: " + capabilities.denied_message("Adding by album", "api")
        if not _can_use_library_api():
            return (
                "Error: Adding by album requires an API token (the album's "
                "tracklist is fetched from the catalog). To add tracks "
                "without a token, pass them by name. To configure an API "
                "token, run `applemusic-mcp login` (browser sign-in, no Apple "
                "Developer account) or `applemusic-mcp login --dev`."
            )
        resolved_albums = _resolve_album(album, artist)
        for r in resolved_albums:
            if r.error:
                steps.append(f"Album error: {r.error}")
                continue

            album_tracks = []
            try:
                headers = get_headers()
                if r.input_type == InputType.CATALOG_ID:
                    # Direct album ID - fetch tracks
                    response = requests.get(
                        f"{BASE_URL}/catalog/{get_storefront()}/albums/{r.value}/tracks",
                        headers=headers,
                        params={"limit": 100},
                        timeout=REQUEST_TIMEOUT,
                    )
                    if response.status_code == 200:
                        album_tracks = response.json().get("data", [])
                        steps.append(f"Album {r.value}: found {len(album_tracks)} tracks")
                    else:
                        steps.append(f"Album {r.value}: API error {response.status_code}")
                elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
                    # Search for album by name
                    query = f"{r.value} {r.artist}" if r.artist else r.value
                    response = requests.get(
                        f"{BASE_URL}/catalog/{get_storefront()}/search",
                        headers=headers,
                        params={"term": query, "types": "albums", "limit": 5},
                        timeout=REQUEST_TIMEOUT,
                    )
                    if response.status_code == 200:
                        albums = (
                            response.json().get("results", {}).get("albums", {}).get("data", [])
                        )
                        # Find best match
                        found_album = None
                        for alb in albums:
                            attrs = alb.get("attributes", {})
                            if _loose_contains(r.value, attrs.get("name", "")):
                                if r.artist:
                                    if _loose_contains(r.artist, attrs.get("artistName", "")):
                                        found_album = alb
                                        break
                                else:
                                    found_album = alb
                                    break
                        if not found_album and albums:
                            found_album = albums[0]

                        if found_album:
                            album_id = found_album.get("id")
                            album_name = found_album.get("attributes", {}).get("name", r.value)
                            # Fetch tracks
                            track_response = requests.get(
                                f"{BASE_URL}/catalog/{get_storefront()}/albums/{album_id}/tracks",
                                headers=headers,
                                params={"limit": 100},
                                timeout=REQUEST_TIMEOUT,
                            )
                            if track_response.status_code == 200:
                                album_tracks = track_response.json().get("data", [])
                                steps.append(
                                    f"Album '{album_name}': found {len(album_tracks)} tracks"
                                )
                        else:
                            steps.append(f"Album '{r.value}': not found in catalog")
                    else:
                        steps.append(f"Album '{r.value}': API error {response.status_code}")

                # Add album tracks to ids_list
                for t in album_tracks:
                    catalog_id = t.get("id")
                    if catalog_id:
                        ids_list.append(catalog_id)

            except Exception as e:
                steps.append(f"Album '{r.value}': {_api_error(e)}")
    elif album and track:
        # Album is used as disambiguation filter — pass album name through to names_list
        for item in names_list:
            item["album"] = album

    # Apply auto_add preference once
    if auto_add is None:
        auto_add = get_user_preferences()["auto_add"]

    # === AppleScript mode (playlist by name, only if no API ID) ===
    if resolved.applescript_name and not resolved.api_id:
        if not APPLESCRIPT_AVAILABLE:
            return (
                "Error: couldn't find that playlist over the Apple Music API "
                "(on Windows/Linux playlists are resolved via the API, not Music.app). "
                "Check the exact name with playlist(action='list', filter='...'), or pass "
                "its id (p.XXX). Note: adding a whole ALBUM to a playlist isn't supported "
                "off macOS — add by track instead."
            )

        added = []
        added_to_library = []
        errors = []

        # Process names first (from track names or JSON objects)
        for track_obj in names_list:
            name = track_obj["name"]
            track_artist = track_obj["artist"]
            track_album = track_obj.get("album")

            # Check for duplicates
            if not allow_duplicates:
                success, exists = asc.track_exists_in_playlist(
                    resolved.applescript_name, name, track_artist or None
                )
                if not success:
                    errors.append(_unchecked_msg(name, exists))
                    continue
                if exists:
                    steps.append(f"Skipped duplicate: {name}")
                    continue

            # Add track — smart wrapper retries split forms for open-ended input
            success, result, split_match = _smart_as_add_track_to_playlist(
                resolved.applescript_name, name, track_artist or None, track_album or None
            )
            # Verify the add actually persisted. AppleScript `duplicate` can
            # return success while iCloud Library silently rolls back the
            # local edit on user-created (non-API) playlists. Without this
            # check the user gets a false-positive "Added 1 track(s)" while
            # the playlist is unchanged. _smart_as_add_track_to_playlist's
            # split-recovery path already verifies; the primary attempt does
            # not (deliberate latency choice — see test_first_attempt_success_does_not_verify).
            if success and split_match is None and verify:
                v_name, v_artist = name, track_artist or ""
                if not _verify_track_in_playlist(resolved.applescript_name, v_name, v_artist):
                    time.sleep(_VERIFY_DELAY_S)
                    success, result, split_match = _smart_as_add_track_to_playlist(
                        resolved.applescript_name,
                        name,
                        track_artist or None,
                        track_album or None,
                    )
                    if success and not _verify_track_in_playlist(
                        resolved.applescript_name, v_name, v_artist
                    ):
                        success = False
                        result = (
                            f"AppleScript reported success but the track did not "
                            f"persist in '{resolved.label}' after retry. "
                            f"Music.app silently reverted the edit server-side (an Apple "
                            f"bug — a manual right-click add fails the same way). Quit and "
                            f"reopen Music.app, then retry; re-adding without relaunching "
                            f"won't stick."
                        )
            if success:
                if split_match:
                    s_name, s_artist = split_match
                    steps.append(f"Resolved '{name}' → '{s_name}' by '{s_artist}'")
                    added.append(f"{s_name} - {s_artist} (via Music.app)")
                else:
                    base = f"{name} - {track_artist}" if track_artist else name
                    added.append(f"{base} (via Music.app)")
            elif "Track not found" in result and auto_add:
                # Out-of-library auto-search: prefer API, fall back to UI automation
                search_success, search_result, search_steps = _unified_auto_search_to_playlist(
                    name, track_artist or "", resolved.applescript_name
                )
                if search_steps:
                    steps.extend(search_steps)
                if search_success:
                    added.append(search_result)
                elif search_result == _THROTTLED_REASON:
                    errors.append(_throttled_at_msg(name))
                    ids_list = []
                    break
                else:
                    errors.append(f"{name}: {search_result}")
            elif "Track not found" in result:
                # Library miss without auto_add — common new-user surprise.
                # Hint at the right next step rather than just stopping at
                # "not found" with no path forward.
                errors.append(
                    f"{name}: not in your library. Set auto_add=True to "
                    "find it via the Apple Music catalog (uses API if a "
                    "token is configured, UI automation on macOS otherwise)."
                )
            else:
                errors.append(_attach_error(name, result))

        # Process IDs (catalog or library IDs)
        # NOTE: track IDs require the API to resolve catalog/library metadata
        # before handing off to AppleScript. Without the API sign-in, fail
        # with a specific message rather than letting the
        # FileNotFoundError leak — same defensive class as _playlist_create
        # et al, just with a different fix shape (we can't avoid the API
        # entirely here, but we can tell the user exactly why their input
        # type isn't workable on this configuration).
        if ids_list and not capabilities.current().network:
            errors.append(capabilities.denied_message("Adding by track ID", "api"))
            ids_list = []  # Skip the ID loop below
        elif ids_list and not _can_use_library_api():
            errors.append(
                "Track IDs require an API token on macOS (resolving the ID's "
                "catalog metadata uses the REST API). To add by ID without a "
                "token, pass the track by name instead. To configure an API "
                "token, run `applemusic-mcp login` (browser sign-in, no Apple "
                "Developer account) or `applemusic-mcp login --dev`."
            )
            ids_list = []

        if ids_list:
            # Look up every song and add the missing ones to the library first, so one
            # wait for Apple's sync covers them all, then attach in the order asked.
            to_attach: list[_CatalogSong] = []
            for track_id in ids_list:
                song, problem = _look_up_song(track_id)
                if song and not song.library_id and not auto_add:
                    problem = _not_in_library_msg(song)
                elif song:
                    problem = _why_not_tellable_apart(song)
                if problem == _THROTTLED_REASON:
                    errors.append(_throttled_at_msg(track_id))
                    break
                if song is None or problem:
                    errors.append(problem)
                    continue
                name = song.edition.name

                if not allow_duplicates:
                    already_there, problem = _find_copies(song.edition, resolved.applescript_name)
                    if problem:
                        errors.append(_unchecked_msg(name, problem))
                        continue
                    asked_twice = any(song.is_same_song(other) for other in to_attach)
                    if already_there or asked_twice:
                        steps.append(f"Skipped duplicate: {name}")
                        continue

                if any(
                    song.edition.looks_like(other.edition) or other.edition.looks_like(song.edition)
                    for other in to_attach
                    if not song.is_same_song(other)
                ):
                    errors.append(_lookalike_msg(song.edition))
                    continue

                if not song.library_id:
                    success, msg = _add_catalog_song_to_library(song)
                    if msg == _THROTTLED_REASON:
                        errors.append(_throttled_at_msg(track_id))
                        break
                    if not success:
                        errors.append(f"{song.label}: library add not confirmed: {msg}")
                        continue
                    added_to_library.append(song.label)
                to_attach.append(song)

            sync_start = time.monotonic()
            for song in to_attach:
                edition = song.edition
                name = edition.name
                if not song.library_id:
                    _wait_for_local_sync(lambda: bool(_find_copies(edition)[0]), sync_start, steps)

                copy_id, problem = _find_song_in_music_app(song)
                if problem:
                    errors.append(problem)
                    continue
                if not copy_id:
                    errors.append(_not_in_music_app_msg(edition))
                    continue
                before, problem = _find_copies(edition, resolved.applescript_name)
                if problem:
                    errors.append(_attach_error(name, problem))
                    continue

                def is_added() -> bool:
                    copies, _ = _find_copies(edition, resolved.applescript_name)
                    return copies.count(copy_id) > before.count(copy_id)

                # Add via AppleScript, then verify the track actually landed
                # in the playlist. The AppleScript `duplicate` operation can
                # silently no-op when the catalog→library sync hasn't fully
                # propagated, leaving us with a false-positive success.
                success, result = asc.add_track_to_playlist(
                    resolved.applescript_name, name, track_id=copy_id
                )
                if not success:
                    errors.append(_attach_error(name, result))
                elif not verify or _stays_in_playlist(is_added):
                    added.append(f"{song.label} (via Music.app)")
                else:
                    # AppleScript reported success but verify says the track
                    # isn't in the playlist. Retry once to absorb iCloud
                    # library sync lag, then surface the failure clearly.
                    time.sleep(_VERIFY_DELAY_S)
                    copies, problem = _find_copies(edition, resolved.applescript_name)
                    if copies.count(copy_id) > before.count(copy_id):
                        added.append(f"{song.label} (via Music.app)")
                        continue
                    if problem:  # it may be there already, so adding again could repeat it
                        errors.append(
                            f"{name}: couldn't confirm it's in the playlist ({problem}). Check "
                            "the playlist before adding it again."
                        )
                        continue
                    success2, result2 = asc.add_track_to_playlist(
                        resolved.applescript_name, name, track_id=copy_id
                    )
                    if success2 and _stays_in_playlist(is_added):
                        added.append(f"{song.label} (via Music.app)")
                    else:
                        errors.append(
                            f"{name}: AppleScript reported success but the track did not "
                            f"persist after retry — Music.app silently reverted the edit "
                            f"server-side (an Apple bug; a manual add fails the same way). "
                            f"Quit and reopen Music.app, then retry. "
                            f"Detail: {result2 if not success2 else 'verify failed'}"
                        )

        # Log successful adds
        if added:
            audit_log.log_action(
                "add_to_playlist",
                {"playlist": resolved.label, "tracks": added, "method": "applescript"},
                undo_info={"playlist_name": resolved.applescript_name, "tracks": added},
            )

        # Build result
        footer = _format_fuzzy_match(resolved.fuzzy_match)
        if added_to_library:
            footer = (
                "\n\nAdded to your library (Apple accepted the request):\n"
                + "\n".join(f"  + {t}" for t in added_to_library)
                + footer
            )
        if added and not errors:
            return (
                f"Added {len(added)} track(s) to '{resolved.label}':\n"
                + "\n".join(f"  + {t}" for t in added)
                + footer
            )
        elif added and errors:
            msg = f"Added {len(added)} track(s), {len(errors)} failed:\n"
            msg += "\n".join(f"  + {t}" for t in added)
            msg += "\nErrors:\n" + "\n".join(f"  - {e}" for e in errors)
            if steps:
                msg += "\n\n" + "\n".join(steps)
            return msg + footer
        elif errors:
            msg = "Errors:\n" + "\n".join(f"  - {e}" for e in errors)
            if not auto_add:
                msg += (
                    "\n\n💡 Tip: Enable auto_add to automatically find and add tracks from catalog"
                )
            return msg + footer
        else:
            if steps:
                return "\n".join(steps) + footer
            return "No tracks added" + footer

    # === API mode (playlist by ID) ===
    track_info = {}  # Library ID -> "Title - Artist"
    try:
        headers = get_headers()
        named_ids = set()  # found by name, so the duplicate check compares names too
        for track_obj in names_list:
            name = track_obj["name"]
            track_album = track_obj.get("album", "")
            try:
                library_id, catalog_id, display = _find_track_id(
                    name, track_obj["artist"], track_album
                )
            except amp_api.SearchError as e:
                steps.append(_search_failed_msg(name, e))
                continue
            if library_id:
                ids_list.append(library_id)
                named_ids.add(library_id)
                track_info[library_id] = display
                steps.append(f"Found in library: {display}")
            elif catalog_id:
                ids_list.append(catalog_id)
                named_ids.add(catalog_id)
                steps.append(f"Found in catalog: {display}")
            elif display:
                steps.append(f"{name}: {display}")
            elif amp_api.throttled_recently(rail=amp_api.API):
                steps.append(
                    f"  Warning: Stopped looking up names at {name}: it and any names after it "
                    f"were not added to the playlist. {_THROTTLED_REASON}"
                )
                break
            else:
                wanted = f"'{name}' on '{track_album}'" if track_album else f"'{name}'"
                steps.append(f"Could not find {wanted} in library or catalog")

        if not ids_list:
            # Check if UI fallback handled all tracks successfully
            ui_successes = [s for s in steps if s.startswith("[UI]")]
            if ui_successes:
                return "\n".join(
                    steps
                )  # pragma: no cover  # unreachable: [UI] steps only come from AppleScript auto_add; never present in this API-mode branch
            return "Error: No tracks to add\n" + "\n".join(steps)

        # Read the playlist before writing anything: with its contents unknown, adding
        # could stack a duplicate (#96).
        existing = []
        if not allow_duplicates:
            success, existing = _get_playlist_track_names(resolved.api_id)
            if not success:
                msg = f"{existing}\nCouldn't read the playlist's songs, so nothing was added."
                if existing != _SESSION_THROTTLED_MSG:
                    msg += " To add without checking for duplicates, pass allow_duplicates=True."
                return "\n".join([msg, *steps])

        library_ids = []

        # Process each ID - add to library if catalog ID
        for track_id in ids_list:
            if not _is_catalog_id(track_id):
                # Already a library ID
                library_ids.append(track_id)
                continue

            song, problem = _look_up_catalog_song(track_id)
            if song is None:
                if problem == _THROTTLED_REASON:
                    steps.append(f"  Warning: {_throttled_at_msg(track_id)}")
                    break
                steps.append(f"  Warning: {problem}")
                continue
            library_id = song.library_id
            if not library_id:
                if not auto_add:
                    steps.append(f"Skipped {_not_in_library_msg(song)}")
                    continue
                success, msg = _add_catalog_song_to_library(song)
                if msg == _THROTTLED_REASON:
                    steps.append(f"  Warning: {_throttled_at_msg(track_id)}")
                    break
                if not success:
                    steps.append(f"  Warning: {song.label}: library add not confirmed: {msg}")
                    continue
                steps.append(f"Added to your library (Apple accepted the request): {song.label}")

                # Poll library until track appears (up to 1s). Either answer will do:
                # whichever of the two catches up with the add first.
                for attempt in range(5):
                    if attempt > 0:
                        time.sleep(0.2)
                    synced, problem = _look_up_catalog_song(song.catalog_id)
                    library_id = synced.library_id if synced else ""
                    if not library_id and problem != _THROTTLED_REASON:
                        library_song, _, problem = _find_library_song(
                            song.edition, lambda row: _catalog_id_of(row) == track_id
                        )
                        library_id = library_song.get("id", "")
                    if library_id or problem == _THROTTLED_REASON:
                        break
                if problem == _THROTTLED_REASON:
                    steps.append(f"  Warning: {_throttled_at_msg(track_id)}")
                    break
                if not library_id:
                    reason = problem or f"could not find '{song.label}' in library after adding"
                    steps.append(f"  Warning: {reason}")
                    continue

            library_ids.append(library_id)
            if track_id in named_ids:
                named_ids.add(library_id)
            track_info[library_id] = song.label
            steps.append(f"Found in library: {song.label} (ID: {library_id})")

        if not library_ids:
            return "Error: No valid library IDs to add\n" + "\n".join(steps)

        if not allow_duplicates:
            unique_ids = []
            for lib_id in library_ids:
                if lib_id in unique_ids:
                    steps.append(f"Skipped duplicate: {track_info.get(lib_id, lib_id)}")
                    continue
                unique_ids.append(lib_id)
            library_ids = unique_ids

        # Check for duplicates
        if existing:
            filtered_ids = []
            for lib_id in library_ids:
                # Get track name for this library ID
                data, reason = [], "no details from Apple"
                try:
                    response = requests.get(
                        f"{BASE_URL}/me/library/songs/{lib_id}",
                        headers=headers,
                        timeout=REQUEST_TIMEOUT,
                    )
                    response.raise_for_status()
                    data = response.json().get("data", [])
                except requests.exceptions.RequestException as e:
                    reason = _api_error(e)
                if reason == _SESSION_THROTTLED_MSG:
                    steps.append(f"  Warning: {_throttled_at_msg(track_info.get(lib_id, lib_id))}")
                    break
                if not data:
                    steps.append(
                        f"Not added: {track_info.get(lib_id, lib_id)}. Couldn't check it for "
                        f"duplicates ({reason}). To add it anyway, pass allow_duplicates=True."
                    )
                    continue
                attrs = data[0].get("attributes", {})
                name = attrs.get("name", "")
                artist_name = attrs.get("artistName", "")
                catalog_id = _catalog_id_of(data[0])
                if lib_id in named_ids:
                    duplicate = bool(_find_track_in_list(existing, name, artist_name))
                else:
                    duplicate = any(
                        t["id"] == lib_id or (catalog_id and t["catalog_id"] == catalog_id)
                        for t in existing
                    )
                if duplicate:
                    steps.append(f"Skipped duplicate: {name} - {artist_name}")
                    continue
                filtered_ids.append(lib_id)
            library_ids = filtered_ids

        if not library_ids:
            steps.append("No new tracks to add to the playlist")
            return "\n".join(steps)

        # Add to playlist
        track_data = [{"id": lid, "type": "library-songs"} for lid in library_ids]
        body = {"data": track_data}

        response = requests.post(
            f"{BASE_URL}/me/library/playlists/{resolved.api_id}/tracks",
            headers=headers,
            json=body,
            timeout=REQUEST_TIMEOUT,
        )

        if response.status_code == 403:
            return (
                "Error: Cannot edit this playlist (not API-created). Use playlist_name on macOS.\n"
                + "\n".join(steps)
            )
        elif response.status_code == 500:
            return (
                "Error: Cannot edit this playlist (not API-created). Use playlist_name on macOS.\n"
                + "\n".join(steps)
            )
        response.raise_for_status()

        # Apple's reads lag its writes, so a song has to stay missing to count as dropped.
        for attempt in range(_VERIFY_ATTEMPTS):
            if attempt > 0:
                time.sleep(_VERIFY_DELAY_S)
            success, updated = _get_playlist_track_names(resolved.api_id)
            stored = {t["id"] for t in updated} if success else set()
            if not success or stored.issuperset(library_ids):
                break
        confirmed = bool(stored)
        landed = [lid for lid in library_ids if lid in stored or not confirmed]
        dropped = [track_info.get(lid, lid) for lid in library_ids if lid not in landed]
        note = "" if confirmed else " (accepted by Apple but not confirmed yet)"
        steps.append(f"Added {len(landed)} track(s) to playlist{note}")
        if dropped:
            steps.append(_dropped_songs_msg(dropped))
        elif confirmed:
            steps.append(f"Verified: playlist now has {len(updated)} tracks")

        if landed:
            added_tracks = [f"{track_info.get(lid, lid)}{note}" for lid in landed]
            audit_log.log_action(
                "add_to_playlist",
                {"playlist": resolved.api_id, "tracks": added_tracks, "method": "api"},
                undo_info={"playlist_id": resolved.api_id, "library_ids": landed},
            )
        return "\n".join(steps)

    except requests.exceptions.RequestException as e:
        return f"{_api_error(e)}\n" + "\n".join(steps)
    except (FileNotFoundError, ValueError) as e:
        return f"Error: {str(e)}\n" + "\n".join(steps)


_SORT_HOW = (
    "How: Apple has no way to reorder a playlist, so the songs were copied in order to "
    "a backup playlist, the original was emptied and refilled from it, checked, and the "
    "backup deleted. Each song's date added to this playlist is now today, and the "
    "change syncs to your devices and to anyone the playlist is shared with."
)

_SORT_EXACT = (
    "Error: in_place rewrites the playlist, so it needs the exact name or the "
    "playlist's ID. '{query}' only loosely matched '{name}'."
)


def _sort_plan(rows: list[dict], label: str, sort_by: str, dry_run: bool):
    """(order, message): message is set when there's nothing to write."""
    if not rows:
        return None, f"'{label}' is empty — nothing to sort."
    idx = playlist_sort.order(rows, sort_by)
    if idx == list(range(len(rows))):
        return None, f"'{label}' is already sorted by {sort_by}; nothing changed."
    if dry_run:
        return None, (
            f"Preview — '{label}' sorted by {sort_by} ({len(rows)} songs); nothing written:\n"
            + playlist_sort.preview(rows, idx)
        )
    return idx, None


def _sort_key_row(r: dict) -> tuple:
    return tuple(str(r.get(k, "")) for k in ("name", "artist", "album", "disc", "track", "year"))


def _sort_copy_name(label: str, sort_by: str, new_name: str, in_place: bool) -> str:
    if in_place:
        # Unique per run, so a backup kept by a failed run is never confused
        # with a later one.
        return f"{label} (backup before sort {time.strftime('%Y-%m-%d %H.%M.%S')})"
    return new_name or f"{label} (sorted by {sort_by})"


def _sort_failed(label: str, sort_by: str, copy_name: str, copy_id: str, msg: str) -> str:
    """Log a failed in-place run with the backup it kept, then return the error."""
    audit_log.log_action(
        "sort_playlist",
        {"playlist": label, "sort_by": sort_by, "in_place": True, "error": msg,
         "backup": copy_name, "backup_id": copy_id},
    )
    return msg


def _playlist_sort(
    playlist: str,
    sort_by: str = "artist",
    new_name: str = "",
    in_place: bool = False,
    dry_run: bool = False,
) -> str:
    """Sort a playlist: a sorted copy by default, or the original with in_place.

    In place never empties the original until a complete sorted backup exists,
    and keeps that backup whenever a later step fails."""
    if not playlist:
        return "Error: playlist is required for sort"
    if in_place and new_name:
        return (
            "Error: new_name names the sorted copy; in_place reorders the original and "
            "makes no copy to keep. Use one or the other."
        )
    sort_by = (sort_by or "artist").strip().lower()
    if sort_by not in playlist_sort.SORT_KEYS:
        return f"Error: sort_by must be one of {', '.join(playlist_sort.SORT_KEYS)}"
    is_api_id = playlist.startswith("p.") and playlist[2:].isalnum()
    if _write_rail("sort") == "native" and not is_api_id:
        return _playlist_sort_native(playlist, sort_by, new_name, in_place, dry_run)
    return _playlist_sort_api(playlist, sort_by, new_name, in_place, dry_run)


def _playlist_sort_native(
    playlist: str, sort_by: str, new_name: str, in_place: bool, dry_run: bool
) -> str:
    resolved = _resolve_playlist(playlist)
    if resolved.error:
        return resolved.error
    label = resolved.label or playlist
    if in_place and not resolved.persistent_id:
        if resolved.fuzzy_match:
            return _SORT_EXACT.format(query=playlist, name=label)
        ok_names, names = asc.get_playlist_names()
        if not ok_names:
            return (
                f"Error: couldn't confirm '{label}' is the only playlist with that name, "
                "so it wasn't touched. Try again, or pass the playlist's ID."
            )
        same = sum(1 for n in names if n.lower() == label.lower())
        if same > 1:
            return _same_name_error(label, same)
        if same == 0:
            return _SORT_EXACT.format(query=playlist, name=label)
    src_id = resolved.persistent_id
    if not src_id:
        ok, src_id = asc.get_playlist_persistent_id(resolved.applescript_name or playlist)
        if not ok:
            return f"Error: {_format_applescript_error(str(src_id), 'find playlist')}"
    ok, got = asc.get_playlist_sort_rows(src_id)
    if not ok:
        return f"Error: {_format_applescript_error(str(got), 'read playlist')}"
    kind, rows = got
    if in_place and kind != "user":
        what = {"smart": "a smart playlist", "subscription": "an Apple Music playlist"}.get(
            kind, "this kind of playlist"
        )
        return (
            f"Error: '{label}' is {what}, which Music.app won't let anyone reorder. "
            "Sort it as a copy instead (leave in_place off)."
        )
    idx, msg = _sort_plan(rows, label, sort_by, dry_run)
    if msg:
        return msg
    fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
    copy_name = _sort_copy_name(label, sort_by, new_name, in_place)
    ok, copy_id = asc.create_playlist(copy_name, "")
    if not ok:
        return f"Error creating playlist: {_format_applescript_error(str(copy_id), 'create playlist')}"
    ok, res = asc.copy_tracks_in_order(src_id, copy_id, [i + 1 for i in idx], len(rows))
    if not ok:
        return (
            f"Error: created '{copy_name}' (ID: {copy_id}) but copying into it failed: "
            f"{_format_applescript_error(str(res), 'copy tracks')}. '{label}' is unchanged."
        )
    copied, refused = res
    refused_note = ""
    if refused:
        shown = ", ".join(refused[:5]) + (f", +{len(refused) - 5} more" if len(refused) > 5 else "")
        refused_note = f" Music.app wouldn't copy {len(refused)}: {shown}."
    if not in_place:
        audit_log.log_action(
            "sort_playlist",
            {"playlist": label, "sort_by": sort_by, "copy": copy_name, "tracks": copied},
            undo_info={"playlist_name": copy_name, "playlist_id": copy_id},
        )
        return (
            f"Created '{copy_name}' (ID: {copy_id}): {copied} of {len(rows)} songs from "
            f"'{label}', sorted by {sort_by}. The original is unchanged.{refused_note}{fuzzy_info}"
        )

    # In place. The backup must be complete before the original is touched.
    if copied != len(rows):
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: the sorted backup '{copy_name}' (ID: {copy_id}) got {copied} of "
            f"{len(rows)} songs, so '{label}' was left unchanged rather than lose any."
            f"{refused_note} The sorted copy is kept; delete it if you don't want it."
        ))
    planned = [_sort_key_row(rows[i]) for i in idx]
    ok, got = asc.get_playlist_sort_rows(copy_id)
    if not ok or [_sort_key_row(r) for r in got[1]] != planned:
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: the sorted backup '{copy_name}' (ID: {copy_id}) doesn't hold the "
            f"planned order, so '{label}' was left unchanged. The backup is kept; delete "
            "it if you don't want it."
        ))
    keep = (
        f" The backup '{copy_name}' (ID: {copy_id}) has all {len(rows)} songs in sorted "
        "order and was kept."
    )
    # Last look before the destructive step: a song added or moved since the read
    # would be lost by the refill.
    ok, got = asc.get_playlist_sort_rows(src_id)
    if not ok or [_sort_key_row(r) for r in got[1]] != [_sort_key_row(r) for r in rows]:
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: '{label}' changed while it was being sorted, so it was left as it "
            f"is.{keep} Run the sort again."
        ))
    ok, left = asc.clear_playlist(src_id)
    if not ok or left:
        now = asc.playlist_track_count(src_id)
        state = f"{now} of its {len(rows)} songs are still in it" if now is not None else (
            "it may be partly emptied"
        )
        detail = _format_applescript_error(str(left), "empty playlist") if not ok else "songs remained"
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: couldn't empty '{label}' to refill it ({detail}); {state}.{keep}"
        ))
    ok, res = asc.copy_playlist_tracks(copy_id, src_id)
    landed = res[0] if ok else asc.playlist_track_count(src_id)
    if not ok or landed != len(rows):
        got_back = "an unknown number" if landed is None else str(landed)
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: refilling '{label}' from the backup put back {got_back} of {len(rows)} "
            f"songs.{keep} Check '{label}' before copying anything back, so nothing is "
            "doubled."
        ))
    deleted, _ = asc.delete_playlist_by_id(copy_id)
    audit_log.log_action(
        "sort_playlist",
        {"playlist": label, "sort_by": sort_by, "in_place": True, "tracks": len(rows)},
    )
    leftover = "" if deleted else (
        f" The backup '{copy_name}' (ID: {copy_id}) couldn't be deleted; remove it yourself."
    )
    return f"Sorted '{label}' in place by {sort_by} ({len(rows)} songs). {_SORT_HOW}{leftover}"


_API_ADD_BATCH = 100


def _api_add_in_order(pid: str, rows: list[dict]) -> tuple[bool, str]:
    for i in range(0, len(rows), _API_ADD_BATCH):
        batch = [(r["relationship_id"], "library-songs") for r in rows[i : i + _API_ADD_BATCH]]
        ok, msg = amp_api.add_tracks(pid, batch)
        # A just-created playlist can take a moment to accept adds; retry the first.
        for wait in (2, 4, 8) if i == 0 else ():
            if ok:
                break
            time.sleep(wait)
            ok, msg = amp_api.add_tracks(pid, batch)
        if not ok:
            return False, msg
    return True, ""


def _api_order_matches(pid: str, rows: list[dict]) -> bool:
    """True once the playlist reads back in exactly this order. Apple's reads lag
    writes, so a mismatch is re-read a few times before it counts."""
    want = [r["relationship_id"] for r in rows]
    for wait in (0, 1, 2, 4):
        if wait:
            time.sleep(wait)
        after = amp_api.get_tracks(pid)
        if after is not None and [t["relationship_id"] for t in after] == want:
            return True
    return False


def _playlist_sort_api(
    playlist: str, sort_by: str, new_name: str, in_place: bool, dry_run: bool
) -> str:
    if not _can_use_library_api():
        return (
            "Error: sorting over the web API needs the web sign-in. Run "
            "`applemusic-mcp login`, then try again."
        )
    if playlist.startswith("p.") and playlist[2:].isalnum():
        pid = playlist
    else:
        try:
            pid, fuzzy = _find_api_playlist_by_name(playlist)
        except _SameNamePlaylists as exc:
            return str(exc)
        if in_place and fuzzy:
            return _SORT_EXACT.format(query=playlist, name=fuzzy.matched_name)
        if not pid and not in_place:
            pid = amp_api.resolve_playlist_id(playlist, api_created_only=False)
    if not pid:
        return _resolve_failure_msg(f"playlist {playlist!r} not found in your library")
    info = next((p for p in amp_api.list_playlists() if p.get("id") == pid), {})
    label = info.get("name") or playlist
    if in_place and not info.get("canEdit"):
        return (
            f"Error: Apple's web API can only rewrite playlists that were created over the "
            f"API, and '{label}' wasn't (it was made in Music.app, or it's an Apple Music "
            "playlist). Sort it as a copy instead, or sort it in place on a Mac."
        )
    rows = amp_api.get_tracks(pid)
    if rows is None:
        return _unreadable_playlist_msg(label)
    idx, msg = _sort_plan(rows, label, sort_by, dry_run)
    if msg:
        return msg
    ordered = [rows[i] for i in idx]
    copy_name = _sort_copy_name(label, sort_by, new_name, in_place)
    ok, copy_id = amp_api.create_playlist(copy_name)
    if not ok:
        return f"Error creating playlist: {copy_id}"
    ok, err = _api_add_in_order(copy_id, ordered)
    if not ok or not _api_order_matches(copy_id, ordered):
        return (
            f"Error: the sorted copy '{copy_name}' ({copy_id}) didn't come out complete"
            f"{f' ({err})' if err else ''}. '{label}' is unchanged."
        )
    if not in_place:
        audit_log.log_action(
            "sort_playlist",
            {"playlist": label, "sort_by": sort_by, "copy": copy_name, "via": "api"},
        )
        return (
            f"Created '{copy_name}' ({copy_id}): {len(rows)} songs from '{label}', sorted "
            f"by {sort_by}. The original is unchanged."
        )

    keep = (
        f" The backup '{copy_name}' ({copy_id}) has all {len(rows)} songs in sorted order "
        "and was kept."
    )
    now = amp_api.get_tracks(pid)
    if now is None or [t["relationship_id"] for t in now] != [r["relationship_id"] for r in rows]:
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: '{label}' changed while it was being sorted, so it was left as it "
            f"is.{keep} Run the sort again."
        ))
    # Apple removes every copy of a song at once, so remove each id once.
    for rid in dict.fromkeys(r["relationship_id"] for r in rows):
        ok, err = amp_api.remove_track(pid, rid)
        if not ok:
            return _sort_failed(label, sort_by, copy_name, copy_id, (
                f"Error: couldn't empty '{label}' to refill it ({err}); it may be partly "
                f"emptied.{keep}"
            ))
    ok, err = _api_add_in_order(pid, ordered)
    if not ok or not _api_order_matches(pid, ordered):
        return _sort_failed(label, sort_by, copy_name, copy_id, (
            f"Error: refilling '{label}' from the backup didn't finish"
            f"{f' ({err})' if err else ''}.{keep} Check '{label}' before copying anything "
            "back, so nothing is doubled."
        ))
    deleted, _ = amp_api.delete_playlist(copy_id)
    audit_log.log_action(
        "sort_playlist", {"playlist": label, "sort_by": sort_by, "in_place": True, "via": "api"}
    )
    leftover = "" if deleted else (
        f" The backup '{copy_name}' ({copy_id}) couldn't be deleted; remove it yourself."
    )
    return f"Sorted '{label}' in place by {sort_by} ({len(rows)} songs). {_SORT_HOW}{leftover}"


def _playlist_sorted_view(
    playlist: str, sort_by: str, limit: int, offset: int, filter: str = ""
) -> str:
    """List a playlist's songs in sorted order. Read-only: nothing is written."""
    if not playlist:
        return "Error: playlist is required"
    sort_by = sort_by.strip().lower()
    if sort_by not in playlist_sort.SORT_KEYS:
        return f"Error: sort_by must be one of {', '.join(playlist_sort.SORT_KEYS)}"
    is_api_id = playlist.startswith("p.") and playlist[2:].isalnum()
    if _write_rail("sort") == "native" and not is_api_id:
        resolved = _resolve_playlist(playlist)
        if resolved.error:
            return resolved.error
        label = resolved.label or playlist
        pid = resolved.persistent_id
        if not pid:
            ok, pid = asc.get_playlist_persistent_id(resolved.applescript_name or playlist)
            if not ok:
                return f"Error: {_format_applescript_error(str(pid), 'find playlist')}"
        ok, got = asc.get_playlist_sort_rows(pid)
        if not ok:
            return f"Error: {_format_applescript_error(str(got), 'read playlist')}"
        rows = got[1]
    else:
        if not _can_use_library_api():
            return "Error: reading this playlist needs the web sign-in (`applemusic-mcp login`)."
        if is_api_id:
            pid = playlist
        else:
            try:
                pid, _ = _find_api_playlist_by_name(playlist)
            except _SameNamePlaylists as exc:
                return str(exc)
        if not pid:
            return _resolve_failure_msg(f"playlist {playlist!r} not found in your library")
        label = playlist
        rows = amp_api.get_tracks(pid)
        if rows is None:
            return _unreadable_playlist_msg(label)
    if filter:
        rows = [
            r for r in rows
            if _loose_contains(filter, r.get("name", "")) or _loose_contains(filter, r.get("artist", ""))
        ]
    if not rows:
        return f"'{label}' has no songs matching {filter!r}." if filter else f"'{label}' is empty."
    idx = playlist_sort.order(rows, sort_by)
    limit = limit if limit and limit > 0 else len(rows)
    return (
        f"'{label}' sorted by {sort_by} ({len(rows)} songs; the playlist itself is unchanged):\n"
        + playlist_sort.preview(rows, idx, limit=limit, start=max(0, offset))
    )


def _playlist_copy(source: str = "", new_name: str = "") -> str:
    """Internal: Copy playlist."""
    # Validate inputs
    if not new_name:
        return "Error: new_name is required"

    # Resolve source playlist parameter
    resolved = _resolve_playlist(source)
    if resolved.error:
        return resolved.error

    has_id = bool(resolved.api_id)
    has_name = bool(resolved.applescript_name)

    # === AppleScript mode (by name, only if we don't have API ID) ===
    # Run before any API-token fetch so the AS-only path works without a
    # developer token — that's what leaked "Developer token not found"
    # for tokenless macOS users on prior versions.
    if has_name and not has_id:
        if not APPLESCRIPT_AVAILABLE:
            return (
                "Error: couldn't find that playlist over the Apple Music API "
                "(on Windows/Linux playlists are resolved via the API, not Music.app). "
                "Check the exact name with playlist(action='list', filter='...'), or pass "
                "its id (p.XXX). Note: adding a whole ALBUM to a playlist isn't supported "
                "off macOS — add by track instead."
            )

        success, _page, total = asc.get_playlist_tracks_page(resolved.applescript_name, 0, 1)
        if not success:
            return f"Error: {_format_applescript_error(str(_page), 'read source playlist')}"
        if not total:
            return f"Error: Playlist '{resolved.label}' is empty"
        # Pin the source before the copy exists: by name, copying "Mix" to a new
        # "Mix" could find the new, empty one.
        success, source_id = asc.get_playlist_persistent_id(resolved.applescript_name)
        if not success:
            return f"Error: {_format_applescript_error(str(source_id), 'read source playlist')}"

        ok, names = asc.get_playlist_names()
        name_taken = ok and any(n.lower() == new_name.lower() for n in names)
        success, new_playlist_id = asc.create_playlist(new_name, "")
        if not success:
            return f"Error creating playlist: {_format_applescript_error(str(new_playlist_id), 'create destination playlist')}"
        same_name = (
            f". Another playlist is already named '{new_name}'; use the ID "
            f"{new_playlist_id} to pick this one."
            if name_taken
            else ""
        )

        # Copy the source's own tracks into the new playlist, found by its
        # persistent ID. Looking each track up by name took ~0.4s a track and
        # could add a different version, or add to an older playlist that
        # already had the new name.
        success, result = asc.copy_playlist_tracks(source_id, new_playlist_id)
        if not success:
            # The playlist exists now, possibly with some tracks: log it so it can
            # be found and undone.
            audit_log.log_action(
                "copy_playlist",
                {
                    "source": resolved.label,
                    "destination": new_name,
                    "error": str(result),
                    "method": "applescript",
                },
                undo_info={"playlist_name": new_name, "playlist_id": new_playlist_id},
            )
            return (
                f"Error: created '{new_name}' (ID: {new_playlist_id}) but copying into it failed: "
                f"{_format_applescript_error(str(result), 'copy tracks')}{same_name}"
            )
        added, total, refused = result
        details = {
            "source": resolved.label,
            "destination": new_name,
            "track_count": added,
            "method": "applescript",
        }
        if added < total:
            details["failed_count"] = total - added
        audit_log.log_action(
            "copy_playlist",
            details,
            undo_info={"playlist_name": new_name, "playlist_id": new_playlist_id},
        )
        fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
        if added < total:
            failed_list = ", ".join(refused[:5])
            if len(refused) > 5:
                failed_list += f", ... (+{len(refused) - 5} more)"
            # Music.app drops some tracks from a range copy without an error, so
            # the names can cover fewer tracks than are missing.
            failed_note = ""
            if refused:
                partial = len(refused) < total - added
                failed_note = f", including {failed_list}" if partial else f": {failed_list}"
            return (
                f"Created '{new_name}' (ID: {new_playlist_id}) with {added}/{total} tracks. "
                f"Music.app couldn't copy {total - added}{failed_note}{fuzzy_info}{same_name}"
            )
        return (
            f"Created '{new_name}' (ID: {new_playlist_id}) with {added} tracks "
            f"(macOS){fuzzy_info}{same_name}"
        )

    # === API mode (by ID) ===
    # Token is only required in this branch — AS-mode above doesn't need it.
    try:
        headers = get_headers()

        # Get source playlist tracks
        all_tracks = []
        offset = 0
        while True:
            response = requests.get(
                f"{BASE_URL}/me/library/playlists/{resolved.api_id}/tracks",
                headers=headers,
                params={"limit": 100, "offset": offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break  # End of pagination or empty
            response.raise_for_status()
            tracks = response.json().get("data", [])
            if not tracks:
                break
            all_tracks.extend(tracks)
            if len(tracks) < 100:
                break  # Last page
            offset += 100

        name_taken = any(
            _loose_equals(p.get("name", ""), new_name) for p in amp_api.list_playlists()
        )
        # Create new playlist
        body = {"attributes": {"name": new_name}}
        response = requests.post(
            f"{BASE_URL}/me/library/playlists",
            headers=headers,
            json=body,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        new_id = response.json()["data"][0]["id"]

        # Add tracks in batches
        batch_size = 25
        for i in range(0, len(all_tracks), batch_size):
            batch = all_tracks[i : i + batch_size]
            track_data = [{"id": t["id"], "type": "library-songs"} for t in batch]
            requests.post(
                f"{BASE_URL}/me/library/playlists/{new_id}/tracks",
                headers=headers,
                json={"data": track_data},
                timeout=REQUEST_TIMEOUT,
            )

        audit_log.log_action(
            "copy_playlist",
            {
                "source": resolved.api_id,
                "destination": new_name,
                "track_count": len(all_tracks),
                "method": "api",
            },
            undo_info={"playlist_name": new_name, "playlist_id": new_id},
        )
        fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
        same_name = (
            f". Another playlist is already named '{new_name}'; use the ID {new_id} to pick this one."
            if name_taken
            else ""
        )
        return (
            f"Created '{new_name}' (ID: {new_id}) with {len(all_tracks)} tracks"
            f"{fuzzy_info}{same_name}"
        )

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _add_landed(result: str) -> bool:
    """Conservatively decide whether a playlist-add RESULT means the track is now
    really in the playlist. Used to gate a transactional swap's destructive remove:
    any doubt → False (keep the old track). The add helpers already verify against
    native AppleScript truth and emit honest failure strings; we read them strictly."""
    # A "Found in" line is never a failure, but its album can hold a marker ("Reign of Terror").
    low = "\n".join(
        line for line in result.lower().splitlines() if not line.startswith("found in ")
    )
    fail_markers = (
        "but not confirmed yet",
        "could not confirm",
        "could not find",
        "could not look up",
        "couldn't check it for duplicates",
        "couldn't confirm",
        "did not persist",
        "error",
        "library add not confirmed",
        "not found",
        "nothing added",
        "re-run",
        "relaunch",
        "revert",
        "skipped",
        "syncing",
        "were not added",
    )
    if any(m in low for m in fail_markers):
        return False
    return result.startswith("Added") or ("added" in low and "playlist" in low)


def _pin_tracks_to_replace(playlist_name: Optional[str], replace: str) -> tuple[list[str], str]:
    """Persistent IDs of the tracks ``replace`` names in a Music.app playlist, one each.
    Returns (IDs, "") or ([], reason)."""
    if not playlist_name:
        return [], "Swapping needs the playlist's name, not just its ID."
    pinned: list[str] = []
    all_wanted = _resolve_track(replace)
    if len(all_wanted) > 1 and "\n" not in replace.strip():  # one title can have a comma in it
        title = replace.strip()
        success, rows = asc.find_tracks(title, playlist_name=playlist_name)
        if not success:
            return [], f"Couldn't look for {title!r}: {rows}"
        if any(_loose_equals(r["name"], title) for r in rows):
            all_wanted = [ResolvedInput(InputType.NAME, title)]
    for wanted in all_wanted:
        if wanted.error:
            return [], wanted.error
        if wanted.input_type in (InputType.CATALOG_ID, InputType.LIBRARY_ID):
            song, problem = _look_up_song(wanted.value)
            if song is None:
                return [], problem
            problem = _why_not_tellable_apart(song)
            if problem:
                return [], problem
            found, reason = _find_copies(song.edition, playlist_name)
            problem = f"Couldn't look for {wanted.value!r}: {reason}" if reason else ""
        else:
            track_id = wanted.value if wanted.input_type == InputType.PERSISTENT_ID else None
            success, rows = asc.find_tracks(wanted.value, wanted.artist, playlist_name, track_id)
            problem = "" if success else f"Couldn't look for {wanted.value!r}: {rows}"
            if success and len(rows) > 1:
                rows = (
                    [r for r in rows if r["name"].casefold() == wanted.value.casefold()]
                    or [r for r in rows if _loose_equals(r["name"], wanted.value)]
                    or rows
                )
            found = [r["id"] for r in rows] if success else []
        if problem:
            return [], problem
        if not found:
            return [], f"{wanted.value!r} isn't in the playlist."
        if len(found) > 1 and len(set(found)) == 1:
            return [], (
                f"{wanted.value!r} is in the playlist {len(found)} times. Delete the extra copies "
                "in Music.app first."
            )
        if len(found) > 1:
            return [], (
                f"{len(found)} tracks in the playlist match {wanted.value!r}. Pass the exact "
                f"title and artist, or one of their IDs: {', '.join(found[:10])}."
            )
        pinned.extend(found)
    return list(dict.fromkeys(pinned)), ""


def _playlist_swap(
    playlist: str,
    track: str,
    album: str,
    artist: str,
    replace: str,
    allow_duplicates: bool,
    auto_add: Optional[bool],
) -> str:
    """Transactional swap: add ``track``, CONFIRM it persisted, and only THEN remove
    ``replace``. If the add can't be confirmed — e.g. Music.app's silent server-side
    revert, or an amp-api write that didn't stick — the old track is KEPT, so a swap
    never silently loses an artist (the Coltrane bug). On macOS the add helpers verify
    against native truth; off-mac we re-read the playlist over the API."""
    if not track or not replace:
        return "Error: swap needs both `track` (new) and `replace` (old to remove)"
    new_tracks = _resolve_track(track, artist)
    whole_input = ResolvedInput(InputType.NAME, track, artist)
    new_track = new_tracks[0] if len(new_tracks) == 1 else whole_input
    is_pinned = new_track.input_type == InputType.CATALOG_ID or (
        APPLESCRIPT_AVAILABLE and new_track.input_type == InputType.LIBRARY_ID
    )
    target = None
    ids_before: tuple[str, ...] = ()
    if APPLESCRIPT_AVAILABLE:
        # Resolved once: a second look-up can fail and settle on another playlist.
        target = _resolve_playlist(playlist)
        if target.error:
            return target.error
        # Before the add, since the new track can have the title being replaced.
        old_ids, problem = _pin_tracks_to_replace(target.applescript_name, replace)
        if not problem and not is_pinned:
            success, rows = asc.search_playlist(target.applescript_name, new_track.value)
            if success:
                ids_before = tuple(r["id"] for r in rows)
            else:
                problem = f"Couldn't read the playlist: {rows}"
        if problem:
            return f"⚠️ Swap not started, nothing was added or removed. {problem}"
        add_result = _playlist_add(
            playlist, track, album, artist, allow_duplicates, True, auto_add, target
        )
    elif track and not album:
        add_result = _playlist_add_api(playlist, track, artist, allow_duplicates, auto_add)
    else:
        add_result = _playlist_add(playlist, track, album, artist, allow_duplicates, True, auto_add)
    if not _add_landed(add_result):
        return (
            f"⚠️ Swap aborted — couldn't confirm '{track}' landed in '{playlist}', so "
            f"'{replace}' was NOT removed (nothing lost). Fix the add first, then retry.\n\n"
            f"{add_result}"
        )
    # STRICT confirmation before the destructive remove: require the SPECIFIC new track
    # (normalized-exact name + artist), not just a substring the add path's looser verify
    # would accept — so a reverted add can't hide behind a similarly-named track and cost
    # the old one. For one ID the add already pinned the exact edition, so trust
    # _add_landed there. Not for a list, which it accepts when only part landed.
    if not is_pinned:
        resolved = target or _resolve_playlist(playlist)
        if not _confirm_swap_track(
            new_track.value,
            new_track.artist,
            applescript_name=resolved.applescript_name,
            api_id=resolved.api_id,
            ids_before=ids_before,
        ):
            return (
                f"⚠️ Swap aborted — added '{track}' but couldn't confirm that exact track is "
                f"now in '{playlist}', so '{replace}' was NOT removed (nothing lost). "
                f"Re-check the playlist, then retry.\n\n{add_result}"
            )
    if APPLESCRIPT_AVAILABLE:
        rm = _playlist_remove(playlist, persistent_ids=old_ids, target=target)
        removed = "✗" not in rm and not rm.startswith("Error")
    else:
        rm = _playlist_remove_api(playlist, replace, "")
        removed = not (
            rm.lower().startswith("error") or "did not" in rm.lower() or "still" in rm.lower()
        )
    # Be honest if the remove didn't take — don't claim "removed" when the old track
    # may still be there (the add succeeded, so this is not data loss).
    if not removed:
        return (
            f"Added '{track}' to '{playlist}', but removing '{replace}' didn't take — it "
            f"may still be there; check and remove it manually.\n\n{add_result}\n\n{rm}"
        )
    return f"Swapped in '{playlist}': added '{track}', removed '{replace}'.\n\n{add_result}\n\n{rm}"


@_tool(
    annotations=ToolAnnotations(
        title="Playlists & folders", readOnlyHint=False, destructiveHint=True, openWorldHint=True
    )
)
def playlist(
    action: str = "list",
    name: str = "",
    playlist: str = "",
    folder: str = "",
    query: str = "",
    track: str = "",
    album: str = "",
    artist: str = "",
    source: str = "",
    new_name: str = "",
    description: str = "",
    filter: str = "",
    limit: int = _PLAYLIST_TRACKS_DEFAULT_LIMIT,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    fetch_explicit: Optional[bool] = None,
    allow_duplicates: bool = False,
    dry_run: bool = False,
    verify: bool = True,
    auto_add: Optional[bool] = None,
    replace: str = "",
    sort_by: str = "",
    in_place: bool = False,
) -> str:
    """Playlist and folder operations. Actions: list, folders (macOS — show the folder tree; folders are NOT in `list`), tracks, search, create, add, copy, sort, move, path (macOS), remove, delete, rename. (move/remove/delete/rename work on every OS — via Music.app on macOS, via the web API on Windows/Linux. Only folders/path are macOS-only.) On macOS any playlist input also takes the playlist's ID from action='list' (16 hex characters), which picks exactly that one when names repeat. To find a playlist by name, use action='list' with filter='alice' (loose name match) rather than action='search', which searches the TRACKS inside a given playlist and needs a playlist param. action='tracks' returns one page: limit (default 500; 0 = every track) caps the tracks returned, offset pages through longer playlists, and the text header shows 'start-end of total' with a note when more remain; filter (loose match on track name or artist) is applied across the whole playlist, then paged. Folders support slash-separated paths (e.g. 'Summer/Chill/Deep'). Apple Music playlists in the library, such as 'Replay 2025', work here like any playlist; for the Replay stats or to add the Replay playlists, use library(action='replay'). For action='add', `track` accepts a song NAME, a catalog song id (a numeric id like '1440857781' — pins the EXACT edition, avoiding name/album version mismatches), or a library id; set auto_add=True to find tracks not already in the user's library — this is required to add catalog songs the user doesn't own. Note: adding a not-yet-owned catalog track to a Music.app-made playlist is two-step — it's added to the library over the API, then attached locally once iCloud syncs it down (usually seconds). If the sync is slow it may return "added to your library — re-run to attach"; just re-run the same add. Rarely, if the sync stalls past ~20s, Music.app briefly flashes to the foreground as a last-resort sync nudge — expected, not a glitch. To SWAP one track for another, use action='add' with `replace`=<the old track to remove>: it adds the new track, confirms it actually persisted, and only THEN removes the old one — so if the add silently reverts (a Music.app bug), the old track is kept rather than lost. On macOS a swap needs the playlist's name or its 16-character ID, not a p. ID, and stops before adding if `replace` matches no track or several. action='sort' orders a playlist by sort_by ('artist' — then album, disc, track; 'album'; 'title'; 'year'). By default it writes a NEW sorted copy ('<name> (sorted by artist)', or new_name) and leaves the original untouched. in_place=True reorders the original itself, which is a little destructive: Apple offers no way to reorder a playlist, so it first writes the sorted copy as a backup, then empties the original and refills it from the backup in order, checks the result, and only then deletes the backup; if any step fails the backup is kept and named. Side effects of in_place: each song's 'date added' to that playlist becomes today, and the change syncs to the user's devices and to anyone the playlist is shared with. Smart and Apple Music playlists can only be sorted as a copy. dry_run=True previews the new order without writing. Tell the user which mode ran. To just SHOW a playlist sorted (nothing written, no copy), use action='tracks' with sort_by; limit/offset page it. Prefer that when the user only wants to see the order."""
    action = action.lower().strip().replace("-", "_")

    if action == "list":
        return _playlist_list(format, export, full, filter, limit, offset)
    elif action == "tracks":
        if sort_by:
            return _playlist_sorted_view(playlist or name, sort_by, limit, offset, filter)
        return _playlist_tracks(
            playlist, filter, limit, offset, format, export, full, fetch_explicit
        )
    elif action == "search":
        if not query:
            return "Error: query required for search"
        return _playlist_search(query, playlist)
    elif action == "create":
        if folder and not name:
            rail = _write_rail("create_folder")
            if rail == "web":
                return _label_write(_folder_create_api(folder), rail)
            return _label_write(_playlist_create_folder(folder), rail)
        elif folder and name:
            return _playlist_create_in_folder(name, folder, description)
        elif name:
            rail = _write_rail("create")
            if rail == "web":
                return _label_write(_playlist_create_api(name, description), rail)
            return _label_write(_playlist_create(name, description), rail)
        else:
            return "Error: name and/or folder required for create"
    elif action == "add":
        # dry_run intercepts FIRST — before the swap branch and before the rail
        # split. Ordering matters: with `replace` handled first, a caller asking to
        # preview a swap got a real add AND a real delete.
        if dry_run:
            return _playlist_add_preview(
                playlist, track, artist, auto_add, allow_duplicates, replace, album
            )
        # Transactional swap: add the new track, confirm it persisted, and only then
        # remove the old one — so a silently-reverted add never costs you the old track.
        if replace:
            return _playlist_swap(
                playlist, track, album, artist, replace, allow_duplicates, auto_add
            )
        # macOS: the native path attaches via AppleScript, which edits ANY playlist
        # — including Music.app-made ones the dev-token API can't (it library-adds
        # catalog tracks over the API first, then attaches). So prefer it on a Mac.
        # No coarse rail label here: an add can touch two rails (library vs
        # playlist) and a batch can mix per-track methods, so each sub-path
        # attributes its own method in the result instead.
        if APPLESCRIPT_AVAILABLE:
            return _playlist_add(playlist, track, album, artist, allow_duplicates, verify, auto_add)
        # Off macOS: the web rail (amp-api). It now resolves Music.app-made
        # playlists too and attempts the write; if the web token can't edit one it
        # surfaces the real error instead of a bogus "not found."
        if track and not album:
            return _playlist_add_api(playlist, track, artist, allow_duplicates, auto_add)
        return _playlist_add(playlist, track, album, artist, allow_duplicates, verify, auto_add)
    elif action == "copy":
        return _playlist_copy(source, new_name)
    elif action == "sort":
        return _playlist_sort(playlist or name, sort_by, new_name, in_place, dry_run)
    elif action == "remove":
        rail = _write_rail("remove")
        if rail == "web":
            return _label_write(_playlist_remove_api(playlist, track, artist), rail)
        if err := _macos_only("remove"):
            return err
        return _label_write(_playlist_remove(playlist, track, artist), rail)
    elif action == "delete":
        if folder:
            rail = _write_rail("delete_folder")
            if rail == "web":
                return _label_write(_folder_delete_api(folder), rail)
            if err := _macos_only("delete folder"):
                return err
            return _label_write(_playlist_delete_folder(folder), rail)
        playlist_name = name or playlist
        if not playlist_name:
            return "Error: name, playlist, or folder required for delete"
        rail = _write_rail("delete")
        if rail == "web":
            return _label_write(_playlist_delete_api(playlist_name), rail)
        if err := _macos_only("delete"):
            return err
        return _label_write(_playlist_delete(playlist_name), rail)
    elif action == "rename":
        if not new_name:
            return "Error: new_name required for rename"
        if folder:
            # Folder rename has no API implementation — AppleScript only.
            if err := _macos_only("rename folder"):
                return err
            return _label_write(_playlist_rename_folder(folder, new_name), "native")
        playlist_name = name or playlist
        if not playlist_name:
            return "Error: playlist, name, or folder required for rename"
        rail = _write_rail("rename")
        if rail == "web":
            return _label_write(_playlist_rename_api(playlist_name, new_name), rail)
        if err := _macos_only("rename"):
            return err
        return _label_write(_playlist_rename(playlist_name, new_name), rail)
    elif action == "create_folder":
        # Backward compat — redirect to create(folder=...)
        if not name:
            return "Error: name required for create_folder"
        rail = _write_rail("create_folder")
        if rail == "web":
            return _label_write(_folder_create_api(name), rail)
        if err := _macos_only("create_folder"):
            return err
        return _label_write(_playlist_create_folder(name), rail)
    elif action == "move":
        if not playlist:
            return "Error: playlist required for move"
        folder_target = folder or name
        rail = _write_rail("move")
        if rail == "web":
            # The API moves a playlist into a folder OR back to the top level
            # directly (the AppleScript path can't move out of folders at all).
            return _label_write(_playlist_move_api(playlist, folder_target or "root"), rail)
        if err := _macos_only("move"):
            return err
        if asc.is_subscription_playlist(playlist):
            # Picked by ID: the API move finds it by its exact name.
            playlist = asc.playlist_name_by_id(playlist) or playlist
            # Music.app scripting can't move Apple Music playlists such as
            # Replay (subscription playlists), and recreating one would lose
            # it; the web API moves them. Exact name only, so a partial name
            # never moves one of these by accident.
            if not (capabilities.current().network and _can_use_library_api()):
                return (
                    f"Error: '{playlist}' is an Apple Music playlist, which Music.app can't "
                    "move. Sign in with `applemusic-mcp login` (level api or higher) and it "
                    "moves through the API."
                )
            if "/" in (folder_target or ""):
                return (
                    f"Error: '{playlist}' is an Apple Music playlist; it can only move into "
                    f"a top-level folder, not '{folder_target}'."
                )
            target = folder_target or "root"
            return _label_write(_playlist_move_api(playlist, target, apple_music=True), "web")
        if not folder_target:
            if allow_duplicates:
                # User explicitly confirmed — recreate at root
                return _playlist_move_to_root(playlist)
            return (
                "Music.app cannot move playlists out of folders via AppleScript. "
                "Drag the playlist out of its folder in the Music app sidebar instead.\n\n"
                "If you need to do this programmatically, call again with "
                "allow_duplicates=True — this recreates the playlist at root "
                "with the same tracks, but the playlist ID will change."
            )
        return _playlist_move(playlist, folder_target)
    elif action in ("folders", "tree"):
        # Explicit, discoverable folder view (macOS). Folders are otherwise invisible
        # to `list` (playlists only) — this is how you find folder clutter.
        return _playlist_tree()
    elif action == "path":
        target = playlist or folder
        if target:
            return _playlist_path(target)
        else:
            return _playlist_tree()
    else:
        return f"Unknown action: {action}. Use: list, folders (macOS), tracks, search, create, add, copy, move, path (macOS), remove, delete, rename"


# ============ LIBRARY MANAGEMENT ============


@_tool(
    annotations=ToolAnnotations(
        title="Library", readOnlyHint=False, destructiveHint=True, openWorldHint=True
    )
)
def library(
    action: str = "search",
    query: str = "",
    types: str = "songs",
    item_type: str = "songs",
    track: str = "",
    album: str = "",
    artist: str = "",
    limit: int = 25,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    fetch_explicit: Optional[bool] = None,
    clean_only: Optional[bool] = None,
    # rate params
    rate_action: str = "",
    stars: int = 0,
    year: str = "",
    replay_action: str = "",
) -> str:
    """Your library. Actions: search, add, recently_played, recently_added, replay, browse, favorites (macOS), rate, remove, snapshot (macOS). action='replay' is Apple Music Replay, the user's yearly listening recap (not playback): ranked top songs, albums or artists with play counts. year='' is the latest year, year='2018' a past year, year='all-time' everything, year='list' the years available; types='songs' (default), 'albums', 'artists' or 'all'; limit/offset page each list (limit=0 for all). Signed in, it reads Apple directly and each year includes its Replay playlist's id; without the sign-in or at the music level it reads the "Replay YYYY" and "Replay All Time" playlists the user added to Music.app (top songs only, no play counts). replay_action='add' instead adds the Replay playlists to the library (year='' every one, or one year/'all-time'), skipping ones already there; it needs the sign-in. The Replay playlists then work like any playlist in the playlist tool. action='search' searches the user's local library only — for catalog (Apple Music's full library) use catalog(action='search'). For search, types can be 'songs' (default), 'artists', 'albums', 'all', or 'genre' — types='genre' lists the user's own tracks whose genre matches query (e.g. query='Rock'); genre filtering is macOS-only (local Music app). Search returns one page: limit (default 25) caps results and offset pages through larger result sets — the text header shows 'start-end of total' so you know when more remain. action='favorites' lists songs marked Favorite (loved) in Music.app. action='add' adds catalog tracks/albums to your library over the API (developer token — generated or harvested — plus a media-user-token from `signin`); there is no UI-automation fallback. In api mode, search/browse read via the API and love/dislike rate via the API; star ratings (rate get/set) need native mode (local Music.app). With track empty and artist set, action='rate' acts on the ARTIST (Favorite, the red star in Music's All Artists): rate_action 'love' favorites, 'clear' removes, 'get' says which; artist is a name or catalog artist ID; needs the sign-in (`applemusic-mcp login`)."""
    action = action.lower().strip().replace("-", "_")

    if action == "search":
        if not query:
            return "Error: query is required for search action"
        return _library_search(
            query, types, limit, offset, format, export, full, fetch_explicit, clean_only
        )
    elif action == "add":
        return _library_add(track, album, artist)
    elif action == "recently_played":
        return _library_recently_played(limit, format, export, full)
    elif action == "replay":
        sub = (replay_action or "recap").strip().lower()
        if sub == "recap":
            return _library_replay_recap(year, types, limit, offset, format, export, full)
        if sub == "add":
            return _library_replay_add(year)
        return f"Error: replay_action must be recap (default) or add (got {replay_action!r})"
    elif action == "recently_added":
        return _library_recently_added(limit, format, export, full)
    elif action == "browse":
        return _library_browse(
            item_type, limit, offset, format, export, full, fetch_explicit, clean_only
        )
    elif action in ("favorites", "loved"):
        if err := _macos_only("favorites"):
            return err
        return _library_favorites(limit, offset, format, export, full, fetch_explicit, clean_only)
    elif action == "rate":
        if not rate_action:
            return "Error: rate_action required (love, dislike, clear, get, set)"
        return _library_rate(rate_action, track, artist, stars)
    elif action == "remove":
        rail = _write_rail("remove")
        if rail == "web":
            return _label_write(_library_remove_api(track, artist), rail)
        if err := _macos_only("remove"):
            return err
        return _label_write(_library_remove(track, artist), rail)
    elif action == "snapshot":
        if err := _macos_only("snapshot"):
            return err
        sub = query.strip() if query else ""
        sub_lower = sub.lower()
        if sub_lower == "new":
            return _library_snapshot_new()
        elif sub_lower == "history":
            return _library_history()
        elif sub_lower == "list":
            return _library_snapshot_list()
        elif sub_lower.startswith("delete "):
            filename = sub[7:].strip()
            return _library_snapshot_delete(filename)
        else:
            return _library_snapshot_default()
    else:
        return f"Unknown action: {action}. Use: search, add, recently_played, recently_added, replay, browse, favorites, rate, remove, snapshot"


def _library_search_by_words(query: str, headers: dict, limit: int) -> list[dict]:
    """Retry for "title artist" queries, which Apple's library search answers
    with nothing. Search the two longest words, keeping rows where every word
    appears in the title, artist or album. At most two extra requests, only
    after an empty result. (From zongwei-tang's fork.)"""
    words = [w for w in query.split() if w.strip()]
    if len(words) < 2:
        return []

    def every_word(song: dict) -> bool:
        a = song.get("attributes", {})
        text = " ".join([a.get("name", ""), a.get("artistName", ""), a.get("albumName", "")])
        return all(_loose_contains(w, text) for w in words)

    for anchor in sorted(dict.fromkeys(words), key=len, reverse=True)[:2]:
        try:
            r = requests.get(
                f"{BASE_URL}/me/library/search",
                headers=headers,
                params={"term": anchor, "types": "library-songs", "limit": 25},
                timeout=REQUEST_TIMEOUT,
            )
            if r.status_code != 200:
                continue
            rows = r.json().get("results", {}).get("library-songs", {}).get("data", [])
        except capabilities.CapabilityDenied:
            raise
        except Exception:
            continue
        hits = [song for song in rows if every_word(song)]
        if hits:
            return hits[: max(limit, 1)]
    return []


def _library_search(
    query: str,
    types: str = "songs",
    limit: int = 25,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    fetch_explicit: Optional[bool] = None,
    clean_only: Optional[bool] = None,
) -> str:
    """Search your personal Apple Music library. Returns library IDs for playlist operations."""
    # Apply user preferences
    prefs = get_user_preferences()
    if fetch_explicit is None:
        fetch_explicit = prefs["fetch_explicit"]
    if clean_only is None:
        clean_only = prefs["clean_only"]

    # Search returns one offset/limit page; "all" isn't supported because a broad
    # query can match thousands of tracks. Normalize non-positive limits so they
    # page instead of erroring out in the AppleScript range access.
    if limit <= 0:
        limit = 25

    # Try AppleScript on macOS (faster for local searches) — only when the
    # active engine is native; api mode goes straight to the HTTP API below.
    asc_error: Optional[str] = None
    if _engine() == "native" and APPLESCRIPT_AVAILABLE:
        success, results, total, as_err = asc.search_library_page(
            query, types, offset=offset, limit=limit
        )
        if success and results:
            # Enrich with explicit status if requested
            if fetch_explicit or clean_only:
                cache = get_track_cache()
                for track in results:
                    track_id = track.get("id", "")
                    if track_id:
                        cached_explicit = cache.get_explicit(track_id)
                        if cached_explicit:
                            track["explicit"] = cached_explicit
                        else:
                            track["explicit"] = "Unknown"
                    else:
                        track["explicit"] = "Unknown"

            # Deduplicate by track ID (AppleScript can return duplicates)
            results = _deduplicate_by_id(results, keep_no_id=True)

            # Filter explicit content if clean_only
            clean_note = ""
            if clean_only:
                results, clean_note = _apply_clean_filter(results, clean_only)

            out = format_output(
                results,
                format,
                export,
                full,
                f"search_{query[:20]}",
                total_count=total,
                offset=offset,
            )
            return _with_clean_note(out, clean_note, format)
        if not success:
            # Capture so the API-fallback error path can surface what really
            # broke. Without this, an AS failure followed by missing-token
            # would only show "Developer token not found" — hiding the cause.
            asc_error = as_err or "AppleScript search failed"
        else:
            # AS succeeded with zero results — the song is genuinely not in
            # the user's library. On a tokenless macOS host, cascading to
            # the API path here would raise "Developer token not found" and
            # a Claude session reading that error would (correctly) tell
            # the user to run generate-token+authorize — which is the EXACT
            # misleading-message bug v0.9.3 and v0.9.4 fought against. Only
            # cascade when signed in to the API and the level allows the
            # network (the API may see cloud-synced tracks AS hasn't seen yet).
            #
            # Genre is local-only and never cascades to the API, so a zero
            # result means zero — say so plainly. Without this, a configured
            # token would fall through to the genre-unavailable message below
            # and wrongly tell a macOS user genre search "isn't available"
            # when it ran fine and simply matched nothing.
            if types == "genre":
                return f"No tracks found in library with genre matching " f"'{query}'."
            if not (capabilities.current().network and _can_use_library_api()):
                return (
                    f"No {types} found in library. "
                    f"To search the Apple Music catalog instead, use "
                    f"catalog(action='search', query='...')."
                )
        # AppleScript failed or returned empty (and we have a token) - fall
        # through to API.

    # Genre filtering is a local-library capability. The /me/library/search API
    # has no genre filter, so a full-text fallback on the genre name would
    # false-match (e.g. "Rock" hitting a song titled "Rock Your Body"). Stop with
    # a clear message instead of silently degrading to wrong results.
    if types == "genre":
        hint = f" (AppleScript error: {asc_error})" if asc_error else ""
        return (
            "Searching the library by genre needs the local Music app on macOS; "
            f"it isn't available through the Apple Music API.{hint}"
        )

    # API fallback (or primary on non-macOS)
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/me/library/search",
            headers=headers,
            params={
                "term": query,
                "types": "library-songs",
                "limit": min(limit, 25),
                "offset": offset,
            },
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        songs = data.get("results", {}).get("library-songs", {}).get("data", [])
        if not songs and offset == 0:
            songs = _library_search_by_words(query, headers, limit)
        if not songs:
            msg = "No songs found"
            if asc_error:
                # AS failure + zero API hits is the exact case the legacy
                # error swallowed silently — surface what AS reported.
                msg += f"\n\n(AppleScript also failed: {asc_error})"
            return msg

        song_data = [extract_track_data(s, full) for s in songs]

        # Deduplicate by track ID (API can return duplicates)
        song_data = _deduplicate_by_id(song_data)

        # Filter explicit content if clean_only
        song_data, clean_note = _apply_clean_filter(song_data, clean_only)

        out = format_output(song_data, format, export, full, f"search_{query[:20]}")
        return _with_clean_note(out, clean_note, format)

    except requests.exceptions.RequestException as e:
        msg = f"API Error: {str(e)}"
        if asc_error:
            msg += f"\n\n(AppleScript also failed: {asc_error})"
        return msg
    except (FileNotFoundError, ValueError) as e:
        msg = str(e)
        if asc_error:
            msg += f"\n\n(AppleScript also failed: {asc_error})"
        return msg


def _resolve_catalog_track_itunes(name: str, artist: str = "") -> Optional[dict]:
    """Resolve a track to a catalog entry via the FREE iTunes Search API.

    ``itunes.apple.com/search`` is public — no developer token, no $99/yr
    Apple Developer account (issue #24/#28). It returns catalog metadata plus an
    ``music.apple.com`` URL, which the macOS-15 add path deep-links to. This is
    the tokenless resolver for "find a song and add it": it replaces scraping
    Music's search UI to *find* the track (the part that breaks on macOS 15.x
    where the autocomplete pop-over isn't in the accessibility tree).

    Returns ``{"name", "artist", "url"}`` of the best canonical match, or None.
    """
    term = f"{name} {artist}".strip()
    try:
        resp = requests.get(
            "https://itunes.apple.com/search",
            params={"term": term, "entity": "song", "limit": 8, "country": get_storefront()},
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            return None
        results = resp.json().get("results", [])
    except capabilities.CapabilityDenied:
        raise  # a level refusal is not "not found"
    except Exception:
        return None

    def score(r: dict) -> Optional[int]:
        rn = r.get("trackName", "")
        ra = r.get("artistName", "")
        if not _loose_contains(name, rn):  # the requested name must be present
            return None
        if artist:
            # The user named an artist — that's the STRONG signal. A different
            # artist's same-titled song is the wrong track, so reject it rather
            # than risk a silent wrong-add. (Measured: "Lemons"/"Brye" must NOT
            # resolve to "Lemons" by Hairitage just because the title is exact.)
            if not _loose_contains(artist, ra):
                return None
            s = 10  # artist match dominates title exactness
            if _loose_equals(name, rn):
                s += 3  # exact canonical title
            elif _normalize_for_match(rn).startswith(_normalize_for_match(name)):
                s += 1  # title carries a suffix (feat./remaster/version)
            return s
        # No artist given: only trust an exact title match — a bare substring
        # with an unknown artist is too weak to deep-link to confidently.
        return 2 if _loose_equals(name, rn) else None

    # Keep iTunes' relevance order as the tie-breaker (lower index = more
    # relevant), so equal-scoring variants (e.g. "(feat. X)" vs "(Demo)") pick
    # the one Apple ranks first.
    scored = [(s, i, r) for i, r in enumerate(results) if (s := score(r)) is not None]
    if not scored:
        return None
    scored.sort(key=lambda x: (-x[0], x[1]))
    best = scored[0][2]
    if not best.get("trackViewUrl"):
        return None
    return {
        "name": best.get("trackName", name),
        "artist": best.get("artistName", artist),
        "url": best["trackViewUrl"],
    }


def _verify_in_library(name: str, artist: str) -> Optional[tuple[str, str]]:
    """Poll the local library for a track matching ``name`` (+ optional
    ``artist``); return (matched_name, matched_artist) or None.

    A short retry covers the brief iCloud-sync lag after a UI library-add. Used
    as the source of truth for "is the track in the library now" — whether it
    was just added or was already there.

    The retry window must outlast the library-index lag: measured on macOS 26.5,
    a freshly UI-added track first appeared in ``library playlist 1`` at ~+3s, so
    a 3-attempt (0/1/2s) window false-negatived a real success. Six attempts
    (~5s of coverage) clears it with margin.
    """
    for attempt in range(6):
        if attempt > 0:
            time.sleep(1.0)
        # Direct object lookup (not the native search index, which lags after a
        # fresh UI add) — finds the track the instant it lands in the library.
        ok, info = asc.find_library_track(name, artist)
        if ok and "|||" in info:
            n, a = info.split("|||", 1)
            return n, a
    return None


def _library_add(
    track: str = "",
    album: str = "",
    artist: str = "",
) -> str:
    """Add tracks or albums from the Apple Music catalog to your library."""
    added = []
    errors = []

    if not track and not album:
        return "Error: Provide track or album parameter"

    # Catalog add-to-library runs over the unified API (dev token generated OR
    # harvested, plus a captured media-user-token). The fragile UI automation
    # that broke across macOS/Music.app versions (#37) has been removed — there
    # is no UI fallback. If the API path isn't available, tell the user how to
    # enable it.
    if not capabilities.current().network:
        return "Error: " + capabilities.denied_message("Adding to your library", "api")
    if not _can_use_library_api():
        if _forced_tokenless():
            return f"Error: Adding to your library is disabled: {_FORCED_TOKENLESS_MSG}"
        return (
            "Error: Adding to your library needs the API. Run "
            "`applemusic-mcp login` (browser sign-in, no Apple Developer account) "
            "or `applemusic-mcp login --dev`."
        )

    # Helper to add a song by catalog search
    def _add_track_by_search(name: str, search_artist: str) -> None:
        song, error, fuzzy_result = _find_matching_catalog_song(name, search_artist)
        if error:
            errors.append(f"{name}: {error}")
            return
        attrs = song.get("attributes", {})
        catalog_id = song.get("id")
        refusal = _other_artist_refusal(song, fuzzy_result)
        if refusal:
            errors.append(f"{name}: {refusal}")
            return
        success, msg = _add_to_library_api([catalog_id], "songs")
        if success:
            result_name = attrs.get("name", name)
            result_artist = attrs.get("artistName", "Unknown")
            added_msg = f"{result_name} by {result_artist}"
            if fuzzy_result:
                added_msg += f" (fuzzy: '{fuzzy_result.query}' → '{fuzzy_result.matched_name}')"
            added.append(added_msg)
        else:
            errors.append(f"{name}: {msg}")

    # Helper to add an album by catalog search
    def _add_album_by_search(name: str, search_artist: str) -> None:
        album, error, fuzzy_result = _find_matching_catalog_album(name, search_artist)
        if error:
            errors.append(f"Album '{name}': {error}")
            return
        attrs = album.get("attributes", {})
        catalog_id = album.get("id")
        success, msg = _add_to_library_api([catalog_id], "albums")
        if success:
            result_name = attrs.get("name", name)
            result_artist = attrs.get("artistName", "Unknown")
            added_msg = f"Album: {result_name} by {result_artist}"
            if fuzzy_result:
                added_msg += f" (fuzzy: '{fuzzy_result.query}' → '{fuzzy_result.matched_name}')"
            added.append(added_msg)
        else:
            errors.append(f"Album '{name}': {msg}")

    # Process tracks
    if track:
        resolved_tracks = _resolve_track(track, artist)
        for r in resolved_tracks:
            if r.error:
                errors.append(f"Track parse error: {r.error}")
                continue

            if r.input_type == InputType.CATALOG_ID:
                success, msg = _add_to_library_api([r.value], "songs")
                if success:
                    added.append(f"Track ID {r.value}")
                else:
                    errors.append(f"Track {r.value}: {msg}")
            elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
                _add_track_by_search(r.value, r.artist)
            else:
                # Library ID or persistent ID - already in library
                errors.append(f"Track {r.value}: Already a library ID, not a catalog ID")

    # Process albums
    if album:
        resolved_albums = _resolve_album(album, artist)
        for r in resolved_albums:
            if r.error:
                errors.append(f"Album parse error: {r.error}")
                continue

            if r.input_type == InputType.CATALOG_ID:
                # Direct catalog ID — add over the API (same as the track
                # catalog-ID path). The old tokenless-UI fallback was removed,
                # so there's no UI branch here anymore.
                success, msg = _add_to_library_api([r.value], "albums")
                if success:
                    added.append(f"Album ID {r.value}")
                else:
                    errors.append(f"Album {r.value}: {msg}")
            elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
                # Search by name
                _add_album_by_search(r.value, r.artist)
            else:
                # Library ID - already in library
                errors.append(f"Album {r.value}: Already a library ID")

    # Log successful additions
    if added:
        audit_log.log_action(
            "add_to_library",
            {"items": added, "mode": "unified"},
        )

    # Build result message
    if added and not errors:
        return f"Added {len(added)} item(s) to library:\n" + "\n".join(f"  + {a}" for a in added)
    elif added and errors:
        msg = f"Added {len(added)} item(s), {len(errors)} failed:\n"
        msg += "\n".join(f"  + {a}" for a in added)
        msg += "\nErrors:\n" + "\n".join(f"  - {e}" for e in errors)
        return msg
    elif errors:
        return "Errors:\n" + "\n".join(f"  - {e}" for e in errors)
    else:
        return "No items added"  # pragma: no cover  # unreachable: every path past the input guard appends to added or errors


def _library_recently_played(
    limit: int = 30,
    format: str = "text",
    export: str = "none",
    full: bool = False,
) -> str:
    """Get recently played tracks from your Apple Music history."""
    try:
        headers = get_headers()
        all_tracks = []
        max_limit = min(limit, 50)

        # API limits to 10 per request, paginate up to max
        for offset in range(0, max_limit, 10):
            batch_limit = min(10, max_limit - offset)
            response = requests.get(
                f"{BASE_URL}/me/recent/played/tracks",
                headers=headers,
                params={"limit": batch_limit, "offset": offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code != 200:
                break
            tracks = response.json().get("data", [])
            if not tracks:
                break
            all_tracks.extend(tracks)

        if not all_tracks:
            return "No recently played tracks"

        track_data = [extract_track_data(t, full) for t in all_tracks]
        return format_output(track_data, format, export, full, "recently_played")

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


_REPLAY_KINDS = ("songs", "albums", "artists")
_REPLAY_OFF_MSG = (
    "Apple Music Replay has nothing for this account yet. Replay needs to be on "
    "(music.apple.com/replay) and builds up as you listen."
)


def _replay_kinds(types: str) -> tuple[list[str], str | None]:
    """Parse ``types`` for the Replay recap: songs (default), albums, artists, all."""
    raw = [t.strip().lower() for t in (types or "songs").split(",") if t.strip()]
    if "all" in raw:
        return list(_REPLAY_KINDS), None
    kinds = []
    for t in raw:
        t = {"song": "songs", "album": "albums", "artist": "artists"}.get(t, t)
        if t not in _REPLAY_KINDS:
            return [], f"Error: types must be songs, albums, artists or all (got {t!r})"
        if t not in kinds:
            kinds.append(t)
    return kinds or ["songs"], None


def _replay_pick_period(periods: list[dict], year: str) -> tuple[dict | None, str | None]:
    """Resolve ``year`` ("" = latest year, "all-time", or "2018") to a period."""
    y = (year or "").strip().lower().replace("_", "-").replace(" ", "-")
    years = [p for p in periods if p["period"] == "year"]
    available = ", ".join(str(p["year"]) for p in years)
    if y in ("all-time", "alltime", "all"):
        match = next((p for p in periods if p["period"] == "all-time"), None)
        return (match, None) if match else (None, f"Error: no all-time Replay. Years: {available}")
    if not y or y == "latest":
        return (years[0], None) if years else (periods[0], None)
    match = next((p for p in years if str(p["year"]) == y), None)
    if match:
        return match, None
    return None, f"Error: no Replay for {year}. Available: all-time, {available}"


def _replay_row(kind: str, entry: dict, rank: int, label: str, full: bool) -> dict:
    """One ranked Replay entry as an output row."""
    attrs = entry.get("attributes") or {}
    rel = next(iter((entry.get("relationships") or {}).values()), {}) or {}
    item = (rel.get("data") or [{}])[0] or {}
    item_attrs = item.get("attributes") or {}
    stats = {
        "rank": rank,
        "plays": attrs.get("playCount"),
        "minutes": attrs.get("listenTimeInMinutes"),
        "replay": label,
    }
    if kind == "songs":
        if item_attrs:
            row = extract_track_data(item, full)
        else:
            # Apple sent no song details: never route a placeholder through
            # extract_track_data, which caches it under the real ID as clean.
            row = {
                "name": "Unavailable song",
                "duration": "",
                "artist": "",
                "album": "",
                "year": "",
                "genre": "",
                "explicit": "Unknown",
                "id": item.get("id", ""),
            }
    else:
        row = {
            "name": item_attrs.get("name") or f"Unavailable {kind[:-1]}",
            "artist": item_attrs.get("artistName", ""),
            "id": item.get("id", ""),
        }
        if kind == "artists":
            row.pop("artist")
    row.update({k: v for k, v in stats.items() if v is not None})
    return row


def _replay_text_line(kind: str, row: dict) -> str:
    who = f" - {row['artist']}" if row.get("artist") else ""
    stats = [f"{row['plays']} plays"] if row.get("plays") is not None else []
    if row.get("minutes") is not None:
        stats.append(f"{row['minutes']} min")
    tail = f" ({', '.join(stats)})" if stats else ""
    return f"{row['rank']}. {row['name']}{who}{tail} {row.get('id', '')}".rstrip()


_REPLAY_SIGN_IN = (
    "sign in with `applemusic-mcp login` to read every year, play counts, and top "
    "albums and artists straight from Apple"
)
_REPLAY_LOCAL_RE = re.compile(r"Replay (\d{4}|All Time)")


def _replay_from_music_app() -> bool:
    """Read Replay from the "Replay YYYY" playlists in Music.app: at the music
    level, or on a Mac with no Apple Music sign-in."""
    if not capabilities.current().network:
        return True
    return APPLESCRIPT_AVAILABLE and not _can_use_library_api()


def _library_replay_recap(
    year: str, types: str, limit: int, offset: int, format: str, export: str, full: bool
) -> str:
    """Apple Music Replay: a year's (or all-time) top songs, albums and artists."""
    if limit < 0 or offset < 0:
        return "Error: limit and offset must be 0 or greater"
    kinds, err = _replay_kinds(types)
    if err:
        return err
    if _replay_from_music_app():
        return _library_replay_recap_music_app(year, kinds, limit, offset, format, export, full)
    try:
        periods = amp_api.replay_periods()
        if not periods:
            return _REPLAY_OFF_MSG
        if (year or "").strip().lower() == "list":
            return _replay_list(periods, format)
        period, err = _replay_pick_period(periods, year)
        if err:
            return err
        summary = amp_api.replay_summary(period["id"], kinds)
        if summary is None:
            return f"Error: Apple Music has no Replay for {period['name']}"
    except amp_api.ReplayError as e:
        return _replay_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)

    label = period["name"]
    attrs = summary["attributes"]
    playlist = summary["playlist"] or {}
    sections: dict[str, list[dict]] = {}
    totals: dict[str, int] = {}
    for kind in kinds:
        entries = summary["views"].get(kind, [])
        page, total, perr = _apply_pagination(entries, limit, offset)
        if perr and len(kinds) == 1:
            return f"Error: {perr}"
        totals[kind] = total
        sections[kind] = [
            _replay_row(kind, e, rank, label, full) for rank, e in enumerate(page, start=offset + 1)
        ]

    if not any(totals.values()):
        return f"Apple Music Replay {label} has no top {' or '.join(kinds)} yet."

    facts = []
    for key, noun in (
        ("listenTimeInMinutes", "minutes"),
        ("uniqueSongCount", "songs"),
        ("uniqueArtistCount", "artists"),
    ):
        if isinstance(attrs.get(key), int):
            facts.append(f"{attrs[key]:,} {noun}")
    header = [f"Apple Music Replay {label}" + (f": {', '.join(facts)}" if facts else "")]
    if playlist.get("id"):
        name = (playlist.get("attributes") or {}).get("name") or f"Replay {label}"
        header.append(f"Playlist: {name} ({playlist['id']})")
    head = {
        "replay": label,
        "playlist_id": playlist.get("id"),
        "minutes": attrs.get("listenTimeInMinutes"),
    }
    return _replay_output(label, head, header, sections, totals, offset, format, export, full)


def _replay_ids_in_library() -> set[str] | None:
    """Catalog ids (pl.rp-...) of the Replay playlists in the library, matched by
    identity through the API, so a user playlist with the same name never
    counts and Music.app is never opened. None when the library can't be read."""
    try:
        ids = {p.get("globalId") for p in amp_api.list_playlists() if p.get("globalId")}
    except Exception:
        return None
    return ids or None  # list_playlists returns [] when the read fails


def _replay_list(periods: list[dict], format: str) -> str:
    """Every Replay period with its playlist and whether it's in the library."""
    have = _replay_ids_in_library()
    storefront = get_storefront()
    rows = []
    for p in periods:
        name = p.get("playlist_name") or f"Replay {p['name']}"
        pid = p.get("playlist_id")
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        url = f"https://music.apple.com/{storefront}/playlist/{slug}/{pid}" if pid else None
        rows.append(
            {
                "id": p["id"],
                "name": p["name"],
                "year": p["year"],
                "playlist_id": pid,
                "playlist_name": name,
                "url": url,
                "in_library": None if have is None else pid in have,
            }
        )
    if format == "json":
        return json.dumps(rows)
    if format == "csv":
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=list(rows[0]) if rows else ["id"])
        writer.writeheader()
        writer.writerows(rows)
        return buf.getvalue()
    if format == "none":
        return ""
    lines = ["Apple Music Replay:"]
    for r in rows:
        line = f"{r['name']}: {r['playlist_name']}"
        if r["url"]:
            line += f" {r['url']}"
        if r["in_library"]:
            line += " (in your library)"
        lines.append(line)
    if have is None:
        lines.append("Couldn't check which are in your library.")
    add = "library(action='replay', replay_action='add', year=...)"
    # Playing by name in Music.app needs only the Music permission; a link
    # needs UI scripting in Music.app or the web player.
    example = next((r["playlist_name"] for r in rows if r["in_library"]), None)
    if not APPLESCRIPT_AVAILABLE:
        lines.append(f"Play one with playback(action='play', url=...), or add it with {add}.")
    elif example:
        lines.append(
            f"Play one in your library with playback(action='play', playlist='{example}'). "
            f"Add others with {add}, or play a link with playback(action='play', url=...)."
        )
    else:
        lines.append(
            f"Add one with {add}, then play it by name, or play a link with "
            "playback(action='play', url=...)."
        )
    return "\n".join(lines)


def _replay_error(e: "amp_api.ReplayError") -> str:
    if e.status in (401, 403):
        return _SESSION_EXPIRED_MSG
    if e.status == 429:
        return _SESSION_THROTTLED_MSG
    return f"Error reading Apple Music Replay: {e}"


def _library_replay_add(year: str) -> str:
    """Add Replay playlists to the library, so Music.app (and playlist actions)
    see them. year='' adds every period; otherwise one, as in the recap."""
    if _replay_from_music_app():
        return (
            "Adding Replay playlists for you needs the Apple Music sign-in. In Music, open "
            "Home, scroll to Replay: Your Top Music, open each one and click Add. Or "
            f"{_REPLAY_SIGN_IN}."
        )
    try:
        periods = amp_api.replay_periods()
    except amp_api.ReplayError as e:
        return _replay_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)
    if not periods:
        return _REPLAY_OFF_MSG
    targets = periods
    if (year or "").strip():
        period, err = _replay_pick_period(periods, year)
        if err:
            return err
        targets = [period]
    targets = [p for p in targets if p.get("playlist_id")]
    if not targets:
        return "Error: Apple Music sent no Replay playlist to add."
    have = _replay_ids_in_library() or set()
    already = [p.get("playlist_name") or p["name"] for p in targets if p["playlist_id"] in have]
    new = [p for p in targets if p["playlist_id"] not in have]
    if not new:
        verb = "is" if len(already) == 1 else "are"
        return f"{', '.join(already)} {verb} already in your library."
    try:
        response = requests.post(
            f"{BASE_URL}/me/library",
            headers=get_headers(),
            params={"ids[playlists]": ",".join(p["playlist_id"] for p in new)},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.exceptions.RequestException as e:
        return f"Error adding Replay playlists: {e}"
    if response.status_code in (401, 403):
        return (
            f"Error adding Replay playlists: not authorized ({response.status_code}). "
            "Run `applemusic-mcp login` again."
        )
    if response.status_code not in (200, 201, 202, 204):
        return f"Error adding Replay playlists: Apple Music returned {response.status_code}"
    added = ", ".join(p.get("playlist_name") or p["name"] for p in new)
    out = f"Added to your library: {added}."
    if already:
        out += f" Already there: {', '.join(already)}."
    return out


def _library_replay_recap_music_app(
    year: str, kinds: list[str], limit: int, offset: int, format: str, export: str, full: bool
) -> str:
    """Replay from the "Replay YYYY" playlists the user added to Music.app.

    Apple orders a Replay playlist by plays, so its track order is the ranking.
    Music.app can't read the Home page's Replay shelf, only playlists the user
    added, and has no Replay play counts or album and artist rankings; those
    need the sign-in."""
    if not APPLESCRIPT_AVAILABLE:
        return "Error: Apple Music Replay needs Music.app (macOS) or the Apple Music sign-in."
    if "songs" not in kinds:
        return f"Error: Music.app has only the Replay songs playlists; {_REPLAY_SIGN_IN}."
    y = (year or "").strip().lower()
    all_time = y.replace("_", "-").replace(" ", "-") in ("all-time", "alltime", "all")
    ok, names = asc.get_playlist_names_starting_with("Replay ")
    if not ok:
        return f"Error: {names}"
    found = {m.group(1) for n in names if (m := _REPLAY_LOCAL_RE.fullmatch(n))}
    years = sorted((v for v in found if v.isdigit()), reverse=True)
    periods = (["All Time"] if "All Time" in found else []) + years
    if not periods:
        return (
            "No Replay playlists in your Music library. Add them in Music from Replay: Your "
            "Top Music on the Home page (or music.apple.com/replay), or "
            f"{_REPLAY_SIGN_IN} and library(action='replay', replay_action='add') adds them for you."
        )
    available = ", ".join(periods)
    if y == "list":
        if format == "json":
            return json.dumps(
                [{"name": n, "year": int(n) if n.isdigit() else None} for n in periods]
            )
        return f"Replay playlists in Music.app: {available}"
    if all_time:
        label = "All Time"
    elif not y or y == "latest":
        label = years[0] if years else "All Time"
    else:
        label = y
    if label not in periods:
        return (
            f"Error: no Replay {'All Time' if all_time else year} playlist in Music.app. "
            f"Available: {available}. Add it in Music from Replay: Your Top Music on the "
            f"Home page, or {_REPLAY_SIGN_IN} and library(action='replay', replay_action='add') adds it."
        )
    playlist = f"Replay {label}"
    ok, tracks, total = asc.get_playlist_tracks_page(playlist, offset, limit or asc.ALL_TRACKS)
    if not ok:
        return f"Error: {tracks}"
    rows = [{**t, "rank": rank, "replay": label} for rank, t in enumerate(tracks, start=offset + 1)]
    header = [f"Apple Music Replay {label}, from your {playlist} playlist in Music.app"]
    head = {"replay": label, "source": "Music.app", "playlist": playlist}
    if len(kinds) > 1:
        head["needs_sign_in"] = [k for k in kinds if k != "songs"]
    out = _replay_output(
        label, head, header, {"songs": rows}, {"songs": total}, offset, format, export, full
    )
    if len(kinds) > 1 and format not in ("json", "csv", "none"):
        out += "\n\nTop albums and artists need the Apple Music sign-in (`applemusic-mcp login`)."
    return out


def _replay_output(
    label: str,
    head: dict,
    header: list[str],
    sections: dict[str, list[dict]],
    totals: dict[str, int],
    offset: int,
    format: str,
    export: str,
    full: bool,
) -> str:
    """Render Replay recap sections as text, JSON or CSV, plus any export files."""
    extra = ("rank", "plays", "minutes", "replay")
    exported = []
    if export in ("csv", "json"):
        for kind, rows in sections.items():
            if rows:
                exported.append(
                    format_output(
                        rows,
                        "none",
                        export,
                        full,
                        f"replay_{label.replace(' ', '_').lower()}_{kind}",
                        extra_fields=extra,
                    )
                )

    if format == "json":
        payload = dict(head)
        for kind, rows in sections.items():
            payload[kind] = json.loads(
                format_output(rows, "json", "none", full, extra_fields=extra) if rows else "[]"
            )
            payload[f"{kind}_total"] = totals[kind]
        body = json.dumps(payload, indent=2)
    elif format == "csv" and len(sections) > 1:
        # Several lists: one table with a kind column, not stacked tables.
        buf = io.StringIO()
        cols = ["kind", "rank", "name", "artist", "id", "plays", "minutes", "replay"]
        writer = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for kind, rows in sections.items():
            writer.writerows({**r, "kind": kind} for r in rows)
        body = buf.getvalue().rstrip("\r\n")
    elif format == "csv":
        body = "\n".join(
            format_output(rows, "csv", "none", full, extra_fields=extra)
            for rows in sections.values()
            if rows
        )
    elif format == "none":
        body = ""
    else:
        lines = list(header)
        for kind, rows in sections.items():
            shown = (
                f"{offset + 1}-{offset + len(rows)} of {totals[kind]}"
                if rows
                else f"0 of {totals[kind]}"
            )
            lines.append(f"\nTop {kind} ({shown})")
            lines.extend(_replay_text_line(kind, r) for r in rows)
            lines.append(
                _more_items_hint(format, len(rows), offset, totals[kind], noun=kind).strip()
            )
        body = "\n".join(line for line in lines if line)
    return "\n".join(part for part in [body, *exported] if part)


# ============ CATALOG SEARCH ============


def _catalog_search(
    query: str = "",
    types: str = "songs",
    limit: int = 15,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    clean_only: Optional[bool] = None,
) -> str:
    """Internal: Search catalog."""
    # Apply user preferences
    if clean_only is None:
        prefs = get_user_preferences()
        clean_only = prefs["clean_only"]

    # Require query for non-music-videos types
    if not query and types != "music-videos":
        return "Error: query required (except for types='music-videos' which shows featured)"

    try:
        headers = get_headers()

        # Handle music-videos with empty query (get featured/charts)
        if types == "music-videos" and not query:
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/charts",
                headers=headers,
                params={"types": "music-videos", "limit": min(limit, 25)},
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
            charts = data.get("results", {}).get("music-videos", [])
            videos = charts[0].get("data", []) if charts else []
            results = {"music-videos": {"data": videos}}
        else:
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/search",
                headers=headers,
                params={"term": query, "types": types, "limit": min(limit, 25)},
                timeout=REQUEST_TIMEOUT,
            )
            response.raise_for_status()
            data = response.json()
            results = data.get("results", {})

        # Collect all data for JSON format
        all_data = {"songs": [], "albums": [], "artists": [], "playlists": [], "music-videos": []}

        clean_note = ""
        if "songs" in results:
            all_data["songs"] = [
                extract_track_data(s, full) for s in results["songs"].get("data", [])
            ]
            # Deduplicate by track ID (API can return duplicates)
            all_data["songs"] = _deduplicate_by_id(all_data["songs"])
            # Filter out explicit content if clean_only is True
            if clean_only:
                all_data["songs"], clean_note = _apply_clean_filter(all_data["songs"], clean_only)

        if "albums" in results:
            for album in results["albums"].get("data", []):
                attrs = album.get("attributes", {})
                all_data["albums"].append(
                    {
                        "id": album.get("id"),
                        "name": attrs.get("name"),
                        "artist": attrs.get("artistName"),
                        "track_count": attrs.get("trackCount", 0),
                        "year": attrs.get("releaseDate", "")[:4],
                    }
                )

        if "artists" in results:
            for artist in results["artists"].get("data", []):
                attrs = artist.get("attributes", {})
                all_data["artists"].append(
                    {
                        "id": artist.get("id"),
                        "name": attrs.get("name"),
                        "genres": attrs.get("genreNames", []),
                    }
                )

        if "playlists" in results:
            for pl in results["playlists"].get("data", []):
                attrs = pl.get("attributes", {})
                all_data["playlists"].append(
                    {
                        "id": pl.get("id"),
                        "name": attrs.get("name"),
                        "curator": attrs.get("curatorName", ""),
                    }
                )

        if "music-videos" in results:
            for video in results["music-videos"].get("data", []):
                attrs = video.get("attributes", {})
                all_data["music-videos"].append(
                    {
                        "id": video.get("id"),
                        "name": attrs.get("name", ""),
                        "artist": attrs.get("artistName", ""),
                        "duration": format_duration(attrs.get("durationInMillis", 0)),
                    }
                )

        # Handle export (songs only)
        export_msg = ""
        if export not in ("", "none") and all_data["songs"]:
            export_msg = (
                "\n"
                + format_output(
                    all_data["songs"], "text", export, full, f"catalog_{query[:20]}"
                ).split("\n")[-1]
            )

        # JSON format - return all data
        if format == "json":
            return json.dumps(all_data, indent=2) + export_msg

        # Text format
        output = []
        if clean_note:
            output.append(clean_note + "\n")
        if all_data["songs"]:
            output.append(f"=== {len(all_data['songs'])} Songs ===")
            for s in all_data["songs"]:
                explicit_marker = " [Explicit]" if s.get("explicit") == "Yes" else ""
                output.append(
                    f"{s['name']} - {s['artist']} ({s['duration']}) {s['album']} [{s['year']}]{explicit_marker} {s['id']}"
                )

        if all_data["albums"]:
            output.append(f"\n=== {len(all_data['albums'])} Albums ===")
            for a in all_data["albums"]:
                output.append(
                    f"  {a['name']} - {a['artist']} ({a['track_count']} tracks) [{a['year']}] {a['id']}"
                )

        if all_data["artists"]:
            output.append(f"\n=== {len(all_data['artists'])} Artists ===")
            for a in all_data["artists"]:
                output.append(f"  {a['name']} {a['id']}")

        if all_data["playlists"]:
            output.append(f"\n=== {len(all_data['playlists'])} Playlists ===")
            for p in all_data["playlists"]:
                output.append(f"  {p['name']} {p['id']}")

        if all_data["music-videos"]:
            output.append(f"\n=== {len(all_data['music-videos'])} Music Videos ===")
            for v in all_data["music-videos"]:
                output.append(f"  {v['name']} - {v['artist']} ({v['duration']}) {v['id']}")

        return ("\n".join(output) + export_msg) if output else "No results found"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


# ============ ISRC BATCH RESOLVE ============
#
# The import shape — "for each track, one catalog search to turn title+artist into
# a catalog id" — costs one request per track and matches fuzzily. Where the caller
# has ISRCs (Spotify/Rekordbox/Plex exports all carry them), Apple's
# ``filter[isrc]`` resolves 25 at a time and matches EXACTLY: a ~25x cut in requests
# (which is what keeps you under the rate limit, #42) and no fuzzy-match errors.

_ISRC_BATCH_SIZE = 25  # Apple caps filter[isrc] at 25 values per request
# CC (country) + 3-char registrant + 2-digit year + 5-digit designation.
_ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")


def _normalize_isrc(raw: str) -> str:
    """ISRCs are printed with separators (``US-ABC-12-34567``) but sent without."""
    return re.sub(r"[^A-Z0-9]", "", raw.strip().upper())


def _parse_isrc_list(value: str) -> tuple[list[str], list[str]]:
    """Parse a JSON array or a comma/whitespace-separated list of ISRCs.

    Returns (valid, invalid). Malformed entries are reported rather than sent —
    a batch that includes garbage still costs a request, and the caller needs to
    know which of its inputs never got asked about."""
    value = value.strip()
    if value.startswith("["):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [], [value]
        items = [str(i) for i in parsed]
    else:
        items = re.split(r"[,\s]+", value)

    valid: list[str] = []
    invalid: list[str] = []
    for item in items:
        if not item.strip():
            continue
        norm = _normalize_isrc(item)
        if not _ISRC_RE.match(norm):
            invalid.append(item.strip())
        elif norm not in valid:  # de-dup: no point paying for the same one twice
            valid.append(norm)
    return valid, invalid


def _catalog_resolve_isrc(isrcs: str, format: str = "text", full: bool = False) -> str:
    """Resolve ISRCs to catalog songs in batches of 25 — exact, not fuzzy.

    ``filter[isrc]`` is a filter, not a search: Apple returns only what it matched
    and silently omits the rest, so the misses are computed by diffing the request
    set against what came back. One ISRC can legitimately map to several catalog
    songs (regional releases, remasters); the first is returned and the match count
    travels with it, so the caller can tell an unambiguous hit from a judgement call.
    """
    if not isrcs.strip():
        return "Error: isrcs required (comma-separated or a JSON array)"

    wanted, invalid = _parse_isrc_list(isrcs)
    if not wanted:
        # Easy to land here by passing titles to the wrong action — say so, rather
        # than leaving the caller to guess what a "valid ISRC" is.
        return (
            f"Error: no valid ISRCs in input (rejected: {', '.join(invalid[:5])}). "
            "An ISRC looks like USABC1234567. If these are titles, use "
            "catalog(action='match', tracks=...) instead."
        )

    resolved: dict[str, dict] = {}
    asked: list[str] = []  # only batches that actually came back
    requests_made = 0
    throttled = False

    try:
        headers = get_headers()
        storefront = get_storefront()
        for start in range(0, len(wanted), _ISRC_BATCH_SIZE):
            batch = wanted[start : start + _ISRC_BATCH_SIZE]
            response = requests.get(
                f"{BASE_URL}/catalog/{storefront}/songs",
                headers=headers,
                params={"filter[isrc]": ",".join(batch)},
                timeout=REQUEST_TIMEOUT,
            )
            requests_made += 1
            amp_api.note_status(response.status_code, amp_api.API)
            if response.status_code == 429:
                # Stop immediately: further batches can only extend the window.
                # Whatever resolved before this point is still good, so report it
                # rather than throwing the partial work away.
                throttled = True
                break
            response.raise_for_status()
            asked.extend(batch)

            for song in response.json().get("data", []):
                # extract_track_data also populates the track cache (name/artist/ISRC
                # → catalog id), so a later lookup for the same track is free.
                data = extract_track_data(song, full)
                isrc = _normalize_isrc(song.get("attributes", {}).get("isrc", ""))
                if not isrc:
                    continue  # pragma: no cover  # Apple always echoes the filtered ISRC
                if isrc in resolved:
                    resolved[isrc]["matches"] += 1
                else:
                    resolved[isrc] = {**data, "isrc": isrc, "matches": 1}

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)

    # "Asked and not returned" is a real absence; "never asked" is unknown. Folding
    # the second into the first would recreate the exact false-negative this whole
    # change exists to kill (#42), so they stay separate.
    unmatched = [i for i in asked if i not in resolved]
    never_asked = [i for i in wanted if i not in asked]

    if format == "json":
        return json.dumps(
            {
                "resolved": resolved,
                "unmatched": unmatched,
                "never_asked": never_asked,
                "invalid": invalid,
                "requests": requests_made,
                "throttled": throttled,
            },
            indent=2,
        )

    lines = [f"=== Resolved {len(resolved)}/{len(wanted)} ISRCs in {requests_made} request(s) ==="]
    for isrc, song in resolved.items():
        ambiguous = f"  [{song['matches']} catalog matches]" if song["matches"] > 1 else ""
        lines.append(f"{isrc} -> {song['id']}  {song['name']} - {song['artist']}{ambiguous}")
    if unmatched:
        lines.append(f"\n=== Not in the {get_storefront()} catalog ({len(unmatched)}) ===")
        lines.append(", ".join(unmatched))
    if invalid:
        lines.append(f"\n=== Malformed, not sent ({len(invalid)}) ===")
        lines.append(", ".join(invalid))
    if throttled:
        lines.append(f"\n{_SESSION_THROTTLED_MSG}")
        lines.append(
            f"Stopped after {requests_made} request(s); {len(never_asked)} ISRC(s) were "
            "never asked about — their status is UNKNOWN, not 'not in the catalog'. "
            "Re-run with just those once the window clears."
        )
    return "\n".join(lines)


# ============ DRY-RUN TRACK MATCHING ============
#
# Adding by name resolves each title through the fuzzy matcher and writes
# immediately, so a 150-track import is 150 unreviewed judgement calls — and the
# wrong-edition case is common (one ISRC routinely maps to 2-4 catalog releases).
# This runs the SAME matcher and reports what it would pick, without touching the
# library, so the choice can be reviewed before it's committed.
#
# Unlike resolve_isrc this costs one request PER TRACK (Apple has no batch
# title+artist endpoint), which is exactly the shape that hits the rate limit —
# hence the cap and the nudge toward ISRCs.

_MATCH_DEFAULT_CAP = 25


def _catalog_match_tracks(
    tracks: str, artist: str = "", max_tracks: int = 0, format: str = "text"
) -> str:
    """Dry-run: what would these names resolve to? Adds nothing.

    Reports the proposed catalog song per input plus how confident the match is
    — ``exact`` (title matched outright, by the artist you named), ``partial``/``fuzzy``
    (the matcher had to work for it, so it's worth a look), ``other_artist`` (the
    title matched, but by someone else), or ``id`` (already a catalog id, no
    lookup needed). The ids come back ready to paste into ``playlist(action="add")``.
    """
    if not tracks.strip():
        return "Error: tracks required (comma-separated, newline-separated, or a JSON array)"

    inputs = _resolve_track(tracks, artist)
    # Deliberately NOT the tool's `limit` — that one means "how many search results",
    # and quietly reusing it here capped this at 15 instead of 25.
    cap = max(1, max_tracks or _MATCH_DEFAULT_CAP)
    considered, deferred = inputs[:cap], inputs[cap:]

    matched: list[dict] = []
    unmatched: list[dict] = []
    never_asked: list[str] = []
    requests_made = 0
    throttled = False

    for i, r in enumerate(considered):
        if r.error:
            unmatched.append({"input": r.raw or r.value, "reason": r.error})
            continue
        if r.input_type == InputType.CATALOG_ID:
            # Already an exact reference — spending a request to confirm it would
            # be the same wasted probe the 429 work just removed elsewhere.
            matched.append({"input": r.value, "id": r.value, "confidence": "id"})
            continue
        if r.input_type not in (InputType.NAME, InputType.JSON_OBJECT):
            unmatched.append(
                {"input": r.raw or r.value, "reason": f"{r.input_type.value} can't be name-matched"}
            )
            continue

        song, err, fuzzy = _find_matching_catalog_song(r.value, r.artist or artist)
        requests_made += 1
        if song is None:
            # A throttle surfaces here as the rate-limit reason, not "not found"
            # (#42) — stop, and mark the remainder UNKNOWN rather than absent.
            if err == _THROTTLED_REASON:
                throttled = True
                never_asked.extend(x.value or x.raw for x in considered[i:])
                break
            unmatched.append({"input": r.value, "reason": err or "Not found in catalog"})
            continue

        attrs = song.get("attributes", {})
        matched.append(
            {
                "input": r.value,
                "id": song.get("id", ""),
                "name": attrs.get("name", ""),
                "artist": attrs.get("artistName", ""),
                "album": attrs.get("albumName", ""),
                "year": (attrs.get("releaseDate", "") or "")[:4],
                "confidence": fuzzy.match_type if fuzzy else "exact",
            }
        )

    if format == "json":
        return json.dumps(
            {
                "matched": matched,
                "unmatched": unmatched,
                "never_asked": never_asked,
                "deferred": [x.value or x.raw for x in deferred],
                "requests": requests_made,
                "throttled": throttled,
                "ids": [m["id"] for m in matched],
            },
            indent=2,
        )

    total = len(considered)
    lines = [
        f"=== Matched {len(matched)}/{total} — DRY RUN, nothing was added ===",
    ]
    # Anything the matcher had to work for gets flagged; only an outright title
    # match (or an id the caller supplied) is trusted silently.
    marks = {"exact": "=", "id": "#", "partial": "~", "fuzzy": "?", "fuzzy_partial": "?"}
    for m in matched:
        mark = marks.get(m["confidence"], "?")
        if m["confidence"] == "id":
            lines.append(f"{mark} {'id':<13} {m['id']} (already a catalog id)")
            continue
        year = f", {m['year']}" if m["year"] else ""
        arrow = " -> " if m["confidence"] != "exact" else " == "
        lines.append(
            f"{mark} {m['confidence']:<13} {m['input']!r}{arrow}{m['name']} - {m['artist']} "
            f"[{m['album']}{year}]  {m['id']}"
        )
    if unmatched:
        lines.append(f"\n=== No match ({len(unmatched)}) ===")
        lines.extend(f"x {u['input']!r}: {u['reason']}" for u in unmatched)
    if never_asked:
        lines.append(f"\n=== Never asked ({len(never_asked)}) — UNKNOWN, not absent ===")
        lines.append(", ".join(never_asked))
        lines.append(_SESSION_THROTTLED_MSG)
    if deferred:
        lines.append(
            f"\n{len(deferred)} more not attempted (cap {cap}). This action costs one request "
            "PER TRACK — for a large import use catalog(action='resolve_isrc') instead "
            "(25 per request, exact), or raise `max_tracks` deliberately."
        )
    if matched:
        ids = ",".join(m["id"] for m in matched)
        lines.append(
            f"\nReviewed and happy? Add them with:\n"
            f"  playlist(action='add', playlist='<name>', track='{ids}', auto_add=True)\n"
            "auto_add=True also adds the ones you don't have to your library; with auto_add "
            "off they're skipped."
        )
    inexact = [m for m in matched if m["confidence"] not in ("exact", "id")]
    if inexact:
        lines.append(
            f"\n!! {len(inexact)} match(es) were NOT an outright title match by the artist "
            "you asked for — check these before adding. A missing apostrophe or a title "
            "without an artist can land on a different act entirely, and one title often maps to several catalog editions:"
        )
        lines.extend(f"   {m['input']!r} -> {m['name']} - {m['artist']}" for m in inexact)
    return "\n".join(lines)


def _catalog_album_tracks(
    album: str = "",
    artist: str = "",
    limit: int = 0,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
) -> str:
    """Internal: Get album tracks."""
    if not album:
        return "Error: Provide album parameter"

    # Resolve album input
    resolved = _resolve_album(album, artist)
    if not resolved:
        return "Error: Could not resolve album"  # pragma: no cover  # unreachable: _resolve_album/_resolve_input always returns a non-empty list

    r = resolved[0]  # Only use first resolved album
    if r.error:
        return f"Error: {r.error}"

    album_id = None

    if r.input_type == InputType.CATALOG_ID:
        album_id = r.value
    elif r.input_type == InputType.ALBUM_ID:
        album_id = r.value
    elif r.input_type == InputType.NAME:
        # Search for album by name
        try:
            headers = get_headers()
            search_term = f"{r.value} {r.artist}".strip() if r.artist else r.value
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/search",
                headers=headers,
                params={"term": search_term, "types": "albums", "limit": 5},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                albums = response.json().get("results", {}).get("albums", {}).get("data", [])
                for a in albums:
                    attrs = a.get("attributes", {})
                    album_name = attrs.get("name", "")
                    album_artist = attrs.get("artistName", "")
                    if _loose_contains(r.value, album_name):
                        if not r.artist or _loose_contains(r.artist, album_artist):
                            album_id = a.get("id")
                            break
        except Exception:
            pass
        if not album_id:
            return f"Album not found: {r.value}"
    else:
        return f"Unsupported input type for album lookup"

    try:
        headers = get_headers()

        # Detect if it's a library or catalog ID
        if album_id.startswith("l."):
            base_url = f"{BASE_URL}/me/library/albums/{album_id}/tracks"
        else:
            base_url = f"{BASE_URL}/catalog/{get_storefront()}/albums/{album_id}/tracks"

        # Paginate to handle box sets / compilations with 100+ tracks
        all_tracks = []
        api_offset = 0

        while True:
            response = requests.get(
                base_url,
                headers=headers,
                params={"limit": 100, "offset": api_offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            tracks = response.json().get("data", [])
            if not tracks:
                break
            all_tracks.extend(tracks)
            if len(tracks) < 100:
                break
            api_offset += 100

        if not all_tracks:
            return "No tracks found"

        # Extract track data with extras for numbered display
        track_data = [extract_track_data(t, include_extras=True) for t in all_tracks]

        # Apply pagination
        track_data, total_count, error = _apply_pagination(track_data, limit, offset)
        if error:
            return error

        return format_output(
            track_data,
            format,
            export,
            full,
            f"album_{album_id.replace('.', '_')}",
            total_count=total_count,
            offset=offset,
        )

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _catalog_album_details(
    album: str = "",
    artist: str = "",
    format: str = "text",
    export: str = "none",
    full: bool = False,
) -> str:
    """Internal: Get complete album details including metadata and tracks."""
    if not album:
        return "Error: Provide album parameter"

    # Resolve album input
    resolved = _resolve_album(album, artist)
    if not resolved:
        return "Error: Could not resolve album"  # pragma: no cover  # unreachable: _resolve_album/_resolve_input always returns a non-empty list

    r = resolved[0]  # Only use first resolved album
    if r.error:
        return f"Error: {r.error}"

    album_id = None

    if r.input_type == InputType.CATALOG_ID:
        album_id = r.value
    elif r.input_type == InputType.ALBUM_ID:
        album_id = r.value
    elif r.input_type == InputType.NAME:
        # Search for album by name using fuzzy matching
        album_match, error, fuzzy_result = _find_matching_catalog_album(r.value, r.artist)
        if error:
            return f"Album not found: {r.value}"
        album_id = album_match.get("id")
    else:
        return f"Unsupported input type for album lookup"

    try:
        headers = get_headers()

        # Fetch album metadata
        album_url = f"{BASE_URL}/catalog/{get_storefront()}/albums/{album_id}"
        album_response = requests.get(
            album_url,
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        album_response.raise_for_status()
        album_data = album_response.json().get("data", [])

        if not album_data:
            return "Album not found"

        album_obj = album_data[0]
        attrs = album_obj.get("attributes", {})

        # Build metadata output
        output_lines = [
            f"=== {attrs.get('name', 'Unknown Album')} ===",
            f"Artist: {attrs.get('artistName', 'Unknown')}",
            f"Release Date: {attrs.get('releaseDate', 'Unknown')}",
            f"Genre: {attrs.get('genreNames', ['Unknown'])[0] if attrs.get('genreNames') else 'Unknown'}",
            f"Label: {attrs.get('recordLabel', 'Unknown')}",
            f"Track Count: {attrs.get('trackCount', 0)}",
            f"Copyright: {attrs.get('copyright', 'Unknown')}",
            f"Album ID: {album_id}",
            "",
            "=== Tracks ===",
        ]

        # Fetch all tracks
        tracks_url = f"{BASE_URL}/catalog/{get_storefront()}/albums/{album_id}/tracks"
        all_tracks = []
        api_offset = 0

        while True:
            response = requests.get(
                tracks_url,
                headers=headers,
                params={"limit": 100, "offset": api_offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            tracks = response.json().get("data", [])
            if not tracks:
                break
            all_tracks.extend(tracks)
            if len(tracks) < 100:
                break
            api_offset += 100

        # Format tracks
        for i, track in enumerate(all_tracks, 1):
            track_attrs = track.get("attributes", {})
            track_name = track_attrs.get("name", "Unknown")
            duration_ms = track_attrs.get("durationInMillis", 0)
            duration = f"{duration_ms // 60000}:{(duration_ms % 60000) // 1000:02d}"
            output_lines.append(f"{i}. {track_name} ({duration})")

        return "\n".join(output_lines)

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


# ============ LIBRARY BROWSING ============


def _with_clean_note(out: str, note: str, format: str) -> str:
    """Prefix the verification note, but only where it is prose.

    `format_output` returns *pure* JSON or CSV, so prefixing there produces
    unparseable output -- and `clean_only` can come from a stored preference,
    so a user who never passes the flag would still get broken JSON. Those
    formats carry the same information in each row's `explicit` field.
    """
    if not note or format not in ("text", ""):
        return out
    return f"{note}\n\n{out}"


# Cap on catalog lookups per call when verifying content ratings. Web sign-in
# uses Apple's shared public quota, so an unbounded sweep over a large result
# set can trip HTTP 429 and leave every remaining track unverified. Better to
# verify a bounded number and say plainly how many were not checked.
_CLEAN_VERIFY_BUDGET = 40


def _resolve_explicit_ratings(tracks: list[dict], budget: int = _CLEAN_VERIFY_BUDGET) -> dict:
    """Fill in each track's `explicit` from the cache, then the catalog.

    Music.app cannot be trusted for this: it leaves the property unset on many
    cloud tracks. The catalog is the authority, so anything still Unknown after
    the cache is looked up for real, up to `budget` lookups.

    Mutates `tracks` in place. Returns counts for the caller to report.
    """
    stats = {"cached": 0, "batched": 0, "looked_up": 0, "unverified": 0, "blocked": ""}
    cache = get_track_cache()
    pending = []

    for t in tracks:
        if t.get("explicit") in ("Yes", "No"):
            continue
        tid = t.get("id", "")
        cached = cache.get_explicit(tid) if tid else None
        if cached not in ("Yes", "No") and t.get("artist") and t.get("name"):
            # Name index only, and only with an artist -- a title alone is not
            # an identity (see the artist check below).
            by_name = cache.get_track_by_name(t.get("name", ""), t.get("artist", ""))
            cached = cache.get_explicit(by_name) if by_name else None
        # "Unknown" is a cached *failure*, not an answer. Treating it as a hit
        # (it is truthy) would make one failed lookup permanent: the enrichment
        # path caches Unknown for unmatched tracks, and set_track_metadata
        # refuses to overwrite an existing entry.
        if cached in ("Yes", "No"):
            t["explicit"] = cached
            stats["cached"] += 1
        else:
            pending.append(t)

    # Batch pass: anything carrying a catalog id is answered exactly, in one
    # request per 250 ids, with no name matching involved at all. This is both
    # cheaper and more correct than searching per track, so it runs first and
    # the fuzzy fallback only sees what is left.
    by_id = {t.get("catalog_id", ""): t for t in pending if t.get("catalog_id")}
    if by_id:
        try:
            ratings = amp_api.catalog_content_ratings(list(by_id))
        except Exception:
            ratings = {}
        cache = get_track_cache()
        for cid, rating in ratings.items():
            t = by_id.get(cid)
            if not t:
                continue
            t["explicit"] = rating
            stats["batched"] += 1
            cache.set_track_metadata(
                explicit=rating,
                catalog_id=cid,
                name=t.get("name") or None,
                artist=t.get("artist") or None,
            )
        pending = [t for t in pending if t.get("explicit") not in ("Yes", "No")]

    for t in pending:
        if stats["looked_up"] >= budget or not t.get("name"):
            stats["unverified"] += 1
            continue
        try:
            hits = _search_or_empty(
                _search_catalog_songs, f"{t.get('name', '')} {t.get('artist', '')}".strip(), 5
            )
        except FileNotFoundError:
            # No credentials: every remaining lookup will fail the same way,
            # so stop asking and say so once.
            stats["blocked"] = stats["blocked"] or "not signed in"
            stats["unverified"] += 1
            continue
        except requests.exceptions.RequestException as e:
            stats["blocked"] = stats["blocked"] or (
                "catalog timed out"
                if isinstance(e, requests.exceptions.Timeout)
                else "catalog unreachable"
            )
            stats["unverified"] += 1
            continue
        except Exception:
            stats["unverified"] += 1
            continue
        stats["looked_up"] += 1
        # Match on name AND artist. Matching name alone is how #50 queued an
        # unrelated song, and a filter that decides what a child hears is the
        # last place to accept a loose match: a wrong hit here does not just
        # return the wrong track, it labels an explicit one clean.
        want_artist = (t.get("artist") or "").strip()
        if not want_artist:
            # Without an artist a title match is a coin flip, and the result
            # would be cached and reused. Leave it unverified instead.
            stats["unverified"] += 1
            continue
        match = None
        for h in hits:
            a = h.get("attributes", {})
            if not _loose_equals(a.get("name", ""), t.get("name", "")):
                continue
            if not _loose_equals(a.get("artistName", ""), want_artist):
                continue
            match = a
            break
        if not match:
            stats["unverified"] += 1
            continue
        rating = "Yes" if match.get("contentRating") == "explicit" else "No"
        t["explicit"] = rating
        cache.set_track_metadata(
            explicit=rating,
            persistent_id=t.get("id") or None,
            name=t.get("name") or None,
            artist=t.get("artist") or None,
        )

    return stats


def _apply_clean_filter(tracks: list[dict], clean_only: bool) -> tuple[list[dict], str]:
    """Drop confirmed-explicit tracks and say what was actually verified.

    A filter called `clean_only` must not answer "clean" when it means "not
    known to be explicit". Confirmed-explicit tracks are removed; tracks that
    could not be verified stay, keep their Unknown rating so the output shows
    it, and are counted in the returned note.
    """
    if not clean_only:
        return tracks, ""

    stats = _resolve_explicit_ratings(tracks)
    kept = [t for t in tracks if t.get("explicit") != "Yes"]
    removed = len(tracks) - len(kept)
    unverified = sum(1 for t in kept if t.get("explicit") != "No")

    parts = [f"{len(kept) - unverified} verified clean"]
    if removed:
        parts.append(f"{removed} explicit removed")
    if unverified:
        # A throttle is the most likely reason a lookup came back empty, and it
        # is the one the user can act on (wait, or sign in with --dev).
        if not stats.get("blocked") and amp_api.throttled_recently():
            stats["blocked"] = "rate limited by Apple"
        why = f" ({stats['blocked']})" if stats.get("blocked") else ""
        parts.append(f"{unverified} could NOT be verified{why}")
    note = "Clean filter: " + " · ".join(parts)
    if unverified:
        # Naming them is the whole point: a count tells a parent that five of
        # twenty-five are unchecked without telling them which five.
        names = [
            f"{t.get('name', '?')} - {t.get('artist', '?')}"
            for t in kept
            if t.get("explicit") != "No"
        ]
        shown = names[:10]
        note += "\nUnverified: " + "; ".join(shown)
        if len(names) > len(shown):
            note += f"; and {len(names) - len(shown)} more"
    if stats.get("looked_up", 0) >= _CLEAN_VERIFY_BUDGET and unverified:
        note += f"\n(Verification stopped at {_CLEAN_VERIFY_BUDGET} catalog lookups to stay inside the rate limit.)"
    return kept, note


def _build_library_track_data(
    songs: list[dict],
    fetch_explicit: bool,
    clean_only: bool,
) -> tuple[list[dict], str]:
    """Build output-ready track dicts from AppleScript library song dicts.

    Constructs core fields, enriches with explicit status from cache, and
    filters out explicit tracks when clean_only is True.
    """
    data = [
        {
            "name": s.get("name", ""),
            "artist": s.get("artist", ""),
            "album": s.get("album", ""),
            "duration": s.get("duration", ""),
            "genre": s.get("genre", ""),
            "year": s.get("year", ""),
            "id": s.get("id", ""),
            "explicit": "Unknown",
        }
        for s in songs
    ]
    if fetch_explicit or clean_only:
        cache = get_track_cache()
        for track in data:
            track_id = track.get("id", "")
            if track_id:
                cached_explicit = cache.get_explicit(track_id)
                if cached_explicit:
                    track["explicit"] = cached_explicit
    note = ""
    if clean_only:
        data, note = _apply_clean_filter(data, clean_only)
    return data, note


def _library_browse(
    item_type: str = "songs",
    limit: int = 100,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    fetch_explicit: Optional[bool] = None,
    clean_only: Optional[bool] = None,
) -> str:
    """Browse your Apple Music library by type: songs, albums, artists, or videos."""
    item_type = item_type.lower().strip()

    # Apply user preferences (only relevant for songs)
    prefs = get_user_preferences()
    if fetch_explicit is None:
        fetch_explicit = prefs["fetch_explicit"]
    if clean_only is None:
        clean_only = prefs["clean_only"]

    # Try AppleScript first for songs (local, instant, no auth required) —
    # only in native engine mode; api mode browses via the HTTP API below.
    if _engine() == "native" and APPLESCRIPT_AVAILABLE and item_type == "songs":
        if limit > 0:
            # O(limit): fetch only the requested page and the true total count.
            # clean_only rides this path too — ratings are resolved for the page
            # being shown, so the work is bounded by page size rather than by
            # library size. A page may come back short when explicit tracks are
            # removed; total_count stays the true library total.
            success, as_songs, true_total, as_err = asc.get_library_songs_page(offset, limit)
            if success:
                if true_total == 0:
                    return f"No {item_type} in library"
                if offset >= true_total:
                    return f"Offset {offset} exceeds library size of {true_total} songs"
                data, clean_note = _build_library_track_data(as_songs, fetch_explicit, clean_only)
                return _with_clean_note(
                    format_output(
                        data, format, export, full, "songs", total_count=true_total, offset=offset
                    ),
                    clean_note,
                    format,
                )
            as_error = as_err or "AppleScript get_library_songs_page failed"
            return (
                f"Error browsing library: {_format_applescript_error(as_error, 'browse library')}"
            )
        else:
            # Full fetch: limit=0 (all songs).
            success, as_songs = asc.get_library_songs(0)
            if success:
                if not as_songs:
                    return f"No {item_type} in library"
                # Paginate BEFORE verifying: rating lookups are network calls,
                # so they must be bounded by what is actually returned rather
                # than swept across the whole library.
                as_songs, total_count, error = _apply_pagination(as_songs, limit, offset)
                if error:
                    return error
                data, clean_note = _build_library_track_data(as_songs, fetch_explicit, clean_only)
                return _with_clean_note(
                    format_output(
                        data, format, export, full, "songs", total_count=total_count, offset=offset
                    ),
                    clean_note,
                    format,
                )
            # AppleScript failed on macOS — surface the actionable error
            # instead of cascading to API and leaking "Developer token not
            # found" when the real cause is Music.app not running or
            # Automation permissions denied. Same defense as _playlist_list.
            as_error = str(as_songs) if as_songs else "AppleScript get_library_songs failed"
            return (
                f"Error browsing library: {_format_applescript_error(as_error, 'browse library')}"
            )

    # Fall back to API (non-macOS, or non-songs item_type)
    try:
        headers = get_headers()

        # Map type to API endpoint
        type_map = {
            "songs": "library-songs",
            "albums": "library/albums",
            "artists": "library/artists",
            "videos": "library/music-videos",
        }
        if item_type not in type_map:
            return f"Invalid type: {item_type}. Use: songs, albums, artists, or videos"

        endpoint = type_map[item_type]
        all_items = []
        api_offset = 0
        fetch_all = limit == 0
        # Need to fetch enough for both offset and limit
        max_to_fetch = (offset + limit) if not fetch_all else float("inf")

        # Paginate
        while len(all_items) < max_to_fetch:
            batch_limit = 100 if fetch_all else min(100, int(max_to_fetch - len(all_items)))
            url = f"{BASE_URL}/me/{endpoint}" if "/" in endpoint else f"{BASE_URL}/me/library/songs"
            response = requests.get(
                url,
                headers=headers,
                params={"limit": batch_limit, "offset": api_offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            items = response.json().get("data", [])
            if not items:
                break
            all_items.extend(items)
            if len(items) < 100:
                break
            api_offset += 100

        if not all_items:
            return f"No {item_type} in library"

        # Extract data based on type
        if item_type == "songs":
            data = [extract_track_data(s, full) for s in all_items]
        elif item_type == "albums":
            data = []
            for album in all_items:
                attrs = album.get("attributes", {})
                genres = attrs.get("genreNames", [])
                data.append(
                    {
                        "id": album.get("id", ""),
                        "name": attrs.get("name", ""),
                        "artist": attrs.get("artistName", ""),
                        "track_count": attrs.get("trackCount", 0),
                        "genre": genres[0] if genres else "",
                        "release_date": attrs.get("releaseDate", ""),
                    }
                )
        elif item_type == "artists":
            data = [
                {"id": a.get("id", ""), "name": a.get("attributes", {}).get("name", "")}
                for a in all_items
            ]
        else:  # videos
            data = [
                {
                    "id": v.get("id", ""),
                    "name": v.get("attributes", {}).get("name", ""),
                    "artist": v.get("attributes", {}).get("artistName", ""),
                }
                for v in all_items
            ]

        # Filter explicit content if clean_only (songs only, API already has explicit status)
        clean_note = ""
        if item_type == "songs" and clean_only:
            data, clean_note = _apply_clean_filter(data, clean_only)

        # Apply pagination
        data, total_count, error = _apply_pagination(data, limit, offset)
        if error:
            return error

        return _with_clean_note(
            format_output(
                data,
                format,
                export,
                full,
                f"library_{item_type}",
                total_count=total_count,
                offset=offset,
            ),
            clean_note,
            format,
        )

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _library_favorites(
    limit: int = 25,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    fetch_explicit: Optional[bool] = None,
    clean_only: Optional[bool] = None,
) -> str:
    """List songs marked Favorite (loved) in Music.app.

    macOS-only: relies on AppleScript's ``whose loved is true`` filter, so
    Music.app does the selection natively. Loved status isn't exposed by the
    catalog REST API, hence no cross-platform fallback.
    """
    prefs = get_user_preferences()
    if fetch_explicit is None:
        fetch_explicit = prefs["fetch_explicit"]
    if clean_only is None:
        clean_only = prefs["clean_only"]

    success, as_songs = asc.get_loved_songs(0)
    if not success:
        as_error = str(as_songs) if as_songs else "AppleScript get_loved_songs failed"
        return f"Error listing favorites: {_format_applescript_error(as_error, 'list favorites')}"
    if not as_songs:
        return "No favorite songs in library"

    data, clean_note = _build_library_track_data(as_songs, fetch_explicit, clean_only)
    if not data:
        return "No favorite songs in library"
    data, total_count, error = _apply_pagination(data, limit, offset)
    if error:
        return error
    return _with_clean_note(
        format_output(data, format, export, full, "songs", total_count=total_count, offset=offset),
        clean_note,
        format,
    )


# ============ DISCOVERY & PERSONALIZATION ============


def _discover_recommendations(limit: int, format: str, export: str, full: bool) -> str:
    """Internal: Get personalized recommendations."""
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/me/recommendations",
            headers=headers,
            params={"limit": 10},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        all_items = []
        for rec in data.get("data", []):
            attrs = rec.get("attributes", {})
            title = attrs.get("title", {}).get("stringForDisplay", "Recommendation")
            relationships = rec.get("relationships", {})
            contents = relationships.get("contents", {}).get("data", [])

            for item in contents[:8]:
                item_attrs = item.get("attributes", {})
                all_items.append(
                    {
                        "category": title,
                        "name": item_attrs.get("name", "Unknown"),
                        "artist": item_attrs.get("artistName", ""),
                        "type": item.get("type", "").replace("library-", ""),
                        "id": item.get("id"),
                        "year": item_attrs.get("releaseDate", "")[:4],
                    }
                )

        # Apply user's limit to final results
        if limit > 0:
            all_items = all_items[:limit]

        return format_output(all_items, format, export, full, "recommendations")

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _discover_heavy_rotation(format: str, export: str, full: bool) -> str:
    """Internal: Get heavy rotation."""
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/me/history/heavy-rotation",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        items = data.get("data", [])
        if not items:
            return "No heavy rotation data"

        item_data = []
        for item in items:
            attrs = item.get("attributes", {})
            genres = attrs.get("genreNames", [])

            item_data.append(
                {
                    "id": item.get("id", ""),
                    "name": attrs.get("name", ""),
                    "artist": attrs.get("artistName", ""),
                    "type": item.get("type", "").replace("library-", "").replace("-", " "),
                    "track_count": attrs.get("trackCount", ""),
                    "genre": genres[0] if genres else "",
                    "release_date": attrs.get("releaseDate", ""),
                    "date_added": attrs.get("dateAdded", ""),
                    "artwork_url": attrs.get("artwork", {})
                    .get("url", "")
                    .replace("{w}x{h}", "500x500"),
                }
            )

        return format_output(item_data, format, export, full, "heavy_rotation")

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _library_recently_added(limit: int, format: str, export: str, full: bool) -> str:
    """Internal: Get recently added content."""
    try:
        headers = get_headers()
        all_items = []
        offset = 0
        max_to_fetch = min(limit, 100)

        while len(all_items) < max_to_fetch:
            batch_limit = min(25, max_to_fetch - len(all_items))
            response = requests.get(
                f"{BASE_URL}/me/library/recently-added",
                headers=headers,
                params={"limit": batch_limit, "offset": offset},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 404:
                break
            response.raise_for_status()
            items = response.json().get("data", [])
            if not items:
                break
            all_items.extend(items)
            if len(items) < batch_limit:
                break
            offset += 25

        if not all_items:
            return "No recently added content"

        item_data = []
        for item in all_items:
            attrs = item.get("attributes", {})
            genres = attrs.get("genreNames", [])

            item_data.append(
                {
                    "id": item.get("id", ""),
                    "name": attrs.get("name", ""),
                    "artist": attrs.get("artistName", ""),
                    "type": item.get("type", "").replace("library-", ""),
                    "track_count": attrs.get("trackCount", ""),
                    "genre": genres[0] if genres else "",
                    "release_date": attrs.get("releaseDate", ""),
                    "date_added": attrs.get("dateAdded", ""),
                    "artwork_url": attrs.get("artwork", {})
                    .get("url", "")
                    .replace("{w}x{h}", "500x500"),
                }
            )

        return format_output(item_data, format, export, full, "recently_added")

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _discover_personal_station() -> str:
    """Internal: Get personal station."""
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/stations",
            headers=headers,
            params={"filter[identity]": "personal"},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        stations = data.get("data", [])
        if not stations:
            return "No personal station found (may require more listening history)"

        station = stations[0]
        attrs = station.get("attributes", {})
        name = attrs.get("name", "Your Personal Station")
        station_id = station.get("id")
        is_live = attrs.get("isLive", False)

        output = [
            f"=== {name} ===",
            f"Station ID: {station_id}",
            f"Type: {'Live' if is_live else 'On-demand'}",
            "",
            "This station plays music based on your listening history and preferences.",
        ]
        return "\n".join(output)

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


@_tool(
    annotations=ToolAnnotations(
        title="Discover", readOnlyHint=True, destructiveHint=False, openWorldHint=True
    )
)
def discover(
    action: str = "recommendations",
    artist: str = "",
    song_id: str = "",
    chart_type: str = "songs",
    limit: int = 50,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    storefront: str = "",
) -> str:
    """Personalized discovery. Actions: recommendations, heavy_rotation, personal_station, charts, top_songs, similar_artists, song_station."""
    action = action.lower().strip().replace("-", "_")

    if action == "recommendations":
        return _discover_recommendations(limit, format, export, full)
    elif action == "heavy_rotation":
        return _discover_heavy_rotation(format, export, full)
    elif action == "personal_station":
        return _discover_personal_station()
    else:
        # Determine storefront for catalog-based actions
        sf = storefront if storefront else get_storefront()

        if action == "charts":
            return _discover_charts(chart_type, sf)
        elif action == "top_songs":
            if not artist:
                return "Error: artist required for top_songs"
            return _discover_top_songs(artist, sf)
        elif action == "similar_artists":
            if not artist:
                return "Error: artist required for similar_artists"
            return _discover_similar_artists(artist, sf)
        elif action == "song_station":
            if not song_id:
                return "Error: song_id required for song_station"
            return _discover_song_station(song_id, sf)
        else:
            return f"Unknown action: {action}. Use: recommendations, heavy_rotation, personal_station, charts, top_songs, similar_artists, song_station"


def _discover_top_songs(artist: str, storefront: str = "") -> str:
    """Internal: Get artist's top songs."""
    if not artist:
        return "Error: Provide artist parameter"

    try:
        headers = get_headers()
        sf = storefront if storefront else get_storefront()

        # Check if it's a catalog ID (all digits)
        if artist.isdigit():
            artist_id = artist
            # Look up artist name
            response = requests.get(
                f"{BASE_URL}/catalog/{sf}/artists/{artist_id}",
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json().get("data", [])
                artist_actual_name = (
                    data[0].get("attributes", {}).get("name", artist) if data else artist
                )
            else:
                artist_actual_name = artist
        else:
            # Search for artist by name
            search_response = requests.get(
                f"{BASE_URL}/catalog/{sf}/search",
                headers=headers,
                params={"term": artist, "types": "artists", "limit": 1},
                timeout=REQUEST_TIMEOUT,
            )
            search_response.raise_for_status()
            artists = search_response.json().get("results", {}).get("artists", {}).get("data", [])

            if not artists:
                return f"No artist found matching '{artist}'"

            artist_data = artists[0]
            artist_id = artist_data.get("id")
            artist_actual_name = artist_data.get("attributes", {}).get("name", artist)

        # Get top songs
        response = requests.get(
            f"{BASE_URL}/catalog/{sf}/artists/{artist_id}/view/top-songs",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        songs = response.json().get("data", [])

        output = [f"=== Top Songs by {artist_actual_name} ==="]
        for i, song in enumerate(songs, 1):
            attrs = song.get("attributes", {})
            name = attrs.get("name", "Unknown")
            album = attrs.get("albumName", "")
            song_id = song.get("id")
            output.append(
                f"{i}. {name}" + (f" ({album})" if album else "") + f" [catalog ID: {song_id}]"
            )

        return "\n".join(output) if len(output) > 1 else "No top songs found"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _discover_similar_artists(artist: str, storefront: str = "") -> str:
    """Internal: Get similar artists."""
    if not artist:
        return "Error: Provide artist parameter"

    try:
        headers = get_headers()
        sf = storefront if storefront else get_storefront()

        # Check if it's a catalog ID (all digits)
        if artist.isdigit():
            artist_id = artist
            # Look up artist name
            response = requests.get(
                f"{BASE_URL}/catalog/{sf}/artists/{artist_id}",
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json().get("data", [])
                artist_actual_name = (
                    data[0].get("attributes", {}).get("name", artist) if data else artist
                )
            else:
                artist_actual_name = artist
        else:
            # Search for artist by name
            search_response = requests.get(
                f"{BASE_URL}/catalog/{sf}/search",
                headers=headers,
                params={"term": artist, "types": "artists", "limit": 1},
                timeout=REQUEST_TIMEOUT,
            )
            search_response.raise_for_status()
            artists = search_response.json().get("results", {}).get("artists", {}).get("data", [])

            if not artists:
                return f"No artist found matching '{artist}'"

            artist_data = artists[0]
            artist_id = artist_data.get("id")
            artist_actual_name = artist_data.get("attributes", {}).get("name", artist)

        # Get similar artists
        response = requests.get(
            f"{BASE_URL}/catalog/{sf}/artists/{artist_id}/view/similar-artists",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        similar = response.json().get("data", [])

        output = [f"=== Artists Similar to {artist_actual_name} ==="]
        for artist in similar:
            attrs = artist.get("attributes", {})
            name = attrs.get("name", "Unknown")
            genres = ", ".join(attrs.get("genreNames", [])[:2])
            artist_id = artist.get("id")
            output.append(f"{name} ({genres}) [artist ID: {artist_id}]")

        return "\n".join(output) if len(output) > 1 else "No similar artists found"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _discover_song_station(song_id: str, storefront: str = "") -> str:
    """Internal: Get song station."""
    try:
        headers = get_headers()
        sf = storefront if storefront else get_storefront()

        response = requests.get(
            f"{BASE_URL}/catalog/{sf}/songs/{song_id}/station",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        stations = data.get("data", [])
        if not stations:
            return "No station found for this song"

        station = stations[0]
        attrs = station.get("attributes", {})
        name = attrs.get("name", "Unknown Station")
        station_id = station.get("id")

        return f"Station: {name}\nStation ID: {station_id}\n\nUse this station to discover music similar to this song."

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


# ============ RATINGS ============


# Apple's API has no 1-5 star rating — only love/dislike. Stars live solely in
# the local Music.app, so they're a native-engine capability. In api mode we
# refuse rather than reach into a possibly-different local account.
_STAR_NATIVE_ONLY = (
    "Error: Star ratings (get/set) need native mode and the local Music.app on "
    "macOS; api mode supports love/dislike only."
)


def _find_catalog_artists(artist: str) -> list[tuple[str, str, str]]:
    """Catalog artists an ID or exact name refers to, as (id, name, genre)."""
    headers = get_headers()
    store = get_storefront()
    by_id: list[tuple[str, str, str]] = []
    if artist.isdigit():  # an ID, or a band named 311: look up both, refuse if both exist
        r = requests.get(
            f"{BASE_URL}/catalog/{store}/artists/{artist}", headers=headers, timeout=REQUEST_TIMEOUT
        )
        if r.status_code != 404:
            r.raise_for_status()
            data = r.json().get("data", [])
            if data:
                a = data[0].get("attributes", {})
                by_id = [(artist, a.get("name", artist), (a.get("genreNames") or [""])[0])]
    # 25 is the most results Apple's search returns, to catch a same-name artist.
    r = requests.get(
        f"{BASE_URL}/catalog/{store}/search",
        headers=headers,
        params={"term": artist, "types": "artists", "limit": 25},
        timeout=REQUEST_TIMEOUT,
    )
    r.raise_for_status()
    found = r.json().get("results", {}).get("artists", {}).get("data", [])
    by_name = [
        (a["id"], a["attributes"]["name"], (a["attributes"].get("genreNames") or [""])[0])
        for a in found
        if a.get("attributes", {}).get("name", "").casefold() == artist.casefold()
    ]
    seen = {m[0] for m in by_id}
    return by_id + [m for m in by_name if m[0] not in seen]


def _rate_artist(action: str, artist: str) -> str:
    """Favorite an artist (the red star in Music's All Artists): love, clear, get."""
    if action not in ("love", "clear", "get"):
        return "Error: artists can only be loved (favorited) or cleared; get shows which"
    if not _can_use_library_api():
        return (
            "Error: favoriting artists needs the Apple Music sign-in "
            "(`applemusic-mcp login`); Music.app has no way to favorite an artist."
        )
    try:
        matches = _find_catalog_artists(artist.strip())
        if not matches:
            return f"Error: No artist named '{artist}' found. Try the catalog artist ID."
        if len(matches) > 1:
            options = ", ".join(f"{n} ({g}) [ID {i}]" for i, n, g in matches)
            return f"Error: '{artist}' matches several artists: {options}. Pass the artist ID."
        aid, name, _ = matches[0]
        if action == "get":
            state = amp_api.artist_in_favorites(aid, get_storefront())
            if state is None:
                return f"Error: couldn't read whether {name} is a favorite"
            return f"{name}: {'Favorite' if state else 'not a favorite'}"
        want = action == "love"
        ok, msg = amp_api.favorite_artist(aid, want)
        if not ok:
            return f"Error: {msg}"
        audit_log.log_action(
            "rating", {"track": f"artist:{name} ({aid})", "type": action, "method": "api"}
        )
        return f"{'Favorited' if want else 'Removed from favorites'}: {name}"
    except requests.exceptions.RequestException as e:
        return _api_error(e)


def _library_rate(
    action: str,
    track: str = "",
    artist: str = "",
    stars: int = 0,
) -> str:
    """Rate tracks. Actions: love, dislike, get, set. get/set require macOS.
    With no track and an artist, acts on the artist instead (see _rate_artist)."""
    action = action.lower().strip()

    if not track and artist:
        return _rate_artist(action, artist)

    if not track:
        return "Error: Provide track parameter"

    if action == "clear":
        return "Error: clear is for artists (give artist, no track). Songs: love, dislike, get, set"

    if action not in ("love", "dislike", "get", "set"):
        return f"Invalid action: {action}. Use: love, dislike, get, set"

    # Resolve track input (only single track supported for rating)
    resolved = _resolve_track(track, artist)
    if not resolved:
        return "Error: Could not resolve track"  # pragma: no cover  # unreachable: _resolve_track/_resolve_input always returns a non-empty list

    r = resolved[0]  # Only use first resolved track
    if r.error:
        return f"Error: {r.error}"

    track_name = ""
    track_artist = r.artist or artist

    # Handle based on input type
    if r.input_type == InputType.CATALOG_ID:
        catalog_id = r.value

        # Direct API rating for love/dislike
        if action in ("love", "dislike"):
            success, msg = _rate_song_api(catalog_id, action)
            if success:
                audit_log.log_action(
                    "rating",
                    {"track": f"catalog_id:{catalog_id}", "type": action, "method": "api"},
                )
                return f"Set '{action}' for song {catalog_id}"
            return f"Error: {msg}"

        # For get/set, need to look up track name for AppleScript
        if not APPLESCRIPT_AVAILABLE:
            return _STAR_NATIVE_ONLY
        try:
            headers = get_headers()
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/songs/{catalog_id}",
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json().get("data", [])
                if data:
                    attrs = data[0].get("attributes", {})
                    track_name = attrs.get("name", "")
                    track_artist = attrs.get("artistName", "")
        except Exception:
            pass
        if not track_name:
            return f"Error: Could not find track info for catalog ID {catalog_id}"

    elif r.input_type == InputType.PERSISTENT_ID:
        # Persistent IDs can't be used for rating - need track name or catalog ID
        return f"Error: Persistent ID {r.value} not supported for rating - use track name or catalog ID"

    elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
        track_name = r.value
        track_artist = r.artist or artist

    elif r.input_type == InputType.LIBRARY_ID:
        return (
            f"Error: Library ID {r.value} not supported for rating - use track name or catalog ID"
        )

    # Now we have track_name, handle each action
    if action == "get":
        if not APPLESCRIPT_AVAILABLE:
            return _STAR_NATIVE_ONLY
        success, rating_val = asc.get_rating(track_name, track_artist if track_artist else None)
        if success:
            s = rating_val // 20
            return f"{track_name}: {'★' * s}{'☆' * (5 - s)} ({rating_val}/100)"
        return f"Error: {_format_applescript_error(str(rating_val), 'get star rating')}"

    if action == "set":
        if not APPLESCRIPT_AVAILABLE:
            return _STAR_NATIVE_ONLY
        rating_val = max(0, min(5, stars)) * 20
        success, result = asc.set_rating(
            track_name, rating_val, track_artist if track_artist else None
        )
        if success:
            track_desc = f"{track_name} - {track_artist}" if track_artist else track_name
            audit_log.log_action(
                "rating",
                {"track": track_desc, "type": "set_stars", "value": stars, "method": "applescript"},
            )
            return f"Set {track_name} to {'★' * stars}{'☆' * (5 - stars)}"
        return f"Error: {_format_applescript_error(str(result), 'set star rating')}"

    # Love/dislike by name - try AppleScript first (native engine only; api
    # mode goes straight to the catalog-rating API path below).
    if _engine() == "native" and APPLESCRIPT_AVAILABLE:
        func = asc.love_track if action == "love" else asc.dislike_track
        success, result = func(track_name, track_artist if track_artist else None)
        if success:
            track_desc = f"{track_name} - {track_artist}" if track_artist else track_name
            audit_log.log_action(
                "rating",
                {"track": track_desc, "type": action, "method": "applescript"},
            )
            return result
        # If AS failed for an environmental reason (Music.app not running,
        # Automation denied, timeout), don't cascade to the API — the API
        # can't fix any of those, and its own "Developer token not found"
        # error would mislead the user. Logic-level failures (track not
        # found in library) should still cascade so the catalog API can
        # rate songs the user doesn't have downloaded.
        if asc.classify_error(result) != asc.ERROR_UNKNOWN:
            return f"Error: {_format_applescript_error(result, action + ' track')}"

    # API fallback for love/dislike (catalog rating path)
    search_term = f"{track_name} {track_artist}".strip() if track_artist else track_name
    songs = _search_or_empty(_search_catalog_songs, search_term, 5)

    for song in songs:
        attrs = song.get("attributes", {})
        song_name = attrs.get("name", "")
        song_artist = attrs.get("artistName", "")
        if _loose_contains(track_name, song_name):
            if not track_artist or _loose_contains(track_artist, song_artist):
                success, msg = _rate_song_api(song.get("id"), action)
                if success:
                    audit_log.log_action(
                        "rating",
                        {
                            "track": f"{song_name} by {song_artist}",
                            "type": action,
                            "method": "api_fallback",
                        },
                    )
                    return f"{action.capitalize()}d: {song_name} by {song_artist}"
                return f"Error: {msg}"

    return _catalog_miss_reason(f"Track not found: {track_name}")


# ============ CATALOG DETAILS ============


def _catalog_song_details(song_id: str) -> str:
    """Internal: Get song details."""
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/songs/{song_id}",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        songs = data.get("data", [])
        if not songs:
            return "Song not found"

        attrs = songs[0].get("attributes", {})
        duration = format_duration(attrs.get("durationInMillis", 0)) or "Unknown"
        output = [
            f"Title: {attrs.get('name', 'Unknown')}",
            f"Artist: {attrs.get('artistName', 'Unknown')}",
            f"Album: {attrs.get('albumName', 'Unknown')}",
            f"Genre: {', '.join(attrs.get('genreNames', ['Unknown']))}",
            f"Duration: {duration}",
            f"Release Date: {attrs.get('releaseDate', 'Unknown')}",
            f"Explicit: {'Yes' if attrs.get('contentRating') == 'explicit' else 'No'}",
            f"ISRC: {attrs.get('isrc', 'N/A')}",
        ]

        return "\n".join(output)

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _catalog_artist_details(artist: str) -> str:
    """Internal: Get artist details."""
    if not artist:
        return "Error: Provide artist parameter"

    try:
        headers = get_headers()

        # Check if it's a catalog ID (all digits)
        if artist.isdigit():
            artist_id = artist
            # Look up artist details directly
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/artists/{artist_id}",
                headers=headers,
                params={"extend": "inFavorites"},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code != 200:
                return f"Artist with ID {artist_id} not found"
            data = response.json().get("data", [])
            if not data:
                return f"Artist with ID {artist_id} not found"
            artist_data = data[0]
            attrs = artist_data.get("attributes", {})
        else:
            # Search for the artist by name
            search_response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/search",
                headers=headers,
                params={"term": artist, "types": "artists", "limit": 1, "extend": "inFavorites"},
                timeout=REQUEST_TIMEOUT,
            )
            search_response.raise_for_status()
            search_data = search_response.json()

            artists = search_data.get("results", {}).get("artists", {}).get("data", [])
            if not artists:
                return f"No artist found matching '{artist}'"

            artist_data = artists[0]
            artist_id = artist_data.get("id")
            attrs = artist_data.get("attributes", {})

        output = [
            f"Artist: {attrs.get('name', 'Unknown')}",
            f"Artist ID: {artist_id}",
            f"Genres: {', '.join(attrs.get('genreNames', ['Unknown']))}",
        ]
        if "inFavorites" in attrs:  # only present with the sign-in
            output.append(f"Favorite: {'Yes' if attrs['inFavorites'] else 'No'}")

        # Get artist's albums
        albums_response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/artists/{artist_id}/albums",
            headers=headers,
            params={"limit": 10},
            timeout=REQUEST_TIMEOUT,
        )
        if albums_response.status_code == 200:
            albums_data = albums_response.json()
            albums = albums_data.get("data", [])
            if albums:
                output.append("\nRecent Albums:")
                for album in albums[:10]:
                    album_attrs = album.get("attributes", {})
                    name = album_attrs.get("name", "Unknown")
                    year = album_attrs.get("releaseDate", "")[:4]
                    album_id = album.get("id")
                    output.append(f"  - {name} ({year}) [catalog ID: {album_id}]")

        return "\n".join(output)

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _discover_charts(chart_type: str = "songs", storefront: str = "") -> str:
    """Internal: Get charts."""
    try:
        headers = get_headers()
        sf = storefront if storefront else get_storefront()
        response = requests.get(
            f"{BASE_URL}/catalog/{sf}/charts",
            headers=headers,
            params={"types": chart_type, "limit": 20},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        output = []
        results = data.get("results", {})

        for chart_name, chart_data in results.items():
            for chart in chart_data:
                chart_title = chart.get("name", chart_name)
                output.append(f"=== {chart_title} ===")

                for i, item in enumerate(chart.get("data", [])[:20], 1):
                    attrs = item.get("attributes", {})
                    name = attrs.get("name", "Unknown")
                    artist = attrs.get("artistName", "")
                    if artist:
                        output.append(f"  {i}. {name} - {artist}")
                    else:
                        output.append(f"  {i}. {name}")

        return "\n".join(output) if output else "No chart data available"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _catalog_genres() -> str:
    """Internal: Get genres."""
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/genres",
            headers=headers,
            params={"limit": 50},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        output = []
        for genre in data.get("data", []):
            attrs = genre.get("attributes", {})
            name = attrs.get("name", "Unknown")
            genre_id = genre.get("id")
            output.append(f"{name} (ID: {genre_id})")

        return "\n".join(output) if output else "No genres found"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


def _catalog_suggestions(term: str) -> str:
    """Internal: Get search suggestions."""
    try:
        headers = get_headers()
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/search/suggestions",
            headers=headers,
            params={"term": term, "kinds": "terms", "limit": 10},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()

        suggestions = data.get("results", {}).get("suggestions", [])
        output = ["=== Search Suggestions ==="]
        for suggestion in suggestions:
            if suggestion.get("kind") == "terms":
                search_term = suggestion.get("searchTerm", "")
                display = suggestion.get("displayTerm", search_term)
                output.append(f"  {display}")

        return "\n".join(output) if len(output) > 1 else "No suggestions found"

    except requests.exceptions.RequestException as e:
        return _api_error(e)
    except (FileNotFoundError, ValueError) as e:
        return str(e)


@_tool(
    annotations=ToolAnnotations(
        title="Catalog search", readOnlyHint=True, destructiveHint=False, openWorldHint=True
    )
)
def catalog(
    action: str = "search",
    query: str = "",
    types: str = "songs",
    album: str = "",
    artist: str = "",
    song_id: str = "",
    chart_type: str = "songs",
    term: str = "",
    isrcs: str = "",
    tracks: str = "",
    max_tracks: int = 0,
    limit: int = 15,
    offset: int = 0,
    format: str = "text",
    export: str = "none",
    full: bool = False,
    clean_only: Optional[bool] = None,
) -> str:
    """Apple Music catalog. Actions: search, resolve, album_tracks, album_details, song_details, artist_details, genres, suggestions.

    `search` is discovery: one query in, a ranked list out, for browsing.

    `resolve` is identification: N identifiers in, N verdicts out, writing nothing —
    use it (never repeated `search`) to turn a track list into catalog IDs. It routes
    on which identifier you have:

    - `resolve(isrcs=...)` — exact, 25 per request. ISRCs come with Spotify/Rekordbox/
      Plex exports; this is what keeps a large import under Apple's rate limit.
    - `resolve(tracks=...)` — titles/artists, fuzzy, reporting how confident each match
      is so a wrong edition gets caught before it's written. One request per track, so
      it's capped at 25 (raise with `max_tracks`, not `limit`).

    Either way the IDs come back ready for `playlist(action="add", track=...)` (IDs not in
    the user's library also need auto_add=True, which adds them to it) — or use
    `playlist(action="add", dry_run=True)` to preview against a specific playlist,
    which also reports what's already in it.
    """
    action = action.lower().strip().replace("-", "_")

    if action == "search":
        # Try API first, fall back to UI search if no API token — or if the
        # permission level has no network, even with a token saved.
        try:
            if not capabilities.current().network:
                raise FileNotFoundError("no network at this permission level")
            get_headers()  # Verify API access is available
            return _catalog_search(query, types, limit, format, export, full, clean_only)
        except (FileNotFoundError, ValueError):
            if APPLESCRIPT_AVAILABLE and query:
                ok, results, why = asc.ui_search_catalog(query)
                if ok and results:
                    asc.ui_clear_search()
                    lines = [f"=== UI Search: {query} (no API — results from Music.app) ===", ""]
                    for r in results:
                        artist_str = f" by {r['artist']}" if r.get("artist") else ""
                        type_str = f" ({r['type']})" if r.get("type") else ""
                        lines.append(f"{r['index']}. {r['name']}{type_str}{artist_str}")
                    lines.append("")
                    lines.append(
                        "Note: UI search shows Top Results only. For full catalog search, set up API access."
                    )
                    return "\n".join(lines)
                asc.ui_clear_search()
                if why:
                    return f"Error: UI search failed — {why}"
            return "Error: API token required for catalog search. Set up API access or use UI search on macOS."
    elif action in ("resolve", "resolve_isrc", "match", "match_tracks", "resolve_tracks"):
        # ONE action, routed by which identifier you have. `resolve_isrc` and
        # `match` are the 0.17.0 names, kept working but no longer advertised:
        # the action is the verb, the input type belongs in the parameter.
        if isrcs or (action == "resolve_isrc" and query):
            return _catalog_resolve_isrc(isrcs or query, format, full)
        if tracks or action in ("match", "match_tracks", "resolve_tracks"):
            return _catalog_match_tracks(tracks or query, artist, max_tracks, format)
        return _catalog_resolve_isrc(query, format, full)
    elif action == "album_tracks":
        return _catalog_album_tracks(album, artist, limit, offset, format, export, full)
    elif action == "album_details":
        if not album:
            return "Error: album required for album_details"
        return _catalog_album_details(album, artist, format, export, full)
    elif action == "song_details":
        if not song_id:
            return "Error: song_id required for song_details"
        return _catalog_song_details(song_id)
    elif action == "artist_details":
        if not artist:
            return "Error: artist required for artist_details"
        return _catalog_artist_details(artist)
    elif action == "genres":
        return _catalog_genres()
    elif action == "suggestions":
        if not term:
            return "Error: term required for suggestions"
        return _catalog_suggestions(term)
    else:
        return f"Unknown action: {action}. Use: search, resolve, album_tracks, album_details, song_details, artist_details, genres, suggestions"


# ============ SYSTEM MANAGEMENT ============


@_tool(
    annotations=ToolAnnotations(
        title="Settings & auth", readOnlyHint=False, destructiveHint=True, openWorldHint=True
    )
)
def config(
    action: str = "info",
    days_old: int = 0,
    preference: str = "",
    value: Optional[bool] = None,
    string_value: str = "",
    limit: int = 20,
    confirm: bool = False,
) -> str:
    """Config, cache, and authentication.

    Settings/cache actions: info, set-pref, list-storefronts, audit-log,
    clear-tracks, clear-exports, clear-audit-log.

    Auth actions (no terminal needed — just ask):
    - auth-status (or status): which tokens are active, expiry/auto-renew, what works, next step
    - signin: open a browser to sign in (any OS) and capture your session
    - logout: sign out — clears your user token + browser session so you can switch accounts (needs confirm=True)
    - reset: wipe ALL credentials for a clean slate or to drop a dev token for the web path; keeps your .p8 (needs confirm=True)
    """
    try:
        action = action.lower()

        # === SET PREFERENCE ===
        if action == "set-pref":
            bool_prefs = ["fetch_explicit", "clean_only", "auto_add"]
            string_prefs = ["storefront", "mode"]
            # Enum string prefs: only these values are accepted. `mode` is the
            # single engine knob (playback follows it): auto (best-of mix), native
            # (Music.app), safari (drive Safari, macOS), chrome (Chrome web player),
            # api (REST only). `web` stays accepted as a back-compat alias (the web
            # engine — Safari on macOS, Chrome off-mac). (Token storage is
            # auto-decided by platform, not a user pref.)
            enum_prefs = {
                "mode": ("auto", "native", "safari", "chrome", "web", "api"),
            }
            all_prefs = bool_prefs + string_prefs

            if not preference:
                return f"Error: set-pref requires 'preference' parameter. Valid: {', '.join(all_prefs)}"

            if preference not in all_prefs:
                return f"Error: preference must be one of: {', '.join(all_prefs)}"

            # Determine the value to set
            if preference in string_prefs:
                if not string_value:
                    hint = (
                        f" (one of: {', '.join(enum_prefs[preference])})"
                        if preference in enum_prefs
                        else " (e.g., string_value='gb')"
                    )
                    return f"Error: '{preference}' requires 'string_value' parameter{hint}"
                pref_value = string_value.lower()
                lvl = capabilities.current()
                if (
                    preference == "mode"
                    and lvl.explicit
                    and pref_value in enum_prefs["mode"]
                    and pref_value not in capabilities.MODES_BY_LEVEL[lvl.name]
                ):
                    return "Error: " + capabilities.denied_message(
                        f"Mode '{pref_value}'",
                        "web" if pref_value in ("safari", "chrome", "web") else "api",
                    )
                if preference in enum_prefs and pref_value not in enum_prefs[preference]:
                    return (
                        f"Error: '{preference}' must be one of: "
                        f"{', '.join(enum_prefs[preference])}"
                    )
            else:
                if value is None:
                    return f"Error: '{preference}' requires 'value' parameter (true or false)"
                pref_value = value

            # Load current config. Deep-copy so we never mutate the shared cached
            # dict (load_config returns the cached object) — a failed write must
            # not poison the in-memory cache with unsaved state.
            import copy

            from .auth import load_config, get_config_dir as get_auth_config_dir

            config = copy.deepcopy(load_config())

            # Update preferences
            if "preferences" not in config:
                config["preferences"] = {}
            old_value = config.get("preferences", {}).get(preference)
            config["preferences"][preference] = pref_value

            # Save atomically (temp + os.replace) so a concurrent reader never
            # sees a half-written file.
            config_file = get_auth_config_dir() / "config.json"
            tmp = config_file.with_suffix(".json.tmp")
            with open(tmp, "w") as f:
                json.dump(config, f, indent=2)
            os.replace(tmp, config_file)

            audit_log.log_action(
                "set_preference",
                {"preference": preference, "old_value": old_value, "new_value": pref_value},
            )

            return f"✓ Updated: {preference} = {pref_value}\n\nUse config() to see current preferences."

        # === LIST STOREFRONTS ===
        if action == "list-storefronts":
            try:
                headers = get_headers()
                response = requests.get(
                    f"{BASE_URL}/storefronts",
                    headers=headers,
                    timeout=REQUEST_TIMEOUT,
                )
                response.raise_for_status()
                data = response.json()

                output = ["=== Available Storefronts ===", ""]
                for storefront in data.get("data", []):
                    sf_id = storefront.get("id", "")
                    attrs = storefront.get("attributes", {})
                    name = attrs.get("name", "Unknown")
                    output.append(f"  {sf_id}: {name}")

                output.append("")
                output.append(f"Current: {get_storefront()}")
                output.append(
                    "Set via: config(action='set-pref', preference='storefront', string_value='xx')"
                )
                return "\n".join(output)
            except Exception as e:
                return f"Error listing storefronts: {e}"

        # === CLEAR TRACK CACHE ===
        if action == "clear-tracks":
            track_cache = get_track_cache()
            num_entries = len(track_cache._cache)
            track_cache.clear()
            return f"✓ Cleared track metadata cache ({num_entries} entries removed)"

        # === CLEAR EXPORT FILES ===
        if action == "clear-exports":
            cache_dir = get_cache_dir()
            if not cache_dir.exists():
                return "Cache directory doesn't exist"

            export_files = list(cache_dir.glob("*.csv")) + list(cache_dir.glob("*.json"))
            # Don't delete track_cache.json
            export_files = [f for f in export_files if f.name != "track_cache.json"]

            if not export_files:
                return "No export files in cache"

            now = time.time()
            cutoff = now - (days_old * 86400) if days_old > 0 else now + 1
            deleted = []
            kept = []
            total_size = 0

            for f in export_files:
                file_size = f.stat().st_size
                if days_old == 0 or f.stat().st_mtime < cutoff:
                    deleted.append(f.name)
                    total_size += file_size
                    f.unlink()
                else:
                    kept.append(f.name)

            if total_size < 1024:
                size_str = f"{total_size} bytes"
            elif total_size < 1024 * 1024:
                size_str = f"{total_size / 1024:.1f} KB"
            else:
                size_str = f"{total_size / (1024 * 1024):.1f} MB"

            output = [f"✓ Deleted: {len(deleted)} export files ({size_str})"]
            if kept:
                output.append(f"Kept: {len(kept)} files (newer than {days_old} days)")
            return "\n".join(output)

        # === AUDIT LOG ===
        if action == "audit-log":
            entries = audit_log.get_recent_entries(limit=limit)
            return audit_log.format_entries_for_display(entries, limit=limit)

        # === CLEAR AUDIT LOG ===
        if action == "clear-audit-log":
            entries = audit_log.get_recent_entries(limit=1000)
            if audit_log.clear_audit_log():
                return f"✓ Cleared audit log ({len(entries)} entries removed)"
            return "Error: Failed to clear audit log"

        # === INFO (DEFAULT) ===
        if action == "info":
            output = ["=== System Info ===", ""]

            lvl = capabilities.current()
            if not lvl.explicit:
                output.append(
                    "Permission level: unrestricted (set --level music|api|web in the "
                    "MCP client config to limit what this server can reach)"
                )
            else:
                output.append(
                    f"Permission level: {lvl.name}"
                    f"{' + UI scripting' if lvl.ui and lvl.name != 'full' else ''} "
                    "(set in the MCP client config)"
                )
                if lvl.name == "music" and not APPLESCRIPT_AVAILABLE:
                    output.append("Warning: the music level needs macOS; nothing will work here.")
            output.append("")

            # User Preferences
            prefs = get_user_preferences()
            output.append("Preferences (set via config(action='set-pref', ...)):")
            output.append(
                f"  storefront: {prefs['storefront']} (list: config(action='list-storefronts'))"
            )
            output.append(f"  fetch_explicit: {prefs['fetch_explicit']}")
            output.append(f"  clean_only: {prefs['clean_only']}")
            output.append(f"  auto_add: {prefs['auto_add']}")
            output.append("")

            # Track Metadata Cache
            track_cache = get_track_cache()
            num_tracks = len(track_cache._cache)
            if track_cache.cache_file.exists():
                cache_size = track_cache.cache_file.stat().st_size
                if cache_size < 1024:
                    size_str = f"{cache_size}B"
                elif cache_size < 1024 * 1024:
                    size_str = f"{cache_size / 1024:.0f}KB"
                else:
                    size_str = f"{cache_size / (1024 * 1024):.1f}MB"
                output.append(f"Track Metadata Cache: {num_tracks} entries, {size_str}")
            else:
                output.append(f"Track Metadata Cache: {num_tracks} entries (not yet saved)")
            output.append(f"  Location: {track_cache.cache_file}")
            output.append(f"  Clear: config(action='clear-tracks')")
            output.append("")

            # Export Files
            cache_dir = get_cache_dir()
            if cache_dir.exists():
                export_files = list(cache_dir.glob("*.csv")) + list(cache_dir.glob("*.json"))
                # Don't count track_cache.json
                export_files = [f for f in export_files if f.name != "track_cache.json"]

                if export_files:
                    export_files = sorted(
                        export_files, key=lambda f: f.stat().st_mtime, reverse=True
                    )
                    total_size = sum(f.stat().st_size for f in export_files)
                    total_str = (
                        f"{total_size / 1024:.0f}KB"
                        if total_size < 1024 * 1024
                        else f"{total_size / (1024 * 1024):.1f}MB"
                    )
                    output.append(f"Export Files: {len(export_files)} files, {total_str}")

                    now = time.time()
                    for f in export_files[:10]:  # Show most recent 10
                        file_size = f.stat().st_size
                        age_days = (now - f.stat().st_mtime) / 86400

                        if file_size < 1024:
                            size_str = f"{file_size}B"
                        elif file_size < 1024 * 1024:
                            size_str = f"{file_size / 1024:.0f}KB"
                        else:
                            size_str = f"{file_size / (1024 * 1024):.1f}MB"

                        age_str = (
                            f"{age_days * 24:.0f}h ago" if age_days < 1 else f"{age_days:.0f}d ago"
                        )
                        output.append(f"  {f.name} ({size_str}, {age_str})")

                    if len(export_files) > 10:
                        output.append(f"  ... and {len(export_files) - 10} more")
                    output.append(f"  Clear: config(action='clear-exports')")
                else:
                    output.append("Export Files: None")
            else:
                output.append("Export Files: Cache directory doesn't exist yet")

            output.append("")

            # Audit Log
            log_path = audit_log.get_audit_log_path()
            if log_path.exists():
                log_size = log_path.stat().st_size
                if log_size < 1024:
                    log_size_str = f"{log_size}B"
                elif log_size < 1024 * 1024:
                    log_size_str = f"{log_size / 1024:.0f}KB"
                else:
                    log_size_str = f"{log_size / (1024 * 1024):.1f}MB"
                entries = audit_log.get_recent_entries(limit=5)
                output.append(f"Audit Log: {len(entries)}+ entries, {log_size_str}")
            else:
                output.append("Audit Log: Empty (no operations logged yet)")
            output.append(f"  Location: {log_path}")
            output.append(f"  View: config(action='audit-log')")
            output.append(f"  Clear: config(action='clear-audit-log')")
            output.append("")

            # Library Snapshots
            snap_dir = _get_snapshot_dir()
            baseline = sorted(snap_dir.glob("snapshot-*-baseline.json"))
            diff_files = sorted(snap_dir.glob("diff-*.json"), reverse=True)
            if baseline:
                output.append(f"Library Baseline: {baseline[-1].name}")
                output.append(f"  Diffs recorded: {len(diff_files)}")
            else:
                output.append("Library Baseline: None")
            output.append(f"  Diff/take: library(action='snapshot')")
            output.append(f"  Reset: library(action='snapshot', query='new')")
            output.append(f"  History: library(action='snapshot', query='history')")

            return "\n".join(output)

        # === AUTH (status / signin / logout / reset) ===
        if action in ("auth-status", "auth_status", "status", "signin", "login", "logout", "reset"):
            sub = "status" if action in ("auth-status", "auth_status", "status") else action
            return _auth_action(sub, confirm)

        # === UNKNOWN ACTION ===
        valid_actions = (
            "info, set-pref, list-storefronts, audit-log, clear-tracks, clear-exports, "
            "clear-audit-log, status, signin, logout, reset"
        )
        return f"Error: Unknown action '{action}'. Valid: {valid_actions}"

    except Exception as e:
        return f"Error: {str(e)}"


def _config_auth_status(mutation_status: "Optional[str]" = None) -> str:
    """Check if authentication tokens are valid and API is accessible.

    ``mutation_status`` (from ``amp_api.session_status()``) is rendered as a
    separate line when supplied. It matters because catalog adds, playlist edits,
    and ratings go through ``amp-api.music.apple.com`` with the harvested web
    token, NOT the ``api.music.apple.com`` read path tested below — so the two can
    disagree (reads fine, writes 401). The caller probes it once and passes it in.
    """
    dev_info = developer_token_info()
    user_present = has_user_token()

    status = []

    # Developer token. Two sources: a GENERATED (Apple Developer, 180-day) token
    # the user renews themselves, or the HARVESTED web-player token that the tool
    # auto-refreshes. Only the generated one needs a renewal nudge.
    if dev_info is not None and can_generate_developer_token():
        status.append(
            "Developer Token: OK (generated — auto-renews ≤30 days out, no action needed)"
        )
    elif dev_info is not None:
        try:
            days_left = (dev_info.get("expires", 0) - time.time()) / 86400
            days = round(days_left)
            if days_left < 0:
                status.append("Developer Token: EXPIRED — run `applemusic-mcp login --dev`")
            elif days_left <= 7:
                status.append(
                    f"Developer Token: ⚠️ EXPIRES IN {days} DAY(S) — "
                    "run `applemusic-mcp login --dev` now"
                )
            elif days_left <= 30:
                status.append(
                    f"Developer Token: expires in {days} days — "
                    "run `applemusic-mcp login --dev` soon"
                )
            else:
                status.append(f"Developer Token: OK ({days} days remaining, generated)")
        except Exception:
            status.append("Developer Token: ERROR reading token")
    elif has_any_developer_token():
        # No generated token, but a harvestable web-player token is available.
        status.append("Developer Token: OK (web player — auto-refreshes, no action needed)")
    else:
        status.append(
            "Developer Token: MISSING — run `applemusic-mcp login` (browser, no account) "
            "or `applemusic-mcp login --dev` (Apple Developer)"
        )

    # User token (media-user-token). Persists; re-auth = signin (browser) or authorize.
    if user_present:
        status.append(
            "Music User Token: OK (persists; re-auth with `applemusic-mcp login` if it fails)"
        )
    else:
        status.append(
            "Music User Token: MISSING — run `applemusic-mcp login` (browser) "
            "or `applemusic-mcp login --dev` (dev token)"
        )

    # Test API connection
    if has_any_developer_token() and user_present:
        try:
            headers = get_headers()
            response = requests.get(
                f"{BASE_URL}/me/library/playlists",
                headers=headers,
                params={"limit": 1},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                status.append("API Connection: OK")
            elif response.status_code in (401, 403):
                status.append(
                    "API Connection: UNAUTHORIZED — your session expired. Re-run "
                    "`applemusic-mcp login` (browser) or `applemusic-mcp login --dev` (dev token)."
                )
            elif response.status_code == 429:
                amp_api.note_status(429, amp_api.API)
                status.append(f"API Connection: RATE-LIMITED (429) — {_THROTTLED_REASON}")
            else:
                status.append(f"API Connection: FAILED ({response.status_code})")
        except Exception as e:
            status.append(f"API Connection: ERROR - {str(e)}")

    # Mutation path (catalog add, playlist edit, rate): amp-api + the harvested
    # web token. Reported separately because it can fail while the read path above
    # is fine — that mismatch is what makes "add works" claims untrustworthy.
    if mutation_status is not None:
        status.append(
            {
                "ok": "Web fallback writes (amp-api): OK",
                "expired": (
                    "Web fallback writes (amp-api): UNAUTHORIZED — the web-player "
                    "session expired. Re-run `applemusic-mcp login`."
                ),
                "throttled": (
                    f"Web fallback writes (amp-api): RATE-LIMITED (429) — {_THROTTLED_REASON}"
                ),
                "error": (
                    "Web fallback writes (amp-api): ERROR reaching amp-api "
                    "(check your connection)."
                ),
            }.get(mutation_status, f"Web fallback writes (amp-api): {mutation_status}")
        )

    return "\n".join(status)


# =============================================================================
# Library Snapshot Manager
# =============================================================================
# Stores one full baseline snapshot + lightweight diffs from baseline.
# The baseline persists forever. Diffs are tiny (just the changes).
# All accessed via library(action="snapshot|diff|history").

_DIFF_MAX_KEEP = 50


def _get_snapshot_dir() -> Path:
    """Get the snapshot storage directory."""
    snap_dir = paths.cache_dir() / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    return snap_dir


def _get_baseline() -> Optional[tuple[dict, Path]]:
    """Load the baseline snapshot."""
    snap_dir = _get_snapshot_dir()
    baselines = list(snap_dir.glob("snapshot-*-baseline.json"))
    if not baselines:
        return None
    path = sorted(baselines)[-1]  # most recent baseline
    try:
        return json.loads(path.read_text()), path
    except (json.JSONDecodeError, OSError):
        return None


def _save_baseline(snapshot: dict) -> Path:
    """Save a new baseline snapshot, removing any previous baselines."""
    snap_dir = _get_snapshot_dir()

    # Remove old baselines to prevent accumulation
    for old in snap_dir.glob("snapshot-*-baseline.json"):
        old.unlink()

    ts = time.strftime("%Y%m%d-%H%M%S")
    path = snap_dir / f"snapshot-{ts}-baseline.json"
    path.write_text(json.dumps(snapshot, indent=2, default=str))
    return path


def _save_diff(diff: dict) -> Path:
    """Save a diff from baseline. Rotates old diffs."""
    snap_dir = _get_snapshot_dir()
    ts = time.strftime("%Y%m%d-%H%M%S")
    path = snap_dir / f"diff-{ts}.json"
    path.write_text(json.dumps(diff, indent=2, default=str))

    # Rotate: keep last _DIFF_MAX_KEEP diffs
    diff_files = sorted(snap_dir.glob("diff-*.json"))
    if len(diff_files) > _DIFF_MAX_KEEP:
        for f in diff_files[: len(diff_files) - _DIFF_MAX_KEEP]:
            f.unlink()

    return path


def _format_snapshot_summary(snapshot: dict) -> list[str]:
    """Format a snapshot as human-readable lines."""
    playlist_count = len(snapshot.get("playlists", {}))
    total_tracks = sum(len(t) for t in snapshot.get("playlists", {}).values())
    pb = snapshot.get("playback", {})

    lines = [
        f"Library: {snapshot.get('track_count', '?')} tracks",
        f"Playlists: {playlist_count} ({total_tracks} total playlist tracks)",
        f"Player: {pb.get('player_state', '?')}, vol {pb.get('volume', '?')}, "
        f"shuffle {'on' if pb.get('shuffle') else 'off'}, repeat {pb.get('repeat', '?')}",
    ]
    if pb.get("current_track"):
        lines.append(f"Now playing: {pb['current_track']} - {pb.get('current_artist', '?')}")
    lines.append("")
    for name, tracks in sorted(snapshot.get("playlists", {}).items()):
        lines.append(f"  {name}: {len(tracks)} tracks")
    return lines


def _format_diff(diff: dict, reference: str = "baseline") -> list[str]:
    """Format a diff as human-readable lines."""
    if diff.get("is_clean"):
        pb_note = ""
        if diff.get("playback_changes"):
            parts = [
                f"{k}: {v['before']} -> {v['after']}" for k, v in diff["playback_changes"].items()
            ]
            pb_note = f" (playback: {', '.join(parts)})"
        return [f"No library changes since {reference}.{pb_note}"]

    lines = []
    if diff.get("track_count_change"):
        sign = "+" if diff["track_count_change"] > 0 else ""
        lines.append(f"Library tracks: {sign}{diff['track_count_change']}")
    if diff.get("playback_changes"):
        for k, v in diff["playback_changes"].items():
            lines.append(f"  {k}: {v['before']} -> {v['after']}")
    if diff.get("playlists_added"):
        lines.append(f"Playlists added: {', '.join(diff['playlists_added'])}")
    if diff.get("playlists_removed"):
        lines.append(f"Playlists removed: {', '.join(diff['playlists_removed'])}")
    if diff.get("playlists_changed"):
        for name, changes in diff["playlists_changed"].items():
            if changes.get("added"):
                lines.append(f"  {name}: +{len(changes['added'])} tracks")
                for t in changes["added"][:5]:
                    lines.append(f"    + {t}")
                if len(changes["added"]) > 5:
                    lines.append(f"    ... and {len(changes['added']) - 5} more")
            if changes.get("removed"):
                lines.append(f"  {name}: -{len(changes['removed'])} tracks")
                for t in changes["removed"][:5]:
                    lines.append(f"    - {t}")
                if len(changes["removed"]) > 5:
                    lines.append(f"    ... and {len(changes['removed']) - 5} more")
    return lines


def _library_snapshot_default() -> str:
    """Default snapshot action: diff from baseline, or take baseline if none exists."""
    existing = _get_baseline()

    if not existing:
        # No baseline — take one
        return _library_snapshot_new()

    # Diff from baseline
    baseline_data, baseline_path = existing

    ok, current = asc.library_snapshot()
    if not ok:
        return f"Error: Failed to read current state: {current.get('error', 'unknown')}"

    diff = asc.library_diff(baseline_data, current)

    output = [f"=== Library Snapshot (vs {baseline_path.name}) ===", ""]
    output.extend(_format_diff(diff, baseline_path.name))
    output.append("")
    output.extend(_format_snapshot_summary(current))
    output.append("")
    output.append("Reset baseline: library(action='snapshot', query='new')")
    output.append("View history: library(action='snapshot', query='history')")
    return "\n".join(output)


def _library_snapshot_new() -> str:
    """Take a new baseline snapshot."""
    ok, snapshot = asc.library_snapshot()
    if not ok:
        return f"Error: Failed to take snapshot: {snapshot.get('error', 'unknown')}"

    existing = _get_baseline()
    if existing:
        baseline_data, baseline_path = existing
        diff = asc.library_diff(baseline_data, snapshot)
        if not diff["is_clean"]:
            diff["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            diff["from_baseline"] = baseline_path.name
            _save_diff(diff)

    path = _save_baseline(snapshot)
    output = [
        f"=== {'New' if existing else 'Initial'} Library Baseline ===",
        f"Saved: {path.name}",
        "",
    ]
    output.extend(_format_snapshot_summary(snapshot))
    return "\n".join(output)


def _library_history() -> str:
    """Show history of library changes (saved diffs from baseline)."""
    snap_dir = _get_snapshot_dir()
    baseline = _get_baseline()
    diff_files = sorted(snap_dir.glob("diff-*.json"), reverse=True)

    output = ["=== Library History ===", ""]

    if baseline:
        _, baseline_path = baseline
        size = baseline_path.stat().st_size
        size_str = f"{size / 1024:.0f}KB" if size >= 1024 else f"{size}B"
        output.append(f"Baseline: {baseline_path.name} ({size_str})")
    else:
        output.append("Baseline: None — take one with library(action='snapshot')")

    if not diff_files:
        output.append("No changes recorded yet.")
        return "\n".join(output)

    output.append(f"Changes recorded: {len(diff_files)}")
    output.append("")

    for f in diff_files[:20]:
        try:
            diff = json.loads(f.read_text())
            # Build one-line summary
            parts = []
            if diff.get("track_count_change"):
                parts.append(
                    f"tracks {'+' if diff['track_count_change'] > 0 else ''}{diff['track_count_change']}"
                )
            if diff.get("playlists_added"):
                parts.append(f"+{len(diff['playlists_added'])} playlists")
            if diff.get("playlists_removed"):
                parts.append(f"-{len(diff['playlists_removed'])} playlists")
            if diff.get("playlists_changed"):
                parts.append(f"{len(diff['playlists_changed'])} playlists modified")
            summary = ", ".join(parts) if parts else "no library changes"
            ts = diff.get("timestamp", f.stem.replace("diff-", ""))
            output.append(f"  {ts}: {summary}")
        except (json.JSONDecodeError, OSError):
            output.append(f"  {f.name}: (unreadable)")

    return "\n".join(output)


def _library_snapshot_list() -> str:
    """List all saved snapshot and diff files."""
    snap_dir = _get_snapshot_dir()
    baselines = sorted(snap_dir.glob("snapshot-*-baseline.json"), reverse=True)
    diffs = sorted(snap_dir.glob("diff-*.json"), reverse=True)

    if not baselines and not diffs:
        return "No snapshots saved yet. Take one: library(action='snapshot')"

    def _size_str(path: Path) -> str:
        size = path.stat().st_size
        if size < 1024:
            return f"{size}B"
        elif size < 1024 * 1024:
            return f"{size / 1024:.0f}KB"
        return f"{size / (1024 * 1024):.1f}MB"

    output = ["=== Snapshot Files ===", ""]
    for b in baselines:
        output.append(f"  {b.name} ({_size_str(b)}) [BASELINE]")
    for d in diffs:
        output.append(f"  {d.name} ({_size_str(d)})")

    output.append("")
    output.append(f"Location: {snap_dir}")
    output.append("Delete: library(action='snapshot', query='delete FILENAME')")
    return "\n".join(output)


def _library_snapshot_delete(filename: str) -> str:
    """Delete a specific snapshot or diff file."""
    if not filename:
        return "Error: provide a filename. See library(action='snapshot', query='list')"

    # Sanitize: strip path separators to prevent directory traversal
    safe_name = Path(filename).name
    if not safe_name:
        return f"Error: Invalid filename: {filename}"

    snap_dir = _get_snapshot_dir()
    path = snap_dir / safe_name
    if not path.exists():
        path = snap_dir / f"{safe_name}.json"
    if not path.exists():
        return f"Error: File not found: {filename}"

    if "-baseline" in path.name:
        return "Error: Cannot delete baseline. Use query='new' to replace it instead."

    path.unlink()
    return f"Deleted: {path.name}"


# =============================================================================
# Auth — conversational sign-in / status / switch-account (no terminal needed)
# =============================================================================
# Local stdio MCP servers can't use Claude Code's native /mcp OAuth chip (that's
# for remote HTTP servers), so the idiomatic "smooth auth" is a tool the
# assistant drives: check status, sign in, switch accounts, reset.


def _clear_credentials(*keys: str) -> tuple[list[str], list[str]]:
    """Forget the named SECRET keys (token names, no .json) from BOTH the keychain
    and disk. Returns (removed, failed) — ``failed`` lists secrets that were
    present but couldn't be fully cleared (e.g. a locked keychain), so logout/
    reset never report success while a credential survives."""
    removed: list[str] = []
    failed: list[str] = []
    for key in keys:
        present = secret_get(key) is not None
        cleared = secret_delete(key)
        if not cleared:
            failed.append(key)
        elif present:
            removed.append(key)
    return removed, failed


def _auth_action(action: str = "status", confirm: bool = False) -> str:
    """Auth management, exposed through ``config`` (status/signin/logout/reset)."""
    action = action.lower().strip().replace("-", "_")

    if action in ("status", "info"):
        mode = (get_user_preferences().get("mode") or "auto").lower()
        # The "add/playlist/rate work" claim must be backed by the SAME path those
        # operations use (amp-api + web token), not just token presence — otherwise
        # status can promise writes that 401. Probe it once; pass it to the body
        # renderer and use it for the verdict.
        tokens_present = has_any_developer_token() and has_user_token()
        # APPLEMUSIC_FORCE_TOKENLESS disables the API write path regardless of
        # tokens. It's a test flag that's easy to leave set, so never green-lit.
        forced = _forced_tokenless()
        # The verdict must reflect the rail writes ACTUALLY take, not just the
        # web-session probe: on macOS writes go native (Music.app), so a stale web
        # session must not be reported as "your writes are broken."
        rail = _write_rail("add")
        mut = amp_api.session_status() if (tokens_present and not forced) else None
        body = _config_auth_status(mut)
        if forced:
            body = f"⚠️ {_FORCED_TOKENLESS_MSG}\n\n{body}"

        if forced:
            nxt = (
                "⚠️ API catalog/library adds are DISABLED — APPLEMUSIC_FORCE_TOKENLESS=1 "
                "is set; unset it and restart the server. (On macOS, local Music.app "
                "playlist edits and ratings still work; reads still work.)"
            )
        elif rail == "native":
            # macOS: playlist & library edits and ratings run locally through
            # Music.app, independent of the web session. Catalog add still needs API.
            nxt = (
                "✅ Ready — on macOS, playlist & library edits and ratings run locally "
                "through Music.app."
            )
            if not _can_use_library_api():
                nxt += " Adding catalog tracks needs sign-in: config(action='signin')."
            elif mut and mut != "ok":
                nxt += " (Web player session looks degraded; playback/queue may need re-auth.)"
        elif rail == "sanctioned":
            # off-macOS with a developer token: writes go through the official API.
            nxt = "✅ Ready — writes go through the Apple Music API (developer token)."
        elif not tokens_present:
            nxt = "⚠️ Not signed in yet — run config(action='signin') to finish setup."
        elif mut == "ok":
            nxt = "✅ Ready — catalog, playlists, add, and rate all work."
        elif mut == "throttled":
            nxt = f"⚠️ Rate-limited (429) right now — auth looks fine. {_THROTTLED_REASON}"
        elif mut == "expired":
            nxt = (
                "⚠️ Reads may work, but add/playlist/rate are unauthorized — the "
                "web-player session expired. Re-run config(action='signin')."
            )
        else:
            nxt = (
                "⚠️ Couldn't confirm the add/playlist/rate path (amp-api unreachable). "
                "Check your connection, then retry."
            )
        # Show which rail writes will actually take (independent of the playback mode).
        if forced:
            write_rail = (
                f"{_RAIL_LABELS.get(rail, 'unknown')} for local edits; "
                "API catalog/library add DISABLED by APPLEMUSIC_FORCE_TOKENLESS"
            )
        else:
            write_rail = _RAIL_LABELS.get(rail, "unknown")
        # Show the engines `mode` resolves to, so the user can see what auto picks
        # (e.g. playback=native, queue=safari on macOS) and where playback will land.
        engines = f"Engines: playback={_playback_engine()}, queue={_queue_engine()}"
        perms = "\n".join(macperms.report_lines(capabilities.current(), "your MCP client app"))
        perms = f"\n{perms}\n" if perms else ""
        return f"{body}\nMode: {mode}\n{engines}\nWrites: {write_rail}\n{perms}\n{nxt}"

    if action in ("signin", "login"):
        if not capabilities.current().web:
            return (
                capabilities.denied_message("Signing in from the assistant", "web")
                + " Or run `applemusic-mcp login` in a terminal."
            )
        # macOS default: harvest the token from a signed-in Safari (zero-install) —
        # the same default as the CLI `login`. Only fall back to Chrome (with
        # guidance), and only try Chrome at all when Playwright is actually present.
        if APPLESCRIPT_AVAILABLE:
            from . import safari
            from .auth import save_user_token

            try:
                ok, res = safari.media_user_token()
            except Exception as exc:  # noqa: BLE001
                ok, res = False, str(exc)
            if ok:
                save_user_token(res)
                return (
                    "✓ Signed in via Safari — no Chrome needed. Playback uses Music.app; "
                    "for the cross-platform Chrome web player, "
                    "`uvx --with 'applemusic-mcp[browser]' applemusic-mcp serve` in your MCP client's command (or `pip install 'applemusic-mcp[browser]'`)."
                )
            from . import browser

            if not browser.is_available():
                return (
                    f"{res}\n\nTo finish on macOS without Chrome: enable Safari → Settings → "
                    'Advanced → "Show features for web developers", then Develop → "Allow '
                    'JavaScript from Apple Events", sign into Apple Music at music.apple.com '
                    "in Safari, and ask me to sign in again. Or install the Chrome web "
                    "player: `uvx --with 'applemusic-mcp[browser]' applemusic-mcp serve` in your MCP client's command (or `pip install 'applemusic-mcp[browser]'`), then ask again."
                )
            # Chrome/Playwright is installed — fall through to the Chrome flow.

        from . import browser

        try:
            ok, msg = browser.signin_interactive()
        except Exception as exc:  # noqa: BLE001
            return f"Error: {exc}"
        if ok:
            return f"✓ {msg}"
        if msg == "still-waiting":
            return (
                "A Chrome window is open on music.apple.com — finish signing in "
                "(Apple ID + 2FA), then run config(action='signin') again and I'll capture "
                "your session."
            )
        return (
            f"Error: {msg}\n\nBrowser sign-in needs Google Chrome installed (for "
            "full-length playback) and a desktop session — not a headless server. "
            "The browser engine downloads itself automatically on first use."
        )

    if action == "logout":
        if not confirm:
            return (
                "This signs you out: it clears your Apple Music user token and the browser "
                "session (your library and playlists are untouched). Afterwards, run "
                "config(action='signin') to sign back in — with a different account if you "
                "like. To proceed, call config(action='logout', confirm=True)."
            )
        removed, failed = _clear_credentials("music_user_token", "harvested_token")
        from . import browser

        browser.clear_session()
        audit_log.log_action("logout", {"removed": removed, "failed": failed})
        if failed:
            return (
                f"⚠️ Partly signed out — couldn't clear {', '.join(failed)} "
                "(keychain may be locked). Unlock it and try again."
            )
        return (
            "✓ Signed out — user token and browser session cleared. Run "
            "config(action='signin') to sign in (you can switch accounts now)."
        )

    if action == "reset":
        if not confirm:
            return (
                "This wipes ALL credentials: developer token, config.json, user token, web "
                "token, and the browser session. Your downloaded .p8 key file is left in "
                "place. Use it for a clean slate, or to drop an Apple Developer token and "
                "fall back to the free web path. To proceed, call "
                "config(action='reset', confirm=True)."
            )
        removed, failed = _clear_credentials(
            "developer_token", "music_user_token", "harvested_token"
        )
        # config.json is plain config (team_id/key_id/prefs), not a keychain secret.
        cfg_file = get_config_dir() / "config.json"
        if cfg_file.exists():
            try:
                cfg_file.unlink()
                removed.append("config.json")
            except OSError:
                failed.append("config.json")
        from . import browser

        browser.clear_session()
        audit_log.log_action("reset", {"removed": removed, "failed": failed})
        if failed:
            return (
                f"⚠️ Partial reset — couldn't clear {', '.join(failed)} "
                "(keychain may be locked). Unlock it and try again."
            )
        return (
            "✓ Reset complete. Run config(action='signin') for the free web path, or set up an "
            "Apple Developer token with `applemusic-mcp login --dev`."
        )

    return f"Unknown action: {action}. Use: status, signin, logout, reset"


# =============================================================================
# Up Next / play queue (browser web player — cross-platform)
# =============================================================================
# The personal playback queue is MusicKit-instance state (no REST endpoint), so
# these route through the browser engine that drives the web player's MusicKit.
# Cross-platform; needs a signed-in browser session (`applemusic-mcp login`).


def _queue_resolve_catalog_id(track: str, artist: str = "") -> Optional[str]:
    """Resolve a track param to a catalog song id: a bare catalog id passes
    through; a name is resolved via catalog search.

    Fetches several candidates and requires the title to correspond, rather than
    trusting the search's first row — the same guard the playlist add needed after
    `search_library_songs("Yesterday", limit=1)` turned out to return "Renaissance
    Fair" by The Byrds. Queueing the wrong song is recoverable where adding it to a
    playlist is not, but it is the same silent-wrong-data shape either way."""
    t = (track or "").strip()
    if not t:
        return None
    if t.isdigit():
        return t
    songs = _search_or_empty(amp_api.search_catalog_songs, f"{t} {artist}".strip(), 5)
    pick, _conf = _pick_resolved_song(songs, t, artist)
    return pick["id"] if pick else None


def _format_queue(data: dict, limit: Optional[int] = None) -> str:
    items = data.get("items", [])
    autoplay = " · autoplay on" if data.get("autoplay") else ""
    if not items:
        return f"Up Next is empty{autoplay}"
    pos = data.get("position", -1)
    # When limited, center the window on the current item so the relevant part of a
    # long queue shows (the thing just played/jumped to, plus what's coming).
    shown = items
    if limit is not None and len(items) > limit:
        start = max(0, pos)
        shown = items[start : start + limit]
        more = len(items) - len(shown)
        head = f"Up Next ({len(items)} item(s){autoplay}; showing {len(shown)}, +{more} more):"
    else:
        head = f"Up Next ({len(items)} item(s){autoplay}):"
    lines = [head]
    for it in shown:
        marker = "▶ " if it["index"] == pos else "  "
        artist = f" — {it['artist']}" if it.get("artist") else ""
        lines.append(f"{marker}{it['index']}. {it['name']}{artist}")
    return "\n".join(lines)


def _queue_failed(msg: str) -> str:
    """A failed queue call, with the way to play the same songs without a web player."""
    out = f"Error: {msg}"
    if APPLESCRIPT_AVAILABLE:
        out += (
            "\n\nThe Music app can play these without a web player: put them in a playlist with "
            "playlist(action='create') and playlist(action='add'), then "
            "playback(action='play', playlist=..., engine='native'). Songs not in the library "
            "need auto_add=True, which adds them to it."
        )
    return out


def _queue_after(wp, header: str, top_n: int = 6) -> str:
    """After a queue mutation, append the resulting Up Next (windowed to top_n) so
    the caller sees the effect without a follow-up `list` call. ``wp`` is the
    resolved web-player module (safari_player or browser)."""
    ok, data = wp.queue_list()
    if not ok or not isinstance(data, dict):
        return header
    return f"{header}\n\n{_format_queue(data, limit=top_n)}"


def _queue_current_name(wp) -> str:
    """Name of the now-current Up Next item (the thing a jump landed on), or ''."""
    ok, data = wp.queue_list()
    if not ok or not isinstance(data, dict):
        return ""
    pos = data.get("position", -1)
    for it in data.get("items", []):
        if it.get("index") == pos:
            artist = f" — {it['artist']}" if it.get("artist") else ""
            return f"{it.get('name', '')}{artist}"
    return ""


@_tool(
    annotations=ToolAnnotations(
        title="Up Next queue", readOnlyHint=False, destructiveHint=False, openWorldHint=True
    )
)
def queue(
    action: str = "list",
    track: str = "",
    artist: str = "",
    index: int = -1,
    enabled: Optional[bool] = None,
    engine: str = "",
) -> str:
    """The Up Next play queue — the web player's own MusicKit state (the same Up Next
    you see in the player). It runs on a web engine: Safari on macOS (no Chrome
    needed) or Chrome elsewhere, picked by your `mode` (auto/safari/chrome) or a
    per-call `engine=` ('safari' | 'chrome'). Using the queue makes it the active
    playback engine, so transport controls reach it. Native (Music.app) mode has no
    Up Next — set mode to safari/chrome or pass engine='safari'.

    Actions:
    - `list` — show Up Next (▶ marks the current item; indices are 0-based)
    - `set` — replace the whole queue in order, one call (`track`=comma/newline-separated ids or names)
    - `play_next` — insert a track right after the current one (`track`=name or catalog id, optional `artist`)
    - `play_last` — append a track to the end of Up Next
    - `remove` — remove the item at `index` (can't remove the currently-playing item — jump away first)
    - `clear` — empty the queue
    - `jump` — jump playback to a track: by `track` (name or catalog id — drift-proof, preferred since Up Next auto-advances) or by `index`
    - `autoplay` — set Autoplay (∞: keep playing similar music when the queue ends); pass `enabled=true` or `enabled=false` (required)
    """
    action = action.lower().strip().replace("-", "_")

    eng = _queue_engine(engine)
    if eng == "none":
        return "Error: " + _no_player_msg(engine, for_queue=True)
    wp = _web_player(eng)

    if action in ("list", "show", "up_next"):
        ok, data = wp.queue_list()
        return _format_queue(data) if ok else f"Error: {data}"
    if action == "set":
        raw = [t.strip() for t in re.split(r"[,\n]", track) if t.strip()]
        if not raw:
            return "Error: set needs track=comma/newline-separated ids or names"
        ids: list[str] = []
        misses: list[str] = []
        for t in raw:
            cid = _queue_resolve_catalog_id(t, artist)
            (ids.append(cid) if cid else misses.append(t))
        if not ids:
            return _catalog_miss_reason(
                f"Error: none of those resolved to catalog tracks: {', '.join(misses)}"
            )
        ok, msg = wp.queue_set(ids)
        if not ok:
            return _queue_failed(msg)
        if misses:
            msg += f" (skipped, not found: {', '.join(misses)})"
        _set_active_playback(eng)
        return _queue_after(wp, msg)
    if action in ("play_next", "play_last"):
        cid = _queue_resolve_catalog_id(track, artist)
        if not cid:
            return _catalog_miss_reason(f"Error: '{track}' not found in catalog")
        ok, msg = wp.queue_play_next(cid) if action == "play_next" else wp.queue_play_later(cid)
        if not ok:
            return _queue_failed(msg)
        _set_active_playback(eng)
        return _queue_after(wp, msg)
    if action == "remove":
        if index < 0:
            return "Error: index required (0-based) for remove"
        ok, msg = wp.queue_remove(index)
        return _queue_after(wp, msg) if ok else f"Error: {msg}"
    if action == "clear":
        ok, msg = wp.queue_clear()
        return _queue_after(wp, msg) if ok else f"Error: {msg}"
    if action == "jump":
        # Prefer jump-by-track (name or catalog id): the Up Next auto-advances in
        # real time, so an index captured a moment ago can land on the wrong track.
        # Targeting by id is drift-proof.
        if track:
            cid = _queue_resolve_catalog_id(track, artist)
            if not cid:
                return _catalog_miss_reason(f"Error: '{track}' not found to jump to")
            ok, msg = wp.queue_jump_id(cid)
        elif index >= 0:
            ok, msg = wp.queue_jump(index)
        else:
            return "Error: jump needs index (0-based) or track (name/catalog id — drift-proof)"
        if not ok:
            return f"Error: {msg}"
        _set_active_playback(eng)
        name = _queue_current_name(wp)
        header = f"Jumped to: {name}" if name else msg
        return _queue_after(wp, header)
    if action == "autoplay":
        if enabled is None:
            return "Error: autoplay needs enabled=true or enabled=false"
        # autoplayEnabled is the player's OWN state — set it directly, don't shadow it
        # in our config. `queue list` reports the current value (read), this sets it.
        ok, msg = wp.queue_autoplay(enabled)
        return _queue_after(wp, msg) if ok else f"Error: {msg}"
    return (
        f"Unknown action: {action}. Use: list, set, play_next, play_last, remove, clear, jump, "
        "autoplay"
    )


# =============================================================================
# Playback transport (cross-platform — browser web player or native Music.app)
# =============================================================================
# Registered unconditionally so non-macOS clients get it too. play/control/
# now_playing/settings run through the web player or, on macOS, the local
# Music.app — chosen by the `mode` preference (auto/native/web) or a per-call
# engine= override. reveal/airplay are macOS-only and gated at runtime.

_PLAYBACK_NEEDS_BROWSER = (
    "Native (Music.app) playback needs macOS, and this host isn't macOS. "
    'Set the web engine — config(action="set-pref", preference="mode", string_value="web") '
    "— and run `applemusic-mcp login`, or pass engine='web' for this one call."
)


@_tool(
    annotations=ToolAnnotations(
        title="Playback transport", readOnlyHint=False, destructiveHint=False, openWorldHint=True
    )
)
def playback(
    action: str = "now_playing",
    # play params
    track: str = "",
    playlist: str = "",
    album: str = "",
    artist: str = "",
    url: str = "",
    shuffle: bool = False,
    reveal: Optional[bool] = None,
    add_to_library: bool = False,
    # control params
    control: str = "",
    seconds: float = 0,
    # settings params
    volume: int = -1,
    shuffle_mode: str = "",
    repeat: str = "",
    # reveal params
    track_name: str = "",
    # airplay params
    device_name: str = "",
    # engine override (one call only)
    engine: str = "",
) -> str:
    """Playback transport. play/control/now_playing/settings run on the engine the
    `mode` preference resolves to — native Music.app (macOS), the Safari web player
    (macOS), or the Chrome web player (any OS). Override it for ONE call with
    `engine=`: 'native', 'safari', 'chrome', 'web' (the web engine — Safari on macOS,
    Chrome off-mac), or 'auto'. control/now_playing follow whichever engine is
    actively playing (so after a Safari queue, pause/next reach Safari). Safari needs
    a signed-in Safari + "Allow JavaScript from Apple Events"; Chrome needs a
    signed-in Chrome (`applemusic-mcp login`) + a desktop session. reveal and airplay
    are macOS-only. For the Up Next queue, use the separate `queue` tool.
    Actions: play, control, now_playing, settings, reveal, airplay."""
    action = action.lower().strip().replace("-", "_")

    # Resolve the engine: native | safari | chrome | none. `play` uses the play
    # resolver; control/now_playing/settings/reveal follow the ACTIVE engine (so a
    # Safari-queued session is the one you control) unless this call overrides it.
    override = engine.strip()
    if override and override.lower() not in (
        "native",
        "safari",
        "chrome",
        "web",
        "browser",
        "auto",
        "api",
    ):
        return f"Error: engine must be one of native, safari, chrome, web, auto (got {engine!r})"
    eng = _playback_engine(override) if (action == "play" or override) else _get_active_playback()

    if action == "play":
        if eng == "none":
            return "Error: " + _no_player_msg(override)
        if eng == "native":
            if not APPLESCRIPT_AVAILABLE:
                return _PLAYBACK_NEEDS_BROWSER
            res = _playback_play(
                track, playlist, album, artist, shuffle, reveal, add_to_library, url
            )
            _set_active_playback("native")
            return res
        res = _browser_play(_web_player(eng), track, artist, url, playlist, album, shuffle)
        if not res.startswith("Error"):
            _set_active_playback(eng)
        return res
    elif action == "control":
        if not control:
            return "Error: control param required. Use: play, pause, stop, next, previous, seek"
        if eng == "none":
            return "Error: " + _no_player_msg(override)
        if eng == "native":
            if not APPLESCRIPT_AVAILABLE:
                return _PLAYBACK_NEEDS_BROWSER
            msg = _playback_control(control, seconds)
            if msg.startswith("Error"):
                return msg
        else:
            ok, msg = _web_player(eng).playback_control(control, seconds)
            if not ok:
                return f"Error: {msg}"
        # Return the resulting now-playing so the caller doesn't need a follow-up
        # now_playing call after a play/pause/next/seek.
        return f"{msg}\n\n{playback(action='now_playing', engine=engine)}"
    elif action == "now_playing":
        # PRIMARY = full state of the active engine (native keeps its rich detail:
        # state / progress). Then surface any OTHER engine that's also playing, so a
        # split is visible, with a hint to drive a specific one. Peeks never launch an
        # engine — they only read one already running.
        from . import browser, safari_player

        _ENGINE_LABELS = {"native": "Music.app", "safari": "Safari", "chrome": "Chrome web player"}

        def _peek(key):  # no-launch read of a non-active engine
            if key == "native":
                return asc.now_playing_if_running() if APPLESCRIPT_AVAILABLE else None
            if not capabilities.current().web:
                return None  # below web, never touch Safari or Chrome, even to read
            if key == "safari":
                return safari_player.now_playing_if_running()
            if key == "chrome":
                return browser.now_playing_if_running()
            return None

        def _compact(label, np):
            st = f" [{np.get('state')}]" if np.get("state") else ""
            artist = f" — {np.get('artist')}" if np.get("artist") else ""
            album = f" ({np.get('album')})" if np.get("album") else ""
            pos, dur = np.get("position"), np.get("duration")
            prog = ""
            if isinstance(pos, (int, float)) and isinstance(dur, (int, float)) and dur:
                prog = f" {int(pos) // 60}:{int(pos) % 60:02d}/{int(dur) // 60}:{int(dur) % 60:02d}"
            return f"{label}{st}: {np.get('name')}{artist}{album}{prog}"

        # Primary line for the active engine.
        if eng == "native":
            if not APPLESCRIPT_AVAILABLE:
                return _PLAYBACK_NEEDS_BROWSER
            primary = _playback_now_playing()  # rich: state / track / artist / album / position
        elif eng in ("safari", "chrome"):
            np = _web_player(eng).now_playing()
            primary = (
                _compact(_ENGINE_LABELS[eng], np)
                if np
                else f"Nothing playing ({_ENGINE_LABELS[eng]})"
            )
        else:  # none — no player resolved (e.g. api mode)
            primary = _no_player_msg(override)

        # Other engines also playing (peek-only), so a split is visible.
        others = []
        for key in ["native", "safari", "chrome"]:
            if key == eng:
                continue
            np = _peek(key)
            if np and np.get("name"):
                others.append(f"  also on {_compact(_ENGINE_LABELS[key], np)}")

        out = primary
        if others:
            out += "\n\nOther engines also playing:\n" + "\n".join(others)
            out += "\n(pass engine='native' | 'safari' | 'chrome' to control a specific one)"
        tabs = (
            safari_player.music_tab_count()
            if eng == "safari" and APPLESCRIPT_AVAILABLE and capabilities.current().web
            else 0
        )
        if tabs > 1:
            out += f"\n\nℹ️ {tabs} Apple Music tabs are open in Safari — driving a consistent one."
        return out
    elif action == "settings":
        if eng in ("safari", "chrome"):
            shuffle_b = (
                {"on": True, "off": False}.get(shuffle_mode.lower()) if shuffle_mode else None
            )
            repeat_v = repeat.lower() if repeat else None
            ok, msg = _web_player(eng).browser_settings(volume, shuffle_b, repeat_v)
            return msg if ok else f"Error: {msg}"
        if not APPLESCRIPT_AVAILABLE:
            return _PLAYBACK_NEEDS_BROWSER
        return _playback_settings(volume, shuffle_mode, repeat)
    elif action == "reveal":
        name = track_name or track
        if not name and not url:
            return "Error: track_name, track, or url required for reveal action"
        if eng in ("safari", "chrome"):
            target = url
            if not target:
                resolved = _resolve_catalog_track_itunes(name, artist)
                if not resolved:
                    return f"Error: '{name}' not found in catalog"
                target = resolved["url"]
            ok, msg = _web_player(eng).reveal_url(target)
            return msg if ok else f"Error: {msg}"
        if err := _macos_only("reveal"):
            return err
        return _playback_reveal(name, artist)
    elif action == "airplay":
        if err := _macos_only("airplay"):
            return err
        return _playback_airplay(device_name)
    else:
        return (
            f"Unknown action: {action}. Use: play, control, now_playing, settings, reveal, airplay"
        )


# =============================================================================
# AppleScript-powered tools (macOS only)
# =============================================================================
# These tools provide capabilities not available through the REST API:
# - Playback control (play, pause, skip)
# - Delete tracks from playlists
# - Delete playlists
# - Volume and shuffle control
# - Get currently playing track


def _catalog_song_name(song_id: str) -> str:
    """Look up a catalog song's display name by id (for deep-link row
    matching). Returns "" if the lookup fails — callers treat that as
    'no name hint' and fall back to the highlighted-row strategy."""
    try:
        response = requests.get(
            f"{BASE_URL}/catalog/{get_storefront()}/songs/{song_id}",
            headers=get_headers(),
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code == 200:
            data = response.json().get("data", [])
            if data:
                return data[0].get("attributes", {}).get("name", "") or ""
    except Exception:
        pass
    return ""


def _convert_song_url_to_album(url: str) -> Optional[str]:
    """Convert a /song/ URL to /album/?i= format via Apple Music API.

    Extracts the song ID from the URL, looks up its album via API,
    and returns an album URL with ?i=songId. Returns None if the API
    is unavailable or the lookup fails.
    """
    match = re.search(r"/song/[^/]*/(\d+)", url)
    if not match:
        return None
    song_id = match.group(1)

    try:
        headers = get_headers()
        sf = get_storefront()
        response = requests.get(
            f"{BASE_URL}/catalog/{sf}/songs/{song_id}",
            headers=headers,
            params={"include": "albums"},
            timeout=REQUEST_TIMEOUT,
        )
        if response.status_code != 200:
            return None
        data = response.json().get("data", [])
        if not data:
            return None
        # Get album from relationships
        albums = data[0].get("relationships", {}).get("albums", {}).get("data", [])
        if not albums:
            return None
        album_id = albums[0].get("id")
        album_name = data[0].get("attributes", {}).get("albumName", "album")
        if album_id:
            # Construct album URL with ?i= for the specific song
            album_slug = re.sub(r"[^a-z0-9]+", "-", album_name.lower()).strip("-")
            return f"https://music.apple.com/{sf}/album/{album_slug}/{album_id}?i={song_id}"
    except Exception:
        pass
    return None


def _try_ui_catalog_play(
    track_name: str,
    track_artist: str,
    source_label: str = "ui_catalog",
    prefix: str = "[UI Catalog]",
) -> tuple[bool, Optional[str]]:
    """Try to play a catalog track via Music.app UI automation.

    Centralizes the APPLESCRIPT_AVAILABLE gating, audit logging, and
    success-message formatting that was previously duplicated across
    three call sites in this function.

    Returns:
        (True, formatted_message) on success.
        (False, raw_error_message) on UI failure (caller can choose
            whether to surface the failure inline or fall through).
        (False, None) when APPLESCRIPT_AVAILABLE is False — caller
            should fall through to the next path.
    """
    if not APPLESCRIPT_AVAILABLE:
        return False, None
    ui_query = f"{track_name} {track_artist}".strip()
    ok, msg = asc.ui_play_result_by_query(ui_query)
    if ok:
        audit_log.log_action(
            "play_track",
            {"track": track_name, "artist": track_artist, "source": source_label},
        )
        return True, f"{prefix} {msg}"
    return False, msg


def _catalog_miss_play(name: str, artist: str, url: str, reveal: bool) -> str:
    """A catalog item isn't in the library and the UI-search play didn't take.
    Play it natively in Music.app by deep-linking the URL and driving the UI
    (the fixed CoreGraphics click for the album/playlist Play button, or a
    name-matched double-click for a specific ?i= track). No library changes;
    reveal=True just opens the page for a manual click.

    If native UI play fails and playback isn't pinned to ``native``, fall
    back to the browser web player (now full-DRM) rather than dead-ending —
    a pinned-``native`` user explicitly opted out of the browser, so they
    get the actionable message instead."""
    if reveal and url:
        success, _ = asc.open_catalog_song(url)
        if success:
            return f"[Catalog] Opened: {name} by {artist} (click play)"
    if not url:
        return f"[Catalog] Found {name} by {artist}."

    ok, msg = asc.open_catalog_and_play(url, track_name=name)
    if ok:
        audit_log.log_action("play_track", {"track": name, "artist": artist, "source": "deep_link"})
        return f"[Catalog] {msg}"

    # Native UI play failed (commonly: Accessibility not granted, or a Music
    # layout this build doesn't match). In auto/browser playback, the browser
    # web player is a working fallback; pinned-native opted out of it.
    pinned_native = _mode_pinned_native()
    lvl = capabilities.current()
    if not pinned_native and has_user_token() and lvl.web:
        bmsg = _browser_play(_web_player(_playback_engine("web")), url=url)
        if not bmsg.startswith("Error"):
            return f"[Catalog→Browser] {bmsg}"
    if lvl.explicit and not lvl.ui:
        # Refused by the level, not by macOS: granting Accessibility wouldn't help.
        return f"[Catalog] Found {name} by {artist}. {msg}"

    return (
        f"[Catalog] Found {name} by {artist} — couldn't auto-play it in Music. "
        "Grant Accessibility (System Settings → Privacy & Security → Accessibility) "
        "for your terminal/MCP host, "
        + (
            "or play in the web player: set mode=web, or pass engine='web' for this call."
            if has_user_token()
            else "or run `login` to play in the web player (needs an Apple Music subscription)."
        )
    )


_PLAYLIST_LINK_RE = re.compile(r"/playlist/(?:[^/?#]+/)?((?:pl|p)\.[A-Za-z0-9._-]+)")


def _library_playlist_for_link(url: str) -> Optional[str]:
    """The library playlist's name for a playlist link, when it's in the library.

    A ``p.`` link is a library playlist; a ``pl.`` link is a catalog playlist,
    which is in the library when a library playlist's playParams.globalId names
    it. Needs the sign-in; returns None on any miss so the caller falls back."""
    m = _PLAYLIST_LINK_RE.search(url)
    if not m or not _can_use_library_api():
        return None
    wanted = m.group(1)
    try:
        headers = get_headers()
        if wanted.startswith("p."):
            r = requests.get(
                f"{BASE_URL}/me/library/playlists/{wanted}",
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            data = r.json().get("data", []) if r.status_code == 200 else []
            match = [pl for pl in data if pl.get("id") == wanted] or data[:1]
        else:
            match, offset = [], 0
            while True:
                r = requests.get(
                    f"{BASE_URL}/me/library/playlists",
                    headers=headers,
                    params={"limit": 100, "offset": offset},
                    timeout=REQUEST_TIMEOUT,
                )
                page = r.json().get("data", []) if r.status_code == 200 else []
                match += [
                    pl
                    for pl in page
                    if pl.get("attributes", {}).get("playParams", {}).get("globalId") == wanted
                ]
                if match or len(page) < 100:
                    break
                offset += 100
    except Exception:
        return None
    name = match[0].get("attributes", {}).get("name") if match else None
    return name or None


def _playback_play(
    track: str = "",
    playlist: str = "",
    album: str = "",
    artist: str = "",
    shuffle: bool = False,
    reveal: Optional[bool] = None,
    add_to_library: bool = False,
    url: str = "",
) -> str:
    """Play a track, playlist, album, or URL (macOS). Provide ONE target."""
    # === URL === (handle first, separate from other targets)
    if url:
        url = url.strip()
        if track or playlist or album or artist:
            return "Error: When using url, don't provide track, playlist, album, or artist"

        # Convert /song/ URLs to /album/?i= format via API lookup
        if "/song/" in url and "?i=" not in url:
            converted = _convert_song_url_to_album(url)
            if converted:
                url = converted

        # For a specific ?i= track, look up its name so the deep-link path can
        # match the exact row and double-click it (rather than the album Play
        # button, which would start the whole album from track 1).
        track_name_hint = ""
        i_match = re.search(r"[?&]i=(\d+)", url)
        if i_match:
            track_name_hint = _catalog_song_name(i_match.group(1))

        # A playlist that's already in the library plays from there: no UI
        # clicks on the catalog page, and it can't land on the wrong row.
        in_library = _library_playlist_for_link(url)
        if in_library:
            # Music.app plays by name: with two playlists of that name it could
            # start the wrong one, so leave those to the catalog page.
            ok_names, names = asc.get_playlist_names()
            wanted = in_library.strip().lower()
            if not ok_names or sum(1 for n in names if n.strip().lower() == wanted) != 1:
                in_library = None
        if in_library:
            ok, msg = asc.play_playlist(in_library, shuffle)
            if ok:
                audit_log.log_action("play_url", {"url": url, "via": "library"})
                return msg

        success, result = asc.open_catalog_and_play(
            url, shuffle=shuffle, track_name=track_name_hint
        )
        if success:
            audit_log.log_action("play_url", {"url": url, "result": result})
            return result
        # Native UI play failed — fall back to the browser web player unless
        # playback is pinned to native (same policy as _catalog_miss_play).
        pinned_native = _mode_pinned_native()
        if not pinned_native and has_user_token() and capabilities.current().web:
            bmsg = _browser_play(_web_player(_playback_engine("web")), url=url, shuffle=shuffle)
            if not bmsg.startswith("Error"):
                audit_log.log_action("play_url", {"url": url, "via": "browser"})
                return f"[Browser] {bmsg}"
        return f"Error: {result}"

    # Count how many targets provided
    targets = sum(1 for t in [track, playlist, album] if t)
    if targets == 0:
        return "Error: Provide track, playlist, or album parameter"
    if targets > 1:
        return "Error: Provide only ONE of track, playlist, or album"

    # === PLAYLIST ===
    if playlist:
        success, result = asc.play_playlist(playlist, shuffle)
        if success:
            audit_log.log_action("play_playlist", {"playlist": playlist, "shuffle": shuffle})
            return result
        return f"Error: {result}"

    # === ALBUM ===
    if album:
        reveal = bool(reveal)  # explicit "just show it"; default is to play

        # Search library for tracks from this album
        search_ok, lib_results = asc.search_library(album, "albums")
        if search_ok and lib_results:
            # Filter by artist if provided
            for lib_track in lib_results:
                lib_album = lib_track.get("album", "")
                lib_artist = lib_track.get("artist", "")
                if not _loose_contains(album, lib_album):
                    continue
                if artist and not _loose_contains(artist, lib_artist):
                    continue
                # Found match - play first track (Music continues with album)
                if shuffle:
                    asc.set_shuffle(True)
                success, result = asc.play_track(lib_track.get("name", ""), lib_artist)
                if success:
                    shuffle_note = " (shuffled)" if shuffle else ""
                    audit_log.log_action("play_album", {"album": lib_album, "artist": lib_artist})
                    return f"[Library] Playing: {lib_album} by {lib_artist}{shuffle_note}"
                break

        # Not in library - search catalog
        if not capabilities.current().network:
            return f"Not in your library: {album}. " + capabilities.denied_message(
                "Searching the Apple Music catalog", "api"
            )
        try:
            headers = get_headers()
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/search",
                headers=headers,
                params={"term": f"{album} {artist}".strip(), "types": "albums", "limit": 5},
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json()
                albums_data = data.get("results", {}).get("albums", {}).get("data", [])
                for cat_album in albums_data:
                    attrs = cat_album.get("attributes", {})
                    album_name = attrs.get("name", "")
                    album_artist = attrs.get("artistName", "")
                    album_id = cat_album.get("id", "")
                    if not _loose_contains(album, album_name):
                        continue
                    if artist and not _loose_contains(artist, album_artist):
                        continue
                    album_url = attrs.get("url", "")

                    # Option 1: Add album to library and play
                    if add_to_library and album_id:
                        add_ok, add_msg = _add_album_to_library(album_id)
                        if add_ok:
                            time.sleep(PLAY_TRACK_INITIAL_DELAY)
                            # Re-search library for the album
                            result = ""  # bound even if no synced track is found yet
                            for attempt in range(PLAY_TRACK_MAX_ATTEMPTS):
                                if attempt > 0:
                                    time.sleep(PLAY_TRACK_RETRY_DELAY)
                                search_ok2, lib_results2 = asc.search_library(album_name, "albums")
                                if search_ok2 and lib_results2:
                                    for lib_track2 in lib_results2:
                                        if (
                                            album_name.lower()
                                            in lib_track2.get("album", "").lower()
                                        ):
                                            if shuffle:
                                                asc.set_shuffle(True)
                                            success, result = asc.play_track(
                                                lib_track2.get("name", ""),
                                                lib_track2.get("artist", ""),
                                            )
                                            if success:
                                                shuffle_note = " (shuffled)" if shuffle else ""
                                                audit_log.log_action(
                                                    "play_album",
                                                    {
                                                        "album": album_name,
                                                        "artist": album_artist,
                                                    },
                                                )
                                                return f"[Catalog→Library] Playing: {album_name} by {album_artist}{shuffle_note}"
                                            break
                            return _play_after_add(f"{album_name} by {album_artist}", result)
                        return f"[Catalog] Failed to add: {add_msg}"

                    # Not in library — play it via the browser web player.
                    return _catalog_miss_play(album_name, album_artist, album_url, reveal)
        except requests.exceptions.RequestException as e:
            return f"API Error searching catalog: {str(e)}"
        except (FileNotFoundError, ValueError) as e:
            return f"Error: {str(e)}"
        return f"Album not found: {album}"

    # === TRACK ===
    reveal = bool(reveal)  # explicit "just show it"; default is to play

    # Resolve track input
    resolved = _resolve_track(track, artist)
    if not resolved:
        return "Error: Could not resolve track"

    r = resolved[0]  # Only first track
    if r.error:
        return f"Error: {r.error}"

    track_name = ""
    track_artist = r.artist or artist

    # If catalog ID, look up track info and play directly
    if r.input_type == InputType.CATALOG_ID:
        catalog_id = r.value
        try:
            headers = get_headers()
            response = requests.get(
                f"{BASE_URL}/catalog/{get_storefront()}/songs/{catalog_id}",
                headers=headers,
                timeout=REQUEST_TIMEOUT,
            )
            if response.status_code == 200:
                data = response.json().get("data", [])
                if data:
                    attrs = data[0].get("attributes", {})
                    track_name = attrs.get("name", "")
                    track_artist = attrs.get("artistName", "")
                    song_url = attrs.get("url", "")

                    # For catalog ID, try to add to library and play
                    if add_to_library:
                        add_ok, add_msg = _add_songs_to_library([catalog_id])
                        if add_ok:
                            time.sleep(PLAY_TRACK_INITIAL_DELAY)
                            result = ""  # bound even if no attempt runs
                            for attempt in range(PLAY_TRACK_MAX_ATTEMPTS):
                                if attempt > 0:
                                    time.sleep(PLAY_TRACK_RETRY_DELAY)
                                success, result = asc.play_track(track_name, track_artist)
                                if success:
                                    if reveal:
                                        asc.reveal_track(track_name, track_artist)
                                    audit_log.log_action(
                                        "play_track",
                                        {"track": track_name, "artist": track_artist},
                                    )
                                    return (
                                        f"[Catalog→Library] Playing: {track_name} by {track_artist}"
                                    )
                            return _play_after_add(f"{track_name} by {track_artist}", result)
                        return f"[Catalog] Failed to add: {add_msg}"

                    # UI play first; else play via the browser web player.
                    ui_ok, ui_msg = _try_ui_catalog_play(track_name, track_artist)
                    if ui_ok:
                        return ui_msg
                    return _catalog_miss_play(track_name, track_artist, song_url, reveal)
        except requests.exceptions.RequestException as e:
            return f"Error looking up catalog ID {catalog_id}: {e}"
        except (FileNotFoundError, ValueError) as e:
            return f"Error: {e}"
        except Exception as e:  # noqa: BLE001 - surface, never swallow into "not found"
            return f"Error looking up catalog ID {catalog_id}: {e}"
        # Reached only without an exception: a non-200/404 is a real API problem,
        # not a missing track — don't disguise it as "not found".
        if response.status_code not in (200, 404):
            return f"Error looking up catalog ID {catalog_id}: HTTP {response.status_code}"
        return f"Track not found for catalog ID: {catalog_id}"

    # Name-based lookup
    track_name = r.value
    track_artist = r.artist or artist

    # Search library first (doesn't foreground Music)
    search_ok, lib_results = asc.search_library(track_name, "songs")
    if search_ok and lib_results:
        # Filter for matching artist if provided
        for lib_track in lib_results:
            lib_name = lib_track.get("name", "")
            lib_artist = lib_track.get("artist", "")
            if not _loose_contains(track_name, lib_name):
                continue
            if track_artist and not _loose_contains(track_artist, lib_artist):
                continue
            # Found match - now play it (will foreground Music)
            success, result = asc.play_track(lib_name, lib_artist)
            if success:
                if reveal:
                    asc.reveal_track(lib_name, lib_artist)
                audit_log.log_action("play_track", {"track": lib_name, "artist": lib_artist})
                return f"[Library] {result}"
            break

    # Track not in library - search catalog
    if not capabilities.current().network:
        # The music level can't search the catalog; with --allow-ui, Music.app's
        # own search can still find and play it.
        ui_ok, ui_msg = _try_ui_catalog_play(
            track_name, track_artist, source_label="ui_search", prefix="[UI Search]"
        )
        if ui_ok:
            return ui_msg
        return f"Not in your library: {track_name}. " + capabilities.denied_message(
            "Searching the Apple Music catalog", "api"
        )
    search_term = f"{track_name} {track_artist}".strip() if track_artist else track_name
    songs = _search_or_empty(_search_catalog_songs, search_term, 5)

    # Find best match
    for song in songs:
        attrs = song.get("attributes", {})
        song_name = attrs.get("name", "")
        song_artist = attrs.get("artistName", "")

        # Check if it's a reasonable match
        if not _loose_contains(track_name, song_name):
            continue
        # Check artist in artistName OR song name (for "feat. X" cases)
        if (
            track_artist
            and not _loose_contains(track_artist, song_artist)
            and not _loose_contains(track_artist, song_name)
        ):
            continue

        catalog_id = song.get("id")
        song_url = attrs.get("url", "")

        # Option 1: Add to library first, then play
        if add_to_library:
            add_ok, add_msg = _add_songs_to_library([catalog_id])
            if add_ok:
                # Wait for iCloud sync, then play
                time.sleep(PLAY_TRACK_INITIAL_DELAY)
                result = ""  # bound even if no attempt runs
                for attempt in range(PLAY_TRACK_MAX_ATTEMPTS):
                    if attempt > 0:
                        time.sleep(PLAY_TRACK_RETRY_DELAY)
                    success, result = asc.play_track(song_name, song_artist)
                    if success:
                        if reveal:
                            asc.reveal_track(song_name, song_artist)
                        audit_log.log_action(
                            "play_track", {"track": song_name, "artist": song_artist}
                        )
                        return f"[Catalog→Library] Playing: {song_name} by {song_artist}"
                return _play_after_add(f"{song_name} by {song_artist}", result)
            return f"[Catalog] Failed to add: {add_msg}"

        # UI play — works without adding to library; tried before the
        # browser fallback when Music.app automation is available.
        ui_ok, ui_msg = _try_ui_catalog_play(song_name, song_artist)
        if ui_ok:
            return ui_msg
        if ui_msg is not None and capabilities.current().ui:
            # UI was attempted and failed — surface the reason rather than
            # falling through to reveal/error. APPLESCRIPT_AVAILABLE=False
            # returns (False, None), in which case we do fall through.
            return f"[UI Catalog failed: {ui_msg}] Falling back — {song_name} by {song_artist}"

        # Not in library and UI play didn't take — play via the browser.
        return _catalog_miss_play(song_name, song_artist, song_url, reveal)

    # API catalog search found nothing — try UI search as last resort.
    # Different prefix ([UI Search] vs [UI Catalog]) signals to the user
    # that this matched only via UI search, not via API confirmation.
    ui_ok, ui_msg = _try_ui_catalog_play(
        track_name, track_artist, source_label="ui_search", prefix="[UI Search]"
    )
    if ui_ok:
        return ui_msg

    return f"Track not found in library or catalog: {track_name}"


def _playback_control(action: str, seconds: float = 0) -> str:
    """Control playback (macOS). Actions: play, pause, playpause, stop, next, previous, seek."""
    action = action.lower().strip()

    # Handle seek separately since it takes a parameter
    if action == "seek":
        success, result = asc.seek(seconds)
        if success:
            audit_log.log_action(
                "playback_control", {"control": action, "seconds": seconds if seconds else None}
            )
            return f"Seeked to {int(seconds // 60)}:{int(seconds % 60):02d}"
        return f"Error: {result}"

    action_map = {
        "play": asc.play,
        "pause": asc.pause,
        "playpause": asc.playpause,
        "stop": asc.stop,
        "next": asc.next_track,
        "previous": asc.previous_track,
    }
    if action not in action_map:
        return f"Invalid action: {action}. Use: play, pause, playpause, stop, next, previous, seek"

    success, result = action_map[action]()
    if not success:
        return f"Error: {result}"
    audit_log.log_action("playback_control", {"control": action, "seconds": None})
    # Confirm the action actually took by re-reading player state — never claim a
    # pause/stop that didn't stick. The classic "won't stay paused" symptom is
    # another engine still making sound; point the user at the all-engines view.
    ok, info = asc.get_current_track()
    state = (info.get("state") if ok else "") or ""
    if action in ("pause", "stop") and state == "playing":
        return (
            f"Asked Music.app to {action}, but its player is still playing. If you still "
            "hear audio, another engine (Safari/Chrome web player) is likely the one "
            "playing — run playback(action='now_playing') to see every engine, then pass "
            "engine= to control the right one."
        )
    return f"Playback: {action}" + (f" (Music.app: {state})" if state else "")


def _playback_now_playing() -> str:
    """Get currently playing track and player state (macOS)."""
    success, info = asc.get_current_track()
    if not success:
        return f"Error: {info}"

    if info.get("state") == "stopped":
        return "State: stopped\nNot currently playing"

    parts = []
    # Add player state first
    state = info.get("state", "unknown")
    parts.append(f"State: {state}")

    if "name" in info:
        parts.append(f"Track: {info['name']}")
    if "artist" in info:
        parts.append(f"Artist: {info['artist']}")
    if "album" in info:
        parts.append(f"Album: {info['album']}")
    if "position" in info and "duration" in info:
        try:
            pos = float(info["position"])
            dur = float(info["duration"])
            pos_min, pos_sec = int(pos) // 60, int(pos) % 60
            dur_min, dur_sec = int(dur) // 60, int(dur) % 60
            parts.append(f"Position: {pos_min}:{pos_sec:02d} / {dur_min}:{dur_sec:02d}")
        except (ValueError, TypeError):
            pass

    return "\n".join(parts) if parts else "Playing (no track info available)"


def _playback_settings(
    volume: int = -1,
    shuffle: str = "",
    repeat: str = "",
) -> str:
    """Get or set playback settings (macOS): volume, shuffle, repeat."""
    changes = []

    # Apply any changes
    if volume >= 0:
        v = max(0, min(100, volume))
        success, result = asc.set_volume(v)
        if not success:
            return f"Error setting volume: {result}"
        changes.append(f"Volume: {v}")

    if shuffle:
        enabled = shuffle.lower() in ("on", "true", "1", "yes")
        success, result = asc.set_shuffle(enabled)
        if not success:
            return f"Error setting shuffle: {result}"
        changes.append(f"Shuffle: {'on' if enabled else 'off'}")

    if repeat:
        success, result = asc.set_repeat(repeat.lower())
        if not success:
            return f"Error setting repeat: {result}"
        changes.append(f"Repeat: {repeat}")

    # If changes were made, return confirmation
    if changes:
        audit_changes = {}
        if volume >= 0:
            audit_changes["volume"] = volume
        if shuffle:
            audit_changes["shuffle"] = shuffle
        if repeat:
            audit_changes["repeat"] = repeat
        if audit_changes:
            audit_log.log_action("playback_settings", audit_changes)
        return "Updated: " + ", ".join(changes)

    # Otherwise return current settings
    success, stats = asc.get_library_stats()
    if not success:
        return f"Error: {stats}"

    return (
        f"Player: {stats['player_state']}\n"
        f"Volume: {stats['volume']}\n"
        f"Shuffle: {'on' if stats['shuffle'] else 'off'}\n"
        f"Repeat: {stats['repeat']}"
    )


def _playlist_remove(
    playlist: str = "",
    track: str = "",
    artist: str = "",
    verify: bool = True,
    persistent_ids: Optional[list[str]] = None,
    target: Optional[ResolvedPlaylist] = None,
) -> str:
    """Remove track(s) from a playlist (macOS). Removes from playlist only, not library.

    ``persistent_ids`` replaces ``track``: one with no letters would read as a catalog ID there.
    ``target`` is ``playlist`` when already resolved."""
    # Resolve playlist (name-based only for removal)
    resolved = target or _resolve_playlist(playlist)
    if resolved.error:
        return resolved.error

    # This function requires AppleScript name (macOS only)
    if not resolved.applescript_name:
        return "Error: Playlist not found or requires explicit playlist name (not just ID)"

    if not track and not persistent_ids:
        return "Error: Provide track parameter"

    results = []
    errors = []

    def _record(
        ok: bool,
        msg: str,
        name: str,
        track_artist: Optional[str],
        err_prefix: str,
        track_id: Optional[str] = None,
    ):
        """Record an asc.remove_track_from_playlist outcome with verify-after-remove.

        On success, confirms the track is genuinely gone from the playlist —
        same false-positive class as add (some user-created playlists
        silently revert AppleScript edits server-side). On verify miss,
        returns the action to errors with a clear caveat.
        """
        if not ok:
            errors.append(f"{err_prefix}: {msg}")
            return
        if not verify:
            results.append(msg)
            return
        if track_id:
            gone = _verify_track_not_in_playlist(resolved.applescript_name, track_id=track_id)
        else:
            gone = _verify_track_not_in_playlist(
                resolved.applescript_name, name, track_artist or ""
            )
        if gone:
            results.append(msg)
        else:
            errors.append(
                f"{err_prefix}: AppleScript reported success but the track still "
                f"appears in '{resolved.label}' — Music.app silently reverted "
                f"the edit server-side (an Apple bug; a manual remove fails the same way). "
                f"Quit and reopen Music.app, then retry."
            )

    # Resolve track input
    track_resolved = [
        ResolvedInput(InputType.PERSISTENT_ID, track_id) for track_id in persistent_ids or []
    ] or _resolve_track(track, artist)

    for r in track_resolved:
        if r.error:
            errors.append(r.error)
            continue

        if r.input_type == InputType.PERSISTENT_ID:
            success, result = asc.remove_track_from_playlist(
                resolved.applescript_name, track_id=r.value
            )
            _record(success, result, "", None, err_prefix=f"ID {r.value}", track_id=r.value)

        elif r.input_type == InputType.CATALOG_ID:
            cache = get_track_cache()
            info = cache.get_track_info(r.value)
            if info and info.get("name"):
                success, result = asc.remove_track_from_playlist(
                    resolved.applescript_name,
                    track_name=info["name"],
                    artist=info.get("artist") or None,
                )
                _record(
                    success,
                    result,
                    name=info["name"],
                    track_artist=info.get("artist"),
                    err_prefix=info["name"],
                )
            else:
                errors.append(f"Catalog ID {r.value}: Not in cache - use track name instead")

        elif r.input_type == InputType.LIBRARY_ID:
            cache = get_track_cache()
            info = cache.get_track_info(r.value)
            if info and info.get("name"):
                success, result = asc.remove_track_from_playlist(
                    resolved.applescript_name,
                    track_name=info["name"],
                    artist=info.get("artist") or None,
                )
                _record(
                    success,
                    result,
                    name=info["name"],
                    track_artist=info.get("artist"),
                    err_prefix=info["name"],
                )
            else:
                errors.append(f"Library ID {r.value}: Not in cache - use track name instead")

        elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
            success, result = asc.remove_track_from_playlist(
                resolved.applescript_name, track_name=r.value, artist=r.artist or None
            )
            _record(success, result, name=r.value, track_artist=r.artist, err_prefix=r.value)

    # Log successful removes
    if results:
        audit_log.log_action(
            "remove_from_playlist",
            {"playlist": resolved.label, "tracks": results},
            undo_info={"playlist_name": resolved.applescript_name, "tracks": results},
        )

    result = _build_track_results(
        results, errors, success_verb="removed", error_verb="failed to remove"
    )
    fuzzy_info = _format_fuzzy_match(resolved.fuzzy_match)
    return result + fuzzy_info


def _library_remove(
    track: str = "",
    artist: str = "",
    verify: bool = True,
) -> str:
    """Remove track(s) from your library entirely (macOS). PERMANENT deletion."""
    if not track:
        return "Error: Provide track parameter"

    results = []
    errors = []

    def _verify_gone(name: str, track_artist: Optional[str]) -> bool:
        """Confirm a track is no longer searchable in the local library."""
        for attempt in range(_VERIFY_ATTEMPTS):
            if attempt > 0:
                time.sleep(_VERIFY_DELAY_S)
            ok, lib_results = asc.search_library(name, "songs")
            if not ok or not lib_results:
                return True
            # If we got results but none match the artist filter, treat as gone
            if track_artist:
                matches = [
                    t for t in lib_results if _loose_contains(track_artist, t.get("artist") or "")
                ]
                if not matches:
                    return True
        return False

    def _record(
        ok: bool, msg: str, name: Optional[str], track_artist: Optional[str], err_prefix: str
    ):
        """Record an asc.remove_from_library outcome with verify-after-remove."""
        if not ok:
            errors.append(f"{err_prefix}: {msg}")
            return
        if not verify or name is None:
            results.append(msg)
            return
        if _verify_gone(name, track_artist):
            results.append(msg)
        else:
            errors.append(
                f"{err_prefix}: AppleScript reported success but the track "
                f"is still in the library after retry. Some tracks resist "
                f"library removal (iCloud Music Library re-syncs them); "
                f"removing manually via Music.app may be required."
            )

    # Resolve track input
    resolved = _resolve_track(track, artist)

    for r in resolved:
        if r.error:
            errors.append(r.error)
            continue

        if r.input_type == InputType.PERSISTENT_ID:
            success, result = asc.remove_from_library(track_id=r.value)
            # Persistent ID removal — verify by name requires a lookup we
            # don't have here. Skip verify (best-effort).
            _record(success, result, name=None, track_artist=None, err_prefix=f"ID {r.value}")

        elif r.input_type == InputType.CATALOG_ID:
            cache = get_track_cache()
            info = cache.get_track_info(r.value)
            if info and info.get("name"):
                success, result = asc.remove_from_library(
                    track_name=info["name"], artist=info.get("artist") or None
                )
                _record(
                    success,
                    result,
                    name=info["name"],
                    track_artist=info.get("artist"),
                    err_prefix=info["name"],
                )
            else:
                errors.append(f"Catalog ID {r.value}: Not in cache - use track name instead")

        elif r.input_type == InputType.LIBRARY_ID:
            cache = get_track_cache()
            info = cache.get_track_info(r.value)
            if info and info.get("name"):
                success, result = asc.remove_from_library(
                    track_name=info["name"], artist=info.get("artist") or None
                )
                _record(
                    success,
                    result,
                    name=info["name"],
                    track_artist=info.get("artist"),
                    err_prefix=info["name"],
                )
            else:
                errors.append(f"Library ID {r.value}: Not in cache - use track name instead")

        elif r.input_type in (InputType.NAME, InputType.JSON_OBJECT):
            success, result = asc.remove_from_library(track_name=r.value, artist=r.artist or None)
            _record(success, result, name=r.value, track_artist=r.artist, err_prefix=r.value)

    # Log successful removes - this is destructive, important for audit
    if results:
        audit_log.log_action(
            "remove_from_library",
            {"tracks": results},
            undo_info={
                "tracks": results,
                "note": "Re-add via search_catalog and add_to_library",
            },
        )

    return _build_track_results(
        results, errors, success_verb="removed from library", error_verb="failed to remove"
    )


def _playlist_delete(playlist_name: str) -> str:
    """Delete a playlist entirely (macOS). PERMANENT, cannot be undone."""
    # Get track count before deletion for audit log
    track_count = 0
    track_names = []
    # Only the first 20 names go in the undo info, so read one page of 20 and take
    # the real size from the same call. Counting the tracks it returned would cap
    # the logged count at the page size (it used to cap it at 500).
    tracks_success, tracks, total_tracks = asc.get_playlist_tracks_page(playlist_name, 0, 20)
    if tracks_success and isinstance(tracks, list):
        track_count = total_tracks
        track_names = [f"{t.get('name', '')} - {t.get('artist', '')}" for t in tracks]

    success, result = asc.delete_playlist(playlist_name)
    if success:
        # The script reports the real name, which an ID input doesn't carry.
        deleted = playlist_name
        if result.startswith("Deleted playlist: "):
            deleted = result.removeprefix("Deleted playlist: ")
        audit_log.log_action(
            "delete_playlist",
            {"name": deleted, "track_count": track_count},
            undo_info={
                "playlist_name": deleted,
                "tracks": track_names,
                "note": "Recreate playlist and re-add tracks",
            },
        )
        return result
    return f"Error: {result}"


def _playlist_rename(playlist_name: str, new_name: str) -> str:
    """Rename a playlist (macOS)."""
    if not playlist_name:
        return "Error: playlist name required"
    if not new_name:
        return "Error: new_name required"

    success, result = asc.rename_playlist(playlist_name, new_name)
    if success:
        # The script reports the real old name, which an ID input doesn't carry.
        old_name = playlist_name
        suffix = f" → {new_name}"
        if result.startswith("Renamed: ") and result.endswith(suffix):
            old_name = result.removeprefix("Renamed: ").removesuffix(suffix)
        audit_log.log_action(
            "rename_playlist",
            {"old_name": old_name, "new_name": new_name},
            undo_info={"note": f"Rename back to '{old_name}'"},
        )
        return result
    return f"Error: {result}"


def _playback_reveal(track_name: str, artist: str = "") -> str:
    """Reveal a track in the Music app window (macOS)."""
    success, result = asc.reveal_track(track_name, artist if artist else None)
    if success:
        return result
    return f"Error: {result}"


def _playback_airplay(device_name: str = "") -> str:
    """List or switch AirPlay devices (macOS). Omit device_name to list."""
    if device_name:
        success, result = asc.set_airplay_device(device_name)
        if success:
            audit_log.log_action("airplay_switch", {"device": device_name})
            return result
        return f"Error: {result}"
    else:
        success, devices = asc.get_airplay_devices()
        if not success:
            return f"Error: {devices}"
        if not devices:
            return "No AirPlay devices found"
        return f"AirPlay devices ({len(devices)}):\n" + "\n".join(f"  - {d}" for d in devices)


def _shutdown_browser_engine():  # pragma: no cover - lifecycle, not exercised under test
    """Close the Chrome engine's persistent context cleanly so its profile is flushed
    and not left locked/corrupted. Playwright only persists reliably on a graceful
    ctx.close(); an abrupt kill is a known cause of the 'signed-out next launch' bug."""
    try:
        from . import browser

        browser._engine.shutdown(timeout=5.0)
    except Exception:
        pass


def hidden_tools(lvl) -> set[str]:
    """Tools that can't do anything at this permission level, so the model
    never sees them."""
    hidden = set()
    if not lvl.web:
        hidden.add("queue")
    if not lvl.network:
        hidden.add("discover")
        if not lvl.ui:
            hidden.add("catalog")  # without the API, catalog search is UI scripting
    return hidden


def apply_level(app) -> list[str]:
    """Remove the tools the current level hides from ``app``. Returns their names."""
    removed = sorted(hidden_tools(capabilities.current()))
    for name in removed:
        remover = getattr(app, "remove_tool", None)
        if remover is not None:
            remover(name)
        else:  # older mcp 1.x without remove_tool
            app._tool_manager._tools.pop(name, None)
    return removed


def main():
    """Run the MCP server."""
    # pragma: no cover  # entrypoint: starts the MCP server, not exercised under test
    import atexit
    import signal

    atexit.register(_shutdown_browser_engine)
    # MCP clients usually stop the server with SIGTERM, which by default skips atexit —
    # turn it into a normal exit so the Chrome profile flushes before we die.
    try:
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    except (ValueError, OSError):
        pass  # not the main thread / unsupported platform — atexit still covers normal exit
    try:
        lvl = capabilities.current()
    except ValueError as e:  # APPLEMUSIC_LEVEL set directly in the env, not via `serve --level`
        print(f"applemusic-mcp: {e}", file=sys.stderr)
        sys.exit(2)
    if lvl.name == "music" and not APPLESCRIPT_AVAILABLE:
        print(
            "applemusic-mcp: --level music needs macOS; nothing will work on this system.",
            file=sys.stderr,
        )
    capabilities.install_network_guard()
    apply_level(mcp)
    mcp.run()


if __name__ == "__main__":
    main()
