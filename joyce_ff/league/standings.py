"""
Matchups, standings (with the real tiebreaker chain), and the elimination pool.

All pure DB logic — no network — so it's fully testable.

Playoff seeding: top 8 per conference by overall record; tiebreak
head-to-head -> conference record -> points scored in conference games. Nothing
after that (commissioner, 2026-12-31): teams level on all three keep no
meaningful order, and he settles it.
"""

from __future__ import annotations

from datetime import datetime, timezone
from itertools import groupby

from ..schedule import rotation
from . import progress, tiebreak
# Re-exported: the runner and the tests reach these as standings.*.
from .progress import clear_live, live_weeks, mark_live  # noqa: F401


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- schedule materialization -------------------------------------------

def generate_matchups(conn, season_id: int) -> int:
    """Build the season's matchups from the Team# rotation. Requires every team
    to have team_number set. Regenerates (clears existing). Returns row count.

    Weeks 5-15 leave one team per conference without a conference opponent —
    the same Team # in both, the rotation's "bye". It isn't a bye: the Blue one
    plays the Red one (commissioner, 2026-10-22). That game is an INTERLEAGUE
    matchup like Weeks 1-4 — it counts in the overall W-L, not the conference
    record — and the scoreboard calls it the "crossover"."""
    teams = conn.execute(
        "SELECT t.id, t.team_number, c.code conf FROM teams t "
        "JOIN conferences c ON c.id=t.conference_id WHERE t.season_id=?", (season_id,)).fetchall()
    if any(t["team_number"] is None for t in teams):
        raise ValueError("all teams need a team_number before generating matchups")
    by_key = {(t["conf"], t["team_number"]): t["id"] for t in teams}

    conn.execute("DELETE FROM matchups WHERE season_id=?", (season_id,))
    n = 0
    for t in teams:
        for wk in range(1, rotation.NO_PLAY_WEEK):     # 1..15
            g = rotation.opponent(t["team_number"], t["conf"], wk)
            if g["kind"] == "bye":
                other = by_key.get(("RED" if t["conf"] == "BLUE" else "BLUE", t["team_number"]))
                if other is None:                      # no partner: a real bye
                    conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id) "
                                 "VALUES (?,?, 'BYE', ?)", (season_id, wk, t["id"]))
                    n += 1
                elif t["conf"] == "BLUE":              # once per pair, Blue listed first
                    conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                                 "VALUES (?,?, 'INTERLEAGUE', ?, ?)", (season_id, wk, t["id"], other))
                    n += 1
                continue
            opp_id = by_key[(g["opp_conf"], g["opp_team"])]
            if t["id"] < opp_id:                       # dedup unordered pair
                kind = "INTERLEAGUE" if g["kind"] == "interleague" else "CONFERENCE"
                conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                             "VALUES (?,?,?,?,?)", (season_id, wk, kind, t["id"], opp_id))
                n += 1
    conn.commit()
    return n


# --- records & standings -------------------------------------------------

def _blank(team) -> dict:
    return {"team_id": team["id"], "name": team["name"], "conf": team["conf"],
            "wins": 0, "losses": 0, "ties": 0, "conf_wins": 0, "conf_losses": 0,
            "pf": 0.0, "pa": 0.0,
            "conf_pf": 0.0}          # points in conference games only: the last tiebreaker


# A week still being played is flagged IN PROGRESS (progress.py): its running
# totals aren't results — a team up 40-12 at 4pm Sunday hasn't won anything.
# In such a week a matchup counts only once both teams are done (every
# starter's game locked, nothing left that could change the total); the
# Week-15 payout waits for the whole week.

def compute_standings(conn, season_id: int, through_week: int | None = None) -> dict:
    """The regular season only: playoff games are never part of a record.

    Return {'BLUE': [ranked team dicts], 'RED': [...]} with records, PF/PA,
    and playoff seed (1-based). Only games where both teams have a score count;
    in a week still being played, only matchups that are already decided.
    """
    teams = conn.execute(
        "SELECT t.id, t.name, c.code conf FROM teams t "
        "JOIN conferences c ON c.id=t.conference_id WHERE t.season_id=?", (season_id,)).fetchall()
    stats = {t["id"]: _blank(t) for t in teams}

    scores = {}   # (team_id, week) -> points
    for r in conn.execute("SELECT team_id, ff_week, computed_points FROM team_week_scores "
                          "WHERE season_id=? AND computed_points IS NOT NULL", (season_id,)):
        scores[(r["team_id"], r["ff_week"])] = r["computed_points"]

    live = live_weeks(conn, season_id)
    week_status: dict[int, dict] = {}
    results = []  # (winner_id, loser_id) for H2H, ties excluded
    q = "SELECT ff_week, kind, home_team_id, away_team_id FROM matchups WHERE season_id=? AND away_team_id IS NOT NULL AND kind<>'PLAYOFF'"
    for m in conn.execute(q, (season_id,)).fetchall():
        if through_week is not None and m["ff_week"] > through_week:
            continue
        h, a = m["home_team_id"], m["away_team_id"]
        if m["ff_week"] in live:
            s = week_status.get(m["ff_week"])
            if s is None:
                s = week_status[m["ff_week"]] = progress.statuses(conn, season_id, m["ff_week"])
            if not (s.get(h, {}).get("done") and s.get(a, {}).get("done")):
                continue
        hs, as_ = scores.get((h, m["ff_week"])), scores.get((a, m["ff_week"]))
        if hs is None or as_ is None:
            continue
        stats[h]["pf"] += hs; stats[h]["pa"] += as_
        stats[a]["pf"] += as_; stats[a]["pa"] += hs
        conf_game = m["kind"] == "CONFERENCE"
        if conf_game:                       # not Weeks 1-4, not the crossover
            stats[h]["conf_pf"] += hs; stats[a]["conf_pf"] += as_
        # A tie on points is broken by DEF/ST net yards allowed (tiebreak.py).
        # One only the commissioner can settle stays off both records until he
        # does — there are no ties in the W-L column.
        w = (h if hs > as_ else a) if hs != as_ else tiebreak.decide(
            conn, season_id, m["ff_week"], h, a)["winner"]
        if w is None:
            stats[h]["ties"] += 1; stats[a]["ties"] += 1       # undecided, not displayed
        else:
            l = a if w == h else h
            stats[w]["wins"] += 1; stats[l]["losses"] += 1
            if conf_game:
                stats[w]["conf_wins"] += 1; stats[l]["conf_losses"] += 1
            results.append((w, l))

    return {conf: _rank([s for s in stats.values() if s["conf"] == conf], results)
            for conf in ("BLUE", "RED")}


def _rank(teamstats: list[dict], results: list[tuple]) -> list[dict]:
    """Sort a conference by wins, breaking ties H2H -> conf record -> points in
    conference games (commissioner, 2026-12-31). Assigns 1-based seed."""
    teamstats.sort(key=lambda t: -t["wins"])
    ranked = []
    for _wins, grp in groupby(teamstats, key=lambda t: t["wins"]):
        grp = list(grp)
        if len(grp) > 1:
            ids = {t["team_id"] for t in grp}
            h2h = {tid: 0 for tid in ids}
            for w, l in results:
                if w in ids and l in ids:
                    h2h[w] += 1
            key = lambda t: (-h2h[t["team_id"]], -t["conf_wins"], -t["conf_pf"])
            grp.sort(key=key)
            for _, same in groupby(grp, key=key):       # level on everything: the commissioner's call
                same = list(same)
                for t in same:
                    t["level"] = len(same)
        ranked.extend(grp)
    for seed, t in enumerate(ranked, 1):
        t["seed"] = seed
        t["playoffs"] = seed <= 8
    return ranked


# --- elimination pool ----------------------------------------------------

def run_elimination(conn, season_id: int, ff_week: int) -> list[int]:
    """Eliminate the lowest-scoring team(s) AMONG SURVIVORS this week. Per the
    commissioner: a tie for the lowest score eliminates ALL tied teams (no
    tiebreak). Returns the list of eliminated team_ids (empty if none scored).

    Idempotent: if elimination already happened this week, return those ids.
    The pool ends with Week 15; a playoff round eliminates nobody."""
    if ff_week > FINAL_WEEK:
        return []
    already = [r["id"] for r in conn.execute(
        "SELECT id FROM teams WHERE season_id=? AND eliminated_ff_week=?",
        (season_id, ff_week))]
    if already:
        return already
    rows = conn.execute(
        "SELECT tw.team_id, tw.computed_points FROM team_week_scores tw "
        "JOIN teams t ON t.id=tw.team_id "
        "WHERE tw.season_id=? AND tw.ff_week=? AND t.alive=1 AND tw.computed_points IS NOT NULL",
        (season_id, ff_week)).fetchall()
    if not rows:
        return []
    low = min(r["computed_points"] for r in rows)
    tied = [r["team_id"] for r in rows if r["computed_points"] == low]
    conn.executemany("UPDATE teams SET alive=0, eliminated_ff_week=? WHERE id=?",
                     [(ff_week, tid) for tid in tied])
    conn.commit()
    return tied


def try_early_elimination(conn, season_id: int, ff_week: int, now=None) -> list[int]:
    """Eliminate this week's lowest scorer(s) before the week is over, once the
    result is certain. Returns the eliminated team_ids ([] if not certain yet,
    or already decided this week).

    Safe because no slot in this league scores negative: points from a locked
    game can't be taken away, so every team's locked total is the least it can
    finish with. Team X is out when
      * X is done (every starter's game locked, nothing left that could change), and
      * every other survivor has already locked in MORE than X — running totals
        from games still going don't count, since a defense's points can drop
        mid-game as the other team scores.
    A survivor with exactly X's score locked in and players left could finish
    tied (a tie for lowest eliminates everyone tied) or above, so that waits.
    A team with no lineup, or a commissioner-overridden total, also waits: the
    final run settles those."""
    if ff_week > FINAL_WEEK:
        return []
    if conn.execute("SELECT 1 FROM teams WHERE season_id=? AND eliminated_ff_week=?",
                    (season_id, ff_week)).fetchone():
        return []
    alive = [r["id"] for r in conn.execute(
        "SELECT id FROM teams WHERE season_id=? AND alive=1", (season_id,))]
    s = progress.statuses(conn, season_id, ff_week, now=now)
    if not alive or any(t not in s or not s[t]["has_lineup"] or s[t]["adjusted"] for t in alive):
        return []
    done = {t: s[t]["floor"] for t in alive if s[t]["done"]}
    if not done:
        return []
    low = min(done.values())
    if any(t not in done and s[t]["floor"] <= low for t in alive):
        return []
    tied = [t for t, pts in done.items() if pts == low]
    conn.executemany("UPDATE teams SET alive=0, eliminated_ff_week=? WHERE id=?",
                     [(ff_week, t) for t in tied])
    conn.commit()
    return tied


FINAL_WEEK = 15                 # 15-game season; the pool pays out after wk 15
TOP_PRIZE_CENTS = 10000         # $100 to the top score (split if tied)
SURVIVOR_PRIZE_CENTS = 1000     # $10 to every other surviving team


def final_payout(conn, season_id: int, final_week: int = FINAL_WEEK) -> dict | None:
    """Elimination-pool payout after the final week. The lowest scorer(s) are
    already eliminated for that week (run_elimination); among the survivors the
    top score splits $100 and every other survivor gets $10. Returns None until
    the final week is scored — and while it's still being played, since a
    running total mid-Sunday would show someone winning $100 they may not."""
    if final_week in live_weeks(conn, season_id):
        return None
    rows = conn.execute(
        "SELECT t.id, t.name, t.alive, tw.computed_points pts "
        "FROM teams t JOIN team_week_scores tw ON tw.season_id=t.season_id "
        "AND tw.team_id=t.id AND tw.ff_week=? "
        "WHERE t.season_id=? AND (t.alive=1 OR t.eliminated_ff_week=?) "
        "AND tw.computed_points IS NOT NULL",
        (final_week, season_id, final_week)).fetchall()
    if not rows:
        return None
    top = max(r["pts"] for r in rows)
    survivors = [r for r in rows if r["alive"]]          # remaining after wk-15 cut
    winners = [r for r in survivors if r["pts"] == top]
    others = [r for r in survivors if r["pts"] != top]
    per_winner = TOP_PRIZE_CENTS // len(winners) if winners else 0
    return {"final_week": final_week, "top_points": top,
            "winners": [{"team_id": r["id"], "name": r["name"], "points": r["pts"],
                         "cents": per_winner} for r in winners],
            "others": [{"team_id": r["id"], "name": r["name"], "points": r["pts"],
                        "cents": SURVIVOR_PRIZE_CENTS}
                       for r in sorted(others, key=lambda r: (-r["pts"], r["name"]))]}


HIGH_SCORE_WEEKS = rotation.CONFERENCE_WEEKS      # Weeks 5-15, no playoff weeks
HIGH_SCORE_CENTS = 1000                           # $10 per conference per week


def weekly_high_scores(conn, season_id: int) -> list[dict]:
    """The week's top score in each conference, Weeks 5-15, $10 each — a tie
    splits it (commissioner, 2026-10-22). Every team counts for its own
    conference, the crossover teams included.

    Only a FINISHED week pays (progress.is_finalized), and it is worked out from
    the scores as they stand, never stored: a stat correction that changes the
    leader moves the $10 with it, as the commissioner wants. A split that
    doesn't come out even ($10 three ways) pays whole cents, $3.33 each.
    [{"week", "BLUE": {"points", "winners": [{"team_id", "name", "cents"}]}, "RED": {...}}]"""
    teams = {r["id"]: (r["name"], r["conf"]) for r in conn.execute(
        "SELECT t.id, t.name, c.code conf FROM teams t JOIN conferences c ON c.id=t.conference_id "
        "WHERE t.season_id=?", (season_id,))}
    out = []
    for wk in HIGH_SCORE_WEEKS:
        if not progress.is_finalized(conn, season_id, wk):
            continue
        by_conf: dict[str, list] = {"BLUE": [], "RED": []}
        for r in conn.execute("SELECT team_id, computed_points p FROM team_week_scores "
                              "WHERE season_id=? AND ff_week=? AND computed_points IS NOT NULL",
                              (season_id, wk)):
            if r["team_id"] in teams:
                name, conf = teams[r["team_id"]]
                by_conf.setdefault(conf, []).append((r["p"], name, r["team_id"]))
        row = {"week": wk}
        for conf, scores in by_conf.items():
            if not scores:
                row[conf] = None
                continue
            top = max(p for p, _, _ in scores)
            winners = sorted((name, tid) for p, name, tid in scores if p == top)
            row[conf] = {"points": top, "winners": [
                {"team_id": tid, "name": name, "cents": HIGH_SCORE_CENTS // len(winners)}
                for name, tid in winners]}
        out.append(row)
    return out


def team_high_scores(highs: list[dict], team_id: int) -> list[dict]:
    """This team's weekly high scores: [{"week", "cents", "tie"}]."""
    out = []
    for h in highs:
        for conf in ("BLUE", "RED"):
            for w in (h.get(conf) or {}).get("winners", []):
                if w["team_id"] == team_id:
                    out.append({"week": h["week"], "cents": w["cents"],
                                "tie": len(h[conf]["winners"]) > 1})
    return out


def team_winnings_cents(conn, season_id: int, team_id: int,
                        final_week: int = FINAL_WEEK) -> int:
    """What this team is owed from the elimination-pool payout (0 if none)."""
    po = final_payout(conn, season_id, final_week)
    if not po:
        return 0
    for e in po["winners"] + po["others"]:
        if e["team_id"] == team_id:
            return e["cents"]
    return 0


def pool_status(conn, season_id: int) -> dict:
    alive, dead = [], []
    for r in conn.execute("SELECT name, alive, eliminated_ff_week FROM teams WHERE season_id=? "
                          "ORDER BY eliminated_ff_week, name", (season_id,)):
        (alive if r["alive"] else dead).append(
            {"name": r["name"], "eliminated_ff_week": r["eliminated_ff_week"]})
    return {"alive": alive, "eliminated": dead}
