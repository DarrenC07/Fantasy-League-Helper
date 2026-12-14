import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents import adjustments  # noqa: E402
from agents.adjustments import Adjustments, Record, build_adjustment, report_lines, value_change  # noqa: E402
from agents.waiver_scout import Asset, Move, Replacement, over_replacement, ros_value  # noqa: E402
from core.availability import (FLOOR, about_player, availability, rest_pattern, role_expiry, role_kind,  # noqa: E402
                               role_multiplier)
from core.consistency import Game  # noqa: E402

D1 = date(2026, 10, 20)          # period 1


def day_of(p):
    return D1 + timedelta(days=p - 1)


def g(period, fp, minutes=30.0):
    return Game(period, minutes, fp / 1.5, fp, None)


# ---------------- availability ----------------

def test_availability_blends_seasons_with_growing_weight():
    early = availability(gp=4, team_games=5, last_gp=80)      # 4/5 this season, healthy last season
    late = availability(gp=48, team_games=60, last_gp=80)     # same 80% rate, far more games
    assert early.rate > late.rate                              # last season (98%) dominates early
    assert 0.8 < late.rate < 0.9
    assert late.w > early.w


def test_floor_keeps_one_missed_week_from_sinking_a_player():
    a = availability(gp=4, team_games=8, last_gp=40)
    assert a.rate == FLOOR and "(floor)" in a.text()


def test_lost_season_counts_as_one_injury_not_zero():
    # VanVleet: 20/24 this season, 0 games last season (ACL)
    a = availability(gp=20, team_games=24, last_gp=0)
    assert a.last == 0 and a.rate >= FLOOR
    rookie = availability(gp=20, team_games=24, last_gp=None)
    assert rookie.rate > a.rate and "no NBA games last season" in rookie.text()


def test_status_weight_shown_not_double_applied():
    a = availability(gp=24, team_games=24, last_gp=82, status_weight=0.75)
    assert a.rate == 1.0 and a.shown == 0.75


# ---------------- rest pattern ----------------

def test_rest_needs_one_game_absences_on_second_nights():
    days = {10, 11, 13, 14, 16, 17, 19}          # back-to-backs: 10-11, 13-14, 16-17
    log = [g(p, 30) for p in (10, 13, 16, 19)]   # sat 11, 14, 17; played the next game each time
    r = rest_pattern(log, days, 19, rest_items=0)
    assert (r.b2b, r.sat, r.active) == (3, 3, True)
    assert r.p_sit == 0.75                       # 3 / (3 + 1)


def test_second_night_that_starts_an_injury_is_not_rest():
    days = {10, 11, 13, 14, 16, 17, 19}
    log = [g(p, 30) for p in (10, 13)]            # sat 14 and everything after: an injury, not rest
    r = rest_pattern(log, days, 19, rest_items=0)
    assert r.sat == 1 and not r.active


def test_single_sit_needs_a_rest_news_item():
    days = {10, 11, 13, 14}
    log = [g(p, 30) for p in (10, 13, 14)]
    assert not rest_pattern(log, days, 14, rest_items=0).active
    assert rest_pattern(log, days, 14, rest_items=1).active


def test_rest_uses_his_own_game_days_after_a_trade():
    # build_adjustment passes his split days (old team); the new team's schedule must not count.
    new_team = {10, 11, 12}
    log = [g(p, 30) for p in (10, 12)]
    a = build_adjustment("X", 2, new_team, 12, 82, 1.0, log, [], day_of, 30.0, {}, day_of(13),
                         game_days={10, 12})
    assert a.rest.b2b == 0


# ---------------- role ----------------

def test_role_kind_and_blurb_filter():
    assert role_kind("Porter was traded from the Nets to the Pelicans on Thursday") == "trade"
    assert role_kind("Smith will come off the bench Sunday") == "bench"
    assert role_kind("Mobley is on a minutes restriction") == "minutes"
    assert role_kind("Jones will start in place of Brown") == "start"
    assert about_player("Michael Porter Jr.", "Porter was traded from the Nets to the Pelicans")
    assert about_player("Trey Murphy III", "Trey Murphy III: Expected to play Sunday")
    assert not about_player("Domantas Sabonis", "Fantasy hoops notebook: Karabell on Gilgeous-Alexander, Sabonis")


def test_role_expiry_explicit_return_or_default():
    pub = date(2026, 12, 10)
    assert role_expiry("minutes", "He'll be on a minutes restriction through Dec. 18.", pub) == date(2026, 12, 18)
    assert role_expiry("start", "Jones will start; Brown could return Friday.", pub) == date(2026, 12, 11)
    assert role_expiry("bench", "Moved to the bench.", pub) == pub + timedelta(days=14)


def test_role_multiplier_backed_by_games_since_news():
    log = [g(p, 36, 32) for p in range(30, 45)] + [g(52, 26, 30), g(53, 26, 30)]
    r = role_multiplier("minutes", day_of(51), "On a minutes restriction", "", log, day_of, 36.0)
    assert r.applied and r.games_since == 2
    assert r.mult == round(1 + (26 / 36 - 1) * 2 / 4, 3)       # shrunk toward 1 with 2 games
    assert "2 game(s) since" in r.evidence


def test_role_never_from_news_alone():
    short = [g(p, 30) for p in (40, 41, 42)]
    r = role_multiplier("start", day_of(50), "Will start", "", short, day_of, 30.0)
    assert not r.applied and "only 3 games" in r.evidence
    t = role_multiplier("trade", day_of(50), "Traded", "", short, day_of, 30.0)
    assert not t.applied and "no game with the new team" in t.evidence


def test_start_without_games_since_uses_minutes_proxy_at_half_weight():
    log = [g(p, 20, 20) for p in range(30, 36)] + [g(p, 40, 36) for p in range(36, 39)]
    r = role_multiplier("start", day_of(50), "Will start", "", log, day_of, None)
    ref = (6 * 20 + 3 * 40) / 9
    assert r.applied and r.mult == round(1 + (40 / ref - 1) * 0.5, 3)


def test_expired_role_news_is_dropped_and_weights_cover_role_and_rest():
    log = [g(p, 30) for p in range(30, 45)] + [g(51, 15)]
    news = [(day_of(50), "Smith moved to the bench", "Smith moved to the bench.")]
    future = {p: day_of(p) for p in (60, 61, 62, 70)}
    a = build_adjustment("Smith", 16, set(range(30, 45)) | {51, 60, 61, 62, 70}, 51, 80, 1.0, log, news, day_of,
                         30.0, future, today=day_of(60))
    assert a.role.applied and a.role.expires == day_of(50) + timedelta(days=14)
    assert set(a.period_weights) == {60, 61, 62}                 # day 70 is past the expiry
    old = build_adjustment("Smith", 16, set(range(30, 45)), 51, 80, 1.0, log, news, day_of, 30.0, future,
                           today=day_of(80))
    assert old.role is None


# ---------------- assets, VOR on the margin, registry ----------------

TIP = datetime(2026, 12, 20, 19)


def asset(name, fp, periods, avail=1.0, status="ROSTER"):
    a = Asset(name, {"PF", "C", "UT"}, fp, {p: TIP for p in periods}, "BE", 0, status)
    a.availability = avail
    return a


def test_ros_value_discounted_but_vor_only_on_the_margin():
    star = asset("star", 35, range(60, 110), avail=0.7)          # injury-prone, healthy now
    fa = asset("fa", 25, range(60, 110), avail=1.0, status="FREEAGENT")
    assert ros_value(star, 60) == 35 * 50 * 0.7
    repl = Replacement.from_pool([fa], 60, min_gp=0)
    level = repl.level(star)[0]
    # Discounted ROS (1225) is below the FA's (1250), but he still beats replacement on the nights he plays.
    assert ros_value(star, 60) < level
    assert over_replacement(star, ros_value(star, 60), level) == 0.7 * (35 - 25) * 50
    m = Move(fa, star, 10.0, 1, ros_value(fa, 60), ros_value(star, 60), share_drop=star.availability,
             repl_drop=level)
    assert m.drop_cost > 0                                       # dropping a star for a one-game stream can't happen


def test_lineup_value_uses_replacement_on_nights_he_sits():
    a = asset("a", 35, [60], avail=0.7)
    assert a.game_value(60, ros=True, repl_fp=25) == 35 - 0.3 * 10
    assert a.game_value(60, ros=True) == 35 * 0.7
    assert a.game_value(60, ros=False, repl_fp=25) == 35         # this matchup: status + schedule known


def test_apply_and_cached_records_round_trip(tmp_path):
    adj = Adjustments(datetime(2026, 12, 13, 8), 55, 62,
                      {"star": Record("star", 0.8, {60: 0.5}, "avail 80%", ["availability 80%"], "Us", -0.2)})
    adjustments.save(adj, tmp_path)
    try:
        assert adjustments.load_cached(datetime(2026, 12, 13, 12), tmp_path) is not None
        a = adjustments.apply(asset("star", 30, [60, 70]))
        assert a.availability == 0.8 and a.pw == {60: 0.5}
        assert ros_value(a, 60) == 30 * (0.5 * 0.8 + 0.8)
        assert adjustments.period_weight("star", 60) == 0.5 and adjustments.why("star", "nobody") == "star: avail 80%"
        assert adjustments.load_cached(datetime(2026, 12, 16), tmp_path) is None   # too old
    finally:
        adjustments.deactivate()
    assert adjustments.apply(asset("star", 30, [60])).availability == 1.0          # inactive: no change


def test_value_change_and_report_relative_to_field():
    assert value_change(0.8, {}, [55, 60, 61], 60) == (1 + 0.8 + 0.8) / 3 - 1
    assert value_change(0.8, {}, [], 60) is None
    recs = {f"p{i}": Record(f"p{i}", owner="T", change=-0.1) for i in range(5)}
    recs["fragile"] = Record("fragile", owner="Us", change=-0.4, lines=["availability 70% (floor)"])
    recs["iron"] = Record("iron", owner="Them", change=0.0, lines=["availability 100%"])
    recs["unsigned"] = Record("unsigned", owner="FREEAGENT", change=None)      # no games left: ignored
    adj = Adjustments(datetime(2026, 12, 13), 55, 62, recs)
    assert adj.typical == -0.1
    assert [r.name for r in adj.moved()] == ["fragile", "iron"]
    text = "\n".join(report_lines(adj, {"fragile": "ours"}))
    assert "OURS **fragile**" in text and "vs field -33%" in text
    assert "Rest of the league: 1 more" in text and "iron +11%" in text


def test_trade_context_vor_and_lineup_use_the_margin():
    from agents.trade_analyst import build_context
    from core.models import PlayerView

    def v(name):
        return PlayerView(name, "BOS", "C", ["C"], "BE", "ACTIVE", 20, 30.0, 30.0, None, 30.0, None, None, None, None)

    days = list(range(60, 70))
    fragile = asset("fragile", 35, days, avail=0.7)
    fragile.view = v("fragile")
    fa = asset("fa", 25, days, status="FREEAGENT")
    fa.view = v("fa")
    ctx = build_context({"us": [fragile], "them": []}, [fa], days, week=[60, 61], first=60)
    # 2 matchup days at full value, 8 ROS days at 70%: share = (2 + 8 * 0.7) / 10
    assert abs(ctx.share(fragile) - 0.76) < 1e-9
    # trade_asset re-derives per-game value from the view (30 FP/G for both)
    level = ctx.repl.level(fragile)[0]
    assert level == 300 and ctx.repl_fp == 30
    assert abs(ctx.vor(fragile) - (ctx.raw(fragile) - 0.76 * level)) < 1e-6
    assert ctx.vor(fragile) > 0 > ctx.raw(fragile) - level        # discounted raw alone would fall below replacement
    only = ctx.day_values([ctx.rosters["us"][0]])
    assert only[60] == 30 and only[65] == 30                        # 30 FP/G: no margin over replacement to lose
