import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.news_monitor import recent_news, tag  # noqa: E402


def test_flags():
    assert tag("Black won't start Sunday's game against Detroit.") == {"role"}
    assert tag("Black (back) is available for Sunday's game") == {"injury"}
    assert tag("Gobert was waived by Minnesota") == {"roster"}
    assert tag("Collins scored 20 points in a win") == set()


def test_recent_filter_and_order():
    now = datetime(2026, 12, 7, 23)
    p = SimpleNamespace(news=[
        {"published": "2026-11-20T10:00:00Z", "headline": "old", "story": ""},
        {"published": "2026-12-03T10:00:00Z", "headline": "Magic vs Mavs: Game Highlights", "story": ""},
        {"published": "2026-12-01T10:00:00Z", "headline": "a", "story": "<p>out with ankle sprain</p>"},
        {"published": "2026-12-05T10:00:00Z", "headline": "b", "story": "will start"},
    ])
    items = recent_news(p, days=10, now=now)
    assert [i.headline for i in items] == ["b", "a"]
    assert items[1].story == "out with ankle sprain" and items[1].flags == {"injury"}


def test_espn_columns_that_only_mention_a_player_are_not_his_news():
    from agents.news_monitor import mentions_early
    assert mentions_early("Charles Bassey", "", "With Draymond Green (shoulder) cleared to play, Bassey will return "
                          "to the bench. The 26-year-old has appeared in 22 games.")
    assert mentions_early("Wendell Carter Jr.", "Magic notes", "Carter gave Orlando another steady performance.")
    assert not mentions_early("Wendell Carter Jr.", "", "With the NBA Cup in the books, the regular season gets a "
                              "little more regular. Saturday presents a busy slate. Carter is a fine start.")
    assert not mentions_early("Daniel Gafford", "Week 9 forecast", 'The NBA tips off this week with a huge, '
                              '11-game slate. This is a "middle" week.')
