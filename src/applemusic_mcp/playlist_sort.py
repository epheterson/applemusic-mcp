"""Sort order for playlist(action='sort'): pure functions, no I/O.

Rows are dicts with name, artist, album, disc, track and year. ``order`` returns
the row indexes in sorted order; ties keep their original order."""

from __future__ import annotations

import re
import unicodedata

SORT_KEYS = ("artist", "album", "title", "year")

_THE = re.compile(r"^the\s+", re.IGNORECASE)


def _text(value: object) -> tuple[int, str]:
    """Case-insensitive, a leading "The " ignored (as Music.app sorts), blank last."""
    s = _THE.sub("", str(value or "").strip())
    # Accents sort under their base letter ("Élise" with the E's), as Music.app does.
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    s = s.casefold()
    return (1, "") if not s else (0, s)


def _num(value: object) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _key(row: dict, by: str) -> tuple:
    album_order = (_text(row.get("album")), _num(row.get("disc")), _num(row.get("track")))
    if by == "artist":
        return (_text(row.get("artist")), *album_order, _text(row.get("name")))
    if by == "album":
        return (*album_order, _text(row.get("artist")))
    if by == "title":
        return (_text(row.get("name")), _text(row.get("artist")))
    year = _num(row.get("year"))
    return ((1, 0) if not year else (0, year), _text(row.get("artist")), *album_order)


def order(rows: list[dict], by: str) -> list[int]:
    """Indexes of ``rows`` in sorted order (stable)."""
    if by not in SORT_KEYS:
        raise ValueError(f"sort_by must be one of {', '.join(SORT_KEYS)}")
    return sorted(range(len(rows)), key=lambda i: (_key(rows[i], by), i))


def preview(rows: list[dict], idx: list[int], limit: int = 15, start: int = 0) -> str:
    """Numbered "Artist — Album — Title" lines for ``limit`` rows from ``start``."""
    lines = [
        f"  {n}. {rows[i].get('artist') or 'Unknown artist'} — "
        f"{rows[i].get('album') or 'Unknown album'} — {rows[i].get('name') or 'Unknown title'}"
        + (f" ({rows[i]['year']})" if rows[i].get("year") not in (None, "", "0", 0) else "")
        for n, i in enumerate(idx[start : start + limit], start + 1)
    ]
    if len(idx) > start + limit:
        lines.append(f"  … and {len(idx) - start - limit} more")
    return "\n".join(lines)
