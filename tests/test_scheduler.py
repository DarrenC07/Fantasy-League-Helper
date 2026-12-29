import sys
from datetime import datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from scheduler import JOBS, Job, State, due, next_due  # noqa: E402

FIVE = Job("x", ("x.py",), every=timedelta(minutes=5))
DAILY = Job("d", ("d.py",), at=time(8, 0))
T = datetime(2026, 12, 15, 7, 59)


def test_interval_job_runs_first_then_every_five_minutes():
    assert due(FIVE, T, None)
    assert not due(FIVE, T, T - timedelta(minutes=4))
    assert due(FIVE, T, T - timedelta(minutes=5))
    assert next_due(FIVE, T, T - timedelta(minutes=1)) == T + timedelta(minutes=4)


def test_daily_job_runs_once_after_its_time_and_catches_up_once():
    assert not due(DAILY, T, None)                                      # 07:59: not yet
    at8 = T + timedelta(minutes=1)
    assert due(DAILY, at8, datetime(2026, 12, 14, 8))                   # yesterday's run doesn't count
    assert not due(DAILY, at8 + timedelta(hours=3), at8)                # ran today
    # Host down at 08:00, back at 13:00: one catch-up run, then nothing until tomorrow.
    back = datetime(2026, 12, 15, 13)
    assert due(DAILY, back, datetime(2026, 12, 14, 8))
    assert next_due(DAILY, back, back) == datetime(2026, 12, 16, 8)
    # A fresh host started at night doesn't post a "morning" report then.
    assert not due(DAILY, datetime(2026, 12, 15, 23), None)


def test_jobs_match_the_windows_tasks():
    by = {j.name: j for j in JOBS}
    assert by["alerts"].every == by["game_night"].every == timedelta(minutes=5)
    assert by["daily"].at == time(8, 0) and by["alerts"].args == ("scripts/alerts.py", "--once")


def test_state_round_trip(tmp_path):
    s = State(tmp_path)
    s.started("alerts", T)
    assert State(tmp_path).get("alerts") == T and State(tmp_path).get("daily") is None


def test_tz_check(monkeypatch):
    import scheduler
    from core import league_settings
    monkeypatch.setattr(league_settings, "load_local", lambda *a, **k: {"timezone": "UTC"})
    from datetime import timezone
    assert scheduler.tz_mismatch(datetime(2026, 12, 15, 8, tzinfo=timezone.utc)) is None
    msg = scheduler.tz_mismatch(datetime(2026, 12, 15, 8, tzinfo=timezone(timedelta(hours=-5))))
    assert msg and "TZ=" in msg


def test_the_image_has_every_package_the_jobs_import():
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent
    copied = set(re.findall(r"^COPY (\w+) \1$", (root / "deploy/Dockerfile").read_text(encoding="utf-8"), re.MULTILINE))
    code = [f for d in ("core", "agents", "engine", "scripts") for f in (root / d).glob("*.py")]
    used = {m for f in code for m in re.findall(r"^\s*(?:from|import) (core|agents|engine|scripts)\b", f.read_text(encoding="utf-8"),
                                               re.MULTILINE)}
    assert used | {"scripts"} <= copied
