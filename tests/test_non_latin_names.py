"""Names in non-Latin scripts used to normalize to "" and all compare equal.
Fix and tests ported from zongwei-tang's fork (e8fe0939)."""

import pytest

from applemusic_mcp import server


@pytest.mark.parametrize(
    "a,b",
    [
        ("分手總要在雨天", "吻別"),
        ("夜に駆ける", "群青"),
        ("はがゆい唇", "はかゆい唇"),  # the voicing mark matters
        ("Кино", "Звезда"),
        ("사랑", "이별"),
    ],
)
def test_distinct_titles_stay_distinct(a, b):
    assert server._normalize_for_match(a) != server._normalize_for_match(b)
    assert server._normalize_for_match(a)


def test_full_width_and_spacing_fold():
    assert server._normalize_for_match("ＹＯＡＳＯＢＩ") == "yoasobi"
    assert server._normalize_for_match("アイドル!") == server._normalize_for_match("アイドル")
    assert server._normalize_for_match("ｱｲﾄﾞﾙ") == server._normalize_for_match("アイドル")


def test_latin_accents_still_fold():
    assert server._normalize_for_match("Björk") == "bjork"
    assert server._normalize_for_match("Itʼs") == "its"


def test_fuzzy_variations_keep_cjk():
    variations, _ = server._normalize_with_tracking("分手總要在雨天")
    assert variations == ["分手總要在雨天"]


def test_fuzzy_match_picks_the_right_japanese_playlist():
    items = [{"name": "群青"}, {"name": "夜に駆ける"}]
    matched, _ = server._fuzzy_match_entity("夜に駆ける", items, lambda x: x["name"])
    assert matched == {"name": "夜に駆ける"}
    missing, _ = server._fuzzy_match_entity("アイドル", items, lambda x: x["name"])
    assert missing is None


def test_emoji_only_query_does_not_match_anything():
    """An emoji-only query normalizes to "", which used to fuzzy-match the first
    candidate in pass 3."""
    items = [{"name": "Chill"}, {"name": "Gym"}]
    matched, _ = server._fuzzy_match_entity("🔥", items, lambda x: x["name"])
    assert matched is None


def test_vowel_signs_keep_titles_apart():
    assert server._strip_symbols("किताब") != server._strip_symbols("कतब")
    assert server._strip_symbols("Itʼs a song!") == "Its a song"
