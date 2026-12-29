import sys
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.ir_options import options_for, parse_return_date  # noqa: E402
from agents.waiver_scout import Asset, add_drop_move, stamp  # noqa: E402
from core.proposal import proposal_id  # noqa: E402

PAST = datetime(2026, 12, 1)
TIP = datetime(2026, 12, 10, 19)
UT = {"PG", "SG", "SF", "PF", "C", "G", "F", "UT"}
MON = date(2026, 12, 7)


def a(name, fp, periods, slot="BE", available_from=0):
    return Asset(name, UT, fp, {p: TIP for p in periods}, slot, available_from)


# ---------------- return-date parsing (live wording from ESPN's feed) ----------------

def test_parses_month_day():
    text = ("Mobley hasn't played since Nov. 11 due to a left great toe sprain, though he's making progress "
            "and could return to game action as soon as Dec. 10 against the Heat.")
    assert parse_return_date(text, date(2026, 11, 30)) == date(2026, 12, 10)


def test_parses_weekday_next_chance():
    text = ("As expected, Barrett will miss an eighth consecutive game. "
            "His next chance to suit up will come Thursday against the Bucks.")
    assert parse_return_date(text, MON) == date(2026, 12, 10)


def test_ignores_sentences_without_return_cue():
    text = "Murray (reconditioning) won't play in Sunday's game against the Rockets."
    assert parse_return_date(text, date(2026, 12, 6)) is None


def test_past_dates_ignored_and_earliest_future_wins():
    text = "He hasn't played since Nov. 11 but could return as soon as Friday or Dec. 14."
    assert parse_return_date(text, MON) == date(2026, 12, 11)


def test_january_date_written_in_december_is_next_year():
    assert parse_return_date("He is targeting Jan. 3 for his return.", MON) == date(2027, 1, 3)


# ---------------- option valuation ----------------

def roster12():
    # 12 active players all on Thu (52); only 3 on Sat (54).
    return [a(f"r{i}", 30 - i, [52, 54] if i < 3 else [52]) for i in range(12)]


def test_activate_drop_values_each_drop_and_keep_is_last():
    active = roster12()
    ret = a("mobley", 40 * 0.75, [52, 54, 60, 61], available_from=52)
    drops = [active[-1], active[-2]]
    opts = options_for(ret, 40.0, active, drops, [], [52, 54], {52: PAST, 54: PAST}, 56, healthy=False)
    assert [o.action for o in opts] == ["activate_drop", "activate_drop", "keep"]
    by_drop = {o.other.name: o for o in opts if o.other}
    # Thu: slots full, he displaces the 10th starter (r9 = 21). Sat: open slot, full 30.
    # The drop (r11 / r10) never started, so it costs nothing this week.
    assert by_drop["r11"].week_gain == (30 - 21) + 30
    assert by_drop["r11"].ros_delta == 0  # the drop has no games after the matchup: losing him costs nothing
    assert opts[-1].week_gain == 0


def test_healthy_ir_player_has_no_keep_option():
    active = roster12()
    ret = a("barrett", 34, [52], available_from=52)
    opts = options_for(ret, 34.0, active, [active[-1]], [], [52], {52: PAST}, 56, healthy=True)
    assert "keep" not in [o.action for o in opts]


def test_swap_with_out_player_costs_no_ros():
    active = roster12()
    hurt = a("hurt", 0.0, [52, 60, 61])  # OUT: expected 0 now
    active[-1] = hurt
    ret = a("mobley", 30, [52, 60], available_from=52)
    opts = options_for(ret, 40.0, active, [], [hurt], [52], {52: PAST}, 56, healthy=False)
    swap = next(o for o in opts if o.action == "activate_swap")
    assert swap.other is hurt and swap.ros_delta == 0  # nobody lost for good
    assert swap.week_gain == 30 - 21


def test_return_after_matchup_adds_nothing_this_week():
    active = roster12()
    ret = a("late", 30, [52, 60], available_from=60)
    opts = options_for(ret, 40.0, active, [active[-1]], [], [52, 54], {52: PAST, 54: PAST}, 56, healthy=False)
    assert opts[0].week_gain == 0


# ---------------- date-scoped ids ----------------

def test_add_drop_id_changes_with_the_decision_day():
    fa = Asset("FA", UT, 25, {}, player_id=1)
    tue = SimpleNamespace(target_period=50)
    wed = SimpleNamespace(target_period=51)
    m_tue = add_drop_move(fa, "Suggs", 2, False, tue, TIP)
    m_wed = add_drop_move(fa, "Suggs", 2, False, wed, TIP)
    assert m_tue["period"] == 50 and m_tue["closes_at"] == "2026-12-10T19:00"
    assert proposal_id("add_drop", m_tue) != proposal_id("add_drop", m_wed)
    assert proposal_id("add_drop", m_tue) == proposal_id("add_drop", add_drop_move(fa, "Suggs", 2, False, tue, TIP))


def test_ir_id_changes_with_deadline():
    win = SimpleNamespace(target_period=50)
    base = {"action": "activate_drop", "activate": "Mobley", "drop": "Suggs"}
    assert proposal_id("ir", stamp(base, win, TIP)) != proposal_id("ir", stamp(base, win, datetime(2026, 12, 12, 19)))


def test_ros_is_the_drops_permanent_loss():
    active = roster12()
    keeper = a("keeper", 20, [52, 60, 61, 62])   # 3 games after the matchup
    active[-1] = keeper
    ret = a("mobley", 30, [52], available_from=52)
    opts = options_for(ret, 40.0, active, [keeper, active[-2]], [], [52], {52: PAST}, 56, healthy=False)
    by_drop = {o.other.name: o for o in opts if o.other}
    assert by_drop["keeper"].ros_delta == -60
    assert opts[0].other is active[-2]  # same week gain, cheaper drop ranks first


def test_ir_drop_cost_measured_against_replacement():
    from agents.waiver_scout import Replacement
    active = roster12()
    keeper = a("keeper", 20, [52, 60, 61, 62])        # 60 raw ROS
    active[-1] = keeper
    wire = a("wire_guy", 15, [60, 61, 62])            # 45 raw ROS, free agent
    wire.status = "FREEAGENT"
    r = Replacement.from_pool([wire], 56, min_gp=0)
    ret = a("mobley", 30, [52], available_from=52)
    opts = options_for(ret, 40.0, active, [keeper], [], [52], {52: PAST}, 56, healthy=False, repl=r)
    o = opts[0]
    assert o.ros_delta == -(60 - 45) and o.repl_name == "wire_guy"


# ---------------- single-game absences + stale return days (live Dec 14: Barrett) ----------------

def test_single_game_absence_returns_the_next_day():
    from agents.ir_options import parse_return_date
    mon = date(2026, 12, 14)
    assert parse_return_date("Resting Monday. Barrett (hamstring injury management) has been ruled out for "
                             "Monday's game against the Hornets.", mon) == date(2026, 12, 15)
    assert parse_return_date("RJ Barrett (hamstring) is out for Monday’s game against the Hornets. Barrett is having "
                             "his hamstring injury managed on the second night of a back-to-back.",
                             mon) == date(2026, 12, 15)
    # No rest-type reason: "out Monday" alone says nothing about Tuesday.
    assert parse_return_date("RJ Barrett (hamstring) is out for Monday's game against the Hornets.", mon) is None
    # Multi-week absences are not single-game rests.
    assert parse_return_date("He will rest Monday and is expected to be out for several weeks.", mon) is None
    assert parse_return_date("He underwent surgery and will rest Monday.", mon) is None


def _item(when, head, story=""):
    from agents.news_monitor import NewsItem
    return NewsItem(when, head, story, set())


def test_next_return_skips_passed_days_and_prefers_newer_items():
    from agents.ir_options import next_return
    now = datetime(2026, 12, 14, 21)
    old = _item(datetime(2026, 12, 7, 10), "Out again",
                "His next chance to suit up will come Thursday against the Bucks.")
    # Only the stale item: its Dec 10 already passed -> no usable return day, but say what it was.
    d, line = next_return([old], now)
    assert d is None and "Dec 10" in line and "passed" in line
    rest = _item(datetime(2026, 12, 14, 12, 52), "Resting Monday",
                 "Barrett (hamstring injury management) has been ruled out for Monday's game against the Hornets.")
    d, line = next_return([rest, old], now)
    assert d == date(2026, 12, 15) and "Resting Monday" in line
    # ESPN's own expected return date wins when it is still ahead.
    d, _ = next_return([rest, old], now, espn=date(2026, 12, 18))
    assert d == date(2026, 12, 18)
    d, _ = next_return([rest, old], now, espn=date(2026, 12, 1))   # stale ESPN date is ignored
    assert d == date(2026, 12, 15)


def test_first_game_after_skips_a_tipped_game():
    from agents.ir_options import _first_game_on_or_after
    x = Asset("x", UT, 30, {56: datetime(2026, 12, 14, 19), 57: datetime(2026, 12, 15, 19)})
    assert _first_game_on_or_after(x, date(2026, 12, 14), datetime(2026, 12, 14, 20))[0] == 57
    assert _first_game_on_or_after(x, date(2026, 12, 14), datetime(2026, 12, 14, 18))[0] == 56


# ---------------- rosters lock at the day's first tip, whoever plays in it ----------------

def ir_run(clock, **settings):
    """The options for a healthy player on IR whose games tip at 22:30, from the live code on the small fake league."""
    from dataclasses import replace

    from agents.ir_options import run_ir
    from agents.waiver_scout import Replacement
    from core import league_settings as ls
    from core.timing import decision_window, roster_window
    from tests import fake_league as fl
    from tests.fake_league import TARGET, at, player
    ours = [player(5, "Deep Guard", 3, 5), player(6, "Back Guard", 5, 28, "IR")]
    lg = fl.league(ours, [player(11, "Rival Guard", 2, 25)])
    for p in ours:
        p.position, p.avg_points = "PG", None
        p.stats = {"2027_total": {"avg": {"PTS": p.fp, "MIN": 30.0}, "total": {"GP": 14}}}
    lg.player_info = lambda **k: []
    ls.activate(replace(fl.SETTINGS, **settings))
    now = at(TARGET, clock)
    win = roster_window(lg, decision_window(lg, now))
    rep = run_ir(lg, lg.teams[0], 2027, win, now, SimpleNamespace(lowest_active=[], replacement=Replacement()))
    return next(p for p in rep.proposals if p.move["action"] == "activate_drop").closes_at


def test_an_activation_closes_at_the_first_tip_of_the_day_he_plays():
    from tests.fake_league import TARGET, at
    assert ir_run("18:00") == at(TARGET, "19:00")
    assert ir_run("18:00", roster_lock="INDIVIDUAL_GAME") == at(TARGET, "22:30")


def test_with_rosters_locked_an_activation_is_for_the_next_game_day():
    from tests.fake_league import TARGET, at
    assert ir_run("19:30") == at(TARGET + 1, "19:00")
    assert ir_run("19:30", roster_lock="INDIVIDUAL_GAME") == at(TARGET, "22:30")
