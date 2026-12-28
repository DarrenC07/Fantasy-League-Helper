"""engine.official: the NBA's official injury report (a small synthetic layout, no network, no copied report)."""
from datetime import datetime

import pytest

from engine import official as of
from engine import store

X = {"date": 20, "time": 100, "matchup": 180, "team": 260, "player": 400, "status": 560, "reason": 640}
SLOT = of.from_et(datetime(2026, 11, 6, 18, 0))          # the store's clock is the machine's own; reports are in ET


HEADER = (("date", "Game Date"), ("time", "Game Time"), ("matchup", "Matchup"), ("team", "Team"),
          ("player", "Player Name"), ("status", "Current Status"), ("reason", "Reason"))


def words(x, y, text):
    """One token per word, as the report prints them."""
    out = []
    for w in text.split():
        out.append((x, y, w))
        x += 6 * len(w)
    return out


def page(n, of_n, rows, stamp="11/06/26 06:00 PM", header=False):
    """rows: dicts column -> text ("\\n" = a wrapped cell), printed top down like the report: stamp, page number,
    (first page) column names, then every row cell by cell."""
    toks = words(280, 530, f"Injury Report: {stamp}") + words(400, 50, f"Page {n} of {of_n}")
    y = 480
    if header:
        toks += [t for col, text in HEADER for t in words(X[col], y, text)]
    for r in rows:
        y -= 30
        for col in X:
            for k, part in enumerate(r.get(col, "").split("\n")):
                toks += words(X[col] + 1, y - 12 * k, part)
    return toks


def report(*pages):
    return of.parse([page(i + 1, len(pages), rows, header=i == 0) for i, rows in enumerate(pages)])


ROW1 = {"date": "11/06/2026", "time": "07:00 (ET)", "matchup": "BOS@MIA", "team": "Boston Celtics",
        "player": "Smith Jr., Adam", "status": "Out", "reason": "Injury/Illness - Left Ankle; Sprain"}


def test_parse_reads_the_stamp_and_a_full_row():
    r = report([ROW1])
    assert r.at == SLOT
    assert r.rows == [of.Row("2026-11-06", 2, "Adam Smith Jr.", "OUT", "Injury/Illness - Left Ankle; Sprain")]


def test_parse_carries_date_and_team_down_to_the_rows_that_leave_them_blank():
    r = report([ROW1, {"player": "Jones, Bob", "status": "Questionable", "reason": "Rest"},
                {"team": "Miami Heat", "player": "Brown, Cal", "status": "Probable", "reason": "Rest"},
                {"date": "11/07/2026", "time": "08:00 (ET)", "matchup": "POR@UTA", "team": "Portland Trail Blazers",
                 "player": "Gray, Dan", "status": "Doubtful", "reason": "Rest"}])
    assert [(x.date, x.team_id, x.player, x.status) for x in r.rows] == [
        ("2026-11-06", 2, "Adam Smith Jr.", "OUT"), ("2026-11-06", 2, "Bob Jones", "QUESTIONABLE"),
        ("2026-11-06", 14, "Cal Brown", "PROBABLE"), ("2026-11-07", 22, "Dan Gray", "DOUBTFUL")]


def test_parse_joins_wrapped_cells():
    r = report([{**ROW1, "player": "Very-\nLong-Name, Adam", "reason": "Injury/Illness - Right Knee\nRecovery"}])
    assert r.rows[0].player == "Adam Very-Long-Name"
    assert r.rows[0].reason == "Injury/Illness - Right Knee Recovery"


def test_parse_reads_a_suffix_set_off_by_its_own_comma():
    assert report([{**ROW1, "player": "Smith, Jr., Adam"}]).rows[0].player == "Adam Smith Jr."


def test_parse_carries_the_team_over_a_page_break():
    r = report([ROW1], [{"player": "Jones, Bob", "status": "Available", "reason": "Rest"}])
    assert r.rows[1] == of.Row("2026-11-06", 2, "Bob Jones", "AVAILABLE", "Rest")


def test_parse_keeps_a_player_with_no_reason_apart_from_the_next_one():
    r = report([{**ROW1, "reason": ""}, {"player": "Jones, Bob", "status": "Out", "reason": "Rest"}])
    assert [(x.player, x.reason) for x in r.rows] == [("Adam Smith Jr.", ""), ("Bob Jones", "Rest")]


def test_parse_marks_a_team_that_has_not_submitted_yet():
    r = report([ROW1, {"team": "Miami Heat", "reason": "NOT YET SUBMITTED"}])
    assert r.rows[1] == of.Row("2026-11-06", 14, "", "NOT_SUBMITTED", "")


def test_parse_refuses_a_layout_it_does_not_know():
    with pytest.raises(of.LayoutError):
        of.parse([words(20, 500, "Something else entirely")])
    with pytest.raises(of.LayoutError):
        report([{**ROW1, "status": "Perhaps"}])
    with pytest.raises(of.LayoutError):
        report([{**ROW1, "team": "Springfield Isotopes"}])


def tiny_pdf(lines):
    """A one-page PDF with a word at each (x, y)."""
    body = " ".join(f"BT /F1 8 Tf 1 0 0 1 {x} {y} Tm ({w}) Tj ET" for x, y, w in lines).encode()
    objs = [b"<</Type/Catalog/Pages 2 0 R>>", b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 842 595]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>",
            b"<</Length %d>>stream\n" % len(body) + body + b"\nendstream",
            b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>"]
    out, at = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        at.append(len(out))
        out += b"%d 0 obj" % i + o + b"endobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % a for a in at)
    return out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref


def test_read_tokens_gives_words_with_their_place():
    assert of.read_tokens(tiny_pdf([(20, 480, "Game"), (100, 460, "Out")])) == [[(20, 480, "Game"), (100, 460, "Out")]]


# ---------------- which report, and where it is ----------------

def test_report_url_is_stamped_in_twelve_hour_time():
    assert of.report_url(of.from_et(datetime(2026, 11, 6, 18, 15))).endswith("/Injury-Report_2026-11-06_06_15PM.pdf")
    assert of.report_url(of.from_et(datetime(2026, 12, 25, 0, 0))).endswith("/Injury-Report_2026-12-25_12_00AM.pdf")
    assert of.report_url(of.from_et(datetime(2026, 12, 25, 12, 30))).endswith("/Injury-Report_2026-12-25_12_30PM.pdf")


def test_latest_slot_is_one_already_online():
    assert of.latest_slot(datetime(2026, 11, 6, 18, 15)) == datetime(2026, 11, 6, 18, 0)      # stamped now: not up yet
    assert of.latest_slot(datetime(2026, 11, 6, 18, 16)) == datetime(2026, 11, 6, 18, 15)
    assert of.latest_slot(datetime(2026, 11, 6, 0, 0, 30)) == datetime(2026, 11, 5, 23, 45)


# ---------------- players ----------------

def league():
    con = store.connect(":memory:")
    for pid, name, norm, team in ((1, "Adam Smith Jr.", "adam smith", 2), (2, "Bob Jones", "bob jones", 2),
                                  (3, "Bob Jones", "bob jones", 14), (4, "Nic Claxton", "nic claxton", 17)):
        con.execute("INSERT INTO players(player_id, name, norm_name, pro_team_id) VALUES (?,?,?,?)", (pid, name, norm, team))
    return con


def test_match_uses_the_name_and_the_team_only_when_the_name_is_shared():
    who = of.Matcher(league())
    assert who("Adam Smith", 14) == 1               # traded since: the name is his alone
    assert who("Bob Jones", 2) == 2 and who("Bob Jones", 14) == 3
    assert who("Bob Jones", 5) is None              # two of them, neither on this team: never guessed
    assert who("Zed Nobody", 2) is None


def test_match_accepts_another_first_name_on_the_same_team():
    who = of.Matcher(league())
    assert who("Nicolas Claxton", 17) == 4          # one starts with the other, same last name and team
    assert who("Nicolas Claxton", 5) is None


def test_match_accepts_the_family_name_first():
    who = of.Matcher(league())
    assert who("Claxton Nic", 17) == 4
    assert who("Claxton Nic", 5) == 4               # the name is his alone


def test_match_joins_a_name_the_pdf_splits_at_an_accent():
    assert of.Matcher(league())("Nic Cl \u00e1 xton", 17) == 4


# ---------------- into the store ----------------

def served(at):
    return [page(1, 1, [ROW1, {"player": "Nobody, Zed", "status": "Out", "reason": "G League - Two-Way"},
                        {"team": "Miami Heat", "reason": "NOT YET SUBMITTED"}],
                 stamp=f"{of.to_et(at):%m/%d/%y %I:%M %p}", header=True)]


def test_sync_stores_a_report_once():
    con, asked = league(), []

    def get(at):
        asked.append(at)
        return served(at)
    out = of.sync(con, [SLOT], of.from_et(datetime(2026, 11, 6, 18, 5)), get=get, pause=0)
    assert out == {"reports": 1, "missing": 0, "failed": 0}
    assert [tuple(r) for r in con.execute("SELECT game_date, team_id, player_name, player_id, status FROM "
                                          "official_status ORDER BY team_id, player_name")] == [
        ("2026-11-06", 2, "Adam Smith Jr.", 1, "OUT"), ("2026-11-06", 2, "Zed Nobody", None, "OUT"),
        ("2026-11-06", 14, "", None, "NOT_SUBMITTED")]
    assert of.sync(con, [SLOT], of.from_et(datetime(2026, 11, 6, 18, 5)), get=get, pause=0)["reports"] == 0
    assert asked == [SLOT]


def test_sync_falls_back_to_the_report_before_a_missing_one():
    con = league()
    before = of.from_et(datetime(2026, 11, 6, 17, 45))
    out = of.sync(con, [SLOT], datetime(2026, 11, 8), get=lambda at: served(at) if at == before else None, pause=0)
    assert out == {"reports": 1, "missing": 1, "failed": 0}
    assert con.execute("SELECT report_at FROM official_reports WHERE n_rows IS NOT NULL").fetchall()[0][0] == \
        before.isoformat()
    # never served: not asked for again
    assert of.sync(con, [SLOT], datetime(2026, 11, 8), get=lambda at: pytest.fail("asked again"), pause=0)["reports"] == 0


def test_sync_asks_again_for_a_report_that_is_only_late():
    con = league()
    of.sync(con, [SLOT], of.from_et(datetime(2026, 11, 6, 18, 2)), get=lambda at: None, pause=0)
    assert of.sync(con, [SLOT], of.from_et(datetime(2026, 11, 6, 18, 7)), get=served, pause=0)["reports"] == 1


def test_sync_goes_on_after_a_report_it_cannot_read():
    con = league()
    later = of.from_et(datetime(2026, 11, 6, 18, 30))

    def get(at):
        return [words(20, 500, "Something else")] if at == SLOT else served(at)
    assert of.sync(con, [SLOT, later], datetime(2026, 11, 7), get=get, pause=0) == {
        "reports": 1, "missing": 0, "failed": 1}


def test_sync_goes_on_after_a_broken_download():
    con = league()
    later = of.from_et(datetime(2026, 11, 6, 18, 30))

    def get(at):
        if at == SLOT:
            raise RuntimeError("stream has ended unexpectedly")
        return served(at)
    assert of.sync(con, [SLOT, later], datetime(2026, 11, 7), get=get, pause=0, log=lambda _: None) == {
        "reports": 1, "missing": 0, "failed": 1}


def test_sync_stops_when_the_host_cannot_be_reached():
    asked = []

    def get(at):
        asked.append(at)
        raise TimeoutError("timed out")
    wanted = [of.from_et(datetime(2026, 11, 6, h, 0)) for h in (17, 18, 19)]
    out = of.sync(league(), wanted, datetime(2026, 11, 7), get=get, pause=0, log=lambda _: None)
    assert out["failed"] == 1 and len(asked) == 1           # each try could take the full timeout


def test_fetch_keeps_only_a_file_it_could_read(tmp_path, monkeypatch):
    monkeypatch.setattr(of, "PDF_DIR", tmp_path)
    monkeypatch.setattr(of, "download", lambda url: b"%PDF-1.4 cut sho")
    with pytest.raises(Exception):
        of.fetch(SLOT)
    assert list(tmp_path.iterdir()) == []
    monkeypatch.setattr(of, "download", lambda url: tiny_pdf([(20, 480, "Game")]))
    assert of.fetch(SLOT) == [[(20, 480, "Game")]]
    monkeypatch.setattr(of, "download", lambda url: pytest.fail("fetched twice"))
    assert of.fetch(SLOT) == [[(20, 480, "Game")]]


def test_slots_are_the_last_report_before_each_decision():
    con = league()
    for gid, tip, status in ((1, "2026-11-06T19:00:00", "STATUS_FINAL"), (2, "2026-11-06T19:00:00", "STATUS_FINAL"),
                             (3, "2026-11-06T22:30:00", "STATUS_FINAL"), (4, "2026-11-07T19:00:00", None),
                             (5, "2026-11-06T20:00:00", "STATUS_POSTPONED")):
        con.execute("INSERT INTO nba_games(game_id, season, date, tip, status, season_type) VALUES (?,2027,?,?,?,2)",
                    (gid, tip[:10], tip, status))
    assert of.slots(con, "2026-11-06", "2026-11-06") == [datetime(2026, 11, 6, 18, 0), datetime(2026, 11, 6, 21, 30)]


def test_due_are_the_slots_already_online():
    con = league()
    for gid, tip in ((1, "2026-11-05T19:00:00"), (2, "2026-11-06T19:00:00"), (3, "2026-11-06T22:30:00")):
        con.execute("INSERT INTO nba_games(game_id, season, date, tip, season_type) VALUES (?,2027,?,?,2)",
                    (gid, tip[:10], tip))
    assert of.due(con, datetime(2026, 11, 6, 18, 0), "2026-11-05") == [datetime(2026, 11, 5, 18, 0)]
    assert of.due(con, datetime(2026, 11, 6, 18, 5), "2026-11-06") == [datetime(2026, 11, 6, 18, 0)]


# ---------------- the tags at a moment ----------------

def tags_of(*rows):
    """rows: (report time, game day, team, player, status)."""
    return of.OfficialTags([(datetime.fromisoformat(at), day, team, pid, tag) for at, day, team, pid, tag in rows])


def test_asof_reads_the_last_report_online_by_then():
    t = tags_of(("2026-11-06T17:00:00", "2026-11-06", 2, 1, "QUESTIONABLE"),
                ("2026-11-06T18:00:00", "2026-11-06", 2, 1, "OUT"))
    assert t.asof("2026-11-06", datetime(2026, 11, 6, 17, 30)) == {1: "QUESTIONABLE"}
    assert t.asof("2026-11-06", datetime(2026, 11, 6, 18, 0)) == {1: "QUESTIONABLE"}      # stamped now: not up yet
    assert t.asof("2026-11-06", datetime(2026, 11, 6, 18, 15)) == {1: "OUT"}
    assert t.asof("2026-11-07", datetime(2026, 11, 6, 18, 15)) == {}


def test_asof_drops_a_player_the_later_report_no_longer_lists():
    t = tags_of(("2026-11-06T17:00:00", "2026-11-06", 2, 1, "QUESTIONABLE"),
                ("2026-11-06T18:00:00", "2026-11-06", 2, 2, "OUT"))
    assert t.asof("2026-11-06", datetime(2026, 11, 6, 18, 15)) == {2: "OUT"}


def test_submitted_teams_are_those_with_a_list():
    t = tags_of(("2026-11-06T18:00:00", "2026-11-06", 2, 1, "OUT"),
                ("2026-11-06T18:00:00", "2026-11-06", 14, None, "NOT_SUBMITTED"))
    when = datetime(2026, 11, 6, 18, 15)
    assert t.submitted("2026-11-06", when) == {2}
    assert t.asof("2026-11-06", when) == {1: "OUT"}
