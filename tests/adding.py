"""How tests reach the parts of ``playlist(action="add")`` below the tool itself."""

from applemusic_mcp import server


def add_over_the_web(playlist, track, artist="", **options):
    """An add through Apple's web player API, as off macOS, on any machine."""
    return server._playlist_add(playlist, track, artist=artist, web=True, **options)


def report(*results, playlist="Jazz"):
    """What an add reports: one (status, text) for each song."""
    return server._AddReport(playlist, [server._SongResult(*r) for r in results])
