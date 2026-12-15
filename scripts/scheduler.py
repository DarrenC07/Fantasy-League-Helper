"""Host runner: one long-running process that replaces the three Windows scheduled tasks on any machine
(a Linux VM, a container, a Raspberry Pi). Read-only toward ESPN; it only starts the same one-shot scripts.

  python scripts/scheduler.py              # run forever (systemd / docker / tmux)
  python scripts/scheduler.py --plan       # print the jobs and when each is next due, then exit
  python scripts/scheduler.py --once       # start every job that is due right now, wait for them, exit

Jobs (same cadence as the Windows tasks):
- alerts      scripts/alerts.py --once     every 5 min (the script itself keeps to 7 AM - 1 AM league time)
- game_night  scripts/game_night.py        every 5 min (decides itself whether a post-final run / re-check is due)
- daily       scripts/daily.py             once a day at 08:00 league time (catches up once if the host was down)

Each job runs in its own thread, one instance at a time (a run still going skips its next slot, like the tasks'
IgnoreNew), with a 10-minute limit, its output appended to cache/<job>.log. Times: the scripts use machine-local
time and the league's zone only for labels and hours, so run the host in the league's zone (TZ=America/New_York);
the runner refuses to start when they differ, unless --allow-tz-mismatch.
"""
import argparse
import json
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

CACHE = ROOT / "cache"
STATE_FILE = "scheduler.json"
LIMIT_S = 600
CATCH_UP = timedelta(hours=6)      # a daily job missed by a down host still runs if it comes back within this
TICK_S = 20


@dataclass(frozen=True)
class Job:
    name: str
    args: tuple[str, ...]
    every: timedelta | None = None     # interval jobs
    at: dtime | None = None            # daily jobs (machine-local = league time on a correctly set host)
    log: str = ""


JOBS = (
    Job("alerts", ("scripts/alerts.py", "--once"), every=timedelta(minutes=5), log="alerts.log"),
    Job("game_night", ("scripts/game_night.py",), every=timedelta(minutes=5), log="game_night.log"),
    Job("daily", ("scripts/daily.py",), at=dtime(8, 0), log="daily.log"),
)


def due(job: Job, now: datetime, last: datetime | None) -> bool:
    """Pure. Interval jobs: `every` since the last start (never run = due). Daily jobs: due once the day's `at` has
    passed and the last start was before it, within CATCH_UP (a host down at 08:00 and back by 14:00 runs it once;
    one started at 23:00 waits for tomorrow instead of posting a "morning" report at night)."""
    if job.every is not None:
        return last is None or now - last >= job.every
    slot = datetime.combine(now.date(), job.at)
    return slot <= now <= slot + CATCH_UP and (last is None or last < slot)


def next_due(job: Job, now: datetime, last: datetime | None) -> datetime:
    if due(job, now, last):
        return now
    if job.every is not None:
        return last + job.every
    slot = datetime.combine(now.date(), job.at)
    return slot if now < slot else slot + timedelta(days=1)


def tz_mismatch(now_local: datetime | None = None) -> str | None:
    """None when the machine's UTC offset equals the league zone's right now, else a one-line explanation."""
    from zoneinfo import ZoneInfo

    from core.league_settings import DEFAULT_TZ, load_local
    try:
        name = str(load_local().get("timezone", DEFAULT_TZ))
    except Exception:  # noqa: BLE001 - league.toml missing or unreadable: the default zone applies
        name = DEFAULT_TZ
    local = now_local if now_local is not None and now_local.tzinfo else (now_local or datetime.now()).astimezone()
    league = local.astimezone(ZoneInfo(name))
    if local.utcoffset() == league.utcoffset():
        return None
    return (f"machine time {local:%H:%M} (UTC{local:%z}) is not league time {league:%H:%M} ({name}). "
            f"Set the host's zone (e.g. TZ=America/New_York): reports, deadlines and the 08:00 / 01:30 runs use "
            f"machine-local time.")


class State:
    def __init__(self, cache: Path = CACHE):
        self.file = cache / STATE_FILE
        self.lock = threading.Lock()
        self.last: dict[str, str] = json.loads(self.file.read_text(encoding="utf-8")) if self.file.exists() else {}

    def get(self, name: str) -> datetime | None:
        v = self.last.get(name)
        return datetime.fromisoformat(v) if v else None

    def started(self, name: str, at: datetime) -> None:
        with self.lock:
            self.last[name] = at.isoformat(timespec="seconds")
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self.file.write_text(json.dumps(self.last, indent=1), encoding="utf-8")


def run_job(job: Job, cache: Path = CACHE) -> int:
    cache.mkdir(parents=True, exist_ok=True)
    with (cache / job.log).open("a", encoding="utf-8") as log:
        if job.at is not None:
            log.write(f"===== {datetime.now():%Y-%m-%d %H:%M:%S} (scheduler)\n")
            log.flush()
        try:
            return subprocess.run([sys.executable, *job.args], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=LIMIT_S).returncode
        except subprocess.TimeoutExpired:
            log.write(f"{datetime.now():%H:%M} {job.name}: killed after {LIMIT_S}s\n")
            return -1


def worker(job: Job, state: State, stop: threading.Event) -> None:
    while not stop.is_set():
        now = datetime.now()
        if due(job, now, state.get(job.name)):
            state.started(job.name, now)
            code = run_job(job)
            if code not in (0, None):
                print(f"{datetime.now():%m-%d %H:%M} {job.name} exited {code} (see cache/{job.log})", flush=True)
        stop.wait(TICK_S)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true", help="show when each job is next due and exit")
    ap.add_argument("--once", action="store_true", help="run the jobs due now, then exit")
    ap.add_argument("--allow-tz-mismatch", action="store_true")
    a = ap.parse_args()
    state = State()
    now = datetime.now()
    warn = tz_mismatch()
    if a.plan:
        for j in JOBS:
            last = state.get(j.name)
            print(f"{j.name:<11} last {last:%a %H:%M}" if last else f"{j.name:<11} last never", end="")
            print(f"   next {next_due(j, now, last):%a %H:%M}   {' '.join(j.args)}")
        print(f"time zone: {warn or 'machine time = league time'}")
        return 0
    if warn and not a.allow_tz_mismatch:
        print(f"ERROR: {warn}", file=sys.stderr)
        return 2
    if a.once:
        for j in JOBS:
            if due(j, now, state.get(j.name)):
                state.started(j.name, now)
                print(f"{j.name}: exit {run_job(j)}")
        return 0
    stop = threading.Event()
    threads = [threading.Thread(target=worker, args=(j, state, stop), name=j.name, daemon=True) for j in JOBS]
    for t in threads:
        t.start()
    print(f"{now:%m-%d %H:%M} scheduler started: {', '.join(j.name for j in JOBS)}", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
