"""Pure parsers: ESPN's raw JSON -> store rows. No network, no league object; unit-tested on synthetic payloads.

Shapes (checked live Dec 18 2026):
- kona_player_info / kona_playercard `players[]`: {id, onTeamId, status (ONTEAM|FREEAGENT|WAIVERS), player: {
  fullName, proTeamId, defaultPositionId, eligibleSlots, injuryStatus, injured, lastNewsDate (ms), ownership:
  {percentOwned, percentStarted, percentChange}, injuryDetails (playercard only): {expectedReturnDate [y,m,d],
  outForSeason, type}, stats: [{seasonId, statSourceId (0 actual, 1 projection), statSplitTypeId (0 season,
  1/2/3 last 7/15/30, 5 one game), scoringPeriodId, externalId (game id for split 5), proTeamId, stats {id: v},
  appliedTotal}]}}. The playercard serves per-game lines for this season AND last season; older seasons: no.
- mRoster (all teams, one scoring period): teams[].roster.entries[] {playerId, lineupSlotId, acquisitionDate}
  (playerPoolEntry.appliedStatTotal there is not the period's FP: ignored).
- /communication/ topics[] {id, date, targetId, messages[] {id, messageTypeId, targetId (player), for, from, to}}.
- mMatchupScore schedule[] {id, matchupPeriodId, playoffTierType, winner, home/away {teamId, totalPoints,
  pointsByScoringPeriod {period: pts}}}.
- mTeam teams[] {id, record.overall {wins, losses, ties, pointsFor, pointsAgainst}, playoffSeed, waiverRank,
  transactionCounter.matchupAcquisitionTotals {matchup: n}}.
- site.api.espn.com NBA scoreboard events[] {id, date (UTC), season {year, type}, competitions[0] {status.type.name,
  competitors[] {team {id}, homeAway, score}}}.
- news (fantasy v3 players endpoint): {news: {feed[] {id, published (UTC), headline, story}}, bets[] {type,
  provider {name}, ...}}.
"""
import re
import unicodedata
from datetime import date, datetime, timezone

from espn_api.basketball.constant import STATS_MAP

from core.scoring import fantasy_points

# Counting stats kept on a line (ids 0-18 + MIN). Percentages and per-game ratios are derived, never stored.
COUNTING_IDS = [str(i) for i in range(19)] + ["40"]
MIN_ID, GS_ID, GP_ID = "40", "41", "42"
ACTUAL, PROJECTION = 0, 1
SEASON_SPLIT, GAME_SPLIT = 0, 5
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
SUMMARY_CHARS = 280


def norm_name(name: str) -> str:
    """'Nikola Jokić' -> 'nikola jokic'; drops Jr./III, dots, apostrophes, hyphens (same rule as the web news)."""
    s = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    s = re.sub(r"[.'`]", "", s)
    words = [w for w in re.split(r"[^a-z0-9]+", s) if w]
    while len(words) > 2 and words[-1] in SUFFIXES:
        words.pop()
    return " ".join(words)


def ms_to_local(ms) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000) if ms else None


def utc_to_local(s: str | None) -> datetime | None:
    """'2026-12-02T00:00Z' / '...:32Z' -> machine-local naive datetime."""
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().replace(tzinfo=None)


def line_from(stats: dict | None) -> dict[str, float]:
    """ESPN stat ids -> {abbr: value} for counting stats (zeros kept, so a line is complete)."""
    stats = stats or {}
    return {STATS_MAP[i]: float(stats[i]) for i in COUNTING_IDS if i in stats and stats[i] is not None}


def short(text: str, limit: int = SUMMARY_CHARS) -> str:
    """First sentences up to `limit` chars: a summary, never the full write-up."""
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text or "")).strip()
    if len(text) <= limit:
        return text
    out = ""
    for s in re.split(r"(?<=[.!?])\s+", text):
        if len(out) + len(s) + 1 > limit:
            break
        out = f"{out} {s}".strip()
    return out or text[: limit - 3].rstrip() + "..."


# ---------------- players ----------------

def player_row(entry: dict, now: datetime) -> dict:
    p = entry.get("player", entry)
    name = p.get("fullName") or f"{p.get('firstName', '')} {p.get('lastName', '')}".strip()
    return {"player_id": int(entry.get("id", p.get("id"))), "name": name, "norm_name": norm_name(name),
            "pro_team_id": p.get("proTeamId"), "default_pos_id": p.get("defaultPositionId"),
            "eligible_slots": list(p.get("eligibleSlots") or []), "first_seen": now, "last_seen": now}


def game_rows(entry: dict, now: datetime) -> list[dict]:
    """Per-game actual lines (split 5, source 0) for every season the payload carries."""
    p = entry.get("player", entry)
    pid = int(entry.get("id", p.get("id")))
    out = []
    for s in p.get("stats") or []:
        if s.get("statSourceId") != ACTUAL or s.get("statSplitTypeId") != GAME_SPLIT:
            continue
        ext = str(s.get("externalId") or "")
        if not ext.isdigit():
            continue
        st = s.get("stats") or {}
        out.append({"player_id": pid, "game_id": int(ext), "season": s.get("seasonId"),
                    "period": s.get("scoringPeriodId"), "pro_team_id": s.get("proTeamId"),
                    "minutes": float(st.get(MIN_ID) or 0.0),
                    "started": (1 if float(st[GS_ID] or 0) > 0 else 0) if GS_ID in st else None,
                    "line": line_from(st), "espn_fp": s.get("appliedTotal"), "updated": now})
    return out


def season_total_row(entry: dict, season: int) -> dict | None:
    """Season totals (source 0, split 0) for `season`; None when he has no such split (no NBA season)."""
    p = entry.get("player", entry)
    for s in p.get("stats") or []:
        if (s.get("seasonId") == season and s.get("statSourceId") == ACTUAL
                and s.get("statSplitTypeId") == SEASON_SPLIT):
            st = s.get("stats") or {}
            return {"player_id": int(entry.get("id", p.get("id"))), "season": season,
                    "gp": int(float(st.get(GP_ID) or 0)), "minutes": float(st.get(MIN_ID) or 0.0),
                    "line": line_from(st)}
    return None


def projection(entry: dict, season: int, scoring: dict | None = None) -> tuple[float | None, float | None, dict]:
    """ESPN's season projection (source 1, split 0): (FP per game under OUR scoring, projected GP, totals line)."""
    p = entry.get("player", entry)
    for s in p.get("stats") or []:
        if (s.get("seasonId") == season and s.get("statSourceId") == PROJECTION
                and s.get("statSplitTypeId") == SEASON_SPLIT):
            st = s.get("stats") or {}
            gp = float(st.get(GP_ID) or 0)
            line = line_from(st)
            fp = fantasy_points(line, scoring)
            return (round(fp / gp, 3) if gp and fp is not None else None), (gp or None), line
    return None, None, {}


def status_row(entry: dict, snap_id: int, season: int, card: dict | None = None,
               scoring: dict | None = None) -> dict:
    """One player's state at a snapshot. `card` = his kona_playercard entry (injuryDetails live only there)."""
    p = entry.get("player", entry)
    own = p.get("ownership") or {}
    det = ((card or {}).get("player") or {}).get("injuryDetails") or p.get("injuryDetails") or {}
    ret = det.get("expectedReturnDate")
    proj_fpg, proj_gp, proj_line = projection(entry, season, scoring)
    return {"snap_id": snap_id, "player_id": int(entry.get("id", p.get("id"))),
            "injury_status": p.get("injuryStatus") or "ACTIVE", "injured": bool(p.get("injured")),
            "out_for_season": bool(det.get("outForSeason")) if det else None,
            "expected_return": date(*ret).isoformat() if isinstance(ret, list) and len(ret) == 3 else None,
            "injury_type": det.get("type"),
            "pct_owned": own.get("percentOwned"), "pct_started": own.get("percentStarted"),
            "pct_change": own.get("percentChange"),
            "roster_status": entry.get("status"), "on_team_id": entry.get("onTeamId") or None,
            "pro_team_id": p.get("proTeamId"),
            "proj_fpg": proj_fpg, "proj_gp": proj_gp, "proj_line": proj_line,
            "last_news": ms_to_local(p.get("lastNewsDate"))}


def status_changes(prev: dict[int, tuple[str, str | None]], rows: list[dict], at: datetime,
                   source: str = "snapshot") -> list[dict]:
    """Injury tag changes between the previous snapshot ({pid: (status, expected_return)}) and this one.
    A player seen for the first time is not an event (seed, then diff). A moved return date is an event too."""
    out = []
    for r in rows:
        old = prev.get(r["player_id"])
        if old is None:
            continue
        if old[0] != r["injury_status"] or (r["injury_status"] != "ACTIVE" and old[1] != r["expected_return"]):
            out.append({"player_id": r["player_id"], "at": at, "old_status": old[0],
                        "new_status": r["injury_status"], "expected_return": r["expected_return"], "source": source})
    return out


# ---------------- league ----------------

def lineup_rows(roster_json: dict, season: int, period: int) -> list[dict]:
    out = []
    for t in roster_json.get("teams", []):
        for e in (t.get("roster") or {}).get("entries", []):
            out.append({"season": season, "period": period, "team_id": t.get("id"), "player_id": e.get("playerId"),
                        "slot_id": e.get("lineupSlotId"), "acquired": ms_to_local(e.get("acquisitionDate"))})
    return out


def transaction_rows(topics: list[dict], season: int) -> list[dict]:
    out = []
    for t in topics:
        for m in t.get("messages") or []:
            if not m.get("id"):
                continue
            out.append({"msg_id": str(m["id"]), "topic_id": str(t.get("id") or ""), "season": season,
                        "at": ms_to_local(m.get("date") or t.get("date")), "type_id": m.get("messageTypeId"),
                        "player_id": m.get("targetId"), "for_team": m.get("for"), "from_id": m.get("from"),
                        "to_id": m.get("to"),
                        "topic_period": t.get("targetId") if isinstance(t.get("targetId"), int) else None})
    return out


def matchup_rows(schedule: list[dict], season: int) -> tuple[list[dict], list[dict]]:
    """(matchups, team points per scoring period). Byes (no away side) keep away_id NULL."""
    ms, pts = [], []
    for m in schedule:
        home, away = m.get("home") or {}, m.get("away") or {}
        ms.append({"season": season, "matchup_id": m.get("id"), "matchup_period": m.get("matchupPeriodId"),
                   "home_id": home.get("teamId"), "away_id": away.get("teamId"),
                   "home_total": home.get("totalPoints"), "away_total": away.get("totalPoints"),
                   "winner": m.get("winner"), "playoff_tier": m.get("playoffTierType")})
        for side in (home, away):
            for per, v in (side.get("pointsByScoringPeriod") or {}).items():
                if str(per).isdigit() and side.get("teamId") is not None:
                    pts.append({"season": season, "period": int(per), "team_id": side["teamId"],
                                "matchup_period": m.get("matchupPeriodId"), "points": v})
    return ms, pts


def standing_rows(teams: list[dict], snap_id: int, matchup_period: int) -> list[dict]:
    out = []
    for t in teams:
        rec = (t.get("record") or {}).get("overall") or {}
        acq = ((t.get("transactionCounter") or {}).get("matchupAcquisitionTotals") or {}).get(str(matchup_period))
        out.append({"snap_id": snap_id, "team_id": t.get("id"), "wins": rec.get("wins"), "losses": rec.get("losses"),
                    "ties": rec.get("ties"), "points_for": rec.get("pointsFor"),
                    "points_against": rec.get("pointsAgainst"), "playoff_seed": t.get("playoffSeed"),
                    "waiver_rank": t.get("waiverRank"), "acq_used": int(acq) if acq is not None else 0})
    return out


# ---------------- NBA scoreboard ----------------

def scoreboard_rows(j: dict) -> list[dict]:
    out = []
    for ev in j.get("events") or []:
        comps = ev.get("competitions") or [{}]
        c = comps[0]
        tip = utc_to_local(ev.get("date"))
        sides = {x.get("homeAway"): x for x in c.get("competitors") or []}
        h, a = sides.get("home") or {}, sides.get("away") or {}

        def score(x):
            s = x.get("score")
            s = s.get("value") if isinstance(s, dict) else s
            try:
                return int(float(s))
            except (TypeError, ValueError):
                return None
        out.append({"game_id": int(ev["id"]), "season": (ev.get("season") or {}).get("year"),
                    "date": tip.date().isoformat() if tip else None, "tip": tip,
                    "home_id": int((h.get("team") or {}).get("id") or 0) or None,
                    "away_id": int((a.get("team") or {}).get("id") or 0) or None,
                    "home_score": score(h), "away_score": score(a),
                    "status": ((c.get("status") or {}).get("type") or {}).get("name"),
                    "season_type": (ev.get("season") or {}).get("type")})
    return out


def odds_rows(j: dict, now) -> list[dict]:
    """Pre-game lines on ESPN's scoreboard (events not started yet carry `odds`; final games don't)."""
    def num(x):
        try:
            return float(str(x).replace("+", ""))
        except (TypeError, ValueError):
            return None

    out = []
    for ev in j.get("events") or []:
        c = (ev.get("competitions") or [{}])[0]
        for o in c.get("odds") or []:
            ps = ((o.get("pointSpread") or {}).get("home") or {}).get("close") or {}
            ml = o.get("moneyline") or {}
            hml = num(((ml.get("home") or {}).get("close") or {}).get("odds"))
            aml = num(((ml.get("away") or {}).get("close") or {}).get("odds"))
            spread = num(ps.get("line"))
            out.append({"game_id": int(ev["id"]), "fetched_at": now,
                        "provider": ((o.get("provider") or {}).get("name") or "?"),
                        "home_spread": spread if spread is not None else num(o.get("spread")),
                        "over_under": num(o.get("overUnder")),
                        "home_ml": int(hml) if hml is not None else None,
                        "away_ml": int(aml) if aml is not None else None,
                        "details": o.get("details")})
    return out


def pro_schedule_rows(pro_schedule: dict, season: int) -> tuple[list[dict], list[dict]]:
    """espn-api's league.pro_schedule {team_id: {period: [{id, date ms, ...}]}} -> (games, periods)."""
    games: dict[int, dict] = {}
    for team_id, sched in pro_schedule.items():
        for per, gs in sched.items():
            if not str(per).isdigit():
                continue
            for g in gs:
                tip = ms_to_local(g.get("date"))
                row = games.setdefault(int(g["id"]), {"game_id": int(g["id"]), "season": season,
                                                      "date": tip.date().isoformat() if tip else None, "tip": tip,
                                                      "period": int(per), "home_id": None, "away_id": None})
                if g.get("homeProTeamId"):
                    row["home_id"], row["away_id"] = g.get("homeProTeamId"), g.get("awayProTeamId")
                elif row["home_id"] is None:
                    row["home_id"] = int(team_id)
    by_period: dict[int, list[dict]] = {}
    for g in games.values():
        by_period.setdefault(g["period"], []).append(g)
    periods = [{"season": season, "period": p, "date": min(x["date"] for x in gs if x["date"]), "n_games": len(gs)}
               for p, gs in sorted(by_period.items()) if any(x["date"] for x in gs)]
    return list(games.values()), periods


# ---------------- news ----------------

def espn_news_rows(payload: dict, player_id: int, player_name: str, now: datetime) -> list[dict]:
    feed = ((payload or {}).get("news") or {}).get("feed") or []
    out = []
    for it in feed:
        if not it.get("id"):
            continue
        out.append({"uid": f"espn:{it['id']}", "source": "ESPN", "player_id": player_id, "player_name": player_name,
                    "published": utc_to_local(it.get("published")), "date_only": False,
                    "headline": (it.get("headline") or "")[:400], "summary": short(it.get("story") or ""),
                    "first_seen": now, "dup_of": None})
    return out


def prop_rows(payload: dict, player_id: int, now: datetime) -> list[dict]:
    out = []
    for b in (payload or {}).get("bets") or []:
        out.append({"player_id": player_id, "fetched_at": now, "prop_type": b.get("type") or "",
                    "provider": ((b.get("provider") or {}).get("name")) or "", "data": b})
    return out


def web_news_rows(items: list[dict], name_to_id: dict[str, int | None], now: datetime) -> list[dict]:
    """cache/web_news.json items (RotoWire / NBC) -> news rows. Player matched by normalized name only when the
    name is unique among known players (never guessed)."""
    out = []
    for i in items:
        uid = i.get("uid")
        if not uid:
            continue
        out.append({"uid": uid, "source": i.get("source"), "player_id": name_to_id.get(norm_name(i.get("player", ""))),
                    "player_name": i.get("player"), "published": i.get("published"),
                    "date_only": bool(i.get("date_only")), "headline": (i.get("headline") or "")[:400],
                    "summary": short(i.get("summary") or ""), "first_seen": i.get("seen_at") or now, "dup_of": None})
    return out
