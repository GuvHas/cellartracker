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
  branch), board YAML from its `examples/esphome/`, paint blueprint from its
  `blueprints/automation/cellar_tracker/wine_rack_paint.yaml`.
- A clamp meter or an inline meter on the 12 V feed, for steps 4 and 5.
- Note your Home Assistant version (Settings > About). From 2026 Home Assistant
  attaches the Delivery sensors differently; both ways are tested in CI, so
  the version is only for the record.
- Open Settings > System > Repairs, the CellarTracker device, the three board
  devices and the dashboard on a second screen.

Where the table says *Delivery*, it means each board's **Delivery** sensor
(on its ESPHome device) and its `pending_reason` attribute.

## Steps

| # | Do | Expect | Result |
|---|---|---|---|
| 1 | Flash 1A, then 1B, then Rack 2 with the candidate YAML, while the integration is still 0.0.47 | Each board comes back and the rack keeps working as before. In each board's log: its `rack_location`, rows (1A `0` + 7, 1B `7` + 7, Rack 2 `0` + 7), strand limit (1300 / 1300 / 750 mA) and feed (din column 1 / 1 / 7). The `Display state` sensor exists on each board | |
| 2 | Install the candidate integration, restart Home Assistant, re-import the paint blueprint | Within a minute: three Delivery sensors `confirmed`; both grid sensors `driver: boards`; Repairs empty; dashboard chips *1A ✓*, *1B ✓*, *Rack 2 ✓* | |
| 3 | Locate a bottle in A1, then H1, then Rack 2 A2 (dashboard) | The physical bins light: A1 on 1A, H1 on 1B, A2 on rack 2 (rack 2 is fed from the bin-7 end, so this checks the feed direction). Locator colour as set, breathing; the other boards dark | |
| 4 | Set both racks to Full (100 %) with the cellar overview showing | The dashboard power line stays at or under 14.0 A (*Estimated current*); the meter reads close to the estimate and under 14 A. Write down both figures | |
| 5 | With the meter on, set Ambient on rack 2, then Full again | Meter and estimate move together; no step above 14 A on the meter during the change | |
| 6 | Unplug 1B's network (or power it from a separate supply and switch that off) | 1B's Delivery `offline`; its reservation kept (`reserved_a` does not drop); a brightness change reaches 1A and Rack 2 only; the dashboard says *Reserved current* if the total is held back | |
| 7 | Reconnect 1B (same boot: network back, power never lost) | 1B `confirmed` again, the change made while it was away now shown, **same** session number in its Delivery attributes (no new session) | |
| 8 | Reboot 1B (its Restart button) | A new `boot` in its Delivery attributes, a new session, the overview painted back on rows H-N, `confirmed` | |
| 9 | Locate a bottle with a 20 s hold and wait | After 20 s the overview comes back at the rack's brightness; the other rack's brightness, if it was held back, returns | |
| 10 | Turn rack 1's Manual control on during a brightness change, set a row colour by hand, then turn it off | While on: nothing repaints rack 1, the estimate says incomplete / *Reserved current* with *Manual*. Off: the overview repaints at the rack's brightness; both 1A and 1B `confirmed` | |
| 11 | Start a large brightness increase and press *Lights off* at once | Every reachable board goes dark immediately; nothing comes back on by itself | |
| 12 | Reload the integration (Settings > Devices & Services > CellarTracker > ⋮ > Reload) | No duplicate Delivery sensors or other entities; boards `confirmed` again within a minute; no flicker beyond one repaint; no Repairs | |
| 13 | Leave it running overnight | In the morning: all three `confirmed`; Repairs empty; the History of the Delivery and *LED racks estimated current* sensors shows no changes during the night apart from the idle timer and the nightly sync | |
| 14 | Optional rollback check: HACS back to 0.0.47 (or copy 0.0.47's integration), restart, keep the boards on 0.0.48 | The racks paint and locate as in 0.0.47 through the paint automation; no firmware Repairs. Then return to the candidate | |

## What to send back

The table with results, the two meter readings from steps 4 and 5, your Home
Assistant version, and the diagnostics download (Settings > Devices & Services >
CellarTracker > ⋮ > Download diagnostics) taken after step 13. The download
carries no MAC addresses, device ids or rack names.
