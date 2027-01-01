"""End-to-end tests of the Flask layer: passcode gating + repo wiring."""

import pytest

from joyce_ff.league import auth, schema
from joyce_ff.webapp import create_app


@pytest.fixture()
def client(tmp_path):
    db = tmp_path / "league.sqlite"
    conn = schema.connect(db)
    schema.init_db(conn)
    sid = schema.seed_reference(conn)
    conn.execute("INSERT INTO nfl_teams(season_id,abbr,name,bye_ff_week) VALUES (?,?,?,?)",
                 (sid, "ATL", "Atlanta", 7))
    conn.execute("INSERT INTO nfl_teams(season_id,abbr,name,bye_ff_week) VALUES (?,?,?,?)",
                 (sid, "DEN", "Denver", 9))
    conn.execute("INSERT INTO nfl_players(season_id,gsis_id,name,position,nfl_team_abbr) "
                 "VALUES (?,?,?,?,?)", (sid, "p_bijan", "Bijan Robinson", "RB", "ATL"))
    conn.execute("INSERT INTO nfl_players(season_id,gsis_id,name,position,nfl_team_abbr) "
                 "VALUES (?,?,?,?,?)", (sid, "p_warren", "Jaylen Warren", "RB", "DEN"))
    otb = conn.execute("SELECT id FROM teams WHERE name='OT Blitz'").fetchone()["id"]
    conn.execute("INSERT INTO roster_entries(season_id,team_id,asset_kind,asset_ref,"
                 "roster_slot,acquired_ff_week,acquired_via,created_at) "
                 "VALUES (?,?,'PLAYER','p_bijan','RB',1,'DRAFT','t')", (sid, otb))
    conn.commit()
    auth.set_team_passcode(conn, otb, "otblitz")
    auth.set_admin_passcode(conn, "Steve", "commish")
    conn.close()
    app = create_app(db)
    app.config.update(TESTING=True)
    c = app.test_client()
    c.otb = otb
    c.dbpath = str(db)
    return c


def test_dashboard_and_health(client):
    assert client.get("/").status_code == 200
    assert client.get("/healthz").get_json() == {"ok": True}


def test_otblitz_private_board_is_gated(client):
    assert client.get("/otblitz").status_code == 200          # shell page is public
    assert client.get("/api/otblitz/board").status_code == 403  # data is locked (no passcode set)
    conn = schema.connect(client.dbpath)
    auth.set_platform_passcode(conn, "sauce")
    conn.close()
    assert client.get("/api/otblitz/board?pc=wrong").status_code == 403
    # right passcode passes the gate (404 only because no board cache exists in the test)
    assert client.get("/api/otblitz/board?pc=sauce").status_code in (200, 404)


def test_available_endpoint(client):
    r = client.get(f"/api/team/{client.otb}/available?position=RB")
    refs = {p["gsis_id"] for p in r.get_json()["available"]}
    assert "p_warren" in refs and "p_bijan" not in refs   # bijan is owned


def test_trade_requires_correct_passcode(client):
    r = client.post(f"/api/team/{client.otb}/trade",
                    json={"passcode": "nope", "position": "RB", "out": "p_bijan", "in": "p_warren"})
    assert r.status_code == 403


def test_trade_rule_error_is_400_with_message(client):
    r = client.post(f"/api/team/{client.otb}/trade",
                    json={"passcode": "otblitz", "position": "RB", "out": "p_warren", "in": "p_bijan"})
    assert r.status_code == 400 and "don't own" in r.get_json()["error"]


def test_valid_trade_succeeds(client):
    r = client.post(f"/api/team/{client.otb}/trade",
                    json={"passcode": "otblitz", "position": "RB", "out": "p_bijan", "in": "p_warren"})
    assert r.status_code == 200 and r.get_json()["ok"] is True


def test_create_app_honors_env_db_path(tmp_path, monkeypatch):
    db = tmp_path / "env.sqlite"
    conn = schema.connect(db)
    schema.init_db(conn)
    schema.seed_reference(conn)
    conn.close()
    monkeypatch.setenv("JOYCE_DB_PATH", str(db))
    app = create_app()
    assert app.config["DB_PATH"] == str(db)
    with app.test_client() as c:
        assert c.get("/healthz").status_code == 200


def test_wsgi_module_exposes_app():
    import wsgi
    assert wsgi.app is not None


def test_state_season_selection(client):
    conn = schema.connect(client.dbpath)
    old = conn.execute("SELECT id, year FROM seasons ORDER BY year DESC LIMIT 1").fetchone()
    sid2 = schema.seed_reference(conn, year=old["year"] + 1, label="next")
    conn.commit()
    conn.close()
    d = client.get("/api/state").get_json()
    assert d["season"]["id"] == sid2                       # newest season by default
    assert len(d["season"]["seasons"]) == 2
    d_old = client.get(f"/api/state?season={old['id']}").get_json()
    assert d_old["season"]["id"] == old["id"]              # ?season selects a prior year


def test_state_has_lineup_summary_and_alive_flag(client):
    d = client.get("/api/state").get_json()
    # current-week lineup-submission summary drives flags + commissioner view
    lu = d["lineups"]
    assert set(lu) >= {"week", "in", "total", "not_in"}
    assert lu["in"] == 0                         # no lineups set in this fixture
    assert lu["total"] >= 1 and len(lu["not_in"]) == lu["total"]
    # regression: standings rows must carry `alive` — without it the UI applied
    # the `dead` class (opacity .45) to every row and dimmed the whole table.
    row = d["standings"]["BLUE"][0]
    assert row["alive"] is True and "team_number" in row


def test_lineup_count_includes_teams_out_of_the_elimination_pool(client):
    """The pool is a side pot: a team knocked out still plays and still sets a
    lineup, so the commissioner's "N of M lineups in" keeps counting it."""
    before = client.get("/api/state").get_json()["lineups"]
    conn = schema.connect(client.dbpath)
    conn.execute("UPDATE teams SET alive=0, eliminated_ff_week=1 WHERE id=?", (client.otb,))
    conn.commit()
    conn.close()
    after = client.get("/api/state").get_json()["lineups"]
    assert after["total"] == before["total"]
    assert client.otb in {t["id"] for t in after["not_in"]}


def test_admin_score_override(client):
    bad = client.post(f"/api/admin/team/{client.otb}/score",
                      json={"passcode": "otblitz", "week": 1, "points": 99})
    assert bad.status_code == 403                                    # team passcode not enough
    ok = client.post(f"/api/admin/team/{client.otb}/score",
                     json={"passcode": "commish", "week": 1, "points": 99})
    assert ok.status_code == 200
    conn = schema.connect(client.dbpath)
    r = conn.execute("SELECT computed_points, adjusted FROM team_week_scores "
                     "WHERE team_id=? AND ff_week=1", (client.otb,)).fetchone()
    conn.close()
    assert r["computed_points"] == 99 and r["adjusted"] == 1


def test_only_commissioner_edits_other_weeks(client):
    cur = client.get("/api/state").get_json()["season"]["current"]
    mgr = client.post(f"/api/team/{client.otb}/lineup",
                      json={"passcode": "otblitz", "week": cur + 1, "starters": []})
    assert mgr.status_code == 400 and "commissioner" in mgr.get_json()["error"]
    # commissioner passes the week gate (then fails on the empty roster, a different error)
    comm = client.post(f"/api/team/{client.otb}/lineup",
                       json={"passcode": "commish", "week": cur + 1, "starters": []})
    assert comm.status_code == 400 and "commissioner can change" not in comm.get_json().get("error", "")


def test_admin_endpoints_require_commissioner(client):
    # team passcode is NOT enough for admin
    bad = client.post(f"/api/admin/team/{client.otb}",
                      json={"passcode": "otblitz", "manager_names": "X"})
    assert bad.status_code == 403
    ok = client.post(f"/api/admin/team/{client.otb}",
                     json={"passcode": "commish", "manager_names": "Scott & Drew"})
    assert ok.status_code == 200


def test_an_open_reports_who_it_covers_for_the_roster_lineup_and_box_score(client):
    r = client.post(f"/api/team/{client.otb}/open",
                    json={"passcode": "commish", "position": "RB", "out": "p_bijan",
                          "in": "p_warren", "week": 7})                   # Bijan's bye week
    assert r.status_code == 200, r.get_json()
    d = client.get(f"/api/team/{client.otb}/detail?week=7").get_json()
    (o,) = d["opens"]
    assert (o["name"], o["team"], o["covering"], o["covering_name"], o["covering_short"]) == \
        ("Jaylen Warren", "DEN", "p_bijan", "Bijan Robinson", "Robinson")


def test_a_player_traded_in_for_someone_who_already_played_is_flagged(client):
    """His replacement can't start this week, so Set Lineup can dim the button
    and say why instead of only rejecting the submit (Scott, 2026-09-18)."""
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conn.execute("INSERT INTO nfl_week_games(season_id,ff_week,game_id,home_team,away_team,"
                 "kickoff,final) VALUES (?,3,'g3','ATL','DEN','2026-09-20T12:00:00-05:00',1)", (sid,))
    conn.commit()
    conn.close()
    r = client.post(f"/api/team/{client.otb}/trade",      # commissioner: files against week 3
                    json={"passcode": "commish", "position": "RB", "out": "p_bijan",
                          "in": "p_warren", "week": 3})
    assert r.status_code == 200, r.get_json()
    # the trade's own pop-up says so, and Set Lineup gives the same reason
    why = "Bijan Robinson's game had already kicked off."
    assert r.get_json()["lineup_note"].startswith("Jaylen Warren can't start ")
    assert r.get_json()["lineup_note"].endswith(" — " + why)
    d = client.get(f"/api/team/{client.otb}/detail?week=3").get_json()
    (came_in,) = [e for e in d["roster"] if e["asset_ref"] == "p_warren"]
    assert (came_in["blocked_by"], came_in["blocked_why"]) == ("Bijan Robinson", why)

    # ...and trading the waiting man on doesn't free the spot: the next man
    # waits too, and is told about both of them (Scott, 2026-10-04).
    conn = schema.connect(client.dbpath)
    conn.execute("INSERT INTO nfl_players(season_id,gsis_id,name,position,nfl_team_abbr) "
                 "VALUES (?,'p_hall','Breece Hall','RB','ATL')", (sid,))
    conn.commit()
    conn.close()
    r = client.post(f"/api/team/{client.otb}/trade",
                    json={"passcode": "commish", "position": "RB", "out": "p_warren",
                          "in": "p_hall", "week": 3})
    assert r.status_code == 200, r.get_json()
    why = ("you traded Jaylen Warren for him, and Jaylen Warren was already waiting: "
           "Bijan Robinson's game had already kicked off.")
    assert r.get_json()["lineup_note"].endswith(" — " + why)
    d = client.get(f"/api/team/{client.otb}/detail?week=3").get_json()
    (last,) = [e for e in d["roster"] if e["asset_ref"] == "p_hall"]
    assert (last["blocked_by"], last["blocked_why"]) == ("Bijan Robinson", why)


def test_the_commissioner_can_see_every_move_of_the_season(client):
    """The main feed only keeps recent moves; this one keeps all of them, with
    the running count against the five free ones (Scott, 2026-09-18)."""
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conn.execute("INSERT INTO nfl_players(season_id,gsis_id,name,position,nfl_team_abbr) "
                 "VALUES (?,'p_hall','Breece Hall','RB','ATL')", (sid,))
    conn.commit()
    conn.close()
    for out, inn in (("p_bijan", "p_warren"), ("p_warren", "p_hall")):
        r = client.post(f"/api/team/{client.otb}/trade",
                        json={"passcode": "commish", "position": "RB", "out": out,
                              "in": inn, "week": 3})
        assert r.status_code == 200, r.get_json()
    assert client.post("/api/admin/moves", json={"passcode": "otblitz"}).status_code == 403
    mv = client.post("/api/admin/moves", json={"passcode": "commish"}).get_json()["moves"]
    assert [(m["week"], m["team"], m["free_n"]) for m in mv] ==         [(3, "OT Blitz", 2), (3, "OT Blitz", 1)]            # newest first, counted oldest first
    assert all(m["at"] for m in mv)                         # when each was made, for the list
    st = client.get("/api/state").get_json()                # and for the public feed
    assert all(t["at"] for t in st["transactions"]["BLUE"])
    det = client.get(f"/api/team/{client.otb}/detail").get_json()
    assert all(h["at"] for h in det["history"])             # and a team's own account


def test_review_can_ask_whether_a_player_is_still_free(client):
    """Set before the PIN step, so a manager who was beaten to a player hears it
    before he types anything (Scott, 2026-09-18)."""
    free = client.get(f"/api/team/{client.otb}/claim-check?position=RB&ref=p_warren").get_json()
    assert free == {"available": True}
    mine = client.get(f"/api/team/{client.otb}/claim-check?position=RB&ref=p_bijan").get_json()
    assert mine == {"available": False, "error": "Bijan Robinson is already on your roster"}


def test_the_money_summary_adds_up_and_a_payment_can_be_removed(client):
    """His dad collects entry fees at the drafts and move fees at the door all
    season, and had nowhere to see the running total (Scott, 2026-09-24)."""
    assert client.post("/api/admin/money", json={"passcode": "otblitz"}).status_code == 403
    m = client.post("/api/admin/money", json={"passcode": "commish"}).get_json()
    assert m["collected_cents"] == 0
    assert m["owed_cents"] == 80_00 * m["teams"]            # every team owes its entry fee
    assert m["settled"] == 0

    r = client.post(f"/api/team/{client.otb}/payment",
                    json={"passcode": "commish", "amount_cents": 8000, "note": "cash"})
    assert r.status_code == 200, r.get_json()
    m = client.post("/api/admin/money", json={"passcode": "commish"}).get_json()
    assert m["collected_cents"] == 8000 and m["settled"] == 1
    assert all(o["team"] != "OT Blitz" for o in m["owed"])  # square, so off the owes list
    (pay,) = [p for p in m["payments"] if p["team"] == "OT Blitz"]
    assert (pay["amount_cents"], pay["note"]) == (8000, "cash") and pay["at"]

    d = client.post(f"/api/admin/payment/{pay['id']}/delete", json={"passcode": "commish"})
    assert d.status_code == 200
    m = client.post("/api/admin/money", json={"passcode": "commish"}).get_json()
    assert m["collected_cents"] == 0 and m["payments"] == []   # back on their balance
    assert m["settled"] == 0


def test_a_unit_is_named_by_its_club_where_the_row_shows_the_slot(client):
    """"PHI C" under a C column said it twice (Scott, 2026-09-24). Lists without
    a slot column keep the type — it's the only thing telling BAL's coach from
    BAL's QB room."""
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conn.execute("INSERT INTO roster_entries(season_id,team_id,asset_kind,asset_ref,unit_type,"
                 "roster_slot,acquired_ff_week,acquired_via,created_at) "
                 "VALUES (?,?,'TEAM_UNIT','ATL','C','C',1,'DRAFT','t')", (sid, client.otb))
    conn.commit()
    conn.close()
    d = client.get(f"/api/team/{client.otb}/detail").get_json()
    (unit,) = [r for r in d["roster"] if r["kind"] == "TEAM_UNIT"]
    assert unit["name"] == "ATL" and unit["slot"] == "C"
    r = client.get("/api/rosters").get_json()
    ot = next(t for t in r["conferences"]["BLUE"] if t["name"] == "OT Blitz")
    assert [p["name"] for p in ot["players"] if p["kind"] == "TEAM_UNIT"] == ["ATL"]
    assert any(p["name"] == "ATL C" for p in r["pool"])      # the search pool keeps it


def test_the_page_knows_when_the_lineup_week_starts(client):
    """So the Tuesday-to-Thursday note can say which day the scoreboard flips —
    usually Thursday, not always (Scott, 2026-09-29)."""
    season = client.get("/api/state").get_json()["season"]
    assert "lineup_first_kickoff" in season and "lineup_week" in season


def test_pins_open_by_conference_and_stay_open_until_each_manager_sets_one(client):
    """At the Blue draft only Blue teams open; a team closes itself once its PIN
    is set, and the commissioner can close or open a single team (2026-09-16)."""
    conn = schema.connect(client.dbpath)
    blue = conn.execute("SELECT t.id FROM teams t JOIN conferences c ON c.id=t.conference_id "
                        "WHERE c.code='BLUE' AND t.name<>'OT Blitz' ORDER BY t.id").fetchall()
    red = conn.execute("SELECT t.id FROM teams t JOIN conferences c ON c.id=t.conference_id "
                       "WHERE c.code='RED' ORDER BY t.id").fetchall()
    conn.close()
    b1, b2, r1 = blue[0]["id"], blue[1]["id"], red[0]["id"]
    claim = lambda tid, pin: client.post(f"/api/team/{tid}/claim-pin", json={"pin": pin}).status_code

    assert claim(b1, "1234") == 400                                   # nothing open yet
    assert client.post("/api/admin/pins/open", json={"passcode": "otblitz", "conf": "BLUE"}).status_code == 403
    r = client.post("/api/admin/pins/open", json={"passcode": "commish", "conf": "BLUE"})
    assert r.status_code == 200 and r.get_json()["opened"] == 10      # OT Blitz already has a PIN
    assert claim(r1, "1234") == 400                                   # Red stays closed
    assert claim(b1, "1234") == 200
    assert claim(b1, "9999") == 400                                   # closed itself once set

    assert client.post(f"/api/admin/team/{b2}/close-pin", json={"passcode": "commish"}).status_code == 200
    assert claim(b2, "2468") == 400
    assert client.post(f"/api/admin/team/{r1}/open-pin", json={"passcode": "commish"}).status_code == 200
    assert claim(r1, "1357") == 200
    assert client.post(f"/api/admin/team/{client.otb}/open-pin",
                       json={"passcode": "commish"}).status_code == 400   # has a PIN: use Reset
    client.post("/api/admin/pins/open", json={"passcode": "commish", "conf": "BLUE"})
    client.post("/api/admin/pins/close", json={"passcode": "commish"})
    assert claim(b2, "2468") == 400


def test_a_pin_reset_lets_only_that_manager_set_a_new_pin_once(client):
    assert client.post(f"/api/admin/team/{client.otb}/reset-pin",
                       json={"passcode": "otblitz"}).status_code == 403   # commissioner only
    assert client.post(f"/api/admin/team/{client.otb}/reset-pin",
                       json={"passcode": "commish"}).status_code == 200
    trade = {"position": "RB", "out": "p_bijan", "in": "p_warren"}
    assert client.post(f"/api/team/{client.otb}/trade",
                       json={"passcode": "otblitz", **trade}).status_code == 403  # old PIN is dead
    conn = schema.connect(client.dbpath)
    other = conn.execute("SELECT id FROM teams WHERE name='Pike'").fetchone()["id"]
    conn.close()
    assert client.post(f"/api/team/{other}/claim-pin", json={"pin": "1111"}).status_code == 400
    assert client.post(f"/api/team/{client.otb}/claim-pin", json={"pin": "2468"}).status_code == 200
    assert client.post(f"/api/team/{client.otb}/claim-pin", json={"pin": "9999"}).status_code == 400
    assert client.post(f"/api/team/{client.otb}/trade",
                       json={"passcode": "2468", **trade}).status_code == 200


def test_payment_is_commissioner_only(client):
    bad = client.post(f"/api/team/{client.otb}/payment",
                      json={"passcode": "otblitz", "amount_cents": 200})
    assert bad.status_code == 403
    ok = client.post(f"/api/team/{client.otb}/payment",
                     json={"passcode": "commish", "amount_cents": 200})
    assert ok.status_code == 200


def test_a_box_score_keeps_nine_slots_with_an_extra_starter_in_the_slot_he_fills(client):
    """No QB started (his bye) and a 3rd RB in: the RB shows in the QB row,
    tagged with his real position and why (2026-09-16)."""
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons").fetchone()["id"]
    rows = [("C", "TEAM_UNIT", "KC"), ("K", "TEAM_UNIT", "BAL"), ("DEF/ST", "TEAM_UNIT", "PIT"),
            ("RB", "PLAYER", "rb1"), ("RB", "PLAYER", "rb2"), ("RB", "PLAYER", "rb3"),
            ("R", "PLAYER", "w1"), ("R", "PLAYER", "w2"), ("R", "PLAYER", "w3")]
    for slot, kind, ref in rows:
        conn.execute("INSERT INTO weekly_lineups(season_id,team_id,ff_week,roster_slot,asset_kind,asset_ref,unit_type) "
                     "VALUES (?,?,3,?,?,?,?)", (sid, client.otb, slot, kind, ref, slot if kind == "TEAM_UNIT" else None))
    conn.commit()
    conn.close()
    box = client.get(f"/api/team/{client.otb}/detail?week=3").get_json()["box"]
    assert [x["slot_shown"] for x in box] == ["C", "K", "DEF/ST", "QB", "RB", "RB", "R", "R", "R"]
    qb_row = box[3]
    assert (qb_row["asset_ref"], qb_row["roster_slot"], qb_row["fills_as"]) == ("rb3", "RB", "RB")
    assert qb_row["flex_short"].startswith("for ") and "(bye)" in qb_row["flex_note"]


def test_rosters_page_lists_every_team_by_conference_with_the_player_pool(client):
    assert client.get("/rosters").status_code == 200
    d = client.get("/api/rosters").get_json()
    blue = {t["name"]: t for t in d["conferences"]["BLUE"]}
    assert len(d["conferences"]["BLUE"]) == 11 and len(d["conferences"]["RED"]) == 11
    # Team # order — the number each manager drew, which sets his schedule
    # (Scott, 2026-09-24). Unnumbered teams fall to the end, by name.
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    ids = [r["id"] for r in conn.execute(
        "SELECT t.id FROM teams t JOIN conferences c ON c.id=t.conference_id "
        "WHERE t.season_id=? AND c.code='BLUE' ORDER BY t.name LIMIT 3", (sid,))]
    for n, tid in zip((3, 1, 2), ids):
        conn.execute("UPDATE teams SET team_number=? WHERE id=?", (n, tid))
    conn.commit()
    conn.close()
    got = client.get("/api/rosters").get_json()["conferences"]["BLUE"]
    assert [t["team_number"] for t in got][:3] == [1, 2, 3]
    assert all(t["team_number"] is None for t in got[3:])
    names = [t["name"] for t in got[3:]]
    assert names == sorted(names, key=str.lower)                            # then by name
    assert [p["ref"] for p in blue["OT Blitz"]["players"]] == ["p_bijan"]
    assert {"p_bijan", "p_warren"} <= {p["ref"] for p in d["pool"]}          # searchable, owned or not
    # a trade shows immediately
    client.post(f"/api/team/{client.otb}/trade",
                json={"passcode": "otblitz", "position": "RB", "out": "p_bijan", "in": "p_warren"})
    d = client.get("/api/rosters").get_json()
    ot = next(t for t in d["conferences"]["BLUE"] if t["name"] == "OT Blitz")
    assert [p["ref"] for p in ot["players"]] == ["p_warren"]


def test_a_player_with_no_nfl_team_can_be_picked_up_and_shown(client):
    """An unsigned free agent added by hand (manage.py add-player) has no team:
    no game, no bye, no lock. Every screen that lists him has to cope with the
    blank (Scott, 2026-10-05, Tyreek Hill)."""
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conn.execute("INSERT INTO nfl_players(season_id,gsis_id,name,position,nfl_team_abbr,status) "
                 "VALUES (?,'p_hill','Tyreek Hill','RB',NULL,'FA')", (sid,))   # RB: the fixture's one slot
    conn.commit()
    conn.close()
    avail = client.get(f"/api/team/{client.otb}/available?position=RB").get_json()["available"]
    (hill,) = [a for a in avail if a["gsis_id"] == "p_hill"]
    assert hill["nfl_team_abbr"] is None
    r = client.post(f"/api/team/{client.otb}/trade",
                    json={"passcode": "otblitz", "position": "RB", "out": "p_bijan", "in": "p_hill"})
    assert r.status_code == 200, r.get_json()
    d = client.get(f"/api/team/{client.otb}/detail").get_json()
    (row,) = [e for e in d["roster"] if e["asset_ref"] == "p_hill"]
    assert row["team"] is None and row["bye"] is False and row["blocked_by"] is None
    assert row["game_at"] is None                                   # nothing to lock him at
    assert client.get("/api/state").status_code == 200              # scoreboard, alerts, lineup flags
    rosters = client.get("/api/rosters").get_json()
    assert "Tyreek Hill" in str(rosters)
    # ...and if a manager starts him anyway: a box score row with no game, and a
    # blank (not "null") team in the commissioner's weekly points
    wk = d["lineup_notice"]["week"] if isinstance(d.get("lineup_notice"), dict) and "week" in d["lineup_notice"]         else client.get("/api/state").get_json()["season"]["lineup_week"]
    conn = schema.connect(client.dbpath)
    conn.execute("INSERT INTO weekly_lineups(season_id,team_id,ff_week,roster_slot,asset_kind,"
                 "asset_ref,unit_type) VALUES (?,?,?,'RB','PLAYER','p_hill',NULL)", (sid, client.otb, wk))
    conn.execute("INSERT INTO asset_week_scores(season_id,ff_week,asset_kind,asset_ref,unit_type,"
                 "points,breakdown_json,computed_at) VALUES (?,?,'PLAYER','p_hill','',0,'[]','t')", (sid, wk))
    conn.commit()
    conn.close()
    d = client.get(f"/api/team/{client.otb}/detail?week={wk}").get_json()
    (box,) = [b for b in d["box"] if b.get("asset_ref") == "p_hill"]
    assert box["state"] == "nogame" and box["kickoff"] is None
    wp = client.post("/api/admin/weekly-points", json={"passcode": "commish", "week": wk})
    assert wp.status_code == 200, wp.get_json()
    (line,) = [r for r in wp.get_json()["rows"] if r["name"] == "Tyreek Hill"]
    assert line["team"] == "" and line["state"] == "nogame"


def test_the_trade_list_greys_out_a_player_on_another_teams_open(client):
    """The move screen shows him with who has him and for which week, and the
    review step's check says the same thing the confirm would (2026-10-18)."""
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conf = conn.execute("SELECT conference_id c FROM teams WHERE id=?", (client.otb,)).fetchone()["c"]
    rival = conn.execute("SELECT id FROM teams WHERE season_id=? AND conference_id=? AND id<>? LIMIT 1",
                         (sid, conf, client.otb)).fetchone()["id"]
    conn.close()
    r = client.post(f"/api/team/{client.otb}/open",          # Bijan's bye is week 7: rent Warren for it
                    json={"passcode": "commish", "position": "RB", "out": "p_bijan", "in": "p_warren", "week": 7})
    assert r.status_code == 200, r.get_json()
    avail = client.get(f"/api/team/{rival}/available?position=RB").get_json()["available"]
    (w,) = [a for a in avail if a["gsis_id"] == "p_warren"]
    assert w["rented"] == {"team": "OT Blitz", "week": 7}
    trade = client.get(f"/api/team/{rival}/claim-check?position=RB&ref=p_warren&mode=trade").get_json()
    assert trade["available"] is False and "OT Blitz has Jaylen Warren on an Open for Week 7" in trade["error"]
    other_week = client.get(f"/api/team/{rival}/claim-check?position=RB&ref=p_warren&mode=open&week=8").get_json()
    assert other_week["available"] is True
    mine = client.get(f"/api/team/{client.otb}/available?position=RB").get_json()["available"]
    assert all(a["rented"] is None for a in mine)              # his own rental isn't "someone else's"



def test_a_weekly_high_score_shows_on_the_card_and_goes_against_the_account(client):
    """Week 5 on: the conference's top score gets a tag on the scoreboard and
    $10 off what the team owes; the commissioner's Money lists it (2026-10-22)."""
    from joyce_ff.league import progress
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    conf = conn.execute("SELECT conference_id c FROM teams WHERE id=?", (client.otb,)).fetchone()["c"]
    rival = conn.execute("SELECT id FROM teams WHERE season_id=? AND conference_id=? AND id<>? LIMIT 1",
                         (sid, conf, client.otb)).fetchone()["id"]
    conn.execute("DELETE FROM matchups WHERE season_id=? AND ff_week=5", (sid,))
    conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                 "VALUES (?,5,'CONFERENCE',?,?)", (sid, client.otb, rival))
    for tid, p in ((client.otb, 40), (rival, 12)):
        conn.execute("INSERT INTO team_week_scores(season_id,team_id,ff_week,computed_points) VALUES (?,?,5,?)",
                     (sid, tid, p))
    progress.mark_finalized(conn, sid, 5)
    conn.commit()
    conn.close()
    d = client.get("/api/state?week=5").get_json()
    (g,) = [g for g in d["scoreboard"] if client.otb in (g["home"]["id"], g["away"]["id"])]
    mine = g["home"] if g["home"]["id"] == client.otb else g["away"]
    assert mine["high"]["cents"] == 1000 and mine["high"]["tie"] is False and g["crossover"] is False
    acct = d["fees"][str(client.otb)]
    assert (acct["high_score_cents"], acct["net_cents"]) == (1000, acct["balance_cents"] - 1000)
    money = client.post("/api/admin/money", json={"passcode": "commish"}).get_json()
    assert money["high_totals"][0] == {"team": "OT Blitz", "cents": 1000}


def test_the_entry_fee_reminder_shows_until_it_is_paid(client, monkeypatch):
    """"$80 due" in the standings and a notice in Set Lineup: entry fee only,
    never the commissioner's own team, from Week 14 on (2026-12-31)."""
    from joyce_ff.league import progress, repo
    week = {"n": 14}
    monkeypatch.setattr(progress, "lineup_week", lambda *a, **k: week["n"])
    conn = schema.connect(client.dbpath)
    sid = conn.execute("SELECT id FROM seasons ORDER BY id DESC LIMIT 1").fetchone()["id"]
    due = lambda: repo.entry_due_cents(conn, client.otb)
    assert due() == 8000
    assert client.get(f"/api/team/{client.otb}/detail").get_json()["fees"]["entry_due_cents"] == 8000
    week["n"] = 13
    assert due() == 0
    week["n"] = 14
    repo.record_payment(conn, sid, client.otb, 5000)
    assert due() == 3000
    repo.record_payment(conn, sid, client.otb, 3000)
    conn.execute("INSERT INTO transactions(season_id,team_id,ff_week,type,position,out_asset_kind,out_asset_ref,"
                 "in_asset_kind,in_asset_ref,fee_cents,created_at) VALUES (?,?,2,'TRADE','RB','PLAYER','a',"
                 "'PLAYER','b',5000,'t')", (sid, client.otb))
    conn.commit()
    assert due() == 0                                       # $50 in move fees is not a reminder
    other = conn.execute("SELECT id FROM teams WHERE season_id=? AND id<>? AND name<>'Mooners' LIMIT 1",
                         (sid, client.otb)).fetchone()["id"]
    assert repo.entry_due_cents(conn, other) == 8000
    dad = conn.execute("SELECT id FROM teams WHERE season_id=? AND name='Mooners'", (sid,)).fetchone()["id"]
    assert repo.entry_due_cents(conn, dad) == 0
    conn.execute("INSERT INTO seasons(year,label,current_ff_week,ff_start_nfl_week) VALUES (2099,'next',1,3)")
    assert repo.entry_due_cents(conn, other) == 0           # last season's books are closed
    conn.rollback()
    conn.close()
