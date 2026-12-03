"""Small shared helpers for the NHL API integration."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

import homeassistant.util.dt as dt_util


def normalize_team_abbrev(value: Any) -> str:
    """Normalize a team abbreviation from config/user input."""
    return str(value).strip().upper()


def get_season_id(now_utc: datetime) -> str:
    """Return season id string (for example, 20252026)."""
    start_year = now_utc.year if now_utc.month >= 9 else now_utc.year - 1
    return f"{start_year}{start_year + 1}"


def get_next_season_id(now_utc: datetime) -> str:
    """Return the next season id string."""
    start_year = now_utc.year + 1 if now_utc.month >= 9 else now_utc.year
    return f"{start_year}{start_year + 1}"


def is_same_local_day(first: datetime | None, second: datetime | None) -> bool:
    """Return True when both datetimes fall on the same local calendar day."""
    if first is None or second is None:
        return False
    return dt_util.as_local(first).date() == dt_util.as_local(second).date()


def goal_order(play: dict[str, Any], *, use_sort_order: bool = True) -> tuple[int, int]:
    """Use NHL chronology; event IDs identify plays, not their order."""
    sort_order = play.get("sortOrder")
    if use_sort_order and isinstance(sort_order, int):
        return sort_order, 0
    return int(play["periodDescriptor"]["number"]), elapsed_seconds(
        play.get("timeInPeriod")
    )


def elapsed_seconds(value: Any) -> int:
    """Convert an NHL ``MM:SS`` clock value to seconds, treating bad input as 0."""
    try:
        minutes, seconds = str(value or "00:00").split(":")
        return int(minutes) * 60 + int(seconds)
    except ValueError:
        return 0


def chronological_order(period_number: Any, time_in_period: Any) -> tuple[int, int]:
    """Order goals from different feeds by period and elapsed time."""
    number = period_number if isinstance(period_number, int) else 0
    return number, elapsed_seconds(time_in_period)


def period_length_seconds(period_type: Any, game_type: Any) -> int:
    """Return the scheduled period length; playoff overtime is a full period."""
    if period_type == "OT" and game_type != 3:
        return 5 * 60
    return 20 * 60


def summary_goals(
    landing: dict[str, Any],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Return complete regulation/overtime goals from a gamecenter scoring summary.

    Each entry is ``(goal, period_descriptor)``. Entries missing anything needed
    to announce the goal, and shootout attempts, are skipped.
    """
    abbrevs = {
        str(landing.get(key, {}).get("abbrev", "")).upper()
        for key in ("homeTeam", "awayTeam")
    }
    goals = []
    for period in landing.get("summary", {}).get("scoring", []) or []:
        descriptor = period.get("periodDescriptor")
        if not isinstance(descriptor, dict):
            continue
        number, period_type = descriptor.get("number"), descriptor.get("periodType")
        if type(number) is not int or number <= 0 or not isinstance(period_type, str):
            continue
        if period_type == "SO":
            continue
        for goal in period.get("goals", []) or []:
            event_id = goal.get("eventId")
            team = goal.get("teamAbbrev")
            team = team.get("default") if isinstance(team, dict) else team
            time_in_period = str(goal.get("timeInPeriod") or "")
            if (
                type(event_id) is not int
                or event_id <= 0
                or not isinstance(team, str)
                or team.upper() not in abbrevs
                or not re.fullmatch(r"\d{2,3}:[0-5]\d", time_in_period)
            ):
                continue
            goals.append((goal, descriptor))
    return goals


def summary_event_ids(landing: dict[str, Any]) -> set[str]:
    """Return every scoring-summary event ID, complete or not."""
    return {
        str(goal["eventId"])
        for period in landing.get("summary", {}).get("scoring", []) or []
        for goal in period.get("goals", []) or []
        if type(goal.get("eventId")) is int and goal["eventId"] > 0
    }


def localized_name(value: Any) -> str:
    """Return the default text of an NHL localized name object."""
    if isinstance(value, dict):
        return str(value.get("default") or "")
    return str(value or "")


def goal_strength(play: dict[str, Any], landing: dict[str, Any]) -> str:
    """Normalize summary strength, falling back only to unambiguous manpower."""
    if play.get("periodDescriptor", {}).get("periodType") == "SO":
        return "SO"
    mapping = {
        "ev": "EVEN",
        "even": "EVEN",
        "pp": "PPG",
        "ppg": "PPG",
        "sh": "SHG",
        "shg": "SHG",
    }
    for period in landing.get("summary", {}).get("scoring", []):
        for goal in period.get("goals", []):
            if goal.get("eventId") == play.get("eventId"):
                if strength := mapping.get(str(goal.get("strength", "")).lower()):
                    return strength
    if strength := mapping.get(
        str(play.get("details", {}).get("strength", "")).lower()
    ):
        return strength
    code = str(play.get("situationCode", ""))
    # With a goalie pulled, skater counts alone cannot establish penalty strength.
    if len(code) != 4 or not code.isdigit() or code[0] != "1" or code[3] != "1":
        return ""
    away, home = int(code[1]), int(code[2])
    owner = play["details"].get("eventOwnerTeamId")
    if owner == landing["awayTeam"]["id"]:
        advantage = away - home
    elif owner == landing["homeTeam"]["id"]:
        advantage = home - away
    else:
        return ""
    return "PPG" if advantage > 0 else "SHG" if advantage < 0 else "EVEN"
