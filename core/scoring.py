"""Fantasy points under the league's scoring (core/league_settings.py, read from ESPN's scoringItems)."""
from core.league_settings import current


def fantasy_points(stats: dict | None, scoring: dict[str, float] | None = None) -> float | None:
    """Fantasy points for a stat line (totals or per-game averages). None if no stats.

    `scoring` defaults to the run's league settings.
    """
    if not stats:
        return None
    weights = current().scoring if scoring is None else scoring
    return sum(weight * float(stats.get(stat, 0) or 0) for stat, weight in weights.items())


def fp_per_minute(stats: dict | None) -> float | None:
    """FP per minute from a per-game average line (uses MIN = minutes per game)."""
    fp = fantasy_points(stats)
    minutes = float((stats or {}).get("MIN", 0) or 0)
    if fp is None or minutes <= 0:
        return None
    return fp / minutes
