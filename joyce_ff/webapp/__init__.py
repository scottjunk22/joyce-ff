"""
Flask application for stevejoyceff.com.

Thin HTTP layer over the league package: it authenticates a passcode and calls
the rule-enforcing repository. All league rules live in joyce_ff.league, not
here — routes stay dumb on purpose.

    from joyce_ff.webapp import create_app
    app = create_app()            # serves data/league.sqlite
"""

from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

from flask import Flask, g, jsonify, redirect, render_template, request

from ..league import (announcements, auth, display, playoffs, progress, repo, runner, schema,
                      score_checks, scoring, tiebreak, titles)
from ..schedule import postseason
from ..scoring import rules
from ..league import standings as st

# Everything the app serves is mirrored under this prefix against a separate
# database — the practice universe. See create_app().
DARK_PREFIX = "/dark"


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    # DB location: explicit arg > JOYCE_DB_PATH env (a persistent host path) >
    # the default. Secret key from env in production; ephemeral otherwise.
    app.config["DB_PATH"] = str(db_path or os.environ.get("JOYCE_DB_PATH")
                                or schema.DEFAULT_DB_PATH)
    app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(16)
    # The practice ("dark") universe: the same site served under /dark, backed by
    # a SEPARATE database file. Full isolation is the point — a dry run can be
    # drafted, scored and wiped without the real league ever seeing it.
    app.config["DARK_DB_PATH"] = str(Path(app.config["DB_PATH"]).with_name("league_dark.sqlite"))

    # Bring an existing DB up to the current schema (e.g. adds roster slot_order
    # on the live host, which was created before that column existed).
    _mig = schema.connect(app.config["DB_PATH"])
    try:
        schema.migrate(_mig)
    finally:
        _mig.close()

    def _is_dark() -> bool:
        return (request.path or "").startswith(DARK_PREFIX)

    def _ensure_dark_db(path: str) -> None:
        """Create the practice DB on first use: same schema, same passcodes as
        the real site (copied, never re-typed), but no seasons or teams — the
        commissioner's 'Start new season' builds those."""
        fresh = not Path(path).exists()
        conn = schema.connect(path)
        try:
            schema.init_db(conn)
            schema.migrate(conn)
            if fresh:
                for code, name in (("BLUE", "Blue Conference"), ("RED", "Red Conference")):
                    conn.execute("INSERT OR IGNORE INTO conferences(code, name) VALUES (?,?)",
                                 (code, name))
            src = schema.connect(app.config["DB_PATH"])
            try:
                if fresh:
                    for r in src.execute("SELECT name, passcode_hash, created_at FROM admins"):
                        conn.execute("INSERT OR IGNORE INTO admins(name,passcode_hash,created_at) "
                                     "VALUES (?,?,?)", (r["name"], r["passcode_hash"], r["created_at"]))
                    for r in src.execute("SELECT key, value FROM settings WHERE key='otblitz_pc'"):
                        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)",
                                     (r["key"], r["value"]))
                # League history is shared, not invented: a practice run should
                # show the same champions band the real site does. Topped up
                # whenever the practice DB is behind, so a season crowned after
                # the practice DB was created still turns up here.
                have = conn.execute("SELECT COUNT(*) c FROM champions").fetchone()["c"]
                want = src.execute("SELECT COUNT(*) c FROM champions").fetchone()["c"]
                if want and have < want:
                    for r in src.execute("SELECT year,label,team,runner_up,manager,note "
                                         "FROM champions"):
                        conn.execute(
                            "INSERT INTO champions(year,label,team,runner_up,manager,note) "
                            "VALUES (?,?,?,?,?,?) ON CONFLICT(year) DO UPDATE SET "
                            "label=excluded.label, team=excluded.team, "
                            "runner_up=excluded.runner_up, manager=excluded.manager, "
                            "note=excluded.note",
                            (r["year"], r["label"], r["team"], r["runner_up"],
                             r["manager"], r["note"]))
            finally:
                src.close()
            conn.commit()
        finally:
            conn.close()

    def db():
        dark = _is_dark()
        key = "db_dark" if dark else "db"
        if key not in g:
            if dark:
                if not app.config.get("_dark_ready"):
                    _ensure_dark_db(app.config["DARK_DB_PATH"])
                    app.config["_dark_ready"] = True
                setattr(g, key, schema.connect(app.config["DARK_DB_PATH"]))
            else:
                setattr(g, key, schema.connect(app.config["DB_PATH"]))
        return getattr(g, key)

    @app.teardown_appcontext
    def _close(_exc):
        for key in ("db", "db_dark"):
            conn = g.pop(key, None)
            if conn is not None:
                conn.close()

    def season():
        return db().execute(
            "SELECT id, label, current_ff_week FROM seasons ORDER BY year DESC LIMIT 1").fetchone()

    def _need_season():
        """(season, None) or (None, error-response) when the league has no season
        yet — a fresh install, and the practice universe before its first
        'Start new season'. Endpoints that read season data must say so plainly
        rather than blowing up on a missing row."""
        s = season()
        if s is None:
            return None, (jsonify(error="No season yet — create one on the league "
                                        "site (Commissioner → Start new season)."), 400)
        return s, None

    def _season_sel():
        """(selected season row, all season rows newest-first). Selection comes
        from ?season=<id>; defaults to the newest season."""
        rows = list(db().execute(
            "SELECT id, year, label, current_ff_week FROM seasons ORDER BY year DESC"))
        if not rows:
            return None, []          # fresh league: no season created yet
        want = request.values.get("season")
        if want:
            for r in rows:
                if r["id"] == int(want):
                    return r, rows
        return rows[0], rows

    def _passcode():
        body = request.get_json(silent=True) or {}
        return body.get("passcode") or request.form.get("passcode") or ""

    def _team_authed(team_id) -> bool:
        pc = _passcode()
        return auth.check_team_passcode(db(), team_id, pc) or auth.is_commissioner(db(), pc)

    def _week(default):
        body = request.get_json(silent=True) or {}
        return int(body.get("week") or request.values.get("week") or default)

    def _ann_season(conn, sid, wk=None):
        """Whose announcements a page shows: that season's playoff notes on a
        playoff round, the regular ones everywhere else (Scott, 2026-12-31).
        Without a week, the phase the league is in now — what a new post is."""
        wk = progress.lineup_week(conn, sid) if wk is None else wk
        return sid if postseason.is_round(wk) else None

    def _seed_order(conn, sid, stand):
        """Put final standings in the order the playoffs were seeded: the
        commissioner may have settled a dead tie, and a later stat correction
        doesn't reorder a playoff already under way."""
        sd = playoffs.seeds(conn, sid)
        if not sd:
            return
        for cc in ("BLUE", "RED"):
            stand[cc].sort(key=lambda t: sd[t["team_id"]]["seed"])
            for t in stand[cc]:
                t["seed"] = sd[t["team_id"]]["seed"]
                t["playoffs"] = t["seed"] <= playoffs.TEAMS_IN

    # ---- pages ----
    @app.get("/")
    def dashboard():
        return render_template("dashboard.html")

    @app.get("/healthz")
    def health():
        return {"ok": True}

    def _home():
        return (DARK_PREFIX + "/") if _is_dark() else "/"

    @app.get("/scoring")
    def scoring_page():
        """The rulebook, rendered from the engine's own constants."""
        from .scoring_page import build_cards
        return render_template("scoring.html", cards=build_cards(), home=_home())

    @app.get("/rosters")
    def rosters_page():
        """Every team's roster, Blue and Red, with a player search."""
        return render_template("rosters.html", home=_home(), api=DARK_PREFIX if _is_dark() else "")

    @app.get("/api/rosters")
    def rosters_api():
        """All 22 rosters, read from the same tables as the team roster, box
        score and Set Lineup — a trade shows here the moment it's made. Tags are
        for the lineup week: BYE, the OPEN rental under the player it covers,
        NEW for a player traded in that week. Plus the player pool, so a search
        can say a player is available in a conference."""
        conn = db()
        s, err = _need_season()
        if err:
            return err
        sid = s["id"]
        wk = progress.lineup_week(conn, sid)
        stand = st.compute_standings(conn, sid, progress.scoreboard_week(conn, sid))
        if postseason.is_round(wk):
            _seed_order(conn, sid, stand)
        rank = {t["team_id"]: t for cc in ("BLUE", "RED") for t in stand[cc]}
        crowns = titles.for_season(conn, sid)
        byes = {r["abbr"] for r in conn.execute(
            "SELECT abbr FROM nfl_teams WHERE season_id=? AND bye_ff_week=?", (sid, wk))}
        opens = {}
        for t in conn.execute("SELECT team_id, position, out_asset_ref, in_asset_ref, in_asset_kind "
                              "FROM transactions WHERE season_id=? AND ff_week=? AND type='OPEN' "
                              "AND reversed=0 AND replaced_by IS NULL", (sid, wk)):
            in_team = _asset_team(conn, sid, t["in_asset_kind"], t["in_asset_ref"])
            opens.setdefault((t["team_id"], t["position"], t["out_asset_ref"]), []).append({
                "ref": t["in_asset_ref"], "team": display.team(in_team) if in_team else None,
                "name": _dname(conn, sid, t["in_asset_kind"], t["in_asset_ref"])})
        # In the playoffs, a conference shows its drafted rosters once they're
        # posted; until then, the rosters it finished the regular season with.
        drafted, round_teams = set(), set()
        if postseason.is_round(wk):
            for pool_ in playoffs.pools(wk):
                if playoffs.is_posted(conn, sid, wk, pool_):
                    drafted |= {"BLUE", "RED"} if pool_ == "SB" else {pool_}
            round_teams = {t for g_ in playoffs.matchups(conn, sid, wk) for t in g_}
        confs = {"BLUE": [], "RED": []}
        # Team # order, not alphabetical: it's the number each manager drew on
        # draft day and the thing that sets his schedule, so the page that shows
        # it should be arranged by it (Scott, 2026-09-24). A team without a
        # number yet sorts last rather than first.
        for team in conn.execute("SELECT t.id, t.name, t.team_number, c.code FROM teams t "
                                 "JOIN conferences c ON c.id=t.conference_id WHERE t.season_id=? "
                                 "ORDER BY COALESCE(t.team_number, 99), t.name COLLATE NOCASE",
                                 (sid,)):
            if team["code"] in drafted and team["id"] not in round_teams:
                continue
            players = []
            for e in (_round_roster(conn, sid, wk, team["id"]) if team["code"] in drafted
                      else repo.current_roster(conn, team["id"])):
                club = _asset_team(conn, sid, e["asset_kind"], e["asset_ref"])
                players.append({
                    "slot": e["roster_slot"], "ref": e["asset_ref"], "kind": e["asset_kind"],
                    # The row already carries the slot on its left, so the unit is
                    # named by its club alone: "PHI", not "PHI C" (Scott,
                    # 2026-09-24). Lists with no slot column — the Draft Room, the
                    # trade pool, any sentence — keep the type, where it's the only
                    # thing telling BAL's coach from BAL's QB room.
                    "name": _dname(conn, sid, e["asset_kind"], e["asset_ref"]),
                    "team": display.team(club) if (club and e["asset_kind"] == "PLAYER") else None,
                    "bye": club in byes,
                    "new": e["acquired_via"] == "TRADE" and e["acquired_ff_week"] == wk,
                    "kept": bool(e.get("kept")),
                    "opens": opens.get((team["id"], e["roster_slot"], e["asset_ref"]), [])})
            r = rank.get(team["id"], {})
            confs.setdefault(team["code"], []).append({
                "id": team["id"], "name": team["name"], "players": players,
                "team_number": team["team_number"],
                "seed": r.get("seed"), "wins": r.get("wins", 0), "losses": r.get("losses", 0),
                "playoffs": bool(r.get("playoffs")), "titles": crowns.get(team["id"])})
        pool = [{"ref": p["gsis_id"], "name": p["name"], "slot": "RB" if p["position"] == "RB" else "R",
                 "team": display.team(p["nfl_team_abbr"]) if p["nfl_team_abbr"] else None}
                for p in conn.execute("SELECT gsis_id, name, position, nfl_team_abbr FROM nfl_players "
                                      "WHERE season_id=? AND position IN ('RB','WR','TE')", (sid,))]
        pool += [{"ref": u["abbr"], "slot": slot, "name": display.unit(u["abbr"], slot), "team": None}
                 for u in conn.execute("SELECT abbr FROM nfl_teams WHERE season_id=?", (sid,))
                 for slot in ("C", "K", "DEF/ST", "QB")]
        if drafted:
            still = playoffs.nfl_teams_in(conn, sid, wk)
            if still:                        # only players who can still play count as available
                shown = {display.team(t) for t in still[0] | still[1]}
                pool = [p for p in pool if (display.team(p["ref"]) if p["slot"] in repo.UNIT_POS
                                            else p["team"]) in shown]
        return jsonify(week=wk, week_name=postseason.week_name(wk), playoffs=postseason.is_round(wk),
                       drafted=sorted(drafted), conferences=confs, pool=pool)

    @app.get("/history")
    def history_page():
        rows = list(db().execute(
            "SELECT year, label, team, runner_up FROM champions ORDER BY year DESC"))
        if not rows:
            return render_template("history.html", home=_home(), reign="", tally="",
                                   table='<div class="empty">No champions recorded yet.</div>')

        # Count repeat winners. Team names drift over 36 years ("Shuffling Crew"
        # vs "ShufflingCrew"), so count on a squashed form while always
        # DISPLAYING exactly what the commissioner recorded.
        def key(n):
            return "".join(ch for ch in n.lower() if ch.isalnum())

        titles = {}
        for r in rows:
            titles[key(r["team"])] = titles.get(key(r["team"]), 0) + 1

        top = rows[0]
        reign = (f'<div class="reign"><div class="yr">{top["label"]} Champion</div>'
                 f'<div class="tm">{top["team"]}</div>'
                 + (f'<div class="mg">def. {top["runner_up"]}</div>' if top["runner_up"] else "")
                 + "</div>")

        # Gold for whoever leads on titles, blue for the other repeat winners, so
        # the outright leader isn't visually tied with the two-timers.
        best = max(titles.values())
        body = ""
        for r in rows:
            n = titles[key(r["team"])]
            tier = "gold" if n == best and n > 1 else ("silver" if n > 1 else "")
            badge = f' <span class="mult {tier}">&times;{n}</span>' if n > 1 else ""
            body += (f'<tr><td class="yr">{r["label"]}</td>'
                     f'<td class="tm {("multi " + tier) if n > 1 else ""}">{r["team"]}{badge}</td>'
                     f'<td class="mg">{r["runner_up"] or ""}</td></tr>')
        table = ("<table><thead><tr><th>Season</th><th>Champion</th><th>Runner-up</th></tr>"
                 f"</thead><tbody>{body}</tbody></table>")

        repeats = sum(1 for v in titles.values() if v > 1)
        seen, leaders = set(), []
        for r in rows:
            if titles[key(r["team"])] == best and key(r["team"]) not in seen:
                seen.add(key(r["team"]))
                leaders.append(r["team"])
        tally = (f'<div class="tally">Most titles: <b>{", ".join(leaders)}</b> ({best}) '
                 f'&middot; {repeats} teams have won more than once in {len(rows)} seasons.'
                 f'</div>') if best > 1 else ""
        return render_template("history.html", home=_home(), reign=reign,
                               tally=tally, table=table)

    # ---- private OT-Blitz platform (Scott's eyes only) ----
    board_json = os.environ.get("JOYCE_BOARD_PATH") or str(
        Path(__file__).resolve().parents[2] / "data" / "boards.json")

    @app.get("/otblitz")
    def otblitz():
        return render_template("otblitz.html")

    @app.get("/api/otblitz/board")
    def otblitz_board():
        # gated by the private platform passcode — never the team/commish one
        if not auth.check_platform_passcode(db(), request.values.get("pc", "")):
            return jsonify(error="locked"), 403
        try:
            return jsonify(json.loads(Path(board_json).read_text(encoding="utf-8")))
        except FileNotFoundError:
            return jsonify(error="board not built yet — run: python manage.py board-cache"), 404

    def _platform(pc):
        return auth.check_platform_passcode(db(), pc)

    @app.get("/api/otblitz/draft")
    def otblitz_draft():
        if not _platform(request.values.get("pc", "")):
            return jsonify(error="locked"), 403
        s, err = _need_season()
        if err:
            return err
        conn = db()
        sid = s["id"]
        code = (request.args.get("conf") or "BLUE").upper()
        conf = conn.execute("SELECT id FROM conferences WHERE code=?", (code,)).fetchone()
        if not conf:
            return jsonify(error="unknown conference"), 400
        team_rows = conn.execute(
            "SELECT id, name, draft_slot FROM teams WHERE season_id=? AND conference_id=? "
            "ORDER BY COALESCE(draft_slot, 99), name", (sid, conf["id"])).fetchall()
        teams, drafted_players, drafted_units = [], [], []
        for t in team_rows:
            roster = {sl: [] for sl in ("C", "K", "DEF/ST", "QB", "RB", "R")}
            for e in conn.execute(
                "SELECT id, asset_kind, asset_ref, unit_type, roster_slot FROM roster_entries "
                "WHERE team_id=? AND acquired_via='DRAFT' AND released_ff_week IS NULL ORDER BY id",
                    (t["id"],)):
                roster[e["roster_slot"]].append({
                    "id": e["id"], "ref": e["asset_ref"], "kind": e["asset_kind"],
                    "name": _dname(conn, sid, e["asset_kind"], e["asset_ref"], e["unit_type"])})
                if e["asset_kind"] == "PLAYER":
                    drafted_players.append(e["asset_ref"])
                else:
                    drafted_units.append(f"{e['asset_ref']}|{e['roster_slot']}")
            teams.append({"id": t["id"], "name": t["name"],
                          "draft_slot": t["draft_slot"], "roster": roster})
        from ..draft import order as do
        seq = do.build_sequence()
        # The clock is a persisted cursor, decoupled from roster edits. Lazily
        # initialize it from the picks already made (continuity for a draft that
        # began under the old count-based model).
        pick = repo.get_draft_cursor(conn, sid, conf["id"])
        if pick is None:
            pick = len(drafted_players) + len(drafted_units) + 1
            repo.set_draft_cursor(conn, sid, conf["id"], pick)
        slot_by = {t["draft_slot"]: t["id"] for t in team_rows if t["draft_slot"]}
        on_clock = slot_by.get(seq[pick - 1]["slot"]) if 1 <= pick <= len(seq) else None
        otb = next((t for t in team_rows if t["name"] == "OT Blitz"), None)
        otb_next = None
        if otb and otb["draft_slot"]:
            otb_next = next((o for o in range(pick, len(seq) + 1)
                             if seq[o - 1]["slot"] == otb["draft_slot"]), None)
        return jsonify(conf=code, teams=teams, drafted_players=drafted_players,
                       drafted_units=drafted_units, pick=pick, round=(pick - 1) // do.SLOTS + 1,
                       total_picks=len(seq), on_clock_team=on_clock,
                       otb_team=(otb["id"] if otb else None), otb_next=otb_next)

    def _conf_id(code):
        r = db().execute("SELECT id FROM conferences WHERE code=?", ((code or "BLUE").upper(),)).fetchone()
        return r["id"] if r else None

    @app.post("/api/otblitz/draft/pick")
    def otblitz_pick():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        b = request.get_json(force=True)
        s, err = _need_season()
        if err:
            return err
        conn, sid, team_id = db(), s["id"], int(b["team_id"])
        conf_id = repo._team_conf(conn, team_id)
        # Capture the clock BEFORE inserting so advance = old clock + 1.
        prev = repo.get_draft_cursor(conn, sid, conf_id)
        if prev is None:
            prev = repo.draft_pick_count(conn, sid, conf_id) + 1
        try:
            repo.draft_player(conn, sid, team_id, b["kind"], b["ref"], b["slot"])
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        if b.get("advance"):
            repo.set_draft_cursor(conn, sid, conf_id, prev + 1)
        elif repo.get_draft_cursor(conn, sid, conf_id) is None:
            repo.set_draft_cursor(conn, sid, conf_id, prev)  # persist lazy init
        return jsonify(ok=True)

    @app.post("/api/otblitz/draft/undo")
    def otblitz_undo():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        s, err = _need_season()
        if err:
            return err
        ref = repo.undo_last_draft(db(), s["id"], _conf_id(request.get_json(force=True).get("conf")))
        return jsonify(ok=True, undone=ref)

    @app.post("/api/otblitz/draft/remove")
    def otblitz_remove_pick():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        b = request.get_json(force=True)
        s, err = _need_season()
        if err:
            return err
        ref = repo.remove_draft_entry(db(), s["id"], _conf_id(b.get("conf")), int(b["entry_id"]))
        return jsonify(ok=True, removed=ref)

    @app.get("/api/otblitz/chat")
    def otblitz_chat_read():
        if not _platform(request.values.get("pc", "")):
            return jsonify(error="locked"), 403
        since = int(request.values.get("since") or 0)
        rows = db().execute(
            "SELECT id, author, body, created_at FROM chat_messages WHERE id>? "
            "ORDER BY id DESC LIMIT 200", (since,)).fetchall()
        msgs = [dict(r) for r in reversed(rows)]
        return jsonify(messages=msgs, last_id=(msgs[-1]["id"] if msgs else since))

    @app.post("/api/otblitz/chat")
    def otblitz_chat_send():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        b = request.get_json(force=True)
        author = (b.get("author") or "").strip()[:24]
        body = (b.get("body") or "").strip()[:2000]
        if not author or not body:
            return jsonify(error="author and body required"), 400
        cur = db().execute(
            "INSERT INTO chat_messages(author, body, created_at) VALUES (?,?,?)",
            (author, body, repo._now()))
        db().commit()
        return jsonify(ok=True, id=cur.lastrowid)

    @app.post("/api/otblitz/draft/slots")
    def otblitz_slots():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        b = request.get_json(force=True)
        s, err = _need_season()
        if err:
            return err
        conn, sid, conf_id = db(), s["id"], _conf_id(b.get("conf"))
        if conf_id is None:
            return jsonify(error="unknown conference"), 400
        try:
            n = repo.set_draft_slots(conn, sid, conf_id, b.get("slots") or {})
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        # Slots define the pick sequence, so a changed draw invalidates the clock.
        repo.set_draft_cursor(conn, sid, conf_id, repo.draft_pick_count(conn, sid, conf_id) + 1)
        return jsonify(ok=True, assigned=n)

    @app.post("/api/otblitz/draft/clock")
    def otblitz_clock():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        b = request.get_json(force=True)
        s, err = _need_season()
        if err:
            return err
        pick = repo.set_draft_cursor(db(), s["id"], _conf_id(b.get("conf")), int(b["pick"]))
        return jsonify(ok=True, pick=pick)

    @app.post("/api/otblitz/draft/reset")
    def otblitz_reset():
        if not _platform(_passcode()):
            return jsonify(error="locked"), 403
        s, err = _need_season()
        if err:
            return err
        n = repo.reset_draft(db(), s["id"], _conf_id(request.get_json(force=True).get("conf")))
        return jsonify(ok=True, cleared=n)

    def _dname(conn, sid, kind, ref, unit=None):
        if kind == "PLAYER":
            r = conn.execute("SELECT name FROM nfl_players WHERE season_id=? AND gsis_id=?",
                             (sid, ref)).fetchone()
            return r["name"] if r else ref
        return display.unit(ref, unit)

    def _round_roster(conn, sid, wk, team_id):
        """A team's nine for a playoff round, in the shape of repo.current_roster
        so the same code can show either. kept = held over at the draft; a
        player brought in by a move that round reads like a traded-in one."""
        kept = playoffs.kept(conn, sid, wk, team_id)
        moved = {(r["position"], r["in_asset_ref"]) for r in conn.execute(
            "SELECT position, in_asset_ref FROM transactions WHERE season_id=? AND team_id=? "
            "AND ff_week=? AND reversed=0", (sid, team_id, wk))}
        out = []
        for r in conn.execute(
                "SELECT roster_slot, asset_kind, asset_ref, unit_type FROM weekly_lineups "
                "WHERE season_id=? AND team_id=? AND ff_week=? "
                "ORDER BY CASE roster_slot WHEN 'C' THEN 0 WHEN 'K' THEN 1 WHEN 'DEF/ST' THEN 2 "
                "WHEN 'QB' THEN 3 WHEN 'RB' THEN 4 ELSE 5 END, id", (sid, team_id, wk)):
            key = (r["roster_slot"], r["asset_ref"])
            out.append({**dict(r), "kept": key in kept and key not in moved, "acquired_ff_week": wk,
                        "acquired_via": "TRADE" if key in moved else "DRAFT"})
        return out

    BOX_SLOTS = ("C", "K", "DEF/ST", "QB", "RB", "RB", "R", "R", "R")

    def _box_in_slots(box, unit_names):
        """A box score in the same nine slots for every team, so rows line up
        across a matchup (commissioner, 2026-09-16). A starter beyond the usual
        2 RB + 3 R fills the slot he's covering: a 3rd RB in a receiver's row
        (the bye-week flex), or an RB/receiver in a QB's or K's row when that
        unit is on bye. Each carries its real position and a note saying why.
        Display only: roster_slot keeps what was saved. A slot nobody fills
        shows as an empty row."""
        by = {}
        for x in box:
            by.setdefault(x["roster_slot"], []).append(x)
        need = {s: BOX_SLOTS.count(s) for s in set(BOX_SLOTS)}
        placed, overflow = {s: by.get(s, [])[:need[s]] for s in need}, []
        for s in need:
            overflow += by.get(s, [])[need[s]:]
        for s, rows in by.items():
            if s not in need:
                overflow += rows
        out, used = [], {s: 0 for s in need}
        for s in BOX_SLOTS:
            rows = placed[s]
            if used[s] < len(rows):
                x = rows[used[s]]
                used[s] += 1
            elif overflow:
                x = overflow.pop(0)
                pos = "RB" if x["roster_slot"] == "RB" else "R"
                x["fills_as"] = pos
                if s in repo.UNIT_FLEX:
                    unit = unit_names.get(s, s)
                    x["flex_short"], x["flex_note"] = f"for {unit}", f"Started in place of {unit} (bye)"
                else:
                    x["flex_short"] = "bye flex"
                    x["flex_note"] = ("Bye-week flex: 2+ receivers on bye" if s == "R"
                                      else "Bye-week flex: 2+ RBs on bye")
            else:
                x = {"roster_slot": s, "asset_kind": None, "asset_ref": "", "unit_type": None,
                     "is_rental": 0, "points": 0, "breakdown": [], "display": "no starter",
                     "state": None, "kickoff": None, "empty": True}
            x["slot_shown"] = s
            out.append(x)
        return out + overflow                    # anything left over still shows

    def _short_name(full, kind, ref):
        """The short label for who an Open covers, as a box score row has room
        for: a player's last name ("Kelce", "Harrison Jr." -> "Harrison"), a
        team unit's club ("KC")."""
        if kind == "TEAM_UNIT":
            return display.team(ref)
        parts = [p for p in str(full or "").split() if p.rstrip(".").upper() not in ("JR", "SR", "II", "III", "IV", "V")]
        return parts[-1] if parts else str(full or ref)

    def _asset_team(conn, sid, kind, ref):
        if kind == "TEAM_UNIT":
            return ref
        r = conn.execute("SELECT nfl_team_abbr FROM nfl_players WHERE season_id=? AND gsis_id=?",
                         (sid, ref)).fetchone()
        return r["nfl_team_abbr"] if r else None

    def _tx_parts(conn, sid, pos, ok, oref, ik, iref):
        """Structured transaction line: position + each side's name and (for
        individual players) NFL team, so the UI can render position/team tags."""
        def side(kind, ref):
            d = {"name": _dname(conn, sid, kind, ref), "kind": kind}
            if kind == "PLAYER":
                d["team"] = display.team(_asset_team(conn, sid, kind, ref))
            return d
        return {"pos": pos, "out": side(ok, oref), "in": side(ik, iref)}

    def _tx_fee_info(tx_id, team_id):
        """What a just-made transaction actually cost + free trades left, so the
        UI can say 'free (2 left)' vs '$2 fee' instead of always '$2'."""
        fee = db().execute("SELECT fee_cents FROM transactions WHERE id=?",
                            (tx_id,)).fetchone()["fee_cents"]
        return {"fee_cents": fee, "free_left": repo.fee_balance_cents(db(), team_id)["free_left"]}

    def _account(conn, sid, team_id, highs=None):
        """A team's money: fees owed/paid, less what it has won — the elimination
        pool's Week-15 payout and the weekly high scores ($10 a conference,
        Weeks 5-15, commissioner 2026-10-22) — netted. `highs` is
        st.weekly_high_scores, passed in when many accounts are built at once."""
        a = repo.fee_balance_cents(conn, team_id)
        a["entry_due_cents"] = repo.entry_due_cents(conn, team_id)
        highs = st.weekly_high_scores(conn, sid) if highs is None else highs
        a["pool_cents"] = st.team_winnings_cents(conn, sid, team_id)
        a["high_scores"] = st.team_high_scores(highs, team_id)
        a["high_score_cents"] = sum(h["cents"] for h in a["high_scores"])
        a["winnings_cents"] = a["pool_cents"] + a["high_score_cents"]
        a["net_cents"] = a["balance_cents"] - a["winnings_cents"]
        return a

    def _latest_champion():
        """Most recent crowned champion, for the band under the header."""
        r = db().execute("SELECT year, label, team, manager, note FROM champions "
                         "ORDER BY year DESC LIMIT 1").fetchone()
        return dict(r) if r else None

    # ---- read API ----
    @app.get("/api/state")
    def state():
        conn = db()
        s, all_seasons = _season_sel()
        if s is None:
            # No season yet — a fresh league (and the practice universe before
            # its first "Start new season"). Return an empty-but-valid payload
            # so the page renders its setup state instead of erroring.
            return jsonify(season=None, standings={"BLUE": [], "RED": []}, scoreboard=[],
                           fees={}, pool={"alive": [], "eliminated": []},
                           transactions={"BLUE": [], "RED": []}, lineups=None,
                           byes=[], payout=None, titles={}, stat_checks=[],
                           announcements=announcements.active(conn),
                           champion=_latest_champion())
        sid = s["id"]
        # The site opens on the SCOREBOARD week; managers act on the LINEUP week
        # (see progress.py for when each moves).
        board_wk, lineup_wk = progress.scoreboard_week(conn, sid), progress.lineup_week(conn, sid)
        wk = int(request.args.get("week") or board_wk)
        in_playoffs = postseason.is_round(wk)         # the page being looked at
        stand = st.compute_standings(conn, sid, wk)
        if wk >= postseason.LAST_REGULAR_WEEK:
            _seed_order(conn, sid, stand)
        sd = playoffs.seeds(conn, sid) if in_playoffs else {}
        # compute_standings returns records only; merge in per-team metadata the
        # UI needs (alive dimming, commissioner # / slot fields).
        meta = {r["id"]: r for r in conn.execute(
            "SELECT id, alive, eliminated_ff_week, team_number, draft_slot, "
            "(passcode_hash IS NOT NULL) has_pin FROM teams WHERE season_id=?", (sid,))}
        pin_open = auth.pin_opens(conn, sid)
        for cc in ("BLUE", "RED"):
            for t in stand[cc]:
                m = meta.get(t["team_id"])
                if m:
                    t["alive"] = bool(m["alive"])
                    t["eliminated_ff_week"] = m["eliminated_ff_week"]
                    t["team_number"] = m["team_number"]
                    t["draft_slot"] = m["draft_slot"]
                    t["has_pin"] = bool(m["has_pin"])
                    t["pin_open"] = pin_open.get(t["team_id"])      # None / 'open' / 'reset'
                    t["conf"] = cc
        scores, adjusted = {}, set()
        for r in conn.execute("SELECT team_id, computed_points, adjusted FROM team_week_scores "
                              "WHERE season_id=? AND ff_week=?", (sid, wk)):
            scores[r["team_id"]] = r["computed_points"]
            if r["adjusted"]:
                adjusted.add(r["team_id"])
        # Where each team stands this week, from the DB alone: starters still to
        # play, done (every starter's game locked — the card says Final and the
        # result counts), and whether the lineup was carried forward because the
        # manager didn't set one.
        stat = progress.statuses(conn, sid, wk)
        lineup_flags = progress.lineup_flags(conn, sid, wk) if wk == lineup_wk else {}
        carried = {r["team_id"]: (r["cf"], r["cn"]) for r in conn.execute(
            "SELECT team_id, MAX(carried_from) cf, MAX(carry_note) cn FROM weekly_lineups "
            "WHERE season_id=? AND ff_week=? GROUP BY team_id", (sid, wk))}

        def side(tid, name):
            s_ = stat.get(tid, {})
            cf, cn = carried.get(tid, (None, None))
            # While a week is being played, a card shows FINAL points only — the
            # starters whose games are locked. A partial number from a mid-game
            # stats update is never shown, so no total a manager sees goes on to
            # change. Settled weeks and commissioner overrides show as stored.
            pts = scores.get(tid)
            if s_ and not s_["settled"] and not s_["adjusted"]:
                # Nothing of theirs played yet: a 0 would only announce that
                # this team has set a lineup — which the site keeps quiet until
                # Sunday noon — and look like a real score. Dash, like the rest
                # (Scott, 2026-09-20).
                pts = s_["floor"] if s_.get("locked") else None
            return {"id": tid, "name": name, "points": pts,
                    "to_play": s_.get("to_play", 0), "done": bool(s_.get("done")),
                    "lineup_set": bool(s_.get("has_lineup")),
                    "carried_from": cf, "carry_note": cn,
                    "lineup_flag": lineup_flags.get(tid),
                    "seed": (sd.get(tid) or {}).get("seed"), "conf": (sd.get(tid) or {}).get("conf"),
                    "adjusted": tid in adjusted}
        # The week's high score in each conference, once the week is final:
        # {team_id: {"conf", "cents", "tie"}} for the card's tag (2026-10-22).
        highs = st.weekly_high_scores(conn, sid)
        high_tag = {}
        for h in highs:
            if h["week"] == wk:
                for conf in ("BLUE", "RED"):
                    ws = (h.get(conf) or {}).get("winners", [])
                    for w_ in ws:
                        high_tag[w_["team_id"]] = {"conf": conf, "cents": w_["cents"], "tie": len(ws) > 1}
        board = []
        # In Weeks 5-15 an INTERLEAGUE game is the crossover — the two conference
        # byes playing each other — and goes last, after the conference games.
        crossover_weeks = st.HIGH_SCORE_WEEKS
        for m in conn.execute(
            "SELECT m.kind, m.home_team_id h, m.away_team_id a, th.name hn, ta.name an "
            "FROM matchups m JOIN teams th ON th.id=m.home_team_id "
            "JOIN teams ta ON ta.id=m.away_team_id "
            "LEFT JOIN playoff_seeds ps ON ps.season_id=m.season_id AND ps.team_id=m.home_team_id "
            "WHERE m.season_id=? AND m.ff_week=? "
            "ORDER BY (m.kind='INTERLEAGUE' AND m.ff_week BETWEEN ? AND ?), "
            # a playoff round: Blue's games then Red's, top seed first
            "CASE WHEN m.kind='PLAYOFF' THEN ps.conf END, CASE WHEN m.kind='PLAYOFF' THEN ps.seed END, m.id",
                (sid, wk, crossover_weeks.start, crossover_weeks.stop - 1)):
            home, away = side(m["h"], m["hn"]), side(m["a"], m["an"])
            home["high"], away["high"] = high_tag.get(m["h"]), high_tag.get(m["a"])
            tb = None
            if home["done"] and away["done"] and home["points"] is not None \
                    and home["points"] == away["points"]:
                tb = tiebreak.decide(conn, sid, wk, m["h"], m["a"])
            board.append({"kind": m["kind"], "home": home, "away": away, "tiebreak": tb,
                          "crossover": m["kind"] == "INTERLEAGUE" and wk in crossover_weeks,
                          # the draft decides who's playing: nothing to open before it's posted
                          "rosters_in": home["lineup_set"] and away["lineup_set"]})

        # Tied games only the commissioner can settle, across the season.
        live_wks = progress.live_weeks(conn, sid)
        week_done = {}
        ties_to_decide = []
        for r in conn.execute(
                "SELECT m.ff_week w, m.home_team_id h, m.away_team_id a, th.name hn, ta.name an "
                "FROM matchups m "
                "JOIN team_week_scores hs ON hs.season_id=m.season_id AND hs.team_id=m.home_team_id "
                "AND hs.ff_week=m.ff_week "
                "JOIN team_week_scores aw ON aw.season_id=m.season_id AND aw.team_id=m.away_team_id "
                "AND aw.ff_week=m.ff_week "
                "JOIN teams th ON th.id=m.home_team_id JOIN teams ta ON ta.id=m.away_team_id "
                "WHERE m.season_id=? AND hs.computed_points IS NOT NULL "
                "AND hs.computed_points=aw.computed_points ORDER BY m.ff_week", (sid,)).fetchall():
            if r["w"] in live_wks:
                if r["w"] not in week_done:
                    week_done[r["w"]] = progress.statuses(conn, sid, r["w"])
                st_w = week_done[r["w"]]
                if not (st_w.get(r["h"], {}).get("done") and st_w.get(r["a"], {}).get("done")):
                    continue
            d = tiebreak.decide(conn, sid, r["w"], r["h"], r["a"])
            if d["needs_commissioner"]:
                ties_to_decide.append({"week": r["w"], "home_id": r["h"], "home": r["hn"],
                                       "away_id": r["a"], "away": r["an"], "why": d["text"]})

        # Per conference, not 20 across both — a busy Blue week used to push every
        # Red move off the list (Scott, 2026-09-18).
        tx = {"BLUE": [], "RED": []}
        for r in conn.execute(
            "SELECT id, w, team, conf, type, pos, at, ok, oref, ik, iref FROM ("
            "SELECT tr.id id, tr.ff_week w, t.name team, c.code conf, tr.type, tr.position pos, "
            "tr.created_at at, "
            "tr.out_asset_kind ok, tr.out_asset_ref oref, tr.in_asset_kind ik, tr.in_asset_ref iref, "
            "ROW_NUMBER() OVER (PARTITION BY c.code ORDER BY tr.ff_week DESC, tr.id DESC) rn "
            "FROM transactions tr JOIN teams t ON t.id=tr.team_id "
            "JOIN conferences c ON c.id=t.conference_id WHERE tr.season_id=? AND tr.reversed=0 "
            # the playoffs start a fresh list; the regular season keeps its own
            "AND (tr.ff_week>=?)=?) "
            "WHERE rn<=25 ORDER BY w DESC, id DESC", (sid, postseason.FIRST_ROUND, int(in_playoffs))):
            tx[r["conf"]].append({"id": r["id"], "week": r["w"], "team": r["team"], "type": r["type"],
                "at": r["at"],
                **_tx_parts(conn, sid, r["pos"], r["ok"], r["oref"], r["ik"], r["iref"])})

        fees = {t["team_id"]: _account(conn, sid, t["team_id"], highs)
                for conf in ("BLUE", "RED") for t in stand[conf]}
        pool = {"alive": [], "eliminated": []}
        for r in conn.execute("SELECT name, eliminated_ff_week e FROM teams WHERE season_id=? ORDER BY e, name", (sid,)):
            if r["e"] is not None and r["e"] <= wk:
                pool["eliminated"].append({"name": r["name"], "eliminated_ff_week": r["e"]})
            else:
                pool["alive"].append({"name": r["name"]})
        byes = sorted(display.team(t) for t in progress.bye_teams(conn, sid, wk))
        # Weeks with results, plus the upcoming week once its lineups open —
        # most recent first.
        weeks = sorted({r["w"] for r in conn.execute(
            "SELECT DISTINCT ff_week w FROM team_week_scores WHERE season_id=?", (sid,))}
            | {wk, lineup_wk}, reverse=True)
        last = conn.execute("SELECT MAX(computed_at) c FROM team_week_scores WHERE season_id=?", (sid,)).fetchone()["c"]

        # Lineup-submission status for the CURRENT week (independent of the
        # viewed week) — drives the straggler flags + commissioner summary.
        cur = lineup_wk
        # Every team, eliminated or not: `alive` is the ELIMINATION POOL, a side
        # pot. A team knocked out of it still plays its schedule and still sets
        # a lineup — skipping it showed "3 of 21" after Week 1 (Scott, 2026-09-30).
        # A lineup carried forward doesn't count as "in": the manager didn't
        # submit it, and the commissioner still wants to see who that was.
        cur_counts = {r["team_id"]: r["c"] for r in conn.execute(
            "SELECT team_id, COUNT(*) c FROM weekly_lineups WHERE season_id=? AND ff_week=? "
            "AND carried_from IS NULL GROUP BY team_id", (sid, cur))}
        cur_carried = {r["team_id"]: (bool(r["cf"]), r["cn"]) for r in conn.execute(
            "SELECT team_id, MAX(carried_from) cf, MAX(carry_note) cn FROM weekly_lineups "
            "WHERE season_id=? AND ff_week=? GROUP BY team_id", (sid, cur))}
        lin_in, lin_notin = 0, []
        for cc in ("BLUE", "RED"):
            for t in stand[cc]:
                if cur_counts.get(t["team_id"], 0) >= 9:
                    lin_in += 1
                else:
                    carried, note = cur_carried.get(t["team_id"], (False, None))
                    lin_notin.append({"id": t["team_id"], "name": t["name"],
                                      "carried": carried, "note": note})
        lineups = {"week": cur, "in": lin_in, "total": lin_in + len(lin_notin),
                   "not_in": lin_notin}
        if postseason.is_round(cur):
            lineups = None                   # rosters come from the draft; nobody submits one

        return jsonify(season={"id": sid, "year": s["year"], "label": s["label"], "week": wk,
                               "current": board_wk, "lineup_week": lineup_wk,
                               # the day the scoreboard will flip to the lineup
                               # week — nearly always Thursday, but a Christmas
                               # week can start on another day
                               "lineup_first_kickoff": (lambda k: k.isoformat() if k else None)(
                                   progress.kickoffs(conn, sid, lineup_wk)[0]),
                               "to_play_visible": progress.counts_visible(conn, sid, wk),
                               "weeks": weeks, "last_updated": last,
                               "ordinal": rules.season_ordinal(s["year"]),
                               "setup_locked": repo.is_setup_locked(conn, sid),
                               "seasons": [{"id": r["id"], "year": r["year"], "label": r["label"]}
                                           for r in all_seasons]},
                       standings=stand, scoreboard=board, fees=fees, pool=pool,
                       transactions=tx, lineups=lineups, byes=byes,
                       announcements=announcements.active(conn, _ann_season(conn, sid, wk)),
                       playoffs=playoffs.summary(conn, sid, lineup_wk),
                       playoff_problems=playoffs.problems(conn, sid),
                       champion=_latest_champion(),
                       titles=titles.for_season(conn, sid),
                       scoring_note=runner.scoring_note(conn, sid),
                       ties_to_decide=ties_to_decide,
                       early_lineups=progress.early_lineup_alerts(conn, sid, lineup_wk),
                       stat_checks=[{"id": r["id"], "w": r["w"], "locked_points": r["locked_points"],
                                     "other_points": r["other_points"], "source": r["source"],
                                     "name": r["pname"] or display.unit(r["asset_ref"], r["unit_type"])}
                                    for r in conn.execute(
                           "SELECT s.id, s.ff_week w, s.locked_points, s.other_points, s.source, "
                           "s.asset_ref, s.unit_type, p.name pname "
                           "FROM stat_checks s LEFT JOIN nfl_players p ON p.season_id=s.season_id "
                           "AND p.gsis_id=s.asset_ref WHERE s.season_id=? AND s.resolution IS NULL "
                           "ORDER BY s.ff_week DESC, s.asset_ref", (sid,))],
                       payout=st.final_payout(conn, sid))

    @app.get("/api/team/<int:team_id>/detail")
    def team_detail(team_id):
        conn = db()
        s, _ = _season_sel()
        sid = s["id"]
        wk = int(request.args.get("week") or progress.scoreboard_week(conn, sid))
        row = conn.execute("SELECT name, manager_names FROM teams WHERE id=?", (team_id,)).fetchone()
        byes = progress.bye_teams(conn, sid, wk)
        in_playoffs = postseason.is_round(wk)
        # A playoff roster is the round's nine, from the draft. A team that isn't
        # in the round (or whose draft isn't posted) still has the roster it
        # finished the regular season with.
        held = _round_roster(conn, sid, wk, team_id) if in_playoffs else []
        final_roster = in_playoffs and not held
        if final_roster:
            byes = set()                     # the regular season's roster, not this round's: no BYE tags
        # Each player's game this week — its day and time, or BYE — so Set Lineup
        # can show who plays Thursday before any lineup (or box score) exists.
        games = progress.team_game_states(conn, sid, wk)
        # Weeks an Open can be bought for right now, and each club's bye week, so
        # the move screen can tag BYE Wk N for this week (and next, from Monday).
        open_wks = progress.open_weeks(conn, sid)
        bye_of = {r["abbr"]: r["bye_ff_week"] for r in conn.execute(
            "SELECT abbr, bye_ff_week FROM nfl_teams WHERE season_id=?", (sid,))}
        roster, on_roster = [], set()
        for e in held or repo.current_roster(conn, team_id):
            team = _asset_team(conn, sid, e["asset_kind"], e["asset_ref"])
            g = games.get(team) or {}
            on_roster.add((e["roster_slot"], e["asset_ref"]))
            roster.append({"slot": e["roster_slot"],
                           "name": _dname(conn, sid, e["asset_kind"], e["asset_ref"]),
                           "asset_ref": e["asset_ref"], "kind": e["asset_kind"],
                           "team": display.team(team), "bye": team in byes,
                           "bye_week": bye_of.get(team) if bye_of.get(team) in open_wks else None,
                           # traded in during the week being shown: a green NEW tag
                           "new": e["acquired_via"] == "TRADE" and e["acquired_ff_week"] == wk,
                           "kept": bool(e.get("kept")),
                           "game_state": g.get("state"), "game_at": g.get("game_at")})
        # Starters traded away after their game kicked off stay in the week's
        # lineup and keep their points — shown with a grey TRADED tag, just above
        # the player who replaced them.
        STARTED = ("playing", "over", "final")
        replaced_by, blocked_by = {}, {}
        for t in conn.execute(
                "SELECT position, out_asset_kind, out_asset_ref, in_asset_ref, created_at "
                "FROM transactions "
                "WHERE season_id=? AND team_id=? AND ff_week=? AND type='TRADE' AND reversed=0",
                (sid, team_id, wk)):
            replaced_by[(t["position"], t["out_asset_ref"])] = t["in_asset_ref"]
        # ...and a man traded into a roster spot that has already had its game
        # this week can't play until next week. blocked_by is whose game used
        # the spot; blocked_why is the reason as a sentence, the same one the
        # trade's own pop-up gave (repo.waiting_for_next_week / waiting_reason).
        blocked_why = {}
        for (position, in_ref), why in ({} if in_playoffs else repo.waiting_for_next_week(
                conn, sid, team_id, wk)).items():
            name = lambda kind, ref: _dname(conn, sid, kind, ref,
                                            position if kind == "TEAM_UNIT" else None)
            blocked_by[(position, in_ref)] = name(*why["by"])
            blocked_why[(position, in_ref)] = repo.waiting_reason(
                conn, sid, team_id, wk, position, why, name=name)
        for e in roster:
            e["blocked_by"] = blocked_by.get((e["slot"], e["asset_ref"]))
            e["blocked_why"] = blocked_why.get((e["slot"], e["asset_ref"]))
        traded_out = []
        for l in conn.execute("SELECT roster_slot, asset_kind, asset_ref, unit_type FROM weekly_lineups "
                              "WHERE season_id=? AND team_id=? AND ff_week=? AND is_rental=0",
                              (sid, team_id, wk)):
            if (l["roster_slot"], l["asset_ref"]) in on_roster:
                continue
            team = _asset_team(conn, sid, l["asset_kind"], l["asset_ref"])
            g = games.get(team) or {}
            traded_out.append({"slot": l["roster_slot"], "asset_ref": l["asset_ref"], "kind": l["asset_kind"],
                               "name": _dname(conn, sid, l["asset_kind"], l["asset_ref"]),
                               "team": display.team(team) if team else None,
                               "replaced_by": replaced_by.get((l["roster_slot"], l["asset_ref"])),
                               "game_state": g.get("state"), "game_at": g.get("game_at")})
        fees = _account(conn, sid, team_id)
        hist = [{"week": t["ff_week"], "type": t["type"], "fee": t["fee_cents"],
                 "at": t["created_at"],
                 **_tx_parts(conn, sid, t["position"], t["out_asset_kind"], t["out_asset_ref"],
                             t["in_asset_kind"], t["in_asset_ref"])}
                for t in repo.transaction_history(conn, team_id)]
        opens = []
        for t in conn.execute(
                "SELECT in_asset_ref, in_asset_kind, out_asset_ref, out_asset_kind, position "
                "FROM transactions WHERE season_id=? AND team_id=? AND ff_week=? AND type='OPEN' "
                "AND reversed=0 AND replaced_by IS NULL", (sid, team_id, wk)):
            in_team = _asset_team(conn, sid, t["in_asset_kind"], t["in_asset_ref"])
            g = games.get(in_team) or {}
            unit = t["position"] if t["out_asset_kind"] == "TEAM_UNIT" else None
            covering_name = _dname(conn, sid, t["out_asset_kind"], t["out_asset_ref"], unit)
            opens.append({"asset_ref": t["in_asset_ref"], "position": t["position"],
                          "covering": t["out_asset_ref"],
                          "covering_name": covering_name,
                          "covering_short": _short_name(covering_name, t["out_asset_kind"],
                                                        t["out_asset_ref"]),
                          "name": _dname(conn, sid, t["in_asset_kind"], t["in_asset_ref"]),
                          "team": display.team(in_team) if in_team else None,
                          "game_state": g.get("state"), "game_at": g.get("game_at")})
        pays = [{"amount_cents": p["amount_cents"], "note": p["note"], "at": p["applied_at"]}
                for p in conn.execute(
                    "SELECT amount_cents, note, applied_at FROM payments WHERE team_id=? "
                    "ORDER BY id", (team_id,))]
        tw = conn.execute("SELECT computed_points, adjusted FROM team_week_scores "
                          "WHERE season_id=? AND team_id=? AND ff_week=?",
                          (sid, team_id, wk)).fetchone()
        # Tag each starter with where his game stands, so the box score can mark
        # everyone who isn't finished — a 0 on its own can't tell you that.
        box = scoring.box_score(conn, sid, wk, team_id)
        states = progress.starter_states(conn, sid, wk, team_id)
        covers = {(o["position"], o["asset_ref"]): o for o in opens}
        for x in box:
            st_ = states.get((x["roster_slot"], x["asset_ref"]), {})
            x["state"], x["kickoff"] = st_.get("state"), st_.get("kickoff")
            if x["is_rental"] and (x["roster_slot"], x["asset_ref"]) in covers:
                o = covers[(x["roster_slot"], x["asset_ref"])]
                x["covering_name"], x["covering_short"] = o["covering_name"], o["covering_short"]
            key = (x["roster_slot"], x["asset_ref"])
            x["traded"] = not x["is_rental"] and key not in on_roster
            x["new"] = any(r["new"] and (r["slot"], r["asset_ref"]) == key for r in roster)
            x["kept"] = any(r["kept"] and (r["slot"], r["asset_ref"]) == key for r in roster)
        unit_names = {r["slot"]: r["name"] for r in roster if r["slot"] in repo.UNIT_FLEX}
        box = _box_in_slots(box, unit_names) if box else box
        carried = conn.execute("SELECT MAX(carried_from) cf, MAX(carry_note) cn FROM weekly_lineups "
                               "WHERE season_id=? AND ff_week=? AND team_id=?", (sid, wk, team_id)).fetchone()
        last_wk = conn.execute("SELECT MAX(ff_week) m FROM matchups WHERE season_id=? "
                               "AND kind<>'NO_PLAY'", (sid,)).fetchone()["m"]
        return jsonify(name=row["name"], managers=row["manager_names"], last_week=last_wk,
                       roster=roster, final_roster=final_roster, fees=fees, history=hist, payments=pays, opens=opens,
                       traded_out=traded_out, open_weeks=open_wks,
                       closing_week=repo.closing_week(conn, sid, wk),
                       box=box, carried_from=carried["cf"], carry_note=carried["cn"],
                       lineup_notice=progress.lineup_notice(conn, sid, wk, team_id),
                       bye_flex=repo.bye_flex(conn, sid, team_id, wk),
                       adjusted=bool(tw and tw["adjusted"]),
                       titles=titles.for_season(conn, sid).get(team_id),
                       team_total=(tw["computed_points"] if tw else None))

    @app.get("/api/team/<int:team_id>/available")
    def available(team_id):
        conn = db()
        s = season()
        pos = request.args.get("position", "RB")
        conf = conn.execute("SELECT conference_id FROM teams WHERE id=?", (team_id,)).fetchone()
        if not conf:
            return jsonify(error="unknown team"), 404
        if pos in repo.INDIVIDUAL_POS:
            data = repo.available_players(conn, s["id"], conf["conference_id"], pos)
        else:
            # "abbr" stays the stored code — it's what a trade sends back.
            data = [{**u, "name": display.team(u["name"])}
                    for u in repo.available_units(conn, s["id"], conf["conference_id"], pos)]
        # A player this team traded away in the last 48 hours can't come back to
        # it by Trade yet — marked so the list can grey him out with the time.
        waiting = repo.recently_traded_away(conn, s["id"], team_id)
        # On an Open by another team in this conference, this week or later,
        # and his game in that week not yet kicked off: the list greys him out
        # with who has him and for which week. A Trade can't take him; an Open
        # can't for that same week (2026-10-18).
        rented = repo.rented_in_conference(conn, s["id"], conf["conference_id"], pos,
                                           progress.lineup_week(conn, s["id"]), exclude_team=team_id)
        for x in data:
            ref = x.get("gsis_id") or x.get("abbr")
            back = waiting.get((pos, ref))
            x["back_at"] = repo._ct_when(back) if back else None
            r = rented.get(ref)
            x["rented"] = {"team": r["team"], "week": r["week"]} if r else None
        return jsonify(position=pos, available=data)

    @app.get("/api/team/<int:team_id>/claim-check")
    def claim_check(team_id):
        """Is this asset still free for this team, right now? Asked when a
        manager moves to the review step, so someone who was beaten to a player
        hears about it before he types his PIN — and hears who beat him, in the
        same words the confirm would have used (Scott, 2026-09-18)."""
        conn, s = db(), season()
        pos, ref = request.args.get("position", ""), request.args.get("ref", "")
        conf = conn.execute("SELECT conference_id FROM teams WHERE id=?", (team_id,)).fetchone()
        if not conf or pos not in repo.INDIVIDUAL_POS | repo.UNIT_POS:
            return jsonify(error="unknown team or position"), 404
        # A Trade is checked against every rental from the lineup week on; an Open
        # only against rentals for its own week (sent by the page).
        is_open = request.args.get("mode") == "open"
        wk = int(request.args.get("week") or progress.lineup_week(conn, s["id"]))
        try:
            repo._assert_available(conn, s["id"], conf["conference_id"], pos, ref, team_id,
                                   ff_week=wk, permanent=not is_open)
        except repo.RuleError as e:
            return jsonify(available=False, error=str(e))
        return jsonify(available=True)

    # ---- write API (passcode-gated) ----
    def _guard(team_id):
        if not _team_authed(team_id):
            return jsonify(error="wrong passcode for this team"), 403
        return None

    @app.post("/api/team/<int:team_id>/trade")
    def trade(team_id):
        if (bad := _guard(team_id)):
            return bad
        b = request.get_json(force=True)
        sid = season()["id"]
        lineup_wk = progress.lineup_week(db(), sid)
        is_comm = auth.is_commissioner(db(), _passcode())
        # A trade is allowed any time; the week's lineup follows it by the
        # kickoff rule. Only the commissioner can file one against another week,
        # or skip the kickoff check (a move phoned in before a game).
        wk = _week(lineup_wk) if is_comm else lineup_wk
        from ..league.locks import locked_assets
        notes: list[str] = []
        # The commissioner may enter a move the kickoff rule would refuse, but
        # the LINEUP is judged against the real kickoffs either way — a man who
        # has already played keeps the week (Scott, 2026-09-27).
        locked = locked_assets(db(), sid, wk)
        try:
            tx = repo.do_trade(db(), sid, team_id, b["position"], b["out"], b["in"], wk,
                               actor=auth.commissioner_name(db(), _passcode()),
                               locked_refs=None if is_comm else locked,
                               lineup_locked_refs=locked,
                               notes=notes)
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True, transaction_id=tx, lineup_note=notes[0] if notes else None,
                       **_tx_fee_info(tx, team_id))

    @app.post("/api/team/<int:team_id>/open")
    def open_(team_id):
        if (bad := _guard(team_id)):
            return bad
        b = request.get_json(force=True)
        sid = season()["id"]
        # An Open is for the week the covered player is on bye: this week, or
        # next week from Monday 6am. A manager can't Open a player whose game has
        # kicked off; the commissioner can, and can file one for any week.
        is_comm = auth.is_commissioner(db(), _passcode())
        allowed = progress.open_weeks(db(), sid)
        wk = _week(allowed[0])
        if not is_comm and wk not in allowed:
            return jsonify(error=f"Opens can be for Week {' or Week '.join(map(str, allowed))} right now"), 400
        from ..league.locks import locked_assets
        notes: list[str] = []
        try:
            tx = repo.do_open(db(), sid, team_id, b["position"], b["out"], b["in"], wk,
                              actor=auth.commissioner_name(db(), _passcode()),
                              locked_refs=None if is_comm else locked_assets(db(), sid, wk),
                              notes=notes)
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True, transaction_id=tx, lineup_note=notes[0] if notes else None,
                       **_tx_fee_info(tx, team_id))

    @app.post("/api/team/<int:team_id>/lineup")
    def lineup(team_id):
        if (bad := _guard(team_id)):
            return bad
        b = request.get_json(force=True)
        s = season()
        lineup_wk = progress.lineup_week(db(), s["id"])
        sid, wk = s["id"], _week(lineup_wk)
        is_comm = auth.is_commissioner(db(), _passcode())
        if wk != lineup_wk and not is_comm:
            return jsonify(error="only the commissioner can change another week's lineup"), 400
        try:
            from ..league.locks import locked_assets
            locked = set() if is_comm else locked_assets(db(), sid, wk)   # commissioner bypasses kickoff locks
            # NULL = the manager did it themselves; a name = a commissioner
            # entered it for them (a phoned-in lineup).
            repo.set_lineup(db(), sid, team_id, wk, b["starters"], locked_refs=locked,
                            submitted_by=auth.commissioner_name(db(), _passcode()))
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        # If this week is already scored, refresh the stored team total so the
        # scoreboard/standings match the new lineup (the box score already sums
        # the live lineup). Skipped for a not-yet-scored week.
        if db().execute("SELECT 1 FROM asset_week_scores WHERE season_id=? AND ff_week=? LIMIT 1",
                        (sid, wk)).fetchone():
            scoring.score_team_week(db(), sid, wk)
        return jsonify(ok=True)

    @app.post("/api/team/<int:team_id>/payment")
    def payment(team_id):
        # commissioner-only
        if not auth.is_commissioner(db(), _passcode()):
            return jsonify(error="commissioner passcode required"), 403
        b = request.get_json(force=True)
        repo.record_payment(db(), season()["id"], team_id, int(b["amount_cents"]),
                            note=b.get("note"), actor="commissioner")
        return jsonify(ok=True, balance=repo.fee_balance_cents(db(), team_id))

    # ---- manager PINs ----
    @app.post("/api/team/<int:team_id>/claim-pin")
    def claim_pin(team_id):
        b = request.get_json(force=True)
        try:
            auth.claim_team_pin(db(), (season() or {"id": 0})["id"], team_id, b.get("pin", ""))
        except auth.PinError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True)

    @app.post("/api/team/<int:team_id>/change-pin")
    def change_pin(team_id):
        b = request.get_json(force=True)
        try:
            auth.change_team_pin(db(), team_id, b.get("current_pin", ""), b.get("new_pin", ""))
        except auth.PinError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True)

    # ---- commissioner admin (commissioner passcode only) ----
    def _commish():
        return None if auth.is_commissioner(db(), _passcode()) else \
            (jsonify(error="commissioner passcode required"), 403)

    @app.post("/api/admin/team/<int:team_id>")
    def admin_set_team(team_id):
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        sid_row = db().execute("SELECT season_id FROM teams WHERE id=?", (team_id,)).fetchone()
        if not sid_row:
            return jsonify(error="unknown team"), 404
        # Name + team_number are season-constant once locked.
        if repo.is_setup_locked(db(), sid_row["season_id"]) and \
                any(c in b and b[c] not in (None, "") for c in ("name", "team_number")):
            return jsonify(error="season setup is locked — unlock it first to change "
                                 "team names or numbers"), 400
        num_changed = False
        sid = sid_row["season_id"]

        # Team numbers are a permutation of 1..N inside a conference: every
        # number is already taken, so "give this team #4" can only ever mean
        # "swap with whoever holds #4". Without this, each renumber collided
        # with UNIQUE(season, conference, team_number) and the whole save was
        # rejected — the commissioner saw his entry silently revert.
        if "team_number" in b and b["team_number"] not in (None, ""):
            try:
                want = int(b["team_number"])
            except (TypeError, ValueError):
                return jsonify(error="Team # must be a number"), 400
            me = db().execute("SELECT conference_id, team_number FROM teams WHERE id=?",
                              (team_id,)).fetchone()
            n_teams = db().execute("SELECT COUNT(*) c FROM teams WHERE season_id=? AND conference_id=?",
                                   (sid, me["conference_id"])).fetchone()["c"]
            if not 1 <= want <= n_teams:
                return jsonify(error=f"Team # must be between 1 and {n_teams}"), 400
            holder = db().execute(
                "SELECT id FROM teams WHERE season_id=? AND conference_id=? AND team_number=? "
                "AND id<>?", (sid, me["conference_id"], want, team_id)).fetchone()
            if holder:
                # Park ours first so neither UPDATE trips the unique index.
                db().execute("UPDATE teams SET team_number=NULL WHERE id=?", (team_id,))
                db().execute("UPDATE teams SET team_number=? WHERE id=?",
                             (me["team_number"], holder["id"]))
            db().execute("UPDATE teams SET team_number=? WHERE id=?", (want, team_id))
            num_changed = True

        # Names swap too. Setting up a season means moving 11 real names onto 11
        # generic slots, and the natural way to do that is to type a name where
        # you want it. Clearing the old slot first cannot work — the column is
        # NOT NULL, so a blank never saves and the name is still taken. So a
        # collision means "move it here", and the slot that had it takes ours.
        if "name" in b and b["name"] not in (None, ""):
            want = str(b["name"]).strip()[:60]
            mine = db().execute("SELECT name FROM teams WHERE id=?", (team_id,)).fetchone()["name"]
            if want != mine:
                holder = db().execute(
                    "SELECT id FROM teams WHERE season_id=? AND name=? AND id<>?",
                    (sid, want, team_id)).fetchone()
                if holder:
                    # Park ours first: UNIQUE(season_id, name) blocks a direct swap.
                    db().execute("UPDATE teams SET name=? WHERE id=?",
                                 (f"__swapping__{team_id}", team_id))
                    db().execute("UPDATE teams SET name=? WHERE id=?", (mine, holder["id"]))
                db().execute("UPDATE teams SET name=? WHERE id=?", (want, team_id))

        for col in ("draft_slot", "manager_names"):
            if col in b and b[col] not in (None, ""):
                val = int(b[col]) if col == "draft_slot" else b[col]
                try:
                    db().execute(f"UPDATE teams SET {col}=? WHERE id=?", (val, team_id))
                except Exception:
                    return jsonify(error=f"could not set {col}"), 400
        # The schedule is derived from team numbers — rebuild it if one changed.
        if num_changed:
            from ..league import standings as st
            if not db().execute("SELECT 1 FROM teams WHERE season_id=? AND team_number IS NULL",
                                (sid,)).fetchone():
                st.generate_matchups(db(), sid)
        db().commit()
        return jsonify(ok=True)

    @app.post("/api/admin/season/lock")
    def admin_season_lock():
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        locked = bool(b.get("locked"))
        conn, sid = db(), season()["id"]
        if locked:
            missing = conn.execute(
                "SELECT COUNT(*) c FROM teams WHERE season_id=? AND team_number IS NULL",
                (sid,)).fetchone()["c"]
            if missing:
                return jsonify(error=f"{missing} team(s) still have no Team # — "
                                     f"fill those in before locking"), 400
        repo.set_setup_locked(conn, sid, locked)
        return jsonify(ok=True, locked=locked)

    @app.post("/api/admin/audit")
    def admin_audit():
        """Who entered what. Commissioner-only by design: it exists so the
        commissioner can show that a phoned-in move was entered by him rather
        than by the manager, not to publish anyone's habits."""
        if (bad := _commish()):
            return bad
        s, err = _need_season()
        if err:
            return err
        conn, sid = db(), s["id"]
        tx = [{"id": r["id"], "week": r["w"], "team": r["team"], "type": r["type"],
               "entered_by": r["eb"]}
              for r in conn.execute(
                  "SELECT tr.id id, tr.ff_week w, t.name team, tr.type, tr.entered_by eb "
                  "FROM transactions tr JOIN teams t ON t.id=tr.team_id "
                  "WHERE tr.season_id=? AND tr.reversed=0 AND tr.entered_by IS NOT NULL "
                  "ORDER BY tr.ff_week DESC, tr.id DESC LIMIT 40", (sid,))]
        lu = [{"team": r["team"], "week": r["w"], "by": r["by"], "at": r["at"]}
              for r in conn.execute(
                  "SELECT DISTINCT t.name team, wl.ff_week w, wl.submitted_by by, "
                  "MAX(wl.submitted_at) at FROM weekly_lineups wl "
                  "JOIN teams t ON t.id=wl.team_id "
                  "WHERE wl.season_id=? AND wl.submitted_by IS NOT NULL "
                  "GROUP BY t.name, wl.ff_week, wl.submitted_by "
                  "ORDER BY wl.ff_week DESC LIMIT 40", (sid,))]
        return jsonify(ok=True, transactions=tx, lineups=lu)

    @app.post("/api/admin/money")
    def admin_money():
        """What the commissioner has collected, what's still out, and the record
        of every payment he's entered — the thing he'd otherwise keep on paper
        (Scott, 2026-09-24). Season-scoped; commissioner-only, like the rest of
        the tab."""
        if (bad := _commish()):
            return bad
        s, err = _need_season()
        if err:
            return err
        conn, sid = db(), s["id"]
        owed, settled, teams = [], 0, 0
        highs = st.weekly_high_scores(conn, sid)
        for t in conn.execute("SELECT id, name FROM teams WHERE season_id=? ORDER BY name", (sid,)):
            teams += 1
            # What he actually owes: fees less payments less what he's won
            # (weekly high scores go against it — commissioner, 2026-10-22).
            bal = _account(conn, sid, t["id"], highs)["net_cents"]
            if bal > 0:
                owed.append({"team": t["name"], "cents": bal})
            else:
                settled += 1                       # square, or paid ahead
        owed.sort(key=lambda o: (-o["cents"], o["team"]))
        collected = conn.execute(
            "SELECT COALESCE(SUM(amount_cents),0) c FROM payments WHERE season_id=?",
            (sid,)).fetchone()["c"]
        pays = [{"id": r["id"], "team": r["team"], "amount_cents": r["amount_cents"],
                 "note": r["note"], "at": r["applied_at"]}
                for r in conn.execute(
                    "SELECT p.id, t.name team, p.amount_cents, p.note, p.applied_at "
                    "FROM payments p JOIN teams t ON t.id=p.team_id WHERE p.season_id=? "
                    "ORDER BY p.id DESC", (sid,))]
        totals: dict[str, int] = {}
        for h in highs:
            for conf in ("BLUE", "RED"):
                for w_ in (h.get(conf) or {}).get("winners", []):
                    totals[w_["name"]] = totals.get(w_["name"], 0) + w_["cents"]
        high_totals = [{"team": k, "cents": v} for k, v in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))]
        return jsonify(ok=True, collected_cents=collected, owed=owed,
                       high_scores=highs, high_totals=high_totals,
                       owed_cents=sum(o["cents"] for o in owed),
                       settled=settled, teams=teams, payments=pays)

    # ---- announcements (commissioner posts; everyone reads them in /api/state) ----
    def _announce(change):
        """Run one change to the announcements and send back the list as it now
        stands, or the reason it was refused in words he can act on."""
        if (bad := _commish()):
            return bad
        try:
            change(request.get_json(force=True), auth.commissioner_name(db(), _passcode()))
        except announcements.AnnouncementError as e:
            return jsonify(error=str(e)), 400
        s, wk = season(), (request.get_json(silent=True) or {}).get("week")
        return jsonify(ok=True, announcements=announcements.active(
            db(), _ann_season(db(), s["id"], int(wk) if wk else None) if s else None))

    @app.post("/api/admin/announcement")
    def admin_announcement_post():
        """A new one belongs to the phase the league is in: the playoffs' own
        once round 1 is up, the regular season's until then."""
        s = season()
        phase = _ann_season(db(), s["id"]) if s else None
        return _announce(lambda b, who: announcements.post(db(), b.get("title"), b.get("body"), who, phase))

    @app.post("/api/admin/announcement/<int:ann_id>")
    def admin_announcement_edit(ann_id):
        return _announce(lambda b, who: announcements.edit(db(), ann_id, b.get("title"), b.get("body")))

    @app.post("/api/admin/announcement/<int:ann_id>/delete")
    def admin_announcement_delete(ann_id):
        return _announce(lambda b, who: announcements.remove(db(), ann_id, who))

    @app.post("/api/admin/payment/<int:pay_id>/delete")
    def admin_payment_delete(pay_id):
        """Remove a payment entered by mistake. The UI names the team and the
        amount in its confirmation before this is called."""
        if (bad := _commish()):
            return bad
        conn = db()
        row = conn.execute(
            "SELECT p.amount_cents a, t.name team FROM payments p JOIN teams t ON t.id=p.team_id "
            "WHERE p.id=?", (pay_id,)).fetchone()
        if not row:
            return jsonify(error="no such payment"), 404
        conn.execute("DELETE FROM payments WHERE id=?", (pay_id,))
        conn.commit()
        return jsonify(ok=True, team=row["team"], amount_cents=row["a"])

    @app.post("/api/admin/moves")
    def admin_moves():
        """Every move of the season, oldest first, with what each one cost.

        The main page's feed is deliberately recent-only, so by Week 8 nobody
        can see Week 3 any more — this is the audit copy, and the running
        count is how the commissioner checks the five free moves per team."""
        if (bad := _commish()):
            return bad
        s, err = _need_season()
        if err:
            return err
        conn, sid = db(), s["id"]
        used, out = {}, []
        for r in conn.execute(
                "SELECT tr.id id, tr.ff_week w, tr.type, tr.position pos, tr.fee_cents fee, "
                "tr.created_at at, "
                "tr.out_asset_kind ok, tr.out_asset_ref oref, tr.in_asset_kind ik, "
                "tr.in_asset_ref iref, t.name team, c.code conf FROM transactions tr "
                "JOIN teams t ON t.id=tr.team_id JOIN conferences c ON c.id=t.conference_id "
                "WHERE tr.season_id=? AND tr.reversed=0 ORDER BY tr.id", (sid,)):
            used[r["team"]] = n = used.get(r["team"], 0) + 1
            out.append({"id": r["id"], "week": r["w"], "team": r["team"], "conf": r["conf"],
                        "type": r["type"], "fee_cents": r["fee"], "at": r["at"],
                        "free_n": n if n <= repo.FREE_TRADES else None,
                        "free_of": repo.FREE_TRADES,
                        **_tx_parts(conn, sid, r["pos"], r["ok"], r["oref"], r["ik"], r["iref"])})
        out.reverse()                       # newest first for reading
        return jsonify(ok=True, moves=out)

    # PIN setup opens by conference (at its draft) or one team at a time — never
    # league-wide, so the Blue draft can't expose Red teams (2026-09-16).
    @app.post("/api/admin/pins/open")
    def admin_pins_open():
        if (bad := _commish()):
            return bad
        conf = str(request.get_json(force=True).get("conf") or "").upper()
        if conf not in ("BLUE", "RED"):
            return jsonify(error="choose Blue or Red"), 400
        s, err = _need_season()
        if err:
            return err
        return jsonify(ok=True, opened=auth.open_conference_pins(db(), s["id"], conf))

    @app.post("/api/admin/pins/close")
    def admin_pins_close():
        if (bad := _commish()):
            return bad
        s, err = _need_season()
        if err:
            return err
        auth.close_all_pins(db(), s["id"])
        return jsonify(ok=True)

    @app.post("/api/admin/season/delete")
    def admin_delete_season():
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        conn = db()
        sid = int(b.get("season_id") or 0)
        row = conn.execute("SELECT label FROM seasons WHERE id=?", (sid,)).fetchone()
        if not row:
            return jsonify(error="no such season"), 404
        # Typing the label is the guard against a mis-click wiping a season.
        if (b.get("confirm_label") or "").strip() != row["label"]:
            return jsonify(error=f'type the season label exactly ("{row["label"]}") to confirm'), 400
        from ..league import setup
        try:
            res = setup.delete_season(conn, sid)
        except ValueError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True, **res)

    @app.post("/api/admin/new-season")
    def admin_new_season():
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        year = int(b.get("year") or 2026)
        # The practice universe exists to rehearse scoring, so its FF week 1 is
        # pinned to NFL week 1 — otherwise nothing would score until NFL week 3
        # and there'd be nothing to watch. The real league keeps its wk3 start.
        offset = 1 if _is_dark() else 3
        from ..league import setup
        try:
            sid = setup.create_season(db(), year, b.get("label"), ff_start_nfl_week=offset)
        except (ValueError, RuntimeError) as e:
            return jsonify(error=str(e)), 400
        row = db().execute("SELECT label FROM seasons WHERE id=?", (sid,)).fetchone()
        teams = db().execute("SELECT COUNT(*) c FROM teams WHERE season_id=?", (sid,)).fetchone()["c"]
        return jsonify(ok=True, season_id=sid, label=row["label"], teams=teams,
                       ff_start_nfl_week=offset)

    @app.post("/api/admin/team/<int:team_id>/<any('reset-pin','open-pin','close-pin'):action>")
    def admin_team_pin(team_id, action):
        """Reset (clear a PIN and open the team), open a PIN-less team, or close one."""
        if (bad := _commish()):
            return bad
        s, err = _need_season()
        if err:
            return err
        if not db().execute("SELECT 1 FROM teams WHERE id=? AND season_id=?", (team_id, s["id"])).fetchone():
            return jsonify(error="no such team"), 404
        if action == "reset-pin":
            auth.reset_team_pin(db(), s["id"], team_id)
        elif action == "open-pin":
            if auth.team_has_pin(db(), team_id):
                return jsonify(error="this team already has a PIN — use Reset PIN"), 400
            auth.open_team_pin(db(), s["id"], team_id)
        else:
            auth.close_team_pin(db(), s["id"], team_id)
        return jsonify(ok=True)

    @app.post("/api/admin/team/<int:team_id>/score")
    def admin_set_score(team_id):
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        wk, pts = int(b["week"]), float(b["points"])
        db().execute(
            "INSERT INTO team_week_scores(season_id,team_id,ff_week,computed_points,adjusted,computed_at) "
            "VALUES (?,?,?,?,1, datetime('now')) ON CONFLICT(season_id,team_id,ff_week) DO UPDATE SET "
            "computed_points=excluded.computed_points, adjusted=1, computed_at=datetime('now')",
            (season()["id"], team_id, wk, pts))
        db().commit()
        playoffs.sync(db(), season()["id"])           # a changed result may change who plays whom
        return jsonify(ok=True)

    @app.post("/api/admin/tiebreak")
    def admin_tiebreak():
        """The commissioner settles a tied game the yards tiebreaker couldn't
        (both DEF/ST on bye, or equal yards allowed)."""
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        s, err = _need_season()
        if err:
            return err
        conn = db()
        sid = int(b.get("season") or s["id"])
        wk, home, away, winner = (int(b[k]) for k in ("week", "home", "away", "winner"))
        if winner not in (home, away):
            return jsonify(error="the winner must be one of the two teams"), 400
        if not conn.execute("SELECT 1 FROM matchups WHERE season_id=? AND ff_week=? "
                            "AND home_team_id=? AND away_team_id=?", (sid, wk, home, away)).fetchone():
            return jsonify(error="no such game"), 404
        conn.execute(
            "INSERT INTO tiebreak_decisions(season_id,ff_week,home_team_id,away_team_id,"
            "winner_team_id,decided_by,decided_at) VALUES (?,?,?,?,?,?,datetime('now')) "
            "ON CONFLICT(season_id,ff_week,home_team_id,away_team_id) DO UPDATE SET "
            "winner_team_id=excluded.winner_team_id, decided_by=excluded.decided_by, "
            "decided_at=excluded.decided_at",
            (sid, wk, home, away, winner, auth.commissioner_name(conn, _passcode())))
        conn.commit()
        playoffs.sync(conn, sid)
        return jsonify(ok=True)

    def _admin_season(body):
        """The season the commissioner is looking at (the page's ?season), else the current one."""
        if body.get("season"):
            row = db().execute("SELECT * FROM seasons WHERE id=?", (int(body["season"]),)).fetchone()
            if row:
                return dict(row), None
        return _need_season()

    @app.post("/api/admin/score-checks")
    def admin_score_checks():
        """How far the nflverse double-check has got, week by week. Commissioner only."""
        if (bad := _commish()):
            return bad
        s, err = _admin_season(request.get_json(force=True))
        if err:
            return err
        return jsonify(score_checks.weeks(db(), s["id"]))

    @app.post("/api/admin/score-checks/dismiss")
    def admin_score_checks_dismiss():
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        s, err = _admin_season(b)
        if err:
            return err
        score_checks.dismiss_week(db(), s["id"], int(b["week"]), auth.commissioner_name(db(), _passcode()))
        return jsonify(ok=True)

    @app.post("/api/admin/stat-check/<int:check_id>")
    def admin_stat_check(check_id):
        """Keep the posted points, or change them to the second source's."""
        if (bad := _commish()):
            return bad
        b = request.get_json(force=True)
        s, err = _admin_season(b)
        if err:
            return err
        try:
            res = score_checks.resolve_stat_check(db(), s["id"], check_id, b.get("action", ""),
                                                  auth.commissioner_name(db(), _passcode()))
        except ValueError as e:
            return jsonify(error=str(e)), 400
        playoffs.sync(db(), s["id"])
        return jsonify(ok=True, **res)

    @app.post("/api/admin/weekly-points")
    def admin_weekly_points():
        """Every team unit, and every RB/receiver with a stat line, for one
        week: points and who owned (or rented) each. Commissioner only.

        Looking back, not ahead — the same numbers a box score gives, nothing
        projected. Commissioner-only all the same: a list of unowned players
        who scored is exactly what a manager would study for pickups.
        Points follow the box score's rule: shown once a player's game is final
        (0 on a bye), a dash until then."""
        if (bad := _commish()):
            return bad
        body = request.get_json(force=True)
        conn = db()
        s = (conn.execute("SELECT id, current_ff_week FROM seasons WHERE id=?",
                          (int(body["season"]),)).fetchone() if body.get("season") else season())
        if s is None:
            return jsonify(error="No season yet."), 400
        sid = s["id"]
        wk = int(body.get("week") or progress.scoreboard_week(conn, sid))
        states = progress.team_game_states(conn, sid, wk)

        # Who held each asset THAT week: roster spans cover trades (a player
        # traded in week 5 belongs to the new team from week 5 on; reversed
        # trades restore the old span), and Opens add that week's renters.
        owners: dict[tuple, list] = {}

        def key(kind, ref, slot):
            return ("PLAYER", ref) if kind == "PLAYER" else ("TEAM_UNIT", ref, slot)

        # In a playoff round, the nine each team drafted are its roster.
        for r in conn.execute(
                "SELECT l.asset_kind, l.asset_ref, l.roster_slot, t.name team, c.code conf "
                "FROM weekly_lineups l JOIN teams t ON t.id=l.team_id "
                "JOIN conferences c ON c.id=t.conference_id WHERE l.season_id=? AND l.ff_week=? "
                "ORDER BY c.code, t.name", (sid, wk)) if postseason.is_round(wk) else conn.execute(
                "SELECT re.asset_kind, re.asset_ref, re.roster_slot, t.name team, c.code conf "
                "FROM roster_entries re JOIN teams t ON t.id=re.team_id "
                "JOIN conferences c ON c.id=t.conference_id WHERE re.season_id=? "
                "AND re.acquired_ff_week<=? AND (re.released_ff_week IS NULL OR re.released_ff_week>?) "
                "ORDER BY c.code, t.name", (sid, wk, wk)):
            owners.setdefault(key(r["asset_kind"], r["asset_ref"], r["roster_slot"]), []).append(
                {"team": r["team"], "conf": r["conf"], "open": False})
        for r in conn.execute(
                "SELECT tr.position, tr.in_asset_kind, tr.in_asset_ref, tr.out_asset_kind, "
                "tr.out_asset_ref, t.name team, c.code conf FROM transactions tr "
                "JOIN teams t ON t.id=tr.team_id JOIN conferences c ON c.id=t.conference_id "
                "WHERE tr.season_id=? AND tr.ff_week=? AND tr.type='OPEN' AND tr.reversed=0 "
                "AND tr.replaced_by IS NULL",
                (sid, wk)):
            owners.setdefault(key(r["in_asset_kind"], r["in_asset_ref"], r["position"]), []).append(
                {"team": r["team"], "conf": r["conf"], "open": True,
                 "covering": _dname(conn, sid, r["out_asset_kind"], r["out_asset_ref"], r["position"])})

        scores = {(r["asset_kind"], r["asset_ref"], r["unit_type"] or ""): (r["points"], r["breakdown_json"])
                  for r in conn.execute("SELECT asset_kind, asset_ref, unit_type, points, breakdown_json "
                                        "FROM asset_week_scores WHERE season_id=? AND ff_week=?", (sid, wk))}
        rows = []
        # NFL teams that are out of the playoffs aren't part of a round.
        out_of_it = (progress.idle_teams(conn, sid, wk) - progress.bye_teams(conn, sid, wk)
                     if postseason.is_round(wk) else set())

        def add(slot, kind, ref, unit, name, nfl):
            if nfl in out_of_it:
                return
            st = states.get(nfl) or {"state": "nogame" if not nfl else "upcoming", "kickoff": None}
            pts, bd = scores.get((kind, ref, unit), (None, None))
            final = st["state"] in ("final", "bye")
            rows.append({"slot": slot, "name": name, "team": display.team(nfl) or "",
                         "state": st["state"], "kickoff": st["kickoff"],
                         "points": float(pts or 0) if final else None,
                         "breakdown": json.loads(bd or "[]") if final else [],
                         "owners": owners.get(key(kind, ref, slot), [])})

        for t in conn.execute("SELECT abbr FROM nfl_teams WHERE season_id=? ORDER BY abbr", (sid,)):
            for unit in ("C", "K", "DEF/ST", "QB"):
                add(unit, "TEAM_UNIT", t["abbr"], unit, display.unit(t["abbr"], unit), t["abbr"])
        for r in conn.execute(
                "SELECT a.asset_ref, p.name, p.position, p.nfl_team_abbr FROM asset_week_scores a "
                "JOIN nfl_players p ON p.season_id=a.season_id AND p.gsis_id=a.asset_ref "
                "WHERE a.season_id=? AND a.ff_week=? AND a.asset_kind='PLAYER'", (sid, wk)):
            add("RB" if r["position"] == "RB" else "R", "PLAYER", r["asset_ref"], "",
                r["name"], r["nfl_team_abbr"])
        return jsonify(week=wk, rows=rows)

    @app.post("/api/admin/run-current")
    def admin_run_current():
        if (bad := _commish()):
            return bad
        from ..league.runner import run_current
        s, err = _need_season()
        if err:
            return err
        r = run_current(db(), s["id"])
        return jsonify(ok=True, scored_weeks=r["scored"], live_weeks=r["live"],
                       note=r.get("note"))

    @app.post("/api/admin/reverse/<int:tx_id>")
    def admin_reverse(tx_id):
        if (bad := _commish()):
            return bad
        try:
            repo.reverse_transaction(db(), tx_id)
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True)

    @app.post("/api/admin/convert/<int:tx_id>")
    def admin_convert(tx_id):
        if (bad := _commish()):
            return bad
        try:
            new_id = repo.convert_transaction(db(), season()["id"], tx_id)
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True, transaction_id=new_id)

    # ---- playoffs (league/playoffs.py has the rules) ------------------------
    def _playoff(change):
        """Run one commissioner change to the playoffs and send back the draft
        board as it now stands, or the reason it was refused. `change` gets the
        request body, the season id, the round and the draft pool."""
        who = auth.commissioner_name(db(), _passcode())     # checked once: it's most of a pick's wait
        if who is None:
            return jsonify(error="commissioner passcode required"), 403
        s, err = _need_season()
        if err:
            return err
        conn, sid, b = db(), s["id"], request.get_json(force=True)
        wk = int(b.get("week") or playoffs.current_round(conn, sid) or 0)
        if not postseason.is_round(wk) or not playoffs.matchups(conn, sid, wk):
            return jsonify(error="The playoff matchups aren't set yet — they appear once Week 15 is final."), 400
        pool = b.get("pool") or playoffs.pools(wk)[0]
        if pool not in playoffs.pools(wk):
            return jsonify(error="there's no such playoff draft"), 400
        extra = {}
        try:
            extra = change(conn, sid, wk, pool, b, who) or {}
        except playoffs.GameStarted as e:
            return jsonify(error=str(e), started=True), 400
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True, board=playoffs.draft_board(conn, sid, wk, pool), **extra)

    @app.post("/api/admin/playoffs/board")
    def admin_playoffs_board():
        def look(conn, sid, wk, pool, b, who):
            try:
                playoffs.refresh_schedule(conn, sid, wk)
            except Exception as e:                    # no NFL schedule: the board says so
                conn.rollback()
                app.logger.warning("playoff schedule not loaded: %s", e)
        return _playoff(look)

    @app.post("/api/admin/playoffs/keepers")
    def admin_playoffs_keepers():
        return _playoff(lambda conn, sid, wk, pool, b, who: playoffs.set_keepers(
            conn, sid, wk, int(b["team"]), [(k["slot"], k["ref"]) for k in b.get("keep", [])], who))

    @app.post("/api/admin/playoffs/pick")
    def admin_playoffs_pick():
        return _playoff(lambda conn, sid, wk, pool, b, who: playoffs.pick(
            conn, sid, wk, pool, int(b["team"]), b["slot"], b["ref"], who))

    @app.post("/api/admin/playoffs/remove")
    def admin_playoffs_remove():
        return _playoff(lambda conn, sid, wk, pool, b, who: playoffs.remove_pick(
            conn, sid, wk, pool, int(b["id"])) if b.get("id") else playoffs.undo_pick(conn, sid, wk, pool))

    @app.post("/api/admin/playoffs/post")
    def admin_playoffs_post():
        return _playoff(lambda conn, sid, wk, pool, b, who: playoffs.post(conn, sid, wk, pool, who))

    @app.post("/api/admin/playoffs/reopen")
    def admin_playoffs_reopen():
        return _playoff(lambda conn, sid, wk, pool, b, who: playoffs.reopen(conn, sid, wk, pool))

    @app.post("/api/admin/playoffs/start-over")
    def admin_playoffs_start_over():
        return _playoff(lambda conn, sid, wk, pool, b, who: playoffs.start_over(conn, sid, wk, pool))

    @app.post("/api/admin/playoffs/move")
    def admin_playoffs_move():
        """Drop one player for another mid-round: $2, or a free move if the team
        has one left. agreed = settled before kickoff, entered late."""
        def go(conn, sid, wk, pool, b, who):
            team = int(b["team"])
            tx = playoffs.move(conn, sid, wk, team, b["slot"], b["out"], b["in"], who,
                               agreed_before=bool(b.get("agreed")))
            return _tx_fee_info(tx, team)
        return _playoff(go)

    @app.post("/api/admin/playoffs/order")
    def admin_playoffs_order():
        """The commissioner separates teams that are level on everything."""
        if (bad := _commish()):
            return bad
        s, err = _need_season()
        if err:
            return err
        b = request.get_json(force=True)
        try:
            playoffs.set_order(db(), s["id"], b.get("pool"), int(b["team"]))
        except repo.RuleError as e:
            return jsonify(error=str(e)), 400
        return jsonify(ok=True)

    # ---- practice universe -------------------------------------------------
    # Mirror every route under /dark. Same view functions, same templates; only
    # db() differs, keyed off the request path. Registered last so it picks up
    # everything defined above.
    for rule in list(app.url_map.iter_rules()):
        if rule.endpoint == "static" or rule.rule.startswith(DARK_PREFIX):
            continue
        app.add_url_rule(DARK_PREFIX + rule.rule,
                         endpoint="dark__" + rule.endpoint,
                         view_func=app.view_functions[rule.endpoint],
                         methods=sorted(rule.methods - {"HEAD", "OPTIONS"}))

    # Convenience aliases so the practice board is reachable by the name Scott
    # uses for it. Redirects (not handlers) so the /dark prefix still selects
    # the practice DB.
    @app.get("/otblitzdark")
    def otblitz_dark_alias():
        return redirect(DARK_PREFIX + "/otblitz")

    @app.get("/darkotblitz")
    def otblitz_dark_alias2():
        return redirect(DARK_PREFIX + "/otblitz")

    return app
