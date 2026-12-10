"""Apple's library search returns nothing for "title artist"; an empty
multi-word search retries on its two longest words and keeps rows that
contain every word. Ported from zongwei-tang's fork (d920f9e3)."""

from unittest.mock import MagicMock

from applemusic_mcp import server


def _reply(rows_by_term, calls):
    def get(url, headers=None, params=None, timeout=None):
        calls.append(params["term"])
        r = MagicMock(status_code=200)
        r.raise_for_status = lambda: None
        r.json.return_value = {"results": {"library-songs": {"data": rows_by_term.get(params["term"], [])}}}
        return r

    return get


def _song(i, name, artist, album="A"):
    return {"id": i, "type": "library-songs", "attributes": {"name": name, "artistName": artist, "albumName": album}}


def test_title_and_artist_finds_the_song(monkeypatch):
    calls = []
    rows = {"Idol": [_song("i.X", "Idol", "YOASOBI"), _song("i.Z", "Idol", "Someone")]}
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server.requests, "get", _reply(rows, calls))
    out = server._library_search("Idol YOASOBI")
    assert "YOASOBI" in out and "Someone" not in out
    assert calls == ["Idol YOASOBI", "YOASOBI", "Idol"]


def test_single_word_has_no_retry(monkeypatch):
    calls = []
    monkeypatch.setattr(server, "APPLESCRIPT_AVAILABLE", False)
    monkeypatch.setattr(server, "get_headers", lambda: {})
    monkeypatch.setattr(server.requests, "get", _reply({}, calls))
    out = server._library_search("Nothing")
    assert "No songs found" in out
    assert calls == ["Nothing"]
