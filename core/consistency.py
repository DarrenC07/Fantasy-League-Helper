"""Game-by-game fantasy production and how consistent it is, under OUR scoring.

Real points (PTS) are a poor proxy: missed shots cost -1 (FGA) and -1 (FTA), turnovers -2,
while steals/blocks are +4 and assists +2. A low-usage defender can out-score a volume
scorer. So everything here is built from per-game FP, not PPG.
"""
import statistics
from dataclasses import dataclass

from .scoring import fantasy_points

GOOD_GAME = 25.0   # "useful start" threshold, about a replacement-level UTIL in this league
BUST_GAME = 15.0


@dataclass
class Game:
    period: int
    minutes: float
    pts: float
    fp: float
    espn_fp: float | None  # ESPN's applied total, cross-check


def game_log(player, year: int) -> list[Game]:
    """Games actually played (MIN > 0), oldest first. Needs per-game splits (league.player_info)."""
    out = []
    for key, split in player.stats.items():
        if not key.isdigit():
            continue
        tot = split.get("total") or {}
        if (tot.get("MIN") or 0) <= 0:
            continue  # DNP / inactive day
        out.append(Game(int(key), tot["MIN"], tot.get("PTS", 0), fantasy_points(tot), split.get("applied_total")))
    return sorted(out, key=lambda g: g.period)


@dataclass
class Consistency:
    games: int
    mean: float
    median: float
    stdev: float
    floor: float        # 25th percentile game
    ceiling: float      # 75th percentile game
    good_rate: float    # share of games >= GOOD_GAME
    bust_rate: float    # share of games < BUST_GAME
    fp_per_pt: float    # FP generated per real point scored (>1 = value beyond scoring)
    last5: float
    min_last5: float
    min_season: float

    @property
    def cv(self) -> float:
        """Coefficient of variation: stdev / mean. Lower = steadier."""
        return self.stdev / self.mean if self.mean else float("inf")

    @property
    def label(self) -> str:
        if self.games < 5:
            return "small sample"
        if self.cv <= 0.30 and self.bust_rate <= 0.10:
            return "steady"
        if self.cv >= 0.50 or self.bust_rate >= 0.30:
            return "volatile"
        return "average"


def consistency(log: list[Game]) -> Consistency | None:
    if not log:
        return None
    fps = [g.fp for g in log]
    q = statistics.quantiles(fps, n=4) if len(fps) >= 2 else [fps[0]] * 3
    pts = sum(g.pts for g in log)
    last5 = log[-5:]
    return Consistency(
        games=len(log),
        mean=statistics.fmean(fps),
        median=statistics.median(fps),
        stdev=statistics.pstdev(fps),
        floor=q[0],
        ceiling=q[2],
        good_rate=sum(f >= GOOD_GAME for f in fps) / len(fps),
        bust_rate=sum(f < BUST_GAME for f in fps) / len(fps),
        fp_per_pt=sum(fps) / pts if pts else float("inf"),
        last5=statistics.fmean(g.fp for g in last5),
        min_last5=statistics.fmean(g.minutes for g in last5),
        min_season=statistics.fmean(g.minutes for g in log),
    )
