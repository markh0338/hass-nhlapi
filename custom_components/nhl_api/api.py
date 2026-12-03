"""Validated NHL HTTP requests and shared rate-limit cooldowns."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import homeassistant.util.dt as dt_util
from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import API_BASE, API_TIMEOUT_SECONDS

_LOGGER = logging.getLogger(__name__)
RETRYABLE_STATUSES = {500, 502, 503, 504}
MAX_RETRIES = 2
BLOCKED_SCHEDULE_STATES = {"PPD", "CNCL", "CANCELLED", "POSTPONED", "SUSP", "SUSPENDED"}
PLAY_TIME_RE = re.compile(r"\d{2,3}:[0-5]\d")
MAX_AGE_RE = re.compile(r"(?:^|[,\s])max-age=(\d+)")


@dataclass
class RateLimit:
    """An NHL cooldown shared by all entries in this Home Assistant instance."""

    until: datetime | None = None

    def active(self) -> bool:
        """Return whether requests must wait."""
        return self.until is not None and self.until > dt_util.utcnow()


def parse_retry_after(value: str | None, now: datetime) -> datetime:
    """Parse either HTTP Retry-After format, with a safe default for bad headers."""
    try:
        seconds = float(value or "")
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError
        return now + timedelta(seconds=max(1, seconds))
    except ValueError, OverflowError:
        try:
            result = parsedate_to_datetime(value or "")
            if result.tzinfo is None:
                raise ValueError
            return max(now + timedelta(seconds=1), result)
        except ValueError, TypeError, OverflowError:
            return now + timedelta(minutes=1)


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    return value


def _objects(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError("Expected a list of objects")
    return value


def _identifier(value: Any) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError("Missing or invalid identifier")


def _is_identifier(value: Any) -> bool:
    return type(value) is int and value > 0


def _team_score(team: dict[str, Any]) -> None:
    if "score" in team and (type(team["score"]) is not int or team["score"] < 0):
        raise ValueError("Invalid team score")


def _game(game: dict[str, Any]) -> None:
    _identifier(game.get("id"))
    if not isinstance(game.get("gameState"), str) or not game["gameState"]:
        raise ValueError("Missing game state")
    if game.get("gameScheduleState") in BLOCKED_SCHEDULE_STATES:
        return
    start = game.get("startTimeUTC")
    parsed = dt_util.parse_datetime(start) if isinstance(start, str) else None
    if parsed is None or parsed.tzinfo is None:
        raise ValueError("Missing or invalid game start")


def validate_gamecenter(data: dict[str, Any]) -> None:
    """Validate the scoreboard fields shared by landing and play-by-play."""
    _game(data)
    for key in ("homeTeam", "awayTeam"):
        team = _object(data.get(key))
        _identifier(team.get("id"))
        _team_score(team)
        if not isinstance(team.get("abbrev"), str) or not team["abbrev"]:
            raise ValueError("Missing team abbreviation")
        _object(team.get("commonName", {}))
    for key in ("clock", "periodDescriptor", "summary"):
        _object(data.get(key, {}))
    _objects(data.get("tvBroadcasts", []))
    for period in _objects(data.get("summary", {}).get("scoring", [])):
        _objects(period.get("goals", []))


def is_complete_goal_play(play: dict[str, Any]) -> bool:
    """Return whether a play-by-play goal has every field needed to announce it.

    The NHL often publishes a goal play before its details are filled in. An
    incomplete play is skipped (and retried next cycle) rather than rejecting
    the whole feed.
    """
    details = play.get("details")
    period = play.get("periodDescriptor")
    if not (
        _is_identifier(play.get("eventId"))
        and isinstance(details, dict)
        and _is_identifier(details.get("eventOwnerTeamId"))
        and isinstance(period, dict)
        and _is_identifier(period.get("number"))
        and isinstance(period.get("periodType"), str)
    ):
        return False
    return all(
        key not in play or PLAY_TIME_RE.fullmatch(str(play[key]))
        for key in ("timeInPeriod", "timeRemaining")
    )


def validate_payload(path: str, value: Any) -> dict[str, Any]:
    """Validate required data before it can change game or goal tracking."""
    data = _object(value)
    if path.startswith("/club-schedule-season/"):
        for game in _objects(data.get("games")):
            _game(game)
        return data

    game_id = int(path.split("/")[2])
    if data.get("id") != game_id:
        raise ValueError("Response belongs to a different game")
    if not isinstance(data.get("gameState"), str) or not data["gameState"]:
        raise ValueError("Missing game state")
    if path.endswith("/landing"):
        validate_gamecenter(data)
    elif path.endswith("/play-by-play"):
        # Individual roster entries and goal plays are checked where they are
        # used, so one partially published play cannot discard the whole feed.
        _objects(data.get("rosterSpots"))
        _objects(data.get("plays"))
        for key in ("homeTeam", "awayTeam"):
            if key in data:
                _team_score(_object(data[key]))
    else:
        raise ValueError("Unsupported NHL endpoint")
    return data


def _parse_int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except TypeError, ValueError:
        return None


class NHLApiClient:
    """Fetch NHL data without retaining connections or sleeping through cooldowns."""

    def __init__(self, session: ClientSession, cooldown: RateLimit) -> None:
        self.session = session
        self.cooldown = cooldown
        self.last_attempt: datetime | None = None
        self.last_success: datetime | None = None
        self.error_count = 0
        self.timeout_count = 0
        self.errors: dict[str, str] = {}
        # True when the most recent failure was a timeout, connection error or
        # server error rather than bad data or a rate limit.
        self.last_failure_unreachable = False
        self.last_cache_age: int | None = None
        self.last_cache_max_age: int | None = None

    @property
    def last_error(self) -> str:
        """Keep a failed PBP request visible even when landing requests succeed."""
        return next(reversed(self.errors.values()), "")

    def record_error(self, path: str, message: str, *, optional: bool = False) -> None:
        """Count failures and log only a changed endpoint error."""
        if optional:
            _LOGGER.debug("Optional NHL request %s: %s", path, message)
            return
        self.error_count += 1
        message = f"{message} for {path}"[:255]
        if self.errors.get(path) != message:
            _LOGGER.warning("NHL API %s", message)
        self.errors[path] = message

    def _record_cache_headers(self, path: str, headers: Any) -> None:
        """Track CDN freshness, which bounds how quickly new data can appear."""
        try:
            self.last_cache_age = _parse_int(headers.get("Age"))
            match = MAX_AGE_RE.search(str(headers.get("Cache-Control") or ""))
            self.last_cache_max_age = int(match.group(1)) if match else None
        except AttributeError, TypeError:
            return
        _LOGGER.debug(
            "NHL response %s age=%s max-age=%s",
            path,
            self.last_cache_age,
            self.last_cache_max_age,
        )

    async def fetch(
        self,
        path: str,
        *,
        optional: bool = False,
        timeout: float = API_TIMEOUT_SECONDS,
        retries: int = MAX_RETRIES,
    ) -> dict[str, Any] | None:
        """Return validated data, or None while preserving a rate-limit deadline."""
        if self.cooldown.active():
            return None
        message = "Request failed"
        unreachable = False
        for attempt in range(retries + 1):
            # Another team's request may have just imposed a cooldown.
            if self.cooldown.active():
                return None
            self.last_attempt = dt_util.utcnow()
            unreachable = False
            try:
                async with self.session.get(
                    f"{API_BASE}{path}",
                    timeout=ClientTimeout(total=timeout),
                ) as response:
                    if response.status == 429:
                        until = parse_retry_after(
                            response.headers.get("Retry-After"), dt_util.utcnow()
                        )
                        self.cooldown.until = max(self.cooldown.until or until, until)
                        self.last_failure_unreachable = False
                        self.record_error(path, "HTTP 429", optional=optional)
                        return None
                    if response.status == 200:
                        data = validate_payload(
                            path, await response.json(content_type=None)
                        )
                        self._record_cache_headers(path, response.headers)
                        self.last_success = dt_util.utcnow()
                        self.errors.pop(path, None)
                        return data
                    message = f"HTTP {response.status}"
                    unreachable = response.status in RETRYABLE_STATUSES
                    if response.status not in RETRYABLE_STATUSES or optional:
                        break
            except TimeoutError:
                if not optional:
                    self.timeout_count += 1
                message = "Timeout"
                unreachable = True
            except ClientError as err:
                message = f"{type(err).__name__}: {err}"
                unreachable = True
            except (ValueError, TypeError, OverflowError) as err:
                message = f"{type(err).__name__}: {err}"
            if optional or attempt == retries:
                break
            await asyncio.sleep(0.4 * (2**attempt) + random.uniform(0, 0.2))
        self.last_failure_unreachable = unreachable
        self.record_error(path, message, optional=optional)
        return None
