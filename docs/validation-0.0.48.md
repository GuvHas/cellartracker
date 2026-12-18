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
| 7 | Reconnect | A board goes unavailable, then back | Delivery offline, reservation kept; back: probed, reopened, confirmed |
| 8 | Reconnect | A board reboots (new boot in its report) | New session opened; the picture repainted; confirmed |
| 9 | Reconnect | A board reboots and does not answer its probes | `board_unconfirmed` raised 60 s after the reboot report; cleared once it answers |
| 10 | Repairs | A lost command (board takes calls, report never comes) | `board_unconfirmed` 60 s after the call; cleared on confirmation |
| 11 | Repairs | A missing ESPHome action, then restored | Raised 60 s after the first failure; cleared once confirmed |
| 12 | Repairs | Rack 2 waits for power for 10 minutes | Nothing raised |
| 13 | Repairs | An outside action (legacy `light_rack` on a 0.0.48 board) | `board_outside_actions` raised, cleared after 10 quiet minutes |
| 14 | Repairs | Unload with issues raised | Every issue of the integration removed |
| 15 | Upgrade | All boards on older firmware (0.0.47) | Both racks driven by `events`; `cellartracker_rack_send` fired; the real paint blueprint automation calls the legacy actions and confirms with `cellartracker_rack_sent` |
| 16 | Upgrade | Mixed rack 1: 1A on 0.0.48, 1B older | Rack 1 driven by 1A only; rows H-N uncovered, reserved at full white; estimate incomplete names Rack 1 |
| 17 | Upgrade | 0.0.48 boards with the old (0.0.47) paint blueprint still imported | `paint_blueprint_outdated` raised; the old automation sends nothing to the 0.0.48 boards |
| 18 | Upgrade | Boards upgraded one at a time (older, then 0.0.48) | Each rack moves from `events` to `boards` when its boards report; no duplicate sends |
| 19 | Upgrade | 0.0.47 storage (no board directory yet) | Set up without errors; directory created |
| 20 | Idle | Healthy boards idle one hour (time travel) | No state writes on delivery or rack sensors |
| 21 | Dashboard | `GET /api/cellartracker/lighting` 20 times as a non-admin user | 200 with boards, uncovered rows and power; zero ESPHome calls |
| 22 | Diagnostics | Download through the real diagnostics integration | `boards` section present; no Location, MAC, device id or entity id anywhere |

## Results

To follow, with the commit and CI run they were taken on.
