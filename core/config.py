"""Loads settings from .env. Cookie values are never printed or logged."""
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    league_id: int
    year: int
    espn_s2: str = field(repr=False)
    swid: str = field(repr=False)
    team_id: int | None = None   # optional override; by default the team is found from the SWID login

    def __repr__(self) -> str:  # belt-and-braces: never show cookies
        return (f"Config(league_id={self.league_id}, year={self.year}, team_id={self.team_id}, "
                f"espn_s2=<redacted>, swid=<redacted>)")


def load_config() -> Config:
    load_dotenv(ROOT / ".env")
    missing = [k for k in ("ESPN_LEAGUE_ID", "ESPN_S2", "ESPN_SWID") if not os.getenv(k)]
    if missing:
        raise ConfigError(
            f"Missing in .env: {', '.join(missing)}. Copy .env.example to .env and fill them in "
            "(espn_s2 and SWID are cookies from espn.com while logged in).")
    team = os.getenv("ESPN_TEAM_ID", "").strip()
    if team and not team.isdigit():
        raise ConfigError("ESPN_TEAM_ID must be a number (the teamId in your ESPN team page URL), or empty.")
    return Config(
        league_id=int(os.environ["ESPN_LEAGUE_ID"]),
        year=int(os.getenv("ESPN_YEAR", "2027")),
        espn_s2=os.environ["ESPN_S2"],
        swid=os.environ["ESPN_SWID"],
        team_id=int(team) if team else None,
    )
