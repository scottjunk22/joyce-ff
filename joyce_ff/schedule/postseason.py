"""
The playoff calendar: which FF week is which round, and which NFL week it is
played on. Constants only, so every module can use them (league/playoffs.py has
the rules).

FF week 15 ends the regular season and 16 is the league's off week (NFL Week
18). The rounds follow the NFL's own playoff weekends whatever week the FF
season started on; nflverse numbers those weekends 19-22.
"""

from __future__ import annotations

LAST_REGULAR_WEEK = 15
FIRST_ROUND, SUPER_BOWL = 17, 20
NAMES = {17: "Wild Card", 18: "Divisional", 19: "Conference", 20: "Super Bowl"}
ROUNDS = tuple(NAMES)
NFL_WEEK = {17: 19, 18: 20, 19: 21, 20: 22}
NFL_GAMES = {17: 6, 18: 4, 19: 2, 20: 1}


def is_round(ff_week) -> bool:
    return ff_week in NAMES


def week_name(ff_week) -> str:
    """"Week 9", or "Wild Card" for a playoff round."""
    return NAMES.get(ff_week) or f"Week {ff_week}"
