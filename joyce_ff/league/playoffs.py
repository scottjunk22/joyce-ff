"""
The playoffs (commissioner's rules, 2026-12-31).

  * Top 8 of each conference. Four rounds on the NFL's own playoff weekends:
    Wild Card, Divisional, Conference, Super Bowl. They're stored as FF weeks
    17-20; FF week 16 is the league's off week.
  * Round 1 is 1v8, 2v7, 3v6, 4v5. Every later round RESEEDS: the best seed
    left plays the lowest. There is no bracket.
  * Every round is a NEW DRAFT, Blue and Red separately, nine spots and no
    bench: C, K, DEF/ST, QB, 2 RB, 3 R. A team may keep up to three players from
    the roster it just played with, named before the first pick, and then picks
    until it's full. Order is 1 to 8 in every round of the draft (no snake), by
    ORIGINAL seed among the teams left.
  * The Super Bowl is Blue's champion against Red's: one shared pool, nobody
    kept. The better regular-season record picks first.
  * Moves are rare and all go through the commissioner (playoff_move).

How it is stored. A playoff roster IS that week's lineup — all nine start — so it
lives in weekly_lineups and everything that scores or shows a lineup works
unchanged. roster_entries stays as it was after Week 15: the final
regular-season rosters, where round 1's keepers come from. A draft being entered
lives in playoff_draft, seen by no one but the commissioner, until it's posted.

sync() moves things along: it freezes the seeds once Week 15 is final, makes each
round's matchups once the round before is final, and records the champion. It
works everything out from the scores each time, so a stat correction before a
draft has begun simply changes the matchup; once a draft has begun, nothing is
moved under it (problems() tells the commissioner instead).
"""

from __future__ import annotations

import datetime as _dt
import json

from ..schedule.postseason import (FIRST_ROUND, LAST_REGULAR_WEEK, NAMES, NFL_GAMES, NFL_WEEK, ROUNDS,
                                   SUPER_BOWL, is_round, week_name)
from . import display, progress, repo, tiebreak
from .repo import RuleError

TEAMS_IN = 8
MAX_KEEPERS = 3
CAPS = {"C": 1, "K": 1, "DEF/ST": 1, "QB": 1, "RB": 2, "R": 3}
ROSTER = sum(CAPS.values())                            # nine, all starting
POOLS = ("BLUE", "RED", "SB")
POOL_LABEL = {"BLUE": "Blue", "RED": "Red", "SB": "Super Bowl"}

# Which conference an NFL team plays in, for working out the first-round byes.
AFC = {"BAL", "BUF", "CIN", "CLE", "DEN", "HOU", "IND", "JAX", "KC", "LAC", "LV",
       "MIA", "NE", "NYJ", "PIT", "TEN"}


def _setting(conn, key):
    r = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def _set(conn, key, value) -> None:
    if value is None:
        conn.execute("DELETE FROM settings WHERE key=?", (key,))
    else:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES (?,?)", (key, value))


def _names(conn, sid) -> dict[int, str]:
    return {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM teams WHERE season_id=?", (sid,))}


# --- seeds -------------------------------------------------------------------

def _pick_key(sid, pool) -> str:
    return f"playoff_order:{sid}:{pool}"


def _picks(conn, sid, pool) -> list[int]:
    """Teams the commissioner put in order himself, because nothing separates
    them: the earlier one is higher."""
    return json.loads(_setting(conn, _pick_key(sid, pool)) or "[]")


def _ordered(conn, sid, conf, ranked) -> tuple[list[dict], dict | None]:
    """The final standings with the commissioner's calls applied, and the first
    tie still waiting for one that matters to the playoffs ({"conf", "seed",
    "teams": [ids]}), or None."""
    picks = _picks(conn, sid, conf)
    place = lambda t: picks.index(t["team_id"]) if t["team_id"] in picks else len(picks)
    out, waiting, i = [], None, 0
    while i < len(ranked):
        size = ranked[i].get("level", 1)
        group = sorted(ranked[i:i + size], key=place)
        open_ = [t for t in group if t["team_id"] not in picks]
        seed = i + size - len(open_) + 1
        if len(open_) > 1 and seed <= TEAMS_IN and waiting is None:
            waiting = {"conf": conf, "seed": seed, "teams": [t["team_id"] for t in open_]}
        out += group
        i += size
    return out, waiting


def seeds(conn, sid) -> dict[int, dict]:
    """{team_id: {"conf", "seed"}} for all 22 teams, {} until they're set."""
    return {r["team_id"]: {"conf": r["conf"], "seed": r["seed"]} for r in conn.execute(
        "SELECT team_id, conf, seed FROM playoff_seeds WHERE season_id=? ORDER BY conf, seed", (sid,))}


def _final_standings(conn, sid):
    from . import standings as st
    return st.compute_standings(conn, sid, LAST_REGULAR_WEEK)


def _sync_seeds(conn, sid) -> bool:
    """Set the seeds from the final standings. True once both conferences have
    them. A conference's seeds stand from the moment its first draft begins."""
    have = seeds(conn, sid)
    fixed = {c for c in ("BLUE", "RED") if any(v["conf"] == c for v in have.values())
             and _started(conn, sid, FIRST_ROUND, c)}
    if len(fixed) == 2:
        return True
    stand = _final_standings(conn, sid)
    if any(t["ties"] for conf in stand.values() for t in conf):
        return bool(have)                              # a game he still has to decide
    final = {conf: _ordered(conn, sid, conf, stand[conf]) for conf in {"BLUE", "RED"} - fixed}
    if any(waiting for _, waiting in final.values()):
        return bool(have)
    for conf, (ranked, _) in final.items():
        want = [t["team_id"] for t in ranked]
        if want != [t for t, v in have.items() if v["conf"] == conf]:
            conn.execute("DELETE FROM playoff_seeds WHERE season_id=? AND conf=?", (sid, conf))
            conn.executemany("INSERT INTO playoff_seeds(season_id,team_id,conf,seed) VALUES (?,?,?,?)",
                             [(sid, t, conf, i) for i, t in enumerate(want, 1)])
    return True


def _super_bowl_order(conn, sid, a: int, b: int):
    """(first, second) to pick in the Super Bowl: better regular-season record;
    level, whoever won when they met; then conference record; then points in
    conference games. None when nothing separates them and the commissioner
    hasn't said."""
    from . import standings as st
    stand = _final_standings(conn, sid)
    row = {t["team_id"]: t for conf in stand.values() for t in conf}
    met = {a: 0, b: 0}
    for m in conn.execute(
            "SELECT ff_week, home_team_id h, away_team_id a FROM matchups WHERE season_id=? "
            "AND kind<>'PLAYOFF' AND home_team_id IN (?,?) AND away_team_id IN (?,?)", (sid, a, b, a, b)):
        w = _winner(conn, sid, m["ff_week"], m["h"], m["a"])
        if w:
            met[w] += 1
    key = lambda t: (-row[t]["wins"], -met[t], -row[t]["conf_wins"], -row[t]["conf_pf"])
    if key(a) != key(b):
        return tuple(sorted((a, b), key=key))
    picks = [t for t in _picks(conn, sid, "SB") if t in (a, b)]
    return (picks[0], b if picks[0] == a else a) if picks else None


# --- rounds ------------------------------------------------------------------

def matchups(conn, sid, ff_week) -> list[tuple[int, int]]:
    """A round's games, Blue's first and the top seed's first in each."""
    return [(r["home_team_id"], r["away_team_id"]) for r in conn.execute(
        "SELECT m.home_team_id, m.away_team_id FROM matchups m LEFT JOIN playoff_seeds s "
        "ON s.season_id=m.season_id AND s.team_id=m.home_team_id WHERE m.season_id=? AND m.ff_week=? "
        "AND m.kind='PLAYOFF' ORDER BY s.conf, s.seed, m.id", (sid, ff_week))]


def current_round(conn, sid) -> int | None:
    """The latest round whose matchups are known, or None before the playoffs."""
    r = conn.execute("SELECT MAX(ff_week) w FROM matchups WHERE season_id=? AND kind='PLAYOFF'",
                     (sid,)).fetchone()
    return r["w"]


def _winner(conn, sid, ff_week, home, away):
    pts = {r["team_id"]: r["computed_points"] for r in conn.execute(
        "SELECT team_id, computed_points FROM team_week_scores WHERE season_id=? AND ff_week=? "
        "AND team_id IN (?,?) AND computed_points IS NOT NULL", (sid, ff_week, home, away))}
    if home not in pts or away not in pts:
        return None
    if pts[home] != pts[away]:
        return home if pts[home] > pts[away] else away
    return tiebreak.decide(conn, sid, ff_week, home, away)["winner"]


def _winners(conn, sid, ff_week) -> list[int] | None:
    """Everyone through from a FINAL round, or None while any game is open."""
    games = matchups(conn, sid, ff_week)
    if not games or not progress.is_finalized(conn, sid, ff_week):
        return None
    won = [_winner(conn, sid, ff_week, h, a) for h, a in games]
    return None if None in won else won


def _by_pool(conn, sid, ff_week, games) -> dict[str, list[tuple[int, int]]]:
    """This round's games split by who drafts together."""
    if ff_week == SUPER_BOWL:
        return {"SB": games}
    sd = seeds(conn, sid)
    return {p: [g for g in games if sd.get(g[0], {}).get("conf") == p] for p in ("BLUE", "RED")}


def _expected(conn, sid, ff_week) -> list[tuple[int, int]] | None:
    """The matchups this round should have: in each conference the best seed
    left plays the lowest, Blue listed first."""
    sd = seeds(conn, sid)
    if ff_week == FIRST_ROUND:
        alive = [t for t, v in sd.items() if v["seed"] <= TEAMS_IN]
    else:
        alive = _winners(conn, sid, ff_week - 1)
        if alive is None:
            return None
    sides = {c: sorted((t for t in alive if sd[t]["conf"] == c), key=lambda t: sd[t]["seed"])
             for c in ("BLUE", "RED")}
    if ff_week == SUPER_BOWL:
        return [(sides["BLUE"][0], sides["RED"][0])]
    return [(s[i], s[-1 - i]) for s in sides.values() for i in range(len(s) // 2)]


def _started(conn, sid, ff_week, pool=None) -> bool:
    """Has anyone begun entering this round's draft, or posted a roster — in one
    conference, or (no pool) in any?"""
    drafted = {r["pool"] for r in conn.execute(
        "SELECT DISTINCT pool FROM playoff_draft WHERE season_id=? AND ff_week=?", (sid, ff_week))}
    teams = {r["team_id"] for r in conn.execute(
        "SELECT DISTINCT team_id FROM weekly_lineups WHERE season_id=? AND ff_week=?", (sid, ff_week))}
    if pool is None:
        return bool(drafted or teams)
    return pool in drafted or any(t in teams for g in
                                  _by_pool(conn, sid, ff_week, matchups(conn, sid, ff_week))[pool] for t in g)


def sync(conn, sid) -> None:
    """Bring the playoffs up to date with the scores. Safe to call any time; does
    nothing until Week 15 is final."""
    if not progress.is_finalized(conn, sid, LAST_REGULAR_WEEK) or not _sync_seeds(conn, sid):
        conn.commit()
        return
    for wk in ROUNDS:
        want = _expected(conn, sid, wk)
        want_by = _by_pool(conn, sid, wk, want or [])
        have_by = _by_pool(conn, sid, wk, matchups(conn, sid, wk))
        stuck = False
        for pool in pools(wk):
            if want_by[pool] == have_by[pool]:
                continue
            if _started(conn, sid, wk, pool):
                stuck = True                           # never move a game under a draft
                continue
            conn.executemany("DELETE FROM matchups WHERE season_id=? AND ff_week=? AND kind='PLAYOFF' "
                             "AND home_team_id=? AND away_team_id=?",
                             [(sid, wk, h, a) for h, a in have_by[pool]])
            conn.executemany("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                             "VALUES (?,?,'PLAYOFF',?,?)", [(sid, wk, h, a) for h, a in want_by[pool]])
        if want is None or stuck:
            break
    _crown(conn, sid)
    conn.commit()


AUTO_NOTE = "recorded by the site"


def _crown(conn, sid) -> None:
    """The Super Bowl's winner goes into the champions list. A row somebody
    entered by hand is left alone."""
    won = _winners(conn, sid, SUPER_BOWL)
    if not won:
        return
    (home, away), = matchups(conn, sid, SUPER_BOWL)
    names = _names(conn, sid)
    s = conn.execute("SELECT year, label FROM seasons WHERE id=?", (sid,)).fetchone()
    conn.execute(
        "INSERT INTO champions(year,label,team,runner_up,note) VALUES (?,?,?,?,?) "
        "ON CONFLICT(year) DO UPDATE SET team=excluded.team, runner_up=excluded.runner_up "
        "WHERE champions.note=excluded.note",
        (s["year"], s["label"], names[won[0]], names[away if won[0] == home else home], AUTO_NOTE))


def problems(conn, sid) -> list[dict]:
    """What only the commissioner can settle before the playoffs can move on."""
    if not progress.is_finalized(conn, sid, LAST_REGULAR_WEEK):
        return []
    out, names = [], _names(conn, sid)
    if not seeds(conn, sid):
        stand = _final_standings(conn, sid)
        if not any(t["ties"] for conf in stand.values() for t in conf):    # those have their own card
            for conf in ("BLUE", "RED"):
                _, w = _ordered(conn, sid, conf, stand[conf])
                if w:
                    out.append({"kind": "order", "pool": conf,
                                "title": f"Who gets the {POOL_LABEL[conf]} #{w['seed']} seed?",
                                "text": "These teams are level on record, head-to-head, conference record "
                                        "and conference points. The playoffs can't be set until you pick.",
                                "teams": [{"id": t, "name": names[t]} for t in w["teams"]]})
        return out
    for wk in ROUNDS:
        have = matchups(conn, sid, wk)
        if not have:
            break
        if wk == SUPER_BOWL and _super_bowl_order(conn, sid, *have[0]) is None:
            out.append({"kind": "order", "pool": "SB", "title": "Who picks first in the Super Bowl draft?",
                        "text": "These teams are level on record, head-to-head, conference record "
                                "and conference points.",
                        "teams": [{"id": t, "name": names[t]} for t in have[0]]})
        want_by = _by_pool(conn, sid, wk, _expected(conn, sid, wk) or [])
        for pool, games in _by_pool(conn, sid, wk, have).items():
            if want_by[pool] != games:
                label = NAMES[wk] if pool == "SB" else f"{POOL_LABEL[pool]} {NAMES[wk]}"
                out.append({"kind": "changed", "title": f"The {label} matchups have changed",
                            "text": "A score was corrected after this draft was started, and the results now "
                                    "give different matchups. Nothing has been moved. To use the new "
                                    "matchups, open the playoff draft and press Start over."})
    return out


def set_order(conn, sid, pool, team_id) -> None:
    """The commissioner puts one team ahead of the others it's level with."""
    if not any(p["kind"] == "order" and p["pool"] == pool and team_id in {t["id"] for t in p["teams"]}
               for p in problems(conn, sid)):
        raise RuleError("there's nothing to decide for that team")
    _set(conn, _pick_key(sid, pool), json.dumps(_picks(conn, sid, pool) + [team_id]))
    sync(conn, sid)


# --- the NFL's side of a round -----------------------------------------------

def _first_round_byes(reg_games, playing: set[str]) -> set[str]:
    """In each NFL conference, the best record among the teams NOT in the Wild
    Card games: the top seed has its conference's best record and is the only
    playoff team sitting out. reg_games: (home, away, home score, away score)."""
    rec: dict[str, list] = {}
    for h, a, hs, as_ in reg_games:
        for t, d in ((h, hs - as_), (a, as_ - hs)):
            r = rec.setdefault(t, [0.0, 0])
            r[0] += 1 if d > 0 else 0.5 if d == 0 else 0
            r[1] += 1
    out = set()
    for afc in (True, False):
        pct = {t: w / n for t, (w, n) in rec.items() if (t in AFC) == afc and t not in playing}
        if pct:
            out |= {t for t, p in pct.items() if p == max(pct.values())}
    return out


def store_nfl_byes(conn, sid, schedule) -> None:
    """Called with the season's NFL schedule whenever it's read: works out the
    first-round byes as soon as all six Wild Card games are listed."""
    wc = schedule[schedule["week"] == NFL_WEEK[FIRST_ROUND]]
    if len(wc) < NFL_GAMES[FIRST_ROUND]:
        return
    reg = schedule[(schedule["week"] < NFL_WEEK[FIRST_ROUND]) & schedule["home_score"].notna()]
    byes = _first_round_byes(list(zip(reg["home_team"], reg["away_team"], reg["home_score"],
                                      reg["away_score"])),
                             set(wc["home_team"]) | set(wc["away_team"]))
    _set(conn, progress.playoff_byes_key(sid), ",".join(sorted(byes)))


def nfl_teams_in(conn, sid, ff_week) -> tuple[set[str], set[str]] | None:
    """(NFL teams playing this round, teams still in it but on a bye), or None
    while the NFL's schedule for the round isn't complete."""
    rows = conn.execute("SELECT home_team, away_team FROM nfl_week_games WHERE season_id=? AND ff_week=?",
                        (sid, ff_week)).fetchall()
    if len(rows) < NFL_GAMES[ff_week]:
        return None
    return ({t for r in rows for t in (r["home_team"], r["away_team"])},
            progress.bye_teams(conn, sid, ff_week))


def refresh_schedule(conn, sid, ff_week) -> None:
    """Load the round's NFL games if they aren't on file yet, so the draft screen
    doesn't have to wait for the hourly run."""
    if nfl_teams_in(conn, sid, ff_week) is not None:
        return
    from . import runner
    runner.store_schedule(conn, sid, [ff_week])
    conn.commit()


# --- the draft ---------------------------------------------------------------

def _pool_teams(conn, sid, ff_week, pool) -> list[int]:
    """The teams drafting together, in pick order."""
    games = matchups(conn, sid, ff_week)
    if pool == "SB":
        if ff_week != SUPER_BOWL or not games:
            return []
        return list(_super_bowl_order(conn, sid, *games[0]) or games[0])
    if ff_week == SUPER_BOWL:
        return []
    sd = seeds(conn, sid)
    return sorted((t for g in games for t in g if sd[t]["conf"] == pool), key=lambda t: sd[t]["seed"])


def pools(ff_week) -> tuple[str, ...]:
    return ("SB",) if ff_week == SUPER_BOWL else ("BLUE", "RED")


def pool_of(conn, sid, ff_week, team_id) -> str | None:
    return next((p for p in pools(ff_week) if team_id in _pool_teams(conn, sid, ff_week, p)), None)


def _posted_key(sid, ff_week, pool) -> str:
    return f"playoff_posted:{sid}:{ff_week}:{pool}"


def is_posted(conn, sid, ff_week, pool) -> bool:
    return bool(_setting(conn, _posted_key(sid, ff_week, pool)))


def _entries(conn, sid, ff_week, pool) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM playoff_draft WHERE season_id=? AND ff_week=? AND pool=? ORDER BY id",
        (sid, ff_week, pool))]


def _kind(slot) -> str:
    return "PLAYER" if slot in repo.INDIVIDUAL_POS else "TEAM_UNIT"


def _label(conn, sid, slot, ref) -> str:
    """"Travis Kelce", or "LAR QB" for a team unit."""
    return display.unit(ref, slot) if _kind(slot) == "TEAM_UNIT" else repo._asset_label(conn, sid, "PLAYER", ref, slot)


def _keepable(conn, sid, ff_week, team_id) -> list[tuple[str, str]]:
    """(slot, ref) of the roster this team just played with."""
    if ff_week == SUPER_BOWL:
        return []
    if ff_week == FIRST_ROUND:
        return [(e["roster_slot"], e["asset_ref"]) for e in repo.current_roster(conn, team_id)]
    return [(r["roster_slot"], r["asset_ref"]) for r in conn.execute(
        "SELECT roster_slot, asset_ref FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=? "
        "ORDER BY CASE roster_slot WHEN 'C' THEN 0 WHEN 'K' THEN 1 WHEN 'DEF/ST' THEN 2 "
        "WHEN 'QB' THEN 3 WHEN 'RB' THEN 4 ELSE 5 END, id", (sid, team_id, ff_week - 1))]


def _on_clock(order, rows) -> tuple[int, int] | None:
    """(team up, draft round): whoever has made the fewest picks, best seed
    first. A full team is passed over; taking a pick back puts that team up
    again by itself."""
    size = {t: 0 for t in order}
    picks = {t: 0 for t in order}
    for r in rows:
        if r["team_id"] in size:
            size[r["team_id"]] += 1
            picks[r["team_id"]] += 0 if r["kept"] else 1
    left = [t for t in order if size[t] < ROSTER]
    if not left:
        return None
    up = min(left, key=lambda t: (picks[t], order.index(t)))
    return up, picks[up] + 1


def _check_open(conn, sid, ff_week, pool) -> list[int]:
    if not is_round(ff_week) or pool not in pools(ff_week):
        raise RuleError("there's no such playoff draft")
    order = _pool_teams(conn, sid, ff_week, pool)
    if not order:
        raise RuleError(f"the {week_name(ff_week)} matchups aren't set yet")
    if is_posted(conn, sid, ff_week, pool):
        raise RuleError("these rosters are posted — press Make a correction first")
    return order


def _check_position(conn, sid, slot, ref) -> None:
    """The ref has to be a real asset for that slot, never a typed-in guess."""
    if slot not in CAPS:
        raise RuleError(f"invalid position {slot!r}")
    if _kind(slot) == "TEAM_UNIT":
        if conn.execute("SELECT 1 FROM nfl_teams WHERE season_id=? AND abbr=?", (sid, ref)).fetchone():
            return
    else:
        p = conn.execute("SELECT position FROM nfl_players WHERE season_id=? AND gsis_id=?",
                         (sid, ref)).fetchone()
        if p and p["position"] in repo.POS_TO_NFL[slot]:
            return
    raise RuleError(f"that isn't a {slot} we know of")


def _add(conn, sid, ff_week, pool, team_id, slot, ref, kept, by) -> None:
    _check_position(conn, sid, slot, ref)
    rows = _entries(conn, sid, ff_week, pool)
    names = _names(conn, sid)
    label = _label(conn, sid, slot, ref)
    owner = next((r["team_id"] for r in rows if (r["roster_slot"], r["asset_ref"]) == (slot, ref)), None)
    if owner is not None:
        raise RuleError(f"{names[owner]} already has {label}")
    mine = [r for r in rows if r["team_id"] == team_id]
    if sum(r["roster_slot"] == slot for r in mine) >= CAPS[slot]:
        raise RuleError(f"{names[team_id]} already has {CAPS[slot]} {slot}" if CAPS[slot] > 1
                        else f"{names[team_id]}'s {slot} spot is full")
    conn.execute(
        "INSERT INTO playoff_draft(season_id,ff_week,pool,team_id,kept,roster_slot,asset_kind,asset_ref,"
        "unit_type,entered_by,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sid, ff_week, pool, team_id, int(kept), slot, _kind(slot), ref,
         slot if _kind(slot) == "TEAM_UNIT" else None, by, repo._now()))


def set_keepers(conn, sid, ff_week, team_id, keep: list[tuple[str, str]], by=None) -> None:
    """Replace one team's keepers. Closed once the conference's first pick is in:
    keepers are named before the draft starts."""
    pool = pool_of(conn, sid, ff_week, team_id)
    _check_open(conn, sid, ff_week, pool)
    if pool == "SB":
        raise RuleError("nobody is kept for the Super Bowl — both teams start clean")
    if any(not r["kept"] for r in _entries(conn, sid, ff_week, pool)):
        raise RuleError("the draft has started, so keepers can't change — take the picks back first")
    if len(keep) > MAX_KEEPERS:
        raise RuleError(f"a team can keep up to {MAX_KEEPERS} players")
    had = set(_keepable(conn, sid, ff_week, team_id))
    if any(tuple(k) not in had for k in keep):
        raise RuleError("a keeper has to come from the roster the team just played with")
    conn.execute("DELETE FROM playoff_draft WHERE season_id=? AND ff_week=? AND pool=? AND team_id=? "
                 "AND kept=1", (sid, ff_week, pool, team_id))
    try:
        for slot, ref in keep:
            _add(conn, sid, ff_week, pool, team_id, slot, ref, True, by)
    except RuleError:
        conn.rollback()
        raise
    conn.commit()


def pick(conn, sid, ff_week, pool, team_id, slot, ref, by=None) -> None:
    mine = repo._claim_lock(conn)
    try:
        order = _check_open(conn, sid, ff_week, pool)
        if team_id not in order:
            raise RuleError("that team isn't in this draft")
        if pool == "SB" and _super_bowl_order(conn, sid, *order) is None:
            raise RuleError("pick who goes first in the Super Bowl draft before entering it")
        _add(conn, sid, ff_week, pool, team_id, slot, ref, False, by)
    except RuleError:
        if mine:
            conn.rollback()
        raise
    conn.commit()


def remove_pick(conn, sid, ff_week, pool, entry_id) -> None:
    """Take a pick back; that team is then the one up. (Keepers are changed on
    the keepers step.)"""
    _check_open(conn, sid, ff_week, pool)
    if not conn.execute("DELETE FROM playoff_draft WHERE id=? AND season_id=? AND ff_week=? AND pool=? "
                        "AND kept=0", (entry_id, sid, ff_week, pool)).rowcount:
        raise RuleError("that pick isn't there any more")
    conn.commit()


def undo_pick(conn, sid, ff_week, pool) -> None:
    picks = [r for r in _entries(conn, sid, ff_week, pool) if not r["kept"]]
    if not picks:
        raise RuleError("there are no picks to take back")
    remove_pick(conn, sid, ff_week, pool, picks[-1]["id"])


def _next_round_started(conn, sid, ff_week) -> bool:
    return ff_week < SUPER_BOWL and _started(conn, sid, ff_week + 1)


def _moves_in(conn, sid, ff_week, teams) -> bool:
    marks = ",".join("?" * len(teams))
    return bool(conn.execute(f"SELECT 1 FROM transactions WHERE season_id=? AND ff_week=? AND reversed=0 "
                             f"AND team_id IN ({marks}) LIMIT 1", (sid, ff_week, *teams)).fetchone())


def _check_reopen(conn, sid, ff_week, pool) -> None:
    if _next_round_started(conn, sid, ff_week):
        raise RuleError(f"the {NAMES[ff_week + 1]} draft has already been started")
    if _moves_in(conn, sid, ff_week, _pool_teams(conn, sid, ff_week, pool)):
        raise RuleError("a transaction has been made since these were posted — reverse it first")


def reopen(conn, sid, ff_week, pool) -> None:
    """Unlock a posted draft to fix a mistake. The posted rosters keep showing
    until it's posted again."""
    if not is_posted(conn, sid, ff_week, pool):
        raise RuleError("these rosters aren't posted")
    _check_reopen(conn, sid, ff_week, pool)
    _set(conn, _posted_key(sid, ff_week, pool), None)
    conn.commit()


def start_over(conn, sid, ff_week, pool) -> None:
    """Throw this draft away, rosters and all."""
    if not is_round(ff_week) or pool not in pools(ff_week):
        raise RuleError("there's no such playoff draft")
    _check_reopen(conn, sid, ff_week, pool)
    if progress.is_finalized(conn, sid, ff_week):
        raise RuleError(f"the {NAMES[ff_week]} round has been played")
    teams = _pool_teams(conn, sid, ff_week, pool)
    conn.execute("DELETE FROM playoff_draft WHERE season_id=? AND ff_week=? AND pool=?", (sid, ff_week, pool))
    for t in teams:
        conn.execute("DELETE FROM weekly_lineups WHERE season_id=? AND ff_week=? AND team_id=?",
                     (sid, ff_week, t))
        conn.execute("DELETE FROM team_week_scores WHERE season_id=? AND ff_week=? AND team_id=?",
                     (sid, ff_week, t))
    _set(conn, _posted_key(sid, ff_week, pool), None)
    sync(conn, sid)


def rescore(conn, sid, ff_week) -> None:
    """New totals for a round whose games have begun."""
    from . import scoring
    if conn.execute("SELECT 1 FROM asset_week_scores WHERE season_id=? AND ff_week=? LIMIT 1",
                    (sid, ff_week)).fetchone():
        if not progress.is_finalized(conn, sid, ff_week):
            progress.mark_live(conn, sid, ff_week)     # a running total isn't a result
        scoring.score_team_week(conn, sid, ff_week)
    sync(conn, sid)


def post(conn, sid, ff_week, pool, by=None) -> None:
    """Show the rosters to everyone: each team's nine become its lineup."""
    order = _check_open(conn, sid, ff_week, pool)
    rows = _entries(conn, sid, ff_week, pool)
    names = _names(conn, sid)
    short = [names[t] for t in order if sum(r["team_id"] == t for r in rows) != ROSTER]
    if short:
        raise RuleError(f"not every roster is full yet: {', '.join(short)}")
    if _next_round_started(conn, sid, ff_week):
        raise RuleError(f"the {NAMES[ff_week + 1]} draft has already been started")
    now = repo._now()
    for t in order:
        conn.execute("DELETE FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=?",
                     (sid, t, ff_week))
        conn.executemany(
            "INSERT INTO weekly_lineups(season_id,team_id,ff_week,roster_slot,asset_kind,asset_ref,unit_type,"
            "is_rental,submitted_at,submitted_by) VALUES (?,?,?,?,?,?,?,0,?,?)",
            [(sid, t, ff_week, r["roster_slot"], r["asset_kind"], r["asset_ref"], r["unit_type"], now, by)
             for r in rows if r["team_id"] == t])
        repo.record_lineup(conn, sid, t, ff_week, "draft", by)
    _set(conn, _posted_key(sid, ff_week, pool), now)
    rescore(conn, sid, ff_week)


def kept(conn, sid, ff_week, team_id) -> set[tuple[str, str]]:
    return {(r["roster_slot"], r["asset_ref"]) for r in conn.execute(
        "SELECT roster_slot, asset_ref FROM playoff_draft WHERE season_id=? AND ff_week=? AND team_id=? "
        "AND kept=1", (sid, ff_week, team_id))}


def _assets(conn, sid, ff_week) -> tuple[list[dict], bool]:
    """Everyone who can be drafted: each RB, receiver and team unit on an NFL
    team still playing, first-round byes marked. (list, whether the NFL's
    schedule is known — until it is, every team is listed.)"""
    still = nfl_teams_in(conn, sid, ff_week)
    playing, byes = still or (set(), set())
    ok = lambda club: still is None or club in playing or club in byes
    out = [{"slot": slot, "ref": u["abbr"], "name": display.unit(u["abbr"], slot),
            "team": display.team(u["abbr"]), "bye": u["abbr"] in byes}
           for slot in ("C", "K", "DEF/ST", "QB")
           for u in conn.execute("SELECT abbr FROM nfl_teams WHERE season_id=? ORDER BY abbr", (sid,))
           if ok(u["abbr"])]
    out += [{"slot": "RB" if p["position"] == "RB" else "R", "ref": p["gsis_id"], "name": p["name"],
             "team": display.team(p["nfl_team_abbr"]), "bye": p["nfl_team_abbr"] in byes}
            for p in conn.execute(
                "SELECT gsis_id, name, position, nfl_team_abbr FROM nfl_players WHERE season_id=? "
                "AND position IN ('RB','WR','TE') AND nfl_team_abbr IS NOT NULL ORDER BY name", (sid,))
            if ok(p["nfl_team_abbr"])]
    return out, still is not None


def _describe(conn, sid, slot, ref, still) -> dict:
    club = repo._team_abbr_of_asset(conn, sid, _kind(slot), ref)
    playing, byes = still or (set(), set())
    return {"slot": slot, "ref": ref, "team": display.team(club),
            "name": _label(conn, sid, slot, ref),
            "bye": club in byes, "out": still is not None and club not in playing and club not in byes}


def draft_board(conn, sid, ff_week, pool) -> dict:
    """Everything the commissioner's draft screen shows for one draft."""
    still, sd, names = nfl_teams_in(conn, sid, ff_week), seeds(conn, sid), _names(conn, sid)
    order, rows = _pool_teams(conn, sid, ff_week, pool), _entries(conn, sid, ff_week, pool)
    up = _on_clock(order, rows)
    assets, known = _assets(conn, sid, ff_week)
    now_ = sorted(_rostered(conn, sid, ff_week, pool).items(), key=lambda x: list(CAPS).index(x[0][0]))
    return {
        "week": ff_week, "name": NAMES[ff_week], "pool": pool, "label": POOL_LABEL[pool],
        "pools": [{"pool": p, "label": POOL_LABEL[p], "posted": is_posted(conn, sid, ff_week, p)}
                  for p in pools(ff_week)],
        "posted": is_posted(conn, sid, ff_week, pool), "schedule_known": known,
        "caps": CAPS, "max_keepers": 0 if pool == "SB" else MAX_KEEPERS, "size": ROSTER,
        "up": up[0] if up else None, "round": up[1] if up else None,
        "order_undecided": pool == "SB" and bool(order) and _super_bowl_order(conn, sid, *order) is None,
        "teams": [{"id": t, "name": names[t], "seed": sd[t]["seed"], "conf": sd[t]["conf"],
                   "roster": [{"id": r["id"], "kept": bool(r["kept"]),
                               **_describe(conn, sid, r["roster_slot"], r["asset_ref"], still)}
                              for r in rows if r["team_id"] == t],
                   "had": [_describe(conn, sid, s, ref, still)
                           for s, ref in _keepable(conn, sid, ff_week, t)],
                   # the roster as it stands, moves included (the move screen)
                   "now": [_describe(conn, sid, s, ref, still)
                           for (s, ref), owner in now_ if owner == t]}
                  for t in order],
        "assets": assets}


# --- moves -------------------------------------------------------------------

def _rostered(conn, sid, ff_week, pool) -> dict[tuple[str, str], int]:
    teams = set(_pool_teams(conn, sid, ff_week, pool))
    return {(r["roster_slot"], r["asset_ref"]): r["team_id"] for r in conn.execute(
        "SELECT team_id, roster_slot, asset_ref FROM weekly_lineups WHERE season_id=? AND ff_week=? ORDER BY id",
        (sid, ff_week)) if r["team_id"] in teams}


class GameStarted(RuleError):
    """Refused only because a game has kicked off — the commissioner may still
    enter a move that was agreed before then."""


def move(conn, sid, ff_week, team_id, slot, out_ref, in_ref, by=None, agreed_before=False, now=None) -> int:
    """Drop one player for an available one, same position, for this round.
    Costs what any move does: a free one if the team has any of its five left,
    otherwise $2 (repo._log_tx). Returns the transaction id."""
    now = now or _dt.datetime.now(progress.ET)
    mine = repo._claim_lock(conn)
    try:
        pool = pool_of(conn, sid, ff_week, team_id) if is_round(ff_week) else None
        if pool is None:
            raise RuleError("that team isn't playing in this round")
        if not is_posted(conn, sid, ff_week, pool):
            raise RuleError("post the rosters first — until then, change the pick in the draft")
        if progress.is_finalized(conn, sid, ff_week) or _next_round_started(conn, sid, ff_week):
            raise RuleError(f"the {NAMES[ff_week]} round is over")
        _check_position(conn, sid, slot, in_ref)
        has = _rostered(conn, sid, ff_week, pool)
        label = lambda ref: _label(conn, sid, slot, ref)
        if has.get((slot, out_ref)) != team_id:
            raise RuleError(f"{label(out_ref)} isn't on this team's roster")
        if (slot, in_ref) in has:
            raise RuleError(f"{label(in_ref)} is on {_names(conn, sid)[has[(slot, in_ref)]]}")
        for ref in (out_ref, in_ref):
            ko = repo._kickoff_of(conn, sid, ff_week, _kind(slot), ref)
            if ko is not None and now >= ko and not agreed_before:
                raise GameStarted(f"{label(ref)}'s game has already started")
        conn.execute("UPDATE weekly_lineups SET asset_ref=? WHERE season_id=? AND team_id=? AND ff_week=? "
                     "AND roster_slot=? AND asset_ref=?", (in_ref, sid, team_id, ff_week, slot, out_ref))
        repo.record_lineup(conn, sid, team_id, ff_week, "trade", by)
    except RuleError:
        if mine:
            conn.rollback()
        raise
    tx = repo._log_tx(conn, sid, team_id, ff_week, "TRADE", slot, out_ref, in_ref, _kind(slot), entered_by=by)
    rescore(conn, sid, ff_week)
    return tx


def reverse_move(conn, tx) -> None:
    """Put the dropped player back (repo.reverse_transaction calls this; it marks
    the row reversed)."""
    sid, wk, team, slot = tx["season_id"], tx["ff_week"], tx["team_id"], tx["position"]
    if _next_round_started(conn, sid, wk):
        raise RuleError(f"the {NAMES[wk + 1]} draft has already been started, so this move has to stand")
    has = _rostered(conn, sid, wk, pool_of(conn, sid, wk, team))
    label = lambda ref: _label(conn, sid, slot, ref)
    if has.get((slot, tx["in_asset_ref"])) != team:
        raise RuleError(f"{label(tx['in_asset_ref'])} has been moved again since — reverse that move first")
    if (slot, tx["out_asset_ref"]) in has:
        raise RuleError(f"{label(tx['out_asset_ref'])} is on another roster now")
    conn.execute("UPDATE weekly_lineups SET asset_ref=? WHERE season_id=? AND team_id=? AND ff_week=? "
                 "AND roster_slot=? AND asset_ref=?",
                 (tx["out_asset_ref"], sid, team, wk, slot, tx["in_asset_ref"]))
    repo.record_lineup(conn, sid, team, wk, "reverse")


def ready_to_finalize(conn, sid, ff_week, n_games) -> bool:
    """A round can close only when the NFL has listed all its games and every
    team in it has its roster posted."""
    full = {r["team_id"] for r in conn.execute(
        "SELECT team_id FROM weekly_lineups WHERE season_id=? AND ff_week=? GROUP BY team_id "
        "HAVING COUNT(*)>=?", (sid, ff_week, ROSTER))}
    return (n_games >= NFL_GAMES[ff_week]
            and all(t in full for g in matchups(conn, sid, ff_week) for t in g))


def summary(conn, sid, lineup_week) -> dict | None:
    """What the page needs to know about the playoffs; None before round 1."""
    wk = current_round(conn, sid)
    if wk is None:
        return None
    return {"on": is_round(lineup_week), "round": wk, "name": NAMES[wk],
            "pools": [{"pool": p, "label": POOL_LABEL[p], "posted": is_posted(conn, sid, wk, p)}
                      for p in pools(wk)]}
