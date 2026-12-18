# 0.0.48 validation against a real Home Assistant

Gustav asked on 2026-12-18 (approval of stage 5, 9f46d6c) for end-to-end
testing against real Home Assistant before release preparation: startup,
reload, board reconnects, entity registration, the Repairs lifecycle and
upgrade combinations. This is the plan and, below it, the results.

## How

`tests_ha/` runs the integration inside Home Assistant itself, with
`pytest-homeassistant-custom-component` 0.13.316, which pins Home Assistant
**2026.2.3**: the same core version the type check and the event-loop check
already use. Nothing in it is a stub of Home Assistant. Each test gets a
running `hass` with its real:

- config entries, setup, unload and reload;
- device, entity and issue registries (Repairs), and `Store` (in memory,
  kept across a simulated restart);
- event bus, state machine, dispatcher, timers and time travel
  (`async_fire_time_changed`), with Home Assistant's thread-safety checks;
- `http` views through an authenticated test client (admin and non-admin
  users), `diagnostics`, `automation` and `blueprint` integrations.

It runs in its own virtualenv and CI job, because its pytest plugin replaces
the event loop and fixtures the stub-based suite in `tests/` relies on.

**What stands in for the outside world:**

- *CellarTracker's API:* the `cellartracker` client is patched to return a
  fixed cellar (two racks, Rack 1 14x13, Rack 2 7x7).
- *The ESPHome integration:* each board is what the ESPHome integration
  creates: a device in the device registry with its MAC connection, an
  `esphome` config entry with its `device_name`, the `Display state` text
  sensor in the entity registry under ESPHome's own unique id (v3,
  `<mac>/0/text_sensor/Display state`), and the board's actions registered
  as `esphome.<node>_<action>` services. Behind the actions is the
  reference board model (`board_protocol.BoardModel`, which the C++
  firmware is tested against): a call changes the board and it publishes
  its new `Display state`, as the firmware does. A board can be made slow,
  silent, missing an action, unavailable, rebooted or renamed.
- *Older boards:* a device and a light entity with no `Display state`, and
  their legacy actions (`light_rack`, `set_manual_control`, ...).

**Not covered here:** physical boards and the real ESPHome API transport
(aioesphomeapi over TCP), HACS's update path, and the Device Builder. Those
stay for the bench test after release preparation is approved.

## Plan

| # | Area | Scenario | Pass when |
|---|------|----------|-----------|
| 1 | Startup | CellarTracker set up with three 0.0.48 boards present | Boards probed and opened through their `esphome.*` actions; Rack 1 and Rack 2 driven by `boards`; delivery sensors added once each; estimate within budget |
| 2 | Startup | ESPHome connects after CellarTracker (boards' entities registered later) | Boards picked up without a reload; no duplicate entities; nothing sent before a fresh report |
| 3 | Startup | Restart: stop Home Assistant, start again on the same storage | Board directory read back; boards owned again by a new session; no Repairs for the restart |
| 4 | Reload | Reload the config entry three times | One link, one tick timer, one set of listeners and entities; no orphaned issues; no calls from the old link after unload |
| 5 | Entities | Registry state | Each board's Delivery sensor on its ESPHome device (same `device_id`), unique id from its key, diagnostic category, translated name; one per older rack on the CellarTracker device |
| 6 | Entities | ESPHome device renamed (name and name_by_user) | Same delivery entity and entity id; chips keep their label |
| 7 | Reconnect | A board goes unavailable, then back | Delivery offline, reservation kept; nothing sent while away; back on the same boot: same session, the change made meanwhile delivered, confirmed *(corrected, see Results)* |
| 8 | Reconnect | A board reboots (new boot in its report) | New session opened; the picture repainted; confirmed |
| 9 | Reconnect | A board reboots and does not answer its probes | `board_unconfirmed` raised 60 s after the reboot report; cleared once it answers |
| 10 | Repairs | A lost command (board takes calls, report never comes) | `board_unconfirmed` 60 s after the call, delivery `pending` / `awaiting_report` *(corrected)*; cleared on confirmation |
| 11 | Repairs | A missing ESPHome action, then restored | Raised 60 s after the first failure; cleared once confirmed |
| 12 | Repairs | Rack 2 waits for power for 10 minutes | Nothing raised |
| 13 | Repairs | An outside action (legacy `light_rack` on a 0.0.48 board) | `board_outside_actions` raised, cleared after 10 quiet minutes |
| 14 | Repairs | Unload with issues raised | Every issue of the integration removed |
| 15 | Upgrade | All boards on older firmware (0.0.47) | Both racks driven by `events`; `cellartracker_rack_send` fired; the real paint blueprint automation calls the legacy actions and confirms with `cellartracker_rack_sent` |
| 16 | Upgrade | Mixed rack 1: 1A on 0.0.48, 1B older | Rack 1 driven by 1A only; rows H-N uncovered, reserved at full white; estimate incomplete names Rack 1 |
| 17 | Upgrade | 0.0.48 boards with the old (0.0.47) paint blueprint still imported | `paint_blueprint_outdated` raised; what the old automation still sends is raised as `board_outside_actions` (spec 8.6: it cannot be stopped) *(corrected)*; re-imported: the issue clears on automation reload |
| 18 | Upgrade | Boards upgraded one at a time (older, then 0.0.48) | Each rack moves from `events` to `boards` when its boards report; no duplicate sends |
| 19 | Upgrade | 0.0.47 storage (no board directory yet) | Set up without errors; directory created |
| 20 | Idle | Healthy boards idle one hour (time travel) | No state writes on delivery or rack sensors |
| 21 | Dashboard | `GET /api/cellartracker/lighting` 20 times as a non-admin user | 200 with boards, uncovered rows and power; zero ESPHome calls |
| 22 | Diagnostics | Download through the real diagnostics integration | `boards` section present; no Location, MAC, device id or entity id anywhere |

## Results

**All pass.** 25 tests in `tests_ha/` (the 22 scenarios, plus two added
while building them: a reload while a board holds a call, and older racks
with no paint automation), on commit 4683b4f, in 46 s locally and in the
new CI job `Real Home Assistant (end to end)` (CI run #384, all 12 jobs green). Run them with:

    pip install -r requirements_ha_test.txt
    python -m pytest -c tests_ha/pytest.ini tests_ha

No product code changed for this stage: nothing the integration does in
Home Assistant disagreed with the stub-based suite or the spec.

| # | Result | What was seen |
|---|--------|---------------|
| 1 | pass | Each board: `probe_v2`, `open_v2`, then its picture; both racks `boards`; three Delivery sensors `confirmed`; 1.47 A of 14 A; no issues |
| 2 | pass | Devices first, entities, actions and states later: nothing called before a fresh report; owned without a reload; three sensors |
| 3 | pass | Second Home Assistant instance on the same storage (registries empty, boards re-registered under new device ids): directory read back by MAC, a new session on the same boot for every board, no issues |
| 4 | pass | Three reloads: same listeners on the bus, three sensors, old link closed and its dispatcher closed, nothing new sent once steady. With a call held by the board during the reload: the old queue dropped, its late answer changed nothing, the new link probed, opened and delivered the newest brightness |
| 5 | pass | Delivery sensor on the board's own ESPHome device, unique id `<entry>_delivery_<key>`, diagnostic, translation key `board_delivery`; older racks: one per rack on the CellarTracker device |
| 6 | pass | Device renamed and renamed by user: same entity and entity id, chips keep 1A/1B, chip names follow |
| 7 | pass | Offline, reservation not lowered, nothing sent while away; back: the brightness set meanwhile delivered as one `levels_v2`, same session, confirmed |
| 8 | pass | New boot: probed, opened, picture repainted, confirmed |
| 9 | pass | Reboot with probes unanswered: `board_unconfirmed` at 60 s (not at 59), cleared once it answers |
| 10 | pass | Silent board: retried, `board_unconfirmed` at 61 s not 59, delivery `pending` / `awaiting_report`; report back: confirmed, cleared, level 40 |
| 11 | pass | `levels_v2` missing: `dispatch_failed` / `no_action`, raised at 60 s; action back: confirmed, cleared |
| 12 | pass | 1B never reports (held at the largest board's maximum), budget 3 A, full cellar: 1A and Rack 2 `power_budget` for 10 minutes, no `failing_since`, no `board_unconfirmed` or `rack_sends_unconfirmed` (only the directory's `board_unplaced` and `rack_rows_missing` for the silent 1B, as designed) |
| 13 | pass | `esphome.winerack2led_light_rack` called by hand: `board_outside_actions`, picture restored, cleared after 10 quiet minutes |
| 14 | pass | Unload with `board_unconfirmed` and `board_outside_actions` raised: every CellarTracker issue gone, none back while unloaded |
| 15 | pass | All 0.0.47 boards with the current paint blueprint as automations: both racks `events`, `replace_rack_levels` to every board, each rack's newest send confirmed by `cellartracker_rack_sent`, brightness change made by the blueprint, no issues. With no automation: `rack_sends_unconfirmed` at 60 s, cleared once the automations exist |
| 16 | pass | 1A 0.0.48, 1B 0.0.47: Rack 1 `boards`, H-N uncovered at 31.598 A, estimate over budget and naming Rack 1, nothing sent to 1B by either path |
| 17 | pass | 0.0.47 blueprint in use: `paint_blueprint_outdated`; it still sent `set_levels` to the 0.0.48 boards, raised as `board_outside_actions`; re-imported, cleared on `automation.reload` |
| 18 | pass | Rack 2, then 1A, then 1B flashed: each rack `events` -> `boards` as its boards report; brightness then goes once, as `levels_v2`, with no blueprint duplicate; at the end no uncovered rows, nothing uncertain |
| 19 | pass | Only 0.0.47's lighting store present: set up cleanly, both board directory copies written |
| 20 | pass | One idle hour in one-second steps: no state written on Delivery, grid, lighting or current sensors; nothing sent; no issues |
| 21 | pass | 20 requests as a read-only user: 200, chips 1A/1B and Rack 2 `confirmed`, power complete at 14 A, no MAC or key, zero ESPHome calls |
| 22 | pass | Diagnostics through Home Assistant's own endpoint: boards section present with `rack_N`/`board_N` aliases; no MAC in any form, device id, entity id or node name anywhere in the download; no rack name in the boards section |

**Plan rows corrected after the first run.** Three expectations in the plan
were mine and wrong against the approved spec; the tests now check the spec:

- 7: a board back on the *same boot* keeps its session and is not probed
  again (freshness challenges are for a new boot, docs 5.1); the
  meaningful check is that what was asked while it was away arrives.
- 10: a lost command shows delivery `pending` with `awaiting_report`;
  `unconfirmed` is for a legacy action since the last report (spec 7).
- 17: an older blueprint cannot be stopped from Home Assistant (spec 8.6),
  so it does send; it is raised, not silent.

**What the harness had to adjust, and why.** Two seams, both in the test
setup, none in the integration:

- *Controller clock.* The board link's clock defaults to
  `time.monotonic`; the tests give it Home Assistant's frozen clock
  (`dt_util.utcnow`), so time travel moves the controller and Home
  Assistant's timers together.
- *In-memory storage.* The plugin's mock `Store` load leaves what it read in
  the Store's pending-write slot, so a second load through the same
  instance returns the first read. The board directory reads its writes
  back through separate instances, which then never verified ("did not
  take; will retry"). The fixture makes the mock read like the file store.
- Older boards' legacy actions record their calls; 0.0.48 boards' legacy
  actions go to the board model (counted as outside actions).

**Harness noise, not a finding:** the hour-long time travel (scenario 20)
sometimes ends with Home Assistant warning that an executor future was
still running after the final-writes stage of its own shutdown. It happens
during the test's teardown, after the integration's last action, and
varies with the length of the jump: Home Assistant's shutdown stage
timeouts read the shifted clock.

**Still not covered:** physical boards, the real ESPHome API transport,
HACS's update path and the Device Builder. Those need the bench test after
release preparation is approved.

## Follow-up: review of 18d26a5 and compatibility

Gustav approved this stage on 2026-12-18 with four non-blocking test
improvements and a compatibility question. All four are done; two of them,
and the compatibility runs, found something.

| Finding | Done |
|---|---|
| P3-1 populated 0.0.47 lighting store | Rack 1 65 % / 80 % Colours, Rack 2 25 % / 40 % Ambient: every level ever sent carries them (none at defaults), the first pictures are in each rack's style, the number entities and the dashboard API show them, and all of it survives a reload |
| P3-2 tick counts | After three reloads, 10 s: the active link 10 ticks, the three it replaced 0, no ESPHome calls |
| P3-3 idle writes measured directly | `Entity.async_write_ha_state` counted for every CellarTracker entity: zero in the idle hour. **Found:** a CellarTracker poll with an unchanged inventory wrote *LED racks estimated current* again (a coordinator entity). Fixed (f8c40da): it writes only when what it shows changes. The inventory sensors still write on a poll, as every coordinator entity does; the poll is every 6 h by default |
| P3-4 `board_missing` exclusion | Removed. It was a precaution, not a failure: the upgrade passes without it, and now also checks for `board_missing` and `board_unplaced` after each flash and that the directory ends with the three original identities, all reporting |

**Minimum Home Assistant version.** `hacs.json` and the blueprints declare
2024.11.0. The whole real-HA suite (26 tests) now runs in CI on three
releases: **2024.11.2** (Python 3.12, the nearest release the test plugin was
built for), **2026.2.3** and **2026.10.4** (Python 3.14, the newest the plugin
supports). All pass on all three. Recommendation: keep 2024.11.0; nothing in
0.0.48 needs newer, and the minimum is now tested rather than assumed.

**Found on 2026.10.4:** from 2026 a device belongs to one config entry, so a
`device_info` naming the board's MAC no longer finds the ESPHome device. The
platform created a CellarTracker device per board instead
(`sensor.cellartracker_delivery`, `_2`, `_3`). Fixed (49ece0d): where Home
Assistant supports it (2026.2 has it), the sensor is attached through
`entity.device_entry`, which Home Assistant now documents for this; 2024.11
keeps the MAC connection, which still finds the device there.

Harness-only changes for the older and newer plugin: the diagnostics download
is fetched from the endpoint directly; the older plugin lacks mashumaro's
`HAFakeDatetime` alias; packages released after 2024.11 that break it are
pinned (`requirements_ha_test_min.txt`); the restart test's second instance may
leave the entity registry's daily cleanup timer (reported, not failed); the
reboot test accepts the recheck probe of the old boot that 2026.10's report
order produces (protocol 5.1, rule 5).

With the version at 0.0.48, older boards in the upgrade scenarios now raise
`firmware_outdated` (re-flash), as intended; scenario 15 expects exactly those.

## Final RC review follow-up (2026-12-18)

- **Rollback (test 21, `tests_ha/test_rollback.py`).** The integration from git
  tag 0.0.47 runs against 0.0.48 boards (reference model, same boot) and the
  0.0.48 paint blueprint, then 0.0.48 again. Each phase is a restart on the
  shared storage, with the paint automations armed during `async_start` so
  their *started* trigger fires as after a real restart. On 0.0.47: overview,
  brightness, locate, Manual on and off, lights off and a board's recovery after
  a power cut all go through the blueprint's 0.0.47 branch, with no firmware or
  other Repairs, and the board directory store untouched. Back on 0.0.48: the
  same boots with new sessions (Rack 2 the boot it came back with), all three
  Delivery sensors `confirmed`, the blueprint sending nothing, no issues. CI
  fetches the tag (`git fetch ... refs/tags/0.0.47`). Passes on 2024.11.2,
  2026.2.3 and 2026.10.4.
- Harness note: while a blueprint run waits in a `delay`,
  `async_block_till_done` waits for it and frozen time never ends it, so that
  phase moves time with fire-time-changed and `asyncio.sleep(0)` only.
