"""Read-only access to the ESPN league. Nothing here writes to ESPN."""
from espn_api.basketball import League
from espn_api.requests.espn_requests import ESPNAccessDenied, ESPNInvalidLeague, ESPNUnknownError

from . import league_settings
from .config import Config, load_config


class ESPNAuthError(RuntimeError):
    pass


AUTH_HELP = ("ESPN cookies are missing or expired. Log in at espn.com, copy fresh espn_s2 and SWID "
             "cookie values into .env, and rerun.")


def get_league(cfg: Config | None = None) -> League:
    """The league, with its LeagueSettings read and activated for this run (core/league_settings.py)."""
    cfg = cfg or load_config()
    try:
        league = League(league_id=cfg.league_id, year=cfg.year, espn_s2=cfg.espn_s2, swid=cfg.swid)
        league_settings.activate(league_settings.from_league(league))
        return league
    except ESPNAccessDenied:
        raise ESPNAuthError(AUTH_HELP) from None
    except ESPNInvalidLeague:
        raise ESPNAuthError(f"League {cfg.league_id} not found for {cfg.year}. Check ESPN_LEAGUE_ID / "
                            "ESPN_YEAR; for a private league this can also mean the cookies are bad.") from None
    except ESPNUnknownError as e:
        # Never include request details: they can carry cookie headers.
        raise ESPNAuthError(f"ESPN request failed ({e}). If this persists, refresh cookies. {AUTH_HELP}") from None


NETWORK_ERRORS = ()   # filled below: requests' connection/timeout errors (a PC just woke, Wi-Fi not up yet)
try:
    import requests as _rq
    NETWORK_ERRORS = (_rq.exceptions.ConnectionError, _rq.exceptions.Timeout)
except ImportError:  # pragma: no cover
    pass


def get_league_retry(cfg: Config | None = None, attempts: int = 6, wait_s: float = 30.0, sleep=None) -> League:
    """get_league(), retrying network errors (DNS, connection refused, timeouts) `attempts` times, `wait_s` apart.
    A scheduled run right after the PC wakes often has no network for a minute; without this the 08:00 report
    and the 01:30 post-final run were lost to a single DNS failure. Auth / config errors are never retried."""
    import time
    sleep = sleep or time.sleep
    for i in range(attempts):
        try:
            return get_league(cfg)
        except NETWORK_ERRORS:
            if i == attempts - 1:
                raise
            sleep(wait_s)
    raise RuntimeError("unreachable")


def norm_guid(s: str) -> str:
    return str(s or "").strip().strip("{}").lower()


def owner_ids(team) -> set[str]:
    """Member GUIDs that own a team (espn-api's Team.owners: dicts with an `id`, or plain ids)."""
    out = set()
    for o in getattr(team, "owners", None) or []:
        out.add(norm_guid(o.get("id") if isinstance(o, dict) else o))
    return out


def find_team(teams, swid: str, team_id: int | None = None):
    """The user's team: ESPN_TEAM_ID if set, else the team whose owners include the logged-in SWID."""
    if team_id is not None:
        for t in teams:
            if t.team_id == team_id:
                return t
        raise LookupError(f"ESPN_TEAM_ID={team_id} is not a team in this league "
                          f"(ids: {', '.join(str(t.team_id) for t in teams)}).")
    me = norm_guid(swid)
    hits = [t for t in teams if me and me in owner_ids(t)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        raise LookupError("No team in this league is owned by the ESPN login in .env (ESPN_SWID). "
                          "Check the cookies, or set ESPN_TEAM_ID.")
    raise LookupError(f"The ESPN login owns {len(hits)} teams here (ids "
                      f"{', '.join(str(t.team_id) for t in hits)}). Set ESPN_TEAM_ID to pick one.")


def get_my_team(league: League, cfg: Config | None = None):
    cfg = cfg or load_config()
    return find_team(league.teams, cfg.swid, cfg.team_id)
