"""Normalized player view, valued under OUR scoring (not ESPN's display)."""
from dataclasses import dataclass

from .scoring import fantasy_points, fp_per_minute

BASE_POSITIONS = ("PG", "SG", "SF", "PF", "C")


@dataclass
class PlayerView:
    name: str
    pro_team: str
    position: str
    eligible: list[str]
    slot: str
    injury: str
    gp: int
    mpg: float | None
    fpg_season: float | None
    fpg_l7: float | None
    fpg_l15: float | None
    fpg_l30: float | None
    fpg_proj: float | None
    fpm_l15: float | None
    espn_avg: float | None  # ESPN's applied average, for cross-checking our formula

    @property
    def mismatch(self) -> bool:
        if self.fpg_season is None or not self.espn_avg:
            return False
        return abs(self.fpg_season - self.espn_avg) > 0.5

    @classmethod
    def from_espn(cls, p, year: int) -> "PlayerView":
        def avg(split: str) -> dict | None:
            return (p.stats.get(f"{year}_{split}") or {}).get("avg")

        def played(line: dict | None) -> dict | None:
            # ESPN returns all-zero splits for players with no games in the window.
            # avg["GP"] is always 1.0 (GP/GP), so test minutes instead.
            return line if line and (line.get("MIN") or 0) > 0 else None

        season, l15 = played(avg("total")), played(avg("last_15"))
        return cls(
            name=p.name,
            pro_team=p.proTeam,
            position=p.position,
            eligible=[pos for pos in BASE_POSITIONS if pos in p.eligibleSlots],
            slot=p.lineupSlot,
            injury=p.injuryStatus or "ACTIVE",
            gp=int(((p.stats.get(f"{year}_total") or {}).get("total") or {}).get("GP", 0) or 0),
            mpg=(season or {}).get("MIN"),
            fpg_season=fantasy_points(season),
            fpg_l7=fantasy_points(played(avg("last_7"))),
            fpg_l15=fantasy_points(l15),
            fpg_l30=fantasy_points(played(avg("last_30"))),
            fpg_proj=fantasy_points(avg("projected")),
            fpm_l15=fp_per_minute(l15),
            espn_avg=p.avg_points or None,
        )
