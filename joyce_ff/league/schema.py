"""
League platform SQLite schema.

Design notes
------------
* One database, season-aware (every row hangs off a season). A new season is a
  new set of teams/rosters; history is preserved.
* An "asset" is either an individual PLAYER (RB/WR/TE) or a TEAM_UNIT (QB / K /
  DEF/ST / Coach). Rather than a polymorphic table we carry
  (asset_kind, asset_ref, unit_type) on the rows that reference an asset:
    - asset_kind : 'PLAYER' | 'TEAM_UNIT'
    - asset_ref  : the player's gsis_id   OR the NFL team abbr for a unit
    - unit_type  : 'QB'|'K'|'DEF/ST'|'C'  for units, NULL for players
* Rosters are APPEND-ONLY. A roster_entry is owned for [acquired_ff_week,
  released_ff_week); an active entry has released_ff_week IS NULL. This lets us
  reconstruct any week's roster and see every move.
* Availability is DERIVED (no table): an asset is available to a team in
  conference C at week W iff no active roster_entry in conference C owns it —
  because divisions draft SEPARATE pools (the same NFL asset can be owned once
  per conference).
* Money is integer CENTS. Fee per transaction = 200. A team's balance =
  sum(active transaction fees) - sum(payments).

Never store a passcode in the clear — the *_passcode_hash columns hold hashes
produced by the auth layer.
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# JOYCE_DB_PATH lets the host point at a persistent DB outside the repo. The web
# app honours it, so the CLI must too — otherwise a scheduled `run-current` on
# the host would silently score a DIFFERENT database than the one the site
# serves, and nobody would see the scores appear.
DEFAULT_DB_PATH = Path(os.environ.get("JOYCE_DB_PATH")
                       or Path(__file__).resolve().parents[2] / "data" / "league.sqlite")

TRANSACTION_FEE_CENTS = 200
ROSTER_SLOTS = ("C", "K", "DEF/ST", "QB", "RB", "R")
UNIT_TYPES = ("QB", "K", "DEF/ST", "C")

_PLAYOFF_SQL = """-- ---- playoffs (league/playoffs.py) --------------------------------------
-- The final regular-season order of each conference, 1-11. Set once Week 15 is
-- final; it decides the matchups and the pick order in every round.
CREATE TABLE IF NOT EXISTS playoff_seeds (
    season_id INTEGER NOT NULL REFERENCES seasons(id),
    team_id   INTEGER NOT NULL REFERENCES teams(id),
    conf      TEXT NOT NULL,
    seed      INTEGER NOT NULL,
    PRIMARY KEY (season_id, team_id)
);
-- A playoff draft as the commissioner enters it: keepers first, then picks in
-- order. Nobody else sees it until it's posted, which copies it into
-- weekly_lineups (in the playoffs all nine players start).
CREATE TABLE IF NOT EXISTS playoff_draft (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id   INTEGER NOT NULL REFERENCES seasons(id),
    ff_week     INTEGER NOT NULL,
    pool        TEXT NOT NULL,          -- BLUE / RED, or SB (one pool for both champions)
    team_id     INTEGER NOT NULL REFERENCES teams(id),
    kept        INTEGER NOT NULL DEFAULT 0,
    roster_slot TEXT NOT NULL,
    asset_kind  TEXT NOT NULL,
    asset_ref   TEXT NOT NULL,
    unit_type   TEXT,
    entered_by  TEXT,
    created_at  TEXT NOT NULL,
    UNIQUE(season_id, ff_week, pool, roster_slot, asset_ref)
);
"""

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ---- reference ----------------------------------------------------------
CREATE TABLE IF NOT EXISTS seasons (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    year            INTEGER NOT NULL UNIQUE,     -- 2026 = the 2026-27 season
    label           TEXT NOT NULL,               -- '2026-27'
    current_ff_week INTEGER NOT NULL DEFAULT 0,  -- 0 = pre-draft
    ff_start_nfl_week INTEGER NOT NULL DEFAULT 3,-- FF wk1 = NFL wk3 (assumption)
    status          TEXT NOT NULL DEFAULT 'setup'-- setup|drafting|active|complete
);

CREATE TABLE IF NOT EXISTS conferences (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT NOT NULL UNIQUE CHECK (code IN ('BLUE','RED')),
    name TEXT NOT NULL
);

-- Commissioners (Steve & Scott). Shared admin powers, each own passcode.
CREATE TABLE IF NOT EXISTS admins (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    name           TEXT NOT NULL,
    passcode_hash  TEXT,
    created_at     TEXT NOT NULL
);

-- ---- fantasy teams ------------------------------------------------------
CREATE TABLE IF NOT EXISTS teams (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id         INTEGER NOT NULL REFERENCES seasons(id),
    name              TEXT NOT NULL,
    conference_id     INTEGER NOT NULL REFERENCES conferences(id),
    team_number       INTEGER,          -- schedule draw (1-11), set on draft day
    draft_slot        INTEGER,          -- card draw (1-11), set on draft day
    manager_names     TEXT,             -- 'Scott & Drew'
    passcode_hash     TEXT,             -- set by commissioner / manager
    alive             INTEGER NOT NULL DEFAULT 1,   -- elimination pool
    eliminated_ff_week INTEGER,         -- NULL while alive
    UNIQUE(season_id, name),
    UNIQUE(season_id, conference_id, team_number),
    UNIQUE(season_id, conference_id, draft_slot)
);
CREATE INDEX IF NOT EXISTS ix_teams_season ON teams(season_id, conference_id);

-- ---- NFL universe (cached from nflverse each season) --------------------
CREATE TABLE IF NOT EXISTS nfl_teams (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id    INTEGER NOT NULL REFERENCES seasons(id),
    abbr         TEXT NOT NULL,        -- 'SEA'
    name         TEXT NOT NULL,
    bye_ff_week  INTEGER,              -- the FF week this NFL team is on bye
    UNIQUE(season_id, abbr)
);

CREATE TABLE IF NOT EXISTS nfl_players (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id     INTEGER NOT NULL REFERENCES seasons(id),
    gsis_id       TEXT NOT NULL,       -- joins to nflverse stats
    name          TEXT NOT NULL,
    position      TEXT NOT NULL,       -- RB / WR / TE / ...
    nfl_team_abbr TEXT,
    status        TEXT,
    UNIQUE(season_id, gsis_id)
);
CREATE INDEX IF NOT EXISTS ix_players_pos ON nfl_players(season_id, position);

-- ---- rosters (append-only ownership) ------------------------------------
CREATE TABLE IF NOT EXISTS roster_entries (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id        INTEGER NOT NULL REFERENCES seasons(id),
    team_id          INTEGER NOT NULL REFERENCES teams(id),
    asset_kind       TEXT NOT NULL CHECK (asset_kind IN ('PLAYER','TEAM_UNIT')),
    asset_ref        TEXT NOT NULL,    -- gsis_id or NFL abbr
    unit_type        TEXT CHECK (unit_type IN ('QB','K','DEF/ST','C')),
    roster_slot      TEXT NOT NULL CHECK (roster_slot IN ('C','K','DEF/ST','QB','RB','R')),
    acquired_ff_week INTEGER NOT NULL,
    acquired_via     TEXT NOT NULL CHECK (acquired_via IN ('DRAFT','TRADE')),
    released_ff_week INTEGER,          -- NULL = still on roster
    slot_order       INTEGER,          -- stable within-slot rank; traded-in
                                       -- entries inherit the replaced player's
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_roster_active ON roster_entries(season_id, team_id, released_ff_week);
CREATE INDEX IF NOT EXISTS ix_roster_asset  ON roster_entries(season_id, asset_kind, asset_ref, released_ff_week);

-- ---- weekly lineups (the 9 starters we actually score) ------------------
CREATE TABLE IF NOT EXISTS weekly_lineups (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id    INTEGER NOT NULL REFERENCES seasons(id),
    team_id      INTEGER NOT NULL REFERENCES teams(id),
    ff_week      INTEGER NOT NULL,
    roster_slot  TEXT NOT NULL,        -- the slot this start fills (C/K/.../RB/R)
    asset_kind   TEXT NOT NULL,
    asset_ref    TEXT NOT NULL,
    unit_type    TEXT,
    is_rental    INTEGER NOT NULL DEFAULT 0,  -- 1 = filled via an OPEN this week
    submitted_at TEXT,
    submitted_by TEXT,               -- NULL = the manager; else commissioner name
    carried_from INTEGER,            -- set = copied from this week's lineup (not submitted)
    carry_note   TEXT,               -- what the copy couldn't settle, for the commissioner
    UNIQUE(season_id, team_id, ff_week, roster_slot, asset_ref)
);
CREATE INDEX IF NOT EXISTS ix_lineup_week ON weekly_lineups(season_id, ff_week, team_id);
-- Every version of a week's lineup, appended and never rewritten. weekly_lineups
-- holds only the latest; this answers "what did it say before Thursday?" — a
-- question that once came down to memory (Scott, 2026-09-27).
CREATE TABLE IF NOT EXISTS lineup_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id     INTEGER NOT NULL REFERENCES seasons(id),
    team_id       INTEGER NOT NULL REFERENCES teams(id),
    ff_week       INTEGER NOT NULL,
    saved_at      TEXT NOT NULL,       -- UTC ISO
    source        TEXT NOT NULL,       -- submit | trade | open | reverse | carry
    saved_by      TEXT,                -- commissioner's name; NULL = the manager or the system
    starters_json TEXT NOT NULL        -- [{slot, kind, ref, unit, rental}] as saved
);
CREATE INDEX IF NOT EXISTS ix_lineup_history ON lineup_history(season_id, team_id, ff_week);

-- ---- announcements: the commissioner's notes on the main page -------------
-- League-wide, not per season; they stay until removed (league/announcements.py).
CREATE TABLE IF NOT EXISTS announcements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT,                   -- optional headline
    body       TEXT NOT NULL,          -- plain text as typed; the page escapes it
    posted_by  TEXT,                   -- commissioner's name
    created_at TEXT NOT NULL,          -- UTC ISO
    updated_at TEXT,                   -- set when the words were edited
    removed_at TEXT,                   -- NULL = showing; removed ones are kept
    removed_by TEXT,
    playoff_season INTEGER             -- posted during this season's playoffs, and shown
                                       -- only there; NULL = the regular season's
);

-- ---- transactions (trade = permanent, open = one-week rental) -----------
CREATE TABLE IF NOT EXISTS transactions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id      INTEGER NOT NULL REFERENCES seasons(id),
    team_id        INTEGER NOT NULL REFERENCES teams(id),
    ff_week        INTEGER NOT NULL,
    type           TEXT NOT NULL CHECK (type IN ('TRADE','OPEN')),
    position       TEXT NOT NULL,      -- like-for-like slot (RB/R/QB/K/DEF-ST/C)
    out_asset_kind TEXT NOT NULL,
    out_asset_ref  TEXT NOT NULL,
    in_asset_kind  TEXT NOT NULL,
    in_asset_ref   TEXT NOT NULL,
    fee_cents      INTEGER NOT NULL DEFAULT 200,
    reversed       INTEGER NOT NULL DEFAULT 0,   -- commissioner can reverse
    note           TEXT,
    entered_by     TEXT,               -- NULL = the manager; else commissioner name
    created_at     TEXT NOT NULL,
    replaced_by    INTEGER             -- an OPEN superseded by a later Open for the same
                                       -- bye player: no longer a rental, still a move
                                       -- that was made and paid for (2026-10-18)
);
CREATE INDEX IF NOT EXISTS ix_tx_team ON transactions(season_id, team_id, reversed);

-- ---- fees / payments (commissioner records payoffs) ---------------------
CREATE TABLE IF NOT EXISTS payments (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id    INTEGER NOT NULL REFERENCES seasons(id),
    team_id      INTEGER NOT NULL REFERENCES teams(id),
    amount_cents INTEGER NOT NULL,
    note         TEXT,
    applied_by   TEXT,                 -- which admin recorded it
    applied_at   TEXT NOT NULL
);

-- ---- scoring ------------------------------------------------------------
-- Per-asset engine score for a week (box-score line, with breakdown).
CREATE TABLE IF NOT EXISTS asset_week_scores (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id      INTEGER NOT NULL REFERENCES seasons(id),
    ff_week        INTEGER NOT NULL,
    asset_kind     TEXT NOT NULL,
    asset_ref      TEXT NOT NULL,
    unit_type      TEXT,
    points         REAL NOT NULL,
    breakdown_json TEXT,               -- itemized ScoreBreakdown
    yards_allowed  INTEGER,            -- DEF/ST rows: net yards allowed (the game tiebreaker)
    computed_at    TEXT NOT NULL,
    -- unit_type MUST be in the key: one NFL team fields 4 distinct units
    -- (QB, K, DEF/ST, C). Players use '' (never NULL) so the dedup key holds.
    UNIQUE(season_id, ff_week, asset_kind, asset_ref, unit_type)
);

-- NFL games whose stats are locked for scoring. Written the first time a
-- game's play-by-play reaches END GAME with its final score posted; from then
-- on every line from that game is frozen (the commissioner scores from the box
-- score as it stood, never from later corrections).
CREATE TABLE IF NOT EXISTS nfl_game_locks (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id  INTEGER NOT NULL REFERENCES seasons(id),
    ff_week    INTEGER NOT NULL,
    game_id    TEXT NOT NULL,
    home_team  TEXT NOT NULL,
    away_team  TEXT NOT NULL,
    locked_at  TEXT NOT NULL,
    source     TEXT,                   -- 'espn' or 'nflverse': whose box score stands
    verified_at TEXT,                  -- an ESPN lock nflverse has since been compared against
    UNIQUE(season_id, ff_week, game_id)
);

-- Copies of a game's ESPN stat lines at first Final, at lock, and 30 minutes
-- after, to learn whether ESPN still changes a box score after Final
-- (league/settle.py). Record-keeping only; scoring never reads it.
CREATE TABLE IF NOT EXISTS espn_snapshots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id  INTEGER NOT NULL REFERENCES seasons(id),
    ff_week    INTEGER NOT NULL,
    game_id    TEXT NOT NULL,
    event_id   TEXT NOT NULL,
    stage      TEXT NOT NULL,          -- final / lock / plus30
    taken_at   TEXT NOT NULL,
    lines      TEXT NOT NULL,          -- the parsed stat lines, JSON
    UNIQUE(season_id, game_id, stage)
);

-- The commissioner's ruling on a tied game the yards tiebreaker couldn't
-- settle (both DEF/ST on bye, or equal yards allowed).
CREATE TABLE IF NOT EXISTS tiebreak_decisions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id      INTEGER NOT NULL REFERENCES seasons(id),
    ff_week        INTEGER NOT NULL,
    home_team_id   INTEGER NOT NULL REFERENCES teams(id),
    away_team_id   INTEGER NOT NULL REFERENCES teams(id),
    winner_team_id INTEGER NOT NULL REFERENCES teams(id),
    decided_by     TEXT,
    decided_at     TEXT NOT NULL,
    UNIQUE(season_id, ff_week, home_team_id, away_team_id)
);

-- A locked line that the other source later reported differently. Nothing is
-- changed: the commissioner scores from the box score as it stood. It's listed
-- in the commissioner tab so he can adjust by hand if he wants to.
CREATE TABLE IF NOT EXISTS stat_checks (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id      INTEGER NOT NULL REFERENCES seasons(id),
    ff_week        INTEGER NOT NULL,
    asset_kind     TEXT NOT NULL,
    asset_ref      TEXT NOT NULL,
    unit_type      TEXT NOT NULL DEFAULT '',
    locked_points  REAL NOT NULL,
    other_points   REAL NOT NULL,
    source         TEXT NOT NULL,      -- who reported other_points
    noted_at       TEXT NOT NULL,
    other_breakdown TEXT,              -- the other source's itemized lines, used on 'changed'
    resolution     TEXT,               -- NULL = waiting on the commissioner; 'kept' / 'changed'
    resolved_by    TEXT,
    resolved_at    TEXT,
    UNIQUE(season_id, ff_week, asset_kind, asset_ref, unit_type)
);

-- The NFL games behind each FF week, as of the hourly runner's last read of the
-- schedule: kickoff (ISO, US Eastern) and whether the final score is posted.
-- Lets the site say "playing", "game over", or a kickoff time without reading
-- the schedule on every page load.
CREATE TABLE IF NOT EXISTS nfl_week_games (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id  INTEGER NOT NULL REFERENCES seasons(id),
    ff_week    INTEGER NOT NULL,
    game_id    TEXT NOT NULL,
    home_team  TEXT NOT NULL,
    away_team  TEXT NOT NULL,
    kickoff    TEXT,
    final      INTEGER NOT NULL DEFAULT 0,
    UNIQUE(season_id, ff_week, game_id)
);

-- Per-team weekly total: our computed score + the site's posted score.
CREATE TABLE IF NOT EXISTS team_week_scores (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id       INTEGER NOT NULL REFERENCES seasons(id),
    team_id         INTEGER NOT NULL REFERENCES teams(id),
    ff_week         INTEGER NOT NULL,
    computed_points REAL,
    posted_points   REAL,              -- scraped from legacy site (cross-check)
    finalized       INTEGER NOT NULL DEFAULT 0,
    adjusted        INTEGER NOT NULL DEFAULT 0,  -- 1 = commissioner-overridden total
    computed_at     TEXT,
    UNIQUE(season_id, team_id, ff_week)
);

-- ---- schedule (materialized from the rotation once team_numbers set) ----
CREATE TABLE IF NOT EXISTS matchups (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id    INTEGER NOT NULL REFERENCES seasons(id),
    ff_week      INTEGER NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('INTERLEAGUE','CONFERENCE','BYE','NO_PLAY','PLAYOFF')),
    home_team_id INTEGER REFERENCES teams(id),
    away_team_id INTEGER REFERENCES teams(id)   -- NULL for BYE/NO_PLAY
);
CREATE INDEX IF NOT EXISTS ix_matchups_week ON matchups(season_id, ff_week);

-- ---- legacy-site snapshots (append-only, for accuracy cross-check) ------
CREATE TABLE IF NOT EXISTS scrape_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    fetched_at_utc TEXT NOT NULL,
    url            TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    raw_text       TEXT NOT NULL
);

-- ---- key/value settings -------------------------------------------------
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- ---- past champions -----------------------------------------------------
-- 35 seasons predate this app and the champion comes out of the Super Bowl,
-- which nothing here computes, so it is commissioner-entered and keyed by year
-- rather than by season_id.
CREATE TABLE IF NOT EXISTS champions (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    year    INTEGER NOT NULL UNIQUE,   -- 2025 = the 2025-26 season
    label   TEXT NOT NULL,             -- '2025-26'
    team      TEXT NOT NULL,
    runner_up TEXT,
    manager   TEXT,
    note      TEXT
);

-- ---- private OT-Blitz chat (Scott + Drew, draft-day back-channel) --------
CREATE TABLE IF NOT EXISTS chat_messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    author     TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_chat_id ON chat_messages(id);
""" + _PLAYOFF_SQL


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables/indexes if absent. Idempotent."""
    conn.executescript(SCHEMA_SQL)
    migrate(conn)
    conn.commit()


def _crossover_byes(conn: sqlite3.Connection) -> None:
    """Turn the newest season's conference-week byes into the crossover game
    they really are (commissioner, 2026-10-22): each week the Blue team on bye
    plays the Red team on bye. generate_matchups builds it that way now; this
    fixes a season whose schedule was built before. Only the newest season — an
    archived one keeps the records it finished with. Only a week with exactly
    one Blue bye and one Red bye is touched, so running it again does nothing."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='matchups'").fetchone():
        return
    season = conn.execute("SELECT id FROM seasons ORDER BY year DESC, id DESC LIMIT 1").fetchone()
    if not season:
        return
    sid = season[0]
    weeks: dict[int, dict[str, list]] = {}
    for r in conn.execute(
            "SELECT m.id, m.ff_week, m.home_team_id, c.code FROM matchups m "
            "JOIN teams t ON t.id=m.home_team_id JOIN conferences c ON c.id=t.conference_id "
            "WHERE m.season_id=? AND m.kind='BYE'", (sid,)):
        weeks.setdefault(r[1], {}).setdefault(r[3], []).append((r[0], r[2]))
    for wk, by_conf in weeks.items():
        blue, red = by_conf.get("BLUE", []), by_conf.get("RED", [])
        if len(blue) != 1 or len(red) != 1:
            continue
        conn.execute("DELETE FROM matchups WHERE id IN (?,?)", (blue[0][0], red[0][0]))
        conn.execute("INSERT INTO matchups(season_id,ff_week,kind,home_team_id,away_team_id) "
                     "VALUES (?,?, 'INTERLEAGUE', ?, ?)", (sid, wk, blue[0][1], red[0][1]))
    conn.commit()


def _playoff_matchups(conn: sqlite3.Connection) -> None:
    """Let matchups hold playoff games. The table was created with a fixed list
    of game kinds, which SQLite can't alter, so it is rebuilt with the same rows
    (nothing refers to it). Runs once, in one transaction: two web workers can
    start at the same moment, and the second then finds it done."""
    def old():
        r = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='matchups'").fetchone()
        return bool(r) and "'PLAYOFF'" not in r[0]
    if not old():
        return
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        if old():
            conn.execute("ALTER TABLE matchups RENAME TO matchups_old")
            conn.execute("DROP INDEX IF EXISTS ix_matchups_week")
            conn.execute(
                "CREATE TABLE matchups (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "season_id INTEGER NOT NULL REFERENCES seasons(id), ff_week INTEGER NOT NULL, "
                "kind TEXT NOT NULL CHECK (kind IN ('INTERLEAGUE','CONFERENCE','BYE','NO_PLAY','PLAYOFF')), "
                "home_team_id INTEGER REFERENCES teams(id), away_team_id INTEGER REFERENCES teams(id))")
            conn.execute("INSERT INTO matchups(id,season_id,ff_week,kind,home_team_id,away_team_id) "
                         "SELECT id,season_id,ff_week,kind,home_team_id,away_team_id FROM matchups_old")
            conn.execute("DROP TABLE matchups_old")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_matchups_week ON matchups(season_id, ff_week)")
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def migrate(conn: sqlite3.Connection) -> None:
    """Bring an already-created DB up to the current schema. Idempotent and
    safe to call on every startup (adds columns SQLite can't add via
    CREATE TABLE IF NOT EXISTS on a pre-existing table)."""
    # Tables added after the live DB was created (CREATE TABLE IF NOT EXISTS is
    # a no-op where they already exist).
    conn.execute("CREATE TABLE IF NOT EXISTS chat_messages ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, author TEXT NOT NULL, "
                 "body TEXT NOT NULL, created_at TEXT NOT NULL)")
    conn.executescript("""CREATE TABLE IF NOT EXISTS announcements (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    title      TEXT,                   -- optional headline
    body       TEXT NOT NULL,          -- plain text as typed; the page escapes it
    posted_by  TEXT,                   -- commissioner's name
    created_at TEXT NOT NULL,          -- UTC ISO
    updated_at TEXT,                   -- set when the words were edited
    removed_at TEXT,                   -- NULL = showing; removed ones are kept
    removed_by TEXT
);""")
    conn.executescript("""CREATE TABLE IF NOT EXISTS lineup_history (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    season_id     INTEGER NOT NULL REFERENCES seasons(id),
    team_id       INTEGER NOT NULL REFERENCES teams(id),
    ff_week       INTEGER NOT NULL,
    saved_at      TEXT NOT NULL,       -- UTC ISO
    source        TEXT NOT NULL,       -- submit | trade | open | reverse | carry
    saved_by      TEXT,                -- commissioner's name; NULL = the manager or the system
    starters_json TEXT NOT NULL        -- [{slot, kind, ref, unit, rental}] as saved
);
CREATE INDEX IF NOT EXISTS ix_lineup_history ON lineup_history(season_id, team_id, ff_week);""")
    # The old kickoff-lock switch is gone (locks.py); its row is dead weight.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        conn.execute("DELETE FROM settings WHERE key='enforce_locks'")
    conn.execute("CREATE TABLE IF NOT EXISTS champions ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, year INTEGER NOT NULL UNIQUE, "
                 "label TEXT NOT NULL, team TEXT NOT NULL, runner_up TEXT, "
                 "manager TEXT, note TEXT)")
    _crossover_byes(conn)
    _playoff_matchups(conn)
    conn.executescript(_PLAYOFF_SQL)
    if "playoff_season" not in {r["name"] for r in conn.execute("PRAGMA table_info(announcements)")}:
        conn.execute("ALTER TABLE announcements ADD COLUMN playoff_season INTEGER")
    tcols = {r["name"] for r in conn.execute("PRAGMA table_info(transactions)")}
    if tcols and "replaced_by" not in tcols:
        conn.execute("ALTER TABLE transactions ADD COLUMN replaced_by INTEGER")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='champions'").fetchone():
        ccols = {r["name"] for r in conn.execute("PRAGMA table_info(champions)")}
        if "runner_up" not in ccols:
            conn.execute("ALTER TABLE champions ADD COLUMN runner_up TEXT")
    conn.commit()

    # nflverse's 2026 roster spells Arizona "AZ" while its schedule says "ARI",
    # so a season loaded before that was normalised has players whose team never
    # matches nfl_teams — silently no bye week, hence no BYE tag, no Open, and a
    # miscounted bye-flex. Realign any rows already stored.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='nfl_players'").fetchone():
        conn.execute("UPDATE nfl_players SET nfl_team_abbr='ARI' WHERE nfl_team_abbr='AZ'")
        conn.execute("UPDATE nfl_teams SET abbr='ARI' WHERE abbr='AZ' AND NOT EXISTS "
                     "(SELECT 1 FROM nfl_teams t2 WHERE t2.season_id=nfl_teams.season_id "
                     "AND t2.abbr='ARI')")
        conn.commit()

    # Who entered a move: NULL means the manager did it themselves, a name means
    # a commissioner entered it for them (a phoned-in lineup or trade).
    for table, col in (("transactions", "entered_by"), ("weekly_lineups", "submitted_by")):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                        (table,)).fetchone():
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
                conn.commit()

    # Per-game scoring locks, and the markers on a lineup the runner carried
    # forward for a manager who didn't set one (see SCHEMA_SQL).
    conn.execute("CREATE TABLE IF NOT EXISTS nfl_game_locks ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "season_id INTEGER NOT NULL REFERENCES seasons(id), ff_week INTEGER NOT NULL, "
                 "game_id TEXT NOT NULL, home_team TEXT NOT NULL, away_team TEXT NOT NULL, "
                 "locked_at TEXT NOT NULL, UNIQUE(season_id, ff_week, game_id))")
    kcols = {r["name"] for r in conn.execute("PRAGMA table_info(nfl_game_locks)")}
    if "source" not in kcols:
        conn.execute("ALTER TABLE nfl_game_locks ADD COLUMN source TEXT")
    if "verified_at" not in kcols:
        conn.execute("ALTER TABLE nfl_game_locks ADD COLUMN verified_at TEXT")
    conn.execute("CREATE TABLE IF NOT EXISTS tiebreak_decisions ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "season_id INTEGER NOT NULL REFERENCES seasons(id), ff_week INTEGER NOT NULL, "
                 "home_team_id INTEGER NOT NULL REFERENCES teams(id), "
                 "away_team_id INTEGER NOT NULL REFERENCES teams(id), "
                 "winner_team_id INTEGER NOT NULL REFERENCES teams(id), decided_by TEXT, "
                 "decided_at TEXT NOT NULL, UNIQUE(season_id, ff_week, home_team_id, away_team_id))")
    conn.execute("CREATE TABLE IF NOT EXISTS espn_snapshots ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "season_id INTEGER NOT NULL REFERENCES seasons(id), ff_week INTEGER NOT NULL, "
                 "game_id TEXT NOT NULL, event_id TEXT NOT NULL, stage TEXT NOT NULL, "
                 "taken_at TEXT NOT NULL, lines TEXT NOT NULL, "
                 "UNIQUE(season_id, game_id, stage))")
    conn.execute("CREATE TABLE IF NOT EXISTS stat_checks ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "season_id INTEGER NOT NULL REFERENCES seasons(id), ff_week INTEGER NOT NULL, "
                 "asset_kind TEXT NOT NULL, asset_ref TEXT NOT NULL, "
                 "unit_type TEXT NOT NULL DEFAULT '', locked_points REAL NOT NULL, "
                 "other_points REAL NOT NULL, source TEXT NOT NULL, noted_at TEXT NOT NULL, "
                 "UNIQUE(season_id, ff_week, asset_kind, asset_ref, unit_type))")
    ccols = {r["name"] for r in conn.execute("PRAGMA table_info(stat_checks)")}
    for col in ("resolution", "resolved_by", "resolved_at", "other_breakdown"):
        if col not in ccols:
            conn.execute(f"ALTER TABLE stat_checks ADD COLUMN {col} TEXT")
    conn.execute("CREATE TABLE IF NOT EXISTS nfl_week_games ("
                 "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                 "season_id INTEGER NOT NULL REFERENCES seasons(id), ff_week INTEGER NOT NULL, "
                 "game_id TEXT NOT NULL, home_team TEXT NOT NULL, away_team TEXT NOT NULL, "
                 "kickoff TEXT, final INTEGER NOT NULL DEFAULT 0, "
                 "UNIQUE(season_id, ff_week, game_id))")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='weekly_lineups'").fetchone():
        lcols = {r["name"] for r in conn.execute("PRAGMA table_info(weekly_lineups)")}
        for col, typ in (("carried_from", "INTEGER"), ("carry_note", "TEXT")):
            if col not in lcols:
                conn.execute(f"ALTER TABLE weekly_lineups ADD COLUMN {col} {typ}")
    conn.commit()

    has_roster = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='roster_entries'").fetchone()
    if has_roster:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(roster_entries)")}
        if "slot_order" not in cols:
            conn.execute("ALTER TABLE roster_entries ADD COLUMN slot_order INTEGER")
            conn.commit()

    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='team_week_scores'").fetchone():
        tcols = {r["name"] for r in conn.execute("PRAGMA table_info(team_week_scores)")}
        if "adjusted" not in tcols:
            conn.execute("ALTER TABLE team_week_scores ADD COLUMN adjusted INTEGER NOT NULL DEFAULT 0")
            conn.commit()

    # asset_week_scores originally keyed without unit_type, so an NFL team's
    # four units (QB/K/DEF/ST/C) collapsed onto one row. Rebuild if the unique
    # key is missing unit_type; the table is a cache, so re-ingest repopulates.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='asset_week_scores'").fetchone():
        keyed_by_unit = False
        for idx in conn.execute("PRAGMA index_list(asset_week_scores)"):
            if idx["origin"] == "u":
                icols = {r["name"] for r in conn.execute(f"PRAGMA index_info('{idx['name']}')")}
                if "unit_type" in icols:
                    keyed_by_unit = True
        if not keyed_by_unit:
            conn.executescript(
                "DROP TABLE asset_week_scores;\n"
                "CREATE TABLE asset_week_scores (\n"
                "  id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                "  season_id INTEGER NOT NULL REFERENCES seasons(id),\n"
                "  ff_week INTEGER NOT NULL, asset_kind TEXT NOT NULL,\n"
                "  asset_ref TEXT NOT NULL, unit_type TEXT, points REAL NOT NULL,\n"
                "  breakdown_json TEXT, computed_at TEXT NOT NULL,\n"
                "  UNIQUE(season_id, ff_week, asset_kind, asset_ref, unit_type));")
            conn.commit()

    # DEF/ST net yards allowed, kept for breaking tied games (tiebreak.py).
    # After the rebuild above, which recreates the table without it.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='asset_week_scores'").fetchone():
        acols = {r["name"] for r in conn.execute("PRAGMA table_info(asset_week_scores)")}
        if "yards_allowed" not in acols:
            conn.execute("ALTER TABLE asset_week_scores ADD COLUMN yards_allowed INTEGER")
            conn.commit()


# The 22 teams, by conference (names from the league site).
TEAMS_BY_CONF = {
    "BLUE": ["BarnBurners", "SteelCurtain", "MuddyChicks", "Ralph", "Hellman",
             "BGH", "Pike", "LowRiders", "OT Blitz", "Shuffling Crew", "TightEnds"],
    "RED": ["Smith", "Cooper", "Ribears", "Juggernuts", "TallBears", "Mooners",
            "BigDitkas", "Eddy's Pats", "D&D", "TTS", "Refs"],
}


def seed_reference(conn: sqlite3.Connection, year: int = 2026,
                   label: str = "2026-27") -> int:
    """Seed conferences, the season, the 22 teams, and the two commissioners
    if they don't already exist. Returns the season id. Idempotent.

    team_number, draft_slot, and passcode_hash are left NULL — they're set on
    draft day / at manager onboarding.
    """
    for code, name in (("BLUE", "Blue Conference"), ("RED", "Red Conference")):
        conn.execute("INSERT OR IGNORE INTO conferences(code, name) VALUES (?, ?)",
                     (code, name))

    conn.execute(
        "INSERT OR IGNORE INTO seasons(year, label, current_ff_week, status) "
        "VALUES (?, ?, 0, 'setup')", (year, label))
    season_id = conn.execute("SELECT id FROM seasons WHERE year=?", (year,)).fetchone()["id"]

    conf_ids = {r["code"]: r["id"] for r in conn.execute("SELECT id, code FROM conferences")}
    for code, names in TEAMS_BY_CONF.items():
        for nm in names:
            conn.execute(
                "INSERT OR IGNORE INTO teams(season_id, name, conference_id) "
                "VALUES (?, ?, ?)", (season_id, nm, conf_ids[code]))

    for admin in ("Steve", "Scott"):
        exists = conn.execute("SELECT 1 FROM admins WHERE name=?", (admin,)).fetchone()
        if not exists:
            conn.execute("INSERT INTO admins(name, created_at) VALUES (?, ?)",
                         (admin, _now()))

    conn.commit()
    return season_id
