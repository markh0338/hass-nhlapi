"""Goal-latency regressions: OVER state, feed failures, backoff and dual sources."""

import asyncio
import copy
import json
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import frame

from custom_components.nhl_api import coordinator as module
from custom_components.nhl_api.const import LIVE_API_TIMEOUT_SECONDS

FIXTURES = Path(__file__).parent / "fixtures"
LANDING = json.loads((FIXTURES / "landing.json").read_text())
PBP = json.loads((FIXTURES / "pbp.json").read_text())
GOALS = PBP["plays"]
NOW = datetime(2026, 5, 30, 3, tzinfo=UTC)
GID = LANDING["id"]
LANDING_PATH = f"/gamecenter/{GID}/landing"
PBP_PATH = f"/gamecenter/{GID}/play-by-play"


def live_pair(landing_state="LIVE", pbp_state="LIVE", goals=7):
    """Landing/PBP pair where play-by-play holds the first ``goals`` goals."""
    pbp = copy.deepcopy(PBP)
    pbp["plays"] = pbp["plays"][:goals]
    pbp["gameState"] = pbp_state
    landing = copy.deepcopy(LANDING)
    landing["gameState"] = landing_state
    return landing, pbp


def summary_period(event_id=1021, team="CAR", time="16:19", number=3, kind="REG"):
    """A scoring-summary period shaped like the live NHL landing payload."""
    return {
        "periodDescriptor": {
            "number": number,
            "periodType": kind,
            "maxRegulationPeriods": 3,
        },
        "goals": [
            {
                "situationCode": "1551",
                "eventId": event_id,
                "strength": "ev",
                "playerId": 8482093,
                "firstName": {"default": "Seth"},
                "lastName": {"default": "Jarvis"},
                "teamAbbrev": {"default": team},
                "goalsToDate": 9,
                "awayScore": 1,
                "homeScore": 6,
                "timeInPeriod": time,
                "assists": [
                    {
                        "playerId": 8478427,
                        "firstName": {"default": "Sebastian"},
                        "lastName": {"default": "Aho"},
                        "assistsToDate": 14,
                        "sweaterNumber": 20,
                    }
                ],
            }
        ],
    }


class LiveReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant("/tmp/nhl-live-tests")
        frame.async_setup(self.hass)
        self.clock = patch.object(module.dt_util, "utcnow", return_value=NOW).start()
        patch.object(
            module, "async_track_point_in_utc_time", return_value=MagicMock()
        ).start()
        with patch.object(module, "async_get_clientsession", return_value=MagicMock()):
            self.c = module.NHLDataUpdateCoordinator(
                self.hass, "MTL", timedelta(seconds=2)
            )
        self.remove = self.c.async_add_listener(lambda: None)
        self.fire = patch.object(type(self.hass.bus), "async_fire").start()
        self.addCleanup(patch.stopall)
        # Tracking a live game in which the first six goals were already seen.
        self.c._game_id = GID
        self.c._tracked_game_state = "LIVE"
        self.c._tracked_game_start = NOW - timedelta(hours=2)
        self.c._next_schedule_lookup = NOW - timedelta(minutes=1)
        self.c._goal_tracking_initialized = True
        self.c._seen_goal_event_ids = {str(play["eventId"]) for play in GOALS[:6]}
        self.c.api.fetch = AsyncMock()

    async def asyncTearDown(self):
        await self.c.async_shutdown()
        self.remove()

    def serve(self, landing, pbp, schedule=None):
        async def fetch(path, **kwargs):
            if "schedule" in path:
                return schedule
            return landing if path.endswith("landing") else pbp

        self.c.api.fetch.side_effect = fetch

    def fired_ids(self):
        return [call.args[1]["event_id"] for call in self.fire.call_args_list]

    async def test_midgame_outage_keeps_original_score_boundary(self):
        self.c._goal_tracking_initialized = False
        self.c._seen_goal_event_ids.clear()
        landing, pbp = live_pair()
        landing["homeTeam"]["score"] -= 1
        landing["summary"] = {}
        self.serve(landing, None)
        await self.c.async_refresh()
        landing["homeTeam"]["score"] += 1
        landing["summary"] = {"scoring": [summary_period()]}
        self.clock.return_value += timedelta(seconds=2)
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [1021])
        self.serve(landing, pbp)
        self.clock.return_value += timedelta(seconds=2)
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [1021])
        self.assertTrue(self.c._goal_tracking_initialized)

    async def test_matching_headers_do_not_reconcile_missing_goal(self):
        landing, pbp = live_pair("FINAL", "FINAL", goals=6)
        landing["summary"] = {}
        for key in ("homeTeam", "awayTeam"):
            pbp[key] = landing[key]
        self.c.postgame_grace = timedelta(0)
        self.c._next_schedule_lookup = NOW + timedelta(minutes=15)
        self.serve(landing, pbp)
        await self.c.async_refresh()
        self.assertTrue(self.c._retain_postgame(NOW))
        self.assertFalse(self.c._final_pbp_received)
        pbp["plays"].append(GOALS[-1])
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [1021])
        self.assertFalse(self.c._retain_postgame(NOW))

    async def test_partial_midgame_list_does_not_replay_late_history(self):
        self.c._goal_tracking_initialized = False
        self.c._seen_goal_event_ids.clear()
        landing, pbp = live_pair()
        landing["summary"] = {}
        missing = pbp["plays"].pop(1)
        for key in ("homeTeam", "awayTeam"):
            pbp[key] = landing[key]
        self.serve(landing, pbp)
        await self.c.async_refresh()
        self.assertFalse(self.c._goal_tracking_initialized)
        pbp["plays"].append(missing)
        await self.c.async_refresh()
        self.assertTrue(self.c._goal_tracking_initialized)
        self.assertEqual(self.fired_ids(), [])

    async def test_unreachable_live_game_rechecks_schedule_and_moves_on(self):
        self.serve(None, None)
        await self.c.async_refresh()
        self.assertFalse(self.c._should_refresh_schedule(NOW))
        self.clock.return_value += timedelta(hours=1)
        games = [
            {"id": GID, "gameState": "FINAL", "startTimeUTC": LANDING["startTimeUTC"]},
            {"id": GID + 1, "gameState": "LIVE", "startTimeUTC": NOW.isoformat()},
        ]
        landing, pbp = live_pair()
        landing["id"] = pbp["id"] = GID + 1
        self.serve(landing, pbp, {"games": games})
        await self.c.async_refresh()
        self.assertTrue(self.c.last_update_success)
        self.assertEqual(self.c.data.attrs["game_id"], GID + 1)
        self.assertEqual(self.fired_ids(), [])

    async def test_event_fires_while_other_endpoint_is_still_pending(self):
        for fast in ("play-by-play", "landing"):
            with self.subTest(fast=fast):
                self.fire.reset_mock()
                self.c._seen_goal_event_ids.discard("1021")
                landing, pbp = live_pair()
                landing["summary"] = {"scoring": [summary_period()]}
                for key in ("homeTeam", "awayTeam", "startTimeUTC"):
                    pbp[key] = landing[key]
                release, fired = asyncio.Event(), asyncio.Event()
                self.fire.side_effect = lambda *_: fired.set()

                async def fetch(path, **kwargs):
                    if not path.endswith(fast):
                        await release.wait()
                    return landing if path.endswith("landing") else pbp

                self.c.api.fetch.side_effect = fetch
                task = asyncio.create_task(self.c.async_refresh())
                try:
                    await asyncio.wait_for(fired.wait(), 1)
                    self.assertFalse(task.done())
                finally:
                    release.set()
                    await task
                self.assertEqual(self.fired_ids(), [1021])

    async def test_live_pbp_overrides_stale_landing_state(self):
        self.serve(*live_pair("PRE", "LIVE"))
        await self.c.async_refresh()
        self.assertEqual(self.c.data.state, "LIVE")
        self.assertEqual(self.fired_ids(), [1021])

    async def test_stale_first_response_at_restart_does_not_replay_history(self):
        self.c._goal_tracking_initialized = False
        self.c._seen_goal_event_ids.clear()
        landing, pbp = live_pair()
        landing["summary"] = {}
        landing["homeTeam"]["score"] = landing["awayTeam"]["score"] = 0
        for key in ("homeTeam", "awayTeam"):
            pbp[key] = LANDING[key]

        async def fetch(path, **kwargs):
            if path.endswith("landing"):
                return landing
            await asyncio.sleep(0.01)
            return pbp

        self.c.api.fetch.side_effect = fetch
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [])
        self.assertEqual(len(self.c._seen_goal_event_ids), len(GOALS))

    async def test_missing_winner_stays_fast_after_final_and_pbp_timeout(self):
        landing, pbp = live_pair("FINAL", "FINAL")
        landing["summary"] = {}
        self.serve(landing, None)
        await self.c.async_start()
        await self.c.async_refresh()
        self.assertEqual(self.c._next_update_utc, NOW + timedelta(seconds=2))
        self.clock.return_value += timedelta(seconds=2)
        self.serve(landing, pbp)
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [1021])
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=30))

    async def test_unresolved_final_returns_to_postgame_cadence_after_one_minute(self):
        landing, _ = live_pair("FINAL")
        self.serve(landing, None)
        await self.c.async_refresh()
        self.clock.return_value += timedelta(minutes=1)
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=30))

    async def test_pregame_at_scheduled_start_uses_live_cadence(self):
        self.c._tracked_game_state = "PRE"
        self.c._tracked_game_start = NOW
        self.clock.return_value = NOW - timedelta(seconds=3)
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=3))
        self.clock.return_value = NOW
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=2))

    async def test_failed_manual_schedule_lookup_cannot_accelerate_live_requests(self):
        self.serve(*live_pair(), schedule=None)
        await self.c.async_manual_refresh()
        self.clock.return_value += timedelta(minutes=2)
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=2))

    async def test_partial_pbp_survives_landing_outage_in_either_order(self):
        landing, pbp = live_pair()
        self.c._last_game_landing = landing
        self.serve(None, pbp)
        await self.c.async_refresh()
        self.assertTrue(self.c.last_update_success)
        self.assertEqual(self.fired_ids(), [1021])
        self.assertEqual(self.c.data.attrs["goal_event_id"], 1021)

    async def test_live_poll_deadline_includes_time_spent_fetching(self):
        landing, pbp = live_pair()

        async def fetch(path, **kwargs):
            self.clock.return_value = NOW + timedelta(seconds=1)
            return landing if path.endswith("landing") else pbp

        self.c.api.fetch.side_effect = fetch
        await self.c.async_start()
        await self.c.async_refresh()
        self.assertEqual(self.c._next_update_utc, NOW + timedelta(seconds=2))

    async def test_wrong_owner_uses_summary_even_with_malformed_metadata(self):
        landing, pbp = live_pair()
        pbp["plays"][-1]["details"]["eventOwnerTeamId"] = 999
        period = summary_period(team="MTL")
        period["goals"][0].update(assists=1, playerId=[])
        landing["summary"] = {"scoring": [period]}
        self.c._seen_goal_event_ids.discard(str(GOALS[-2]["eventId"]))
        self.serve(landing, pbp)
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [GOALS[-2]["eventId"], 1021])
        payload = self.fire.call_args.args[1]
        self.assertEqual(payload["goal_team_abbrev"], "MTL")
        self.assertTrue(payload["goal_tracked_team"])
        self.assertEqual(payload["assist1_player_name"], "")
        await self.c.async_refresh()
        self.assertEqual(self.fire.call_count, 2)

    # OVER: the state between LIVE/CRIT and FINAL.

    async def test_over_state_fires_ot_winner_and_keeps_live_cadence(self):
        self.serve(*live_pair("OVER", "OVER"))
        result = await self.c._async_build_sensor_data(NOW)
        self.assertEqual(result.state, "OVER")
        self.assertEqual(self.fired_ids(), [GOALS[-1]["eventId"]])
        self.assertEqual(self.c._get_polling_delta(), timedelta(seconds=2))
        self.assertTrue(result.attrs["goal_feed_available"])

    async def test_pbp_ahead_of_landing_is_accepted(self):
        self.serve(*live_pair("LIVE", "OVER"))
        await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.fired_ids(), [GOALS[-1]["eventId"]])

    async def test_over_game_is_never_replaced_by_the_next_fixture(self):
        self.c._tracked_game_state = "OVER"
        games = [
            {"id": GID, "gameState": "OVER", "startTimeUTC": "2026-05-30T00:00:00Z"},
            {"id": GID + 1, "gameState": "FUT", "startTimeUTC": "2026-06-01T00:00:00Z"},
        ]
        self.assertEqual(self.c._select_game(games, NOW)["id"], GID)
        # A stale cached schedule still showing LIVE also keeps the game.
        games[0]["gameState"] = "LIVE"
        self.assertEqual(self.c._select_game(games, NOW)["id"], GID)

    async def test_over_shootout_point_does_not_block_baseline(self):
        landing, pbp = live_pair("OVER", "OVER", goals=0)
        landing["periodDescriptor"] = {"number": 5, "periodType": "SO"}
        landing["homeTeam"]["score"], landing["awayTeam"]["score"] = 1, 0
        pbp["homeTeam"], pbp["awayTeam"] = landing["homeTeam"], landing["awayTeam"]
        self.c._goal_tracking_initialized = False
        self.serve(landing, pbp)
        result = await self.c._async_build_sensor_data(NOW)
        self.assertTrue(result.attrs["goal_feed_available"])
        self.assertTrue(self.c._goal_tracking_initialized)

    async def test_unknown_state_for_started_game_polls_fast(self):
        self.c._tracked_game_state = "BRAND_NEW_STATE"
        self.assertEqual(self.c._get_polling_delta(), timedelta(seconds=2))
        self.c._tracked_game_start = NOW + timedelta(days=1)
        self.assertEqual(self.c._get_polling_delta(), timedelta(minutes=60))

    # Scoring-feed failures.

    async def test_pbp_failure_during_live_retries_next_cycle(self):
        landing, _ = live_pair()
        self.serve(landing, None)
        result = await self.c._async_build_sensor_data(NOW)
        self.assertFalse(result.attrs["goal_feed_available"])
        self.serve(*live_pair())
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [1021])

    async def test_pbp_behind_scoreboard_is_not_an_error_and_retries_fast(self):
        self.serve(*live_pair("LIVE", "PRE"))
        await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=2))
        self.assertNotIn(PBP_PATH, self.c.api.errors)

    async def test_incomplete_goal_play_is_skipped_then_announced(self):
        landing, pbp = live_pair()
        del pbp["plays"][6]["details"]["eventOwnerTeamId"]
        self.serve(landing, pbp)
        result = await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.fire.call_count, 0)
        self.assertTrue(result.attrs["goal_feed_available"])
        self.serve(*live_pair())
        await self.c._async_build_sensor_data(NOW + timedelta(seconds=2))
        self.assertEqual(self.fired_ids(), [GOALS[-1]["eventId"]])

    async def test_incomplete_play_at_midgame_join_is_baselined(self):
        landing, pbp = live_pair()
        del pbp["plays"][6]["details"]["eventOwnerTeamId"]
        self.c._goal_tracking_initialized = False
        self.c._seen_goal_event_ids = set()
        self.serve(landing, pbp)
        await self.c._async_build_sensor_data(NOW)
        self.serve(*live_pair())
        await self.c._async_build_sensor_data(NOW + timedelta(seconds=2))
        self.assertEqual(self.fire.call_count, 0)

    # Scoreboard failures.

    async def test_landing_failure_uses_pbp_scoreboard_and_fires_goal(self):
        _, pbp = live_pair()
        pbp.update(
            {
                key: copy.deepcopy(LANDING[key])
                for key in ("startTimeUTC", "homeTeam", "awayTeam", "summary")
            }
        )
        self.serve(None, pbp)
        await self.c.async_refresh()
        self.assertTrue(self.c.last_update_success)
        self.assertEqual(self.fired_ids(), [GOALS[-1]["eventId"]])
        self.assertEqual(self.c.data.attrs["home_score"], LANDING["homeTeam"]["score"])

    async def test_live_failures_keep_the_live_cadence(self):
        # Errors and timeouts during live play never widen the gap: the next
        # poll stays due on the configured start-to-start live cadence.
        self.serve(None, None)
        await self.c.async_start()
        delays = []
        for _ in range(6):
            await self.c.async_refresh()
            delays.append(self.c.effective_polling_delta.total_seconds())
        self.assertEqual(delays, [2, 2, 2, 2, 2, 2])
        self.assertEqual(self.c._next_update_utc, NOW + timedelta(seconds=2))

    async def test_slow_live_failure_adds_no_extra_gap(self):
        # A live request that crawls toward its timeout still schedules the
        # next poll immediately on completion — never `finished + backoff`.
        async def fetch(path, **kwargs):
            if path.endswith("landing"):
                self.clock.return_value += timedelta(seconds=3.5)
            return None

        self.c.api.fetch.side_effect = fetch
        await self.c.async_start()
        await self.c.async_refresh()
        self.assertFalse(self.c.last_update_success)
        self.assertEqual(self.c._next_update_utc, NOW + timedelta(seconds=3.5))
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=2))

    async def test_pregame_failures_keep_the_pregame_cadence(self):
        self.c._tracked_game_state = "PRE"
        self.c._tracked_game_start = NOW + timedelta(minutes=10)
        self.c._next_schedule_lookup = NOW + timedelta(minutes=5)
        self.serve(None, None)
        delays = []
        for _ in range(5):
            await self.c.async_refresh()
            delays.append(self.c.effective_polling_delta.total_seconds())
        self.assertEqual(delays, [10] * 5)

    async def test_non_live_failures_still_retry_after_one_minute(self):
        self.c._tracked_game_state = "FUT"
        self.c._tracked_game_start = NOW + timedelta(days=2)
        self.c._consecutive_refresh_failures = 1
        self.assertEqual(self.c.effective_polling_delta, timedelta(minutes=1))

    async def test_short_retry_after_is_honored_without_minute_penalty(self):
        self.c.api.cooldown.until = NOW + timedelta(seconds=3)
        await self.c.async_refresh()
        self.assertFalse(self.c.last_update_success)
        self.assertEqual(self.c.effective_polling_delta, timedelta(seconds=3))

    async def test_transport_failure_raises_unreachable(self):
        self.c._tracked_game_state = "FUT"
        self.c._next_schedule_lookup = NOW + timedelta(hours=1)
        self.c.api.last_failure_unreachable = True
        self.serve(None, None)
        with self.assertRaises(module.UpdateFailedUnreachable):
            await self.c._async_build_sensor_data(NOW)
        self.c.api.last_failure_unreachable = False
        with self.assertRaises(module.UpdateFailed) as caught:
            await self.c._async_build_sensor_data(NOW)
        if module.UpdateFailedUnreachable is not module.UpdateFailed:
            self.assertNotIsInstance(caught.exception, module.UpdateFailedUnreachable)

    async def test_listeners_keep_updating_during_consecutive_failures(self):
        updates = []
        remove = self.c.async_add_listener(lambda: updates.append(1))
        self.serve(None, None)
        for _ in range(3):
            await self.c.async_refresh()
        remove()
        self.assertEqual(len(updates), 3)

    # Live request shape.

    async def test_live_requests_fail_fast_and_skip_schedule_walks(self):
        self.serve(*live_pair())
        await self.c._async_build_sensor_data(NOW)
        calls = self.c.api.fetch.call_args_list
        self.assertEqual(
            sorted(call.args[0] for call in calls), [LANDING_PATH, PBP_PATH]
        )
        for call in calls:
            self.assertEqual(call.kwargs["timeout"], LIVE_API_TIMEOUT_SECONDS)
            self.assertEqual(call.kwargs["retries"], 0)

    async def test_manual_refresh_still_walks_schedule_during_live(self):
        schedule = {
            "games": [
                {
                    "id": GID,
                    "gameState": "LIVE",
                    "startTimeUTC": "2026-05-30T01:00:00Z",
                }
            ]
        }
        self.serve(*live_pair(), schedule=schedule)
        await self.c.async_manual_refresh()
        paths = [call.args[0] for call in self.c.api.fetch.call_args_list]
        self.assertTrue(any("schedule" in path for path in paths))
        self.assertFalse(self.c._force_schedule_refresh)

    async def test_pregame_prefetches_pbp_with_landing(self):
        self.c._tracked_game_state = "PRE"
        self.c._next_schedule_lookup = NOW + timedelta(minutes=5)
        self.c._seen_goal_event_ids = set()
        self.serve(*live_pair())
        await self.c._async_build_sensor_data(NOW)
        paths = [call.args[0] for call in self.c.api.fetch.call_args_list]
        self.assertEqual(sorted(paths), [LANDING_PATH, PBP_PATH])
        # Puck dropped between polls: goals already in the feed are announced.
        self.assertEqual(self.fire.call_count, len(GOALS))

    # Scoring summary as a second goal source.

    async def test_summary_goal_fires_before_pbp_and_only_once(self):
        landing, pbp = live_pair(goals=6)
        landing["summary"] = {"scoring": [summary_period()]}
        self.serve(landing, pbp)
        result = await self.c._async_build_sensor_data(NOW)
        payload = self.fire.call_args.args[1]
        self.assertEqual(payload["event_id"], 1021)
        self.assertEqual(payload["goal_source"], "landing")
        self.assertEqual(payload["scoring_player_name"], "Seth Jarvis")
        self.assertEqual(payload["assist1_player_number"], 20)
        self.assertEqual(payload["goal_team_abbrev"], "CAR")
        self.assertEqual(payload["time_remaining"], "03:41")
        self.assertEqual(payload["goal_type"], "EVEN")
        self.assertEqual(result.attrs["goal_event_id"], 1021)
        self.serve(*live_pair())
        await self.c._async_build_sensor_data(NOW + timedelta(seconds=2))
        self.assertEqual(self.fire.call_count, 1)

    async def test_summary_goal_fires_during_pbp_outage(self):
        landing, _ = live_pair()
        landing["summary"] = {"scoring": [summary_period()]}
        self.serve(landing, None)
        result = await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.fired_ids(), [1021])
        self.assertFalse(result.attrs["goal_feed_available"])

    async def test_duplicate_goal_rows_count_once_during_final_reconciliation(self):
        landing, pbp = live_pair("FINAL", "FINAL")
        pbp["plays"].append(copy.deepcopy(pbp["plays"][-1]))
        landing["summary"] = {"scoring": [summary_period()]}
        self.serve(landing, pbp)
        await self.c.async_refresh()
        self.assertEqual(self.fired_ids(), [1021])
        self.assertTrue(self.c._final_pbp_received)
        self.assertEqual(self.fire.call_args.args[1]["goal_source"], "play-by-play")

    async def test_summary_and_play_publish_the_same_player_fields(self):
        landing, pbp = live_pair()
        period = summary_period()
        goal = period["goals"][0]
        goal["assists"].append(
            {
                "firstName": {"default": "Second"},
                "lastName": {"default": "Assist"},
                "assistsToDate": 3,
                "sweaterNumber": 42,
            }
        )
        landing["summary"] = {"scoring": [period]}
        self.serve(landing, None)
        await self.c.async_refresh()
        summary = self.fire.call_args.args[1]
        self.assertEqual(summary["assist2_player_name"], "Second Assist")
        self.assertEqual(summary["assist2_player_total"], 3)
        self.assertEqual(summary["assist2_player_number"], 42)
        self.c._seen_goal_event_ids.discard("1021")
        self.serve(landing, pbp)
        await self.c.async_refresh()
        play = self.fire.call_args.args[1]
        self.assertEqual(play["goal_source"], "play-by-play")
        self.assertEqual(play.keys(), summary.keys())
        for role in ("scoring", "assist1", "assist2"):
            for field in ("name", "total", "number"):
                key = f"{role}_player_{field}"
                self.assertEqual(play[key], self.c.data.attrs[key])

    async def test_summary_goals_at_midgame_join_are_baselined(self):
        landing, pbp = live_pair(goals=6)
        landing["summary"] = {"scoring": [summary_period()]}
        landing["homeTeam"]["score"] -= 1  # scoreboard matches the six plays
        self.c._goal_tracking_initialized = False
        self.c._seen_goal_event_ids = set()
        self.serve(landing, pbp)
        await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.fire.call_count, 0)
        self.assertIn("1021", self.c._seen_goal_event_ids)

    async def test_summary_shootout_and_incomplete_entries_are_ignored(self):
        landing, pbp = live_pair()
        landing["summary"] = {
            "scoring": [
                summary_period(event_id=5000, number=5, kind="SO"),
                summary_period(event_id=5001, team="XXX"),
                {"goals": [{"eventId": 5002}]},
            ]
        }
        self.c._seen_goal_event_ids.add(str(GOALS[-1]["eventId"]))
        self.serve(landing, pbp)
        await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.fire.call_count, 0)

    async def test_playoff_overtime_summary_goal_time_remaining(self):
        landing, pbp = live_pair()
        landing["gameType"] = 3
        landing["summary"] = {
            "scoring": [
                summary_period(event_id=2000, time="07:30", number=4, kind="OT")
            ]
        }
        self.serve(landing, pbp)
        await self.c._async_build_sensor_data(NOW)
        ot = next(
            call.args[1]
            for call in self.fire.call_args_list
            if call.args[1]["event_id"] == 2000
        )
        self.assertEqual(ot["time_remaining"], "12:30")
        landing["gameType"] = 2
        self.c._seen_goal_event_ids.discard("2000")
        self.fire.reset_mock()
        await self.c._async_build_sensor_data(NOW)
        self.assertEqual(self.fire.call_args.args[1]["time_remaining"], "00:00")

    async def test_live_pbp_is_never_skipped_on_early_timer_wakeup(self):
        landing, pbp = live_pair()
        self.serve(landing, None)
        await self.c.async_refresh()
        self.c.api.fetch.reset_mock()
        self.clock.return_value += timedelta(seconds=1.95)
        self.serve(landing, pbp)
        await self.c._async_build_sensor_data(NOW)
        paths = [call.args[0] for call in self.c.api.fetch.call_args_list]
        self.assertIn(PBP_PATH, paths)
        self.assertEqual(self.fired_ids(), [GOALS[-1]["eventId"]])

    async def test_early_pbp_without_scoreboard_uses_cached_landing_to_fire_goal(self):
        landing, pbp = live_pair()
        self.c._last_game_landing = copy.deepcopy(landing)
        release, fired = asyncio.Event(), asyncio.Event()
        self.fire.side_effect = lambda *_: fired.set()

        async def fetch(path, **kwargs):
            if path.endswith("landing"):
                await release.wait()
                return landing
            return pbp

        self.c.api.fetch.side_effect = fetch
        task = asyncio.create_task(self.c.async_refresh())
        try:
            await asyncio.wait_for(fired.wait(), 1)
            self.assertFalse(task.done())
        finally:
            release.set()
            await task
        self.assertEqual(self.fired_ids(), [GOALS[-1]["eventId"]])
