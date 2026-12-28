"""The NBA's official injury report: every player's status for a game as his team filed it.

The league publishes a PDF every 15 minutes (Out / Doubtful / Questionable / Probable / Available per game, with the
reason) and keeps the past ones online, so unlike ESPN's tag the status before any tip this season can still be read.
It gives no return dates, and it doesn't decide IR eligibility: ESPN's own tag does.

- `sync(con, slots, now)` fetches the reports stamped at `slots`, one at a time with a pause, into the store
  (official_reports, official_status); a stored one is never fetched again. The PDFs are kept in cache/injury_reports.
- `slots(con, first day, last day)` = the last report online LEAD before each tip: what the pre-tip re-check reads.
  `due(con, now, since)` = those already online.
- `OfficialTags.asof(day, when)` -> {player_id: status} for the games of `day` from the last report online by `when`.
  A report counts as online LAG after its stamp (measured: 4-9 seconds).

Layout: words come cell by cell, row by row. A cell belongs to the column whose heading it stands under; a word left of
the last one starts a new row. Date and team are printed on their first row only and carry down, across pages too. A
layout this doesn't recognise (a heading, team or status it doesn't know) raises LayoutError: a changed report must
not turn into wrong tags.

For private use: the reports and what is read from them stay in cache/ (gitignored). See the NBA.com terms of use.
"""
import io
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from core.config import ROOT
from engine import store
from engine.espn_parse import norm_name

ET = ZoneInfo("America/New_York")
URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{stamp}.pdf"
PDF_DIR = ROOT / "cache" / "injury_reports"
EVERY = timedelta(minutes=15)
LAG = timedelta(minutes=1)              # a report counts as online this long after its stamp
LEAD = timedelta(minutes=45)            # decisions are made this long before a tip (core/run_schedule)
LATE = timedelta(hours=2)               # not served this long after its stamp: it never will be
STEPS_BACK = 3                          # reports tried before a missing one
PAUSE_S = 1.5                           # between requests (the host's robots.txt asks for 1 second)
STATUSES = ("OUT", "DOUBTFUL", "QUESTIONABLE", "PROBABLE", "AVAILABLE")
NOT_SUBMITTED = "NOT_SUBMITTED"         # the team's own row until it files its list
COLUMNS = (("date", "Game Date"), ("time", "Game Time"), ("matchup", "Matchup"), ("team", "Team"),
           ("player", "Player Name"), ("status", "Current Status"), ("reason", "Reason"))

# Team nickname (the last word of the full name) -> ESPN pro team id.
TEAMS = {"Hawks": 1, "Celtics": 2, "Pelicans": 3, "Bulls": 4, "Cavaliers": 5, "Mavericks": 6, "Nuggets": 7, "Pistons": 8,
         "Warriors": 9, "Rockets": 10, "Pacers": 11, "Clippers": 12, "Lakers": 13, "Heat": 14, "Bucks": 15,
         "Timberwolves": 16, "Nets": 17, "Knicks": 18, "Magic": 19, "76ers": 20, "Suns": 21, "Blazers": 22, "Kings": 23,
         "Spurs": 24, "Thunder": 25, "Jazz": 26, "Wizards": 27, "Raptors": 28, "Grizzlies": 29, "Hornets": 30}

Token = tuple[float, float, str]        # (x, y, word), in reading order


class LayoutError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Row:
    date: str
    team_id: int
    player: str                # "First Last"; "" = the team's own row (NOT_SUBMITTED)
    status: str
    reason: str


@dataclass
class Report:
    at: datetime               # the report's stamp, machine-local like every time in the store
    rows: list[Row] = field(default_factory=list)


def to_et(local: datetime) -> datetime:
    return local.astimezone(ET).replace(tzinfo=None)


def from_et(et: datetime) -> datetime:
    return et.replace(tzinfo=ET).astimezone().replace(tzinfo=None)


# ---------------- reading a report ----------------

def read_tokens(pdf: bytes) -> list[list[Token]]:
    """Every word of the PDF with its place, page by page."""
    from pypdf import PdfReader
    pages = []
    for p in PdfReader(io.BytesIO(pdf)).pages:
        words: list[Token] = []

        def visit(text, cm, tm, _font, _size, words=words):
            if text.strip():
                words.append((cm[4] + tm[4] * cm[0], cm[5] + tm[5] * cm[3], text.strip()))
        p.extract_text(visitor_text=visit)
        pages.append(words)
    return pages


def _take(tokens: list[Token], at: int, phrase: str) -> int:
    """The index after `phrase` when the words from `at` spell it, else LayoutError."""
    end = at + len(phrase.split())
    got = " ".join(t[2] for t in tokens[at:end])
    if got != phrase:
        raise LayoutError(f"expected {phrase!r}, found {got[:60]!r}")
    return end


def parse(pages: list[list[Token]]) -> Report:
    report, edges = None, []
    cells: dict[str, list[str]] = {}
    now_at = {"date": "", "team": ""}
    last = len(COLUMNS)

    def close() -> None:
        if cells:
            _add(report, {k: " ".join(v) for k, v in cells.items()}, now_at)
            cells.clear()

    for n, tokens in enumerate(pages):
        i = _take(tokens, 0, "Injury Report:")
        stamp = " ".join(t[2] for t in tokens[i:i + 3])
        i = _take(tokens, i + 3, f"Page {n + 1} of {len(pages)}")
        if n == 0:
            try:
                report = Report(from_et(datetime.strptime(stamp, "%m/%d/%y %I:%M %p")))
            except ValueError as e:
                raise LayoutError(f"no time stamp in {stamp!r}") from e
            for _, title in COLUMNS:
                edges.append(tokens[i][0] if i < len(tokens) else 0.0)
                i = _take(tokens, i, title)
        for x, _, word in tokens[i:]:
            col = sum(x >= e - 1 for e in edges) - 1
            if col < 0:
                raise LayoutError(f"{word!r} stands left of the first column")
            if col < last:
                close()
            cells.setdefault(COLUMNS[col][0], []).append(word)
            last = col
    close()
    return report


def _add(report: Report, cell: dict[str, str], now_at: dict) -> None:
    """One printed row into `report`; `now_at` = the date and team of the rows above."""
    if "date" in cell:
        try:
            now_at["date"] = datetime.strptime(cell["date"], "%m/%d/%Y").date().isoformat()
        except ValueError as e:
            raise LayoutError(f"no game date in {cell['date']!r}") from e
    if "team" in cell:
        now_at["team"] = TEAMS.get(cell["team"].split()[-1])
        if now_at["team"] is None:
            raise LayoutError(f"unknown team {cell['team']!r}")
    reason, player = cell.get("reason", ""), cell.get("player", "")
    if not player:
        if reason.upper() == "NOT YET SUBMITTED":
            report.rows.append(Row(now_at["date"], now_at["team"], "", NOT_SUBMITTED, ""))
        elif reason or "status" in cell:
            raise LayoutError(f"a row without a player: {cell}")
        return
    status = cell.get("status", "").upper()
    if status not in STATUSES:
        raise LayoutError(f"unknown status {status!r}")
    family, _, first = player.replace("- ", "-").rpartition(", ")
    name = f"{first} {family.replace(',', '')}".strip()
    report.rows.append(Row(now_at["date"], now_at["team"], name, status, reason))


# ---------------- players ----------------

class Matcher:
    """(name, ESPN team id) -> player_id: by name and team, by name alone when only one player has it, then by looser
    spellings (family name first, a word split at an accent, a longer or shorter first name on the same team). None when
    that doesn't settle it (never guessed)."""

    def __init__(self, con):
        self._name: dict[str, set[int]] = defaultdict(set)
        self._team: dict[tuple[str, int], set[int]] = defaultdict(set)
        self._family: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
        self._joined: dict[str, set[int]] = defaultdict(set)            # the name's letters without the spaces
        teams = defaultdict(set)
        for pid, team in con.execute("SELECT DISTINCT player_id, pro_team_id FROM player_games WHERE season = "
                                     "(SELECT MAX(season) FROM player_games)"):
            teams[pid].add(team)
        for pid, norm, team in con.execute("SELECT player_id, norm_name, pro_team_id FROM players"):
            self._name[norm].add(pid)
            for words in (norm.split(), norm.split()[::-1]):
                self._joined["".join(words)].add(pid)
            first, _, family = norm.partition(" ")
            for t in teams[pid] | {team}:
                self._team[(norm, t)].add(pid)
                self._family[(family, t)].add((first, pid))

    def __call__(self, name: str, team: int) -> int | None:
        norm = norm_name(name)
        first, _, family = norm.partition(" ")
        alike = {pid for f, pid in self._family.get((family, team), ()) if f.startswith(first) or first.startswith(f)}
        for ids in (self._team.get((norm, team), ()), self._name.get(norm, ()), self._joined.get(norm.replace(" ", ""), ()),
                    alike):
            if ids:
                return next(iter(ids)) if len(ids) == 1 else None
        return None


# ---------------- fetching ----------------

def report_url(at: datetime) -> str:
    et = to_et(at)
    return URL.format(stamp=f"{et:%Y-%m-%d}_{et.hour % 12 or 12:02d}_{et.minute:02d}{'AM' if et.hour < 12 else 'PM'}")


def latest_slot(when: datetime) -> datetime:
    """The stamp of the last report online at `when`."""
    t = when - LAG
    return t.replace(minute=t.minute - t.minute % 15, second=0, microsecond=0)


def slots(con, first: str, last: str) -> list[datetime]:
    """The last report online LEAD before each tip from day `first` to day `last`."""
    return sorted({latest_slot(datetime.fromisoformat(r[0]) - LEAD) for r in con.execute(
        "SELECT DISTINCT tip FROM nba_games WHERE date BETWEEN ? AND ? AND season_type IN (2, 5) AND tip IS NOT NULL "
        "AND COALESCE(status, '') <> 'STATUS_POSTPONED'", (first, last))})


def due(con, now: datetime, since: str) -> list[datetime]:
    """The slots from day `since` on whose report is online at `now`."""
    latest = latest_slot(now)
    return [s for s in slots(con, since, (now.date() + timedelta(days=1)).isoformat()) if s <= latest]


def download(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):            # how the host answers for a report that doesn't exist
            return None
        raise


def fetch(at: datetime) -> list[list[Token]] | None:
    """The report stamped `at` (from PDF_DIR when it is there), None when the NBA doesn't serve it."""
    url = report_url(at)
    file = PDF_DIR / url.rsplit("/", 1)[1]
    if file.exists():
        return read_tokens(file.read_bytes())
    pdf = download(url)
    if pdf is None:
        return None
    pages = read_tokens(pdf)                # before keeping it: a cut-off file must be fetched again
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    file.write_bytes(pdf)
    return pages


def sync(con, wanted: Iterable[datetime], now: datetime, get=fetch, pause: float = PAUSE_S, log=print,
         steps: int = STEPS_BACK) -> dict[str, int]:
    """Store the reports stamped at `wanted` that aren't stored yet, or the one before a report that was never published
    (up to `steps` earlier). One that can't be read is logged and left for the next run."""
    out = {"reports": 0, "missing": 0, "failed": 0}
    known = {r[0]: r[1] for r in con.execute("SELECT report_at, n_rows FROM official_reports")}
    match = None
    for slot in sorted(set(wanted)):
        for at in (slot - EVERY * k for k in range(steps + 1)):
            key = store.iso(at)
            if key in known:
                if known[key] is None:
                    continue                    # never published: the one before it
                break
            try:
                pages = get(at)
                report = parse(pages) if pages is not None else None
                if report and report.at != at:
                    raise LayoutError(f"stamped {report.at}")
            except OSError as e:                # the host can't be reached: the next run goes on from here
                log(f"  official report {at:%Y-%m-%d %H:%M}: {type(e).__name__}: {e}")
                return {**out, "failed": out["failed"] + 1}
            except Exception as e:  # noqa: BLE001 - one bad report must not stop the others
                log(f"  official report {at:%Y-%m-%d %H:%M}: {type(e).__name__}: {e}")
                out["failed"] += 1
                break
            finally:
                time.sleep(pause)
            if report is None:
                out["missing"] += 1
                if now - at > LATE:
                    known[key] = None
                    store.upsert(con, "official_reports", [{"report_at": key, "fetched_at": store.iso(now),
                                                            "n_rows": None}], ("report_at",))
                    con.commit()
                continue
            match = match or Matcher(con)
            rows = [{"report_at": key, "game_date": r.date, "team_id": r.team_id, "player_name": r.player,
                     "player_id": match(r.player, r.team_id) if r.player else None, "status": r.status,
                     "reason": r.reason} for r in report.rows]
            store.upsert(con, "official_status", rows, ("report_at", "game_date", "team_id", "player_name"))
            store.upsert(con, "official_reports", [{"report_at": key, "fetched_at": store.iso(now), "n_rows": len(rows)}],
                         ("report_at",))
            con.commit()
            known[key] = len(rows)
            out["reports"] += 1
            break
    return out


# ---------------- the tags at a moment ----------------

class OfficialTags:
    def __init__(self, rows: Iterable[tuple[datetime, str, int, int | None, str]]):
        """rows: (report time, game day, team id, player_id or None, status)."""
        self._by_day: dict[str, dict[datetime, list[tuple[int, int | None, str]]]] = defaultdict(lambda: defaultdict(list))
        for at, day, team, pid, status in rows:
            self._by_day[day][at].append((team, pid, status))

    @classmethod
    def load(cls, con) -> "OfficialTags":
        return cls((datetime.fromisoformat(r[0]), *r[1:]) for r in con.execute(
            "SELECT report_at, game_date, team_id, player_id, status FROM official_status"))

    def days(self) -> set[str]:
        return set(self._by_day)

    def _last(self, day: str, when: datetime) -> tuple[datetime | None, list[tuple[int, int | None, str]]]:
        reports = self._by_day.get(day, {})
        at = max((a for a in reports if a + LAG <= when), default=None)
        return at, reports[at] if at else []

    def latest(self, day: str, when: datetime) -> tuple[datetime | None, dict[int, str]]:
        """(stamp, each listed player's status for his game on `day`) from the last report online by `when`."""
        at, rows = self._last(day, when)
        return at, {pid: status for _, pid, status in rows if pid is not None and status != NOT_SUBMITTED}

    def asof(self, day: str, when: datetime) -> dict[int, str]:
        return self.latest(day, when)[1]

    def submitted(self, day: str, when: datetime) -> set[int]:
        """Teams whose list for `day` was in by `when`: a player of theirs who isn't on it has nothing reported."""
        return {team for team, _, status in self._last(day, when)[1] if status != NOT_SUBMITTED}
