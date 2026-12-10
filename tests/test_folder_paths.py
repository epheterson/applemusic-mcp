"""Issue #87: nested folder paths on macOS.

Music.app's dictionary gives a folder playlist no folder playlist elements, so
`first folder playlist of someFolder whose name is "B"` always fails. A child
is found by matching its parent's persistent ID instead. Checked live against
Music.app; these tests pin the generated script and the tree building."""

from unittest.mock import MagicMock

from applemusic_mcp import applescript as asc
from applemusic_mcp import server


def _scripts(monkeypatch, output="LEAF"):
    seen = []

    def run(script):
        seen.append(script)
        return True, output

    monkeypatch.setattr(asc, "run_applescript", run)
    return seen


class TestResolvePath:
    def test_children_are_found_by_parent_id(self):
        script = asc._resolve_folder_path_applescript("A/B/C")
        assert "folder playlist of targetFolder" not in script
        assert "persistent ID of parent of" in script
        assert "Subfolder not found: B" in script and "Subfolder not found: C" in script

    def test_top_level_is_preferred_for_the_first_part(self):
        script = asc._resolve_folder_path_applescript("A/B")
        # A folder with no parent wins over a same-named nested one.
        assert "get parent of" in script

    def test_folder_id_is_accepted(self):
        script = asc._resolve_folder_path_applescript("D77D7AD26A8F1FC9")
        assert 'persistent ID is "D77D7AD26A8F1FC9"' in script

    def test_plain_name_does_not_try_an_id(self):
        assert "persistent ID is" not in asc._resolve_folder_path_applescript("Workout")


class TestCreatePath:
    def test_nested_levels_are_made_inside_the_parent(self, monkeypatch):
        seen = _scripts(monkeypatch)
        assert asc.create_folder_path("A/B/C") == (True, "LEAF")
        script = seen[0]
        assert "folder playlist of folder" not in script
        assert "make new folder playlist at parentFolder" in script
        # Moving a folder into a folder doesn't stick in Music.app.
        assert "move targetFolder" not in script
        # Existing levels are reused, not recreated.
        assert "persistent ID of parent of" in script

    def test_single_level_reuses_an_existing_folder(self, monkeypatch):
        seen = _scripts(monkeypatch)
        asc.create_folder_path("Workout")
        assert 'every folder playlist whose name is "Workout"' in seen[0]
        assert "matches is {}" in seen[0]


class TestFolderTree:
    def test_same_name_folders_keep_their_own_playlists(self, monkeypatch):
        # Two folders named B: one top-level, one inside A. Each has a playlist.
        rows = "\x1e".join(
            [
                "F\tA1\t\tA",
                "F\tB1\t\tB",
                "F\tB2\tA1\tB",
                "F\tC1\tB2\tC",
                "P\tp1\tB1\tTop B song list",
                "P\tp2\tB2\tNested B song list",
                "P\tp3\tC1\tDeep list",
                "P\tp4\t\tLoose list",
            ]
        )
        _scripts(monkeypatch, rows)
        ok, tree = asc.get_folder_tree()
        assert ok
        assert tree == "\n".join(
            [
                "[A]",
                "  [B]",
                "    Nested B song list",
                "    [C]",
                "      Deep list",
                "[B]",
                "  Top B song list",
                "Loose list",
            ]
        )

    def test_error_passes_through(self, monkeypatch):
        monkeypatch.setattr(asc, "run_applescript", lambda s: (False, "boom"))
        assert asc.get_folder_tree() == (False, "boom")


def test_create_in_existing_single_folder_does_not_make_a_duplicate(monkeypatch):
    """`create_folder` always makes a new folder, so using it to "ensure" the
    folder exists left an empty duplicate every time."""
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", True)
    mock_asc = MagicMock()
    mock_asc.create_folder_path.return_value = (True, "F1")
    mock_asc.move_to_folder.return_value = (True, "Moved 'Test' to folder 'Workout'")
    monkeypatch.setattr(server, "asc", mock_asc)
    monkeypatch.setattr(server, "_playlist_create", lambda n, d: "Created playlist 'Test'")
    out = server._playlist_create_in_folder("Test", "Workout")
    assert "Error" not in out
    mock_asc.create_folder.assert_not_called()
    mock_asc.create_folder_path.assert_called_once_with("Workout")


def test_tree_names_with_line_breaks_stay_whole(monkeypatch):
    _scripts(monkeypatch, "F\tf1\t\tTwo\nLines\x1eP\tp1\tf1\tSong\nList")
    assert asc.get_folder_tree() == (True, "[Two Lines]\n  Song List")


def test_moving_a_folder_is_refused_not_faked(monkeypatch):
    """`move <folder> to <folder>` reports success but doesn't stick (checked
    live), so moving a folder must refuse instead of claiming it moved."""
    seen = _scripts(monkeypatch, "ERROR:x")
    asc.move_to_folder("Chill", "Summer")
    assert "class of targetPlaylist is folder playlist" in seen[0]
    assert seen[0].index("class of targetPlaylist") < seen[0].index("move targetPlaylist")


def test_move_to_root_keeps_the_original_when_the_copy_is_short(monkeypatch):
    """A refused track used to stop the copy, and the original was deleted anyway."""
    seen = _scripts(monkeypatch, "ERROR:x")
    asc.move_to_root("Chill")
    script = seen[0]
    guard = script.index("if got is not wanted then")
    bail = script.index("return \"ERROR:", guard)
    assert guard < script.index("delete newPlaylist") < bail < script.index("delete targetPlaylist")
