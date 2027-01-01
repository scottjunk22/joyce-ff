"""
Repository layer: the operations on the league DB that ENFORCE the rules.

Every rule violation raises RuleError with a manager-friendly message, so the
web layer can just surface it. Nothing here trusts its caller — ownership,
availability, byes, and lineup legality are all re-checked against the DB.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..scoring import rules

INDIVIDUAL_POS = {"RB", "R"}
UNIT_POS = {"QB", "K", "DEF/ST", "C"}
POS_TO_NFL = {"RB": ("RB",), "R": ("WR", "TE")}   # R = WR + TE
FEE_CENTS = 200          # per transaction, once the free ones are used up
ENTRY_FEE_CENTS = 8000   # $80 season entry fee, owed by every team
ENTRY_DUE_EXEMPT = {"mooners"}   # the commissioner's own team: never reminded
ENTRY_DUE_FROM_WEEK = 14         # reminders start here, every season (Scott)
FREE_TRADES = 5          # trades + opens combined that are free (in the entry fee)
CLOSING_WEEK = 15        # last regular-season week: moves close early (_closing_week_check)

# Legal weekly skill compositions -> required bye condition (or None).
#   (nRB, nR): the count of started RB and R
LEGAL_SKILL = {
    (2, 3): None,               # standard
    (3, 2): "recv_bye",         # 3rd RB allowed if >=2 receivers on bye
    (1, 4): "rb_bye",           # 4th R allowed if >=2 RBs on bye
}


class RuleError(Exception):
    """A league-rule violation, safe to show the manager."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _kind_for(position: str) -> str:
    return "PLAYER" if position in INDIVIDUAL_POS else "TEAM_UNIT"


def _team_conf(conn, team_id: int) -> int:
    row = conn.execute("SELECT conference_id FROM teams WHERE id=?", (team_id,)).fetchone()
    if not row:
        raise RuleError("unknown team")
    return row["conference_id"]


# --- rosters & availability ---------------------------------------------

def current_roster(conn, team_id: int) -> list[dict]:
    # Group by canonical slot order (C, K, DEF/ST, QB, RB, R) so a newly
    # traded/opened player sits with its position instead of at the bottom.
    return [dict(r) for r in conn.execute(
        "SELECT * FROM roster_entries WHERE team_id=? AND released_ff_week IS NULL "
        "ORDER BY CASE roster_slot WHEN 'C' THEN 0 WHEN 'K' THEN 1 WHEN 'DEF/ST' THEN 2 "
        "WHEN 'QB' THEN 3 WHEN 'RB' THEN 4 WHEN 'R' THEN 5 ELSE 6 END, "
        "COALESCE(slot_order, id)",
        (team_id,))]


def _owned_refs(conn, season_id, conf_id, asset_kind, unit_type=None) -> set[str]:
    q = ("SELECT re.asset_ref FROM roster_entries re JOIN teams t ON t.id=re.team_id "
         "WHERE re.season_id=? AND t.conference_id=? AND re.released_ff_week IS NULL "
         "AND re.asset_kind=?")
    params = [season_id, conf_id, asset_kind]
    if unit_type is not None:
        q += " AND re.unit_type=?"
        params.append(unit_type)
    return {r["asset_ref"] for r in conn.execute(q, params)}


def available_players(conn, season_id, conf_id, position) -> list[dict]:
    """NFL players of a position not owned in this conference, alphabetical."""
    positions = POS_TO_NFL[position]
    owned = _owned_refs(conn, season_id, conf_id, "PLAYER")
    rows = conn.execute(
        f"SELECT gsis_id, name, position, nfl_team_abbr FROM nfl_players "
        f"WHERE season_id=? AND position IN ({','.join('?' * len(positions))}) "
        f"ORDER BY name", (season_id, *positions))
    return [dict(r) for r in rows if r["gsis_id"] not in owned]


def available_units(conn, season_id, conf_id, unit_type) -> list[dict]:
    owned = _owned_refs(conn, season_id, conf_id, "TEAM_UNIT", unit_type)
    rows = conn.execute("SELECT abbr, name FROM nfl_teams WHERE season_id=? ORDER BY name",
                        (season_id,))
    return [dict(r) for r in rows if r["abbr"] not in owned]


def _bye_week_of(conn, season_id, abbr) -> int | None:
    r = conn.execute("SELECT bye_ff_week FROM nfl_teams WHERE season_id=? AND abbr=?",
                     (season_id, abbr)).fetchone()
    return r["bye_ff_week"] if r else None


def _team_abbr_of_asset(conn, season_id, asset_kind, asset_ref) -> str | None:
    if asset_kind == "TEAM_UNIT":
        return asset_ref
    r = conn.execute("SELECT nfl_team_abbr FROM nfl_players WHERE season_id=? AND gsis_id=?",
                     (season_id, asset_ref)).fetchone()
    return r["nfl_team_abbr"] if r else None


def is_on_bye(conn, season_id, asset_kind, asset_ref, ff_week) -> bool:
    abbr = _team_abbr_of_asset(conn, season_id, asset_kind, asset_ref)
    return abbr is not None and _bye_week_of(conn, season_id, abbr) == ff_week


def _find_on_roster(conn, team_id, position, asset_ref):
    for e in current_roster(conn, team_id):
        if e["asset_ref"] == asset_ref and e["roster_slot"] == position:
            return e
    return None


def _owner_of(conn, season_id, conf_id, position, asset_ref):
    """The team in this conference holding that asset right now, or None. A team
    unit's ref is just the club (BAL), so the slot has to match too — BAL's coach
    and BAL's QB room are different assets with the same ref."""
    kind = _kind_for(position)
    return conn.execute(
        "SELECT t.id tid, t.name tname FROM roster_entries r JOIN teams t ON t.id=r.team_id "
        "WHERE r.season_id=? AND t.conference_id=? AND r.asset_ref=? AND r.asset_kind=? "
        "AND r.released_ff_week IS NULL AND (?='PLAYER' OR r.roster_slot=?) LIMIT 1",
        (season_id, conf_id, asset_ref, kind, kind, position)).fetchone()


def _took_when(conn, season_id, team_id, position, asset_ref) -> str | None:
    """When that team picked him up, Central, or None if he was drafted (a draft
    pick isn't a transaction, so there's nothing to point at)."""
    r = conn.execute(
        "SELECT created_at FROM transactions WHERE season_id=? AND team_id=? AND position=? "
        "AND in_asset_ref=? AND reversed=0 ORDER BY id DESC LIMIT 1",
        (season_id, team_id, position, asset_ref)).fetchone()
    try:
        return _ct_when(datetime.fromisoformat(r["created_at"])) if r else None
    except (TypeError, ValueError):
        return None


def _rental_kicked_off(conn, season_id, ff_week, position, ref, now=None) -> bool:
    """Has the rented man's game in his rental week kicked off? From then on a
    rival who trades for him can't start him that week anyway (kickoff lock), so
    the rental no longer stands in the way of a trade. No game on record: not
    kicked off — the stricter reading."""
    kickoff = _kickoff_of(conn, season_id, ff_week, _kind_for(position), ref)
    return kickoff is not None and (now or datetime.now(timezone.utc)) >= kickoff


def rented_in_conference(conn, season_id, conf_id, position, from_week, exclude_team=None,
                         now=None) -> dict:
    """{asset_ref: {"team", "team_id", "week"}} — everything at this position on
    an Open by a team in this conference for `from_week` or later whose game in
    that week hasn't kicked off yet, the earliest such week each. These are the
    ones the move screen greys out (_assert_not_rented says why)."""
    out = {}
    for r in conn.execute(
            "SELECT tr.in_asset_ref ref, tr.team_id, t.name tname, tr.ff_week FROM transactions tr "
            "JOIN teams t ON t.id=tr.team_id WHERE tr.season_id=? AND t.conference_id=? "
            "AND tr.type='OPEN' AND tr.reversed=0 AND tr.replaced_by IS NULL AND tr.position=? "
            "AND tr.ff_week>=? "
            "ORDER BY tr.ff_week, tr.id", (season_id, conf_id, position, from_week)):
        if (r["team_id"] != exclude_team and r["ref"] not in out
                and not _rental_kicked_off(conn, season_id, r["ff_week"], position, r["ref"], now)):
            out[r["ref"]] = {"team": r["tname"], "team_id": r["team_id"], "week": r["ff_week"]}
    return out


def _assert_not_rented(conn, season_id, conf_id, position, asset_ref, team_id, ff_week, permanent,
                       now=None):
    """A player (or unit) on an Open belongs to the team renting him for that
    week, in that conference — nobody else may Open him that week, or trade for
    him while the rental is still to come (commissioner, 2026-10-18). Before
    this an Open took nobody off the board: in Week 4 Swerski's rented NE's
    DEF/ST and TallBoys then traded for it; TTS rented IND's and Barn Burners
    traded for it — and both pairs started the same defense. (Those two were
    left to stand.)

    permanent: a TRADE, which keeps him for every week from ff_week on, so any
    rental in ff_week or later blocks it — but only until his game in that
    rental week KICKS OFF (Scott, 2026-10-18). After kickoff the new owner
    couldn't start him that week anyway, so there's no clash; before it (a
    Monday-night player traded for on Monday afternoon) both teams could start
    him. Same as Opens on a Monday for the next week, which never waited for
    Tuesday. An OPEN only clashes with a rental for the same week. The other
    conference is a separate pool and is never affected. Trading for a player
    you are renting yourself is fine; Opening him a second time is not."""
    kind = _kind_for(position)
    week_test = "tr.ff_week>=?" if permanent else "tr.ff_week=?"
    for r in conn.execute(
            "SELECT tr.team_id, t.name tname, tr.ff_week FROM transactions tr "
            "JOIN teams t ON t.id=tr.team_id WHERE tr.season_id=? AND t.conference_id=? "
            f"AND tr.type='OPEN' AND tr.reversed=0 AND tr.replaced_by IS NULL AND tr.position=? "
            f"AND tr.in_asset_ref=? AND {week_test} "
            "ORDER BY tr.ff_week, tr.id", (season_id, conf_id, position, asset_ref, ff_week)):
        who = _asset_label(conn, season_id, kind, asset_ref, position)
        if r["team_id"] == team_id:
            if permanent:
                continue                     # making your own rental permanent
            raise RuleError(f"You already have {who} on an Open for Week {r['ff_week']}")
        if permanent:
            if _rental_kicked_off(conn, season_id, r["ff_week"], position, asset_ref, now):
                continue                     # his rental week's game has begun: no clash left
            kickoff = _kickoff_of(conn, season_id, r["ff_week"], kind, asset_ref)
            he, his = ("he", "his") if kind == "PLAYER" else ("it", "its")
            when = f" ({_ct_when(kickoff)})" if kickoff else ""
            raise RuleError(f"{r['tname']} has {who} on an Open for Week {r['ff_week']} — {he} can be "
                            f"traded for once {his} Week {r['ff_week']} game kicks off{when}")
        free = "he's" if kind == "PLAYER" else "it's"
        raise RuleError(f"{r['tname']} has {who} on an Open for Week {r['ff_week']} — "
                        f"{free} available again from Week {r['ff_week'] + 1}")


def _assert_available(conn, season_id, conf_id, position, asset_ref, team_id=None,
                      ff_week=None, permanent=True, now=None):
    """He's free in this conference — checked again here, against the database,
    because the list a manager is looking at is a photograph of when his screen
    loaded. Two guys can pick the same player on a Sunday morning; the second
    one to press confirm gets told who beat him to it, not "not available"
    (Scott, 2026-09-18). With ff_week, someone else's Open counts as taken too
    (_assert_not_rented): permanent=True for a Trade, False for an Open."""
    if position in INDIVIDUAL_POS:
        refs = {p["gsis_id"] for p in available_players(conn, season_id, conf_id, position)}
    else:
        refs = {u["abbr"] for u in available_units(conn, season_id, conf_id, position)}
    if asset_ref in refs:
        if ff_week is not None:
            _assert_not_rented(conn, season_id, conf_id, position, asset_ref, team_id, ff_week,
                               permanent, now)
        return
    kind = _kind_for(position)
    who = _asset_label(conn, season_id, kind, asset_ref, position)
    gone = " — he's no longer available" if kind == "PLAYER" else " — no longer available"
    owner = _owner_of(conn, season_id, conf_id, position, asset_ref)
    if not owner:
        # Shouldn't happen: an unowned asset is in the list. Say only what we know.
        raise RuleError("that didn't go through — this screen was out of date")
    if team_id is not None and owner["tid"] == team_id:
        # Nearly always a double-tap on a phone: the first press worked.
        raise RuleError(f"{who} is already on your roster")
    when = _took_when(conn, season_id, owner["tid"], position, asset_ref)
    raise RuleError(f"{owner['tname']} took {who} {when}{gone}" if when
                    else f"{owner['tname']} has {who}{gone}")


def _claim_lock(conn) -> bool:
    """Take SQLite's write lock before checking whether an asset is free, so two
    managers confirming at the same instant can't both pass the check and both
    end up owning him. Returns whether we opened the transaction (the caller
    rolls back only what it started)."""
    if conn.in_transaction:
        return False
    conn.execute("BEGIN IMMEDIATE")
    return True


# --- transactions --------------------------------------------------------

def _asset_label(conn, season_id, kind, ref, position) -> str:
    if kind == "PLAYER":
        p = conn.execute("SELECT name FROM nfl_players WHERE season_id=? AND gsis_id=?",
                         (season_id, ref)).fetchone()
        return p["name"] if p else ref
    return f"{ref} {position}"


def played_before_trade(conn, season_id, ff_week, kind, ref, traded_at) -> bool:
    """Had this asset's game for the week kicked off by the time of the trade?

    The "can't start until next week" rule is about the moment of the TRADE:
    the man traded away had already played, so he keeps the week. Asking
    whether his game has started NOW gets it wrong for every trade made
    before kickoff — the replacement looked blocked the instant the traded-away
    man's game began, days later (Scott, 2026-09-27: Eddy's Pats NYJ->SF DEF/ST
    on Thursday, blocked from Sunday noon). No kickoff on record, or a
    timestamp that won't parse: not blocked — nothing proves he had played."""
    kickoff = _kickoff_of(conn, season_id, ff_week, kind, ref)
    try:
        return kickoff is not None and kickoff <= datetime.fromisoformat(traded_at)
    except (TypeError, ValueError):
        return False


def _kickoff_of(conn, season_id, ff_week, kind, ref):
    """When this asset's game for the week kicks off, or None (a bye, or no
    kickoff on record)."""
    club = ref if kind == "TEAM_UNIT" else (conn.execute(
        "SELECT nfl_team_abbr FROM nfl_players WHERE season_id=? AND gsis_id=?",
        (season_id, ref)).fetchone() or {"nfl_team_abbr": None})["nfl_team_abbr"]
    if not club:
        return None
    row = conn.execute("SELECT kickoff FROM nfl_week_games WHERE season_id=? AND ff_week=? "
                       "AND (home_team=? OR away_team=?) AND kickoff IS NOT NULL",
                       (season_id, ff_week, club, club)).fetchone()
    try:
        return datetime.fromisoformat(row["kickoff"]) if row else None
    except (TypeError, ValueError):
        return None


def _joined(conn, team_id, position, ref, by):
    """When the man traded away at `by` had come onto this roster — the start of
    the stint that trade ended. None when it can't be told; the caller then
    takes him to have been here all along."""
    row = conn.execute(
        "SELECT MAX(created_at) c FROM roster_entries WHERE team_id=? AND roster_slot=? "
        "AND asset_ref=? AND created_at<=?", (team_id, position, ref, by)).fetchone()
    try:
        return datetime.fromisoformat(row["c"])
    except (TypeError, ValueError):
        return None


def waiting_for_next_week(conn, season_id, team_id, ff_week) -> dict:
    """{(position, ref): {"by": (kind, ref), "for": (kind, ref)}} — the players
    on this roster who can't start until next week because of a trade: `by` is
    the man whose game used the roster spot, `for` the man this one was
    actually traded for (the same man unless there was a chain of trades).

    The rule is about the ROSTER SPOT, not the single trade (Scott, 2026-10-04):

      * a spot is USED for the week once a player in it was on the roster when
        his own game kicked off — starting or on the bench, since either way
        the team had him to choose from;
      * whoever comes into a used spot waits until next week, and so does
        whoever is traded for HIM, however many trades follow;
      * a player picked up AFTER his game kicked off was never the team's to
        start, so he doesn't use the spot — trading him on is a redo, the same
        as trading the original man straight for the last one.

    Judging each trade alone ("had the man traded away already played?") got
    both ends wrong. It blocked the redo: TallBoys took Judkins during his
    Thursday game, swapped him back out on Sunday morning and couldn't start the
    man who came in. And it let a second trade launder a used spot: start St.
    Brown on Thursday, trade him for Parkinson (waits), trade Parkinson for
    Downs before Parkinson's game — Downs started, a fifth receiver.

    The time a man joined comes from his roster entry; when it can't be read
    he is taken to have been here all along, which is the stricter reading."""
    spots = {}                       # (position, who holds the spot now) -> why he waits
    for t in conn.execute(
            "SELECT position, out_asset_kind, out_asset_ref, in_asset_ref, created_at "
            "FROM transactions WHERE season_id=? AND team_id=? AND ff_week=? "
            "AND type='TRADE' AND reversed=0 ORDER BY id",
            (season_id, team_id, ff_week)):
        position, out = t["position"], (t["out_asset_kind"], t["out_asset_ref"])
        used_by = (spots.pop((position, out[1]), None) or {}).get("by")
        if used_by is None:
            kickoff = _kickoff_of(conn, season_id, ff_week, *out)
            try:
                left = datetime.fromisoformat(t["created_at"])
                joined = _joined(conn, team_id, position, out[1], t["created_at"])
                if kickoff is not None and kickoff <= left and (joined is None or joined <= kickoff):
                    used_by = out
            except (TypeError, ValueError):
                pass                 # no usable time on the trade: nothing proves he had played
        spots[(position, t["in_asset_ref"])] = {"by": used_by, "for": out}
    return {who: why for who, why in spots.items() if why["by"]}


_NAME_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}
_NAME_PARTICLES = {"st", "van", "von", "de", "del", "la", "le", "da", "di"}


def short_name(full) -> str:
    """A player's last name, as a phone-width sentence has room for:
    "Amon-Ra St. Brown" -> "St. Brown", "Marvin Harrison Jr." -> "Harrison"."""
    parts = [p for p in str(full or "").split() if p.rstrip(".").upper() not in _NAME_SUFFIXES]
    if len(parts) > 2 and parts[-2].rstrip(".").lower() in _NAME_PARTICLES:
        return " ".join(parts[-2:])
    return parts[-1] if parts else str(full or "")


def _is_last_week(conn, season_id, ff_week) -> bool:
    last = conn.execute("SELECT MAX(ff_week) m FROM matchups WHERE season_id=? "
                        "AND kind<>'NO_PLAY'", (season_id,)).fetchone()["m"]
    return last is not None and ff_week >= last


def waiting_head(conn, season_id, ff_week, who) -> str:
    """"Colby Parkinson can't start until Week 3" — or, in the season's last
    week, where there is no next week to send him to, "...can't start in Week 15"."""
    if _is_last_week(conn, season_id, ff_week):
        return f"{who} can't start in Week {ff_week}"
    return f"{who} can't start until Week {ff_week + 1}"


def waiting_reason(conn, season_id, team_id, ff_week, position, why, name=None) -> str:
    """Why a man traded into a used roster spot has to wait — the half of the
    sentence after the dash. The trade's pop-up and the NEXT WEEK chip in Set
    Lineup both say exactly this (Scott, 2026-10-04).

    `why` is one value from waiting_for_next_week. What it says turns on the
    man whose game used the spot:
      * he STARTED (still in the week's lineup): he keeps the week — the
        wording managers already know;
      * he was BENCHED: say so, since a player who scored nothing for the
        team is otherwise a puzzling reason. Last names, to stay one sentence
        on a phone;
      * neither can be told (no lineup that week, or a team unit, which is
        never benched): just that his game had kicked off.
    After a chain of trades it first names the man this one was traded for."""
    name = name or (lambda kind, ref: _asset_label(conn, season_id, kind, ref, position))
    lineup = {(r["roster_slot"], r["asset_ref"]) for r in conn.execute(
        "SELECT roster_slot, asset_ref FROM weekly_lineups "
        "WHERE season_id=? AND team_id=? AND ff_week=? AND is_rental=0",
        (season_id, team_id, ff_week))}
    by, was_for = why["by"], why["for"]
    benched = bool(lineup) and by[0] == "PLAYER" and (position, by[1]) not in lineup
    said = (lambda a: short_name(name(*a))) if benched else (lambda a: name(*a))
    chain = by != was_for
    if (position, by[1]) in lineup:
        keeps = "the week" if _is_last_week(conn, season_id, ff_week) else f"Week {ff_week}"
        reason = f"{said(by)}'s game had kicked off, so {said(by)} keeps {keeps}."
        if not chain:
            return "you traded for him after " + reason
    elif benched:
        reason = f"{said(by)} was on your bench when his game kicked off."
    else:
        reason = f"{said(by)}'s game had already kicked off."
    if chain:
        return f"you traded {said(was_for)} for him, and {said(was_for)} was already waiting: {reason}"
    return reason


def record_lineup(conn, season_id, team_id, ff_week, source, saved_by=None) -> None:
    """Append the week's lineup AS IT NOW STANDS to lineup_history. Called after
    every change to weekly_lineups — a save, a trade or Open swapping someone
    in, a reversal, the carry-forward copy. Doesn't commit; the caller does.

    It is an audit trail, so it must never stop the thing it records: if the
    table is missing (a database that hasn't migrated yet) the change still
    goes through, unrecorded."""
    import json
    import sqlite3
    try:
        rows = conn.execute(
            "SELECT roster_slot, asset_kind, asset_ref, unit_type, is_rental FROM weekly_lineups "
            "WHERE season_id=? AND team_id=? AND ff_week=? ORDER BY id",
            (season_id, team_id, ff_week)).fetchall()
        starters = [{"slot": r["roster_slot"], "kind": r["asset_kind"], "ref": r["asset_ref"],
                     "unit": r["unit_type"], "rental": bool(r["is_rental"])} for r in rows]
        conn.execute("INSERT INTO lineup_history(season_id,team_id,ff_week,saved_at,source,"
                     "saved_by,starters_json) VALUES (?,?,?,?,?,?,?)",
                     (season_id, team_id, ff_week, _now(), source, saved_by, json.dumps(starters)))
    except sqlite3.OperationalError:
        pass


def lineup_history(conn, season_id, team_id, ff_week) -> list[dict]:
    """Every recorded version of a team's lineup for a week, oldest first."""
    import json
    return [{"saved_at": r["saved_at"], "source": r["source"], "saved_by": r["saved_by"],
             "starters": json.loads(r["starters_json"])}
            for r in conn.execute(
                "SELECT saved_at, source, saved_by, starters_json FROM lineup_history "
                "WHERE season_id=? AND team_id=? AND ff_week=? ORDER BY id",
                (season_id, team_id, ff_week))]


def _trade_into_lineup(conn, season_id, team_id, ff_week, position, out_ref, in_ref,
                       locked_refs) -> str | None:
    """What a trade does to the week's saved lineup (commissioner, 2026-09-16).

    Only a player who was STARTING matters; a bench trade leaves the lineup be.
      * his game has started -> he stays in the lineup, locked, and keeps his
        points; the new player can't start until next week;
      * his game hasn't started and the new player's hasn't either -> a normal
        swap: the new player takes his spot;
      * his game hasn't started but the new player's has -> the new player
        can't start this week, so the spot is left open for the bench.

    The refs passed here are the REAL kickoff state, even for the commissioner:
    he may enter a move the kickoff rule would refuse, but whose points these
    are can't depend on who typed it (Scott, 2026-09-27, after a
    commissioner-entered trade swapped a kicker who had played Thursday out of
    Week 1's lineup and handed his slot to a kicker who hadn't).
    Returns a sentence for the manager, or None when the lineup is untouched."""
    row = conn.execute("SELECT id FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=? "
                       "AND roster_slot=? AND asset_ref=? AND is_rental=0",
                       (season_id, team_id, ff_week, position, out_ref)).fetchone()
    if not row:
        return None
    locked = set(locked_refs or ())
    kind = _kind_for(position)
    out_name = _asset_label(conn, season_id, kind, out_ref, position)
    in_name = _asset_label(conn, season_id, kind, in_ref, position)
    if out_ref in locked:
        return (f"{out_name}'s game has already started, so he stays in your Week {ff_week} "
                f"lineup and keeps his points. {in_name} can start next week.")
    if in_ref in locked:
        conn.execute("DELETE FROM weekly_lineups WHERE id=?", (row["id"],))
        record_lineup(conn, season_id, team_id, ff_week, "trade")
        return (f"{in_name}'s game has already started, so he can't start in Week {ff_week}. "
                f"{out_name}'s spot is open — pick someone in Set Lineup.")
    conn.execute("UPDATE weekly_lineups SET asset_ref=?, asset_kind=?, unit_type=? WHERE id=?",
                 (in_ref, kind, position if position in UNIT_POS else None, row["id"]))
    record_lineup(conn, season_id, team_id, ff_week, "trade")
    return f"{in_name} takes {out_name}'s spot in your Week {ff_week} lineup."


REACQUIRE_WAIT = __import__("datetime").timedelta(hours=48)


def recently_traded_away(conn, season_id, team_id, now=None) -> dict[tuple[str, str], datetime]:
    """{(position, asset_ref): when he can come back} for everything this team
    traded away in the last 48 hours (commissioner, 2026-09-16). Without it a
    manager could trade McCaffrey for Barkley at 11:55, let Barkley's noon game
    lock him in, and trade straight back — renting Barkley for the week. A
    reversed trade doesn't count. Applies to a trade the commissioner enters too."""
    now = now or datetime.now(timezone.utc)
    out = {}
    for r in conn.execute("SELECT position, out_asset_ref, created_at FROM transactions "
                          "WHERE season_id=? AND team_id=? AND type='TRADE' AND reversed=0",
                          (season_id, team_id)):
        try:
            back = datetime.fromisoformat(r["created_at"]) + REACQUIRE_WAIT
        except (TypeError, ValueError):
            continue                          # no usable time on the row: nothing to wait for
        if back > now:
            key = (r["position"], r["out_asset_ref"])
            out[key] = max(back, out.get(key, back))
    return out


def _ct_when(t: datetime) -> str:
    from zoneinfo import ZoneInfo
    c = t.astimezone(ZoneInfo("America/Chicago"))
    return f"{c.strftime('%a')} at {c.hour % 12 or 12}:{c.minute:02d} {'AM' if c.hour < 12 else 'PM'}"


def closing_week(conn, season_id, ff_week, now=None) -> dict | None:
    """{"closed", "when"} in the last regular-season week, None in any other.
    Trades and Opens close at noon Central on that week's Sunday, so nobody
    stacks a roster for the playoffs (commissioner, 2026-12-31; every season).
    They stay closed: the lineup week never moves past it."""
    if ff_week != CLOSING_WEEK:
        return None
    from datetime import time

    from . import progress
    sunday = progress._week_sunday(conn, season_id, ff_week)
    if sunday is None:                              # kickoffs not loaded yet
        return None
    noon = datetime.combine(sunday, time(12), progress.CT)
    return {"closed": (now or datetime.now(timezone.utc)) >= noon,
            "when": f"{noon:%A, %B} {noon.day} at noon Central"}


def _closing_week_check(conn, season_id, team_id, ff_week, position, out_ref, in_ref,
                        locked_refs, now=None) -> None:
    """The last regular-season week's extra rules for a manager's move
    (commissioner, 2026-12-31). The commissioner himself is exempt (locked_refs
    None), so a move phoned in on time can still be entered.

      * nothing after noon Central on Sunday;
      * a player whose game has kicked off can't be traded away, starter or bench;
      * a player who has ALREADY kicked off may be picked up, but only for a
        BENCH player: the one going out can't be in the week's lineup."""
    if locked_refs is None or ff_week != CLOSING_WEEK:
        return
    week = closing_week(conn, season_id, ff_week, now)
    if week and week["closed"]:
        raise RuleError(f"Trades and Opens are closed. Week {ff_week} is the last week of the regular "
                        f"season, and moves ended {week['when']}")
    kind = _kind_for(position)
    label = lambda ref: _asset_label(conn, season_id, kind, ref, position)
    he = "he" if kind == "PLAYER" else "it"
    if out_ref in locked_refs:
        raise RuleError(f"{label(out_ref)}'s game has started, so {he} can't be traded away in "
                        f"Week {ff_week}, the last week of the regular season")
    if in_ref not in locked_refs:
        return
    lineup = {(r["roster_slot"], r["asset_ref"]) for r in conn.execute(
        "SELECT roster_slot, asset_ref FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=?",
        (season_id, team_id, ff_week))}
    if not lineup:
        raise RuleError(f"{label(in_ref)}'s game has started, so {he} can only replace a player on your "
                        f"bench. Submit your Week {ff_week} lineup first, then make the trade")
    if (position, out_ref) in lineup:
        raise RuleError(f"{label(in_ref)}'s game has started, so {he} can only replace a player on your "
                        f"bench. {label(out_ref)} is in your Week {ff_week} lineup")


def _regular_season_only(ff_week, what: str) -> None:
    """Lineups, Trades and Opens belong to the regular season. Playoff rosters
    come from each round's draft, and a change goes through the commissioner
    (playoffs.move)."""
    from ..schedule import postseason
    if postseason.is_round(ff_week):
        raise RuleError(f"{what} ended with the regular season — in the playoffs, "
                        "roster changes go through the commissioner")


def do_trade(conn, season_id, team_id, position, out_ref, in_ref, ff_week,
             actor=None, locked_refs=None, notes: list | None = None, now=None,
             lineup_locked_refs=None) -> int:
    """Permanent swap: drop out_ref, add in_ref (same position). $2 fee.

    Allowed any time. The week's saved lineup follows the trade by the kickoff
    rule (_trade_into_lineup); its sentence is appended to `notes` if given.

    locked_refs gates the MOVE (None = the commissioner, not bound by kickoff);
    lineup_locked_refs is what the LINEUP is judged against and is always the
    real kickoff state. They differ only for the commissioner."""
    _regular_season_only(ff_week, "Trades and Opens")
    if position not in INDIVIDUAL_POS | UNIT_POS:
        raise RuleError(f"invalid position {position!r}")
    mine = _claim_lock(conn)
    try:
        out = _find_on_roster(conn, team_id, position, out_ref)
        if not out:
            raise RuleError("you don't own that player at that position")
        _closing_week_check(conn, season_id, team_id, ff_week, position, out_ref, in_ref,
                            locked_refs, now)
        back = recently_traded_away(conn, season_id, team_id, now).get((position, in_ref))
        if back:
            who = _asset_label(conn, season_id, _kind_for(position), in_ref, position)
            raise RuleError(f"{who} was traded away by this team in the last 48 hours — "
                            f"he can't come back until {_ct_when(back)}")
        conf = _team_conf(conn, team_id)
        _assert_available(conn, season_id, conf, position, in_ref, team_id,
                          ff_week=ff_week, permanent=True, now=now)

        conn.execute("UPDATE roster_entries SET released_ff_week=? WHERE id=?",
                     (ff_week, out["id"]))
        kind = _kind_for(position)
        # Take the outgoing player's exact spot within its position group.
        order = out["slot_order"] if out["slot_order"] is not None else out["id"]
        conn.execute(
            "INSERT INTO roster_entries(season_id,team_id,asset_kind,asset_ref,unit_type,"
            "roster_slot,acquired_ff_week,acquired_via,slot_order,created_at) "
            "VALUES (?,?,?,?,?,?,?, 'TRADE', ?, ?)",
            (season_id, team_id, kind, in_ref, position if kind == "TEAM_UNIT" else None,
             position, ff_week, order, _now()))
        note = _trade_into_lineup(conn, season_id, team_id, ff_week, position, out_ref, in_ref,
                                  locked_refs if lineup_locked_refs is None else lineup_locked_refs)
        tx = _log_tx(conn, season_id, team_id, ff_week, "TRADE", position,
                     out_ref, in_ref, kind, entered_by=actor)
        if not note:
            # The man traded away wasn't in the lineup, so nothing above spoke —
            # but the new man may still have landed in a used roster spot (a
            # benched player who had played, or the second trade of a chain).
            # Tell the manager now, not when he opens Set Lineup.
            why = waiting_for_next_week(conn, season_id, team_id, ff_week).get((position, in_ref))
            if why:
                who = _asset_label(conn, season_id, kind, in_ref, position)
                note = (waiting_head(conn, season_id, ff_week, who) + " — "
                        + waiting_reason(conn, season_id, team_id, ff_week, position, why))
        if note and notes is not None:
            notes.append(note)
        return tx
    except Exception:
        if mine:                       # never leave the write lock held
            conn.rollback()
        raise


def do_open(conn, season_id, team_id, position, out_ref, in_ref, ff_week,
            actor=None, locked_refs=None, notes: list | None = None, now=None) -> int:
    """One-week rental: start in_ref for out_ref THIS week only. Requires the
    outgoing player to be on his NFL bye. $2 fee. Roster is unchanged.

    locked_refs: assets whose game this week has kicked off. A rental in it is
    refused — an Open exists only to start him that week, and he can't be
    picked up once his game has started (league rule Q7). None skips the check
    (the commissioner entering a move that was phoned in before kickoff)."""
    _regular_season_only(ff_week, "Trades and Opens")
    if position not in INDIVIDUAL_POS | UNIT_POS:
        raise RuleError(f"invalid position {position!r}")
    if locked_refs and in_ref in locked_refs:
        p = conn.execute("SELECT name FROM nfl_players WHERE season_id=? AND gsis_id=?",
                         (season_id, in_ref)).fetchone()
        who = p["name"] if p else f"{in_ref} {position}"
        raise RuleError(f"{who}'s game has already started — he can't be Opened for Week {ff_week}")
    mine = _claim_lock(conn)
    try:
        out = _find_on_roster(conn, team_id, position, out_ref)
        if not out:
            raise RuleError("you don't own that player at that position")
        _closing_week_check(conn, season_id, team_id, ff_week, position, out_ref, in_ref,
                            locked_refs, now)
        if not is_on_bye(conn, season_id, out["asset_kind"], out_ref, ff_week):
            raise RuleError("Open is only allowed to cover a player on his NFL bye that week")
        # The same Open twice is a second press of Confirm, never a second
        # wish. A rented player isn't "owned", so nothing else stops it: on
        # 2026-10-11 the site was slow at kickoff, Juggernuts' manager pressed
        # Confirm 12 times in 11 seconds, and every press was recorded — five
        # free moves gone and $14 in fees for one rental.
        kind = _kind_for(position)
        label = lambda ref: _asset_label(conn, season_id, kind, ref, position)
        prior = conn.execute(
            "SELECT id, in_asset_ref FROM transactions WHERE season_id=? AND team_id=? AND ff_week=? "
            "AND type='OPEN' AND reversed=0 AND replaced_by IS NULL AND position=? AND out_asset_ref=? "
            "ORDER BY id", (season_id, team_id, ff_week, position, out_ref)).fetchall()
        if any(p["in_asset_ref"] == in_ref for p in prior):
            raise RuleError(f"{label(in_ref)} is already Opened for {label(out_ref)} in Week {ff_week} — "
                            f"it went through the first time")
        # A DIFFERENT rental for a bye player who already has one REPLACES it
        # (commissioner, 2026-10-18): TallBears Opened Romeo Doubs for Jameson
        # Williams on Wednesday and Isaiah Likely for him on Sunday, and both
        # stayed rented — a team with one receiver on bye could rent two and
        # have an extra receiver to choose from. Not once the earlier rental's
        # game has kicked off: he may already be playing for this team.
        when = now or datetime.now(timezone.utc)
        for p in prior:
            ko = _kickoff_of(conn, season_id, ff_week, kind, p["in_asset_ref"])
            if ko is not None and when >= ko:
                he = "he stays" if kind == "PLAYER" else "it stays"
                raise RuleError(f"{label(p['in_asset_ref'])} is already your Open for {label(out_ref)} "
                                f"in Week {ff_week}, and {'his' if kind == 'PLAYER' else 'its'} game has "
                                f"started — {he} your Open this week")
        conf = _team_conf(conn, team_id)
        _assert_available(conn, season_id, conf, position, in_ref, team_id,
                          ff_week=ff_week, permanent=False)
        tx = _log_tx(conn, season_id, team_id, ff_week, "OPEN", position,
                     out_ref, in_ref, kind, entered_by=actor)
        swapped = False
        for p in prior:
            # Still a move that was made, and still paid for (no refund, his
            # call): only its rental ends. That frees the player for others.
            conn.execute("UPDATE transactions SET replaced_by=? WHERE id=?", (tx, p["id"]))
            cur = conn.execute("UPDATE weekly_lineups SET asset_ref=? WHERE season_id=? AND team_id=? "
                               "AND ff_week=? AND roster_slot=? AND asset_ref=? AND is_rental=1",
                               (in_ref, season_id, team_id, ff_week, position, p["in_asset_ref"]))
            swapped = swapped or bool(cur.rowcount)
        if prior and notes is not None:
            was = ", ".join(label(p["in_asset_ref"]) for p in prior)
            notes.append(f"{label(in_ref)} replaces {was} as your Open for {label(out_ref)} in "
                         f"Week {ff_week}. The {was} Open still counts as a move.")
        # A lineup already saved for the week that starts the bye player now starts
        # the rental in his place (commissioner, 2026-09-15): an Open is only ever
        # bought to start it, and the manager shouldn't have to resubmit.
        cur = conn.execute("UPDATE weekly_lineups SET asset_ref=?, asset_kind=?, unit_type=?, is_rental=1 "
                           "WHERE season_id=? AND team_id=? AND ff_week=? AND roster_slot=? "
                           "AND asset_ref=? AND is_rental=0",
                           (in_ref, kind, position if position in UNIT_POS else None,
                            season_id, team_id, ff_week, position, out_ref))
        if cur.rowcount or swapped:
            record_lineup(conn, season_id, team_id, ff_week, "open", actor)
        conn.commit()
        return tx
    except Exception:
        if mine:
            conn.rollback()
        raise


DRAFT_SLOT_MAX = {"C": 1, "K": 1, "DEF/ST": 1, "QB": 1, "RB": 3, "R": 4}


def draft_player(conn, season_id, team_id, kind, ref, slot) -> None:
    """Assign a drafted asset to a team's roster, fee-free (acquired_via=DRAFT).
    Enforces the roster template (max per slot) and the division's separate pool
    (can't draft an asset already taken in that conference)."""
    if slot not in DRAFT_SLOT_MAX:
        raise RuleError(f"invalid slot {slot!r}")
    n = conn.execute("SELECT COUNT(*) c FROM roster_entries WHERE season_id=? AND team_id=? "
                     "AND roster_slot=? AND released_ff_week IS NULL",
                     (season_id, team_id, slot)).fetchone()["c"]
    if n >= DRAFT_SLOT_MAX[slot]:
        raise RuleError(f"that team's {slot} slot is already full")
    conf = _team_conf(conn, team_id)
    unit = slot if kind == "TEAM_UNIT" else None
    taken = (_owned_refs(conn, season_id, conf, "TEAM_UNIT", unit) if kind == "TEAM_UNIT"
             else _owned_refs(conn, season_id, conf, "PLAYER"))
    if ref in taken:
        raise RuleError("already drafted in this division")
    # The draft board is built from nflverse's roster file; the league's own
    # player list is refreshed daily from the same place but can be a day
    # behind it, and a rookie signed since is on the board and not in the
    # league. Drafting him would store an id nothing can turn back into a name,
    # so say so instead (Scott, 2026-09-19).
    if kind == "PLAYER":
        known = conn.execute("SELECT 1 FROM nfl_players WHERE season_id=? AND gsis_id=?",
                             (season_id, ref)).fetchone()
        if not known:
            raise RuleError(f"{ref} isn't in the league's player list yet — run "
                            f"`manage.py refresh-players` and try again")
    else:
        known = conn.execute("SELECT 1 FROM nfl_teams WHERE season_id=? AND abbr=?",
                             (season_id, ref)).fetchone()
        if not known:
            raise RuleError(f"{ref} isn't an NFL team in this season")
    conn.execute("INSERT INTO roster_entries(season_id,team_id,asset_kind,asset_ref,unit_type,"
                 "roster_slot,acquired_ff_week,acquired_via,created_at) "
                 "VALUES (?,?,?,?,?,?,0,'DRAFT',?)",
                 (season_id, team_id, kind, ref, unit, slot, _now()))
    conn.commit()


# ---- season setup lock ---------------------------------------------------
# Team name + team_number fix a team's identity and its 15-week schedule, so
# once the commissioner has entered them on draft day they get locked. Unlocking
# is a deliberate, confirmed step (the UI warns that changing a team_number
# regenerates the schedule).
def _lock_key(season_id) -> str:
    return f"setup_locked:{season_id}"


def is_setup_locked(conn, season_id) -> bool:
    row = conn.execute("SELECT value FROM settings WHERE key=?",
                       (_lock_key(season_id),)).fetchone()
    return bool(row) and row["value"] == "1"


def set_setup_locked(conn, season_id, locked: bool) -> None:
    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                 (_lock_key(season_id), "1" if locked else "0"))
    conn.commit()


# ---- draft order ---------------------------------------------------------

def set_draft_slots(conn, season_id, conf_id, mapping) -> int:
    """Assign draft slots to a conference's teams. mapping = {team_id: slot}.
    Slots are the card draw (1..N, unique within the conference). Applied in two
    phases because of UNIQUE(season_id, conference_id, draft_slot) — clearing
    first lets teams swap slots without a transient collision."""
    rows = conn.execute("SELECT id FROM teams WHERE season_id=? AND conference_id=?",
                        (season_id, conf_id)).fetchall()
    valid = {r["id"] for r in rows}
    n = len(valid)
    clean = {}
    for tid, slot in mapping.items():
        tid = int(tid)
        if tid not in valid:
            raise RuleError("that team isn't in this conference")
        if slot in (None, ""):
            continue
        slot = int(slot)
        if not 1 <= slot <= n:
            raise RuleError(f"slot {slot} is out of range (1-{n})")
        clean[tid] = slot
    if len(set(clean.values())) != len(clean):
        raise RuleError("two teams can't share the same draft slot")
    conn.execute("UPDATE teams SET draft_slot=NULL WHERE season_id=? AND conference_id=?",
                 (season_id, conf_id))
    for tid, slot in clean.items():
        conn.execute("UPDATE teams SET draft_slot=? WHERE id=?", (slot, tid))
    conn.commit()
    return len(clean)


# ---- draft clock ---------------------------------------------------------
# "Who is on the clock" is a cursor into the draft sequence, persisted per
# season+conference in `settings`. It is deliberately DECOUPLED from roster
# contents: editing a roster or assigning an out-of-turn pick to a specific
# team never moves the clock; only an on-the-clock pick (or the manual clock
# controls) advances it.
def _cursor_key(season_id, conf_id) -> str:
    return f"draft_cursor:{season_id}:{conf_id}"


def get_draft_cursor(conn, season_id, conf_id):
    row = conn.execute("SELECT value FROM settings WHERE key=?",
                       (_cursor_key(season_id, conf_id),)).fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


def set_draft_cursor(conn, season_id, conf_id, pick: int) -> int:
    pick = max(1, int(pick))
    conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                 (_cursor_key(season_id, conf_id), str(pick)))
    conn.commit()
    return pick


def draft_pick_count(conn, season_id, conf_id) -> int:
    return conn.execute(
        "SELECT COUNT(*) c FROM roster_entries re JOIN teams t ON t.id=re.team_id "
        "WHERE re.season_id=? AND t.conference_id=? AND re.acquired_via='DRAFT'",
        (season_id, conf_id)).fetchone()["c"]


def undo_last_draft(conn, season_id, conf_id) -> str | None:
    """Take back the most recent on-the-clock pick: remove the newest DRAFT
    entry AND step the clock back one. (For surgical roster fixes that must not
    move the clock, use remove_draft_entry instead.) Returns the ref removed."""
    row = conn.execute(
        "SELECT re.id, re.asset_ref FROM roster_entries re JOIN teams t ON t.id=re.team_id "
        "WHERE re.season_id=? AND t.conference_id=? AND re.acquired_via='DRAFT' "
        "ORDER BY re.id DESC LIMIT 1", (season_id, conf_id)).fetchone()
    if not row:
        return None
    conn.execute("DELETE FROM roster_entries WHERE id=?", (row["id"],))
    cur = get_draft_cursor(conn, season_id, conf_id)
    if cur is not None and cur > 1:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)",
                     (_cursor_key(season_id, conf_id), str(cur - 1)))
    conn.commit()
    return row["asset_ref"]


def remove_draft_entry(conn, season_id, conf_id, entry_id) -> str | None:
    """Remove one DRAFT pick by id (a roster edit). Does NOT touch the clock."""
    row = conn.execute(
        "SELECT re.id, re.asset_ref FROM roster_entries re JOIN teams t ON t.id=re.team_id "
        "WHERE re.id=? AND re.season_id=? AND t.conference_id=? AND re.acquired_via='DRAFT'",
        (entry_id, season_id, conf_id)).fetchone()
    if not row:
        return None
    conn.execute("DELETE FROM roster_entries WHERE id=?", (row["id"],))
    conn.commit()
    return row["asset_ref"]


def reset_draft(conn, season_id, conf_id) -> int:
    """Clear every DRAFT pick in a conference and reset the clock. Returns count."""
    cur = conn.execute(
        "DELETE FROM roster_entries WHERE id IN (SELECT re.id FROM roster_entries re "
        "JOIN teams t ON t.id=re.team_id WHERE re.season_id=? AND t.conference_id=? "
        "AND re.acquired_via='DRAFT')", (season_id, conf_id))
    conn.execute("DELETE FROM settings WHERE key=?", (_cursor_key(season_id, conf_id),))
    conn.commit()
    return cur.rowcount


def reverse_transaction(conn, tx_id) -> None:
    """Undo a transaction (commissioner). A TRADE restores the roster (bring the
    dropped player back, remove the added one); an OPEN drops its rental from
    that week's lineup. The row is marked reversed either way. Idempotent."""
    tx = conn.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if not tx or tx["reversed"]:
        return
    from ..schedule import postseason
    if postseason.is_round(tx["ff_week"]):
        from . import playoffs
        playoffs.reverse_move(conn, tx)
        conn.execute("UPDATE transactions SET reversed=1 WHERE id=?", (tx_id,))
        conn.commit()
        playoffs.rescore(conn, tx["season_id"], tx["ff_week"])
        return
    if tx["type"] == "TRADE":
        conn.execute("DELETE FROM roster_entries WHERE team_id=? AND asset_ref=? AND "
                     "acquired_via='TRADE' AND acquired_ff_week=? AND released_ff_week IS NULL",
                     (tx["team_id"], tx["in_asset_ref"], tx["ff_week"]))
        conn.execute("UPDATE roster_entries SET released_ff_week=NULL WHERE team_id=? AND "
                     "asset_ref=? AND released_ff_week=?",
                     (tx["team_id"], tx["out_asset_ref"], tx["ff_week"]))
    elif (prior := conn.execute("SELECT id, in_asset_ref FROM transactions WHERE replaced_by=? "
                                "ORDER BY id DESC LIMIT 1", (tx_id,)).fetchone()):
        # Undoing an Open that replaced another: the earlier one is the rental
        # again, back in the lineup spot this one had taken.
        conn.execute("UPDATE transactions SET replaced_by=NULL WHERE replaced_by=?", (tx_id,))
        conn.execute("UPDATE weekly_lineups SET asset_ref=? WHERE season_id=? AND team_id=? AND ff_week=? "
                     "AND roster_slot=? AND asset_ref=? AND is_rental=1",
                     (prior["in_asset_ref"], tx["season_id"], tx["team_id"], tx["ff_week"],
                      tx["position"], tx["in_asset_ref"]))
        record_lineup(conn, tx["season_id"], tx["team_id"], tx["ff_week"], "reverse")
    elif conn.execute(
            "SELECT 1 FROM transactions WHERE season_id=? AND team_id=? AND ff_week=? AND type='OPEN' "
            "AND reversed=0 AND replaced_by IS NULL AND position=? AND in_asset_ref=? AND id<>?",
            (tx["season_id"], tx["team_id"], tx["ff_week"], tx["position"], tx["in_asset_ref"],
             tx_id)).fetchone():
        pass   # a duplicate: another Open still rents him, so the lineup keeps him
    else:  # OPEN — the rental's start goes back to the player it covered
        key = (tx["season_id"], tx["team_id"], tx["ff_week"])
        back = conn.execute("SELECT 1 FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=? "
                            "AND roster_slot=? AND asset_ref=?",
                            (*key, tx["position"], tx["out_asset_ref"])).fetchone()
        if back:   # he's already starting there, so the rental's row just goes
            conn.execute("DELETE FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=? "
                         "AND roster_slot=? AND asset_ref=? AND is_rental=1",
                         (*key, tx["position"], tx["in_asset_ref"]))
        else:
            conn.execute("UPDATE weekly_lineups SET asset_ref=?, asset_kind=?, unit_type=?, is_rental=0 "
                         "WHERE season_id=? AND team_id=? AND ff_week=? AND roster_slot=? "
                         "AND asset_ref=? AND is_rental=1",
                         (tx["out_asset_ref"], tx["out_asset_kind"],
                          tx["position"] if tx["position"] in UNIT_POS else None,
                          *key, tx["position"], tx["in_asset_ref"]))
        record_lineup(conn, tx["season_id"], tx["team_id"], tx["ff_week"], "reverse")
    conn.execute("UPDATE transactions SET reversed=1 WHERE id=?", (tx_id,))
    conn.commit()


def duplicate_opens(conn, season_id) -> list[dict]:
    """Every Open that repeats an earlier one — same team, week, position,
    covered player and rental, none reversed. The EARLIEST of each set is the
    real one and is not listed; it is also the cheapest, since fees are set when
    a move is made. Read-only; manage.py dedupe-opens reverses what it returns."""
    seen, extra = set(), []
    for t in conn.execute(
            "SELECT tr.id, tr.team_id, t.name team, tr.ff_week, tr.position, tr.out_asset_kind, "
            "tr.out_asset_ref, tr.in_asset_ref, tr.fee_cents, tr.created_at "
            "FROM transactions tr JOIN teams t ON t.id=tr.team_id "
            "WHERE tr.season_id=? AND tr.type='OPEN' AND tr.reversed=0 AND tr.replaced_by IS NULL "
            "ORDER BY tr.id", (season_id,)):
        key = (t["team_id"], t["ff_week"], t["position"], t["out_asset_ref"], t["in_asset_ref"])
        if key in seen:
            extra.append(dict(t))
        seen.add(key)
    return extra


def convert_transaction(conn, season_id, tx_id) -> int:
    """Flip a transaction between TRADE and OPEN (commissioner fix for the
    'forgot to toggle Open' mistake): reverse the original, then redo it as the
    other type with the same players. Returns the new transaction id."""
    tx = conn.execute("SELECT * FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if not tx:
        raise RuleError("no such transaction")
    if tx["reversed"]:
        raise RuleError("that transaction was already reversed")
    _regular_season_only(tx["ff_week"], "Opens")
    reverse_transaction(conn, tx_id)
    args = (conn, season_id, tx["team_id"], tx["position"],
            tx["out_asset_ref"], tx["in_asset_ref"], tx["ff_week"])
    return do_open(*args) if tx["type"] == "TRADE" else do_trade(*args)


def _tx_count(conn, team_id) -> int:
    """How many trades+opens this team has made (non-reversed)."""
    return conn.execute("SELECT COUNT(*) c FROM transactions WHERE team_id=? AND reversed=0",
                        (team_id,)).fetchone()["c"]


def _log_tx(conn, season_id, team_id, ff_week, typ, position, out_ref, in_ref, in_kind,
            entered_by=None) -> int:
    kind_out = _kind_for(position)
    fee = 0 if _tx_count(conn, team_id) < FREE_TRADES else FEE_CENTS   # first 5 are free
    cur = conn.execute(
        "INSERT INTO transactions(season_id,team_id,ff_week,type,position,"
        "out_asset_kind,out_asset_ref,in_asset_kind,in_asset_ref,fee_cents,"
        "entered_by,created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (season_id, team_id, ff_week, typ, position, kind_out, out_ref, in_kind,
         in_ref, fee, entered_by, _now()))
    conn.commit()
    return int(cur.lastrowid)


def _open_rentals(conn, season_id, team_id, ff_week) -> set[tuple[str, str]]:
    """{(position, in_asset_ref)} the team may start this week via an OPEN.

    Keyed by position AND ref: one NFL team can be rented in two slots at once.
    Low Riders Opened Chicago's kicker and Chicago's defense for a KC bye; keyed
    by ref alone the second Open overwrote the first, and every submit was
    refused with "CHI isn't on your roster or an active Open" (2026-10-11)."""
    return {(r["position"], r["in_asset_ref"]) for r in conn.execute(
        "SELECT in_asset_ref, position FROM transactions WHERE season_id=? AND team_id=? "
        "AND ff_week=? AND type='OPEN' AND reversed=0 AND replaced_by IS NULL",
        (season_id, team_id, ff_week))}


# --- lineups (with bye-flex) --------------------------------------------

def _bye_count(conn, season_id, team_id, slot, ff_week) -> int:
    """How many of this team's rostered players at `slot` are on bye this week
    and NOT covered by an Open. A covered player doesn't count toward the
    bye-week flex: the Open already filled the hole the flex exists to fill."""
    covered = {r["out_asset_ref"] for r in conn.execute(
        "SELECT out_asset_ref FROM transactions WHERE season_id=? AND team_id=? "
        "AND ff_week=? AND type='OPEN' AND reversed=0 AND replaced_by IS NULL",
        (season_id, team_id, ff_week))}
    n = 0
    for e in current_roster(conn, team_id):
        if (e["roster_slot"] == slot and e["asset_ref"] not in covered
                and is_on_bye(conn, season_id, e["asset_kind"], e["asset_ref"], ff_week)):
            n += 1
    return n


UNIT_FLEX = ("QB", "K")    # team slots an extra RB/receiver may fill while on bye


def unit_on_bye_uncovered(conn, season_id, team_id, slot, ff_week) -> bool:
    """This team's QB (or K) is on bye this week and no Open covers it — the
    slot may then be filled by a 3rd RB or 4th receiver instead (commissioner,
    2026-09-16). A covered unit doesn't qualify: the Open already fills it."""
    covered = {r["out_asset_ref"] for r in conn.execute(
        "SELECT out_asset_ref FROM transactions WHERE season_id=? AND team_id=? AND ff_week=? "
        "AND type='OPEN' AND reversed=0 AND replaced_by IS NULL AND position=?",
        (season_id, team_id, ff_week, slot))}
    return any(e["roster_slot"] == slot and e["asset_ref"] not in covered
               and is_on_bye(conn, season_id, e["asset_kind"], e["asset_ref"], ff_week)
               for e in current_roster(conn, team_id))


def bye_flex(conn, season_id, team_id, ff_week) -> dict:
    """Which bye-week flex this team may use this week — the same test set_lineup
    applies, so Set Lineup's count agrees with what submitting will accept.
    {"RB": a 3rd RB is allowed, "R": a 4th receiver is allowed,
     "QB"/"K": that slot may be left to an extra RB or receiver}"""
    least = rules.BYE_FLEX_MIN_ON_BYE
    out = {"RB": _bye_count(conn, season_id, team_id, "R", ff_week) >= least,
           "R": _bye_count(conn, season_id, team_id, "RB", ff_week) >= least}
    for slot in UNIT_FLEX:
        out[slot] = unit_on_bye_uncovered(conn, season_id, team_id, slot, ff_week)
    return out


def lineup_problem(conn, season_id, team_id, ff_week, slots: list[str]) -> str | None:
    """Why a lineup with these starting slots isn't legal this week, or None.

    Nine starters: a C and a DEF/ST always; a QB and a K unless that unit is on
    bye and uncovered, when its slot goes to an extra RB or receiver; and the RBs
    and receivers make up the rest — 2 RB + 3 R, or the bye-week flex (3 + 2
    with 2+ receivers on bye, 1 + 4 with 2+ RBs on bye), plus one RB or receiver
    of the manager's choosing for each QB/K slot given up."""
    for unit in ("C", "DEF/ST"):
        if slots.count(unit) != 1:
            return f"you must start exactly one {unit}"
    flex = bye_flex(conn, season_id, team_id, ff_week)
    extras = 0
    for unit in UNIT_FLEX:
        n = slots.count(unit)
        if n > 1 or (n == 0 and not flex[unit]):
            return (f"you must start exactly one {unit}" + (
                "" if n else f" — you can start an extra RB or receiver instead only when "
                             f"your {unit} is on bye and not covered by an Open"))
        extras += n == 0
    n_rb, n_r = slots.count("RB"), slots.count("R")
    if len(slots) != 9 or n_rb + n_r != 5 + extras:
        return "a lineup is 9 starters: C, K, DEF/ST, QB, 2 RB and 3 receivers"
    needs = set()
    for x in range(extras + 1):                       # x of the extras are RBs
        base = (n_rb - x, n_r - (extras - x))
        if base not in LEGAL_SKILL:
            continue
        need = LEGAL_SKILL[base]
        if need is None or (need == "recv_bye" and flex["RB"]) or (need == "rb_bye" and flex["R"]):
            return None
        needs.add(need)
    if "recv_bye" in needs:
        return ("you can only start a 3rd RB when 2 or more of your receivers are on bye, or "
                "in place of a QB or K on bye (a player covered by an Open doesn't count)")
    if "rb_bye" in needs:
        return ("you can only start a 4th receiver when 2 or more of your RBs are on bye, or "
                "in place of a QB or K on bye (a player covered by an Open doesn't count)")
    return f"{n_rb} RB + {n_r} R isn't a legal lineup"


def set_lineup(conn, season_id, team_id, ff_week, starters: list[dict],
               locked_refs=None, submitted_by=None) -> None:
    """starters: list of {roster_slot, asset_ref}. Validates the 9-man lineup,
    the bye-flex composition, that every starter is owned or a valid rental, and
    (if locked_refs given) that no player whose game has kicked off is being
    started or benched.
    """
    _regular_season_only(ff_week, "Setting lineups")
    problem = lineup_problem(conn, season_id, team_id, ff_week,
                             [s["roster_slot"] for s in starters])
    if problem:
        raise RuleError(problem)

    # A player traded into a roster spot that has already had its game this
    # week can't start (commissioner, 2026-09-16). Otherwise the team would have
    # an extra player for the week: the man it traded away, who was its to start
    # at his kickoff, AND his replacement (Scott, 2026-09-18). The spot carries
    # this through any later trades — see waiting_for_next_week.
    if locked_refs:
        started = {(s["roster_slot"], s["asset_ref"]) for s in starters}
        for (position, in_ref), why in waiting_for_next_week(
                conn, season_id, team_id, ff_week).items():
            if (position, in_ref) in started:
                came_in = _asset_label(conn, season_id, _kind_for(position), in_ref, position)
                went_out = _asset_label(conn, season_id, _kind_for(position), why["by"][1], position)
                raise RuleError(
                    f"{came_in} can't start this week — {went_out}'s game had already started when "
                    f"you traded him, so he keeps week {ff_week} and {came_in} starts next week")

    rentals = _open_rentals(conn, season_id, team_id, ff_week)
    # A starter traded away after his game kicked off stays in this week's
    # lineup (he keeps his points), so a resubmitted lineup may still name him.
    kept = {(r["roster_slot"], r["asset_ref"]): r for r in conn.execute(
        "SELECT roster_slot, asset_ref, asset_kind, unit_type FROM weekly_lineups "
        "WHERE season_id=? AND team_id=? AND ff_week=? AND is_rental=0",
        (season_id, team_id, ff_week))}
    resolved = []
    for s in starters:
        slot, ref = s["roster_slot"], s["asset_ref"]
        on = _find_on_roster(conn, team_id, slot, ref)
        if on:
            resolved.append((slot, on["asset_kind"], ref, on["unit_type"], 0))
        elif (slot, ref) in rentals:
            resolved.append((slot, _kind_for(slot), ref,
                             slot if slot in UNIT_POS else None, 1))
        elif (slot, ref) in kept and (locked_refs is None or ref in set(locked_refs)):
            k = kept[(slot, ref)]
            resolved.append((slot, k["asset_kind"], ref, k["unit_type"], 0))
        else:
            raise RuleError(f"{ref} isn't on your roster or an active Open for week {ff_week}")

    if locked_refs:
        # By slot too: a team can start BUF's coach and BUF's defense, and
        # benching a locked one mustn't pass because the other is still there.
        current = {(r["roster_slot"], r["asset_ref"]) for r in conn.execute(
            "SELECT roster_slot, asset_ref FROM weekly_lineups WHERE season_id=? AND team_id=? "
            "AND ff_week=?", (season_id, team_id, ff_week))}
        new = {(s["roster_slot"], s["asset_ref"]) for s in starters}
        if {ref for _, ref in current ^ new} & set(locked_refs):   # a locked asset changed status
            raise RuleError("those players' games have already started — you can't change them now")

    conn.execute("DELETE FROM weekly_lineups WHERE season_id=? AND team_id=? AND ff_week=?",
                 (season_id, team_id, ff_week))
    for slot, kind, ref, unit, rental in resolved:
        conn.execute(
            "INSERT INTO weekly_lineups(season_id,team_id,ff_week,roster_slot,asset_kind,"
            "asset_ref,unit_type,is_rental,submitted_at,submitted_by) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (season_id, team_id, ff_week, slot, kind, ref, unit, rental, _now(),
             submitted_by))
    record_lineup(conn, season_id, team_id, ff_week, "submit", submitted_by)
    conn.commit()


# --- fees ----------------------------------------------------------------

def fee_balance_cents(conn, team_id) -> dict:
    tx_fees = conn.execute("SELECT COALESCE(SUM(fee_cents),0) s FROM transactions "
                           "WHERE team_id=? AND reversed=0", (team_id,)).fetchone()["s"]
    paid = conn.execute("SELECT COALESCE(SUM(amount_cents),0) s FROM payments "
                        "WHERE team_id=?", (team_id,)).fetchone()["s"]
    owed = ENTRY_FEE_CENTS + tx_fees                 # $80 entry + any paid transactions
    used = _tx_count(conn, team_id)
    return {"entry_fee_cents": ENTRY_FEE_CENTS, "tx_fee_cents": tx_fees,
            "owed_cents": owed, "paid_cents": paid, "balance_cents": owed - paid,
            "free_used": min(used, FREE_TRADES), "free_left": max(0, FREE_TRADES - used)}


def entry_due_cents(conn, team_id) -> int:
    """What's still missing of this team's ENTRY FEE, for the "$80 due" tag and
    the notice in Set Lineup and Trade/Open (Scott, 2026-12-31: an announcement
    naming them had slipped below the fold). Payments count toward the entry fee
    first; owing only move fees is not a reminder. 0 for the commissioner's own
    team, for a past season, and before Week 14 (ENTRY_DUE_FROM_WEEK)."""
    from . import progress
    row = conn.execute("SELECT name, season_id FROM teams WHERE id=?", (team_id,)).fetchone()
    newest = conn.execute("SELECT id FROM seasons ORDER BY year DESC LIMIT 1").fetchone()
    if (not row or row["season_id"] != newest["id"]
            or row["name"].strip().lower() in ENTRY_DUE_EXEMPT
            or progress.lineup_week(conn, row["season_id"]) < ENTRY_DUE_FROM_WEEK):
        return 0
    return max(0, ENTRY_FEE_CENTS - fee_balance_cents(conn, team_id)["paid_cents"])


def record_payment(conn, season_id, team_id, amount_cents, note=None, actor=None) -> None:
    conn.execute(
        "INSERT INTO payments(season_id,team_id,amount_cents,note,applied_by,applied_at) "
        "VALUES (?,?,?,?,?,?)", (season_id, team_id, amount_cents, note, actor, _now()))
    conn.commit()


def transaction_history(conn, team_id) -> list[dict]:
    """A team's moves, newest first. A REVERSED move is left out: it never
    happened as far as the league is concerned — it costs no free move, no fee,
    and the moves feed already hides it — so the team card listing it as if it
    stood was the one place that disagreed (Scott, 2026-09-21: Cooper's
    Pierce -> Kelce, reversed and redone as a draft correction)."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM transactions WHERE team_id=? AND reversed=0 "
        "ORDER BY ff_week DESC, id DESC", (team_id,))]
