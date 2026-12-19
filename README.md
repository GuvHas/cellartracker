[![CI](https://github.com/GuvHas/cellartracker/actions/workflows/ci.yml/badge.svg)](https://github.com/GuvHas/cellartracker/actions/workflows/ci.yml)
[![hacs](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)

# CellarTracker for Home Assistant

Brings your [CellarTracker](https://cellartracker.com) wine cellar into Home Assistant: summary
sensors for bottle count, cellar value and drinking windows, plus a dashboard that filters every
bottle down to the ones you can drink tonight.

> **Disclaimer**
> This is a personal project. It is not affiliated with, connected to, or endorsed by
> CellarTracker! LLC. "CellarTracker!" is a trademark of CellarTracker! LLC.

---

## Contents

- [Overview](#overview)
- [What gets created](#what-gets-created)
- [Bottle-level data](#bottle-level-data)
- [Installation via HACS](#installation-via-hacs)
- [Manual installation](#manual-installation)
- [Configuration](#configuration)
- [The dashboard](#the-dashboard)
- [Resilience](#resilience)
- [Actions and events](#actions-and-events)
- [Lovelace and automation examples](#lovelace-and-automation-examples)
- [Lighting the rack](#lighting-the-rack)
- [Troubleshooting and FAQ](#troubleshooting-and-faq)
- [Development](#development)
- [License](#license)

---

## Overview

The integration is a standard modern custom component: UI config flow, a
`DataUpdateCoordinator` for polling, and entities grouped under a device per account.

**How it fetches data.** One request per refresh to CellarTracker's `xlquery.asp` export
endpoint for the **`Inventory` table in tab-separated format**, returning every bottle you own
with 66 columns each. The request uses Home Assistant's shared `aiohttp` session under a
60-second `asyncio.timeout`, so a hung server is cancelled cleanly rather than parking a
worker thread. Parsing runs in an executor, so the event loop is never blocked. The
[`cellartracker`](https://pypi.org/project/cellartracker/) library supplies the endpoint URL
and error semantics; its own `requests`-based transport sets no timeout and is not used.

**Features**

- Two summary sensors — total bottle count and total cellar value — with proper device classes,
  units and state classes, so both feed Home Assistant's long-term statistics.
- Two drink-window sensors — how many bottles are ready to drink, and how many are past their
  window — derived at poll time, so they cost nothing and add no entity per bottle.
- A selectable currency, so the value sensor is denominated correctly.
- A diagnostic sensor reporting when the cellar last synchronised.
- A REST endpoint exposing full per-bottle detail, and a self-contained dashboard page that
  filters it by drinking window, searches it across five fields and shows each bottle's position
  in its window. The page ships with the integration and is served from it, so there is nothing
  to copy into `<config>/www`.
- Reauthentication: if your password changes, Home Assistant prompts you to re-enter it rather
  than silently failing.
- One account per installation, enforced by the config flow, so there is no ambiguity
  about which cellar an entity or endpoint refers to.
- Upstream error pages are rejected rather than being recorded as a genuine zero, so an outage
  cannot punch a hole in your cellar-value history.
- **Survives an outage across a restart.** The last inventory that parsed is kept on disk and
  shown if Home Assistant restarts while CellarTracker is unreachable, instead of every sensor
  reading unavailable. See [Resilience](#resilience).
- **Backs off politely.** HTTP 429 and 5xx slow the poll down exponentially, with jitter, and the
  configured schedule returns by itself once CellarTracker answers.
- **Actions** — `cellar_tracker.refresh`, `cellar_tracker.get_wine_by_bin` and three that drive
  the LED racks — and an **event**, `cellartracker_inventory_changed`. See
  [Actions and events](#actions-and-events).
- Diagnostics you can attach to a bug report: credentials, account name and rack names are kept
  out of it.
- **Optional LED racks.** Describe your physical wine racks in the options and each one gets a
  grid sensor an ESPHome LED node can paint, so every bin lights in its drinking-window colour.
  Two Home Assistant blueprints drive the LEDs, and the ESPHome configurations, the hardware build and a printable
  controller enclosure are in [`examples/`](examples/). See [Lighting the rack](#lighting-the-rack).
- **Knows what each rack board shows.** Boards on 0.0.48 firmware report their picture and
  brightness; the integration sends to them directly, counts a change as delivered only once the
  board confirms it, keeps the power budget reserved for anything unconfirmed, and says so in a
  Delivery sensor per board, dashboard chips and Repairs. See
  [Confirmed board state](#confirmed-board-state).
- **Tells you when a rack controller needs re-flashing.** A board running an older release's
  configuration gets a Repairs notice, and its firmware only accepts encrypted, authenticated
  updates. See [Updating the rack controllers](#updating-the-rack-controllers).

---

## What gets created

Adding the integration creates **one device per account** with **five entities**, plus seven more
for each rack you list under [LED racks](#lighting-the-rack) and one for all of them together. It does not
create an entity per bottle — see [Bottle-level data](#bottle-level-data) for why, and for how to
reach that data.

| Entity | Example | Unit | Device class | State class |
|---|---|---|---|---|
| Total bottles | `142` | `bottles` | — | `measurement` |
| Total value | `9812.50` | your chosen currency | `monetary` | `total` |
| Ready to drink | `37` | `bottles` | — | `measurement` |
| Past drinking window | `4` | `bottles` | — | `measurement` |
| Last synchronised | `2026-08-28 09:30:00` | — | `timestamp` | diagnostic |
| *&lt;rack&gt;* grid | `..RRA.N…` | — | — | — |
| *&lt;rack&gt;* bottles off the rack | `0` | `bottles` | — | `measurement` |
| *&lt;rack&gt;* lighting | `locate` | — | `enum` | — |
| *&lt;rack&gt;* manual control (switch) | `off` | — | — | — |
| *&lt;rack&gt;* boards installed (switch) | `on` | — | — | configuration |
| *&lt;rack&gt;* brightness (number) | `50` | `%` | — | — |
| *&lt;rack&gt;* locator brightness (number) | `100` | `%` | — | — |
| *&lt;rack&gt;* lighting preset (select) | `normal` | — | — | — |
| LED racks estimated current | `6.4` | `A` | — | diagnostic |
| *&lt;board&gt;* Delivery (on each 0.0.48 board's ESPHome device) | `confirmed` | — | `enum` | diagnostic |
| *&lt;rack&gt;* delivery (a rack of older boards) | `unconfirmed` | — | `enum` | diagnostic |

The rack entities exist only for racks configured under **LED racks**, so a cellar without
LEDs gets exactly the first five. Brightness, locator brightness and the preset are described in
[Brightness and presets](#brightness-and-presets). The grid sensor also carries the rack's `location`, `rows` and
`columns` as attributes; *bottles off the rack* carries a `bottles` attribute listing them (wine,
vintage and bin, at most 25, with `not_listed` counting the rest), kept out of the recorder.
*Lighting* says what the rack's LEDs were last asked to show; see
[What a rack is showing](#what-a-rack-is-showing). The *Delivery* sensors (0.0.48) say whether each
board confirmed it; see [Confirmed board state](#confirmed-board-state).

Upgrading from 0.0.17 or earlier: the diagnostic entity that reported `Connected` now reports
when the cellar last synchronised. It keeps its entity ID, so nothing has to be repointed. Its old
value never changed once the integration was running, so nothing could have been triggering on it.

### Entity IDs

The device is named after the account, so entity IDs follow the account name:

```
sensor.<account>_total_bottles
sensor.<account>_total_value
sensor.<account>_ready_to_drink
sensor.<account>_past_drinking_window
sensor.<account>_last_synchronised
sensor.<account>_<rack>_grid                  # three per configured LED rack
sensor.<account>_<rack>_bottles_off_the_rack
sensor.<account>_<rack>_lighting
```

For a rack whose CellarTracker location is `Wine Rack 1`, the grid is
`sensor.<account>_wine_rack_1_grid`.

That third ID is what a **fresh install** gets. An install that predates 0.0.18 keeps
`sensor.<account>_status`, because Home Assistant assigns an entity ID once, at first
registration, and never rewrites it. Both point at the same entity; only the name differs.

**If you installed before v0.0.15**, your entity IDs were generated when the entities were first
registered and Home Assistant keeps them — they will still be `sensor.cellartracker_total_bottles`
and friends. Existing dashboards and automations keep working; only the display names change.
Check **Settings → Devices & Services → CellarTracker → entities** for the exact IDs on your
system, and use those in the examples below.

---

## Bottle-level data

Per-bottle detail is exposed through an authenticated REST endpoint rather than as entities or
state attributes:

```
GET /api/cellartracker/inventory                # every bottle, as JSON
GET /api/cellartracker/inventory?view=compact   # the same bottles, ten columns
GET /api/cellartracker/settings      # the configured currency and its symbol
GET /api/cellartracker/lighting      # what each LED rack is showing (the lighting sensors' answer)
```

**Why not one entity per bottle?** Home Assistant's recorder writes a row for every state and
attribute change of every entity. A 500-bottle cellar would mean 500 entities whose valuations
drift constantly, which bloats the database for data that is reference material rather than
something you automate on. Putting the full list in a state attribute has the same problem, only
worse — attributes are recorded with every state write.

Each bottle in the response carries CellarTracker's own column names. The ones the dashboard uses:

| Field | Meaning |
|---|---|
| `iWine` | CellarTracker's wine ID — links to the wine's page |
| `Wine` | Wine name |
| `Vintage` | Vintage year, `0` for non-vintage |
| `Producer` | Producer name |
| `Location` / `Bin` | Where the bottle is stored |
| `Barcode` | The bottle's barcode, if you have scanned one |
| `Size` | Bottle size, e.g. `750ml` |
| `Valuation` | Current value, coerced to a float (`0.0` if unparseable) |
| `Price` | What you paid |
| `PurchaseDate` | Purchase date |
| `BeginConsume` / `EndConsume` | **Drink window** — the first and last recommended year |
| `Country` / `Region` / `SubRegion` / `Appellation` | Origin |
| `Type` / `Color` / `Varietal` / `MasterVarietal` | Style |
| `BottleNote`, `CNotes`, `PNotes` | Notes |
| `WA`, `WS`, `IWC`, `JR`, … | Critic scores |
| `unique_bottle_id` | Added by this integration: a stable per-bottle identifier |

The response contains all 66 columns CellarTracker returns; the table above is the useful subset.

> The drink-window columns are named `BeginConsume` and `EndConsume`, not `begin_drink` /
> `end_drink`. They hold years as strings, e.g. `"2018"`, and are empty when CellarTracker has no
> recommendation.

---

## Installation via HACS

**Requires Home Assistant 2024.11 or newer** — 2024.7 added the static-path API the integration
uses to serve its dashboard page, and 2024.11 added the `config_entry` argument its data
coordinator now passes.

1. Open **HACS** in Home Assistant.
2. Click the **⋮** menu (top right) → **Custom repositories**.
3. Add:
   - **Repository:** `https://github.com/GuvHas/cellartracker`
   - **Type:** `Integration`
4. Click **Add**, then close the dialog.
5. Search HACS for **CellarTracker** and click **Download**.
6. **Restart Home Assistant.**

That is the whole installation. There is no file to copy: the dashboard page ships inside the
integration and Home Assistant serves it at `/cellartracker/cellar.html` as soon as the
integration loads.

Then continue to [Configuration](#configuration).

---

## Manual installation

1. Download or clone this repository.
2. Copy the integration folder into your Home Assistant config directory:

   ```
   custom_components/cellar_tracker/  →  <config>/custom_components/cellar_tracker/
   ```

   Note the directory is `cellar_tracker`, with an underscore — it must match the integration's
   domain exactly.

3. Your config directory should now contain:

   ```
   <config>/
   └── custom_components/
       └── cellar_tracker/
           ├── __init__.py
           ├── analytics.py
           ├── cellar_data.py
           ├── config_flow.py
           ├── const.py
           ├── diagnostics.py
           ├── manifest.json
           ├── racks.py
           ├── sensor.py
           ├── services.py
           ├── services.yaml
           ├── strings.json
           ├── views.py
           ├── translations/
           │   └── en.json
           └── www/
               └── cellar.html
   ```

   Copy the folder whole — `www/cellar.html` is the dashboard page, and the integration serves it
   from there. Nothing goes into `<config>/www`.

4. **Restart Home Assistant.**

---

## Configuration

All configuration is through the UI. There is nothing to put in `configuration.yaml`.

1. Go to **Settings → Devices & Services**.
2. Click **+ Add Integration** (bottom right).
3. Search for **CellarTracker** and select it.
4. Fill in the form:

   | Field | Notes |
   |---|---|
   | **Username** | Your CellarTracker username |
   | **Password** | Your CellarTracker password |
   | **Seconds between refreshes** | Default `21600` (6 hours). Minimum `900` (15 minutes). |
   | **Currency** | The currency your cellar value is reported in |

5. Click **Submit**. Credentials are verified against CellarTracker before the entry is created,
   so a mistake is reported immediately rather than after the first failed poll.

### Changing settings later

**Settings → Devices & Services → CellarTracker → Configure** lets you change the refresh
interval and currency, and list the **LED racks** described in
[Lighting the rack](#lighting-the-rack). Leave that field empty if you have no LED strips. A line
the integration cannot read is rejected with a message naming it, rather than saved and ignored.
The integration reloads automatically.

**Changing your password** is handled by re-authentication rather than by an editable form: once
CellarTracker starts rejecting the stored password, the integration flags it and Home Assistant
surfaces a **Re-authenticate** prompt on the CellarTracker card in Devices & Services. Enter the
new password there and only the password is replaced — the refresh interval, currency, entity IDs
and history all stay as they were.

There is no proactive "change my password now" form. If you would rather not wait for the next
refresh to notice, use **⋮ → Reload** on the integration to trigger one immediately.

### One account per installation

The config flow allows a single CellarTracker account. Adding it a second time aborts rather
than creating a duplicate. To switch accounts, delete the existing entry and add it again.

### A note on the refresh interval

The default is deliberately conservative. A cellar changes slowly, the export endpoint returns
your entire inventory in one request, and CellarTracker is a small service run for enthusiasts —
polling it every minute is neither useful nor neighbourly. Fifteen minutes is the enforced floor.

---

## The dashboard

The page is served by the integration itself, from wherever the integration was installed. Add an
**iframe card** pointing at it:

```yaml
type: iframe
url: /cellartracker/cellar.html
aspect_ratio: 100%
title: My Wine Collection
```

A square card leaves little room on a phone: the rack status and the lighting controls take most
of the first screen. On a **Sections** dashboard, a full-width card a good deal taller than it is
wide shows the list too (a tall phone has room for more rows):

```yaml
type: iframe
url: /cellartracker/cellar.html
grid_options:
  columns: full
  rows: 14
```

The page reads your live Home Assistant session from the parent frame, so it needs no token or
credential of its own. Open it embedded in a dashboard, not as a standalone browser tab.

Browsers check for a newer copy of the page every time it loads, so an update to the integration
shows up on the next visit. Installs older than 0.0.24 could keep a cached page; if one still does
once, open `/cellartracker/cellar.html` in a tab of its own and reload it there (it will say it is
not authorised, which is expected), then go back to the dashboard.

### What it gives you

**Four filter chips**, each carrying its count, so a 150-bottle cellar becomes a short list:

| Chip | Shows |
|---|---|
| **All wines** | Everything, including bottles with no recorded window |
| **Ready to drink** | The current year falls inside the drinking window |
| **Drink this year** | The last year of the window (also counted under Ready) |
| **Past window** | The window ended before this year |
| **Needs aging** | The window has not opened yet |
| **No window** | CellarTracker has no drinking window for the bottle |

The Ready and Past counts are the same numbers the sensors report — they are checked against each
other by the test suite, so the chip and the sensor card beside it cannot disagree.

**Search** across wine name, vintage, location, bin and barcode. Every word has to match, so
`chianti 2023` narrows rather than finding nothing.

**Sort** by wine, vintage, value, drink-by year, bin or location, in either direction. Bottles
with nothing recorded for the chosen column sort last rather than heading the list.

**Each bottle** shows its name, vintage, location and bin, its value in your configured currency,
and a bar showing where this year sits inside its drinking window:

| Label | Meaning |
|---|---|
| **Ready** (green) | Inside the drinking window |
| **Drink this year** (amber) | The final year of the window — urgent, not expired |
| **Past window** (red) | The window ended before this year |
| **Needs aging** (blue) | Not open yet |
| **No window** (grey) | CellarTracker has no recommendation for this bottle |

Tapping a bottle opens a drawer with what to do with it in words (*Ready, 4 more years*), its bin,
full window, value and barcode, a **Show on rack** button, a **Copy bin** button and a link to the
wine on CellarTracker. A bottle whose bin is lit right now says *Lit now*.

**With LED racks**, the page drives them, and the top of the page says what each rack is showing:
*Overview*, *Filtered* with the number of bins lit, *Off*, *Manual control*, or *Locating H7* with
the wine, the vintage and the time left on the hold. It reads this from Home Assistant every few
seconds while the page is on screen, and straight after anything you ask for. A rack under Manual
control gets a **Back to automatic** button, which turns its Manual control switch off (found by
the integration, so a renamed switch still works).

Three buttons under the chips are always in reach:

| Button | Does |
|---|---|
| **Overview** | Shows the whole cellar on every rack, ending a filter or a located bin |
| **Lights off** | Turns every rack dark (`cellar_tracker.turn_off_racks`) |
| **Link lighting** | On: a chip or a search lights only the bottles in the list, and opening a bottle lights its bin. Off: the racks keep what they show, and only the buttons light anything |

Overview and Lights off drop a list update still waiting to be sent, so it cannot land on top of
what you asked for. With lighting linked, tap *Ready to drink* and the racks show exactly what you
can open tonight; back on *All wines* with an empty search, the overview returns. A highlight also
gives way to the overview by itself after ten minutes, or the racks go dark if they are
[set to turn off by themselves](#driving-the-led-racks). **Opening or reloading the page never
changes the racks**: it only reads them. See [Lighting the rack](#lighting-the-rack).

**Brightness**, folded away under the rack status, sets the racks'
[brightness and presets](#brightness-and-presets): a segmented **Both racks | Rack 1 | Rack 2**
choice (remembered), a button per preset, a **Brightness** slider and a **Locator brightness**
slider. When the racks differ it says *Mixed* with the range, such as *Mixed · 25–100 %*; moving a
slider then sets every rack to that value. While the power budget holds a rack back, an amber line
under the slider says what it gets, such as *Effective 62 % · Power budget active*. A slider sends
once it rests for 0.4 s and when you let go, never the same value twice, and a refresh of the rack
status never moves it under your finger. Opening the panel changes nothing.

**The rack map** is the page's second view: **List | Map** beside the sort. It draws each LED rack
as the grid of bins it is, every bin in the colour of its most urgent bottle, the same colour its
LEDs show. The bin lit on the rack has a gold double ring that breathes with the boards' two-second
pulse (steady if your device asks for reduced motion). With a chip or a search on, only the bottles
in the list colour their bins; bins holding other bottles keep their colour, faint and dashed, the
way they go dark on the rack. Places that are not bins are hatched. Tap a bin to list its bottles
under it and, with lighting linked, light it; an empty bin lights too, which is a quick way to find
the space for a bottle you are putting away. **Zoom** makes every bin a thumb wide and lets the rack
scroll sideways (a phone starts zoomed), and the rack buttons show one rack at a time. A zoomed
rack keeps its place when the list changes or you go to the list and back, and scrolls to a newly located bin, on whichever rack
the newest locate is. The page remembers the view, the rack and the zoom on each device.

The page follows your Home Assistant light/dark theme (or the system's, opened on its own),
respects reduced motion, and every control is sized for a thumb.

The card needs no account parameter — one account is supported per installation, so the
endpoints have nothing to disambiguate. A stale `?entry_id=...` left over from a card configured
against v0.0.16 is accepted and ignored, so those cards keep working unchanged.

**Upgrading from before v0.0.16?** You once had to copy the page into `<config>/www` yourself.
That copy still works — `/local/cellar.html` is Home Assistant's own static mount and this change
does not touch it — so existing cards keep rendering. It is a stale copy, though: it will not pick
up fixes to the page. Point your card at `/cellartracker/cellar.html` and delete
`<config>/www/cellar.html` when convenient.

---

## Resilience

### The disk cache

The inventory is kept in Home Assistant's `.storage/` directory
(`cellar_tracker.inventory_cache_<entry id>`): rewritten whenever it changes, and — so that its
timestamp stays true for a cellar that does not — at least once an hour for an unchanged one. If
Home Assistant **restarts while CellarTracker is unreachable**, the integration starts from that
copy instead of leaving every sensor unavailable until the outage ends.

- **Only ever a stand-in for the first refresh.** Once there is data, a failing poll behaves as it
  always did: the entities go unavailable rather than quietly showing something older than what
  they already had.
- **Never used for a login failure.** Bad credentials need you, and old data would hide the
  re-authenticate prompt.
- **It says it is stale.** *Last synchronised* shows when the cache was written, not now, so you
  can see how old the numbers are. While serving it the next poll comes sooner — the smaller of
  your interval and 15 minutes — and a live poll restores your schedule.
- **It also guards the first poll after a restart.** The cache counts as history, so an empty or
  drastically smaller first response is treated as suspect against the cached stock, exactly as it
  would be mid-run: it is refused once (and the cache is kept, not overwritten) and believed if it
  repeats. Without that, a transient blip right after a restart would have been recorded as an
  empty cellar.
- **Only a response that parsed is ever cached.** An error page cannot become the "last known"
  cellar.
- **It is private and it is removed with the integration.** It holds your purchase history and
  notes, so the file is created private, contains no credentials, and is deleted when you remove
  the integration.

### Backing off

When CellarTracker answers **429** or **5xx** the integration waits longer before asking again:
the delay doubles with each consecutive failure up to six hours, with a little random jitter so
that installs throttled together do not all return together. It is never *sooner* than the
interval you configured, and a `Retry-After` from the server is honoured exactly. Once
CellarTracker answers, your schedule comes back on its own. Other errors — a timeout, a refused
connection, a 404 — keep your schedule: they are about the connection, not about load.

### Diagnostics

**Settings → Devices & Services → CellarTracker → ⋮ → Download diagnostics.** The report includes
whether the cache is being served, the backoff state, why the last poll failed, the drink-window
counts, and the export's column names — which is how a change to CellarTracker's format shows up
without anyone sending a copy of their cellar. It leaves out your password, your username, your
rack names, and everything about a bottle beyond a short allowlist.

---

## Actions and events

Neither creates an entity. They give automations the cellar without putting a state in the
recorder for every bottle.

### `cellar_tracker.refresh`

Fetches the inventory now, instead of at the next scheduled poll. It is skipped (and logged)
within a minute of the last request to CellarTracker, and for as long as CellarTracker has asked
the integration to back off, so calling it in a loop cannot hammer CellarTracker. A skipped
refresh is not an error, so an automation that calls it carries on.

```yaml
action: cellar_tracker.refresh
```

### `cellar_tracker.get_wine_by_bin`

Returns the bottles in a rack bin, for a script or automation to act on. It **returns a
response**, so call it with `response_variable`.

```yaml
- action: cellar_tracker.get_wine_by_bin
  data:
    bin: "A1"
    location: "Cellar"      # optional; omit to search every location
  response_variable: rack
- action: notify.persistent_notification
  data:
    message: >
      {% for wine in rack.bottles %}
        {{ wine.name }} {{ wine.vintage or 'NV' }} — {{ wine.drink_status }}
      {% else %}
        Bin A1 is empty.
      {% endfor %}
```

Each bottle in `rack.bottles` has `name`, `vintage`, `wine_id`, `location`, `bin`,
`drink_window` (`begin` and `end`), `drink_status` (`ready`, `past`, `aging` or `unknown`),
`peak` and `unique_bottle_id`. A non-vintage wine has `vintage: null` rather than `0`, and a bottle
with no recorded window has `null` years. Bins are matched ignoring case and surrounding spaces,
an empty `bin` matches nothing, and an empty `location` means the same as leaving it out — an
automation that renders an empty template searches every location rather than only unplaced
bottles. The tasting note, the price paid and the barcode are
deliberately left out: responses land in automation traces, which are shared far more freely than
the cellar itself.

**`peak`** is true in the **middle third** of a bottle's drinking window: with
`span = EndConsume - BeginConsume`, from `BeginConsume + span/3` to `EndConsume - span/3`. The
first and last thirds are still ready to drink — just not at their best — so the opening and
closing years of a window are not `peak`. The one exception is a **one-year window**
(`BeginConsume` equal to `EndConsume`): its only year is both, and it is `peak` in that year. For a window of 2020–2030 that is 2024 to 2026. It is never true for
a window with only one end, since there is no span to divide, and it is always a subset of
`ready`. A bottle is `peak` only while its `drink_status` is `ready`.

### Driving the LED racks

Four actions put the cellar on the [LED racks](#lighting-the-rack), or put the racks out; the
dashboard calls them, and so can an automation or a button. None of them talks to a board: each fires an event naming a rack
by its CellarTracker location, and that rack's *paint a wine rack* automation does the lighting.

| Action | Does | Event |
|---|---|---|
| `cellar_tracker.locate_bottle` | `location`, `bin`, optional `seconds` (default 120) and `colour` (`[r, g, b]`; unset or `[0, 0, 0]` is the board's own): lights that bin on its own | `cellartracker_rack_locate` |
| `cellar_tracker.highlight_bottles` | `bottles` (a list of `unique_bottle_id`), optional `seconds` (default 600, `0` until the overview is asked for): lights only those bottles' bins, on every rack | `cellartracker_rack_paint` |
| `cellar_tracker.show_overview` | puts every rack back to the full overview; with `only_if_dark: true`, only when nothing is lit (for a door or motion sensor); with `location`, only that rack | `cellartracker_rack_paint` |
| `cellar_tracker.turn_off_racks` | puts every rack out and keeps it dark until something asks for it again; ends a highlight, a located bin and a pending return to the overview; with `location`, only that rack: the others keep what they show, and a highlight running out on them leaves it dark | `cellartracker_rack_paint` (an all-dark grid) |
| `cellar_tracker.set_rack_lighting` | optional `location` (every rack without it), and any of `preset` (`night`, `ambient`, `normal`, `presentation`, `full`), `brightness` and `locator_brightness` (1-100 %): see [Brightness and presets](#brightness-and-presets) | none: the grid sensor's `levels` and `overview` change |

`locate_bottle` refuses a location that is not one of the LED racks, rather than firing an event
nothing will answer. A highlight darkens a rack none of the chosen bottles are on.

Use `turn_off_racks` for a "lights off" button rather than a highlight of no bottles. An empty
highlight looks the same on the racks, but the integration still thinks a highlight is showing, so
a door or motion sensor's `show_overview` with `only_if_dark: true` does not light them again.
After `turn_off_racks` the racks are `off`, exactly as when they go dark by themselves, with two
differences: they stay dark through a reload of the integration (also when you have just cleared
the idle option; a bin located since is put out with them), and they stay dark without the idle
option until something asks for them.
`show_overview` with `only_if_dark: true` never ends a bottle being located, even on racks that
were turned off. It goes by each rack's own state, so racks turned off one by one count as dark,
and like every door or motion request it leaves a rack under Manual control alone, also with a
`location`.

#### What a rack is showing

Each rack's **lighting** sensor (*Wine Rack 1 lighting*) is one state for a dashboard:

| State | When |
|---|---|
| `manual` | the rack's [Manual control](#manual-control) switch is on |
| `locate` | a located bin is lit on this rack |
| `highlight` | a dashboard search or filter is showing |
| `overview` | the full cellar is showing |
| `off` | the racks were turned off, or went dark by themselves |

Its attributes say how the rack is lit: `preset` (or `custom`), `style` (`colours` or `ambient`),
`brightness` (asked for), `effective_brightness` (what the boards get within the power budget),
`power_limited`, `locator_brightness` and `ambient_rgb`. These, kept out of the recorder: `lit_bins`, how many bins the rack is asked to light
(`1` during a locate, empty under Manual control or before the first sync); and during a locate,
`bin`, `until` (when the hold ends, empty when it lasts until something else changes the rack) and
`bottles` (each one's `wine` and `vintage`). The state changes back by itself the moment a hold
ends. Like the grid's attributes, this is what the integration asked for, not a reading from the
boards: a board that is offline or updating is shown by its own ESPHome entities.

```yaml
type: tile
entity: sensor.<account>_wine_rack_1_lighting
```

**Racks that go dark by themselves.** Set **Turn the racks off after (seconds)** in the
integration's options, for example `120`, and the racks are dark until something asks for them:

- Every request starts the countdown again, so the racks stay lit while you use the dashboard and
  go dark that long after the last thing you did. The `seconds` of `locate_bottle` and
  `highlight_bottles` are ignored: a located bin stays lit until the racks go dark.
- A sync, a changed grid or a board coming back never relights a dark rack. They also leave a
  highlight alone, with or without this option, except that a board which reboots during a
  highlight gets that highlight back, so both halves of rack 1 keep showing the same thing.
- `show_overview` with `only_if_dark: true` lights the overview when the racks are dark. When
  something is already showing, it keeps that lit a while longer instead. The
  *light the racks when someone comes in* blueprint calls it for a door contact or motion sensor.
- The grid sensors' `showing` attribute says what the racks were last asked for: `overview`,
  `highlight` or `off`. During a highlight, `highlight_grid` holds the grid it sent that rack
  (kept out of the recorder).

`0`, the default, keeps the overview lit all the time, as before.

### The `cellartracker_inventory_changed` event

Fired when the set of bottles changes between two successful polls.

```yaml
triggers:
  - trigger: event
    event_type: cellartracker_inventory_changed
actions:
  - action: persistent_notification.create
    data:
      message: >
        {{ trigger.event.data.added_count }} added,
        {{ trigger.event.data.removed_count }} removed —
        {{ trigger.event.data.total_count }} in the cellar.
```

The payload has `added_bottles`, `removed_bottles` and `total_count`, plus `added_count`,
`removed_count` and `truncated`. Each list holds at most 50 bottles, each with only
`unique_bottle_id`, `iWine`, `Wine`, `Vintage`, `Location` and `Bin` — a large first sync cannot
push hundreds of kilobytes through the event bus, and `truncated` tells you if the lists were cut.

It deliberately **does not fire** when there is no history to compare with — a fresh install, or
after the [cache](#the-disk-cache) has been deleted — nor for a revaluation or an edited note, nor
for a failed poll. Moving a bottle to another bin is reported as removed from the old one and added
to the new.

**A restart does remember.** After one, the first live poll is compared against the cached
inventory, so bottles added, removed or moved while Home Assistant was offline *are* announced. If
the inventory is unchanged, nothing fires.

---

## Lovelace and automation examples

Replace `<account>` with your device name — or with `cellartracker` if you installed before
v0.0.15. Check the exact entity IDs under **Settings → Devices & Services → CellarTracker**.

### Summary card

```yaml
type: entities
title: Wine Cellar
entities:
  - entity: sensor.<account>_total_bottles
    name: Bottles
  - entity: sensor.<account>_total_value
    name: Cellar value
  - entity: sensor.<account>_ready_to_drink
    name: Ready to drink
  - entity: sensor.<account>_last_synchronised
    name: Last synchronised
```

### Markdown card with an average

```yaml
type: markdown
content: >
  ## 🍷 The Cellar

  **{{ states('sensor.<account>_total_bottles') }}** bottles worth
  **{{ states('sensor.<account>_total_value') }}
  {{ state_attr('sensor.<account>_total_value', 'unit_of_measurement') }}**

  {% set bottles = states('sensor.<account>_total_bottles') | int(0) %}
  {% set value = states('sensor.<account>_total_value') | float(0) %}
  {% if bottles > 0 %}
  Average bottle value: **{{ (value / bottles) | round(2) }}**
  {% else %}
  The cellar is empty.
  {% endif %}
```

### Cellar value over time

The value sensor is `device_class: monetary` with `state_class: total`, so Home Assistant records
long-term statistics for it:

```yaml
type: statistics-graph
title: Cellar value
entities:
  - sensor.<account>_total_value
stat_types:
  - mean
days_to_show: 365
period: day
```

### Automation: the bottle count changed

```yaml
automation:
  - alias: "Cellar inventory changed"
    triggers:
      - trigger: state
        entity_id: sensor.<account>_total_bottles
    conditions:
      # Ignore startup and unavailability, and only fire on a real change.
      - condition: template
        value_template: >
          {{ trigger.from_state.state not in ['unknown', 'unavailable', none]
             and trigger.to_state.state not in ['unknown', 'unavailable', none]
             and trigger.from_state.state != trigger.to_state.state }}
    actions:
      - action: notify.persistent_notification
        data:
          title: "Wine cellar updated"
          message: >
            {% set before = trigger.from_state.state | int(0) %}
            {% set after = trigger.to_state.state | int(0) %}
            {% if after > before %}
              {{ after - before }} bottle(s) added — {{ after }} in the cellar.
            {% else %}
              {{ before - after }} bottle(s) consumed — {{ after }} remaining.
            {% endif %}
    mode: single
```

### Automation: the cellar value moved sharply

```yaml
automation:
  - alias: "Cellar value moved more than 10%"
    triggers:
      - trigger: state
        entity_id: sensor.<account>_total_value
    conditions:
      - condition: template
        value_template: >
          {% set before = trigger.from_state.state | float(0) %}
          {% set after = trigger.to_state.state | float(0) %}
          {{ before > 0 and (after - before) | abs / before > 0.1 }}
    actions:
      - action: notify.persistent_notification
        data:
          title: "Cellar revaluation"
          message: >
            Value moved from {{ trigger.from_state.state }} to
            {{ trigger.to_state.state }}.
    mode: single
```

### Automation: alert if the integration stops updating

```yaml
automation:
  - alias: "CellarTracker is not responding"
    triggers:
      - trigger: state
        entity_id: sensor.<account>_total_bottles
        to: "unavailable"
        for: "12:00:00"
    actions:
      - action: notify.persistent_notification
        data:
          title: "CellarTracker unavailable"
          message: "No successful refresh for 12 hours. Check the logs."
    mode: single
```

### About drink-window cards

A common request is an `auto-entities` or Markdown card listing wines currently in their drink
window. **That is not possible with the entities this integration creates**, because there are no
per-bottle entities to filter — `auto-entities` works over the entity registry, and bottles are
not in it.

There are two answers that do not need per-bottle entities.

**For a count**, use the sensors: `sensor.<account>_ready_to_drink` and
`sensor.<account>_past_drinking_window` are ordinary numeric entities, so they work in any card,
template or automation.

**For the actual list**, use the dashboard page and its **Ready to drink** chip. That is what the
chips are for, and the counts match the sensors exactly.

**For a script**, `cellar_tracker.get_wine_by_bin` returns the bottles in a rack bin, drinking
window included — see [Actions and events](#actions-and-events).

If you want the bottles themselves in Lovelace proper, the missing piece is per-bottle entities —
see [Bottle-level data](#bottle-level-data) for why they are not created by default. Please open
an issue if this matters to you; it is a reasonable feature to add behind an opt-in, given the
recorder cost is the user's to accept.

---

## Lighting the rack

If your bottles live in a rack you can put LEDs behind, the cellar can answer "what should I open"
in the room rather than on a screen. `examples/` holds a working set of configurations for two:

| File | What it is |
|---|---|
| `examples/HARDWARE.md` | The build: parts, power budget, wiring, the controller's pin map, and what is still undecided |
| `examples/esphome/winerack1aled.yaml`, `winerack1bled.yaml` | The big rack — a full 14 × 13 (A1–N13), 182 bins, one WS2815 strand per bin row, on two E8-WiFi Plus boards: 1A drives rows A–G, 1B rows H–N. Each is one file, nothing beside it |
| `examples/esphome/winerack2led.yaml` | The second rack — a full 7 × 7 on its own E8-WiFi Plus, same design at a smaller size |
| `blueprints/automation/cellar_tracker/wine_rack_paint.yaml` | Automation blueprint: keeps one rack's LEDs showing its grid sensor |
| `blueprints/script/cellar_tracker/wine_rack_controls.yaml` | Script blueprint: light one bin to find a bottle, show the overview again, or turn the rack off |
| `examples/enclosure/` | A parametric OpenSCAD wall enclosure for one E8-WiFi Plus board, printed in PETG — base with standoffs, cable glands and wall flanges, lid on four M3 heat-set inserts |

Bins are addressed the way CellarTracker addresses them — `Location` is the rack, `Bin` is the
slot, so bin `A2` is row A, column 2. Rack 1 is rows **A**–**N**, bins 1–13, every row the full
width. Rack 2 is rows **A**–**G**, bins 1–7.

The integration itself knows your racks. Under **Settings → Devices & Services → CellarTracker →
Configure → LED racks** (the gear icon on the integration), list one per line — the CellarTracker
location, its rows × columns, and any bins the rack does not have:

```text
Wine Rack 1: 14x13
Wine Rack 2: 7x7
```

Each rack then gets three sensors on the CellarTracker device: **`<rack> grid`**, the string its
LED node paints; **`<rack> bottles off the rack`**, bottles filed at that rack in a bin no LED
will ever show, with a `bottles` attribute listing each one's wine, vintage and bin; and
**`<rack> lighting`**, what the rack is showing ([see above](#what-a-rack-is-showing)). A cellar
without LEDs leaves the field empty and gets none of them.

The name before the colon must be the `Location` your bottles are filed under in CellarTracker —
open a bottle in the dashboard to see it. Case and extra spaces do not matter (`rack 1` finds
bottles filed under `Rack 1`), but the words do: `Wine Rack 1` will not find them.

Bins are a row letter and a column number; `a-2`, `A 2` and `A02` all read as `A2`. `without`
takes single bins or rectangles — `Wine Rack 1: 13x13 without A5-H9` is a 13 × 13 with a
five-by-eight hole in it — and a rack can be at most 255 bins,
the longest state Home Assistant keeps.

### Connecting Home Assistant to the racks

Two blueprints do the rest, and a third is optional. Import them with these buttons, or under **Settings → Automations &
Scenes → Blueprints → Import blueprint** with the file's GitHub URL:

| Blueprint | Import |
|---|---|
| **CellarTracker: paint a wine rack** (automation) | [![Import the paint blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FGuvHas%2Fcellartracker%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fcellar_tracker%2Fwine_rack_paint.yaml) |
| **CellarTracker: light the racks when someone comes in** (automation, optional) | [![Import the wake blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FGuvHas%2Fcellartracker%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Fcellar_tracker%2Fwine_rack_wake.yaml) |
| **CellarTracker: wine rack controls** (script) | [![Import the controls blueprint](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2FGuvHas%2Fcellartracker%2Fblob%2Fmain%2Fblueprints%2Fscript%2Fcellar_tracker%2Fwine_rack_controls.yaml) |

Then, **for each rack**, create one automation from *paint a wine rack* and one script from *wine
rack controls*, with these inputs:

| Input | Rack 1 | Rack 2 |
|---|---|---|
| Rack grid sensor | *Wine Rack 1 grid* | *Wine Rack 2 grid* |
| ESPHome node names (automation only) | `winerack1aled, winerack1bled` | `winerack2led` |
| Last synchronised sensor (automation only) | CellarTracker's *Last synchronised* | the same |
| One light from each board, in the same order as the node names (automation only) | *Wine Rack 1A Row A*, *Wine Rack 1B Row H* | *Wine Rack 2 Row A* |

The pickers only offer CellarTracker's own sensors, so there is no entity ID to type. Node names
are the `device_name` in each board's YAML, typed into the one box and separated by commas; a dash
in one is fine. Home Assistant refuses to save the automation with *Missing input nodes* while
that box is empty.

The controls script sends nothing to the boards itself: since 0.0.47 each command asks the
integration (`locate_bottle`, `show_overview` or `turn_off_racks` with the rack's `location`), which
works the rack's brightness out within the [power budget](#brightness-and-presets). From 0.0.48 the
integration sends to boards on 0.0.48 firmware itself, and the paint automation sends only to a rack
whose boards all run older firmware (see [Confirmed board state](#confirmed-board-state)). Keep one
paint automation per rack all the same, from the **current** blueprint: it does nothing for a rack of
0.0.48 boards and is what reaches a rack of older ones. Its old *ESPHome node names* input is no
longer read by the controls script; scripts made with it keep working.

For racks that light up when you walk in and go dark when you leave, set **Turn the racks off
after** in the integration's options (see [Driving the LED racks](#driving-the-led-racks)), then
create **one** automation from *light the racks when someone comes in* and pick your door contacts
or motion sensors. It covers every rack.

To pick up a later fix, use **⋮ → Re-import blueprint** on each. The grid sensors are worth adding
to `recorder: exclude:` — they change only when the cellar does, but each state is up to 182
characters.

**Coming from the old `wine_rack_leds.yaml` package?** Delete `<config>/packages/wine_rack_leds.yaml`
before creating the automations, or both will paint every rack. Anything that called
`script.wine_rack_locate` now calls your rack's controls script with `command: locate`.

### What it shows

Every lit bin carries the same drinking-window state the dashboard paints, so the racks and
`/cellartracker/cellar.html` cannot tell you different things about the same bottle:

| Bin | Meaning |
|---|---|
| Green | **Ready** — this year is inside the drinking window |
| Amber | **Drink this year** — the final year of the window |
| Red | **Past window** — the window closed before this year |
| Blue | **Needs aging** — the window has not opened yet |
| Dim white | **No window** — CellarTracker has no recommendation for that bottle |
| Dark | No bottle, or no bin there at all |

A bin usually holds several bottles. It shows the one that most wants dealing with: past, then
drink-this-year, then ready, then aging, then a bottle with no window at all.

There is also a **locator** — one bin lit on its own with the rest of the rack dark, for finding a
particular bottle. The bin breathes: it starts at full brightness and fades smoothly down to 20 %
and back, once every two seconds, so it is easy to spot from across the cellar. The board animates
it itself, so the pulse sends Home Assistant nothing and keeps going if the network drops. Tap the
bottle on the dashboard and its bin lights; the
[dashboard](#the-dashboard) can also light just the bottles a chip or search picks out. Without
the dashboard, run that rack's controls script with **Light one bin**. It holds for 120 seconds by default (`0` holds
until something else changes the rack), and takes an optional colour. The overview comes back
when the hold expires, and a poll that lands while you are looking does not steal the answer from
you. From an automation or a dashboard button:

```yaml
action: script.wine_rack_1      # whatever you named the rack's controls script
data:
  command: locate
  bin: A2
  seconds: 120
```

**Show the cellar overview** cancels a running locator and repaints the rack straight away, in
one call per board (no dark frame in between); **Turn the LEDs off** puts it out. A rack that was
turned off comes back on its own at the next sync.

The pulse's period is the `locate_pulse_ms` substitution in each board's YAML (default `"2000"`;
`"0"` holds the locator steady, as before 0.0.42), and its dimmest point `locate_pulse_floor_pct`
(default `"20"`). Changing either means re-flashing that board. Locating another bin, or the same
one again, restarts the breath at full brightness; a background refresh does not. Under
**Manual control** a locator stops breathing and holds its full colour, and during a firmware
update the rack is dark as before. Only the row holding the bin redraws fast (its strand switches
to the **Locate** effect, 50 frames a second); every other row keeps the **Rack** effect.

### Brightness and presets

Each rack has a **brightness** and a **locator brightness** (1-100 %), and a **lighting preset**
that sets brightness and style together:

| Preset | Brightness (default) | Shows |
|---|---|---|
| Night | 10 % | the drinking-window colours |
| Ambient | 25 % | every bin in one warm white, `255, 140, 40` |
| Normal | 50 % | the drinking-window colours |
| Presentation | 80 % | the drinking-window colours |
| Full | 100 % | the drinking-window colours |

Change them from the dashboard's **Brightness** panel, the *&lt;rack&gt; brightness*, *locator
brightness* and *lighting preset* entities, or `cellar_tracker.set_rack_lighting`; all three change
the same setting. Moving the brightness off a preset's level shows the preset as **Custom** and
keeps the style: Ambient at 40 % is still warm white. The levels, Ambient's colour and the power
budget are in the integration's options under **Lighting presets**; two colour presets cannot
share a level, and Ambient cannot be black (use Lights off).

- **The boards scale what they show.** A new brightness is sent on its own (`set_levels`), so
  nothing is repainted: a located bin keeps its hold and its breathing, and there is no flash.
  Every picture is sent together with its levels in one call (`light_rack_levels`,
  `replace_rack_levels`), so a board never shows a new picture at an old brightness. A lit channel
  never rounds to dark: at 1 % an occupied bin is still lit.
- **The locator has its own brightness**, 100 % by default, so a dimmed rack still points clearly
  at a bottle.
- **Searches and chips keep their colours.** In Ambient the overview is warm white, but a
  highlight still shows the drinking-window colours, at the rack's brightness.
- **Under Manual control** a new brightness is kept and applied when the rack goes back to
  Automatic; it does not end Manual control.
- **The settings survive a restart** and a disabled entity: the integration keeps them in its own
  storage and has them back before the first paint. A board that reboots starts at 100 % until
  Home Assistant repaints it with its levels.

**The shared power budget.** All the racks share one supply, so the integration estimates what
every rack draws, row by row, from the picture it sent and the level: 1 mA standing per LED and
20 mA per colour channel at full, the same figures as the boards' own
[current limit](examples/HARDWARE.md#current-limit). When the total would pass the budget (14 A by
default, 87.5 % of the XLG-200-12's 16 A), every automatic rack is dimmed by the same factor. For
example Full on rack 1 (17.7 A) with Ambient on rack 2 (2.7 A) becomes 66 % and 16 % (13.8 A).
The dashboard then shows *Effective 66 % · Power budget active* under the slider, and the lighting
sensor `power_limited`. A located bin reserves the picture it goes back to, because the board
brings that picture back by itself when the hold ends.

How long a change stays reserved depends on the boards (details in [Confirmed board
state](#confirmed-board-state)):

- **Boards on 0.0.48 firmware** settle through their own reports. Everything a board was sent and
  has not yet confirmed stays reserved, picture and levels separately, until the board's report
  shows what it holds; a report that cannot be tied to the board's current boot and session never
  releases anything.
- **A rack of older boards** (paint automation, `driver: events`) keeps the 0.0.47 schedule: a send
  is costed from when the paint automation confirms it made the calls, and settles two seconds
  later. Two seconds is a schedule, not an acknowledgement, so these racks are marked
  *unconfirmed*.
- **An offline board** keeps everything it may still be showing reserved, for as long as it is
  away; it is never assumed to have taken a change sent while it was gone.

Within that, every step is costed against the worst mix of what each board may show, row by row:
levels go first only down; a new picture or locator that would not fit yet goes with a lower
locator brightness, or waits for another board to confirm it has dimmed (a newer request replaces
one still waiting), and the estimated current shows that reservation while it lasts. Every
automatic paint goes through this: explicit paints, a new style (Ambient picked or left, which
keeps a running or waiting locator with its bin, colour and the rest of its hold), and a sync's
new grid. The grid sensor's `picture` and `locator` attributes are what the budget has let the
boards have. Turning the LEDs off is never held back: a dark picture only lowers the draw, so it
always goes at once. When a located bin's hold runs out, the levels are worked out again then, so
the other racks get their brightness back without waiting for another change; and locating the
same bin twice is two locates, never a paint that assumes the first one arrived.

The budget cannot go below what the racks draw at 1 % in their brightest state (1.9 A for a 14 x 13 rack
and a 7 x 7 rack; the options form says the figure for yours). The options refuse a lower budget, and an
older, lower setting is treated as that minimum (the estimate sensor shows both `budget` and
`budget_configured`), so a request never waits for a budget it can never get. The **LED racks
estimated current** sensor shows the estimate, with
`estimate_complete: false` and the `manual_racks` while a rack is under Manual control, whose
hand-set rows are unknown. Such a rack keeps reserved every picture and level its boards may show
when the switch goes on, including brightness changes still on their way (the automation sends a
rack under Manual control no levels, and each of rack 1's boards may or may not have got the
last ones), until a picture is sent to it again; the other racks share what is left. Turning the
switch on reaches the boards at once and drops a paint or locate sent before it and not yet run;
turning it off ends Manual control on the boards at once too, even when the new picture still waits
for room, and a Manual event still on its way then sends nothing. It is an estimate: the fuses,
the boards' current limits and measuring a strand remain the protection.

### Confirmed board state

From 0.0.48 each board on 0.0.48 firmware says what it is showing, and the integration only counts
a picture or a brightness as delivered once the board's own report says so. Each board publishes a
**Display state** sensor (a short report: which rack and rows it drives, its boot, the picture and
levels it holds, whether it is under Manual control). The integration finds the boards by their
ESPHome devices, sends them their pictures through their own ESPHome actions (`paint_v2`,
`levels_v2`, `locate_v2`, `manual_v2`, plus `probe_v2` and `open_v2` to make sure a report is fresh
and that it is talking to the board's current boot), and keeps everything a board may still be
showing reserved in the power budget until that board confirms it. The full protocol is
[docs/board-protocol.md](docs/board-protocol.md).

**Who sends to a rack.** Each rack's grid sensor has a `driver` attribute:

| `driver` | The rack's boards | Who sends |
|---|---|---|
| `boards` | run 0.0.48 firmware | The integration, directly. The paint automation sends nothing to this rack. |
| `events` | all run older firmware | The paint automation, and only the integration's own numbered sends, which it confirms back (`cellartracker_rack_sent`). Delivery is never confirmed by the boards themselves; the 2 s schedule of 0.0.47 is kept, marked *unconfirmed*. |
| none | no rack board has ever been seen | Everything as in 0.0.47. |
| `not_installed` | the rack's **Boards installed** switch is off and no board reports from it | Nobody. Nothing is reserved for the rack and it takes no share of the brightness. |

**A rack whose boards are not installed yet.** The integration cannot tell an unpowered board
from one that dropped off Wi-Fi with its LEDs lit, so a board Home Assistant knows but cannot reach
stays reserved at everything it may show, and for a rack of older boards that is the rack's maximum.
For boards that are simply not there yet, turn off the rack's **Boards installed** switch (on the
CellarTracker device, under Configuration): the rack then reserves nothing, takes no share of the
brightness and is sent nothing, and its dashboard card says *Boards not installed*. A board that
reports from that rack anyway counts as installed, whatever the switch says. Turn the switch back
on once the boards are in. The choice is saved twice (`.storage/cellar_tracker.rack_boards`
and its `_mirror`) and read back; a save that does not take is retried and raised in Repairs, and a
file that cannot be read counts every rack as installed, is left untouched and is read again until it
can be.

**Do not mix firmware on one rack.** With 1A on 0.0.48 and 1B still older, rack 1 is driven by 1A,
and 1B's seven rows have no owner whose delivery the integration can confirm: they are reserved at
full white (7 rows x 74 LEDs x 61 mA = 31.6 A), far over the 14 A budget, so every increase on
every rack waits until 1B is upgraded too. It is safe, not usable: upgrade all three boards before
updating the integration (see [Upgrading to 0.0.48](#upgrading-to-0048)).

**Delivery sensors.** Each 0.0.48 board gets a diagnostic **Delivery** sensor on its own ESPHome
device (*winerack1aled Delivery*), and each rack of older boards one on the CellarTracker device
(*Rack 2 delivery*):

| State | Meaning |
|---|---|
| `confirmed` | The board reported the picture and levels it was last sent. |
| `pending` | Something is on its way or waiting; `pending_reason` says what. |
| `unknown` | The board reports, but not yet from a boot and session the integration has confirmed, or its placement is not confirmed yet. Reserved at its maximum. |
| `unconfirmed` | Older firmware (sends are scheduled, never confirmed), or a 0.0.48 board that ran an action the integration did not send. |
| `offline` | The board is not connected. Everything it may be showing stays reserved. |

`pending_reason` is one of *Queued for the board* (`awaiting_dispatch`), *Waiting for the board's
report* (`awaiting_report`), *Call to the board failed* (`dispatch_failed`), *Connecting to the
board* (`awaiting_session`), *Waiting for power* (`power_budget`), *Another controller is sending*
(`contested`), *Placement not confirmed* (`topology_incomplete`), *Painted from outside*
(`outside_action`) or, for a rack of older boards, *Waiting for the paint automation*
(`awaiting_confirmation`). The attributes add what is reserved for the board (`reserved_a`), when
it last reported and last confirmed, how long its last and slowest confirmations took, and its
counters (sent, retried, failed, timed out, dropped, outside actions). Times are timestamps, so a
healthy idle board writes nothing. The dashboard shows the same as a chip per board under each rack
(*1A ✓*, *Rack 2 · Waiting for power*); tap a chip for the details. Opening the dashboard sends
nothing to any board.

**Estimated and reserved current.** The **LED racks estimated current** sensor and the dashboard's
power line show what the integration **reserves**: the standing current of every strand plus, for
each board and row, the brightest thing it may be showing:

| Situation | Reserved |
|---|---|
| A board that confirmed what it was sent | What it confirmed, and nothing more |
| Commands sent and not yet confirmed | The brightest of every state the board may be in: before, after and anything in between |
| A known board gone offline | Everything it may still be showing, kept for as long as it is away |
| A board whose boot or session is not confirmed (after a reboot, a restart of Home Assistant, a lost session) | Its maximum: its rows at full white within its strand limit |
| A board whose placement or hardware is in doubt (unplaced, reflashed with other rows, reporting what does not match) | Held outside its rack at the largest board's maximum, until a fresh report is vouched for |
| Rows no board covers (a board not yet seen, the older half of a mixed rack) | Full white |
| A rack of older boards | What the paint automation confirmed it sent, settled 2 s later; everything while its boards are unavailable |
| A rack whose **Boards installed** switch is off | Nothing |
| A rack under Manual control | Everything its boards may show when the switch went on |

While every board is confirmed the reservation equals the estimate of what the racks draw
(*Estimated current · 11.8 / 14.0 A*).
While something is unconfirmed or the reservation is over the budget, the dashboard says
*Reserved current* instead and lists why (placement unconfirmed, waiting for a board, uncovered
rows, Manual control, a reduced budget). It is never a measurement: the fuses and the boards'
strand limits remain the protection.

**Repairs.** The integration raises these and clears each itself once its cause is gone:

| Issue | Raised when |
|---|---|
| *Boards are not confirming what they were sent* (`board_unconfirmed`) | A 0.0.48 board has not confirmed for 60 s, counted from the first failure: commands unanswered, calls failing, or a rebooted board not answering its probes. Never for a wait for power. |
| *The paint automation is not confirming sends* (`rack_sends_unconfirmed`) | A send to a rack of older boards was not confirmed for 60 s: no paint automation for the rack, one switched off, an older blueprint, or an unreachable board. |
| *Re-import the CellarTracker paint blueprint* (`paint_blueprint_outdated`) | An automation uses a paint blueprint from before 0.0.48. It cannot be stopped from Home Assistant and keeps sending by itself. |
| *Something other than CellarTracker painted ...* (`board_outside_actions`) | A 0.0.48 board ran an action the integration did not send (an older blueprint, or your own automation calling `light_rack` and the like). Clears after 10 quiet minutes. |
| *Another controller keeps taking rack board ...* (`board_session_contested`) | A second Home Assistant (or a restored copy left running) keeps opening sessions on a board. |
| *... has not said where it sits* (`board_unplaced`), *No board lights rows ...* (`rack_rows_missing`), *... has gone from Home Assistant* (`board_missing`) and the other board issues | What the board directory knows about the boards does not add up; each issue says what to check. |

### Manual control

Each rack has one **Manual control** switch (*Wine Rack 1 manual control*, *Wine Rack 2 manual
control*), off by default. Rack 1's switch covers both of its boards. Turn it on before you set
row colours or brightness by hand in Home Assistant:

| While manual control is on | What happens |
|---|---|
| A sync, a grid change, the idle timer, a door or motion sensor | Nothing on that rack. Your row colours stay as you set them. |
| A board reconnects or reboots | It is told it is under manual control again and is not repainted. |
| A firmware update | The rack still goes dark, then stays as it was. |
| The rack's controls script | Refused, with a message in the log. Turn manual control off first. |
| A dashboard search, chip, locate, overview or `turn_off_racks` | **Returns the rack to Automatic**, then shows what you asked for. |

Turning the switch off repaints the rack with the picture it should be showing now (the overview,
a search highlight still on screen, or dark if the racks were turned off), at the rack's
brightness, so a row you dimmed or recoloured by hand is reset. The switch's `changed_by` attribute says what
last moved it (`switched by hand`, `dashboard search`, `dashboard locate`, `dashboard overview`,
`dashboard lights off`),
and the integration logs every return to Automatic, so a rack that went back to its colours
because someone used the dashboard can be explained.

Home Assistant only learns about manual control from this switch. Changing a row light by hand
without it does not put the rack in manual control, and the next sync paints over it.

### Why the strips run horizontally

The strip's holder sits behind the bins, and anywhere but horizontal along the back of the rack
it covers a bin's opening. So there is one strand per bin **row**, fed from one end of it.

Both racks are rectangles, so every row is one unbroken strand. A rack with a gap in a row is
still supported: the two pieces either side are chained by a jumper carrying 12 V, ground and
data across the gap, and the firmware continues the pixel count across it (rack 1 was built that
way while it was a U). The test suite asserts that every piece of strip is exactly one unbroken
run of bins, so the wiring cannot quietly stop matching the rack.

### How the two halves talk

Each node exposes these actions and knows nothing about wine:

| Action | Takes |
|---|---|
| `esphome.winerack1aled_light_rack` | `grid`: 182 state characters, row-major — the whole envelope in one call. A background refresh: a running locator keeps showing |
| `esphome.winerack1aled_replace_rack` | `grid`, as `light_rack`. An explicit picture: checks the whole grid first and changes nothing if any of it is wrong, ends a running locator and manual control, and renders once |
| `esphome.winerack1aled_light_row` | `row`: one letter `A`-`N`, `states`: up to 13 of `.NARUP` (the rest of the row is empty); anything else is refused |
| `esphome.winerack1aled_light_bin` | `bin_id`: `A2`, `r`/`g`/`b` (0-255; anything outside is clamped, all zero is the default locator colour), `seconds` to hold it. The bin breathes from the moment it lands (see `locate_pulse_ms`) |
| `esphome.winerack1aled_clear_all` | nothing |
| `esphome.winerack1aled_set_manual_control` | `manual`: `true` leaves the row lights alone, `false` repaints them from the rack picture. Sent by the integration's Manual control switch; not remembered across a reboot |

Each board also shows up in Home Assistant with a **Restart** button, a **Firmware update**
sensor, and diagnostics for uptime, Wi-Fi signal, the access point it is on, Wi-Fi and API
disconnects, why it last restarted, the lowest free memory since boot, whether any row is
requesting its LED rail (**LED power requested**: the request, not the relay itself) and an
**LED current estimate** for its rows (a software calculation, not a measurement).

The row lights stay yours to control from Home Assistant, but each strand has a current limit
(ESPHome's `power_estimation`), so a colour picked by hand is dimmed when its estimated draw would
pass the strand's limit. The rack's own colours are never dimmed. The limit keeps each board's
feed inside its fuse by estimate; it does not cap the three boards together at the shared 16 A
supply until the strips have been measured. See
[HARDWARE.md, "Current limit"](examples/HARDWARE.md#current-limit) for the numbers and how to
calibrate them. Every way a row lights, by hand included, also switches the board's LED relay
on, through ESPHome's `power_supply`.

Rack 1's other board, `winerack1bled`, takes exactly the same actions with the same data. Both
halves keep the whole 14 × 13 envelope and draw only their own rows, so the blueprints send every
rack-1 call to both and never has to know where the seam is — and a locator aimed at a bin on
one half blanks the other.

Rack 2 is the same, with 49 characters and rows `A`-`G`. A state character per bin — `R` ready,
`U` urgent, `P` past, `A` aging, `N` no window, `.` empty — means a whole rack fits in one action
call and in an ordinary sensor state. The integration builds those strings during each sync, in
[`racks.py`](custom_components/cellar_tracker/racks.py), with the same rule
[`_drink_window_counts`](custom_components/cellar_tracker/cellar_data.py) and the dashboard use,
and the paint automation pushes them rather than polling on a timer: when a grid sensor changes,
after every sync (so a rack that was turned off lights again even if no bottle moved), at startup,
and
when a node comes back from unavailable, so a power cut does not leave a rack dark until the next
sync.

Every request the integration sends carries the rack's **revision**, a number that goes up with
each new picture, locator or manual-control change. The paint automation runs its triggers in
parallel and drops a request whose revision is no longer current, so a slow call cannot overwrite
a newer one. The grid sensor's attributes say what the rack should be showing now: `showing`,
`picture`, `highlight_grid`, `locator` (bin and when it ends), `manual` and `revision`. When a
board comes back, the automation waits until its lights are available, gives it 2 s, sends that
latest picture (and the locator if it has time left), and checks once more 8 s later in case the
board was not taking calls yet or something newer arrived meanwhile. Each board is handled on its
own, so a dashboard click during the wait, or the other half of rack 1 coming back at the same
moment, is not lost. Only the board that came back is painted (the lights are matched to the
node names by their order), so a healthy board keeps a locator or brightness it was given; after
Home Assistant starts, every board is. Every other run checks the revision again before each
board it calls, so a request that lands half way through cannot leave the two halves of rack 1
showing different things.

A grid always covers the rack's whole rows × columns envelope. Bins listed under `without` are
sent as empty and light nothing, so a bottle CellarTracker files at a bin the rack does not have
is not mis-lit — it is just dark, and the rack's *bottles off the rack* sensor counts it so a
rebuild does not quietly swallow bottles.

### Changing the shape of a rack

No node's YAML knows how big its rack is up front, and none needs a file
beside it. The rack's shape and the arithmetic that turns a bin into a run of
pixels are both `substitutions:` at the top of the node's own configuration:

```yaml
  # {first column, bins, first column, bins} per bin row: the piece of strip
  # the data reaches first, then the piece after a jumper. Row A is 0. A row
  # with a gap at bins 5-9 would be {0, 4, 9, 4}.
  rack_table: >-
    {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0},
    {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0},
    {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0}, {0, 13, 0, 0}

  bin_first_led: |-
    auto bin_first_led = [](int col, int first_a, int bins_a, int first_b, int bins_b,
                            int *count) -> int {
      if (${din_column} != 1) col = ${rack_cols} - 1 - col;
      auto edge = [](int k) -> int {
        return (2 * k * ${bin_width_mm} * ${strip_density} + 999) / 2000;
      };
      int offset = 0;
      int k = -1;
      if (bins_a > 0 && col >= first_a && col < first_a + bins_a) {
        k = col - first_a;
      } else if (bins_b > 0 && col >= first_b && col < first_b + bins_b) {
        offset = bins_a > 0 ? edge(bins_a) : 0;
        k = col - first_b;
      }
      if (k < 0) return -1;
      if (count != nullptr) *count = edge(k + 1) - edge(k);
      return offset + edge(k);
    };
```

A row is at most two pieces, each a first column and a count, so a rack with an
opening in it is a table rather than a special case. Bins are placed by position
rather than at a fixed number of LEDs each: a 95 mm bin on a 60/m strip is 5.7
LEDs, and `edge(k)` is the first LED whose centre lies past the k-th bin wall,
so bins get 5 or 6 LEDs and bin 13 is where bin 13 actually is. Each strand's lambda is its
row number and three `${...}` references — fourteen copies of an integer and one
copy of the maths. To rebuild a rack, edit `rack_table` and the matching
`num_leds:`; `tests/test_rack_leds_example.py` fails if the two stop agreeing.

**Data enters at one end of every row, set per rack by `din_column`.** Rack 1
is fed from bin 1: pixel 0 of every row is its bin 1 and the bin numbers count
up along the strand. Rack 2 is fed from bin 7
(`din_column: "7"`): A7, B7 ... are pixel 0 and the numbers count down. Either
way every feed of a rack comes up one riser at that side.

### Testing C++ that lives inside a YAML string

An `addressable_lambda` body is ordinary C++ that happens to be written inside a
string, which normally makes it testable only by flashing a board.
[`tests/cpp`](tests/cpp) does not flash anything and does not keep a copy:
`yaml_lambda.py` lifts those blocks straight out of the configuration, and
[`test_yaml_lambdas.cpp`](tests/cpp/test_yaml_lambdas.cpp) `#include`s them
inside wrappers that supply the same names a lambda has in scope:

```cpp
void paint(FakeLight &it, int kRow) {
#include "rack1a/row_extent.inc"
#include "rack1a/bin_first_led.inc"
#include "rack1a/paint_row.inc"
#include "rack1a/paint_pulse.inc"
}
```

Those four lines are the strand's lambda, in the order the YAML has them. The
text under test is the text that ships, so a test cannot pass against a copy
that has drifted. The same harness tests the other C++ the boards carry: the bin-id
and row parsers, the locator colour and its pulse, and the Firmware update sensor's labels and
when it sends them. `millis()` is a stub the tests set, so the pulse is checked pixel by pixel at
any millisecond, including across the 49.7-day wrap. `FakeLight::operator[]` goes through `std::vector::at`, which
turns the bug this whole arrangement exists to catch — a row indexed as
longer than its strand, writing past the end of it — into a thrown exception
a test can assert on rather than a flickering row somewhere else on the rack.

```console
$ cmake -S tests/cpp -B build/cpp && cmake --build build/cpp && ctest --test-dir build/cpp
```

CI runs the same three commands.

**Why the geometry is compile-time rather than Home Assistant entities.** Every
number above is folded into flash by the compiler, so a rack's shape costs zero
bytes of RAM and is readable before WiFi comes up. Measured on both nodes,
moving all of it out of the twenty hand-written lambdas it used to live in cost
no RAM at all. Runtime entities would buy re-shaping a rack without reflashing —
which happens roughly never — at the price of heap and a new failure mode where
an unavailable entity leaves the rack dark.

### Updating the rack controllers

HACS updates the integration, but it cannot touch the ESPHome configurations in your Device
Builder: those are your copies of the files in `examples/esphome/`. When a release's notes say
**Re-flash**, bring each board's configuration up to that release and press **Install** in the
Device Builder (or on the board's Firmware update entity in Home Assistant). Do rack 1A, then 1B,
then rack 2.

- **Home Assistant tells you which boards are behind.** Each configuration declares
  `esphome: project: name: guvhas.cellartracker` with the release it comes from. The integration
  compares that with the release it expects and raises a Repairs issue for every board that is
  behind. The issue goes away once the re-flashed board reconnects. Home Assistant's own Firmware
  update entity cannot do this: it only compares ESPHome versions.
- **Optional: pull the configuration from a release tag.** Instead of pasting each new file, make
  each board's file in the Device Builder a stub that names the release:

  ```yaml
  packages:
    rack: github://GuvHas/cellartracker/examples/esphome/winerack2led.yaml@0.0.48
  ```

  `!secret` still reads your own `secrets.yaml`, so nothing private leaves your Home Assistant.
  For a later release, change the tag and press Install. Pin a tag rather than following `main`,
  so a board only changes when you decide it should.
- **Only encrypted OTA is accepted.** Uploads are encrypted and authenticated with each board's
  API key. There is no web upload form: the boards leave out `captive_portal:` because it adds
  one guarded only by the hotspot password. If a board loses Wi-Fi it still opens its fallback
  hotspot, and you can join it and upload to `192.168.4.1` the same way.
- **What you see during an update.** The rack goes dark while the new firmware is written, and
  each board's **Firmware update** sensor goes Started, In progress, Completed. A failed or
  interrupted upload leaves the old firmware running and repaints the rack. A new image that
  crash-loops is rolled back to the previous one, provided the board's bootloader supports it.
  Look at the log in the first minute after an update: `Bootloader rollback: supported` means it
  does, `not supported` means a USB flash with a recent ESPHome is needed once to install a
  bootloader that does.

- **Check the bootloader before an OTA update to 0.0.38 or later.** From 0.0.38 the boards build
  with `sram1_as_iram: true` (40 KB more IRAM), which needs a bootloader from ESP-IDF 5.1 or
  later. OTA never replaces the bootloader, and on an older one the new firmware does not boot
  until the board is flashed over USB. So look at the board's log first: `Bootloader supports
  SRAM1 as IRAM` means OTA is safe, and `Bootloader too old` means use USB, as in the next
  section. The builds also set `minimum_chip_revision: "3.1"` and `flash_chip: generic` for the
  E8's chip. A board with an older chip refuses the upload and keeps running what it had.

#### Upgrading to 0.0.48

0.0.48 changes the boards, the integration and the paint blueprint, and moves who sends to the
boards: from the paint automation to the integration. **Follow this order**, so that the old
paint automation and the new integration never both send to the boards at once:

1. **Back up** Home Assistant (Settings > System > Backups) and each board's current YAML in the
   ESPHome Device Builder.
2. **Re-flash all three boards while the integration is still on 0.0.47**: rack 1A, then 1B, then
   rack 2, from this release's `examples/esphome/` files (or move their `packages:` tag to
   `@0.0.48`). Keep each board's `rack_location` substitution equal to the rack's name in the
   integration's **LED racks** option (`Rack 1`, `Rack 2`): the board reports it, and a board
   naming a rack that is not set up is raised in Repairs and kept at its maximum. 0.0.48 firmware
   keeps every older action, so the racks keep working exactly as before meanwhile.
3. **Turn off both paint automations** (Settings > Automations & Scenes > each *Paint ...*
   automation > ⋮ > Turn off). Turning an automation off also stops any run still in progress.
   The racks keep what they show; nothing repaints them until step 6.
4. **Re-import the paint blueprint** (Settings > Automations & Scenes > Blueprints > *CellarTracker:
   paint a wine rack* > ⋮ > Re-import). The automations keep their settings. The controls and wake
   blueprints are unchanged.
5. **Update the integration in HACS and restart Home Assistant.** Each board is probed, opened and
   repainted by the integration itself; each gets a *Delivery* sensor.
6. **Turn both paint automations back on.** On 0.0.48 boards they send nothing (the grid sensors
   say `driver: boards`); they are still needed for a rack of older boards, and to be ready for a
   rollback.
7. **Check** that within a minute all three *Delivery* sensors show `confirmed`, both grid sensors
   show `driver: boards`, and the dashboard shows ✓ chips for 1A, 1B and Rack 2.
8. **Check Repairs is empty**, then try the overview, a brightness change, locating a bottle and
   *Lights off*.

An automation still on the older blueprint copy sends to every board of its rack by itself,
outside the power budget, and cannot be stopped from Home Assistant: the integration then raises
*Re-import the CellarTracker paint blueprint* and, once it has sent something, *Something other
than CellarTracker painted ...*. Both clear themselves after the re-import (the second after 10
quiet minutes).

If you update the integration before the boards, racks whose boards are all older are sent their
pictures through the (re-imported) paint automation and show `unconfirmed`, and a rack with one
board upgraded and one not is held back (see [Do not mix firmware on one
rack](#confirmed-board-state)) until the other board is re-flashed too.

**Rolling back to 0.0.47.** The integration can go back on its own; the boards can stay on 0.0.48:

1. In HACS, *Redownload* the integration at 0.0.47 and restart Home Assistant.
2. Keep the re-imported paint blueprint and leave both paint automations on: without the
   integration's `driver` attribute the blueprint does everything it did in 0.0.47, and the 0.0.48
   boards still have every action it calls. Overview, brightness, locating, Manual control,
   *Lights off* and a board's recovery after a power cut work as before, with no firmware Repairs
   (this exact combination, and the return to 0.0.48 afterwards, is tested against a real Home
   Assistant in CI).
3. The *Delivery* sensors are left behind as unavailable entities; remove them from the
   CellarTracker and board devices if you like. **Keep** `.storage/cellar_tracker.boards` and
   `cellar_tracker.boards_mirror`: 0.0.47 neither reads nor changes them, and they carry what the
   integration knows about your boards (which board drives which rows, their limits) for the
   return to 0.0.48. Deleting them makes 0.0.48 start that history again.

To return to 0.0.48 later, update in HACS and restart: each board gets a fresh session on its
current boot, and the paint automations stand aside again by themselves.

Taking the boards back to 0.0.47 firmware as well is only needed if a board misbehaves on the new
firmware; re-flash it from the 0.0.47 files as in step 2, after the integration is back on 0.0.47.

#### Moving a board to 8 MB

The E8's ESP32-WROOM-32UE module has 8 MB of flash, and from 0.0.38 the configurations say so
(`esp32: flash_size: 8MB`). That doubles each OTA slot from 1.75 MB to 3.75 MB, so the firmware
has room to grow. The slots live in the partition table, and an OTA update only writes the app,
so a board keeps its old 4 MB layout until it is flashed once over USB:

1. In the Device Builder, open the board's **⋮** menu, choose **Install**, then **Manual
   download** and **Factory format**. This image holds the bootloader, the partition table and
   the app.
2. Connect the board to your computer with USB, open [web.esphome.io](https://web.esphome.io)
   in Chrome or Edge, press **Connect**, pick the board's serial port and choose **Install**.
   Tick **Erase device** if offered: it clears the old settings area, which the new layout moves.
3. The board joins Wi-Fi with the credentials from your `secrets.yaml`, as before. To check,
   choose **Logs** in web.esphome.io while the board is still on USB and press its reset button:
   the bootloader's partition table lists `app0` and `app1` with a size of `003c0000` (it was
   `001c0000`), and `Bootloader rollback: supported` still appears once ESPHome starts.

From then on OTA updates work as before, into the larger slots. Do this when it suits you: until
then the 8 MB build still installs over OTA and runs in the old 1.75 MB slots, which today's
firmware (about 0.8 MB) fits with room to spare. The boards leave
`ota: allow_partition_access` off on purpose. It would let an OTA upload rewrite the partition
table, but a power cut during that leaves a board that only a USB flash can revive.

### Before you build it

[`examples/HARDWARE.md`](examples/HARDWARE.md) is the full build document — every part with
the reasoning behind it, the wiring and termination spec, the controller pin map, and the
decisions still open. The rest of this section is the short version.

- **No token is needed.** The grids are sensors of the integration, so the blueprints only call
  the nodes' actions. (Earlier versions read the inventory endpoint back over HTTP with a
  long-lived access token; if you set one up for that, you can revoke it.)
- **Power.** Rack 1 draws 4.8 A for a fully green overview and 8.0 A worst case; rack 2 adds
  2.2 A. One Mean Well XLG-200-12 (12 V, 16 A) runs both at 63 % load in that worst case, and a
  single feed at the fed end of each row is enough at 0.6 A per strand — the same end the data
  line enters, so power and signal share one run up the riser. Halve the lit part by halving the
  palette.
- **WS2815, not WS2812B.** The backup data line means one dead pixel is one dark bin rather than a
  dark row, which matters behind a rack you cannot get at. It costs a second rail: 12 V for the
  LEDs, 5 V from a buck for the ESP32 and the level shifters.
- **Fourteen strands is more than one controller has ports for.** The Lightish E8-WiFi Plus has
  eight buffered outputs, seven usable once GPIO12 is left alone, so rack 1 is two boards of seven
  rows each. That also keeps every node inside the ESP32's eight RMT channels, so all three run
  the native `esp32_rmt_led_strip` driver on ESP-IDF.
- **Two settings were found on real hardware.** The strip takes its colours in **RGB** order, not
  the GRB most WS281x parts use, so the configurations set `channel_colors: RGB` (with GRB, green
  lights red). And on the classic ESP32 each strand needs `rmt_symbols: 64`; with the default,
  only two of seven strands start.
- **An enclosure for the boards.** [`examples/enclosure/`](examples/enclosure/) is a parametric
  OpenSCAD case for one E8-WiFi Plus, 171 × 111 × 50.6 mm, with cut-outs placed from the measured
  board. Its README covers printing and the parameters to change.

---

## Troubleshooting and FAQ

### "Invalid username or password" when adding the integration

Credentials are checked against CellarTracker before the entry is created. Confirm you can log in
at [cellartracker.com](https://cellartracker.com) with the same details. The username is your
CellarTracker **username**, not the email address you sign in with, if those differ.

### Home Assistant is asking me to re-authenticate

CellarTracker rejected the stored credentials — usually a password change. Enter the new password
in the prompt. Nothing else needs updating; only the password is replaced.

### The sensors show "unavailable"

A refresh failed. The integration keeps the last good values and marks the entities unavailable
rather than publishing a wrong number. Check **Settings → System → Logs** for `cellar_tracker`:

- *"Cannot reach CellarTracker"* — network or an outage upstream. It retries on the next cycle.
  After a restart the sensors show the [cached](#the-disk-cache) inventory instead, with
  *Last synchronised* showing how old it is.
- *"CellarTracker asked us to slow down"* — HTTP 429 or 5xx. The poll [backs off](#backing-off)
  and your schedule returns by itself.
- *"unrecognised row(s) with no 'iWine' column"* — CellarTracker returned something that was not
  inventory data, typically a maintenance or error page. It recovers on its own.
- *"returned no inventory rows but the cellar previously held N bottles"* — a zero reading right
  after a stocked cellar is treated as an error the first time. **If you genuinely emptied your
  cellar, the next refresh accepts it** and the sensors go to zero.
- *"returned N bottles but the cellar previously held M; treating it as a truncated export"* — the
  response held fewer than half the bottles it did a moment ago, which is how a cut-off download
  looks. It is refused once so a half-finished export cannot replace your inventory, overwrite the
  cache or announce the missing bottles as removed. **If you really did sell or drink that much,
  the next refresh accepts it.**

### Can I poll more often than every 15 minutes?

No — 900 seconds is enforced. Each refresh downloads your entire inventory, and CellarTracker is
a small service. If you need a value right now, call `cellar_tracker.refresh` (see
[Actions and events](#actions-and-events)) or use **⋮ → Reload** on the integration.

### The dashboard page 404s

Check the URL: it is `/cellartracker/cellar.html`, served by the integration. If Home Assistant
returns 404 there, the integration has not finished loading — look under **Settings → Devices &
Services** — or the page is missing from the install, which the log reports as
`Dashboard page ... is missing`. Re-download the integration in HACS, or re-copy the
`cellar_tracker` folder whole if you installed manually.

`/local/cellar.html` is the pre-v0.0.16 location and only works if you copied the page into
`<config>/www` yourself. It is not created for you.

### The dashboard says "Not authorised"

The page could not read your Home Assistant session. Almost always this means it was opened as a
standalone browser tab rather than embedded in an iframe card. Use the card described in
[The dashboard](#the-dashboard). The page is deliberately unauthenticated static content; the data
behind it is not, so the API calls it makes need your session.

### Can I add a second CellarTracker account?

No. One account per installation is enforced: a second attempt aborts with "CellarTracker
is already configured". Remove the existing entry under **Settings → Devices & Services**
first if you want to switch accounts.

### Passing `?token=` in the dashboard URL

No longer supported. A Home Assistant long-lived token grants full account access and never
expires, and a URL carrying one has reached the server's and any proxy's access logs before the
page can do anything about it. The page now ignores a `?token=`, strips it from the address bar and
drops any copy an older version stored. Embed the page as an iframe card instead, so it uses your
Home Assistant session. **If you ever used a token in the URL, revoke it** under your profile's
**Security** tab.

### My cellar value looks wrong

The currency is a display setting — it labels the number CellarTracker reports, it does not
convert it. Set it to match the currency your CellarTracker account values bottles in, under
**Configure**. Bottles whose `Valuation` cannot be parsed count as `0`, so a wine CellarTracker
has no valuation for contributes nothing rather than breaking the total.

### Where is the bottle list in the entity attributes?

Deliberately not there — see [Bottle-level data](#bottle-level-data). Use
`/api/cellartracker/inventory`.

### A wine rack stays dark, or lights the wrong bins

Check the rack's **grid** sensor first. If it is all dots (`.`, empty) while the rack holds
bottles and **bottles off the rack** is 0, the rack's line under **Configure → LED racks** does not
name the CellarTracker `Location` your bottles are filed under, so none of them are counted for it.
Case and spacing do not matter (`wine rack 2` is `Wine Rack 2`), but the words do: open one of the
rack's bottles in the dashboard and copy its Location. If the grid looks right but the rack does not, the problem is
between Home Assistant and the node: the node names in the rack's automation must match each
board's `device_name`, and the ESPHome node must be adopted so its actions exist. A
grid that lands on the wrong rack means the two locations are swapped in the options.

If **bottles off the rack** is above zero, some bottles are filed at that rack in a bin it does not
have — a bin listed under `without`, a bin outside the grid, or a bin name that is not a row letter and a column.
Open the sensor and expand **Attributes**: `bottles` lists each one's wine, vintage and bin, in rack
order (the first 25; `not_listed` says how many more). They are still counted everywhere else;
re-bin them in CellarTracker and they light.

The boards keep showing their last picture while Home Assistant is restarting or away. From
0.0.39 they no longer reboot after 15 minutes without it (`api: reboot_timeout: 0s`), so an
outage does not leave the rack dark until Home Assistant comes back. A board that loses Wi-Fi
itself still reboots after ESPHome's Wi-Fi timeout; when it reconnects, the paint automation
gives it back the overview, or the highlight if one is showing, and the locator if it still has
time left. A rack that had gone dark stays dark, and a rack under manual control is left alone.

### Enabling debug logging

```yaml
logger:
  default: warning
  logs:
    custom_components.cellar_tracker: debug
    cellartracker: debug
```

---

## Development

```bash
pip install -r requirements_test.txt
python -m pytest
ruff check .
ruff format --check .
```

The test suite stubs the handful of `homeassistant` symbols the integration imports rather than
depending on `pytest-homeassistant-custom-component`, so it installs in seconds and runs in a few.
The dashboard tests execute `cellar.html`'s real script under Node, so install Node to run them —
they skip if it is absent.

Type checking needs Home Assistant itself, which the test suite deliberately does not install:

```bash
python3.13 -m venv .typecheck
.typecheck/bin/pip install -r requirements_mypy.txt
.typecheck/bin/python -m mypy
```

It runs under `mypy --strict`. Running `mypy` against an interpreter without Home Assistant is
worse than not running it: every
`homeassistant.*` import resolves to `Any`, and the check passes over code it never looked at.
The configuration refuses to do that, so it will fail loudly rather than mislead you.

CI runs the suite on Python 3.12 and 3.13, plus `ruff`, `mypy`, `hassfest` and HACS validation.
It also runs `esphome config` on the three rack nodes, and compiles each of them with
`esphome compile`. The build fails if an image takes more than 80% of its 3.75 MB OTA slot or
static RAM goes above 75% (`tests/firmware_size.py`); the numbers appear in each run's summary.

### Testing inside Home Assistant

`tests/` runs against stubs of Home Assistant and finishes in minutes. `tests_ha/` runs the
integration inside Home Assistant itself (pytest-homeassistant-custom-component): real setup and
reload, registries, Repairs, storage, timers, the HTTP API, diagnostics and the paint blueprint as
an automation, with the ESPHome boards stood in for by the reference board model. It has its own
requirements and configuration, and CI runs it on the oldest Home Assistant the integration
declares (2024.11), on 2026.2 and on the newest the plugin supports (2026.10):

```bash
pip install -r requirements_ha_test.txt      # or requirements_ha_test_min.txt / _latest.txt
python -m pytest -c tests_ha/pytest.ini tests_ha
```

The scenarios and their results are in [docs/validation-0.0.48.md](docs/validation-0.0.48.md); the
checks that need the real boards are in [docs/bench-test-0.0.48.md](docs/bench-test-0.0.48.md).

### Testing a real board

`tests/test_board_hil.py` checks who a rack controller lets in: an API client without the key and
one with the wrong key are refused, the right key gets in and the board reports this release, a
plaintext OTA upload is refused with "encryption required", and nothing answers on port 80. It
sends no firmware and changes nothing on the board. It is skipped unless you point it at one, from
a computer on the boards' network:

```bash
pip install -r requirements_test.txt -r requirements_esphome.txt
WINERACK_HOST=winerack2led.local WINERACK_API_KEY='<its api key>' \
  python -m pytest -q tests/test_board_hil.py
```

### Cutting a release

Releases are published by `.github/workflows/release.yml`, which refuses to tag a commit whose
`manifest.json` version disagrees with the release, or whose tests and lint do not pass.

1. Bump `version` in `custom_components/cellar_tracker/manifest.json`.
2. Optionally write `release_notes/<version>.md`. If it exists the workflow uses it verbatim;
   otherwise GitHub generates notes from the commit history. Write them by hand whenever a
   version changes how the integration is installed or configured — 0.0.16 moved the dashboard
   URL, which no generated changelog would have made obvious.
3. Merge to `main`, then either push the tag (`git tag 0.0.17 && git push origin 0.0.17`) or run
   **Actions → Release → Run workflow** and enter the version. The second path creates the tag
   for you, which is what to use when your client cannot push tag refs.

Tags are bare version numbers with no `v` prefix, optionally with a single-letter suffix
(`0.0.13b`), matching every release since 0.0.10. Re-running a dispatch for a version whose tag
already exists is safe: the workflow checks that tag out and validates it, rather than validating
the branch and publishing the tag.

### Why the library's transport is not used

The `cellartracker` library calls `requests.get(url, params)` with no `timeout=`
([`api.py`](https://github.com/mathroule/cellartracker/blob/master/cellartracker/api.py)), so the
socket has no deadline. Running that on an executor thread means an application-level timeout can
stop Home Assistant *waiting*, but cannot interrupt the worker: `concurrent.futures` has no way to
cancel a thread that is already running, so it stays in `recv()` until the OS gives up. For a
server that accepts a connection and then never replies, that is the TCP keepalive interval —
7200 seconds by default — with the account password sitting in the thread's stack frame.

So the integration does its own HTTP with Home Assistant's shared `aiohttp` session, where
cancellation genuinely cancels and no thread is involved. The library still supplies the endpoint
URL, the not-logged-in marker, the table and format enums, and the exception types: it owns the
contract, just not the transport.

**Possible future contribution.** Adding `timeout=` to `cellartracker`'s `api.py` would fix this
at the root for every consumer — roughly:

```python
DEFAULT_TIMEOUT = 60


def execute(self, url=BASE_URL, params={}, timeout=DEFAULT_TIMEOUT):
    ...
    reponse = requests.get(url, params, timeout=timeout)
```

That is worth submitting upstream if anyone feels like it, but **this integration does not depend
on it** — it no longer calls that code path at all. Noted here so the reasoning is not lost.

---

## License

[MIT](LICENSE). "CellarTracker!" is a trademark of CellarTracker! LLC; this project is not
affiliated with them.

---

## Example

<img width="1147" height="922" alt="wine" src="https://github.com/user-attachments/assets/ab25a12b-4cb7-493b-999b-f062be6ebfd2" />

