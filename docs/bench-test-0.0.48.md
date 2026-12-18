# 0.0.48 bench test (physical boards)

What `tests_ha/` cannot show: the real boards, the real ESPHome connection and
the real current. Run it on the release candidate before 0.0.48 is published
(Gustav's review of the validation, 2026-12-18). Write the result of each
step in the last column and send the table back; a step that fails stops the
release.

## Before you start

- Release candidate: the `claude/confirmed-board-state` branch at the commit
  named in the release PR. Integration: copy `custom_components/cellar_tracker`
  from that commit into `<config>/custom_components/` (or point HACS at the
  branch), board YAML from its `examples/esphome/`.
- **Paint blueprint: import it from the pinned candidate URL**, not from the
  README's link. Until the PR is merged, the README's link (and *Re-import*,
  which follows the blueprint's `source_url` on `main`) fetches the released
  0.0.47 copy. Use Settings > Automations & Scenes > Blueprints > Import
  blueprint with
  `https://github.com/GuvHas/cellartracker/blob/e85f62a35e248257c2e3fd47a26e92336dbe0612/blueprints/automation/cellar_tracker/wine_rack_paint.yaml`
  (the paint blueprint is unchanged since that commit), and allow it to
  overwrite the existing copy.
- A clamp meter or an inline meter on the 12 V feed, for steps 4, 5 and 15.
  Write down steady readings and peaks separately: the integration's figure
  is a calculated reservation, not a measurement, and which peaks the meter
  can catch depends on how fast it samples (note its model or sample rate).
- Note your Home Assistant version (Settings > About). From 2026 Home Assistant
  attaches the Delivery sensors differently; both ways are tested in CI, so
  the version is only for the record.
- Open Settings > System > Repairs, the CellarTracker device, the three board
  devices and the dashboard on a second screen.
- Wi-Fi-only disconnects (steps 6, 7 and 15): block the board in your access
  point or router (UniFi: the client's *Block*), so it stays powered and keeps
  its boot. Switching its power off is a reboot, which is step 8.

## Steps

| # | Do | Expect | Result |
|---|---|---|---|
| 1 | Flash 1A, then 1B, then Rack 2 with the candidate YAML, while the integration is still 0.0.47 | Each board comes back and the rack keeps working as before. In each board's log: its `rack_location`, rows (1A `0` + 7, 1B `7` + 7, Rack 2 `0` + 7), strand limit (1300 / 1300 / 750 mA) and feed (din column 1 / 1 / 7). The `Display state` sensor exists on each board | |
| 2 | Turn off both paint automations; import the candidate paint blueprint from the pinned URL above; install the candidate integration and restart Home Assistant; turn both paint automations back on | Within a minute: three Delivery sensors `confirmed`; both grid sensors `driver: boards`; Repairs empty (in particular no *Re-import the CellarTracker paint blueprint* and no *Something other than CellarTracker painted ...*); dashboard chips *1A ✓*, *1B ✓*, *Rack 2 ✓* | |
| 3 | Locate a bottle in A1, then H1, then Rack 2 A2 (dashboard) | The physical bins light: A1 on 1A, H1 on 1B, A2 on rack 2 (rack 2 is fed from the bin-7 end, so this checks the feed direction). Locator colour as set, breathing. The rest of the **selected** rack goes dark (for A1 and H1 both halves of rack 1); the other rack may keep its own overview or locator | |
| 4 | Set both racks to Full (100 %) with the cellar overview showing | The dashboard power line stays at or under 14.0 A (*Estimated current*). Write down the dashboard figure, the meter's steady reading, and its peak if it shows one. Steady reading under 14 A and close to the estimate | |
| 5 | With the meter on, set Ambient on rack 2, then Full again | The steady reading follows the estimate after each change. Write down the steady readings and the highest peak the meter caught during the changes | |
| 6 | Disconnect 1B from Wi-Fi, keeping it powered (see *Before you start*) | 1B's Delivery `offline`; its reservation kept (`reserved_a` does not drop); a brightness change reaches 1A and Rack 2 only; the dashboard says *Reserved current* if the total is held back | |
| 7 | Reconnect 1B to Wi-Fi (its power was never lost) | 1B `confirmed` again and showing the change made while it was away. In its Delivery attributes the **same `boot` and the same session** as before step 6 (a reconnect on the same boot keeps its session; only a reboot or a restart of Home Assistant opens a new one) | |
| 8 | Reboot 1B (its Restart button) | A new `boot` in its Delivery attributes, a new session, the overview painted back on rows H-N, `confirmed` | |
| 9 | Turn off the idle timeout first (CellarTracker > Configure: *Turn the racks off after (seconds)* = 0). Then locate a bottle with a 20 s hold and wait | After 20 s the overview comes back at the rack's brightness; the other rack's brightness, if it was held back, returns. (With an idle timeout set, the integration deliberately ignores a locator's own hold: the bin stays lit until the racks go dark.) Set the idle timeout back afterwards | |
| 10 | Turn rack 1's Manual control on during a brightness change, set a row colour by hand, then turn it off | While on: nothing repaints rack 1, the estimate says incomplete / *Reserved current* with *Manual*. Off: the overview repaints at the rack's brightness; both 1A and 1B `confirmed` | |
| 11 | Start a large brightness increase and press *Lights off* at once | Every reachable board goes dark immediately; nothing comes back on by itself | |
| 12 | Reload the integration (Settings > Devices & Services > CellarTracker > ⋮ > Reload) | No duplicate Delivery sensors or other entities; boards `confirmed` again within a minute; no flicker beyond one repaint; no Repairs | |
| 13 | Leave it running overnight | In the morning: all three `confirmed`; Repairs empty; the History of the Delivery and *LED racks estimated current* sensors shows no changes during the night apart from the idle timer and the nightly sync | |
| 14 | **Rollback (required).** HACS back to 0.0.47 (or copy 0.0.47's integration), restart, keep the boards and the candidate blueprint, paint automations on. Try the overview, a brightness change, a locate, Manual on and off, *Lights off*. Then install the candidate again and restart | On 0.0.47: the racks paint, dim and locate as in 0.0.47 through the paint automations; no firmware Repairs. Back on the candidate: each board a new session on the same boot, all three `confirmed`, both grid sensors `driver: boards`, Repairs empty. (The same sequence runs in CI as `tests_ha/test_rollback.py`) | |
| 15 | **Split rack 1 under power pressure.** Set both racks to Full. Disconnect 1B from Wi-Fi, keeping it powered. Lower rack 1's brightness. Ask for full brightness on rack 2. Watch the power line, 1B's Delivery and the meter. Then reconnect 1B | While 1B is away: 1A dims; 1B stays `offline` with its reservation unchanged, still at the brighter level; rack 2 does **not** get its full brightness (it waits, *Waiting for power*, or gets only what fits beside 1B's old reservation); the meter shows no step above 14 A. After 1B reconnects: 1B dims and confirms, and only then rack 2 rises to what now fits. Write down the meter's steady readings before, during and after | |

## What to send back

The table with results, the meter readings from steps 4, 5 and 15 (steady and peak, with the meter's model), your Home
Assistant version, and the diagnostics download (Settings > Devices & Services >
CellarTracker > ⋮ > Download diagnostics) taken after step 13. The download
carries no MAC addresses, device ids or rack names.
