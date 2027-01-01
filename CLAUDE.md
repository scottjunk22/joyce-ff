# Joyce Fantasy Football

Local tool for a 22-team, hand-run fantasy football league (Steve Joyce's
league, 36th season). Draft assistance, weekly lineups, trades, and
league-wide team tracking.

**This project is standalone.** Do not import from, reference, or reuse code
from any other project on this machine.

## League facts that drive everything
- 22 teams, two 11-team conferences/divisions (Blue/Red). 15-game season.
- **DRAFT IS PER DIVISION (11 teams), SEPARATE POOLS.** Each division holds its
  own draft from the FULL NFL pool; the same NFL player/team-unit can be owned
  in BOTH divisions at once. So all draft math (replacement, VOR, scarcity) is
  11-team, NOT 22. Our team OT Blitz drafts in the Blue division vs 10 others.
  The 22-team number only governs season structure (standings/schedule/SB).
- 8 of 11 make playoffs per conference. Tiebreak: H2H > conf record >
  total conf pts > coin flip.
- **Drafted roster (11):** C(coach), K, DEF/ST, QB, RB x3, R x4.
- **Weekly starters (9):** C, K, DEF/ST, QB, RB x2, R x3. The "bench" is only
  the 1 RB + 1 R you don't start. No separate bench, no IR.
- **C/K/DEF/QB are NFL TEAM UNITS, not individual players.** You own
  "Seattle's QB room", "New England's kicker", "the Saints DEF/ST", a coach.
  All of a team's passing production aggregates to its QB slot. Backups
  scoring for you carry no individual injury risk. ~32 of each exist; only
  ~11 owned per division -> team units are ABUNDANT (two-thirds available),
  NOT scarce. (The original brief's "extreme scarcity" assumed a shared
  22-team pool; the per-division separate-pool draft overturns that.)
- RB and R slots are individual players. R = WR + TE combined, no limits
  (0-4 TEs allowed).
- Coach scores 3 pts per NFL team win (a 14-win team's coach = 42 pts).
- **SCORING IS THRESHOLD-BASED, NOT PER-YARD.** 74 rush yds = 0 pts.
  75 = 2 pts. See `joyce_ff/scoring/rules.py` for the full ladder.
- **Therefore: NEVER average yardage and then score it.** Model the per-game
  distribution and integrate against the step function.
- Replacement level is calibrated for ONE DIVISION = 11 teams (22 started RB,
  33 started R; 33 rostered RB, 44 rostered R). Public rankings/ADP are for
  10-12 teams and DO NOT apply.
- **Replacement is the first asset still AVAILABLE, i.e. N+1, not N.** 33 RBs
  get drafted, so the 33rd is the LAST ONE TAKEN and the replacement is the
  **34th** — likewise the **45th** R and the **12th** of each team unit (11 of
  ~32 owned). VOR = proj - that. Getting this wrong is an easy off-by-one (it
  shipped that way once) and it is not cosmetic: each slot's baseline moves by
  a different amount, so it changes cross-position ordering. The same N+1 index
  is used for the shrinkage prior, so both mean the same thing.
- Full rulebook: see `BRIEF.md.txt` and `joyce_ff/scoring/rules.py`.

## Stack
- Python 3.12 + SQLite, local web UI, no cloud services, no accounts.
- Scoring engine (Phase 1) has ZERO runtime dependencies (pure functions).
- Python lives at `.venv/` (created locally; not committed).

## Commands
- Run tests:  `python -m pytest`   (or `make test` / `./run.ps1 test`)
- Validate scoring vs site:  `python manage.py validate`  (Phase 1 harness)
- Sync data:  `python manage.py sync`   (one polite fetch per run)
- Run UI:  `python manage.py run`   (Phase 2+)

## Conventions
- League site https://joyce401.jimdofree.com/ is READ ONLY. Cache
  aggressively, one fetch per run. Never post to it or log in.
- Site HTML is hand-maintained and inconsistent. Parse defensively, fail
  loudly, never guess at an unparseable value.
- Every scrape appends a timestamped snapshot. Never overwrite history —
  the diffs are how we detect roster moves.
- **Never invent a stat or projection.** A failed source is a VISIBLE ERROR,
  not a plausible-looking made-up number. A blank cell is fine.
- Show the reasoning behind every recommendation (see `ScoreBreakdown`).
- Timestamp all data in the UI so staleness is visible.
- NFL stats come from nflverse (same official numbers as nfl.com, packaged
  for programmatic use); cached to SQLite.
- WEEKLY SCORING reads ESPN's public game feed first (joyce_ff/data_sources/
  espn.py): complete within minutes of the final whistle, where nflverse's
  scheduled updates run hours late, get skipped, or fail. nflverse is the
  backup and the later cross-check. A game locks from whichever source first
  has it complete; ESPN locks only after 10 minutes at Final and only if every
  scoring play is classified and every player with stats is matched. ESPN is
  unofficial — it rejects a descriptive User-Agent (use plain "Mozilla/5.0").
  The draft board / projections stay on nflverse history.

## Open questions status (commissioner = Scott's dad)
Answered: Q1 (team units ✓), Q2 (R=WR+TE, no limits ✓), Q3 (no bench/IR ✓),
Q4 (1pt/50yds beyond 450 passing ✓), Q5 (DEF/ST gets ST pts; duplicate pts
across owners ✓), Q6 (draft order ✓, card-draw table in joyce_ff/draft),
Q7 (waivers ✓), Q8 (no trades ✓), Q10 (team = OT Blitz ✓).
Still open: our draft SLOT for 2026-27 (the Spades card, drawn on draft day).
Answered 2026-12-31: the STANDINGS tiebreak. Wins > head-to-head among ALL the
tied teams > conference record (crossover not counted) > points scored in
CONFERENCE GAMES ONLY (standings conf_pf; it used to be all games). NOTHING
after that: Scott had the alphabetical coin-flip stand-in removed, so teams
level on all three come out in no meaningful order and the commissioner
settles it. In a 3+ team tie, head-to-head is counted ONCE across the group;
two left level go to conference record, not back to their own game (Pike
finished above Hellmann in Week 14 though Hellmann beat Pike). Standings
columns: W-L, Conf, Conf PF, then PF/PA combined in grey (all games), with the
tiebreak order spelled out under the tables. Up to 1100px wide (phones, tablets)
PF/PA sits UNDER Conf PF instead: six columns looked scrunched on Scott's phone.
Q9 schedule STRUCTURE now known (see below); only the 2026-27 FF-week/NFL-week
offset needs confirming.

### Q6 — Draft order (confirmed 2026-08-08)
- Card-draw: each team draws a Spades card 1-11 = their pick SLOT. The table
  maps slot -> pick number per round (11 rounds, 4-round repeating cycle).
  Reduced from dad's 12-team PDF by dropping the 12th slot (Scott fixed a
  transcription error in R4/R8). Encoded + validated in joyce_ff/draft/order.py.
- Live pick grid built (web UI "Draft Room"): on-the-clock, your next pick +
  picks-until, roster fill, best-available-for-need, and "won't survive to
  your next pick" at-risk line. Our slot is TBD until draft day.

### Q9 — Schedule structure (from the 2025-26 schedule, confirmed 2026-08-08)
- 15 FF games. FF Weeks 1-4 = INTERLEAGUE (Red vs Blue, opposite conference);
  FF Weeks 5-15 = CONFERENCE 11-team round-robin (5 games + 1 bye each week);
  FF Week 16 = No Play. Matchups set by Team# draws, not the NFL schedule.
- 2025-26 ran FF Weeks 1-15 over NFL Weeks 3-17 (NFL Weeks 1-2 = FF pre-season,
  NFL Week 18 = No Play). Encoded in `joyce_ff/schedule/`. The FF-Week-1 =
  NFL-Week-3 offset is assumed for 2026-27 (ASSUMPTION: confirm per season).
- NOTE: the 2025-26 Excel had a typo (FF Wk1 R10 vs B13 -> should be B3);
  Scott corrected it in the file. The scanned PDF is the source of truth.
Engine assumptions awaiting confirmation live in `rules.ASSUMPTIONS` and are
what the Phase-1 reconciliation is designed to arbitrate.

### Q7 — Waivers / free agency / lineup locks (confirmed 2026-08-08)
- First-come, first-serve. Any owner may swap one of their own players for an
  available one at any time, as long as the pickup's NFL game hasn't started.
- No waiver deadline/priority/FAAB.
- Lineup lock is PER PLAYER at his game's kickoff: starters due Sunday noon,
  but a Thursday-night player must be started before his Thursday game begins.

### Q8 — Trades (confirmed 2026-08-08)
- No trade rules; trading effectively doesn't happen in this league.
- => Phase 4 (trade analyzer/finder) is DE-SCOPED unless requested later.
  Still scrape the Trade Offers page for completeness.

### Draft-day mechanics (confirmed 2026-08-08)
- Two separate draws per team on draft day:
  1. A **Team #** -> determines that team's SCHEDULE (whom they play).
     OT Blitz was Team #4 in 2025-26.
  2. A **draft-order #** -> determines pick position for drafting players.
- 2026-27 draft has not happened yet; both numbers are TBD for us.

## Decisions made
- 2026-12-31: THE PLAYOFFS (commissioner's rules via Scott; design from mockups).
  RULES. Top 8 per conference; rounds are the NFL's playoff weekends, stored as
  FF weeks 17-20 = NFL weeks 19-22 (schedule/postseason.py; FF 16 / NFL 18 is
  off). 1v8 2v7 3v6 4v5, then RESEED every round: best left plays lowest, no
  bracket. REDRAFT EVERY ROUND, Blue and Red separate pools, nine spots, all
  start: C K DEF/ST QB 2RB 3R. Up to 3 keepers from the roster just played with,
  any position, named before the first pick; picks go 1 to 8 every round (no
  snake) by ORIGINAL seed until each team is full. The 3 teams that missed the
  playoffs put their players in the pool. A player on a first-round NFL bye may
  be drafted and scores 0. SUPER BOWL: one shared pool, no keepers; better
  regular-season record picks first, then head-to-head if they met, conference
  record, conference points. Ties: the DEF/ST yards tiebreak. Moves only through
  the commissioner: like for like, not on another team in that draft pool,
  neither game started, free move if any of the 5 is left, else $2. PAYOUTS PER
  ROUND ARE NOT KNOWN YET (Scott asked his dad) - nothing is hard-coded.
  HOW IT WORKS (league/playoffs.py). A playoff roster IS that week's
  weekly_lineups, so scoring and box scores are unchanged; roster_entries stays
  as it was after Week 15 (round 1's keepers come from it). The draft being
  entered is playoff_draft, seen only by the commissioner until posted. Who is
  up is worked out from the picks (fewest made, then seed), never stored, so a
  pick taken back or made out of order sorts itself out. sync() runs after every
  scoring run and every commissioner change: it freezes the seeds once Week 15 is
  final with no undecided ties, builds each round when the one before is final,
  and records the champion (never over a hand-entered row). It never moves a
  matchup once that conference's draft has begun; the commissioner gets a card
  instead, and "Start over" rebuilds it. Teams dead level for a seed (or for the
  Super Bowl's first pick) are his call, also a card.
  THE SITE. One Week menu with the rounds on top; no regular-season/playoffs
  switch. Both clocks move to a round at 6am CT Tuesday. Playoff pages: Blue then
  Red with seeds, "Final regular season standings", no Lineup or Trade/Open
  buttons, a fresh "Playoff transactions" list, no Elimination Pool. Regular
  Trades, Opens and lineups are refused from week 17 on. ANNOUNCEMENTS posted
  during the playoffs show only there (announcements.playoff_season), and the
  regular season's stay with the regular season. First-round byes are worked out
  (best record in each NFL conference not in a Wild Card game). NO printed draft
  sheet: his dad has his own system. Rehearsed end to end on real 2025 games.
- 2026-12-31: BLUE RACE POP-UP, WEEK 15 OF 2026-27 ONLY (Scott, from mockups):
  "11 teams. 8 playoff spots. 1 week left." with teams by W-L record, when the
  site opens. 40 seconds (counted only while the tab is in front) or closed by
  hand; once a day per browser; ends by itself Sunday 2027-01-03 noon Central.
  Its button scrolls to the "Who Needs What" announcement and is hidden if that
  isn't posted. ?race=1 shows it again. All in dashboard.html (raceMaybe, .race);
  safe to delete after that Sunday.
- 2026-12-31: ENTRY FEE REMINDER (Scott; his dad's announcement naming who owed
  had slipped below the two that show). Until $80 is recorded: an amber "$80
  due" tag by the name in the standings (everyone sees it) and "Your $80 entry
  fee hasn't been received. Please pay the Commissioner." atop that team's Set
  Lineup and Trade/Open. ENTRY FEE ONLY, never move fees; a part payment shows
  the rest. Starts in WEEK 14, every season
  (ENTRY_DUE_FROM_WEEK). Not for the Mooners (Dad's own team, ENTRY_DUE_EXEMPT)
  or a past season. No deadline. repo.entry_due_cents.
- 2026-12-31: WEEK 15 TRANSACTION RULE (commissioner; EVERY season, Week 15
  ONLY). It is the last regular-season week, so moves close early to stop teams
  stacking rosters for the playoffs. (1) No Trades or Opens after NOON CENTRAL
  on Week 15's Sunday (2027-01-03 this season). (2) Before that, a player whose
  own game has kicked off (Thursday, Saturday) can't be traded away, starter or
  bench, even though Weeks 1-14 allow it. (3) A player who has ALREADY kicked
  off may be picked up, but only for a BENCH player (not in the Week 15 lineup)
  whose own game hasn't started; so at most one RB and one receiver per team,
  and never a unit. A pickup made before kickoff needn't be started. Lineups are
  unaffected. The commissioner is exempt. repo._closing_week_check +
  closing_week (CLOSING_WEEK=15); banner on the move screen. Moves STAY closed
  after that Sunday until Scott says: the lineup week never leaves 15, so
  whatever adds playoff weeks must decide about moves on purpose.
- 2026-10-22: CONFERENCE WEEKS 5-15 (commissioner, from mockups).
  (1) CROSSOVER: the rotation's conference "bye" isn't one — the Blue team on
  bye (same Team # in both conferences) plays the Red one. Stored as an
  INTERLEAGUE matchup (Blue home), so it counts in the overall W-L and NOT the
  conference record, exactly like Weeks 1-4; tie rule as any game.
  standings.generate_matchups builds it; schema._crossover_byes converts an
  already-built season's BYE pairs on migrate — NEWEST season only, so an
  archived season keeps the records it finished with. The scoreboard puts it
  last and labels it "crossover", each name tagged Blue/Red. Week 5 was already
  under way (TallBoys B#11 vs D&D R#11) when it shipped.
  (2) WEEKLY HIGH SCORE: $10 to each conference's top score, Weeks 5-15 only
  (no playoff weeks); a tie splits it in whole cents ($3.33 three ways); every
  team counts for its OWN conference, crossover teams included. Only a
  FINALIZED week pays, and it's derived from the scores each time, never
  stored — a stat correction that changes the leader moves the $10 (Dad: yes).
  It's a credit like the pool payout: _account winnings = pool + high scores,
  so the account and the commissioner's "still owed" tile both net it (that
  tile used to ignore winnings). Shown: a green "Blue high · $10" / "$5 tie"
  tag on the card once the week is final, a "⭐ Weekly high score · Wk 5, Wk 8
  (tie)" line in the team's account, and a "Weekly high scores" fold in the
  commissioner's Money (each week + season totals). standings.weekly_high_scores.
  (3) EARLY GAMES: anything kicking off before NOON CENTRAL on the week's
  Sunday is early — Thursday, Friday/Saturday, and the 8:30 AM international
  games (Paris Oct 25, Madrid Nov 8, Munich Nov 15). The Thursday rule applies
  to all of them: banner line, card label ("8:30 AM player" for a Sunday one),
  Set Lineup's amber note. "No lineup" now means NOT SUBMITTED BY THE MANAGER
  (a copy from last week doesn't count): the copy is made at Thursday's
  kickoff, so by Sunday morning every team has one and the old test would never
  fire. The banner reads "no lineup submitted yet". No city in the line — the
  site doesn't store where a game is played.
- 2026-10-11: ANNOUNCEMENTS (Scott, for his dad). A section on the main page
  BETWEEN the scoreboard and the standings; the commissioner writes them in a
  FOLDED row at the top of the commissioner tab's folds (kept folded so the tab
  stays clean). Scott's answers from the mock: headline OPTIONAL; the TWO newest
  show, older ones behind "Show N older announcements"; they NEVER expire — he
  removes them himself; web addresses stay plain text (no auto-links; revisit
  if he starts pasting them); NO highlight on the newest (the order and the
  date say which is new). No announcements = no section, not even the heading.
  Each shows "Steve · Sun, Oct 11" (who posted, Central date). League-wide, not
  per season. Edit overwrites the words (marked "edited" in his list only);
  Remove hides it but keeps the row (removed_at/by). The text is stored as
  typed and ESCAPED ON THE PAGE (escH) — the first place the site shows free
  text a person typed, so never print it raw. Limits: headline 80, message
  1500. What he has typed is held in JS (ANN) because the tab redraws after
  every button press. Code: league/announcements.py, /api/admin/announcement
  (+ /<id>, /<id>/delete), `announcements` in /api/state.
- 2026-09-20: LIGHT MODE (Scott; his dad's screen is light). The site follows
  the device (dark is the default look). In light mode: the header AND the
  champion band stay dark navy (gold lettering on the band) so both themes open
  the same way; accents get light-only shades (--good #15803d, --warn #b45309,
  --bad #c62828); and NOTHING that sits directly on the page uses a see-through
  color-mix tint — amber over the blue-grey page turns muddy mauve, red turns
  dusty. Page-level blocks get solid fills instead (amber alerts #fff6dd with a
  #e0a02c border, heading amber / sentence near-black; Elimination Pool solid
  rose #fdeef0, payout solid green). Tints inside white pop-ups are fine and
  were left alone (box score checked side by side — matches dark). The
  overrides live at the END of each stylesheet: same specificity as the rules
  they replace, so they must come after them. Dark mode is never touched.
- 2026-09-19/20: ECR ON THE BOARD (OT-Blitz platform only). FantasyPros
  rest-of-season rankings are IMPORTED from a CSV Drew downloads while logged
  in — never scraped (their ToS; their points are PPR and meaningless here). We
  take the ORDER only: `manage.py import-ecr <csv>` -> data/ecr.json, then
  `board-cache` merges it (joyce_ff/projections/ecr.py). Their positions map to
  our slots: RB->RB, WR/TE->R, a ranked QB or K -> that TEAM's unit (best-ranked
  of that kind), DST -> DEF/ST; nothing ranks coaches. Names match on squashed
  case/punctuation/suffixes plus a hand-checked NAME_ALIAS, and an unmatched row
  is REPORTED ("400 of 404 matched"), never guessed. The board opens sorted by
  ECR when an import exists; the second column is Tier in VOR order and our
  "VOR #" in any other, so their rank sits beside ours. Players with no NFL
  history (rookies) have no VOR and now appear at the END of the merged Overall
  list in ECR order, blank rank of ours. The Valuation Board also strikes
  through whoever the draft has taken, refreshing every 30s while it's open.
- 2026-09-18: UNFINISHED DRAFT SLOTS (commissioner). A manager may leave the
  draft with a slot empty and settle it days later; Scott enters it in the Draft
  Room whenever, no time gate. (1) Nobody drafts a player he wants to start
  after that player's game has kicked off. (2) A late pick whose Week-1 game has
  started may NOT start that week — already enforced: the kickoff lock refuses
  him in set_lineup whether he arrived by draft, trade or Open. (3) A missing
  RB or receiver is harmless (3 R rostered = 3 started); a missing C/K/DEF/QB
  makes EVERY lineup illegal (lineup_problem), so that team can't submit at all
  and scores 0 for the week, not 0 for the slot. (4) Fix for a Red manager with
  a Thursday player and no DEF/ST: draft him a placeholder unit so he can
  submit, then before the placeholder's game starts ✕ it in the Draft Room,
  enter the real one, AND RESUBMIT that team's lineup as commissioner — the
  removed unit stays in the saved lineup otherwise and would score (same shape
  as the Judkins row). Draft-Room ✕/Undo are free: no fee, no move against the
  5, nothing in the moves list. (5) All empty draft slots settled by NOON CT
  SUNDAY 2026-09-27 (FF Week 1's Sunday), which is why "play 8 starters with an
  empty unit slot" was considered and NOT built — no team reaches a kickoff
  without a DEF/ST. Revisit only if someone misses the deadline.
- 2026-09-16: ROSTERS PAGE (/rosters, footer link "Rosters"). All 22 rosters
  from the live roster tables (a trade shows immediately), Blue then Red, teams
  in TEAM # ORDER (2026-09-24: the draft-day draw that sets the schedule; it had
  nowhere else to live. Each card wears a "TEAM 4" band above its header in a deeper shade of the
  conference colour; header = name + W-L; the line below
  carries the titles on the left and "5th in Blue" on the right, green in playoff
  position and blank until a week has been played, so the two numbers can't be
  read as each other. Unnumbered teams sort last), no manager names. Card header tinted by conference with
  "#seed · W-L" (seed green in playoff position), and under the name a
  fixed-height title line "🏆 2010 · 2013" (ending years, oldest first,
  "defending" tag on the holder; empty but same height for teams without a
  title, so position rows line up). Renamed champions via titles.ALIASES
  (commissioner 2026-09-16): Chaos=TightEnds, Sparky's Return=BigDitkas,
  TKatich=Juggernuts, RIP (Tallmans; co-owned by MuddyChicks & TallBears) =
  TallBears. A title whose winner SHARES a name with a different team playing
  today can't use ALIASES (it would give both teams the same history) — those
  move by year in titles.BY_YEAR: 2007-08's "Smith" is today's **Refs**, not
  the Smith now playing (commissioner 2026-09-20). Lineup-week tags: BYE,
  OPEN rental under the covered player, NEW for a player traded in that week.
  "Find a player" searches the whole pool: "Blue: OT Blitz · Red: available".
- 2026-09-16: BYE QB/K FLEX (commissioner). A QB or K on bye and NOT covered by
  an Open may give its slot to an extra rostered RB or receiver (manager's
  choice); both on bye frees two. Still 9 starters; C and DEF/ST always start.
  Combines with the RB/receiver flex (repo.lineup_problem: remove one RB-or-R
  per slot given up, the rest must be 2+3 or an allowed flex). The copy at first
  kickoff fills a bye QB/K from the bench (most recently started; a tie goes to
  the commissioner as a carry note) and reverts to the last standard lineup
  once he's back. Set Lineup lets a bye QB/K be benched. Box scores always show
  the same nine slots (C K DEF/ST QB RB RB R R R) so rows line up across teams:
  an extra starter fills the slot he covers, tagged with his real position and
  "· for Buffalo QB" or "· bye flex", tappable for the reason; an unfilled slot
  shows "no starter" (webapp _box_in_slots; display only, roster_slot unchanged).
  2026-10-10 (Scott): a starter on BYE shows a DASH in the box score, not 0,
  until the week is settled. His 0 isn't final — an Open can still cover him, or
  a bye QB/K's slot can go to a bench player — and a bold 0 beside the BYE tag
  read as a game already played (Low Riders' copied Week 3 lineup: KC K and KC
  DEF/ST). Once the week settles every row's state is "final" and he reads 0.
  Box score only (dashboard counts()); the team total is the same either way,
  and the commissioner's Weekly points still shows 0 on a bye.
- 2026-09-16: 48-HOUR RE-ACQUIRE (commissioner). A team can't TRADE back a
  player (or unit) it traded away within 48 hours — closes renting a player via
  two trades around kickoff. Applies to trades the commissioner enters too.
  Opens are exempt (a rental for a bye player). A reversed trade doesn't count.
  The Trade list greys him out: "you traded him · back Tue at 11:55 AM".
- 2026-09-16: PLAYER POOL REFRESH. nfl_players was only copied from nflverse's
  roster at "Start new season", so a traded NFL player kept his old team (wrong
  bye, game time and KICKOFF LOCK — exploitable) and call-ups/signings couldn't
  be picked up. The hourly job now runs setup.refresh_nfl_players once per
  Central day, before scoring: existing players' team/position/status/name
  follow the roster, new RB/WR/TE are added, nobody is ever removed. nflverse's
  roster can lag a real move by about a day. Failure is logged, never stops
  scoring.
  2026-10-05: UNSIGNED PLAYERS (Scott; Tyreek Hill, no team, last a Dolphin).
  The refresh only knows players nflverse lists THIS season, so an unsigned
  veteran isn't in the pool. `manage.py add-player "<full name>" [id]`
  (setup.add_free_agent) puts him in with NO TEAM — not his old club, which
  would show that club's game time and lock him at its kickoff. No team = "no
  game", no bye, no lock, no points; the site already copes with the blank. His
  OFFICIAL id is looked up in nflverse's rosters for this season or the three
  before, never typed or invented, so when he signs the refresh updates the
  same entry (it matches on id) and there is no second Tyreek Hill. A name
  nflverse doesn't know, or one shared by two players (pass the id), is refused.
  Live database only. Considered and left out: setting a team by hand. KNOWN
  GAP: between his signing and nflverse listing him he has no team, so he does
  NOT lock at kickoff. Whether an unsigned player may be picked up at all is the
  commissioner's call.
- 2026-09-27: A TOUCHDOWN BELONGS TO WHOEVER SCORED IT. The nflverse reader
  counted receiving TDs by the play's receiver and rushing TDs by its ball
  carrier. On a hook-and-lateral they differ: Evans caught 2 yards and pitched
  to Samuel, who ran 80 and scored — nflverse gave Evans 2 TDs and Samuel 0,
  and the cross-check raised a stat check (posted 6, "second source" 12).
  ESPN was right; Keep. player_week_stats now counts TDs by td_player_id;
  the passer still gets his TD pass. Across all 2025 + 2026 PBP every TD has a
  scorer id and none differ from the receiver/carrier, so board history is
  unchanged. Such a check can come in PAIRS — the scorer's line short by the
  same TD — and both want Keep, not Change.
  2026-09-29, commissioner: a LATERAL IS NOT A TD PASS. On a hook-and-lateral
  the touchdown pass stays with the QB who threw the forward pass (the QB slot),
  as the NFL scores it; the player who pitched it gets nothing for the pitch.
  The "RB/receiver who throws a TD pass gets 3" rule covers forward passes only.
- 2026-09-27: UNSAVED LINEUP CHANGES. Ribears switched Downs/Diggs on screen,
  closed Set Lineup, and believed it saved; the access log showed one save
  (Friday, Diggs) and nothing after. Set Lineup now compares the screen with
  what's saved: changed rows get a blue dot + tint, the Ready line adds
  "· N changes not saved yet" (or "· not submitted yet" for a week never
  submitted), and Submit gets a halo. Closing (×, tap outside, Escape) or
  switching weeks with changes pending shows an in-window prompt naming them —
  "Go back and submit" / "Close without saving". Not asked: past weeks a manager
  can't change, an unsubmitted week he only looked at (no chip touched), and
  code closing it after a successful save (closeM() direct; people go through
  tryCloseM()). The commissioner override is unchanged: signed in on the
  Commissioner tab, his passcode in the PIN box saves with no kickoff locks.
- 2026-09-27: "CAN'T START UNTIL NEXT WEEK" IS JUDGED AT THE TRADE'S OWN TIME.
  The rule (a man traded in for one who had ALREADY PLAYED can't start that
  week) was checked against whether the traded-away man's game had started
  NOW — so every trade made before kickoff turned into a block the moment his
  game began, days later (Eddy's Pats NYJ->SF DEF/ST Thursday, Barn Burners
  Schultz->McLaurin Thursday, Hellmann NYG->LAR QB Monday: all blocked from
  Sunday noon). repo.played_before_trade compares the kickoff in
  nfl_week_games with transactions.created_at; both the Set Lineup chip and the
  set_lineup check use it. No kickoff on record = not blocked.
- 2026-10-04: "NEXT WEEK" IS ABOUT THE ROSTER SPOT, NOT THE SINGLE TRADE
  (Scott). A spot is USED for the week once a player in it was on the roster
  when his own game kicked off — STARTING OR BENCHED (the team had him to choose
  from; trading a benched man who has played for a fresh one is the "4th RB").
  Whoever comes into a used spot waits until next week, and so does whoever is
  traded for him, through any number of trades. A player picked up AFTER his
  kickoff was never the team's to start and does NOT use the spot, so trading
  him on is a redo — same as trading the original man straight for the last one.
  Judging each trade alone ("had the man traded away played?") got both ends
  wrong: it blocked the redo (TallBoys: Croskey-Merritt -> Judkins during
  Judkins' Thursday game -> Merritt back Sunday 8:11 AM, shown NEXT WEEK; Scott
  corrected that lineup by hand), and it let a second trade free a used spot
  (start St. Brown Thursday -> Parkinson, waits -> Downs before Parkinson's
  game: Downs could start, a 5th receiver). repo.waiting_for_next_week walks the
  week's trades in order and is the ONE place that decides it, for the Set
  Lineup chip and the submit check. When a man joined comes from
  roster_entries.created_at; unreadable = taken to have been there all along
  (the stricter reading). The commissioner is still exempt in set_lineup, but a
  NEXT WEEK chip is dead for him too.
  THE SENTENCE (same day, Scott picked it from a phone-width mock): ONE sentence,
  the same in the trade's pop-up and on the NEXT WEEK chip, built in one place
  (repo.waiting_head + waiting_reason; detail sends it as blocked_why). The
  reason turns on the man whose game used the spot — STARTED: "you traded for
  him after St. Brown's game had kicked off, so St. Brown keeps Week 2"
  (unchanged); BENCHED: "Colby Parkinson can't start until Week 3 — St. Brown
  was on your bench when his game kicked off." (last names, to stay three lines
  on a phone; repo.short_name keeps "St. Brown" whole); can't tell (no lineup
  that week, or a team unit): "…'s game had already kicked off." After a chain
  it leads with "you traded Parkinson for him, and Parkinson was already
  waiting: …". The trade used to say nothing unless the man traded away was a
  starter, so a benched trade's NEXT WEEK was first seen in Set Lineup; do_trade
  now adds the sentence whenever the lineup note didn't already speak. Rejected:
  a second sentence ("Your lineup hasn't changed" / "can't change for players
  whose game kicked off") — the new man isn't locked, so it reads as the wrong
  reason and costs lines.
- 2026-09-27: LINEUP HISTORY. weekly_lineups holds only the latest version (a
  save deletes and rewrites the week), so "did he have a lineup in before
  Thursday?" could only be answered from PythonAnywhere's access log, which says
  WHEN but not WHAT. lineup_history now appends a snapshot after every change:
  source submit | trade | open | reverse | carry, saved_by (commissioner name;
  NULL = the manager or the site), starters_json. repo.record_lineup never
  blocks the change it records (a missing table is swallowed). Read it with
  `manage.py lineup-history "<team>" [week]` — Central times, and +/- against
  the previous version. Starts recording from deploy; earlier weeks have none.
- 2026-09-27: KICKOFF LOCKS WERE OFF ON THE LIVE SITE, all of FF Week 1. The
  `enforce_locks` setting (locks.locks_enforced; absent = ON) is set to '0' by
  demo.py, whose games have all been played — and it is NOT season-scoped, so it
  rode through every "Start new season" on a database that had ever been
  demo-seeded. With it off, locked_assets returns an EMPTY set for everyone:
  lineups changeable after kickoff, trades and Opens unbound. Smith's manager
  traded a GB kicker who had played Thursday for CIN's, and the swap put CIN in
  his Week 1 box score. Fixed for good: the SWITCH IS GONE (Scott: "players
  lock when their game kicks off — it should always be on"). locks.locked_assets
  has no off path, demo.py no longer writes the key, and schema.migrate deletes
  any stale row. The demo seeds its lineups directly, so it never needed it.
- 2026-09-27: THE COMMISSIONER IS EXEMPT FROM THE RULE, NOT FROM KICKOFF. A
  commissioner-entered trade passed locked_refs=None, which _trade_into_lineup
  read as "nothing is locked" and swapped the incoming man into the saved
  lineup — Smith's GB kicker played Thursday, then a commissioner-entered trade
  put CIN's kicker in his Week 1 box score. do_trade now takes a separate
  `lineup_locked_refs`, always the real kickoff state; `locked_refs` still gates
  whether the MOVE is allowed (None = commissioner, for a move phoned in before
  kickoff). Whose points these are can't depend on who typed the trade. If he
  really means the new man to start, he sets the lineup himself, where he is
  exempt.
- 2026-09-16: TRADES AND OPENS ANY TIME (commissioner). One rule: moves can be
  made any time; a player scores for a team only if he was in its lineup before
  his game kicked off. TRADE of a STARTER in the lineup week
  (repo._trade_into_lineup): outgoing game started -> he stays locked in and
  keeps his points (grey TRADED tag), incoming waits for next week (green NEW,
  listed just beneath him); both games still to come -> incoming takes the spot;
  outgoing not started but incoming started -> spot left open. A bench trade
  leaves the lineup alone. set_lineup accepts a locked, traded-away starter
  still in the week's lineup. OPENS: for this week's byes any time; next week's
  byes from 6am CT Monday (after the lineup week's Sunday) until Tuesday 6am
  (progress.open_weeks); the move screen tags "BYE Wk N" (grey for next week)
  and the review names the week. An Open is blocked once the rental's game
  kicked off. Opens and Trades both count toward the 5 free moves. Colors: red
  = a permanent trade being decided (move screen only), grey = TRADE/TRADED on
  record, blue = OPEN everywhere, green = NEW, amber = needs attention.
- 2026-09-16: DEF/ST SACKS = times the opponent's QB was sacked (ESPN team stat
  "sacksYardsLost", e.g. "4-16"), not the sum of individual defenders — a sack
  credited to nobody still counts. KC 2026 Week 1 had 4 (one uncredited); ESPN
  had scored 3. nflverse already counted sack plays. All 32 Week 1 defenses now
  agree between the two readers.
- 2026-09-16: QB SLOT RUNNING/CATCHING (commissioner). The QB slot scores its
  QBs' (roster position QB) COMBINED rushing yards, receiving yards, receptions
  on the normal ladders, 6 per rushing/receiving TD, 2 per conversion scored —
  plus ALL team passing yards (any passer) but TD passes ONLY when a QB threw
  them. An RB/receiver who throws a TD pass gets the 3; his passing yards go to
  the QB slot, not him. RBs/receivers already scored rushing + receiving +
  receptions together. Week 1 had 9 uncounted QB rushing TDs (BUF 2, CHI 2,
  BAL, CAR, KC, MIA, TB); ESPN and nflverse agree on all 32 QB slots under the
  new rule. Locked lines surface as stat checks for Change — the nflverse
  cross-check now re-compares EVERY locked game, not just ESPN-locked ones, so
  a rule change reaches lines that locked from nflverse (most of practice
  Week 1 locked with source NULL, before that column existed). A stat check
  keeps the other source's ITEMIZED lines (stat_checks.other_breakdown), so
  Change replaces the whole breakdown and the box score explains the new total,
  with a 0-point note line "corrected from nflverse · was N" (0-point items
  render as notes). When totals already agree the itemization is refreshed in
  place, notes kept. Breakdowns name TDs by how they were scored (rushing /
  receiving / return / QB rushing).
- 2026-09-15: COMMISSIONER TAB LAYOUT (commissioner). Order: Needs your
  attention (ties, stat checks with Change/Keep buttons, check-lineup notes;
  else a green "nothing") -> This week (lineups count, PIN count only while a
  team lacks one, score double-check list) -> Tools (Weekly points) -> Teams ->
  folded rows (Score now, Earlier score checks, moves, acting for a manager, PIN
  setup, season setup). Score double-check (league/score_checks.py,
  commissioner-only endpoint): a game is checked once nflverse was compared
  (nfl_game_locks.verified_at) or it locked from nflverse. Up to 3 weeks on top:
  every unfinished week, then finished newest first; the rest under Earlier. A
  game nflverse never posts in the 4-day window keeps its week listed until
  dismissed. A "Change" on a stat check rewrites that line (breakdown note) and
  re-totals the week; eliminations already made are not redone.
- 2026-09-15: PIN RESET (commissioner). "Reset PIN" clears one team's PIN and
  opens only that team to set a new one from its roster, closing when the
  manager does (auth.reset_team_pin / pin_resets). The commissioner never picks
  a manager's PIN; the old type-a-PIN box is gone. MuddyChicks is the
  renamed Muddy Chickens (champions list stays verbatim).
  2026-09-16: the league-wide "Let managers set their PIN" switch is GONE (it
  opened Red teams at the Blue draft). PIN setup opens by conference ("Open
  PINs for Blue/Red", at each draft night) or per team ("Open PIN" on a PIN-less
  team); an opened team STAYS open until its manager sets a PIN (many do it at
  home), then closes itself. "Close PIN setup" / per-team close exist but are
  optional. Code: auth.open_conference_pins / open_team_pin / pin_opens.
- 2026-09-15: OPENS IN LINEUPS (commissioner). Buying an Open swaps the rental
  into an already-saved lineup that starts the bye player it covers (no
  resubmit); reversing the Open swaps him back (repo.do_open /
  reverse_transaction). Set Lineup pre-selects an Open over the player it
  covers, shows it with the blue OPEN tag and its game time. Its bottom line is
  green only for a lineup submitting accepts (repo.bye_flex mirrors set_lineup).
  2026-09-16: a manager can't Open a player whose game has kicked off
  (repo.do_open locked_refs; commissioner exempt). Roster and Set Lineup list a
  rental DIRECTLY UNDER the bye player it covers ("↳ Jonnu Smith MIA OPEN").
  Box score rental row: "Jonnu Smith OPEN · Kelce", always one line (ellipsis,
  never wraps, so rows stay level across teams; covered name last so a trim
  drops it before the game state) and always tappable, even at 0, opening
  with "Open for Travis Kelce (bye)".
  2026-10-11: TWO OPENS FOR THE SAME NFL TEAM. Low Riders covered KC's kicker
  and KC's defense (bye) with Chicago's kicker and Chicago's defense, owning
  Chicago's QB too. set_lineup kept the week's Opens by team code alone, so the
  second replaced the first and EVERY submit was refused: "CHI isn't on your
  roster or an active Open for week 3". The Opens themselves had gone into the
  saved lineup correctly; only resubmitting was broken. repo._open_rentals is
  now a set of (position, ref). A team code is not an id — one club is four
  different units — so never key units by ref alone.
  2026-10-31: THE SAME MISTAKE, IN THE COPY. Mooners rented DEN's defense for
  JAX's and DEN's coach for BUF's in Week 5. carry._traced looked rentals up by
  club alone, so the Week 6 copy put BUF in the DEF/ST slot, a unit they never
  owned, and Set Lineup showed JAX on the bench with a dead chip (one unit in a
  slot wasn't tappable). Fixed by (position, ref); a unit's chip now also works
  when nobody in its slot is starting. Same audit: reverse_transaction's delete
  and set_lineup's locked-asset check now go by slot too. Mooners' Week 6 row
  was fixed by resubmitting, not rewritten.
  2026-10-11: ONE PRESS, ONE MOVE. Juggernuts' manager Opened Khalil Shakir for
  Jalen Coker TWELVE times in 11 seconds (12:30 PM, site slow at kickoff): the
  Confirm button stayed live while the first request was on its way, and
  nothing stopped a repeat Open — a rented player isn't "owned", so the
  availability check passes every time (a repeat TRADE is refused: "already on
  your roster"). Five free moves gone and $14 in fees for one rental. Three
  fixes: (1) Confirm goes grey ("Sending… one moment") until the answer is back,
  and comes back with a message if there is none; (2) repo.do_open refuses the
  same Open again — "already Opened for … — it went through the first time";
  (3) reversing a repeat no longer pulls the rental out of the lineup while
  another Open still rents him. Clean-up: `manage.py dedupe-opens` lists
  repeats, `--apply` reverses them, keeping the FIRST of each set (the
  cheapest: a fee is fixed when the move is made). NOT a bug: his Open didn't
  start by itself because it covered Coker, who was on his BENCH; the bye
  player in his lineup was Rice. He benches Rice and starts Shakir himself.
  2026-10-18 (commissioner, settles the question left open above): A NEW OPEN
  FOR THE SAME BYE PLAYER REPLACES THE OLD ONE, NO REFUND. TallBears Opened
  Romeo Doubs for Jameson Williams (Wed) and Isaiah Likely for him (Sun); both
  stayed rented — with one receiver on bye a team could rent two and have an
  extra receiver to choose from. Now do_open marks the earlier Open
  transactions.replaced_by = the new one: its rental ends (the player is free
  for others, the new rental takes his lineup spot if he had it), but it is
  STILL A MOVE — counted toward the 5 free and its fee kept (Dad: "the team is
  still charged"). Refused once the earlier rental's game has kicked off ("…
  his game has started — he stays your Open this week"). Reversing the
  replacement brings the earlier Open back into its spot. Every query that
  means "an Open renting someone now" filters replaced_by IS NULL; fees, move
  counts and move lists don't. TallBears' Week 4 pair was left as it was.
  2026-10-18 (commissioner): A RENTAL IS THE RENTING TEAM'S FOR ITS WEEK, in
  its conference. Until now an Open took nobody off the board (availability
  looked at rosters only), and in Week 4 it happened twice: Swerski's Opened NE
  DEF/ST (Tue) and TallBoys then TRADED for it (Wed); TTS Opened IND DEF/ST
  (Tue) and Barn Burners traded for it (Thu) — both pairs started the same
  defense. Dad: LET BOTH STAND, rule from now on. repo._assert_not_rented
  (via _assert_available with ff_week): another team in the conference may NOT
  Open him for the same week, and may NOT TRADE for him while any rental of him
  in the trade's week or later is still on record AND HIS GAME IN THAT RENTAL
  WEEK HASN'T KICKED OFF (Scott, same day: Opens for next week already open on
  Monday, so trades shouldn't wait for Tuesday; after kickoff the new owner
  can't start him that week, so there's no clash — before it, a Monday-night
  player traded for on Monday afternoon could start for both). No game on
  record = still blocked. An Open for the same week stays refused even after
  kickoff; he's free for Opens from the next week. The other conference is untouched (separate pools). The renting team
  may trade for him itself (making it permanent) but can't Open him twice in
  one week. A reversed Open frees him. Move screen: greyed "Opened by Swerski's ·
  Week 4" (txWhyNot; no "'s's"), the review-step claim-check passes mode/week
  and says the same as the confirm: "Swerski's has NE DEF/ST on an Open for
  Week 4 — it can be traded for once its Week 4 game kicks off (Sun at 12:00
  PM)" (an Open for that week: "available again from Week 5"). Rosters page "Find a
  player" already showed "(Open, this week)".
- 2026-09-15: LINEUP LABELS (commissioner). Most managers submit Sunday
  morning, so cards only say: "⚠ Thu player" (team hasn't submitted and has an
  RB/R whose game is before Sunday; tap opens Set Lineup) until that kickoff;
  grey "last week's lineup" Sunday 8am-noon CT for a copied lineup; nothing
  from Sunday noon (label takes the "to play" spot until then). Who never
  submitted and "check lineup" live in the commissioner tab. The copy IS the
  official lineup; the commissioner doesn't re-submit. Set Lineup shows each
  player's game day/time. Code: progress.lineup_flags.
  Also: a banner above the scoreboard, Tuesday 6am until each pre-Sunday
  kickoff, one line per game ("SF @ LAR · Thu 7:15 PM — no lineup yet, with a
  player in this game: A · B"), team names only, tap opens Set Lineup
  (progress.early_lineup_alerts). "N to play" is hidden for everyone until
  Sunday noon CT (progress.counts_visible). A copied lineup is never called
  submitted (weekly_lineups.carried_from). Box scores are public, so a copied
  lineup's note ("last week's lineup", grey, BELOW the rows so slots line up
  across teams) shows only from Sunday 8am CT on. Set Lineup banner: no lineup +
  pre-Sunday player -> amber, names him and his kickoff; no lineup otherwise ->
  grey "No lineup set for Week N yet." only (never say last week's lineup "is
  used" to a Sunday-only team); copied -> grey "in place, change any player whose
  game hasn't started" until Sunday 8am CT, then amber (progress.lineup_notice).
- 2026-09-15: TWO WEEK CLOCKS (commissioner). LINEUP week (lineups, trades,
  Opens, lineups-in count; upcoming week added to the scoreboard dropdown)
  moves at 6am CT the Tuesday after a week's last game. SCOREBOARD week (the
  site's default view) moves at 6am CT on the day of the next week's first
  kickoff (Thursday). Dropdown newest-first; Week left of Season. Code:
  progress.lineup_week / scoreboard_week. Never use seasons.current_ff_week
  directly for either.
- 2026-09-14: TIED GAMES (commissioner). A matchup tied on points goes to the
  team whose STARTED DEF/ST (a rented one counts) allowed the fewest NET yards.
  A DEF/ST on bye not covered by an Open loses. Both on bye, or equal yards:
  commissioner's discretion (no further tiebreaker; "Ties to decide" in the
  commissioner tab). Applies to every matchup incl. playoffs/Super Bowl. NOT to
  the elimination pool (tie for lowest still eliminates all tied). Standings
  show W-L only. Code: joyce_ff/league/tiebreak.py; DEF yards kept in
  asset_week_scores.yards_allowed (`manage.py fill-def-yards` backfills).
- 2026-09-14: NET YARDS (commissioner). QB-slot passing yards are NET (gross
  minus sack yards); both readers had used gross. DEF yards allowed was already
  the opponent's net total yards. Week 1 impact: CIN QB 254 gross -> 245 net
  (3 -> 0 pts), NO 410 -> 378 (6 -> 5). Board QB history follows after
  `manage.py board-cache`.
- 2026-09-14: TWO-POINT CONVERSIONS (commissioner). The player who scores a
  successful 2-pt conversion (catch or run) gets 2; the team whose QB THROWS
  one gets 1 on its QB slot — this is the rulebook's "Extra point pass = 1"
  (ASSUMPTIONS A5, now on). Both the ESPN and nflverse readers had been feeding
  zero conversions, so Week 1's one (Jefferson, GB@MIN) scored 18, not 20.
- 2026-08-11: COMMISSIONER ANSWERS (dad). (1) Per-player kickoff lock is
  sufficient — NO separate Sunday-noon deadline. (2) Unset lineup carries
  forward previous week; commissioner can adjust if needed. (3) ELIMINATION:
  a tie for the LOWEST score eliminates ALL tied teams (no tiebreak), every
  week AND Week 15 (implemented in standings.run_elimination). Week-15 payout:
  top score $100 (ties for top SPLIT it); every other remaining survivor $10.
  (4) 2026-27 schedule offset (FF wk1 = NFL wk3) still believed correct.
  (5) Draft-order table confirmed good.
- 2026-08-11: FEE MODEL (dad). Entry fee $80/team, a line item under each
  roster's fees. It INCLUDES 5 free trades; the 6th+ trade costs the usual
  fee. Each roster must show free-trades-used (n/5). OPEN vs trade counting
  against the 5 free = TBD (ask). [Not yet implemented.]
- 2026-08-11: PENDING FEATURES (dad requests, to design): (A) $80 entry-fee
  line + 5-free-trades counter per roster; (B) mark Open players + list Bye
  teams above/below scoreboard and flag Bye/Open players within rosters;
  (C) click a player in a box score to see his point breakdown (from scoring
  ScoreBreakdown).
- 2026-08-07: C/K/DEF/QB modeled as NFL team units (confirmed).
- 2026-08-07: No existing commissioner spreadsheet; scrape + manual CSV
  fallback is the league-state source.
- 2026-08-07: Only current-season site data available for validation.
- 2026-08-07: NFL stats via nflverse, cached to SQLite.
- 2026-08-07: Scoring engine built dependency-free; 112 boundary/slot tests
  passing before any data layer.
- 2026-08-08: nfl_data_py abandoned (pins pandas w/o py3.12 wheel, fails to
  build). We read nflverse release files directly: play-by-play parquet +
  schedules csv, cached to data/nflverse_cache/. Same underlying numbers.
- 2026-08-08: 2025 per-player weekly stats not yet published by nflverse, but
  2025 play-by-play IS complete — so we DERIVE all per-game stats (incl. FG
  distances, DEF/ST box scores, return TDs) from PBP. Better single source.
- 2026-08-08: PHASE 1 VALIDATED. `manage.py validate` reconciles the engine
  vs the site's posted per-slot scores. The site currently exposes 2 filled
  lineups (Super Bowl week = NFL 2025 wk22, SEA vs NE). All 18 slot values +
  both totals (26, 44) match exactly. Week auto-identified from team-unit
  anchors; player names auto-resolved; nothing fabricated.
- 2026-08-08: Site team-name attribution in lineup tables is UNRELIABLE
  (hand-maintained HTML has inconsistent per-row cell counts; a filled column
  can land one team off — e.g. shows ~'Pike' for what is likely BGH). Slot
  VALUES parse reliably; the fantasy-team LABEL does not. Fix in Phase 2.
- 2026-08-08: Q10 partially answered — our team is OT Blitz (Blue conf).
- 2026-08-08: DRAFT IS PER-DIVISION, SEPARATE POOLS (confirmed). Recalibrated
  all draft valuation from 22-team to 11-team: replacement/VOR/scarcity now
  division-based. Team units reclassified from "extreme scarcity" to
  "abundant" (~11 of 32 owned per division). Individual RB/R are the scarce
  assets. rules.py gained DIVISION_* constants; valuation/market/board repointed.
