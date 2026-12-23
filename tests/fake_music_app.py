"""A stand-in for the track functions of ``applemusic_mcp.applescript``."""

from itertools import count

from applemusic_mcp.applescript import _AMBIGUOUS_PUNCT_RE

_ids = count(1)


def track(name, artist, album="", disc=0, number=0, milliseconds=0):
    """A row as ``find_tracks`` returns it: persistent ID, then 0 for an unset number."""
    return {
        "id": f"{next(_ids):016X}",
        "name": name,
        "artist": artist,
        "album": album,
        "disc": disc,
        "track": number,
        "milliseconds": milliseconds,
    }


class FakeMusicApp:
    """A library and one playlist. Lookups match like Music.app's ``contains``, first hit first.
    ``syncing`` tracks reach the library after its first lookup."""

    def __init__(self, library, playlist=(), reverted_adds=0, syncing=()):
        self.library = list(library)
        self.syncing = list(syncing)
        self.playlist = list(playlist)
        self.reverted_adds = reverted_adds

    def install(self, monkeypatch, asc):
        for name in (
            "add_track_to_playlist",
            "find_tracks",
            "remove_track_from_playlist",
            "search_playlist",
            "track_exists_in_playlist",
        ):
            monkeypatch.setattr(asc, name, getattr(self, name))
        return self

    def find_tracks(self, track_name="", artist="", playlist_name=None, track_id=None):
        source = self.library if playlist_name is None else self.playlist
        if playlist_name is None:
            self.library, self.syncing = self.library + self.syncing, []
        if track_id:
            return True, [t for t in source if t["id"] == track_id]
        title_parts = _AMBIGUOUS_PUNCT_RE.split(track_name.replace("\n", " ").casefold())
        return True, [
            t
            for t in source
            if all(part in t["name"].casefold() for part in title_parts)
            and artist.casefold() in t["artist"].casefold()
        ]

    def search_playlist(self, playlist_name, query):
        return self.find_tracks(query, playlist_name=playlist_name)

    def track_exists_in_playlist(self, playlist_name, track_name, artist=None):
        hits = self.find_tracks(track_name, artist or "", playlist_name)[1]
        return True, f"{hits[0]['name']} - {hits[0]['artist']}" if hits else False

    def add_track_to_playlist(
        self, playlist_name, track_name, artist=None, album=None, track_id=None
    ):
        if track_id:
            hits = [t for t in self.library if t["id"] == track_id]
        else:
            hits = self.find_tracks(track_name, artist or "")[1]
            hits = [t for t in hits if (album or "").casefold() in t["album"].casefold()]
            hits.sort(key=lambda t: t["artist"].casefold() != (artist or "").casefold())
        if not hits:
            return False, f"Track not found: {track_name}"
        if self.reverted_adds:
            self.reverted_adds -= 1
        else:
            self.playlist.append(hits[0])
        return True, f"Added {hits[0]['name']}"

    def remove_track_from_playlist(self, playlist_name, track_name="", artist=None, track_id=None):
        hits = self.find_tracks(track_name, artist or "", playlist_name, track_id)[1]
        if len(hits) > 1:
            hits = [t for t in hits if t["name"].casefold() == track_name.casefold()]
        if len(hits) != 1:
            return False, f"{len(hits)} tracks match {track_name!r}"
        self.playlist.remove(hits[0])
        return True, f"Removed {hits[0]['name']}"
