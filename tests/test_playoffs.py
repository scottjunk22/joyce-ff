"""The playoffs: seeds, reseeding, the draft, moves, and the site around them."""

import datetime as dt

import pytest

from joyce_ff.league import announcements, auth, playoffs, progress, repo, runner, schema, scoring, standings
from joyce_ff.league.repo import RuleError
from joyce_ff.webapp import create_app

ET = progress.ET
CLUBS = ["KC", "BUF", "HOU", "LA", "GB", "PHI", "DAL", "DET", "MIN", "CHI", "SF", "TB",   # Wild Card
         "DEN", "SEA",                                                                     # on a bye
         "NYJ"]                                                                            # out
SLOTS = ("C", "K", "DEF/ST", "QB", "RB", "RB", "R", "R", "R")


@pytest.fixture()
def db():
    """A season with Week 15 played and final. Blue's team i (by id) has won
    11-i games' worth of the standings, likewise Red, so seeds follow ids."""
    conn = schema.connect(":memory:")
    schema.init_db(conn)
    sid = schema.seed_reference(conn)
    for c in CLUBS:
        conn.execute("INSERT INTO nfl_teams(season_id,abbr,name) VALUES (?,?,?)", (sid, c, c))
        for i in range(8):
            for pos in ("RB", "WR"):
                conn.execute("INSERT INTO nfl_players(season_id,gsis_id,name,position,nfl_team_abbr) "
                             "VALUES (?,?,?,?,?)", (sid, f"{c}-{pos}{i}", f"{c} {pos}{i}", pos, c))
    for conf in ("BLUE", "RED"):
        ts = teams(conn, sid, conf)
        wk = 0
        for i, a in enumerate(ts):                 # everyone plays everyone; the lower id wins
            for b in ts[i + 1:]:
                wk = wk % 15 + 1
                conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                             "VALUES (?,?,'CONFERENCE',?,?)", (sid, wk, a, b))
    for w in range(1, 16):
        for conf in ("BLUE", "RED"):
            for i, t in enumerate(teams(conn, sid, conf)):
                score(conn, sid, w, t, 50 - i)
        progress.mark_finalized(conn, sid, w)
    conn.commit()
    return conn, sid


def teams(conn, sid, conf):
    return [r["id"] for r in conn.execute(
        "SELECT t.id FROM teams t JOIN conferences c ON c.id=t.conference_id "
        "WHERE t.season_id=? AND c.code=? ORDER BY t.id", (sid, conf))]


def score(conn, sid, wk, team, pts):
    conn.execute("INSERT OR REPLACE INTO team_week_scores(season_id,team_id,ff_week,computed_points) "
                 "VALUES (?,?,?,?)", (sid, team, wk, pts))


def nfl_games(conn, sid, wk, kickoff=dt.datetime(2027, 1, 16, 16, 30, tzinfo=ET)):
    n = playoffs.NFL_GAMES[wk]
    progress.store_week_games(conn, sid, wk, [
        (f"g{wk}-{i}", CLUBS[2 * i], CLUBS[2 * i + 1], kickoff, False) for i in range(n)])
    conn.commit()


def pairs(conn, sid, wk):
    sd = playoffs.seeds(conn, sid)
    return [(sd[h]["conf"][0], sd[h]["seed"], sd[a]["seed"]) for h, a in playoffs.matchups(conn, sid, wk)]


def fill(conn, sid, wk, pool):
    """Draft the whole conference, always the next free asset for the team up."""
    b = playoffs.draft_board(conn, sid, wk, pool)
    while b["up"]:
        t = next(x for x in b["teams"] if x["id"] == b["up"])
        own = {(r["slot"], r["ref"]) for x in b["teams"] for r in x["roster"]}
        have = [r["slot"] for r in t["roster"]]
        a = next(a for a in b["assets"] if have.count(a["slot"]) < playoffs.CAPS[a["slot"]]
                 and (a["slot"], a["ref"]) not in own)
        playoffs.pick(conn, sid, wk, pool, t["id"], a["slot"], a["ref"])
        b = playoffs.draft_board(conn, sid, wk, pool)
    return b


def finish(conn, sid, wk, upset=()):
    """Every game final: the better seed wins unless it's in `upset`."""
    for h, a in playoffs.matchups(conn, sid, wk):
        score(conn, sid, wk, h, 10 if h in upset else 30)
        score(conn, sid, wk, a, 20)
    progress.mark_finalized(conn, sid, wk)
    playoffs.sync(conn, sid)


# --- seeds and matchups ------------------------------------------------------

def test_nothing_happens_until_week_15_is_final(db):
    conn, sid = db
    conn.execute("DELETE FROM settings WHERE key LIKE 'week_final:%:15'")
    playoffs.sync(conn, sid)
    assert playoffs.current_round(conn, sid) is None and playoffs.seeds(conn, sid) == {}


def test_round_one_and_reseeding_every_round(db):
    conn, sid = db
    playoffs.sync(conn, sid)
    playoffs.sync(conn, sid)                                   # running twice changes nothing
    assert pairs(conn, sid, 17) == [(c, i, 9 - i) for c in "BR" for i in (1, 2, 3, 4)]
    assert playoffs.matchups(conn, sid, 18) == []
    blue = teams(conn, sid, "BLUE")
    finish(conn, sid, 17, upset={blue[0], blue[2]})            # Blue's 8 and 6 win
    # best seed left plays the lowest: 2v8 and 4v6, not a fixed bracket
    assert pairs(conn, sid, 18) == [("B", 2, 8), ("B", 4, 6), ("R", 1, 4), ("R", 2, 3)]
    finish(conn, sid, 18, upset={blue[1]})
    assert pairs(conn, sid, 19) == [("B", 4, 8), ("R", 1, 2)]
    finish(conn, sid, 19)
    assert playoffs.matchups(conn, sid, 20) == [(blue[3], teams(conn, sid, "RED")[0])]


def test_a_round_waits_for_a_tie_only_the_commissioner_can_settle(db):
    conn, sid = db
    playoffs.sync(conn, sid)
    h, a = playoffs.matchups(conn, sid, 17)[0]
    for x, y in playoffs.matchups(conn, sid, 17):
        score(conn, sid, 17, x, 30), score(conn, sid, 17, y, 20)
    score(conn, sid, 17, h, 25), score(conn, sid, 17, a, 25)
    progress.mark_finalized(conn, sid, 17)
    playoffs.sync(conn, sid)
    assert playoffs.matchups(conn, sid, 18) == []
    conn.execute("INSERT INTO tiebreak_decisions(season_id,ff_week,home_team_id,away_team_id,winner_team_id,"
                 "decided_at) VALUES (?,17,?,?,?,'t')", (sid, h, a, a))
    playoffs.sync(conn, sid)
    assert pairs(conn, sid, 18)[:2] == [("B", 2, 8), ("B", 3, 4)]


def level(conn, sid, conf, i, j):
    """Make a conference's teams i and j identical on every tiebreaker."""
    a, b = teams(conn, sid, conf)[i], teams(conn, sid, conf)[j]
    conn.execute("DELETE FROM matchups WHERE home_team_id=? AND away_team_id=?", (a, b))
    for w in range(1, 16):
        score(conn, sid, w, b, 50 - i)
    conn.execute("UPDATE matchups SET ff_week=1 WHERE home_team_id IN (?,?) OR away_team_id IN (?,?)", (a, b, a, b))
    conn.commit()
    return a, b


def test_a_dead_tie_for_a_seed_is_the_commissioners_call(db):
    conn, sid = db
    a, b = level(conn, sid, "BLUE", 7, 8)                      # 8th and 9th: in or out
    playoffs.sync(conn, sid)
    assert playoffs.current_round(conn, sid) is None
    (q,) = playoffs.problems(conn, sid)
    assert q["kind"] == "order" and "#8" in q["title"] and {t["id"] for t in q["teams"]} == {a, b}
    with pytest.raises(RuleError):
        playoffs.set_order(conn, sid, "BLUE", teams(conn, sid, "BLUE")[0])
    playoffs.set_order(conn, sid, "BLUE", b)
    assert playoffs.seeds(conn, sid)[b]["seed"] == 8 and playoffs.seeds(conn, sid)[a]["seed"] == 9
    assert playoffs.problems(conn, sid) == []


def test_a_dead_tie_below_the_cut_holds_nothing_up(db):
    conn, sid = db
    level(conn, sid, "BLUE", 9, 10)
    playoffs.sync(conn, sid)
    assert playoffs.current_round(conn, sid) == 17


def test_a_correction_moves_matchups_only_before_the_draft(db):
    conn, sid = db
    nfl_games(conn, sid, 18)
    playoffs.sync(conn, sid)
    blue, red = teams(conn, sid, "BLUE"), teams(conn, sid, "RED")
    finish(conn, sid, 17)
    playoffs.pick(conn, sid, 18, "BLUE", blue[0], "QB", "KC")
    score(conn, sid, 17, blue[0], 1), score(conn, sid, 17, red[0], 1)       # both results flip
    playoffs.sync(conn, sid)
    assert pairs(conn, sid, 18) == [("B", 1, 4), ("B", 2, 3), ("R", 2, 8), ("R", 3, 4)]
    (q,) = playoffs.problems(conn, sid)
    assert q["kind"] == "changed" and "Blue Divisional" in q["title"]
    playoffs.start_over(conn, sid, 18, "BLUE")
    assert pairs(conn, sid, 18)[:2] == [("B", 2, 8), ("B", 3, 4)] and playoffs.problems(conn, sid) == []


def test_the_champion_is_recorded_but_never_over_a_hand_entered_one(db):
    conn, sid = db
    year = conn.execute("SELECT year FROM seasons").fetchone()["year"]
    conn.execute("DELETE FROM champions WHERE year=?", (year,))
    playoffs.sync(conn, sid)
    for wk in playoffs.ROUNDS:
        finish(conn, sid, wk)
    (h, a), = playoffs.matchups(conn, sid, 20)
    name = lambda t: conn.execute("SELECT name FROM teams WHERE id=?", (t,)).fetchone()["name"]
    row = lambda: tuple(conn.execute("SELECT team, runner_up FROM champions WHERE year=?", (year,)).fetchone())
    assert row() == (name(h), name(a))
    score(conn, sid, 20, h, 1)                                 # a stat correction flips the Super Bowl
    playoffs.sync(conn, sid)
    assert row() == (name(a), name(h))
    conn.execute("UPDATE champions SET team='By hand', note=NULL WHERE year=?", (year,))
    playoffs.sync(conn, sid)
    assert row()[0] == "By hand"


def test_playoff_games_never_touch_the_regular_season(db):
    conn, sid = db
    before = standings.compute_standings(conn, sid, 15)
    playoffs.sync(conn, sid)
    finish(conn, sid, 17, upset=set(teams(conn, sid, "BLUE")))
    assert standings.compute_standings(conn, sid, 17) == before
    assert standings.run_elimination(conn, sid, 17) == []


# --- the draft ---------------------------------------------------------------

def start(conn, sid, wk=17):
    playoffs.sync(conn, sid)
    nfl_games(conn, sid, wk)
    return teams(conn, sid, "BLUE"), teams(conn, sid, "RED")


def own(conn, sid, team, *assets):
    for slot, ref in assets:
        conn.execute("INSERT INTO roster_entries(season_id,team_id,asset_kind,asset_ref,unit_type,roster_slot,"
                     "acquired_ff_week,acquired_via,created_at) VALUES (?,?,?,?,?,?,1,'DRAFT','t')",
                     (sid, team, playoffs._kind(slot), ref, slot if "-" not in ref else None, slot))
    conn.commit()


def up(conn, sid, wk=17, pool="BLUE"):
    b = playoffs.draft_board(conn, sid, wk, pool)
    return b["up"], b["round"]


def test_pick_order_is_one_to_eight_and_full_teams_are_skipped(db):
    conn, sid = db
    blue, _ = start(conn, sid)
    own(conn, sid, blue[0], ("QB", "KC"), ("RB", "KC-RB0"), ("R", "KC-WR0"))
    playoffs.set_keepers(conn, sid, 17, blue[0], [("QB", "KC"), ("RB", "KC-RB0"), ("R", "KC-WR0")])
    seen = []
    b = playoffs.draft_board(conn, sid, 17, "BLUE")
    while b["up"]:
        seen.append((b["round"], b["up"]))
        t = next(x for x in b["teams"] if x["id"] == b["up"])
        taken = {(r["slot"], r["ref"]) for x in b["teams"] for r in x["roster"]}
        have = [r["slot"] for r in t["roster"]]
        a = next(a for a in b["assets"] if have.count(a["slot"]) < playoffs.CAPS[a["slot"]]
                 and (a["slot"], a["ref"]) not in taken)
        playoffs.pick(conn, sid, 17, "BLUE", t["id"], a["slot"], a["ref"])
        b = playoffs.draft_board(conn, sid, 17, "BLUE")
    eight = blue[:8]
    assert seen == [(r, t) for r in range(1, 7) for t in eight] + [(r, t) for r in (7, 8, 9) for t in eight[1:]]
    playoffs.post(conn, sid, 17, "BLUE")
    got = [r["roster_slot"] for r in conn.execute(
        "SELECT roster_slot FROM weekly_lineups WHERE team_id=? AND ff_week=17", (blue[0],))]
    assert sorted(got) == sorted(SLOTS)


def test_taking_a_pick_back_puts_that_team_up_again(db):
    conn, sid = db
    blue, _ = start(conn, sid)
    for i in range(3):
        playoffs.pick(conn, sid, 17, "BLUE", blue[i], "QB", CLUBS[i])
    assert up(conn, sid) == (blue[3], 1)
    entry = playoffs.draft_board(conn, sid, 17, "BLUE")["teams"][0]["roster"][0]["id"]
    playoffs.remove_pick(conn, sid, 17, "BLUE", entry)
    assert up(conn, sid) == (blue[0], 1)
    playoffs.undo_pick(conn, sid, 17, "BLUE")                  # the latest one: blue[2]'s
    playoffs.pick(conn, sid, 17, "BLUE", blue[0], "QB", "KC")
    assert up(conn, sid) == (blue[2], 1)


def test_what_a_pick_refuses(db):
    conn, sid = db
    blue, red = start(conn, sid)
    playoffs.pick(conn, sid, 17, "BLUE", blue[0], "QB", "KC")
    with pytest.raises(RuleError, match="already has KC QB"):
        playoffs.pick(conn, sid, 17, "BLUE", blue[1], "QB", "KC")
    with pytest.raises(RuleError, match="spot is full"):
        playoffs.pick(conn, sid, 17, "BLUE", blue[0], "QB", "BUF")
    with pytest.raises(RuleError, match="isn't in this draft"):
        playoffs.pick(conn, sid, 17, "BLUE", blue[8], "QB", "BUF")          # 9th place
    with pytest.raises(RuleError, match="know of"):
        playoffs.pick(conn, sid, 17, "BLUE", blue[1], "RB", "KC-WR0")       # not a running back
    playoffs.pick(conn, sid, 17, "RED", red[0], "QB", "KC")                 # a separate pool
    playoffs.pick(conn, sid, 17, "BLUE", blue[1], "K", "KC")                # the same club's kicker is his own
    assert not conn.in_transaction


def test_keeper_rules(db):
    conn, sid = db
    blue, _ = start(conn, sid)
    own(conn, sid, blue[0], ("QB", "KC"), ("RB", "KC-RB0"), ("RB", "KC-RB1"), ("RB", "KC-RB2"), ("R", "KC-WR0"))
    keep = lambda *k: playoffs.set_keepers(conn, sid, 17, blue[0], list(k))
    keep(("QB", "KC"), ("RB", "KC-RB0"))
    with pytest.raises(RuleError, match="already has 2 RB"):
        keep(("RB", "KC-RB0"), ("RB", "KC-RB1"), ("RB", "KC-RB2"))
    assert len(playoffs.kept(conn, sid, 17, blue[0])) == 2     # a refusal leaves the old ones
    with pytest.raises(RuleError, match="up to 3"):
        keep(("QB", "KC"), ("RB", "KC-RB0"), ("RB", "KC-RB1"), ("R", "KC-WR0"))
    with pytest.raises(RuleError, match="has to come from"):
        keep(("QB", "BUF"))
    playoffs.pick(conn, sid, 17, "BLUE", blue[1], "QB", "BUF")
    with pytest.raises(RuleError, match="has started"):
        keep()


def test_later_keepers_come_from_the_last_rounds_roster_and_none_in_the_super_bowl(db):
    conn, sid = db
    blue, _ = start(conn, sid)
    fill(conn, sid, 17, "BLUE")
    playoffs.post(conn, sid, 17, "BLUE")
    finish(conn, sid, 17)
    nfl_games(conn, sid, 18)
    top = playoffs.draft_board(conn, sid, 18, "BLUE")["teams"][0]
    assert len(top["had"]) == 9 and {(r["slot"], r["ref"]) for r in top["had"]} == {
        (r["roster_slot"], r["asset_ref"]) for r in conn.execute(
            "SELECT * FROM weekly_lineups WHERE team_id=? AND ff_week=17", (blue[0],))}
    for wk in (18, 19):
        finish(conn, sid, wk)
    nfl_games(conn, sid, 20)
    b = playoffs.draft_board(conn, sid, 20, "SB")
    assert b["max_keepers"] == 0 and len(b["teams"]) == 2 and all(t["had"] == [] for t in b["teams"])
    with pytest.raises(RuleError, match="nobody is kept"):
        playoffs.set_keepers(conn, sid, 20, blue[0], [("QB", "KC")])


def test_super_bowl_pick_order(db):
    conn, sid = db
    playoffs.sync(conn, sid)
    b, r = teams(conn, sid, "BLUE")[1], teams(conn, sid, "RED")[0]
    assert playoffs._super_bowl_order(conn, sid, b, r) == (r, b)           # the better record
    b = teams(conn, sid, "BLUE")[0]
    assert playoffs._super_bowl_order(conn, sid, b, r) is None             # dead level: his call
    score(conn, sid, 3, r, 60)                                             # more conference points
    assert playoffs._super_bowl_order(conn, sid, b, r) == (r, b)


def test_only_players_still_playing_are_listed_and_byes_are_marked(db):
    conn, sid = db
    playoffs.sync(conn, sid)
    assets = lambda: playoffs.draft_board(conn, sid, 17, "BLUE")
    assert not assets()["schedule_known"] and {"NYJ"} <= {a["team"] for a in assets()["assets"]}
    nfl_games(conn, sid, 17)
    conn.execute("INSERT INTO settings(key,value) VALUES (?,?)", (progress.playoff_byes_key(sid), "DEN,SEA"))
    b = assets()
    assert b["schedule_known"] and "NYJ" not in {a["team"] for a in b["assets"]}
    assert {a["team"] for a in b["assets"] if a["bye"]} == {"DEN", "SEA"}


def test_first_round_byes_are_the_best_record_not_playing():
    reg = [("DEN", "KC", 30, 10), ("DEN", "NYJ", 30, 10), ("KC", "NYJ", 20, 10),
           ("SEA", "LA", 20, 10), ("SEA", "ARI", 20, 20), ("LA", "ARI", 20, 10)]
    assert playoffs._first_round_byes(reg, {"KC", "LA"}) == {"DEN", "SEA"}


def test_posting_needs_every_roster_and_reopening_is_guarded(db):
    conn, sid = db
    blue, _ = start(conn, sid)
    with pytest.raises(RuleError, match="not every roster"):
        playoffs.post(conn, sid, 17, "BLUE")
    fill(conn, sid, 17, "BLUE")
    playoffs.post(conn, sid, 17, "BLUE")
    with pytest.raises(RuleError, match="posted"):
        playoffs.undo_pick(conn, sid, 17, "BLUE")
    playoffs.reopen(conn, sid, 17, "BLUE")
    assert conn.execute("SELECT COUNT(*) n FROM weekly_lineups WHERE ff_week=17").fetchone()["n"] == 72
    playoffs.post(conn, sid, 17, "BLUE")
    finish(conn, sid, 17)
    nfl_games(conn, sid, 18)
    playoffs.pick(conn, sid, 18, "BLUE", blue[0], "QB", "KC")
    with pytest.raises(RuleError, match="already been started"):
        playoffs.reopen(conn, sid, 17, "BLUE")


# --- moves -------------------------------------------------------------------

BEFORE = dt.datetime(2027, 1, 15, 12, tzinfo=ET)
DURING = dt.datetime(2027, 1, 16, 18, tzinfo=ET)


@pytest.fixture()
def posted(db):
    conn, sid = db
    blue, _ = start(conn, sid)
    fill(conn, sid, 17, "BLUE")
    playoffs.post(conn, sid, 17, "BLUE")
    mine = {(r["roster_slot"], r["asset_ref"]) for r in conn.execute(
        "SELECT * FROM weekly_lineups WHERE team_id=? AND ff_week=17", (blue[0],))}
    out = next(ref for s, ref in mine if s == "R")
    taken = {r["asset_ref"] for r in conn.execute("SELECT asset_ref FROM weekly_lineups WHERE ff_week=17")}
    free = [p["gsis_id"] for p in conn.execute("SELECT gsis_id FROM nfl_players WHERE position='WR' "
                                               "AND nfl_team_abbr='KC'") if p["gsis_id"] not in taken] or \
           [p["gsis_id"] for p in conn.execute("SELECT gsis_id FROM nfl_players WHERE position='WR' "
                                               "AND nfl_team_abbr='TB'") if p["gsis_id"] not in taken]
    return conn, sid, blue, out, free


def test_a_move_costs_a_free_one_first_and_can_be_reversed(posted):
    conn, sid, blue, out, free = posted
    fees = []
    for i in range(6):
        tx = playoffs.move(conn, sid, 17, blue[0], "R", out if i == 0 else free[(i - 1) % 2], free[i % 2], "Steve",
                           now=BEFORE)
        fees.append(conn.execute("SELECT fee_cents FROM transactions WHERE id=?", (tx,)).fetchone()["fee_cents"])
    assert fees == [0, 0, 0, 0, 0, 200]
    last = free[5 % 2]
    repo.reverse_transaction(conn, tx)
    on = {r["asset_ref"] for r in conn.execute("SELECT asset_ref FROM weekly_lineups WHERE team_id=? AND ff_week=17",
                                               (blue[0],))}
    assert last not in on and free[4 % 2] in on and len(on) >= 6
    assert conn.execute("SELECT COUNT(*) n FROM roster_entries").fetchone()["n"] == 0   # regular rosters untouched


def test_what_a_move_refuses(posted):
    conn, sid, blue, out, free = posted
    theirs = conn.execute("SELECT asset_ref FROM weekly_lineups WHERE team_id=? AND ff_week=17 AND roster_slot='R'",
                          (blue[1],)).fetchone()["asset_ref"]
    with pytest.raises(RuleError, match=" is on "):
        playoffs.move(conn, sid, 17, blue[0], "R", out, theirs, now=BEFORE)
    with pytest.raises(playoffs.GameStarted):
        playoffs.move(conn, sid, 17, blue[0], "R", out, free[0], now=DURING)
    playoffs.move(conn, sid, 17, blue[0], "R", out, free[0], now=DURING, agreed_before=True)
    with pytest.raises(RuleError, match="post the rosters"):
        playoffs.move(conn, sid, 17, teams(conn, sid, "RED")[0], "R", out, free[1], now=BEFORE)
    with pytest.raises(RuleError, match="isn't playing"):
        playoffs.move(conn, sid, 17, blue[9], "R", out, free[1], now=BEFORE)
    with pytest.raises(RuleError, match="transaction has been made"):
        playoffs.reopen(conn, sid, 17, "BLUE")


def test_regular_moves_and_lineups_end_with_the_season(db):
    conn, sid = db
    t = teams(conn, sid, "BLUE")[0]
    for go in (lambda: repo.do_trade(conn, sid, t, "QB", "KC", "BUF", ff_week=17),
               lambda: repo.do_open(conn, sid, t, "QB", "KC", "BUF", 17),
               lambda: repo.set_lineup(conn, sid, t, 17, [])):
        with pytest.raises(RuleError, match="ended with the regular season"):
            go()


# --- the clock, scoring week, and database ----------------------------------

def test_rounds_are_the_nfl_playoff_weeks_whatever_the_season_offset(db):
    conn, sid = db
    conn.execute("UPDATE seasons SET ff_start_nfl_week=1")
    assert [scoring.nfl_week_for(conn, sid, w) for w in playoffs.ROUNDS] == [19, 20, 21, 22]
    assert scoring.nfl_week_for(conn, sid, 15) == 15


def test_the_site_moves_to_a_round_tuesday_at_6am_central(db):
    conn, sid = db
    conn.execute("UPDATE seasons SET current_ff_week=15")
    for w in range(1, 16):
        back = dt.timedelta(weeks=15 - w)
        progress.store_kickoffs(conn, sid, w, dt.datetime(2026, 12, 31, 20, 15, tzinfo=ET) - back,
                                dt.datetime(2027, 1, 3, 20, 20, tzinfo=ET) - back)
    playoffs.sync(conn, sid)
    at = lambda h: dt.datetime(2027, 1, 5, h, 30, tzinfo=ET)
    for clock in (progress.lineup_week, progress.scoreboard_week):
        assert clock(conn, sid, at(6)) == 15 and clock(conn, sid, at(7)) == 17


def test_a_round_finalizes_only_with_every_game_and_every_roster(db):
    conn, sid = db
    start(conn, sid)
    fill(conn, sid, 17, "BLUE")
    playoffs.post(conn, sid, 17, "BLUE")
    assert not playoffs.ready_to_finalize(conn, sid, 17, 6)    # Red isn't posted
    fill(conn, sid, 17, "RED")
    playoffs.post(conn, sid, 17, "RED")
    assert playoffs.ready_to_finalize(conn, sid, 17, 6) and not playoffs.ready_to_finalize(conn, sid, 17, 4)


def test_an_older_database_gains_playoff_games_and_keeps_its_rows(tmp_path):
    conn = schema.connect(tmp_path / "old.sqlite")
    schema.init_db(conn)
    sid = schema.seed_reference(conn)
    a, b = teams(conn, sid, "BLUE")[:2]
    conn.execute("DROP TABLE matchups")
    conn.execute("CREATE TABLE matchups (id INTEGER PRIMARY KEY AUTOINCREMENT, season_id INTEGER NOT NULL, "
                 "ff_week INTEGER NOT NULL, kind TEXT NOT NULL CHECK (kind IN "
                 "('INTERLEAGUE','CONFERENCE','BYE','NO_PLAY')), home_team_id INTEGER, away_team_id INTEGER)")
    conn.execute("INSERT INTO matchups VALUES (41,?,9,'CONFERENCE',?,?)", (sid, a, b))
    conn.commit()
    schema.migrate(conn)
    schema.migrate(conn)
    assert [tuple(r) for r in conn.execute("SELECT * FROM matchups")] == [(41, sid, 9, "CONFERENCE", a, b)]
    conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                 "VALUES (?,17,'PLAYOFF',?,?)", (sid, a, b))


def test_announcements_stay_with_their_part_of_the_season(db):
    conn, sid = db
    announcements.post(conn, None, "regular", "Steve")
    announcements.post(conn, None, "playoff", "Steve", playoff_season=sid)
    assert [a["body"] for a in announcements.active(conn)] == ["regular"]
    assert [a["body"] for a in announcements.active(conn, sid)] == ["playoff"]


# --- through the website -----------------------------------------------------

@pytest.fixture()
def site(db, tmp_path):
    conn, sid = db
    playoffs.sync(conn, sid)
    nfl_games(conn, sid, 17)
    conn.execute("UPDATE seasons SET current_ff_week=17")
    auth.set_admin_passcode(conn, "Steve", "commish")
    conn.commit()
    path = tmp_path / "league.sqlite"
    disk = schema.connect(path)
    conn.backup(disk)
    disk.close()
    app = create_app(path)
    app.config.update(TESTING=True)
    c = app.test_client()
    c.sid, c.path = sid, path
    return c


def test_nobody_sees_a_draft_until_it_is_posted(site):
    post = lambda what, **b: site.post(f"/api/admin/playoffs/{what}", json={"passcode": "commish", "pool": "BLUE", **b})
    assert site.post("/api/admin/playoffs/board", json={"passcode": "nope"}).status_code == 403
    board = post("board").get_json()["board"]
    first = board["teams"][0]["id"]
    assert post("pick", team=first, slot="QB", ref="KC").get_json()["board"]["teams"][0]["roster"]
    s = site.get("/api/state").get_json()
    assert s["playoffs"]["on"] and s["lineups"] is None and len(s["scoreboard"]) == 8
    assert not any(g["rosters_in"] for g in s["scoreboard"]) and "KC" not in str(s["scoreboard"])
    assert [(g["home"]["conf"], g["home"]["seed"]) for g in s["scoreboard"]] == [
        (c, i) for c in ("BLUE", "RED") for i in (1, 2, 3, 4)]
    d = site.get(f"/api/team/{first}/detail?week=17").get_json()
    assert d["final_roster"] and not d["box"]
    conn = schema.connect(site.path)
    playoffs.undo_pick(conn, site.sid, 17, "BLUE")
    fill(conn, site.sid, 17, "BLUE")
    conn.close()
    assert post("post").status_code == 200
    s = site.get("/api/state").get_json()
    assert [g["rosters_in"] for g in s["scoreboard"]] == [True] * 4 + [False] * 4
    d = site.get(f"/api/team/{first}/detail?week=17").get_json()
    assert len(d["roster"]) == 9 and not d["final_roster"]
    r = site.get("/api/rosters").get_json()
    assert r["week_name"] == "Wild Card" and r["drafted"] == ["BLUE"]
    assert len(r["conferences"]["BLUE"]) == 8 and len(r["conferences"]["RED"]) == 11


def test_announcements_and_transactions_start_fresh_in_the_playoffs(site):
    conn = schema.connect(site.path)
    announcements.post(conn, None, "from the regular season", "Steve")
    conn.close()
    r = site.post("/api/admin/announcement", json={"passcode": "commish", "body": "playoff news", "week": 17})
    assert [a["body"] for a in r.get_json()["announcements"]] == ["playoff news"]
    bodies = lambda wk: [a["body"] for a in site.get(f"/api/state?week={wk}").get_json()["announcements"]]
    assert bodies(17) == ["playoff news"] and bodies(15) == ["from the regular season"]
