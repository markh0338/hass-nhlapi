# Changelog

## 1.4.0 — 2026-12-18

Live-polling reliability and cleanup release, tested on Home Assistant 2026.3.0, 2026.12.x and the 2027.1 development build (the final 2027.1 release is not out yet). `nhl_goal` payload keys, the main sensor, entity IDs and the Refresh button are unchanged.

### Fixes

- **Fast polling starts at puck drop.** A game still reported as pregame at its scheduled start now polls at the live interval, so the first goal is not delayed.
- **A late game-ending goal is no longer missed after `FINAL`.** Polling stays at the live interval for up to one minute after `FINAL` while the goal count is still incomplete.
- **A restart mid-game cannot replay old goals.** When Home Assistant restarts during a game, existing goals are recorded from both feeds before any early goal is announced.
- **Goals fire from partial data.** The first usable feed can announce a goal while the other request is still pending, including when the scoreboard request fails and the cached scoreboard is used.
- **A failed schedule lookup can no longer speed up live polling.**
- **Offseason:** a finished game is released when next season's schedule is not yet published, instead of being re-polled every minute.

### Changes

- **Removed 13 diagnostic sensors** that duplicated **Download diagnostics**: Last Good Goal Refresh, Configured/Effective/Observed Scan Interval, Next Schedule Lookup, Next Update, Last Refresh Started/Duration, Refresh Count, Goals Seen Count, Last Attempt, Last Good Game Refresh and Manual Refresh Count. All were disabled by default. If you enabled any, delete the leftover "no longer provided" entities from the entity registry. Goal Feed Available, API Last Error/Error Count/Timeout Count and API Last Success remain.
- Pregame failures keep the 10 second cadence instead of backing off to 30 seconds. Other failures still retry after one minute.
- About 17% less integration code.

### Upgrading from 1.3.1

Update from the Marketplace or HACS and restart Home Assistant. Only the diagnostic sensors above are removed.

## 1.3.1 — 2026-12-05

- **Live polling never backs off.** Refresh failures during `LIVE`, `CRIT`, or `OVER` no longer widen the poll gap (previously the gap grew to 2 s → 4 s → 8 s → 16 s → 30 s). The next poll stays due on the configured start-to-start live cadence through errors, timeouts, and bad data; only an HTTP 429 rate-limit cooldown pauses polling, which resumes exactly at the server's deadline. Pregame failures still retry quickly (10 s, 20 s, then every 30 s) and all other failures still retry after one minute.

### Upgrading from 1.3.0

Nothing to do. Update from the Marketplace or HACS and restart Home Assistant. No entity IDs, unique IDs, or `nhl_goal` event payload keys change; only the failure-retry cadence during live play changes.

## 1.3.0 — 2026-12-03

Goal-latency and reliability release, validated against Home Assistant 2026.12.0. No entity IDs, unique IDs, or existing `nhl_goal` payload keys change.

### Fixes

- **Support the NHL `OVER` game state.** The NHL now reports `OVER` between `LIVE`/`CRIT` and `FINAL`. Previously an unknown state dropped polling to once an hour and turned goal tracking off, so a game-ending goal such as an overtime winner could be announced about an hour late or, after a schedule refresh, never. `OVER` now polls at the live interval, keeps goal tracking on, keeps the game selected, and is accepted from play-by-play while the scoreboard still says `LIVE`. An unrecognized future state for a game that has started now polls at the live interval instead of hourly.
- **No more one-minute goal blackouts after a scoring-feed problem.** A failed, lagging, or rejected play-by-play response during live play is retried on the next poll instead of one minute later. Play-by-play that is briefly behind the scoreboard around puck drop is no longer logged as an API error.
- **A partially published goal play no longer rejects the whole feed.** Goal plays are checked individually. One missing its scoring team or timing yet is skipped and announced once complete; at a midgame join it is baselined like any other existing goal.
- **A scoreboard failure no longer discards a goal.** If the `landing` request fails but play-by-play succeeds, play-by-play (which has the same scoreboard fields) stands in for it and the refresh succeeds.
- **Fast retries during live play.** Refresh failures during pregame and live play back off 2 s → 4 s → 8 s → 16 s → 30 s (from the live interval) instead of waiting a full minute. Other failures still retry after one minute.
- **Honor short rate limits.** After HTTP 429, polling resumes when the `Retry-After` deadline passes rather than waiting at least one minute.
- **Faster live requests.** During live play each request times out after 4 seconds without retries within the cycle (the next poll is seconds away), and the full season schedule is no longer re-fetched mid-game. The Refresh button still forces a schedule lookup.

### Improvements

- Announce goals from the gamecenter scoring summary when it reports a goal before play-by-play, or while play-by-play is unavailable. Both feeds share NHL event IDs, so each goal fires once. Events include a new `goal_source` key (`play-by-play` or `landing`).
- Fetch play-by-play together with the scoreboard during pregame, so the first goal after puck drop needs no extra round-trip.
- Keep diagnostic sensors (error counts, timestamps) updating during consecutive refresh failures.
- Record the NHL CDN cache age and lifetime per response (debug log and **Download diagnostics**), along with whether the last failure was a rate limit or an unreachable service.
- On Home Assistant 2026.12 or newer, log timeouts and connection failures at info level via `UpdateFailedUnreachable`.
- Build device info with the `DeviceInfo` dataclass and mark the team device as a service, matching the manifest's `integration_type`.
- CI now tests Home Assistant 2026.12.0 and runs an informational job against the latest Home Assistant pre-release to catch 2027.1 changes early.

### Upgrading from 1.2.1

Nothing to do. Update from the Marketplace or HACS and restart Home Assistant. The team device now appears as a service in the device registry. Automations that match `nhl_goal` on specific payload values keep working; the only payload change is the added `goal_source` key.

## 1.2.1 — 2026-11-06

A faster, leaner live polling path plus release-hardening. No entity IDs, unique IDs, or `nhl_goal` event payload keys change.

- Announce goals sooner: fetch the play-by-play scoring feed concurrently with the gamecenter payload during live and recently finished games, removing the landing round-trip from the goal-detection path. Goal deduplication and play-by-play backoff behavior are unchanged.
- Drop a redundant re-validation of the already-validated gamecenter response on every refresh.
- Compute the diagnostic "Effective Scan Interval" once per scheduling decision instead of recomputing a moving clock on each read.
- Clarify the options form to show which team is being edited, and document the polling trade-off on the setup form.
- Validate the release against Home Assistant 2026.11.0 (added to the CI matrix) and initialize config entries before the entity registry in the integration test harness to satisfy a 2026.11.0 startup-ordering requirement.
- Add regression tests for concurrent goal-feed fetching, overlapping refreshes not double-firing goals, and effective-interval recording.

### Upgrading from 1.2.0

Nothing to do. Update from the Marketplace or HACS and restart Home Assistant. Entity IDs, unique IDs, the `nhl_goal` event, and its payload keys are unchanged.

## 1.2.0 — 2026-10-19

Marketplace readiness for Home Assistant 2026.11, where HACS ships built in as the **Marketplace**. No functional changes.

- Align the release version everywhere: the 1.1.1 release shipped with a `manifest.json` version and runtime `VERSION` of 1.1.0, so devices and diagnostics reported 1.1.0. All version references now agree, and 1.2.0 validates cleanly against the full test suite.
- Keep the repository Marketplace-compatible: the same `hacs.json` and catalog, `custom_components/nhl_api` structure, matching manifest and release tag versions, and hassfest plus HACS validation in CI, which now also runs nightly.
- Require Home Assistant 2026.11.0 or newer for this release through the Marketplace's minimum-version gate. Users on 2026.3.0–2026.10 are offered 1.1.1 instead; the code itself remains compatible with 2026.3.0 or newer (Python 3.14), and the validation workflow now tests 2026.3.0, 2026.9.1, and 2026.10.2.
- Add an MIT `LICENSE` file and license metadata. The integration is a full rewrite of the original `hass-nhlapi` project by JayBlackedOut, which the README credits.

### Upgrading from 1.1.1

Nothing to do. Update from HACS or the Marketplace and restart Home Assistant. Entity IDs, unique IDs, the `nhl_goal` event, and its payload keys are unchanged. Existing HACS installations migrate to the built-in Marketplace automatically when Home Assistant starts after updating to 2026.11.

## 1.1.0 — 2026-09-06

Season-readiness fixes for Home Assistant 2026.9.1, with the 2026.3.0 minimum retained.

- Stop timers and in-flight refreshes on unload, failed setup, and reload. Respect disabled polling and retry startup failures after one minute.
- Announce early goals for games tracked before puck drop; suppress historical scoring when joining midgame. Process catch-up goals in play order, retain all seen IDs for the game, and exclude shootout attempts.
- Keep finishing games through final play-by-play reconciliation and a configurable postgame window. Select split-squad games deterministically and exclude postponed/cancelled/suspended games.
- Validate NHL responses before changing tracking state. Preserve the scoreboard and last known goal attributes through play-by-play outages, with a separate scoring-feed health indicator.
- Correct goal strength, remaining time, and team records. Add elapsed `time_in_period` to goal events.
- Cache optional next-season lookups and share HTTP 429 cooldowns across team entries, including manual refreshes.
- Package English translations, including valid lowercase selector keys; continue storing/emitting uppercase team abbreviations.
- Add HACS manifest metadata, options for polling/name/postgame duration, downloadable diagnostics, bounded diagnostic updates, regression tests, and validation workflows.

### Upgrading from 1.0.1

Install the updated integration and restart Home Assistant. Keep existing config entries: entry IDs, entity unique IDs, and the `nhl_goal` event name/payload keys are preserved. Existing entries receive a 15-minute postgame default; use **Configure** to change it. Changing options reloads the entry.

Review goal automations: `time_remaining` now correctly means time remaining, and `goal_type` is populated from the NHL scoring summary or an unambiguous manpower fallback. When tracking multiple teams, use both `team_abbrev` and `goal_tracked_team` filters as shown in `automations.md`.

Goal deduplication is in memory. Restarting or reloading midgame suppresses existing goals rather than replaying events from the downtime. Corrections to already seen goals update attributes without re-announcing the goal. Scoring-feed outages retain cached goal attributes; check `goal_feed_available` before treating them as fresh.

Most optional diagnostic entities are disabled by default for new installations; existing registry choices are preserved. Final/official games now refresh every 30 seconds during postgame tracking.

See [patch verification](docs/reviews/2026.9/PATCH_NOTES.md) for the issue mapping, test evidence, and remaining live-release acceptance checks.
