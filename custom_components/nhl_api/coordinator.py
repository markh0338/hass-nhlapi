"""NHL polling, game selection, and goal tracking."""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import chain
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
from .const import (
    DEFAULT_POSTGAME_MINUTES,
    DEFAULT_SCAN_INTERVAL_SECONDS,
    DOMAIN,
    LIVE_API_TIMEOUT_SECONDS,
)
from .helpers import (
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
LIVE_SCAN_INTERVAL = timedelta(seconds=DEFAULT_SCAN_INTERVAL_SECONDS)
SCHEDULE_REFRESH_SAME_DAY = timedelta(minutes=10)
SCHEDULE_REFRESH_PREGAME = timedelta(minutes=5)
SCHEDULE_REFRESH_LIVE = timedelta(minutes=15)
SCHEDULE_REFRESH_POSTGAME = timedelta(minutes=15)
SCHEDULE_REFRESH_IDLE = timedelta(minutes=60)
ERROR_RETRY_INTERVAL = timedelta(minutes=1)

POSTGAME_SCAN_INTERVAL = timedelta(seconds=30)
POSTGAME_MAX_WAIT = timedelta(hours=1)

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


@dataclass(slots=True)
class NHLSensorData:
    """In-memory data exposed by the coordinator."""

    state: str
    attrs: dict[str, Any]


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
        self._last_goal_attributes: dict[str, Any] = {}
        self.goal_feed_available: bool | None = None
        self.last_good_pbp_refresh: datetime | None = None
        self._postgame_started: datetime | None = None
        self._final_pbp_received = False
        self._retired_game_ids: set[int] = set()
        self._next_schedule_lookup = dt_util.utcnow()
        self._schedule_retry_pending = False
        self._force_schedule_refresh = False
        self._schedule_unsub: Callable[[], None] | None = None
        self._refresh_tasks: set[asyncio.Task] = set()
        self._last_game_landing: dict[str, Any] | None = None
        self._next_update_utc: datetime | None = None
        self._consecutive_refresh_failures = 0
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
        scheduled_run = self._next_update_utc
        self._force_schedule_refresh = True
        self._next_schedule_lookup = dt_util.utcnow()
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
        now = dt_util.utcnow()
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
            if isinstance(err, UpdateFailed):
                raise
            raise UpdateFailed(f"Invalid NHL response: {err}") from err
        else:
            self._consecutive_refresh_failures = 0
            return data
        finally:
            finished = dt_util.utcnow()
            # Live polls are start-to-start, so a slow request never widens the gap.
            deadline = None
            if self._needs_live_poll(finished):
                deadline = max(finished, now + self.effective_polling_delta)
            self._schedule_next_update(finished, deadline=deadline)

    @property
    def effective_polling_delta(self) -> timedelta:
        """Return the next poll delay: live play never backs off, only a 429 waits."""
        now = dt_util.utcnow()
        interval = self._get_polling_delta()
        if not self._needs_live_poll(now):
            if self._consecutive_refresh_failures:
                interval = min(interval, ERROR_RETRY_INTERVAL)
            # A deferred schedule lookup must never speed up live game requests.
            if self._schedule_retry_pending:
                interval = min(
                    interval,
                    max(timedelta(seconds=1), self._next_schedule_lookup - now),
                )
        if self.api.cooldown.active():
            interval = max(interval, self.api.cooldown.until - now)
        return interval

    def _needs_live_poll(self, now: datetime) -> bool:
        """Cover puck drop and give a late winning goal a minute to arrive."""
        state = self._tracked_game_state
        if state in POSTGAME_STATES:
            return (
                not self._final_pbp_received
                and self._postgame_started is not None
                and now - self._postgame_started < timedelta(minutes=1)
            )
        return state in ACTIVE_GAME_STATES or (
            self._tracked_game_start is not None and now >= self._tracked_game_start
        )

    def _fetch_kwargs(self) -> dict[str, Any]:
        """Fail fast during live play; the next poll is only seconds away."""
        if self._tracked_game_state == "PRE" or self._needs_live_poll(dt_util.utcnow()):
            return {"timeout": LIVE_API_TIMEOUT_SECONDS, "retries": 0}
        return {}

    def _fetch_failure(self, message: str) -> UpdateFailed:
        """Log unreachable-service failures at info level on HA 2026.12+."""
        if self.api.last_failure_unreachable and not self.api.cooldown.active():
            return UpdateFailedUnreachable(message)
        return UpdateFailed(message)

    async def _async_build_sensor_data(self, now_utc: datetime) -> NHLSensorData:
        """Build the sensor state and attributes for the current refresh."""
        previous_game_id = self._game_id
        previous_game_state = self._tracked_game_state
        if self._should_refresh_schedule(now_utc):
            await self._async_refresh_tracked_game(now_utc)

        if self._game_id is None:
            return self._build_no_game_sensor_data()

        landing_path = f"/gamecenter/{self._game_id}/landing"
        pbp_path = f"/gamecenter/{self._game_id}/play-by-play"
        fetch_kwargs = self._fetch_kwargs()
        if self._tracked_game_state in PBP_PREFETCH_STATES or self._needs_live_poll(
            now_utc
        ):
            async with asyncio.TaskGroup() as group:
                landing_task = group.create_task(
                    self.api.fetch(landing_path, **fetch_kwargs)
                )
                pbp_task = group.create_task(self.api.fetch(pbp_path, **fetch_kwargs))
                done, pending = await asyncio.wait(
                    (landing_task, pbp_task), return_when=asyncio.FIRST_COMPLETED
                )
                # On a midgame restart, establish history from BOTH feeds.
                # A stale first response alone could replay the other feed's goals.
                if pending and self._goal_tracking_initialized:
                    early_pbp = pbp_task.result() if pbp_task in done else None
                    first = (
                        landing_task.result()
                        if landing_task in done
                        else self._gamecenter_from_pbp(pbp_path, early_pbp)
                    )
                    if (
                        first
                        and first["gameState"].upper() in GOAL_TRACKING_GAME_STATES
                        and first.get("gameScheduleState")
                        not in BLOCKED_SCHEDULE_STATES
                    ):
                        self._add_goal_attributes(
                            first, {}, pbp=early_pbp, partial=True
                        )
            game_landing, pbp = landing_task.result(), pbp_task.result()
        else:
            game_landing = await self.api.fetch(landing_path, **fetch_kwargs)
            pbp = None
            if (
                game_landing
                and game_landing["gameState"].upper() in GOAL_TRACKING_GAME_STATES
            ):
                # An unexpectedly early start: process landing before the extra request.
                if (
                    self._goal_tracking_initialized
                    and game_landing.get("gameScheduleState")
                    not in BLOCKED_SCHEDULE_STATES
                ):
                    self._add_goal_attributes(game_landing, {}, pbp=None, partial=True)
                pbp = await self.api.fetch(
                    pbp_path, timeout=LIVE_API_TIMEOUT_SECONDS, retries=0
                )
        if game_landing is None:
            # Play-by-play carries the same scoreboard fields, so a landing
            # failure need not discard a goal the scoring feed already has.
            game_landing = self._gamecenter_from_pbp(pbp_path, pbp)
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
            and self._usable_pbp(pbp_path, pbp)
        ):
            game_landing = self._merge_pbp_scoreboard(game_landing, pbp)
        self._last_game_landing = game_landing
        game_state = self._update_tracked_game_state(
            game_landing,
            now_utc,
            previous_game_id=previous_game_id,
            previous_game_state=previous_game_state,
        )

        attrs = self._build_base_attributes(game_landing)
        self._add_goal_attributes(game_landing, attrs, pbp=pbp)

        if game_state == "FUT":
            days = (
                attrs["next_game_datetime"].date() - dt_util.as_local(now_utc).date()
            ).days
            prefix = {0: "Today,", 1: "Tomorrow,"}.get(days, attrs["next_game_date"])
            state = f"{prefix} {attrs['next_game_time']}"
        else:
            state = game_state or "No Game Scheduled"

        return NHLSensorData(state=state, attrs=attrs)

    def _merge_pbp_scoreboard(
        self, landing: dict[str, Any], pbp: dict[str, Any]
    ) -> dict[str, Any]:
        """Overlay live game state and scores from play-by-play onto a landing payload."""
        merged = {**landing, "gameState": pbp["gameState"]}
        for key in ("homeTeam", "awayTeam"):
            if "score" in pbp.get(key, {}):
                merged[key] = {**landing[key], "score": pbp[key]["score"]}
        return merged

    def _gamecenter_from_pbp(self, pbp_path: str, pbp: Any) -> dict[str, Any] | None:
        """Use fresh play-by-play, borrowing missing team metadata for this game."""
        if not isinstance(pbp, dict) or pbp.get("id") != self._game_id:
            return None
        try:
            validate_gamecenter(pbp)
        except (ValueError, TypeError, AttributeError) as err:
            if self._last_game_landing and self._usable_pbp(pbp_path, pbp):
                merged = self._merge_pbp_scoreboard(self._last_game_landing, pbp)
                merged.pop("summary", None)
                return merged
            _LOGGER.debug("Play-by-play cannot replace the scoreboard: %s", err)
            return None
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
        self._tracked_game_start = dt_util.parse_datetime(schedule_game["startTimeUTC"])
        if (
            self._tracked_game_state in PREGAME_STATES
            and schedule_game["gameState"] in ACTIVE_GAME_STATES
        ):
            self._tracked_game_state = schedule_game["gameState"]
        if (
            self._tracked_game_state in PREGAME_STATES
            and self._tracked_game_start > dt_util.utcnow()
        ):
            self._goal_tracking_initialized = True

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
        self._last_game_landing = None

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
        self._last_goal_attributes = {}
        self.goal_feed_available = None
        self.last_good_pbp_refresh = None
        self._postgame_started = None
        self._final_pbp_received = False
        self._last_game_landing = None

    def _get_polling_delta(self) -> timedelta:
        """Use fast pregame/closing cadence and quiet distant-game polling."""
        state = self._tracked_game_state
        now = dt_util.utcnow()
        if self._needs_live_poll(now):
            return self.live_scan_interval
        if state in PREGAME_STATES:
            if self._tracked_game_start is None:
                return PREGAME_SCAN_INTERVAL
            until_start = self._tracked_game_start - now
            until_pregame = until_start - timedelta(minutes=30)
            if state == "PRE" or until_pregame <= timedelta(0):
                return min(PREGAME_SCAN_INTERVAL, until_start)
            return min(self._get_schedule_refresh_delta(now), until_pregame)
        if state in POSTGAME_STATES:
            return (
                POSTGAME_SCAN_INTERVAL
                if self._retain_postgame(now)
                else ERROR_RETRY_INTERVAL
                if self._schedule_retry_pending
                else timedelta(seconds=1)
            )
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
        if self._tracked_game_state in ACTIVE_GAME_STATES:
            return (
                self._gamecenter_failed_since is not None
                and now_utc - self._gamecenter_failed_since >= SCHEDULE_REFRESH_LIVE
                and now_utc >= self._next_schedule_lookup
            )
        if self._tracked_game_state in POSTGAME_STATES and self._needs_live_poll(
            now_utc
        ):
            return False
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

        return SCHEDULE_REFRESH_IDLE

    async def _async_get_relevant_game(
        self, now_utc: datetime
    ) -> tuple[dict[str, Any] | None, bool]:
        """Look ahead lazily, without confusing partial success with an empty season."""
        season = get_season_id(now_utc)
        data = await self.api.fetch(
            f"/club-schedule-season/{self.team_abbrev}/{season}", **self._fetch_kwargs()
        )
        if data is None:
            return None, False
        if selected := self._select_game(data["games"], now_utc):
            return selected, True
        next_data = await self.api.fetch(
            f"/club-schedule-season/{self.team_abbrev}/{get_next_season_id(now_utc)}",
            optional=True,
        )
        return self._select_game(next_data["games"] if next_data else [], now_utc), True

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
        if pbp.get("gameScheduleState") in BLOCKED_SCHEDULE_STATES:
            return None
        if pbp["gameState"].upper() not in GOAL_TRACKING_GAME_STATES:
            # Normal for a few seconds around puck drop; retry next cycle.
            _LOGGER.debug(
                "Play-by-play for team=%s is behind the scoreboard (state=%s)",
                self.team_abbrev,
                pbp["gameState"],
            )
            return None
        return pbp

    def _add_goal_attributes(
        self,
        game_landing: dict[str, Any],
        attrs: dict[str, Any],
        *,
        pbp: dict[str, Any] | None,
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
        pbp = self._usable_pbp(path, pbp)

        home_team, away_team = game_landing["homeTeam"], game_landing["awayTeam"]
        roster_map: dict[int, dict[str, Any]] = {}
        goal_plays: list[dict[str, Any]] = []
        all_goal_plays: list[dict[str, Any]] = []
        if pbp is not None:
            roster_map = {
                player["playerId"]: player
                for player in pbp["rosterSpots"]
                if type(player.get("playerId")) is int
            }
            all_goal_plays = [
                play for play in pbp["plays"] if play.get("typeDescKey") == "goal"
            ]
            goal_plays = [
                play
                for play in all_goal_plays
                if is_complete_goal_play(play)
                and play["details"]["eventOwnerTeamId"]
                in (home_team["id"], away_team["id"])
                and play["periodDescriptor"]["periodType"] != "SO"
            ]
            complete_order = all(
                isinstance(play.get("sortOrder"), int) for play in goal_plays
            )
            goal_plays.sort(
                key=lambda play: goal_order(play, use_sort_order=complete_order)
            )
        summary = summary_goals(game_landing)
        # Prefer a complete play when both feeds have the same event.
        by_id = {}
        for goal, period in chain(((play, None) for play in goal_plays), summary):
            event_id = goal["eventId"]
            if event_id in by_id or (
                partial and str(event_id) in self._seen_goal_event_ids
            ):
                continue
            try:
                by_id[event_id] = self._build_goal_payload(
                    goal, roster_map, game_landing, summary_period=period
                )
            except (TypeError, ValueError, KeyError, AttributeError) as err:
                _LOGGER.debug("Skipping malformed goal %s: %s", event_id, err)
        payloads = list(by_id.values())
        if any(p["goal_source"] == "landing" for p in payloads):
            payloads.sort(
                key=lambda p: (p["period_number"], elapsed_seconds(p["time_in_period"]))
            )

        if partial:
            self._fire_goals(payloads)
            return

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
        counts = Counter(payload["goal_team_id"] for payload in payloads)
        headers_agree = not pbp or all(
            pbp.get(key, {}).get("score", team.get("score")) == team.get("score")
            for key, team in zip(("homeTeam", "awayTeam"), teams, strict=True)
        )
        reconciled = headers_agree and len(scores) == 2 and counts == Counter(scores)
        feed_ok = pbp is not None and (bool(goal_plays) or reconciled)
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
                            counts[team_id],
                        )

            # Use the score ON the goal, never a fallback scoreboard value.
            # With a complete chronological list, ordinal is also reliable.
            ordinals = Counter()
            play_details = {play["eventId"]: play["details"] for play in goal_plays}
            goal_details = {goal["eventId"]: goal for goal, _ in summary}
            eligible = []
            for payload in payloads:
                owner, event_id = payload["goal_team_id"], payload["event_id"]
                ordinals[owner] += 1
                key = "homeScore" if owner == home_team["id"] else "awayScore"
                score = play_details.get(event_id, {}).get(key)
                if type(score) is not int:
                    score = goal_details.get(event_id, {}).get(key)
                if type(score) is not int:
                    if not reconciled:
                        continue
                    score = ordinals[owner]
                if score <= self._joining_scores[owner]:
                    self._seen_goal_event_ids.add(str(event_id))
                eligible.append(payload)
            payloads = eligible
            self._goal_tracking_initialized = reconciled and all(
                scores[owner] >= boundary
                for owner, boundary in self._joining_scores.items()
            )

        self._fire_goals(payloads)
        if not payloads:
            if feed_ok:
                self._last_goal_attributes = {"goal_tracked_team": False}
            attrs.update(self._last_goal_attributes)
            return
        latest = payloads[-1]
        self._last_goal_attributes = {
            key: value
            for key, value in latest.items()
            if key.startswith(("goal_", "scoring_", "assist1_", "assist2_"))
            and key != "goal_source"
        }
        self._last_goal_attributes.update(
            goal_event_id=latest["event_id"],
            goal_period=latest["period_number"],
            goal_period_type=latest["period_type"],
            goal_time_remaining=latest["time_remaining"],
        )
        attrs.update(self._last_goal_attributes)

    def _fire_goals(self, payloads: list[dict[str, Any]]) -> None:
        """Dispatch each play once, including when both feeds report it."""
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
                payload["game_id"],
                event_id,
                payload["scoring_player_name"],
                payload["goal_source"],
            )

    def _build_goal_payload(
        self,
        goal: dict[str, Any],
        roster: dict[int, dict[str, Any]],
        landing: dict[str, Any],
        *,
        summary_period: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Normalize the two NHL goal formats into one Home Assistant event."""
        home, away = landing["homeTeam"], landing["awayTeam"]
        elapsed = goal.get("timeInPeriod") or ""
        if summary_period is None:
            period = goal["periodDescriptor"]
            details = goal["details"]
            team = home if details["eventOwnerTeamId"] == home["id"] else away
            remaining = goal.get("timeRemaining") or ""
        else:
            period = summary_period
            details = goal
            abbrev = localized_name(goal["teamAbbrev"]).upper()
            team = home if abbrev == home["abbrev"].upper() else away
            length = period_length_seconds(
                period["periodType"], landing.get("gameType")
            )
            seconds = max(0, length - elapsed_seconds(elapsed))
            remaining = f"{seconds // 60:02d}:{seconds % 60:02d}"

        payload = {
            "team_abbrev": self.team_abbrev,
            "game_id": landing["id"],
            "event_id": goal["eventId"],
            "goal_type": goal_strength(goal, landing, owner=team["id"]),
            "goal_team_id": team["id"],
            "goal_team_abbrev": team["abbrev"],
            "goal_team_name": localized_name(team.get("commonName")),
            "goal_tracked_team": team["abbrev"].upper() == self.team_abbrev,
            "goal_source": "landing" if summary_period is not None else "play-by-play",
            "period_number": period["number"],
            "period_type": period["periodType"],
            "time_remaining": remaining,
            "time_in_period": elapsed,
            "home_team_abbrev": home["abbrev"],
            "away_team_abbrev": away["abbrev"],
        }
        for side, club in (("home", home), ("away", away)):
            score = details.get(f"{side}Score")
            payload[f"{side}_score"] = score if score is not None else club.get("score")

        # Landing embeds the players; play-by-play references the roster by ID.
        players = [goal]
        if isinstance(assists := goal.get("assists"), list):
            players.extend(assist for assist in assists if isinstance(assist, dict))
        for index, role in enumerate(("scoring", "assist1", "assist2")):
            if summary_period is None:
                player_id = details.get(f"{role}PlayerId")
                player = roster.get(player_id, {}) if type(player_id) is int else {}
                total = details.get(f"{role}PlayerTotal")
                number = player.get("sweaterNumber")
            else:
                player = players[index] if index < len(players) else {}
                total = player.get("assistsToDate" if index else "goalsToDate")
                player_id = player.get("playerId")
                number = player.get("sweaterNumber")
                if "sweaterNumber" not in player and type(player_id) is int:
                    number = roster.get(player_id, {}).get("sweaterNumber")
            name = f"{localized_name(player.get('firstName'))} {localized_name(player.get('lastName'))}".strip()
            payload[f"{role}_player_name"] = name or localized_name(player.get("name"))
            payload[f"{role}_player_total"] = total
            payload[f"{role}_player_number"] = number
        return payload

    def _build_base_attributes(self, game_data: dict[str, Any]) -> dict[str, Any]:
        """Build shared attributes from gamecenter payload."""
        local_start = dt_util.as_local(
            dt_util.parse_datetime(game_data["startTimeUTC"])
        )
        linescore = game_data.get("clock", {})
        period_desc = game_data.get("periodDescriptor", {})
        broadcasts = self._split_broadcasts(game_data.get("tvBroadcasts", []))

        attrs = {
            "national_broadcasts": broadcasts["national"],
            "away_broadcasts": broadcasts["away"],
            "home_broadcasts": broadcasts["home"],
            "next_game_date": local_start.strftime(f"%B {local_start.day}, %Y"),
            "next_game_time": local_start.strftime("%I:%M %p").lstrip("0"),
            "next_game_datetime": local_start,
            "game_id": game_data.get("id"),
            "game_state": str(game_data.get("gameState") or "").upper(),
            "current_period": period_desc.get("number"),
            "current_period_type": period_desc.get("periodType"),
            "is_intermission": linescore.get("inIntermission"),
            "time_remaining": linescore.get("timeRemaining"),
            "goal_tracked_team": False,
        }

        for side in ("away", "home"):
            team = game_data[f"{side}Team"]
            for key in ("id", "score", "sog"):
                attrs[f"{side}_{key}"] = team.get(key)
            attrs[f"{side}_name"] = localized_name(team.get("commonName"))
            attrs[f"{side}_record"] = self._format_record(team)
            attrs[f"{side}_logo"] = team.get("logo", "")
            attrs[f"{side}_logo_dark"] = team.get("darkLogo", team.get("logo", ""))
        return attrs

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
