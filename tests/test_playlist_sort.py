"""playlist(action='sort'): a sorted copy by default; in_place rewrites the
original only after a verified sorted backup exists, and keeps that backup if
anything goes wrong."""

import pytest

from applemusic_mcp import playlist_sort, server


def _row(name, artist="", album="", disc=1, track=1, year=0):
    return {"name": name, "artist": artist, "album": album, "disc": disc, "track": track, "year": year}


class TestOrder:
    def test_artist_then_album_then_track(self):
        rows = [
            _row("Hot 2", "LE SSERAFIM", "HOT", track=2),
            _row("Crazy 3", "LE SSERAFIM", "CRAZY", track=3),
            _row("Hot 1", "LE SSERAFIM", "HOT", track=1),
            _row("Arrival", "ABBA", "Arrival"),
        ]
        assert playlist_sort.order(rows, "artist") == [3, 1, 2, 0]

    def test_ignores_case_and_a_leading_the_and_keeps_ties(self):
        rows = [_row("x", "The Beatles"), _row("x", "beatles"), _row("m", "ABBA")]
        assert playlist_sort.order(rows, "artist") == [2, 0, 1]

    def test_blank_values_go_last(self):
        rows = [_row("x", ""), _row("y", "ABBA", ""), _row("z", "ABBA", "Arrival")]
        assert playlist_sort.order(rows, "artist") == [2, 1, 0]

    def test_title_album_and_year(self):
        rows = [
            _row("B", "X", "Two", year=1999),
            _row("a", "Y", "One", year=0),
            _row("C", "Z", "One", year=1980),
        ]
        assert playlist_sort.order(rows, "title") == [1, 0, 2]
        assert playlist_sort.order(rows, "album") == [1, 2, 0]
        assert playlist_sort.order(rows, "year") == [2, 0, 1]  # unknown year last

    def test_unknown_key_is_rejected(self):
        with pytest.raises(ValueError):
            playlist_sort.order([], "mood")


class FakeMusic:
    """Music.app playlists as {persistent_id: {"name", "kind", "tracks": [row,...]}}."""

    def __init__(self, tracks, kind="user"):
        self.pl = {"SRC": {"name": "Mix", "kind": kind, "tracks": list(tracks)}}
        self.n = 0
        self.fail = set()  # step names that fail

    def sort_rows(self, pid):
        p = self.pl.get(pid)
        if not p:
            return False, "Playlist not found"
        return True, (p["kind"], [dict(t) for t in p["tracks"]])

    def create(self, name, desc=""):
        if "create" in self.fail:
            return False, "boom"
        self.n += 1
        pid = f"NEW{self.n}"
        self.pl[pid] = {"name": name, "kind": "user", "tracks": []}
        return True, pid

    def copy_in_order(self, src, dest, indices, expected):
        if "copy_in_order" in self.fail:
            return False, "copy broke"
        s = self.pl[src]["tracks"]
        if len(s) != expected:
            return False, "changed"
        refused = []
        for i in indices:
            if s[i - 1]["name"] == "Refused":
                refused.append("Refused")
                continue
            self.pl[dest]["tracks"].append(dict(s[i - 1]))
        return True, (len(self.pl[dest]["tracks"]), refused)

    def clear(self, pid):
        if "clear" in self.fail:
            return False, "clear broke"
        self.pl[pid]["tracks"] = []
        return True, 0

    def copy_all(self, src, dest):
        if "copy_all" in self.fail:
            self.pl[dest]["tracks"] = self.pl[src]["tracks"][:1]
            return True, (1, len(self.pl[src]["tracks"]), [])
        self.pl[dest]["tracks"] = [dict(t) for t in self.pl[src]["tracks"]]
        n = len(self.pl[dest]["tracks"])
        return True, (n, n, [])

    def delete(self, pid):
        if "delete" in self.fail:
            return False, "delete broke"
        self.pl.pop(pid)
        return True, "Deleted"

    def count(self, pid):
        return len(self.pl[pid]["tracks"]) if pid in self.pl else None


UNSORTED = [_row("b", "B"), _row("z", "A", "Album A", track=2), _row("a", "A", "Album A", track=1)]


@pytest.fixture
def music(monkeypatch):
    def make(tracks=UNSORTED, kind="user"):
        fake = FakeMusic(tracks, kind)
        monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
        monkeypatch.setattr(server, "_write_rail", lambda op: "native")
        monkeypatch.setattr(
            server,
            "_resolve_playlist",
            lambda p: server.ResolvedPlaylist(raw_input=p, applescript_name="Mix", persistent_id="SRC"),
        )
        monkeypatch.setattr(server.asc, "get_playlist_sort_rows", fake.sort_rows)
        monkeypatch.setattr(server.asc, "create_playlist", fake.create)
        monkeypatch.setattr(server.asc, "copy_tracks_in_order", fake.copy_in_order)
        monkeypatch.setattr(server.asc, "clear_playlist", fake.clear)
        monkeypatch.setattr(server.asc, "copy_playlist_tracks", fake.copy_all)
        monkeypatch.setattr(server.asc, "delete_playlist_by_id", fake.delete)
        monkeypatch.setattr(server.asc, "playlist_track_count", fake.count)
        monkeypatch.setattr(server.asc, "get_playlist_names", lambda: (True, [p["name"] for p in fake.pl.values()]))
        fake.audit = []
        monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: fake.audit.append((a, k)))
        return fake

    return make


def names(fake, pid):
    return [t["name"] for t in fake.pl[pid]["tracks"]]


def test_default_makes_a_sorted_copy_and_leaves_the_original(music):
    fake = music()
    out = server._playlist_sort("Mix")
    assert names(fake, "SRC") == ["b", "z", "a"]
    assert names(fake, "NEW1") == ["a", "z", "b"]
    assert fake.pl["NEW1"]["name"] == "Mix (sorted by artist)"
    assert "original is unchanged" in out.lower()


def test_new_name_is_used(music):
    fake = music()
    server._playlist_sort("Mix", sort_by="title", new_name="Mix A-Z")
    assert fake.pl["NEW1"]["name"] == "Mix A-Z"
    assert names(fake, "NEW1") == ["a", "b", "z"]


def test_dry_run_writes_nothing(music):
    fake = music()
    out = server._playlist_sort("Mix", dry_run=True)
    assert list(fake.pl) == ["SRC"]
    assert "1. A — Album A — a" in out and "nothing written" in out.lower()


def test_already_sorted_is_a_noop(music):
    fake = music([UNSORTED[2], UNSORTED[1], UNSORTED[0]])
    out = server._playlist_sort("Mix", in_place=True)
    assert list(fake.pl) == ["SRC"] and "already sorted" in out


def test_in_place_reorders_and_removes_the_backup(music):
    fake = music()
    out = server._playlist_sort("Mix", in_place=True)
    assert names(fake, "SRC") == ["a", "z", "b"]
    assert list(fake.pl) == ["SRC"]
    # The tool says how, and what changes.
    assert "backup" in out and "date added" in out.lower()


def test_in_place_refused_track_leaves_the_original_alone(music):
    fake = music(UNSORTED + [_row("Refused", "C")])
    out = server._playlist_sort("Mix", in_place=True)
    assert names(fake, "SRC") == ["b", "z", "a", "Refused"]
    assert "NEW1" in fake.pl and "Refused" in out and "unchanged" in out.lower()


def test_in_place_refill_failure_keeps_the_backup(music):
    fake = music()
    fake.fail.add("copy_all")
    out = server._playlist_sort("Mix", in_place=True)
    assert names(fake, "NEW1") == ["a", "z", "b"]  # backup kept, complete
    assert "NEW1" in out and out.startswith("Error")
    # It says what's really in the original (1 song went back), not "0".
    assert "1 of 3" in out
    assert fake.audit, "a failed in-place run leaves an audit record of the backup"


def test_in_place_clear_failure_keeps_the_backup(music):
    fake = music()
    fake.fail.add("clear")
    out = server._playlist_sort("Mix", in_place=True)
    assert "NEW1" in fake.pl and out.startswith("Error") and "NEW1" in out


def test_smart_playlist_can_only_be_copied(music):
    fake = music(kind="smart")
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and "smart" in out.lower()
    assert list(fake.pl) == ["SRC"]


def test_empty_playlist(music):
    music([])
    assert "empty" in server._playlist_sort("Mix").lower()


class FakeWeb:
    """amp_api playlists as {id: {"name", "canEdit", "tracks": [row,...]}}; each row
    has relationship_id. Apple's remove takes every copy of an id."""

    def __init__(self, tracks, can_edit=True):
        self.pl = {"p.SRC": {"name": "Mix", "canEdit": can_edit, "tracks": list(tracks)}}
        self.n = 0
        self.fail = set()

    def list_playlists(self):
        return [{"id": k, "name": v["name"], "canEdit": v["canEdit"]} for k, v in self.pl.items()]

    def get_tracks(self, pid):
        return [dict(t) for t in self.pl[pid]["tracks"]] if pid in self.pl else None

    def create_playlist(self, name, description=""):
        self.n += 1
        pid = f"p.NEW{self.n}"
        self.pl[pid] = {"name": name, "canEdit": True, "tracks": []}
        return True, pid

    def add_tracks(self, pid, items):
        if "add" in self.fail and pid == "p.SRC":
            return False, "HTTP 500"
        by_id = {t["relationship_id"]: t for p in self.pl.values() for t in p["tracks"]}
        by_id.update({t["relationship_id"]: t for t in self.original})
        for rid, _type in items:
            self.pl[pid]["tracks"].append(dict(by_id[rid]))
        return True, f"Added {len(items)}"

    def remove_track(self, pid, rid):
        self.pl[pid]["tracks"] = [t for t in self.pl[pid]["tracks"] if t["relationship_id"] != rid]
        return True, "Removed"

    def delete_playlist(self, pid):
        self.pl.pop(pid)
        return True, "Deleted"


def _wrow(rid, name, artist, album="", track=1):
    r = _row(name, artist, album, track=track)
    r["relationship_id"] = rid
    return r


WEB_UNSORTED = [_wrow("i.1", "b", "B"), _wrow("i.2", "z", "A", "Al", 2), _wrow("i.3", "a", "A", "Al", 1)]


@pytest.fixture
def web(monkeypatch):
    def make(tracks=WEB_UNSORTED, can_edit=True):
        fake = FakeWeb(tracks, can_edit)
        fake.original = list(tracks)
        monkeypatch.setattr(server, "_write_rail", lambda op: "web")
        monkeypatch.setattr(server, "_can_use_library_api", lambda: True)
        monkeypatch.setattr(server.time, "sleep", lambda s: None)
        monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.SRC", None))
        for fn in ("list_playlists", "get_tracks", "create_playlist", "add_tracks", "remove_track", "delete_playlist"):
            monkeypatch.setattr(server.amp_api, fn, getattr(fake, fn))
        monkeypatch.setattr(server.audit_log, "log_action", lambda *a, **k: None)
        return fake

    return make


def wnames(fake, pid):
    return [t["name"] for t in fake.pl[pid]["tracks"]]


def test_web_copy(web):
    fake = web()
    out = server._playlist_sort("Mix")
    assert wnames(fake, "p.NEW1") == ["a", "z", "b"] and wnames(fake, "p.SRC") == ["b", "z", "a"]
    assert "original is unchanged" in out.lower()


def test_web_in_place_with_a_repeated_song(web):
    rows = WEB_UNSORTED + [dict(WEB_UNSORTED[0])]  # "b" twice, same id
    fake = web(rows)
    out = server._playlist_sort("Mix", in_place=True)
    assert wnames(fake, "p.SRC") == ["a", "z", "b", "b"]
    assert "p.NEW1" not in fake.pl and "backup" in out


def test_web_in_place_refill_failure_keeps_backup(web):
    fake = web()
    fake.fail.add("add")
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and "p.NEW1" in out
    assert wnames(fake, "p.NEW1") == ["a", "z", "b"]


def test_web_in_place_needs_an_editable_playlist(web):
    fake = web(can_edit=False)
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and list(fake.pl) == ["p.SRC"]


def test_backup_name_is_unique_per_run(music):
    fake = music()
    fake.fail.add("copy_all")
    server._playlist_sort("Mix", in_place=True)
    assert fake.pl["NEW1"]["name"].startswith("Mix (backup before sort ")
    assert fake.pl["NEW1"]["name"] != "Mix (backup before sort)"


def test_failed_backup_delete_is_reported(music):
    fake = music()
    fake.fail.add("delete")
    out = server._playlist_sort("Mix", in_place=True)
    assert names(fake, "SRC") == ["a", "z", "b"]
    assert "couldn't be deleted" in out and "NEW1" in out


def test_in_place_refuses_a_loose_name_match(music, monkeypatch):
    fake = music()
    fuzzy = server.FuzzyMatchResult(matched_name="Mix", query="Mx", normalized_query="mx", normalized_match="mix", transformations=[], match_type="partial")
    monkeypatch.setattr(
        server,
        "_resolve_playlist",
        lambda p: server.ResolvedPlaylist(raw_input=p, applescript_name="Mix", fuzzy_match=fuzzy),
    )
    out = server._playlist_sort("Mx", in_place=True)
    assert out.startswith("Error") and "exact" in out
    assert list(fake.pl) == ["SRC"]


def test_in_place_refuses_two_playlists_with_the_name(music, monkeypatch):
    fake = music()
    fake.pl["OTHER"] = {"name": "Mix", "kind": "user", "tracks": []}
    monkeypatch.setattr(
        server,
        "_resolve_playlist",
        lambda p: server.ResolvedPlaylist(raw_input=p, applescript_name="Mix"),
    )
    monkeypatch.setattr(server, "_same_name_error", lambda n, c: f"Error: {c} playlists are named {n!r}")
    out = server._playlist_sort("Mix", in_place=True)
    assert "2 playlists" in out
    assert names(fake, "SRC") == ["b", "z", "a"]


def test_new_name_with_in_place_is_rejected(music):
    fake = music()
    out = server._playlist_sort("Mix", new_name="X", in_place=True)
    assert out.startswith("Error") and list(fake.pl) == ["SRC"]


def test_web_sort_needs_the_web_sign_in(web, monkeypatch):
    web()
    monkeypatch.setattr(server, "_can_use_library_api", lambda: False)
    out = server._playlist_sort("Mix")
    assert out.startswith("Error") and "applemusic-mcp login" in out


def test_web_order_check_waits_for_a_lagging_read(web, monkeypatch):
    fake = web()
    real = fake.get_tracks
    calls = {"n": 0}

    def lagging(pid):
        calls["n"] += 1
        return [] if (pid == "p.NEW1" and calls["n"] == 2) else real(pid)

    monkeypatch.setattr(server.amp_api, "get_tracks", lagging)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    out = server._playlist_sort("Mix")
    assert out.startswith("Created")


def test_web_in_place_refuses_a_loose_name_match(web, monkeypatch):
    fake = web()
    fuzzy = server.FuzzyMatchResult(matched_name="Mix", query="Mx", normalized_query="mx", normalized_match="mix", transformations=[], match_type="partial")
    monkeypatch.setattr(server, "_find_api_playlist_by_name", lambda n: ("p.SRC", fuzzy))
    out = server._playlist_sort("Mx", in_place=True)
    assert out.startswith("Error") and "exact" in out
    assert list(fake.pl) == ["p.SRC"]


class TestMusicAppReplies:
    """Parsing of the sort helpers' replies from Music.app."""

    def _run(self, monkeypatch, *outputs):
        seq = list(outputs)
        calls = []

        def run(script):
            calls.append(script)
            return True, seq.pop(0)

        monkeypatch.setattr(server.asc, "run_applescript", run)
        return calls

    def test_sort_rows(self, monkeypatch):
        us = "\x1f"
        self._run(monkeypatch, "user\x1e" + us.join(["Song", "Art", "Alb", "1", "3", "1999"]))
        ok, (kind, rows) = server.asc.get_playlist_sort_rows("X")
        assert ok and kind == "user"
        assert rows == [{"name": "Song", "artist": "Art", "album": "Alb", "disc": "1", "track": "3", "year": "1999"}]

    def test_sort_rows_empty_playlist(self, monkeypatch):
        self._run(monkeypatch, "smart")
        assert server.asc.get_playlist_sort_rows("X") == (True, ("smart", []))

    def test_ordered_copy_pages_and_refusals(self, monkeypatch):
        calls = self._run(monkeypatch, "50\nBad Song", "60")
        ok, (copied, refused) = server.asc.copy_tracks_in_order("S", "D", list(range(1, 61)), 60)
        assert ok and copied == 60 and refused == ["Bad Song"] and len(calls) == 2
        assert "{51, 52" in calls[1]

    def test_ordered_copy_stops_if_the_source_changed(self, monkeypatch):
        self._run(monkeypatch, "ERROR:CHANGED")
        assert server.asc.copy_tracks_in_order("S", "D", [2, 1], 2) == (False, server.asc._PLAYLIST_CHANGED)

    def test_clear_playlist(self, monkeypatch):
        self._run(monkeypatch, "0")
        assert server.asc.clear_playlist("X") == (True, 0)
        self._run(monkeypatch, "ERROR:Smart playlists can't be edited")
        assert server.asc.clear_playlist("X") == (False, "Smart playlists can't be edited")


def test_sorted_view_lists_everything_and_writes_nothing(music):
    fake = music()
    out = server.playlist(action="tracks", playlist="Mix", sort_by="artist")
    assert out.index("A — Album A — a") < out.index("B —")
    assert "3 songs" in out and "unchanged" in out
    assert list(fake.pl) == ["SRC"] and names(fake, "SRC") == ["b", "z", "a"]


def test_sorted_view_pages(music):
    music()
    out = server.playlist(action="tracks", playlist="Mix", sort_by="artist", limit=1, offset=1)
    assert "2. A — Album A — z" in out and "a\n" not in out and "B —" not in out


def test_tracks_without_sort_by_is_the_plain_listing(music, monkeypatch):
    music()
    monkeypatch.setattr(server, "_playlist_tracks", lambda *a, **k: "plain")
    assert server.playlist(action="tracks", playlist="Mix") == "plain"


def test_sort_still_defaults_to_artist(music):
    fake = music()
    server.playlist(action="sort", playlist="Mix")
    assert fake.pl["NEW1"]["name"] == "Mix (sorted by artist)"


# --- PR #91 bot findings ---


def test_in_place_stops_if_the_playlist_changed_before_clearing(music, monkeypatch):
    fake = music()
    real = fake.copy_in_order

    def copy_then_user_adds(src, dest, idx, expected):
        out = real(src, dest, idx, expected)
        fake.pl["SRC"]["tracks"].append(_row("c", "C"))  # someone adds a song meanwhile
        return out

    monkeypatch.setattr(server.asc, "copy_tracks_in_order", copy_then_user_adds)
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and "changed" in out
    assert names(fake, "SRC") == ["b", "z", "a", "c"]  # nothing lost
    assert "NEW1" in fake.pl


def test_in_place_checks_the_backup_holds_the_planned_songs(music, monkeypatch):
    fake = music()

    def wrong_order(src, dest, idx, expected):
        fake.pl[dest]["tracks"] = [dict(t) for t in fake.pl[src]["tracks"]]  # unsorted
        return True, (expected, [])

    monkeypatch.setattr(server.asc, "copy_tracks_in_order", wrong_order)
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and names(fake, "SRC") == ["b", "z", "a"]


def test_in_place_refuses_when_the_name_check_fails(music, monkeypatch):
    fake = music()
    monkeypatch.setattr(server, "_resolve_playlist", lambda p: server.ResolvedPlaylist(raw_input=p, applescript_name="Mix"))
    monkeypatch.setattr(server.asc, "get_playlist_names", lambda: (False, "timeout"))
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and list(fake.pl) == ["SRC"]


def test_backup_names_differ_across_runs(music, monkeypatch):
    fake = music()
    fake.fail.add("copy_all")
    stamps = iter(["2026-12-09 22.00.00", "2026-12-09 22.00.01"])
    monkeypatch.setattr(server.time, "strftime", lambda fmt: next(stamps))
    server._playlist_sort("Mix", in_place=True)
    fake.pl["SRC"]["tracks"] = [dict(t) for t in UNSORTED]
    server._playlist_sort("Mix", in_place=True)
    backups = [p["name"] for k, p in fake.pl.items() if k != "SRC"]
    assert backups == ["Mix (backup before sort 2026-12-09 22.00.00)", "Mix (backup before sort 2026-12-09 22.00.01)"]


def test_sorted_view_honors_filter(music):
    music()
    out = server.playlist(action="tracks", playlist="Mix", sort_by="artist", filter="b")
    assert "B —" in out and "Album A" not in out


def test_accented_names_sort_under_their_letter():
    from applemusic_mcp import playlist_sort
    rows = [_row("x", "Zed"), _row("y", "Élise"), _row("z", "Eagles")]
    assert [rows[i]["artist"] for i in playlist_sort.order(rows, "artist")] == ["Eagles", "Élise", "Zed"]


def test_web_in_place_stops_if_the_playlist_changed(web, monkeypatch):
    fake = web()
    real = fake.add_tracks

    def add_then_user_adds(pid, items):
        out = real(pid, items)
        if pid == "p.NEW1":
            fake.pl["p.SRC"]["tracks"].append(dict(WEB_UNSORTED[0]))
        return out

    monkeypatch.setattr(server.amp_api, "add_tracks", add_then_user_adds)
    out = server._playlist_sort("Mix", in_place=True)
    assert out.startswith("Error") and "changed" in out
    assert len(fake.pl["p.SRC"]["tracks"]) == 4


def test_web_sort_retries_adds_while_a_new_playlist_propagates(web, monkeypatch):
    fake = web()
    real = fake.add_tracks
    tries = {"n": 0}

    def not_ready_yet(pid, items):
        tries["n"] += 1
        if pid == "p.NEW1" and tries["n"] == 1:
            return False, "HTTP 404"
        return real(pid, items)

    monkeypatch.setattr(server.amp_api, "add_tracks", not_ready_yet)
    monkeypatch.setattr(server.time, "sleep", lambda s: None)
    assert server._playlist_sort("Mix").startswith("Created")
