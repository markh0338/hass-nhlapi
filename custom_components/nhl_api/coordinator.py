"""NHL polling, game selection, and goal tracking."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import homeassistant.util.dt as dt_util
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    BLOCKED_SCHEDULE_STATES,
    NHLApiClient,
    RateLimit,
    is_complete_goal_play,
    validate_gamecenter,
    validate_payload,
)
from .const import DEFAULT_POSTGAME_MINUTES, DOMAIN, LIVE_API_TIMEOUT_SECONDS
from .helpers import (
    chronological_order,
    elapsed_seconds,
    get_next_season_id,
    get_season_id,
    goal_order,
    goal_strength,
    is_same_local_day,
    localized_name,
    period_length_seconds,
    summary_event_ids,
    summary_goals,
)

try:
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:  # Home Assistant before 2026.12
    UpdateFailedUnreachable = UpdateFailed

_LOGGER = logging.getLogger(__name__)
type NHLConfigEntry = ConfigEntry[NHLDataUpdateCoordinator]

PREGAME_SCAN_INTERVAL = timedelta(seconds=10)
LIVE_SCAN_INTERVAL = timedelta(seconds=2)
FAST_ERROR_RETRY_MAX = timedelta(seconds=30)
SCHEDULE_REFRESH_SAME_DAY = timedelta(minutes=10)
SCHEDULE_REFRESH_PREGAME = timedelta(minutes=5)
SCHEDULE_REFRESH_LIVE = timedelta(minutes=15)
SCHEDULE_REFRESH_POSTGAME = timedelta(minutes=15)
SCHEDULE_REFRESH_IDLE = timedelta(minutes=60)
FUTURE_GAME_SCAN_INTERVAL_SAME_DAY = timedelta(minutes=10)
FUTURE_GAME_SCAN_INTERVAL_IDLE = timedelta(minutes=60)
ERROR_RETRY_INTERVAL = timedelta(minutes=1)

POSTGAME_SCAN_INTERVAL = timedelta(seconds=30)
POSTGAME_MAX_WAIT = timedelta(hours=1)
NEXT_SEASON_CACHE_INTERVAL = timedelta(hours=6)

PREGAME_STATES = frozenset({"FUT", "PRE"})
LIVE_GAME_STATES = frozenset({"LIVE", "CRIT"})
# OVER: play has ended but the result is not final yet. The deciding goal (for
# example an overtime winner) is often still reaching play-by-play.
ENDING_GAME_STATES = frozenset({"OVER"})
ACTIVE_GAME_STATES = frozenset({*LIVE_GAME_STATES, *ENDING_GAME_STATES})
POSTGAME_STATES = frozenset({"FINAL", "OFF"})
ENDED_GAME_STATES = frozenset({*ENDING_GAME_STATES, *POSTGAME_STATES})
GOAL_TRACKING_GAME_STATES = frozenset({*ACTIVE_GAME_STATES, *POSTGAME_STATES})
# Prefetch play-by-play in pregame too, so the first LIVE refresh needs no
# second round-trip.
PBP_PREFETCH_STATES = frozenset({"PRE", *GOAL_TRACKING_GAME_STATES})

# Sentinel for "the play-by-play feed has not been fetched this cycle".
_PBP_UNFETCHED: object = object()


@dataclass(slots=True)
class NHLSensorData:
    """In-memory data exposed by the coordinator."""

    state: str
    attrs: dict[str, Any]
    tracked_game_state: str | None


class NHLDataUpdateCoordinator(DataUpdateCoordinator[NHLSensorData]):
    """Coordinate NHL API data fetching and dynamic scheduling.

    The coordinator manages two related cadences:

    - Game polling, which controls how often the tracked gamecenter payload is
      refreshed.
    - Schedule lookups, which control when the team schedule is searched for a
      better game to track.

    These move independently so a live game can be refreshed quickly without
    repeatedly walking the club schedule endpoint.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        team_abbrev: str,
        name: str,
        scan_interval: timedelta,
        *,
        config_entry: ConfigEntry | None = None,
        postgame_minutes: int = DEFAULT_POSTGAME_MINUTES,
    ) -> None:
        """Initialize per-team state; share only the API cooldown across teams."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=f"nhl_sensor_{team_abbrev.upper()}",
            update_interval=None,
            always_update=True,
        )
        cooldown = hass.data.setdefault(f"{DOMAIN}_rate_limit", RateLimit())
        self.api = NHLApiClient(async_get_clientsession(hass), cooldown)
        self.team_abbrev = team_abbrev.upper()
        self.live_scan_interval = max(scan_interval, LIVE_SCAN_INTERVAL)
        self.postgame_grace = timedelta(minutes=postgame_minutes)
        self._game_id: int | None = None
        self._tracked_game_state: str | None = None
        self._tracked_game_start: datetime | None = None
        self._goal_tracking_initialized = False
        self._joining_scores: dict[int, int] | None = None
        self._gamecenter_failed_since: datetime | None = None
        self._seen_goal_event_ids: set[str] = set()
        self._last_goal_event_id: str | None = None
        self._last_goal_attributes: dict[str, Any] = {}
        self.goal_feed_available: bool | None = None
        self.last_good_pbp_refresh: datetime | None = None
        self._next_pbp_lookup = dt_util.utcnow()
        self._postgame_started: datetime | None = None
        self._final_pbp_received = False
        self._retired_game_ids: set[int] = set()
        self._next_schedule_lookup = dt_util.utcnow()
        self._schedule_retry_pending = False
        self._force_schedule_refresh = False
        self._last_failure_rate_limited = False
        self._next_season_id: str | None = None
        self._next_season_cache: dict[str, Any] | None = None
        self._next_season_failed = False
        self._next_season_lookup = dt_util.utcnow()
        self._schedule_unsub: Callable[[], None] | None = None
        self._refresh_tasks: set[asyncio.Task] = set()
        self._last_refresh_started_utc: datetime | None = None
        self._last_refresh_duration_ms = 0
        self._observed_refresh_interval_seconds: float | None = None
        self._refresh_count = 0
        self._last_good_game_refresh_utc: datetime | None = None
        self._next_update_utc: datetime | None = None
        self._last_scheduled_delta: timedelta | None = None
        self._diagnostic_publish_token = 0
        self._manual_refresh_count = 0
        self._consecutive_refresh_failures = 0
        self._logged_unknown_game_states: set[str | None] = set()
        self._started = False

    async def async_start(self) -> None:
        """Start only after platform setup, preserving failure retry cadence."""
        if self._started or self._shutdown_requested:
            return
        self._started = True
        self._schedule_next_update(dt_util.utcnow())

    async def async_shutdown(self) -> None:
        """Stop timers, queued requests and in-flight work before unloading."""
        await super().async_shutdown()
        self._started = False
        self._cancel_schedule()
        current = asyncio.current_task()
        tasks = [
            task
            for task in self._refresh_tasks
            if task is not current and not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @callback
    def _cancel_schedule(self) -> None:
        if self._schedule_unsub is not None:
            self._schedule_unsub()
            self._schedule_unsub = None
        self._next_update_utc = None

    @callback
    def async_add_listener(
        self, update_callback: Callable[[], None], context: Any = None
    ) -> Callable[[], None]:
        """Stop custom polling when the last enabled entity unsubscribes."""
        remove_listener = super().async_add_listener(update_callback, context)
        if self._schedule_unsub is None:
            self._schedule_next_update(dt_util.utcnow())

        @callback
        def remove() -> None:
            remove_listener()
            if not self._listeners:
                self._cancel_schedule()

        return remove

    async def async_refresh(self) -> None:
        """Own queued manual/scheduled refreshes as well as their HTTP work.

        Overlapping refreshes are safe: ``DataUpdateCoordinator.async_refresh``
        serializes them through its debouncer lock, and goal deduplication is an
        atomic check-then-add, so a manual refresh arriving during a scheduled
        one cannot double-fire goal events.
        """
        task = asyncio.current_task()
        self._refresh_tasks.add(task)
        try:
            if not self._shutdown_requested and not self.hass.is_stopping:
                previous_success = self.last_update_success
                await super().async_refresh()
                if (
                    not previous_success
                    and not self.last_update_success
                    and not self._shutdown_requested
                ):
                    # Home Assistant skips listeners on consecutive failures;
                    # keep error counters and timestamps current during outages.
                    self.async_update_listeners()
        finally:
            self._refresh_tasks.discard(task)

    async def async_manual_refresh(self) -> None:
        """Refresh schedules and scores now without shortening an NHL cooldown."""
        if self._shutdown_requested:
            return
        self._diagnostic_publish_token += 1
        self._manual_refresh_count += 1
        scheduled_run = self._next_update_utc
        self._force_schedule_refresh = True
        self._next_schedule_lookup = dt_util.utcnow()
        self._next_pbp_lookup = dt_util.utcnow()
        await self.async_refresh()
        if (
            scheduled_run is not None
            and self.last_update_success
            and scheduled_run > dt_util.utcnow()
            and self._next_update_utc is not None
            and scheduled_run < self._next_update_utc
        ):
            self._schedule_next_update(dt_util.utcnow(), deadline=scheduled_run)

    @callback
    def _schedule_next_update(
        self, now: datetime, *, deadline: datetime | None = None
    ) -> None:
        """Schedule only while enabled and never before the NHL cooldown ends."""
        self._cancel_schedule()
        if (
            not self._started
            or self._shutdown_requested
            or self.hass.is_stopping
            or not self._listeners
            or (self.config_entry and self.config_entry.pref_disable_polling)
        ):
            return
        next_run = deadline or now + self.effective_polling_delta
        if self.api.cooldown.active():
            next_run = max(next_run, self.api.cooldown.until)
        self._last_scheduled_delta = next_run - now
        self._next_update_utc = next_run
        self._schedule_unsub = async_track_point_in_utc_time(
            self.hass, self._handle_scheduled_refresh, next_run
        )

    @callback
    def _handle_scheduled_refresh(self, _now: datetime) -> None:
        """Keep the scheduled task owned by this entry and coordinator."""
        self._schedule_unsub = None
        self._next_update_utc = None
        if (
            self._shutdown_requested
            or self.hass.is_stopping
            or not self._started
            or not self._listeners
        ):
            return
        if self.config_entry and self.config_entry.pref_disable_polling:
            return
        coro = self.async_refresh()
        if self.config_entry:
            task = self.config_entry.async_create_background_task(
                self.hass, coro, name=f"NHL {self.team_abbrev} refresh"
            )
        else:
            task = self.hass.async_create_background_task(
                coro, name=f"NHL {self.team_abbrev} refresh"
            )
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def _async_update_data(self) -> NHLSensorData:
        """Fetch data; cancellation cannot re-arm a timer or emit late events."""
        task = asyncio.current_task()
        self._refresh_tasks.add(task)
        started = time.monotonic()
        now = dt_util.utcnow()
        if self._last_refresh_started_utc is not None:
            self._observed_refresh_interval_seconds = round(
                (now - self._last_refresh_started_utc).total_seconds(), 3
            )
        self._last_refresh_started_utc = now
        try:
            if self._shutdown_requested:
                raise asyncio.CancelledError
            if self.api.cooldown.active():
                raise UpdateFailed(
                    f"NHL API cooldown until {self.api.cooldown.until.isoformat()}"
                )
            data = await self._async_build_sensor_data(now)
            if self._shutdown_requested:
                raise asyncio.CancelledError
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self._consecutive_refresh_failures += 1
            self._last_failure_rate_limited = self.api.cooldown.active()
            if isinstance(err, UpdateFailed):
                raise
            raise UpdateFailed(f"Invalid NHL response: {err}") from err
        else:
            self._consecutive_refresh_failures = 0
            self._last_failure_rate_limited = False
            return data
        finally:
            self._refresh_count += 1
            self._last_refresh_duration_ms = int((time.monotonic() - started) * 1000)
            finished = dt_util.utcnow()
            # A live game (or one still being decided) keeps its start-to-start
            # cadence even when this refresh failed or timed out; the next poll
            # is due two seconds after this one began. Only a rate-limit
            # cooldown may shift it further.
            deadline = None
            if self._tracked_game_state in ACTIVE_GAME_STATES:
                deadline = max(finished, now + self.effective_polling_delta)
            self._schedule_next_update(finished, deadline=deadline)
            self._refresh_tasks.discard(task)

    @property
    def effective_polling_delta(self) -> timedelta:
        """Expose the actual failure-aware cadence, including cooldown time.

        A live or still-being-decided game keeps its poll cadence even while
        the API fails or times out. Only a rate-limit cooldown may pause it.
        """
        if not self._consecutive_refresh_failures:
            interval = self._get_polling_delta()
        elif self._last_failure_rate_limited:
            # The cooldown below is the real wait; do not add an error penalty.
            interval = min(self._get_polling_delta(), ERROR_RETRY_INTERVAL)
        elif self._tracked_game_state in ACTIVE_GAME_STATES:
            interval = self._get_polling_delta()
        else:
            interval = self._get_failure_retry_delta()
        if self._schedule_retry_pending:
            interval = min(
                interval,
                max(
                    timedelta(seconds=1), self._next_schedule_lookup - dt_util.utcnow()
                ),
            )
        if self.api.cooldown.active():
            interval = max(interval, self.api.cooldown.until - dt_util.utcnow())
        return interval

    def _get_failure_retry_delta(self) -> timedelta:
        """Back off quickly from fast cadences outside live play."""
        base = self._get_polling_delta()
        if base >= ERROR_RETRY_INTERVAL:
            return ERROR_RETRY_INTERVAL
        exponent = min(self._consecutive_refresh_failures - 1, 8)
        return min(base * 2**exponent, max(FAST_ERROR_RETRY_MAX, base))

    def _fetch_kwargs(self) -> dict[str, Any]:
        """Fail fast during live play; the next poll is only seconds away."""
        if self._tracked_game_state in ACTIVE_GAME_STATES | {"PRE"}:
            return {"timeout": LIVE_API_TIMEOUT_SECONDS, "retries": 0}
        return {}

    def _fetch_failure(self, message: str) -> UpdateFailed:
        """Log unreachable-service failures at info level on HA 2026.12+."""
        if self.api.last_failure_unreachable and not self.api.cooldown.active():
            return UpdateFailedUnreachable(message)
        return UpdateFailed(message)

    @property
    def last_scheduled_delta(self) -> timedelta:
        """Return the cadence applied to the most recent scheduling decision.

        Falls back to the live effective cadence before the first schedule, so
        the diagnostic sensor reports a correct value from startup rather than
        recomputing a moving clock on every read.
        """
        if self._last_scheduled_delta is None:
            return self.effective_polling_delta
        return self._last_scheduled_delta

    async def _async_build_sensor_data(self, now_utc: datetime) -> NHLSensorData:
        """Build the sensor state and attributes for the current refresh."""
        previous_game_id = self._game_id
        previous_game_state = self._tracked_game_state
        if self._should_refresh_schedule(now_utc):
            await self._async_refresh_tracked_game(now_utc)

        if self._game_id is None:
            return self._build_no_game_sensor_data()

        landing_path = f"/gamecenter/{self._game_id}/landing"
        fetch_kwargs = self._fetch_kwargs()
        # Fetch the scoring feed concurrently with the gamecenter payload when we
        # are tracking a pregame, live or finished game, so a newly observed goal
        # is surfaced as soon as the feed has it rather than being delayed behind
        # the landing round-trip.
        if (
            self._tracked_game_state in PBP_PREFETCH_STATES
            or (
                self._tracked_game_start is not None
                and self._tracked_game_start <= now_utc
            )
        ) and dt_util.utcnow() >= self._next_pbp_lookup:
            async with asyncio.TaskGroup() as group:
                landing_task = group.create_task(
                    self._async_fetch_json(landing_path, **fetch_kwargs)
                )
                pbp_task = group.create_task(
                    self._async_fetch_json(
                        f"/gamecenter/{self._game_id}/play-by-play", **fetch_kwargs
                    )
                )
                done, pending = await asyncio.wait(
                    (landing_task, pbp_task), return_when=asyncio.FIRST_COMPLETED
                )
                if pending:
                    early_pbp = pbp_task.result() if pbp_task in done else None
                    first = (
                        landing_task.result()
                        if landing_task in done
                        else self._gamecenter_from_pbp(early_pbp)
                    )
                    if (
                        first
                        and first["gameState"].upper() in GOAL_TRACKING_GAME_STATES
                        and first.get("gameScheduleState")
                        not in BLOCKED_SCHEDULE_STATES
                    ):
                        await self._async_add_goal_attributes(
                            first, {}, pbp=early_pbp, partial=True
                        )
            game_landing, pbp = landing_task.result(), pbp_task.result()
        else:
            game_landing = await self._async_fetch_json(landing_path, **fetch_kwargs)
            pbp = _PBP_UNFETCHED
        if game_landing is None:
            # Play-by-play carries the same scoreboard fields, so a landing
            # failure need not discard a goal the scoring feed already has.
            game_landing = self._gamecenter_from_pbp(pbp)
        if game_landing is None:
            if self._gamecenter_failed_since is None:
                self._gamecenter_failed_since = now_utc
            raise self._fetch_failure(
                f"Unable to fetch game landing data for game_id={self._game_id}"
            )

        self._gamecenter_failed_since = None
        if game_landing.get("gameScheduleState", "OK") in BLOCKED_SCHEDULE_STATES:
            self._clear_tracked_game()
            self._next_schedule_lookup = now_utc
            raise UpdateFailed(
                "Tracked game was postponed or cancelled; refreshing schedule"
            )
        if (
            game_landing["gameState"].upper() not in GOAL_TRACKING_GAME_STATES
            and isinstance(pbp, dict)
            and self._usable_pbp(f"/gamecenter/{self._game_id}/play-by-play", pbp)
        ):
            game_landing = {**game_landing, "gameState": pbp["gameState"]}
            for key in ("homeTeam", "awayTeam"):
                if "score" in pbp.get(key, {}):
                    game_landing[key] = {
                        **game_landing[key],
                        "score": pbp[key]["score"],
                    }
        game_state = self._update_tracked_game_state(
            game_landing,
            now_utc,
            previous_game_id=previous_game_id,
            previous_game_state=previous_game_state,
        )

        attrs = self._build_base_attributes(game_landing)
        await self._async_add_goal_attributes(game_landing, attrs, pbp=pbp)

        if game_state == "FUT":
            state = self._format_next_game_display(attrs.get("next_game_datetime"))
        else:
            state = game_state or "No Game Scheduled"

        return NHLSensorData(state=state, attrs=attrs, tracked_game_state=game_state)

    def _gamecenter_from_pbp(self, pbp: Any) -> dict[str, Any] | None:
        """Use a valid play-by-play payload as the scoreboard when landing fails."""
        if not isinstance(pbp, dict):
            return None
        try:
            validate_gamecenter(pbp)
        except (ValueError, TypeError, AttributeError) as err:
            _LOGGER.debug("Play-by-play cannot replace the scoreboard: %s", err)
            return None
        _LOGGER.debug(
            "Using play-by-play as the scoreboard for team=%s game_id=%s",
            self.team_abbrev,
            self._game_id,
        )
        return pbp

    async def _async_refresh_tracked_game(self, now_utc: datetime) -> None:
        """Only authoritative current-season data can clear the tracked game."""
        self._force_schedule_refresh = False
        schedule_game, current_schedule_ok = await self._async_get_relevant_game(
            now_utc
        )
        if schedule_game is not None:
            self._set_tracked_game(schedule_game)
        elif not current_schedule_ok:
            self._schedule_retry_pending = True
            self._next_schedule_lookup = now_utc + ERROR_RETRY_INTERVAL
            if self._game_id is None:
                raise self._fetch_failure("Unable to fetch NHL schedule data")
            return
        else:
            self._clear_tracked_game()
        self._schedule_retry_pending = False
        self._next_schedule_lookup = now_utc + self._get_schedule_refresh_delta(now_utc)

    def _set_tracked_game(self, schedule_game: dict[str, Any]) -> None:
        """Update tracked game details from schedule data."""
        new_game_id = schedule_game.get("id")
        if new_game_id != self._game_id:
            self._reset_goal_tracking()
            self.api.errors = {
                path: message
                for path, message in self.api.errors.items()
                if not path.startswith("/gamecenter/")
            }
            self._tracked_game_state = str(schedule_game["gameState"]).upper()
            _LOGGER.info(
                "Tracking NHL game changed for team=%s previous_game_id=%s new_game_id=%s scheduled_state=%s start=%s",
                self.team_abbrev,
                self._game_id,
                new_game_id,
                str(schedule_game.get("gameState") or "").upper() or None,
                schedule_game.get("startTimeUTC"),
            )

        self._game_id = new_game_id
        if (
            schedule_game.get("gameState") in {"FUT", "PRE"}
            and dt_util.parse_datetime(schedule_game["startTimeUTC"]) > dt_util.utcnow()
        ):
            self._goal_tracking_initialized = True
        self._tracked_game_start = dt_util.parse_datetime(
            schedule_game.get("startTimeUTC")
        )

    def _clear_tracked_game(self) -> None:
        """Clear tracked game details when no relevant game is found."""
        if self._game_id is not None:
            _LOGGER.info(
                "No relevant NHL game found for team=%s; clearing tracked game previous_game_id=%s previous_state=%s",
                self.team_abbrev,
                self._game_id,
                self._tracked_game_state,
            )
            self._reset_goal_tracking()

        self._game_id = None
        self._tracked_game_state = None
        self._tracked_game_start = None

    def _build_no_game_sensor_data(self) -> NHLSensorData:
        """Build the default state when no game is being tracked."""
        self._tracked_game_state = None
        return NHLSensorData(
            state="No Game Scheduled",
            attrs={
                "next_game_date": "",
                "next_game_time": "",
                "next_game_datetime": None,
                "goal_tracked_team": False,
                "goal_feed_available": None,
            },
            tracked_game_state=None,
        )

    def _update_tracked_game_state(
        self,
        game_landing: dict[str, Any],
        now_utc: datetime,
        *,
        previous_game_id: int | None,
        previous_game_state: str | None,
    ) -> str | None:
        """Update tracked game state from landing data and log meaningful changes."""
        self._last_good_game_refresh_utc = now_utc
        game_state = str(game_landing.get("gameState") or "").upper() or None
        self._tracked_game_state = game_state
        self._tracked_game_start = dt_util.parse_datetime(game_landing["startTimeUTC"])
        if game_state in POSTGAME_STATES and self._postgame_started is None:
            self._postgame_started = now_utc

        if game_state != previous_game_state or self._game_id != previous_game_id:
            _LOGGER.info(
                "NHL game state updated for team=%s game_id=%s previous_state=%s new_state=%s away_score=%s home_score=%s period=%s time_remaining=%s",
                self.team_abbrev,
                self._game_id,
                previous_game_state,
                game_state,
                game_landing.get("awayTeam", {}).get("score"),
                game_landing.get("homeTeam", {}).get("score"),
                game_landing.get("periodDescriptor", {}).get("number"),
                game_landing.get("clock", {}).get("timeRemaining"),
            )

        return game_state

    def _reset_goal_tracking(self) -> None:
        """Reset goal tracking when moving to a new game.

        Goal events are deduplicated in memory. When the tracked game changes we
        intentionally drop that cache so only goals from the new game are
        considered.
        """
        self._goal_tracking_initialized = False
        self._joining_scores = None
        self._gamecenter_failed_since = None
        self._seen_goal_event_ids.clear()
        self._last_goal_event_id = None
        self._last_goal_attributes = {}
        self.goal_feed_available = None
        self.last_good_pbp_refresh = None
        self._next_pbp_lookup = dt_util.utcnow()
        self._postgame_started = None
        self._final_pbp_received = False

    def _get_polling_delta(self) -> timedelta:
        """Use fast pregame/closing cadence and quiet distant-game polling."""
        state = self._tracked_game_state
        now = dt_util.utcnow()
        if state == "PRE":
            return PREGAME_SCAN_INTERVAL
        if state in ACTIVE_GAME_STATES:
            return self.live_scan_interval
        if state == "FUT" and self._tracked_game_start is not None:
            until_pregame = self._tracked_game_start - now - timedelta(minutes=30)
            if until_pregame <= timedelta(0):
                return PREGAME_SCAN_INTERVAL
            interval = (
                FUTURE_GAME_SCAN_INTERVAL_SAME_DAY
                if is_same_local_day(self._tracked_game_start, now)
                else FUTURE_GAME_SCAN_INTERVAL_IDLE
            )
            return min(interval, until_pregame)
        if state in POSTGAME_STATES:
            return (
                POSTGAME_SCAN_INTERVAL
                if self._retain_postgame(now)
                else ERROR_RETRY_INTERVAL
                if self._schedule_retry_pending
                else timedelta(seconds=1)
            )
        if state is not None:
            self._log_unknown_game_state(state)
            # A new upstream state for a game already under way must not park
            # goal detection; keep the live cadence until it is understood.
            if self._tracked_game_start is not None and self._tracked_game_start <= now:
                return self.live_scan_interval
        return SCHEDULE_REFRESH_IDLE

    def _retain_postgame(self, now: datetime) -> bool:
        """Allow final PBP to catch up; never pin an inaccessible game forever."""
        if self._postgame_started is None:
            return True
        elapsed = now - self._postgame_started
        return elapsed < self.postgame_grace or (
            not self._final_pbp_received and elapsed < POSTGAME_MAX_WAIT
        )

    def _should_refresh_schedule(self, now_utc: datetime) -> bool:
        """Respect schedule deadlines and release games after final reconciliation.

        A healthy live game needs no schedule walk. During a sustained
        gamecenter outage, consult the schedule for a newer game or final state.
        """
        if self._force_schedule_refresh:
            return True
        if self._game_id is not None and self._tracked_game_state in ACTIVE_GAME_STATES:
            return (
                self._gamecenter_failed_since is not None
                and now_utc - self._gamecenter_failed_since >= SCHEDULE_REFRESH_LIVE
                and now_utc >= self._next_schedule_lookup
            )
        if self._schedule_retry_pending:
            return now_utc >= self._next_schedule_lookup
        return now_utc >= self._next_schedule_lookup or (
            self._tracked_game_state in POSTGAME_STATES
            and not self._retain_postgame(now_utc)
        )

    def _get_schedule_refresh_delta(self, now_utc: datetime) -> timedelta:
        """Return schedule refresh cadence based on current context."""
        if self._game_id is None or self._tracked_game_state is None:
            return SCHEDULE_REFRESH_IDLE
        if self._tracked_game_state in ACTIVE_GAME_STATES:
            return SCHEDULE_REFRESH_LIVE
        if self._tracked_game_state == "PRE":
            return SCHEDULE_REFRESH_PREGAME
        if self._tracked_game_state in POSTGAME_STATES:
            return SCHEDULE_REFRESH_POSTGAME

        if self._tracked_game_state == "FUT":
            if is_same_local_day(self._tracked_game_start, now_utc):
                return SCHEDULE_REFRESH_SAME_DAY
            return SCHEDULE_REFRESH_IDLE

        self._log_unknown_game_state(self._tracked_game_state)
        return SCHEDULE_REFRESH_IDLE

    async def _async_get_relevant_game(
        self, now_utc: datetime
    ) -> tuple[dict[str, Any] | None, bool]:
        """Look ahead lazily, without confusing partial success with an empty season."""
        season = get_season_id(now_utc)
        data = await self._async_fetch_json(
            f"/club-schedule-season/{self.team_abbrev}/{season}"
        )
        if data is None:
            return None, False
        if selected := self._select_game(data["games"], now_utc):
            return selected, True
        next_season = get_next_season_id(now_utc)
        if next_season != self._next_season_id:
            self._next_season_id = next_season
            self._next_season_cache = None
            self._next_season_failed = False
            self._next_season_lookup = now_utc
        if now_utc >= self._next_season_lookup:
            next_data = await self._async_fetch_json(
                f"/club-schedule-season/{self.team_abbrev}/{next_season}", optional=True
            )
            self._next_season_failed = next_data is None
            if next_data is not None:
                self._next_season_cache = next_data
            self._next_season_lookup = now_utc + NEXT_SEASON_CACHE_INTERVAL
        games = self._next_season_cache["games"] if self._next_season_cache else []
        return self._select_game(games, now_utc), not (
            self._next_season_failed and self._game_id is not None
        )

    def _select_game(
        self, games: list[dict[str, Any]], now: datetime
    ) -> dict[str, Any] | None:
        """Keep a closing game, then prefer LIVE over PRE and the next fixture."""
        games = sorted(
            (
                game
                for game in games
                if game.get("gameScheduleState", "OK") not in BLOCKED_SCHEDULE_STATES
                and game.get("gameState") not in BLOCKED_SCHEDULE_STATES
            ),
            key=lambda game: (game["startTimeUTC"], game["id"]),
        )
        current = next((game for game in games if game["id"] == self._game_id), None)
        if current is not None:
            current_state = current["gameState"]
            if (
                self._gamecenter_failed_since is not None
                and now - self._gamecenter_failed_since >= SCHEDULE_REFRESH_LIVE
            ):
                newer = next(
                    (
                        game
                        for game in games
                        if game["startTimeUTC"] > current["startTimeUTC"]
                        and game["gameState"] in LIVE_GAME_STATES
                    ),
                    None,
                )
                if newer is not None:
                    self._retired_game_ids.add(current["id"])
                    return newer
            if current_state in POSTGAME_STATES:
                outage_expired = self._gamecenter_failed_since is not None and (
                    now - self._gamecenter_failed_since >= POSTGAME_MAX_WAIT
                )
                if not outage_expired and (
                    self._tracked_game_state in ACTIVE_GAME_STATES
                    or self._retain_postgame(now)
                ):
                    return current
                self._retired_game_ids.add(current["id"])
            elif self._tracked_game_state in POSTGAME_STATES:
                # Do not regress to a cached PRE/LIVE schedule after a final landing.
                if self._retain_postgame(now):
                    return current
                self._retired_game_ids.add(current["id"])
            elif (
                current_state in ACTIVE_GAME_STATES
                or self._tracked_game_state in ACTIVE_GAME_STATES
            ):
                # Never abandon a game that is still being played or decided.
                return current
        eligible = [game for game in games if game["id"] not in self._retired_game_ids]
        for states in (ACTIVE_GAME_STATES, {"PRE"}):
            active = [game for game in eligible if game["gameState"] in states]
            if active:
                # Keep the chosen split-squad game stable if it has equal priority.
                return next(
                    (game for game in active if game["id"] == self._game_id), active[0]
                )
        upcoming = [
            game
            for game in eligible
            if game["gameState"] == "FUT"
            and dt_util.parse_datetime(game["startTimeUTC"]) >= now - timedelta(hours=6)
        ]
        if upcoming:
            return upcoming[0]
        recent = [
            game
            for game in eligible
            if game["gameState"] in POSTGAME_STATES
            and dt_util.parse_datetime(game["startTimeUTC"]) >= now - timedelta(hours=8)
        ]
        return recent[-1] if recent else None

    def _usable_pbp(self, path: str, pbp: Any) -> dict[str, Any] | None:
        """Return a play-by-play payload only when it can drive goal tracking."""
        if pbp is None:
            return None
        try:
            validate_payload(path, pbp)
        except (ValueError, TypeError) as err:
            self.api.record_error(path, str(err))
            return None
        if str(pbp["gameState"]).upper() not in GOAL_TRACKING_GAME_STATES:
            # Normal for a few seconds around puck drop; retry next cycle.
            _LOGGER.debug(
                "Play-by-play for team=%s is behind the scoreboard (state=%s)",
                self.team_abbrev,
                pbp["gameState"],
            )
            return None
        return pbp

    def _pbp_retry_delta(self, game_state: str) -> timedelta:
        """Retry an unusable scoring feed on the next live poll, not a minute later."""
        if game_state in ACTIVE_GAME_STATES:
            return self.live_scan_interval
        return ERROR_RETRY_INTERVAL

    async def _async_add_goal_attributes(
        self,
        game_landing: dict[str, Any],
        attrs: dict[str, Any],
        *,
        pbp: Any = _PBP_UNFETCHED,
        partial: bool = False,
    ) -> None:
        """Emit new regulation/OT goals from whichever feed reports them first.

        Play-by-play is the primary source. Goals in the gamecenter scoring
        summary that play-by-play has not published yet are announced from the
        summary. Both feeds share NHL event IDs, so each goal fires once.
        """
        game_state = game_landing["gameState"].upper()
        if game_state in PREGAME_STATES and self._joining_scores is None:
            self._goal_tracking_initialized = True
        if game_state not in GOAL_TRACKING_GAME_STATES:
            self.goal_feed_available = None
            attrs.update(goal_tracked_team=False, goal_feed_available=None)
            return
        now = dt_util.utcnow()
        path = f"/gamecenter/{game_landing['id']}/play-by-play"
        if pbp is _PBP_UNFETCHED:
            pbp = None
            if now >= self._next_pbp_lookup:
                pbp = await self._async_fetch_json(path, **self._fetch_kwargs())
        pbp = self._usable_pbp(path, pbp)

        home_team, away_team = game_landing["homeTeam"], game_landing["awayTeam"]
        roster_map: dict[int, dict[str, Any]] = {}
        goal_plays: list[dict[str, Any]] = []
        all_goal_plays: list[dict[str, Any]] = []
        if pbp is None:
            if not partial and now >= self._next_pbp_lookup:
                retry_from = (
                    self._last_refresh_started_utc
                    if game_state in ACTIVE_GAME_STATES
                    and self._last_refresh_started_utc
                    else now
                )
                self._next_pbp_lookup = retry_from + self._pbp_retry_delta(game_state)
        else:
            roster_map = {
                player["playerId"]: player
                for player in pbp["rosterSpots"]
                if type(player.get("playerId")) is int
            }
            all_goal_plays = [
                play for play in pbp["plays"] if play.get("typeDescKey") == "goal"
            ]
            complete_plays = [
                play
                for play in all_goal_plays
                if is_complete_goal_play(play)
                and play["details"]["eventOwnerTeamId"]
                in (home_team["id"], away_team["id"])
            ]
            if len(complete_plays) != len(all_goal_plays):
                _LOGGER.debug(
                    "Skipping %s incomplete goal play(s) for team=%s game=%s",
                    len(all_goal_plays) - len(complete_plays),
                    self.team_abbrev,
                    game_landing["id"],
                )
            goal_plays = [
                play
                for play in complete_plays
                if play["periodDescriptor"]["periodType"] != "SO"
            ]
            complete_order = all(
                isinstance(play.get("sortOrder"), int) for play in goal_plays
            )
            goal_plays.sort(
                key=lambda play: goal_order(play, use_sort_order=complete_order)
            )
        payloads = []
        for play in goal_plays:
            try:
                payloads.append(
                    self._build_goal_payload(
                        play, roster_map, home_team, away_team, game_landing
                    )
                )
            except (TypeError, ValueError, KeyError, AttributeError) as err:
                _LOGGER.debug(
                    "Skipping malformed goal play %s: %s", play["eventId"], err
                )
        pbp_event_ids = {payload["event_id"] for payload in payloads}
        summary_payloads = []
        summary = summary_goals(game_landing)
        for goal, descriptor in summary:
            if goal["eventId"] in pbp_event_ids:
                continue
            try:
                summary_payloads.append(
                    self._build_summary_goal_payload(
                        goal, descriptor, roster_map, home_team, away_team, game_landing
                    )
                )
            except (TypeError, ValueError, KeyError, AttributeError) as err:
                _LOGGER.debug(
                    "Skipping malformed summary goal %s: %s", goal["eventId"], err
                )
        if summary_payloads:
            # Stable sort keeps play-by-play order for any tie.
            payloads = sorted(
                payloads + summary_payloads,
                key=lambda payload: chronological_order(
                    payload["period_number"], payload["time_in_period"]
                ),
            )

        teams = (home_team, away_team)
        scores = {team["id"]: team["score"] for team in teams if "score" in team}
        if (
            len(scores) == 2
            and game_state in ENDED_GAME_STATES
            and game_landing.get("periodDescriptor", {}).get("periodType") == "SO"
            and abs(home_team["score"] - away_team["score"]) == 1
        ):
            winner = max(teams, key=lambda team: team["score"])
            scores[winner["id"]] -= 1

        # Count identified goals rather than trusting PBP scoreboard headers:
        # those can already include the winner before its play is published.
        ids_by_team = {team["id"]: set() for team in teams}
        for payload in payloads:
            ids_by_team[payload["goal_team_id"]].add(payload["event_id"])
        headers_agree = not pbp or all(
            pbp.get(key, {}).get("score", team.get("score")) == team.get("score")
            for key, team in zip(("homeTeam", "awayTeam"), teams, strict=True)
        )
        reconciled = (
            headers_agree
            and len(scores) == 2
            and all(
                len(ids_by_team[team_id]) == score for team_id, score in scores.items()
            )
        )
        feed_ok = pbp is not None and (bool(goal_plays) or reconciled)
        if not partial:
            self.goal_feed_available = feed_ok
            attrs["goal_feed_available"] = feed_ok
            if feed_ok:
                self.last_good_pbp_refresh = now
            if game_state in POSTGAME_STATES:
                self._final_pbp_received = bool(
                    reconciled and pbp and pbp["gameState"].upper() in POSTGAME_STATES
                )

        if not self._goal_tracking_initialized:
            if self._joining_scores is None:
                # Remember even incomplete historical IDs from the first
                # snapshot. Never move the score boundary forward on retry.
                self._seen_goal_event_ids.update(summary_event_ids(game_landing))
                self._seen_goal_event_ids.update(
                    str(play["eventId"])
                    for play in all_goal_plays
                    if type(play.get("eventId")) is int
                )
                if len(scores) != 2:
                    return
                self._joining_scores = scores.copy()
                if pbp and game_state not in ENDED_GAME_STATES:
                    for key, team in zip(("homeTeam", "awayTeam"), teams, strict=True):
                        team_id = team["id"]
                        self._joining_scores[team_id] = max(
                            scores[team_id],
                            pbp.get(key, {}).get("score", 0),
                            len(ids_by_team[team_id]),
                        )

            # Use the score ON the goal, never a fallback scoreboard value.
            # With a complete chronological list, ordinal is also reliable.
            ordinals = {team["id"]: set() for team in teams}
            play_details = {play["eventId"]: play["details"] for play in goal_plays}
            goal_details = {goal["eventId"]: goal for goal, _ in summary}
            eligible = []
            for payload in payloads:
                owner, event_id = payload["goal_team_id"], payload["event_id"]
                ordinals[owner].add(event_id)
                key = "homeScore" if owner == home_team["id"] else "awayScore"
                score = play_details.get(event_id, {}).get(key)
                if type(score) is not int:
                    score = goal_details.get(event_id, {}).get(key)
                if type(score) is not int:
                    if not reconciled:
                        continue
                    score = len(ordinals[owner])
                if score <= self._joining_scores[owner]:
                    self._seen_goal_event_ids.add(str(event_id))
                eligible.append(payload)
            payloads = eligible
            self._goal_tracking_initialized = reconciled and all(
                scores[owner] >= boundary
                for owner, boundary in self._joining_scores.items()
            )

        for payload in payloads:
            event_id = str(payload["event_id"])
            if event_id in self._seen_goal_event_ids:
                continue
            if self._shutdown_requested or self.hass.is_stopping:
                return
            self._seen_goal_event_ids.add(event_id)
            self.hass.bus.async_fire("nhl_goal", payload)
            _LOGGER.info(
                "NHL goal team=%s game=%s event=%s scorer=%s source=%s",
                self.team_abbrev,
                game_landing["id"],
                event_id,
                payload["scoring_player_name"],
                payload["goal_source"],
            )

        if partial:
            return
        if not payloads:
            if feed_ok:
                self._last_goal_attributes = {"goal_tracked_team": False}
                self._last_goal_event_id = None
            attrs.update(self._last_goal_attributes)
            return
        latest_goal_payload = payloads[-1]
        attrs.update(
            {
                "goal_type": latest_goal_payload.get("goal_type", ""),
                "goal_team_id": latest_goal_payload.get("goal_team_id"),
                "goal_event_id": latest_goal_payload.get("event_id"),
                "goal_team_abbrev": latest_goal_payload.get("goal_team_abbrev", ""),
                "goal_team_name": latest_goal_payload.get("goal_team_name", ""),
                "scoring_player_name": latest_goal_payload.get(
                    "scoring_player_name", ""
                ),
                "scoring_player_total": latest_goal_payload.get("scoring_player_total"),
                "scoring_player_number": latest_goal_payload.get(
                    "scoring_player_number"
                ),
                "assist1_player_name": latest_goal_payload.get(
                    "assist1_player_name", ""
                ),
                "assist1_player_total": latest_goal_payload.get("assist1_player_total"),
                "assist1_player_number": latest_goal_payload.get(
                    "assist1_player_number"
                ),
                "assist2_player_name": latest_goal_payload.get(
                    "assist2_player_name", ""
                ),
                "assist2_player_total": latest_goal_payload.get("assist2_player_total"),
                "assist2_player_number": latest_goal_payload.get(
                    "assist2_player_number"
                ),
                "goal_period": latest_goal_payload.get("period_number"),
                "goal_period_type": latest_goal_payload.get("period_type"),
                "goal_time_remaining": latest_goal_payload.get("time_remaining", ""),
            }
        )
        attrs["goal_tracked_team"] = bool(
            latest_goal_payload.get("goal_tracked_team", False)
        )

        self._last_goal_event_id = str(latest_goal_payload["event_id"])
        self._last_goal_attributes = {
            key: value
            for key, value in attrs.items()
            if key.startswith(("goal_", "scoring_", "assist1_", "assist2_"))
            and key != "goal_feed_available"
        }

    @staticmethod
    def _player_name(player: dict[str, Any]) -> str:
        """Join an NHL player's localized first and last names."""
        name = (
            f"{localized_name(player.get('firstName'))} "
            f"{localized_name(player.get('lastName'))}"
        ).strip()
        return name or localized_name(player.get("name"))

    def _goal_team(
        self,
        goal_team_id: Any,
        home_team: dict[str, Any],
        away_team: dict[str, Any],
    ) -> tuple[str, str]:
        """Return the scoring team's abbreviation and common name."""
        for team in (home_team, away_team):
            if goal_team_id == team.get("id"):
                return (
                    team.get("abbrev", ""),
                    team.get("commonName", {}).get("default", ""),
                )
        return "", ""

    def _assemble_goal_payload(
        self,
        *,
        source: str,
        event_id: Any,
        goal_type: str,
        goal_team_id: Any,
        home_team: dict[str, Any],
        away_team: dict[str, Any],
        game_landing: dict[str, Any],
        scorer: tuple[str, Any, Any],
        assist1: tuple[str, Any, Any],
        assist2: tuple[str, Any, Any],
        period: dict[str, Any],
        time_remaining: str,
        time_in_period: str,
        home_score: Any,
        away_score: Any,
    ) -> dict[str, Any]:
        """Build the payload shared by every goal source."""
        goal_team_abbrev, goal_team_name = self._goal_team(
            goal_team_id, home_team, away_team
        )
        try:
            event_id_value = int(event_id) if event_id is not None else None
        except TypeError, ValueError:
            event_id_value = None
        return {
            "team_abbrev": self.team_abbrev,
            "game_id": game_landing.get("id"),
            "event_id": event_id_value,
            "goal_type": goal_type,
            "goal_team_id": goal_team_id,
            "goal_team_abbrev": goal_team_abbrev,
            "goal_team_name": goal_team_name,
            "goal_tracked_team": goal_team_abbrev.upper() == self.team_abbrev,
            "goal_source": source,
            "scoring_player_name": scorer[0],
            "scoring_player_total": scorer[1],
            "scoring_player_number": scorer[2],
            "assist1_player_name": assist1[0],
            "assist1_player_total": assist1[1],
            "assist1_player_number": assist1[2],
            "assist2_player_name": assist2[0],
            "assist2_player_total": assist2[1],
            "assist2_player_number": assist2[2],
            "period_number": period.get("number"),
            "period_type": period.get("periodType"),
            "time_remaining": time_remaining,
            "time_in_period": time_in_period,
            "home_score": (
                home_score
                if home_score is not None
                else game_landing.get("homeTeam", {}).get("score")
            ),
            "away_score": (
                away_score
                if away_score is not None
                else game_landing.get("awayTeam", {}).get("score")
            ),
            "home_team_abbrev": home_team.get("abbrev", ""),
            "away_team_abbrev": away_team.get("abbrev", ""),
        }

    def _build_goal_payload(
        self,
        play: dict[str, Any],
        roster_map: dict[int, dict[str, Any]],
        home_team: dict[str, Any],
        away_team: dict[str, Any],
        game_landing: dict[str, Any],
    ) -> dict[str, Any]:
        """Build a goal payload from a play-by-play goal play."""
        details = play.get("details", {})

        def player(key: str, total_key: str) -> tuple[str, Any, Any]:
            player_id = details.get(key)
            entry = roster_map.get(player_id, {}) if type(player_id) is int else {}
            return (
                self._player_name(entry),
                details.get(total_key),
                entry.get("sweaterNumber"),
            )

        return self._assemble_goal_payload(
            source="play-by-play",
            event_id=play.get("eventId"),
            goal_type=goal_strength(play, game_landing),
            goal_team_id=details.get("eventOwnerTeamId"),
            home_team=home_team,
            away_team=away_team,
            game_landing=game_landing,
            scorer=player("scoringPlayerId", "scoringPlayerTotal"),
            assist1=player("assist1PlayerId", "assist1PlayerTotal"),
            assist2=player("assist2PlayerId", "assist2PlayerTotal"),
            period=play.get("periodDescriptor", {}),
            time_remaining=play.get("timeRemaining") or "",
            time_in_period=play.get("timeInPeriod") or "",
            home_score=details.get("homeScore"),
            away_score=details.get("awayScore"),
        )

    def _build_summary_goal_payload(
        self,
        goal: dict[str, Any],
        period: dict[str, Any],
        roster_map: dict[int, dict[str, Any]],
        home_team: dict[str, Any],
        away_team: dict[str, Any],
        game_landing: dict[str, Any],
    ) -> dict[str, Any]:
        """Build a goal payload from a gamecenter scoring-summary entry."""
        abbrev = localized_name(goal.get("teamAbbrev")).upper()
        team = (
            home_team
            if abbrev == str(home_team.get("abbrev", "")).upper()
            else away_team
        )
        goal_team_id = team.get("id")
        time_in_period = str(goal["timeInPeriod"])
        remaining = max(
            0,
            period_length_seconds(
                period.get("periodType"), game_landing.get("gameType")
            )
            - elapsed_seconds(time_in_period),
        )
        raw_assists = goal.get("assists")
        assists = (
            [entry for entry in raw_assists if isinstance(entry, dict)]
            if isinstance(raw_assists, list)
            else []
        )

        def sweater(entry: dict[str, Any]) -> Any:
            player_id = entry.get("playerId")
            roster = roster_map.get(player_id, {}) if type(player_id) is int else {}
            return entry.get("sweaterNumber", roster.get("sweaterNumber"))

        def assist(index: int) -> tuple[str, Any, Any]:
            if index >= len(assists):
                return "", None, None
            entry = assists[index]
            return (
                self._player_name(entry),
                entry.get("assistsToDate"),
                sweater(entry),
            )

        strength_play = {
            "eventId": goal["eventId"],
            "periodDescriptor": period,
            "situationCode": goal.get("situationCode", ""),
            "details": {
                "eventOwnerTeamId": goal_team_id,
                "strength": goal.get("strength"),
            },
        }
        return self._assemble_goal_payload(
            source="landing",
            event_id=goal["eventId"],
            goal_type=goal_strength(strength_play, game_landing),
            goal_team_id=goal_team_id,
            home_team=home_team,
            away_team=away_team,
            game_landing=game_landing,
            scorer=(
                self._player_name(goal),
                goal.get("goalsToDate"),
                sweater(goal),
            ),
            assist1=assist(0),
            assist2=assist(1),
            period=period,
            time_remaining=f"{remaining // 60:02d}:{remaining % 60:02d}",
            time_in_period=time_in_period,
            home_score=goal.get("homeScore"),
            away_score=goal.get("awayScore"),
        )

    def _build_base_attributes(self, game_data: dict[str, Any]) -> dict[str, Any]:
        """Build shared attributes from gamecenter payload."""
        away_team = game_data.get("awayTeam", {})
        home_team = game_data.get("homeTeam", {})

        game_start = dt_util.parse_datetime(game_data.get("startTimeUTC"))
        local_start = dt_util.as_local(game_start) if game_start else None

        next_game_date = ""
        next_game_time = ""
        if local_start:
            # Use portable day/hour formatting (%-d and %-I are glibc-only).
            day = str(local_start.day)  # no leading zero, all platforms
            hour = str(int(local_start.strftime("%I")))  # strip leading zero from 12-hr
            next_game_date = local_start.strftime(f"%B {day}, %Y")
            next_game_time = local_start.strftime(f"{hour}:%M %p")

        away_record = self._format_record(away_team)
        home_record = self._format_record(home_team)
        linescore = game_data.get("clock", {})
        period_desc = game_data.get("periodDescriptor", {})
        broadcasts = self._split_broadcasts(game_data.get("tvBroadcasts", []))

        return {
            "national_broadcasts": broadcasts["national"],
            "away_broadcasts": broadcasts["away"],
            "home_broadcasts": broadcasts["home"],
            "away_id": away_team.get("id"),
            "home_id": home_team.get("id"),
            "away_name": away_team.get("commonName", {}).get("default", ""),
            "home_name": home_team.get("commonName", {}).get("default", ""),
            "away_record": away_record,
            "home_record": home_record,
            "away_logo": away_team.get("logo", ""),
            "home_logo": home_team.get("logo", ""),
            "away_logo_dark": away_team.get("darkLogo", away_team.get("logo", "")),
            "home_logo_dark": home_team.get("darkLogo", home_team.get("logo", "")),
            "next_game_date": next_game_date,
            "next_game_time": next_game_time,
            "next_game_datetime": local_start,
            "game_id": game_data.get("id"),
            "game_state": str(game_data.get("gameState") or "").upper(),
            "away_score": away_team.get("score"),
            "home_score": home_team.get("score"),
            "away_sog": away_team.get("sog"),
            "home_sog": home_team.get("sog"),
            "current_period": period_desc.get("number"),
            "current_period_type": period_desc.get("periodType"),
            "is_intermission": linescore.get("inIntermission"),
            "time_remaining": linescore.get("timeRemaining"),
            "goal_tracked_team": False,
        }

    def _format_next_game_display(self, next_game_datetime: datetime | None) -> str:
        """Format FUT state display similar to the legacy integration."""
        if next_game_datetime is None:
            return "No Game Scheduled"

        local_now = dt_util.as_local(dt_util.utcnow())
        if next_game_datetime.date() == local_now.date():
            date_prefix = "Today,"
        elif next_game_datetime.date() == (local_now + timedelta(days=1)).date():
            date_prefix = "Tomorrow,"
        else:
            # Portable: avoid Linux-only %-d directive.
            day = str(next_game_datetime.day)
            date_prefix = next_game_datetime.strftime(f"%B {day}, %Y")

        hour = str(int(next_game_datetime.strftime("%I")))
        return f"{date_prefix} {next_game_datetime.strftime(f'{hour}:%M %p')}"

    async def _async_fetch_json(
        self, path: str, *, optional: bool = False, **kwargs: Any
    ) -> dict[str, Any] | None:
        """Keep transport and schema errors out of coordinator state."""
        return await self.api.fetch(path, optional=optional, **kwargs)

    @staticmethod
    def _format_log_datetime(value: datetime | None) -> str:
        """Format a datetime for log output."""
        return value.isoformat() if value is not None else "n/a"

    def _log_unknown_game_state(self, game_state: str | None) -> None:
        """Warn once per unknown game state value."""
        if game_state in self._logged_unknown_game_states:
            return
        self._logged_unknown_game_states.add(game_state)
        _LOGGER.warning(
            "NHL sensor encountered unrecognised game state %r for team=%s; defaulting to idle polling",
            game_state,
            self.team_abbrev,
        )

    @staticmethod
    def _format_record(team_data: dict[str, Any]) -> str:
        """Format team record from wins/losses/OT losses if available."""
        if isinstance(team_data.get("record"), str):
            return team_data["record"]
        wins = team_data.get("wins")
        losses = team_data.get("losses")
        ot_losses = team_data.get("otLosses")
        if wins is None or losses is None or ot_losses is None:
            return ""
        return f"{wins}-{losses}-{ot_losses}"

    @staticmethod
    def _split_broadcasts(tv_broadcasts: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Split broadcasts into national/home/away buckets."""
        result = {"national": [], "away": [], "home": []}

        for broadcast in tv_broadcasts:
            network = broadcast.get("network")
            if not network:
                continue

            market = str(broadcast.get("market", "")).upper()
            if market in {"N", "NAT", "NATIONAL"}:
                result["national"].append(network)
            elif market in {"A", "AWAY"}:
                result["away"].append(network)
            elif market in {"H", "HOME"}:
                result["home"].append(network)
            else:
                _LOGGER.debug(
                    "NHL API returned unrecognised broadcast market %r; treating as national",
                    broadcast.get("market"),
                )
                result["national"].append(network)

        return result
