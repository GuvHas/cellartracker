# Board protocol v1 (0.0.48): confirmed board state

This is the specification the boards (ESPHome firmware) and the integration
both implement. It is pinned before any firmware change. Its executable form is
`custom_components/cellar_tracker/board_protocol.py` (reference model) and
`board_report.py` (report format); `tests/board_report_vectors.txt` and
`tests/board_protocol_vectors.txt` are the shared vectors that the Python
tests and the boards' C++ tests (`tests/cpp`) must both reproduce exactly.

Three rules come before everything else:

1. A stale or ambiguous confirmation never releases a power reservation.
2. An unavailable or unknown board is never assumed dark.
3. A retry never overrides a newer request.

## 1. Terms

* **Board**: one ESPHome node. Rack 1 has two (1A rows A-G, 1B rows H-N),
  rack 2 has one. Every board on a rack holds the whole rack's picture and
  draws its own rows.
* **Boot session**: one run of a board's firmware, from power-on or restart
  to the next. Identified by a random non-zero 32-bit **boot id**.
* **Session**: the Home Assistant run a board boot is serving now, made by
  the board on `open_v2` and numbered by it, 1, 2, ... within the boot
  (5.2). A board takes a sequenced command only in its current session.
* **Channels**: two independent sequence counters per session.
  * **pseq**, the picture channel: anything that changes what the board holds
    (grid, locator) or whether it is under Manual control.
  * **lseq**, the levels channel: overview %, locator %, Ambient colour.
* **Sequence number**: 1 to 2147483647 (2^31-1; ESPHome action ints are
  signed 32-bit). 0 means "nothing accepted yet" and is never sent.

## 2. The Display state report

Each board has one diagnostic text sensor, *Display state*:

```
v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e3.1849302211|h1300.1
```

| Field | Format | Meaning |
|---|---|---|
| `v1` | literal | Protocol version. Anything else is invalid. |
| `Rack 1` | 1-32 printable ASCII characters (space to `~`), no `\|`, no surrounding spaces | The `rack_location` substitution |
| `0.7.14.13` | four integers 0-255 | First row, row count, rack rows, rack columns. `first + count <= rack rows`, all counts at least 1 |
| `b8fa21c04` | `b` + 8 lower-case hex, not all zero | Boot id |
| `s184` | `s` + 0-4294967295 | Report counter: 0 for the first report of a boot, +1 per report |
| `c41.9` | `c` + pseq `.` lseq, each 0-2147483647 | Last accepted number per channel, this session |
| `p3f9a21c0` | `p` + 8 lower-case hex | Picture fingerprint (section 3) |
| `l50.70.255.140.40` | five integers | Overview % (1-100), locator % (1-100), Ambient r, g, b (0-255, not all 0) |
| `m0` / `m1` | literal | Manual control off / on |
| `x0.0` | `x` + legacy `.` refused, each 0-4294967295 | Unsequenced (legacy) actions accepted this boot; sequenced commands refused this boot |
| `q0` | `q` + 0-2147483647 | The challenge of the last `probe_v2` this boot answered; 0 for none (section 5.1) |
| `e3.1849302211` | `e` + session `.` nonce: session 0-4294967295, nonce 0-2147483647, both 0 or neither | The board's current session and the nonce of the `open_v2` that made it; `e0.0` until the first open (5.2) |
| `h1300.1` | `h` + strand limit `.` feed column: limit from the row's standing current (1 mA per LED) to 65535 mA, column 1 or the rack's last (`board_report.hardware_ok`, the same rule for stored records) | The firmware's `strand_max_current_ma` and `din_column` substitutions. The integration costs a board only with these from a fresh report (8.5); a 12-field report is invalid |

At most 208 bytes; the longest possible report is 197 (the boards format it
into a 208-byte buffer). The report is ASCII throughout. A report failing any check is **invalid**: the board
counts as unknown (section 8) and a Repairs issue names it.

**When a board publishes**: once at boot (`s0`); after every `open_v2`,
`probe_v2` and sequenced command addressed to it, whatever the verdict (applied, idempotent, ignored
or refused), so every delivery is acknowledged; after every accepted legacy
action; when a locator's hold runs out. Never for a breathing locator's
animation. A refused legacy action (bad grid, bad bin) changes nothing and
publishes nothing, as today.

**Counter limit**: a board whose counter is at 4294967295 and must publish
again restarts instead (a new boot session). At one report a second that is
136 years; it is specified so nothing ever wraps.

## 3. Picture fingerprint

CRC-32/ISO-HDLC (zlib `crc32`: polynomial 0x04C11DB7 reflected, init
0xFFFFFFFF, final xor 0xFFFFFFFF) over the ASCII text

```
<grid>|<bin or ->|<r>.<g>.<b>|<locator id>
```

* `<grid>`: the rack's whole grid as stored, upper case, or `-` while the
  board still holds its **boot picture** (nothing taken this boot). The boot
  picture ends with the first picture-changing action of any kind, sequenced
  or legacy; a legacy `light_row` on a fresh board fills the other cells
  with `.` (dark). The firmware keeps a `picture sent` flag for this; it does
  not infer it from the cells.
* No locator: `-|0.0.0|0`.
* `<bin>`: row letter and column number (`C5`, `N13`).
* `<r>.<g>.<b>`: the colour the board draws: each channel clamped to 0-255;
  all zero means the board's `colour_locate` (`locate_colour`).
* `<locator id>`: `<session>.<pseq>` of the `locate_v2` that lit it; `0` for
  a locator lit by legacy `light_bin`, and with no locator. A1 for 10 s
  (`7.41`) and A1 for 120 s (`7.42`) fingerprint differently, and so do
  `7.41` and `8.41`: numbers restart every session, and a locator survives
  an open (5.2, amendment 2).

A locator whose hold runs out on the board clears the bin: the fingerprint
changes once, then stays. So for a `locate_v2` with a hold, two fingerprints
are expected for its pseq: with the locator and, after the hold, without.

## 4. Sequenced actions

All carry `boot` (the target boot id, 8 hex digits as a string); the four
that change the display also carry `session` (decimal, 5.2). They are
additive: every existing action stays as it is (section 7).

| Action | Arguments | Channels |
|---|---|---|
| `paint_v2` | boot, session, pseq, lseq, grid, replace, level, locate_level, ambient_r/g/b | picture + levels |
| `locate_v2` | boot, session, pseq, lseq, grid (the picture under the locator), bin, r, g, b, seconds, level, locate_level, ambient_r/g/b | picture + levels |
| `levels_v2` | boot, session, lseq, level, locate_level, ambient_r/g/b | levels |
| `manual_v2` | boot, session, pseq, manual | picture |
| `probe_v2` | boot, nonce | neither |
| `open_v2` | boot, nonce | a new session: both channels back to 0 (5.2) |

Picture parts:

* `paint_v2` stores the grid. With `replace` true it also ends a locator (and
  its hold) and Manual control: a picture asked for on purpose. With
  `replace` false a running locator stays on top (same locator id, its hold
  keeps counting) and Manual control stays. Lights off is `paint_v2` with an
  all-dark grid and `replace` true.
* `locate_v2` stores the grid, lights the bin in one step (no intermediate
  report), starts the hold (`seconds`, at most 3600 as `hold_locator` clamps it;
  0 = no end), restarts the breathing
  phase and ends Manual control.
* `manual_v2` turns Manual control on or off. Turning it off draws what the
  board holds, at the levels it holds.

* `probe_v2` changes nothing but the report's `q` field, which becomes
  `nonce` (1-2147483647): no picture, levels, locator, hold, breath, Manual
  control or sequence number. The same nonce again is idempotent; a nonce of
  0 or out of range, or another boot, is refused. Section 5.1 says why.

**Bin ids** (`locate_v2`, and the legacy `light_bin`) have one grammar, the
boards' `parse_bin_id` and the model's `parse_bin`: optional spaces or tabs,
one letter A-Z in either case, then ASCII digits with spaces, tabs, `-` or
`_` anywhere among them, the number 1-999. `A2`, `a-2`, `A 02` and ` c_0_5`
all parse; `A0`, `A1000`, `A+1`, `AA1`, `A²` and anything non-ASCII are
refused, never raised; so is a bin id holding a NUL byte (the boards check
this before `parse_bin_id`, which reads a C string). A bin is canonicalised (`C5`) before it is
fingerprinted or reserved. It must lie on the rack (row < rack rows, column
<= rack columns); a bin on the other half of rack 1 is valid on both halves.

Levels part: the five values replace the board's levels. A board under Manual
control stores pictures and levels but does not draw them (the rows keep what
was set by hand); it draws them when Manual control ends.

### 4.1 Validation (before anything changes)

A sequenced command is **refused** whole, changing nothing and consuming no
sequence number, when: its `boot` is not the board's boot id; its
`session` is not the board's current session, or no session is open; any
number it
carries is outside 1-2147483647; its grid has the wrong length or a state
outside `.NARUPW` (either case); a level is outside its range or Ambient is
0,0,0; its bin is not on the rack; `seconds` is negative. The board counts it
in the report's `refused` and publishes.

### 4.2 Independent acceptance (requirement 1)

Each channel's part is applied only if its number is **above** the last that
channel accepted this session; otherwise that part is skipped. For a command
carrying both, against a board at `c5.5`:

| pseq | lseq | Result | Verdict |
|---|---|---|---|
| newer | newer | picture and levels applied together, one render | applied |
| newer | older or equal | picture applied, drawn at the board's current levels | applied |
| older or equal | newer | levels applied to the current picture (Manual rules apply) | applied |
| older | older | nothing changes | ignored |
| equal | older, or older / equal | nothing changes | ignored |
| equal | equal | nothing changes; the board publishes again (acknowledgement) | idempotent |

A picture command therefore never brings back older levels, and a late
brightness change never throws away a newer picture. Once a board reports
`c41.9`, no command numbered 41 or lower (picture) or 9 or lower (levels) can
change it again in that session, and no command of another session at all.

### 4.3 What the power controller reserves

While commands are outstanding, a board can show any combination the
acceptance rules allow, in any arrival order, including a new picture
arriving before the dimming it needs. The controller reserves the cross
product of

* pictures: the observed grid and every outstanding command's grid, each
  under the observed locator, every outstanding locate's locator, or none
  (a hold may run out at any time), and
* levels: the observed levels and every outstanding command's levels,

costed row by row, the maximum per row. `tests/test_board_protocol.py`
checks by brute force (every subset of outstanding commands, every order,
holds running out) that nothing reachable falls outside it. Manual control
keeps the 0.0.47 rule (4fe5352): while a board is or may be under Manual,
everything it may hold stays reserved, because the rows show what was set by
hand.

Whether a command may be sent is decided on what boards may actually draw,
not on reservations alone (section 8.2).

## 5. Boot sessions, numbering and stale reports (requirement 2)

### 5.1 Commands target a boot; a boot is believed only once it answers

Every sequenced command names the boot id it is for. A board that has
restarted has a new boot id and refuses commands meant for the one before,
however they are numbered, so nothing sent before a reboot can apply after
it. A board starts each boot dark (boot picture), automatic, at its default
levels (100 %, 100 %, `colour_ambient`), both channels at 0, `q0`.

Boot ids are random, so an id alone says nothing about time: a delayed
report from an earlier boot, never seen before (after an integration
restart, or older than the retired history), looks exactly like a new boot.
So a boot is **established** only by a fresh, correlated answer:

1. A valid report whose boot is not the established one and not retired
   makes that boot the board's **candidate**. At once the board counts as
   unknown and is reserved at its maximum. The established boot (if any)
   stays established, and everything outstanding for it stays reserved.
2. The integration sends the candidate `probe_v2(boot, nonce)` with a fresh
   random nonce (1-2147483647, never the previous challenge).
3. Only a report **from the candidate boot whose `q` is that nonce**
   establishes it: the previous boot is retired and its outstanding commands
   dropped (the board refuses them). No delayed report can carry a nonce
   chosen after it was sent.
4. **Monotonic observation.** Per boot, a report whose counter is not above
   the highest seen from that boot is never believed, a matching echo
   included. The integration keeps the candidate's newest report; the
   candidate is established only by a report newer than every one seen from
   it **and** carrying the current challenge. An echo overtaken by a newer
   report earns a fresh challenge instead.
5. **Eventual recovery.** While a candidate waits, the established boot is
   challenged too (a fresh nonce, issued after the candidate appeared). Its
   answer, a newer report from the established boot echoing that nonce,
   clears the candidate without retiring it (if that boot really comes up
   later, it can still be established). A probe refused by the running
   board, or a plain report from it, proves nothing either way. Another
   unfamiliar boot replaces the candidate and both challenges are issued
   afresh; answers to the old ones establish and clear nothing.
6. **Conservative uncertainty.** Nothing expires. A challenge is sent at once,
   then every 5 s, three times per nonce; unanswered, the next round uses a
   fresh nonce (an echo may have been overwritten by a delayed probe) after
   a back-off of 10 s doubling to at most 60 s, for as long as the question
   stands. Until it is answered the board stays at its maximum; a timeout
   alone never releases anything, and a board that stays unresolved is
   reported (Repairs) rather than guessed. Challenges count up from a
   random start (1-2147483647, wrapping), skipping any still outstanding: none
   repeats within 2^31 challenges, the candidate's and the recheck's always
   differ, a delayed echo of an old challenge never answers a newer one, and
   no history is kept, so memory does not grow with uptime or retries.

This holds for the very first report after a Home Assistant restart too. The
integration sends sequenced commands only to an established boot. The
probe is an ordinary action answered through the Display state sensor: no
`homeassistant.event`, no board-ready handshake.

### 5.2 Sessions and numbering

A board takes a sequenced command only if it belongs to the Home Assistant
run the board is serving now: the **session**. The board makes sessions
itself, so commands from any earlier run are refused by the hardware that
drives the LEDs, whatever the integration's storage holds (restored backups
included) and however late they arrive. Nothing about numbering is stored.
(Approved 2026-12-17, with three amendments, below; it replaces a persistent
block allocator, which could not tell a restored backup from the truth.)

**On the board**, per boot: `session` (0-4294967295; 0 at boot, none) and
`session_nonce`.

`open_v2(boot, nonce)`, `nonce` 1-2147483647:

* another boot, or a nonce out of range: refused (`refused` + 1), published;
* otherwise `session` + 1, `session_nonce` = nonce, and both channels' last
  accepted numbers go back to 0 (numbers are per session, from 1). The
  picture, levels, locator, its hold and breathing phase, and Manual control
  do not change: an open draws nothing. Published.
* **Every open makes a new session**, the same nonce again included: a late
  open can never make an older session current again.
* A board whose `session` is at 4294967295 restarts instead of opening (as
  the report counter does, section 2).

Every sequenced command carries `session` (section 4). It is taken only if
its boot is this boot **and** its session is the current one (at least 1);
then section 4.2 applies per channel. Anything else is refused. `probe_v2`
needs no session and does not change it.

**Why the board chooses the number.** If the integration chose a session
token and the board took commands carrying the token of the last open, a
late open from an old run would make the old token current again and its
late commands would be taken. A counter the board raises on every open
cannot go back.

**In the integration** (`SessionTracker` in the reference model):

1. Once a boot is established (5.1), the integration opens a session:
   `open_v2(boot, nonce)` with a fresh random nonce from the system's random
   source, never derived from anything stored, and never one it sent that
   board recently. It records the **baseline**: the highest session seen
   from that boot so far.
2. It **owns** the session `e` of a report only when all four hold
   (amendment 1):
   * the report is from the established boot,
   * its counter is above every one seen from that boot,
   * its `session_nonce` is the nonce of the open outstanding (sent at
     least once), and
   * `e` is above the baseline.

   So a nonce that happens to equal the board's current session's claims
   nothing: a report showing that session (a locator running out, say) has
   `e` at the baseline. Only the session the open itself makes can be owned.
3. Unanswered, an open is repeated every 5 s, three times per nonce; then a
   fresh nonce, with a baseline from what is seen then, after a back-off of
   10 s doubling to 60 s. Until it owns a session the board is at its
   maximum (8.2) and gets no sequenced command.
4. Numbers are per session, from 1 in each channel, **in memory**: a
   restart, a restored backup or lost storage has nothing to reuse.
5. A newer report showing another session means the owned session is gone.
   That report is the board's account of everything taken before the
   change, and every command of the lost session not in it will be refused.
   The outstanding commands of the lost session are dropped, the board is at
   its maximum until a session is owned again, and reconciliation (phase 5)
   repaints. That includes the integration's own late repeat of an open
   arriving after it owned the session it asked for.
6. After a Home Assistant restart the new run opens a new session. Until the
   board takes that open, commands of the old run may still be taken; the
   new session's first report is published after the open, so it already
   shows them.

**Why it holds.**

* A session number is only learned from a report published after the open
  that made it, and the integration sends under `e` only after owning it.
* A run that has stopped learned only sessions made before it stopped. The
  current run's open makes a session above all of them (the counter only
  rises within a boot; a new boot refuses everything sent to the old one),
  so once the board has taken it, no command of an earlier run can match.
* A late open, from an old run or the current one, makes a newer session
  that nobody holds commands for. It costs the current run its session (it
  sees that and reopens) and can never revive an old one.
* If a stopped run's late open happens to carry the very nonce of the
  current run's outstanding open, the current run may own the session that
  late open made. Nobody else can hold it: the stopped run never learned its
  number. Nonces only tell live controllers apart.
* **Not covered: two live controllers drawing the same nonce.** If two Home
  Assistant instances are running at once and both have an open outstanding
  with the same nonce and baseline, both own the session one of those opens
  made and number the same identities. This is outside the single-controller
  assumption below, and with independent random 31-bit nonces it needs a
  1 in 2^31 draw at the same moment; sessions do not claim mutual exclusion
  between live controllers, only that no stopped or earlier run's command
  can land.
* Nothing about sessions or numbers is stored, so a restored backup has
  nothing to bring back.

**Identity (amendment 2).** A command is identified by (board, boot,
session, channel, number). Expected state, outstanding commands, retries
and reservations are all kept per session: a report from another session,
earlier or later, never confirms, supersedes or releases anything sent in
this one, even with equal numbers (8.1). A locator's identity carries the
session of the `locate_v2` that lit it (section 3), so a locator lit in
session 7 that keeps running after session 8 opens is never mistaken for a
new locate numbered the same in session 8.

**One controller (amendment 3).** The shared power budget (14 A) assumes
that **one** Home Assistant instance drives all of a supply's boards.
Sessions keep a second controller's stale commands off a board, but they
cannot make two controllers' admission decisions add up: one instance
owning 1A and 1B while another owns rack 2 would each admit against a
budget the other also spends. Running a second instance against the same
boards (a test instance, a restored copy left running) is unsupported.

What the integration does about it: a session opened by someone else (a
report showing a session above the one it owns, or above its baseline while
opening, whose nonce is not one it sent) is a **contention event**, counted
once per session. One event is expected after a restart (the stopped run's
late open). **Three within 10 minutes** make the board **contested**:

* Repairs raises `board_session_contested_<board>`, naming the board;
* each takeover makes the next wait longer: 60 s, then 120, 240, 480 and
  900 s (15 minutes, the cap). The wait belongs to the board, not to one
  open: it keeps growing across takeovers that succeed and starts over only
  when the contest clears, so two responsive controllers trade a board a
  handful of times an hour at most, never in a loop;
* the board's reservation stays at its maximum whenever no session is
  owned, and the power controller admits no increase for any board while
  any board is contested (decreases, all dark included, still go);
* it clears once the board has been held for 10 minutes with no further
  event, and the issue is deleted.

### 5.3 Stale reports

Per board the integration keeps the established boot and the highest
counter seen in it, the candidate (boot, challenge), and the last 8 boots it
has left (retired).

| Report | Treatment |
|---|---|
| invalid | board unknown, Repairs issue |
| established boot, counter higher than seen | accepted |
| established boot, counter not higher | stale, ignored |
| a retired boot | ignored |
| established boot, newer, echoing the recheck challenge | accepted, and the candidate cleared (5.1, rule 5) |
| the candidate boot, newer than any seen from it, echoing its challenge | established (5.1); the old boot retired, its outstanding commands dropped; numbering starts at 1 |
| the candidate boot, not newer than its newest | stale; if it echoes the challenge, a fresh one is issued |
| any other boot | candidate: board at maximum, both challenges sent, nothing released |

A report from a newly established boot is believed as observed state (it is
the board's own account of what it holds, and the echo proves it is
current), but it confirms nothing that was sent to the old boot.

### 5.4 Rollover

Nothing wraps. A board boot that has used number 2147483647 in a channel gets
no more sequenced commands in that channel: the integration raises a Repairs
issue asking for the board to be restarted, and keeps it reserved at its
maximum. (At one command a second, 68 years.) The report counter restarts the
board instead of wrapping (section 2).

## 6. Retries (requirement 3)

A retry reuses the original command's sequence numbers and content. The only
argument that may differ is `locate_v2`'s `seconds`, which carries the hold
still to run (a 120 s locate retried after 5 s asks 115 s); `seconds` is not
part of a command's identity or its fingerprint. A locate whose hold has
ended is never resent.

* If the board already took the original, the retry's numbers are equal: the
  verdict is idempotent, nothing changes (no hold restart, no breathing phase
  reset, no render) and the board publishes again, which confirms.
* If the original was lost, the retry is applied like the original would
  have been, holding only what is left.
* The integration never sends different content under a number it has used.
  If a board ever received two different commands under one number, the
  second is ignored as idempotent; content checking (section 8.1) then shows
  the difference as diverged, never as confirmed.

A retry goes out once, 5 s after the original, only while the board is
online, and only for the parts not yet superseded. Supersession is per
channel: a picture part is superseded only by a newer picture number sent to
that board, a levels part only by a newer levels number.

* Neither part superseded: the command is resent as it was (a locate with its
  remaining hold).
* Only the levels part superseded: still resent as it was. The board takes
  the missing picture and ignores the old levels, so a brightness change
  never stops a lost locator from recovering.
* Only the picture part superseded, or a locate whose hold has ended: the
  levels part alone is resent as `levels_v2` under the same lseq and values.
* Both superseded: nothing is resent.

A repair after divergence (legacy action, diverged content) is a new request
with new numbers, not a retry. A retry never crosses a session: a command
whose session is gone is refused by the board, so it is dropped, and
reconciliation sends what is wanted under the new session.
(`retry_command` in the reference model.)

## 7. Legacy actions (requirement 4)

`light_rack`, `replace_rack`, `light_rack_levels`, `replace_rack_levels`,
`light_row`, `light_bin`, `clear_all`, `set_manual_control` and `set_levels`
stay and behave as in 0.0.47. On a 0.0.48 board each one accepted:

* leaves both channels' numbers unchanged,
* adds 1 to the report's `legacy` count, whether or not it changed anything
  (the board does not judge),
* publishes a report.

So a board an older blueprint (or an automation) is still painting can never
look fully confirmed: the expected state records the `legacy` count it was
sent at, and any report with a different count is diverged (section 8.1).
This is checked before anything else in a report from the right boot, so a
legacy action while a command is outstanding diverges the board at once,
not after the command lands. Its reservation goes to the board maximum
until a new sequenced picture **and** new levels, both numbered above the
newest sent before the legacy count changed (the expected state's
baselines), are confirmed: anything may have changed, so a fresh picture
alone never restores confirmation. The
delivery sensor shows `unconfirmed` with attribute `legacy_actions`.

## 8. The integration's view

### 8.1 Confirmation

For each board, boot and session the integration keeps **observed** (last valid report),
**expected** (what it last sent: numbers, acceptable fingerprints, levels,
Manual, legacy count at sending), **outstanding** (commands numbered above
the reported c) and **settled** (observed, when nothing is outstanding).

| Report vs expected | Result |
|---|---|
| another boot, or another session (earlier or later) | stale: says nothing, even with equal numbers |
| legacy count differs, or an expected number not above its baseline | diverged |
| c above the expected number in either channel | ambiguous: the board took something not numbered by this expected state; board maximum |
| c below the expected number in either channel | pending |
| both numbers reached, fingerprint among the expected ones, levels, Manual and legacy count equal | confirmed |
| both numbers reached, anything else differs | diverged: needs a new request with new numbers |

An outstanding command leaves the reservation only when a report from the
same boot **and session** shows a number at or above its own in its
channel. When the session is lost, its outstanding commands are dropped
only because the report that shows the new session is the board's account
of all of them (5.2, rule 5); the board stays at its maximum until a
session is owned again. A matching
fingerprint alone releases nothing.

### 8.2 Unknown boards and recovering from over budget

A board is **unknown** when it has no established boot (5.1: including while
a candidate boot awaits its probe), no session owned on it (5.2), no valid
report from its current boot,
its report is invalid, its entities are disabled, its report is ambiguous,
or a legacy action diverged it. An unknown board is reserved at its maximum: strand limit times
strands, 9.10 A for 1A or 1B and 5.25 A for rack 2. An offline board keeps
everything reserved, indefinitely.

After a Home Assistant restart with every board unknown that is 23.45 A,
over a 14 A budget. A smaller reservation is less uncertainty, not less
current, so recovery is decided on what each board **may actually draw**.

Current has two parts. **Standing current**, 1 mA per LED whether lit or
not, is always reserved: 0.518 A for 1A, 0.518 A for 1B, 0.280 A for rack 2,
1.316 A together. A report of an all-dark picture does not show that the LED
rail is off (the relay stays on 2 s after dark, and a board may have no
relay), so 0.0.48 never releases it, with or without a relay. **Illumination
current** is the rest; all dark is 0. For each board the integration keeps
the lowest and highest illumination over every state the board may be in
(observed, outstanding, or anything at all while unknown, which includes
dark). A command taking a board to new states is admitted when either

* the worst case fits: all standing current, plus the other boards'
  illumination highs, plus the larger of this board's old and new highs, is
  within budget (until confirmed, the board may still show its old states),
  or
* it is a provable decrease in illumination: its new states light no more
  than the dimmest state the board may be in now, so whatever it actually
  shows, nothing rises.

Example: 1A and 1B may light 6 A each; rack 2 is unknown (0-4.97 A
illumination, its 5.25 A maximum less 0.28 A standing). Rack 2's desired 4 A
picture could make 1.316 + 12 + 4.97 A: refused, although its reservation
would fall. The universal recovery step for an unknown board under automatic
control is an **all-dark** `paint_v2` (replace true, current levels): it
lights nothing, so it is always a provable decrease. Once the board confirms
dark its illumination range is 0-0 (its 0.28 A standing current stays
reserved) and the desired picture is admitted as soon as 1.316 A plus every
illumination high fits: not while 1A and 1B may light 12 A together. A board under Manual
control is not reset (dark would end Manual): it keeps its maximum until its
own report and the Manual rules settle it. (`admissible` and `reserved_total` in the
reference model.)

### 8.2.1 Admission and settlement, step by step

`board_power.BoardPower` is the controller (pure; Home Assistant wiring
follows). Per board it keeps the newest report of the session it owns and
the commands sent in that session that no report has covered.

* **Range.** Every state the board may be in (the reported picture and
  levels, each outstanding command's, a hold running out) is costed on the
  board's own rows, each row at most the strand limit, as the firmware draws
  it (`compose_cells`): a lit locator blacks out every other bin, so a state
  with a locator lights its bin alone - and nothing at all on the other half
  of rack 1 - and the picture under it is a separate state (the hold may
  end). The upper bound takes the locator's bin at full, the lower bound at
  the breath's floor (`locate_pulse_floor_pct`, 20 %). The range is the most
  per row over all states (high) and the least total of any state (low),
  standing current aside.
* **Feed end.** A bin's LEDs are counted as the firmware's `bin_first_led`
  counts them, from the column DIN enters at (`din_column`): a bin is 5.7
  LEDs, so which bins get 5 depends on the end. Rack 1 (1A, 1B) is fed from
  bin 1 (columns 2, 5, 9, 12 have 5 LEDs); rack 2 from bin 7, mirrored
  first, so in logical order its bins have 6, 6, 5, 6, 6, 5, 6. A board's
  `din_column` comes from its own report (the `h` field, trusted only from
  a fresh report, 8.4/8.5), never inferred from a rack's Location name. When it is not known, each row costs the dearer of its two
  orientations for the upper bound and the cheaper for the lower (a located
  bin at its dearer and its cheaper count). The 0.0.47 planner (`power`)
  takes the same feeds and, without them, the same conservative rule. The
  test model checks every column's count against the firmware's C++
  mapping for all three boards.
* **Fingerprints.** The
  reported picture is costed from its fingerprint, which this run knows for
  every picture it asks for or sends; an unknown fingerprint is an unknown
  board.
* **Unknown = maximum.** No established boot, a candidate boot, no owned
  session, no report in it, a legacy action since (delivery `unconfirmed`),
  numbers this run never sent, an unknown fingerprint, or Manual control it
  did not see start.
* **Admission.** A command's destination is what the board shows once it
  lands (exact for a replace paint and a locate). It goes if the worst case
  fits (all standing current + the other boards' highs + max(old high, new
  high) within budget), or if it is a provable decrease (destination high
  at most the current low). While any board is contested only decreases go,
  on every board. A retry is a new decision and is admitted the same way:
  while contested, or while the reservations leave no room for it (over
  budget after an outside action, say), a retry that would not be a
  decrease waits, its command still outstanding and reserved, and goes once
  it is admitted. A command decided before the controller knew of an
  outside action may still land after it; what it decides once it knows is
  only what fits or a provable decrease. The test model checks each such
  decision on its own, against what the board actually draws. Each board gets at most one new command per step, and the
  ranges are updated before the next board is decided, so 1A, 1B and rack 2
  never spend the same room twice.
* **Dark.** A change that is refused goes through an all-dark replace paint
  when the board is unknown, or - not while contested, when the picture
  could not follow anyway - when the destination would fit from dark (the
  transition, not the result, was too much).
* **Settlement.** A command leaves the range only when a report of the same
  boot and session shows its numbers reached in both its channels. A
  channel whose newest number is reached with other content (a later
  command in the channel overtook a lost one) is asked again with new
  numbers. Resent once after 5 s with the same numbers; still uncovered 10 s
  later, asked again with new numbers. An offline board is sent nothing and
  keeps its range.
* **Sessions.** A lost session clears the board (maximum, outstanding and
  retries dropped). In a newly owned session the asked picture and levels
  are sent again; `delivery` is `confirmed` only when a picture and levels
  sent in this session are reported with exactly the asked content, so an
  open never confirms.
* **Manual control.** Manual(True) always goes (it lights nothing new). Its
  frozen rows are everything the board may draw until it lands, every
  command sent meanwhile included; they stay reserved while Manual control
  may be on. A board found under Manual control in a new session is unknown.

`tests/test_board_power_model.py` checks it against its own copy of the
firmware's rendering (palette, `scale_colour`, `compose_cells`, the pulse
floor, the strand limit, each board's feed end as its YAML sets it), not against `board_power`'s costing, and drives it
against three `BoardModel`s on
a network that loses, delays and reorders both ways, with boards going
offline and rebooting, Home Assistant restarting while the old run's
commands are still on their way, legacy actions and an older-firmware rack
2. After every single delivery, tick and step, each board's actual draw,
both ends of its breath, is within its range (the low end excepted only
while a change is unknown to the controller: an outside legacy action not yet
reported, a restart not yet seen), and the total within the budget (14 A,
or one near the 1.9 A floor, less any external reservation). After an
outside legacy action the total may only fall until the controller has
reconciled the board, then the budget holds again: while the total is over
budget, no board whose outside action is still unreported may draw more than
it did at the previous check (it may only fall, never fall and rise again). Once the network is quiet
every board shows what it is asked and says `confirmed` (or, left under
Manual control, says so); a plan that cannot fit must leave the controller
quiet rather than looping.

### 8.3 Older firmware

A board without the Display state sensor (0.0.47 firmware) gets the legacy
actions as in 0.0.47 and its delivery is `unconfirmed`, settled by the 2 s
schedule as before, clearly marked so. What is sent is kept as ordered
operations, each with every state it may leave (a locate: the picture, and
the bin over it). Reserved: the newest operation whose two seconds have
passed and every one after it - ordered by sending, not by timestamp, so
operations sent in the same instant settle to the later. Before this run's
first action the board counts at its maximum; while it is offline,
everything sent; when it is back, everything sent before (and dark, in case
it restarted) becomes one operation and the last request is sent again right
after it, so two seconds later only that resend is reserved; a levels
change applies to the states the newest operation left; under Manual
control, everything sent. The schedule assumes each
action lands, in order, within two seconds - not proven, which is why it is
never `confirmed`. Its states are costed with the board's feed end like
any other board's.

A legacy rack is one logical spec, but its boards receive each call on
their own (rack 1: 1A and 1B), so between two operations any row can show
either operation's state. Admission is therefore row by row (Gustav's
review of 888e0d7, P1): an operation is admitted when every row's highest
draw over the new states is within that row's lowest draw over everything
still reserved (a provable decrease), or else - not contested - when
standing + external + the other boards + the rack's reserved range over
everything still reserved *and* the new states, taken as the per-row union
(each row at its highest), fits the budget. Otherwise it waits and the rack
first goes dim or dark. The low side of the reserved range is likewise the
sum of each row's own lowest, never the whole rack's lowest state. Moving
light from 1B to 1A at 25 % white (9.116 A at either end, 16.917 A if 1A
lands first) so goes dark first.

### 8.4 Discovery, identity and topology

Phase 3 (`board_topology.py`, pure; `board_directory.py`, the Home Assistant
side). The power controller does not read it yet; phase 4 will.

**Discovery.** A board is a device in Home Assistant's device registry whose
manufacturer and model are the ESPHome project name (`guvhas.cellartracker`),
the same test as the firmware check. Its Display state entity is the
`sensor` entity of platform `esphome` on that device whose unique id is the
firmware's `Display state` text sensor in one of the formats aioesphomeapi's
`build_device_unique_id` makes (Home Assistant 2026.8 and 2026.12 use v3):

| Version | Unique id |
|---|---|
| v1 | `<mac>-text_sensor-display_state` |
| v2 | `<mac>-text_sensor-Display state` |
| v3 | `<mac>/0/text_sensor/Display state` |

Type and name must match whole; an entity of a sub-device (`@<id>` in v1/v2,
a device id other than 0 in v3) is not the board's, and where the device has
a MAC the unique id must carry the same one. Several matching entities make
the board **ambiguous** (unknown, with an issue). Renaming the device, the
entity or its entity id changes nothing. The directory re-classifies on
every device and entity registry change and on state changes of the Display
state entities only.

**Identity.** A board's key is `mac:<lower-case MAC>` from the device's
connections, else `device:<device id>`. Each record also keeps the device id
it was last seen as. The only automatic promotion is `device:<id>` to
`mac:<address>` when that device gains a MAC: the record moves in the same
step, so no phantom missing board or overlap appears. A device whose MAC
changes to another MAC is another physical board: the old record stays
(missing, until forgotten) and the new key earns its own placement through a
fresh report. Records are never merged by name or by matching rows.

**Capability**, in order of evidence:

1. a Display state entity exists (enabled or not, or ambiguous): reporting;
2. else a **readable** firmware version: older than 0.0.48 is legacy, 0.0.48
   or newer is reporting (its entity not created yet);
3. else (no version, or one that cannot be read, such as `0.0.48-dev`) the
   last-known capability; a board never seen is reporting.

Legacy therefore needs the board's own readable evidence (old firmware and
no entity). Missing evidence is never evidence of legacy.

**Trusted placement.** A board's placement (Location, first row, row count,
rack rows, columns) is what the reservations will use, so it is trusted,
not merely observed:

| Placement | Source |
|---|---|
| observed | the report on show (the entity's state), any boot |
| candidate | an observed placement that differs from the trusted one |
| trusted | changed only by a report the boot-freshness tracker vouches for (section 5: the report of an established boot), and only if the LED racks option accepts its Location and size. The board's strand limit and feed column (`h` field) are trusted the same way, with the placement: a report whose `h` differs from the trusted one is unverified. A record stored before the `h` field has none trusted |
| persisted | the trusted placement; storage holds nothing else |

`async_board_report_fresh(hass, key, report)` is the interface: phase 4's
tracker calls it with each newest report of an established boot. A
relocation commits there, atomically, and is then stored. A report that
places a board elsewhere but is not vouched for (a delayed report from
another boot, say) leaves the board **unverified** at its trusted placement:
its trusted rows stay its own and unknown, storage is untouched, and no
overlap is raised on the rack it claims. Wrong dimensions or an unknown
Location never move a board either, whatever rack the report names.

A trusted placement counts only while the LED racks option still accepts
it: its Location is a configured rack with the same rows and columns, and
its rows fit. After a rack is renamed, removed or resized, the record keeps
the old placement (history, diagnostics, Repairs text) but the board places
nothing: it is unplaced (below), whether it is present or missing, until a
fresh report places it again or the option is put back.

**Board status.**

| Status | When | Rows |
|---|---|---|
| reporting | valid report whose placement is the trusted one | trusted rows |
| legacy | rule 2 says older than 0.0.48 | none: its rack settles as 0.0.47 |
| unverified | valid report placing it elsewhere, not vouched for; or its trusted placement while a doubt stands (8.5) | trusted rows, unknown |
| unavailable | reporting, but no entity, no state, `unavailable` or `unknown` | trusted rows, unknown |
| disabled | the device or the Display state entity is disabled | trusted rows, unknown |
| ambiguous | more than one entity matches | trusted rows, unknown |
| invalid | the report does not parse (reason from the parser) | trusted rows, unknown |
| unknown_location | the reported Location is not in the LED racks option | trusted rows, unknown |
| wrong_dimensions | the reported rack size differs from the option | trusted rows, unknown |
| missing | a known reporting board no longer in the device registry | trusted rows, unknown |

**Unplaced boards.** A reporting board that is not `reporting` and has no
trusted placement the racks option accepts is **unplaced** (`Directory.unplaced`): it could be any
rack's board. How it is reserved is section 8.5's one accounting rule:
never from what an unverified report claims.
`Directory.topology_complete` is true only with the stored records read
(`history_complete`), no unplaced board and no unknown rack.

**Rack mode.** Per rack in the LED racks option:

* **legacy**: no board is trusted to be in this rack, **no board is
  unplaced and the stored records were read**: it settles by the 2 s schedule as in 0.0.47, marked
  unconfirmed. An installation of genuinely legacy boards therefore stays
  legacy, while one still being discovered does not;
* **confirmed**: every row is claimed by exactly one reporting board;
* **unknown**: any row unclaimed, claimed twice or held by a board that is
  not reporting, or no member while a board is unplaced or the records are
  unread.

So removing or disabling 1B while 1A stays online leaves Rack 1 **unknown**
with rows H-N reserved, and a first start with no Display state entities yet
leaves every rack unknown, never legacy.

**Persistence.** For every board ever seen the directory stores its name,
device id, capability and trusted placement. Nothing about sessions or
sequence numbers is stored (5.2).

Home Assistant's `Store` cannot be taken at its word (helpers/storage.py,
2026.8 and 2026.12): `async_save` catches `WriteError` and
`SerializationError`, logs them and returns normally, and while Home
Assistant stops it only queues the data; a file that is not valid JSON is
moved aside (`<key>.corrupt.<time>`), a persistent `homeassistant` Repairs
issue `storage_corruption_<key>_<time>` is raised and the load returns None,
the same as a store never written. So the records go through
`board_store.VerifiedStore`:

* two copies, `.storage/cellar_tracker.boards` and
  `.storage/cellar_tracker.boards_mirror`, each holding
  `{"generation": n, "lost": bool, "boards": {...}}`;
* a write takes the next generation (never reused, even after a failure),
  saves each copy and **reads it back through a second Store instance**
  (a Store answers a load with its own pending data before the file); it is
  durable only when both read back exactly what was written. Nothing is
  acknowledged while Home Assistant is stopping, including when the stop
  begins between the two copies. Anything else (a swallowed error, a queued
  write, an exception) leaves it dirty and retried after 10 s, doubling to
  300 s;
* once a write has started, nothing counts as durable until a later write
  is read back from both copies: one copy may hold the new state and the
  other the old, so even a return to the state that was durable before
  (A, then B half written, then A) is written again;
* every stored record is validated field by field (types, capability, a
  placement whole or absent); a payload of the wrong shape or with any
  unusable record is **damaged**.

On load the two copies are judged together:

| Copies | History | What happens |
|---|---|---|
| none, and no corruption issue for either key | complete: a first installation | normal start |
| at least one valid, none damaged with a newer generation | complete, from the newest valid generation | the other copy is rewritten if absent, behind, damaged or corrupt |
| a valid copy and a damaged copy of a newer generation | lost (`damaged`) | the newer write may hold boards the valid copy never saw: its valid records are kept, not trusted as whole |
| a load raised | unreadable | no writes, `forget_board` refused, the load retried 10 s doubling to 300 s; then reconciled |
| none valid, one damaged | lost (`damaged`) | the valid records of the newest damaged copy are kept, not trusted as whole |
| none, and Home Assistant reported one corrupt | lost (`corrupt`) | nothing to salvage |
| the newest valid copy says `lost` | lost (`earlier`) | a loss stays recorded across restarts |

While the history is not complete (`Directory.history_complete` false),
the topology is incomplete, no rack settles as legacy and `forget_board` is
refused, so every board that might exist keeps its maximum. A lost history
is written back with `lost: true` (writes only add to it) and raises
`board_history_lost_store`; it ends only when the person restores both
copies from the same backup (one copy alone loses to the newer `lost` one) or calls `cellar_tracker.accept_board_history`,
which accepts what is known now as whole. The directory signals
`SIGNAL_BOARDS` whenever boards, racks, unplaced boards **or
`history_complete`** change, so a controller learns of a recovery at once.

Writes are ordered across reloads:

* one lock, kept for Home Assistant's run, serializes reads and writes;
  each write takes its snapshot inside it, so the newest state lands last;
* unload hands a dirty (or not yet reconciled) state, and what it knew of
  the history, to the next directory and queues a last write; a write
  clears the handover only if it wrote exactly the state handed over, so an
  older snapshot finishing late cannot drop it; a directory that is no
  longer the store's owner never writes;
* `cellar_tracker.forget_board` (only a missing board, only with complete
  history) awaits its verified write and fails with an error if it is not
  durable; the board stays forgotten in memory and the write is retried.

A change not yet durable when Home Assistant stops is not queued for the
final write by the directory; at the next start the store holds the last
acknowledged state, which is conservative: a relocation not saved is
re-established from the next fresh report, a forget not saved brings the
board back as missing.

**Repairs**, each created and deleted by the directory as the condition
starts and ends, all deleted at unload:

| Issue id | Condition |
|---|---|
| `board_missing_<key>` | a known reporting board left the device registry |
| `board_reporting_disabled_<key>` | its device or Display state entity is disabled |
| `board_display_state_ambiguous_<key>` | several entities match its Display state |
| `board_invalid_report_<key>` | its report does not parse |
| `board_unknown_location_<key>` | its Location is not in the LED racks option |
| `board_wrong_dimensions_<key>` | its rack size disagrees with the option |
| `board_unplaced_<key>` | unplaced (unavailable or unverified) 300 s after setup |
| `board_history_lost_store` | the stored records were lost or damaged, until restored or accepted |
| `board_session_contested_<key>` | another controller keeps opening sessions on the board (5.2), until it is held 10 minutes; raised by the session tracker, not the directory |
| `rack_rows_overlap_<rack>` | two boards claim the same rows (duplicates included) |
| `rack_rows_missing_<rack>` | rows of a rack with members that no board claims |

**Lifecycle.** The directory is set up with the config entry, after the
firmware check. Its unload removes its three listeners and the start-up
grace timer, cancels pending write and read retries, hands over unsaved state, removes its
entry in `hass.data` and deletes its issues; a reload starts afresh.

### 8.5 The controller in Home Assistant (stage 4A)

`board_link.BoardLink` connects the controller (8.2.1) to the directory
(8.4). It observes only: **nothing is sent to a board** until stage 4B. The
probes and opens that fall due go to an injected sender, which only the
tests connect, so in Home Assistant no boot is established yet.

* **Boards.** Each directory change (`SIGNAL_BOARDS`) reconfigures the
  controller (`BoardPower.reconfigure`).
* **One accounting rule.** What is reserved is the sum of:
  1. each reporting board with a trusted placement on a current rack whose
     status is `reporting` or offline (unavailable, disabled, missing): a
     spec of its rows, costed as 8.2.1 says, with its trusted strand limit
     and feed column (8.4: only a fresh report's `h` field makes them
     trusted). An unknown limit costs a strand at full white with standing
     current (61 mA per LED) at the most, and at its standing current alone
     at the least - its real limit may cut everything lit - so no change is
     taken for a provable decrease on the strength of it. An unknown feed
     column costs either end (the dearer for the most, the cheaper for the
     least);
  2. each rack the directory settles as legacy: one legacy spec over all its
     rows at full white (older firmware reports no limit), reachable only
     as the availability rule below says;
  3. every other rack row no spec covers: full white (a board not yet
     discovered, or unplaced, may drive it);
  4. each unplaced reporting board, and each placed one whose status is
     anything else (invalid, ambiguous, unknown location, wrong dimensions,
     unverified: what it shows disagrees with what is trusted, so its
     trusted limits may be obsolete, as after a reflash), on its own: the
     largest board maximum -
     full white on every row of the largest current rack, or of the rack
     its trusted history names if that is larger. Never anything a report
     not vouched for claims, so no delayed report lowers it.
  Rows of an unplaced board's own rack are counted in both 3 and 4: an
  overestimate, never an underestimate. 3 and 4 are `external_a`.
  From 0.0.49, a rack whose **Boards installed** switch is off
  (`rack_installed`) has neither a legacy spec (2) nor uncovered rows (3),
  and is not driven (`driver` `not_installed`), unless a reporting board
  places itself on it: such a board is there, so the rack counts as
  installed. A legacy spec stays at full white whatever the boards'
  release: `strand_max_current_ma` is a substitution, so only a report
  proves a limit.
  The switches are saved through VerifiedStore
  (`cellar_tracker.rack_boards` + `_mirror`, generation-numbered, each
  copy read back). A save that does not read back is retried (10 s
  doubling to 300 s) and raises Repairs `rack_boards_not_saved` until it
  lands. A copy that is missing or behind is written again at setup the
  same way. A file that cannot be read at all marks nothing (every rack
  installed, so held at its maximum), raises `rack_boards_lost`, is never
  written over, and is read again (10 s doubling to 300 s, and at every
  reload); once read, its own generation and marks come back, with any
  choice the person made meanwhile on top, and the issue clears. A lost or
  damaged file marks nothing too and keeps `rack_boards_lost` until the
  person makes a choice that is saved: a reload alone writes nothing.
  Reads that recover the store and every write share one lock, and a
  read is done only while the store is still unread: a read retry and a
  reload that overlap recover once, so a late read can never put an older
  store back over a newer choice.
  Memory follows the switch at once either way.
  The switch holds on both paths: with no rack board known (the 0.0.47
  path) `rack_driver` answers `not_installed` and the rack takes no share
  and gets no paint event; the link drives as soon as it names a driver
  for any configured rack, whatever the LED racks option lists first.
* **Reconfiguring** keeps everything of a board whose spec is unchanged. A
  changed spec starts the board unknown (maximum), keeping its boot and
  session. A board no longer listed (forgotten, or its rack gone) is dropped
  with its boot and session, and is established and opened afresh if it
  comes back.
* **Trust.** A placed board is costed from its reports only while its
  status is `reporting` (its report matches the trusted placement and
  limits) and nothing has put its hardware in doubt. Offline (unavailable,
  disabled, missing) it keeps its range.
  Invalid, ambiguous, unknown location, wrong dimensions or unverified, it
  leaves the controller at once (an invalid report within that same state
  change) and is reserved as rule 4 says; its boot and session are
  forgotten, so only a fresh probe, a new open and reports in that session
  bring it back - with its new limits trusted only then. A limit that
  reaches the controller below a strand's standing current anyway is
  costed as the standing current: no reservation is ever negative.
* **Doubt.** Once a board has been invalid, ambiguous, at an unknown
  location, of the wrong dimensions or unverified, its record is marked
  `suspect` (stored with the placement). The mark outlives the board going
  unavailable, disabled or missing, a reload or restart, and a delayed report
  that matches the old placement and limits: while it is set the board is
  reserved as rule 4 says and a `reporting` status shows as `unverified`.
  Only a report the freshness tracker vouches for after the doubt arose
  clears it, and that report's limits are the ones trusted. When stored
  records that could not be read at start-up are read later, a board that
  this run placed by no vouched report keeps its stored placement in doubt
  if either the stored record or this run's is; one this run placed by a
  vouched report keeps that. A board that only went offline is never
  marked: it keeps its range.
* **Reports.** Each Display state change of a board whose status is
  `reporting` or `unverified` goes to the controller, placed or not: boot
  freshness, then the session. A lost session puts the board at its maximum
  within that state change. A report the freshness tracker establishes as
  the board's newest goes to the directory (`async_board_report_fresh`), the
  only way a placement and its limits are trusted. Only those boards are
  probed and opened.
* **Availability.** A board the directory sees as unavailable, disabled or
  missing, or whose state turns quiet, is offline: nothing is sent to it and
  it keeps its range. A disabled or missing board's cached state is never
  read, so it cannot become reachable until it is enabled again. Removing a
  board from Home Assistant never drops it; only `forget_board` does.
* **Older firmware (stage 4B).** A legacy rack is reachable only while
  every board of older firmware the directory knows (present or not) is
  present, enabled and connected: at least one of its device's enabled
  ESPHome entities holds a live state - not `unavailable`, not `unknown`,
  and not a state Home Assistant restored at start-up before ESPHome had
  the board. Another integration's entity on the device is no evidence. With no older board
  known it is not reachable either. Which rack an older board drives is not
  known - it reports nothing, and nothing is inferred from its name - so
  one older board that cannot be reached makes every legacy rack
  unreachable. Unreachable, a legacy rack keeps everything its schedule
  holds and is sent nothing; once reachable again it is restamped and sent
  what is asked (8.3). The link follows the registries itself, so an older
  board disabled or given other entities counts at once.
* **Lifecycle.** One link per config entry, registered after the directory
  so it unloads first. A second setup closes the first. Unload removes its
  listeners and its one-second timer and deletes its Repairs issues; every
  callback of a closed link does nothing.

### 8.6 Sending (stage 4B)

Gustav approved the direct calls and the mapping on 2026-12-17 (17:50Z,
17:51Z). The older-rack sends and their confirmations below are for his
review.

**Event loop.** Every dispatcher target, bus listener, event filter and
timer the integration registers is a coroutine function or marked
`@callback`: Home Assistant runs any other plain function as an executor job
on a worker thread. The test stubs refuse any other registration, and CI
checks the `SIGNAL_BOARD_LINK` listener against the real Home Assistant core
(`tests/real_ha/check_event_loop_targets.py`).

**Setup order.** Who owns the racks is settled before anything is worked
out or shown (Gustav's re-review of 62c7916, P1): lighting settings, the
board directory (its store read), the board link, then `rack_power` (the
first rebalance) and only then the entity platforms (the grid sensors and
their `driver`). Unloading runs the other way. Whenever the link
reconfigures from the directory (ownership, topology, the external
reservation) it signals `rack_power`, which works the racks out again and
has the grid sensors republish when a rack's driver changed.

**Estimated current.** While the controller drives the racks, the LED racks
current sensor shows its reservation (`BoardPower.reserved_a`: standing
current, every board's highest, everything held for boards and rows it
cannot see), updated whenever it moves. `estimate_complete` is false under
Manual control, while any board's delivery is not confirmed (older firmware
never is; attribute `uncertain_racks`), or while anything is held for boards
not seen (attribute `unseen_a`).

**Who decides.** Once the link is up, `BoardPower` is the only admission for
every board it has a spec for (0.0.48 boards and legacy racks). `rack_power`
keeps working out what each rack is asked for - picture, locator, Manual
control, and the effective levels (one common factor within the budget) - and
hands each rack to the controller as a `Want`. It no longer sends anything
itself for a rack the controller drives; its 0.0.47 path stays only for an
installation with no rack board known at all, *and* whose board history was
read completely. With history unreadable, lost or not yet loaded (or
ESPHome still registering its devices), the controller drives and every
rack board it cannot see is reserved at the largest board's maximum
(8.5), so a pending lighting request waits instead of going out unchecked
(Gustav's review of 888e0d7, P1).

**0.0.48 boards: the integration calls the board.** Each command
`BoardPower.step` returns goes to the board's own ESPHome action,
`esphome.<node>_<action>` (`board_dispatch.action_call`: `paint_v2`,
`locate_v2`, `levels_v2`, `manual_v2`, `probe_v2`, `open_v2`). `<node>` is the
ESPHome node name Home Assistant's ESPHome integration stores with the
board's config entry (`device_name`, dashes as underscores), never the
device's display name. Each board has its own queue (a slow board holds up
no other); per board the calls go one at a time, in the order decided.
Right before each call the queued command is checked again and dropped,
not sent, when the link has closed, the board is not reachable, it no
longer targets the board's established boot and owned session, or it is
superseded on every channel it carries (a newer picture number and a newer
levels number were decided since: the board would ignore it, 4.2). So an
all-dark paint (Lights off) queued behind obsolete pictures goes next, while
a picture still needed goes even if its levels were superseded. A locate
goes with the hold it has left at that moment, and not at all if its hold
ran out in the queue: a hold is never restarted by waiting. A probe or an
open goes only while it is still the current attempt - its boot and nonce
are the ones the report tracker or session tracker is waiting on - and an
obsolete one is dropped. A call that cannot be made (no such action,
the board unreachable, an exception) changes nothing the
controller holds: the command stays outstanding and reserved until a report
covers it, and the ordinary retry and recovery (section 6) send it again.
A call that does not return within 10 s is abandoned the same way: its
outcome is unknown, so what it may light stays reserved, but the board's
queue moves on. A board's queue holds at most 16 commands: past that the
ones no longer current go first, then the oldest; the newest is always
kept, and every drop is counted (a dropped command stays reserved like a
failed one). The dispatcher remembers only its last 64 calls.
Sequenced commands are sent only in a session this run owns on an
established boot; probes and opens are what establish them.

**Older boards: sends, made by the paint blueprint and confirmed.** The
integration cannot tell which older board sits on which rack (0.0.47
firmware reports nothing), so a rack of older boards is still sent to by its
paint automation, which lists the rack's boards. What it sends is the
controller's alone:

- Each step's actions for the rack (8.3: `replace_rack_levels` with
  `light_bin` for a locator, `set_levels`, `set_manual_control`) are one
  *send*, numbered, fired as one `cellartracker_rack_send` event: `location`,
  `op` and `actions`, each `{action, data}` with exactly the variables the
  board YAMLs declare (`board_dispatch.legacy_call`).
- The blueprint makes every call, on every board of the rack, in order,
  with no `continue_on_error`; once all were made it fires
  `cellartracker_rack_sent` (`location`, `op`). A call that fails stops the
  run there and nothing is confirmed.
- A send's two seconds (8.3) start at its confirmation, never at the event:
  an unconfirmed send never settles, so a queued event, a missing or
  disabled automation, a call that failed or a blueprint too old to confirm
  leave everything the send may have lit reserved, beside what the rack
  showed before. Under FIFO a confirmed send settles over every send before
  it.
- One send at a time per rack (the automation runs in parallel mode, and a
  second send's calls could land between the first's). An unconfirmed send
  is sent again with a new number after 10 s, then 20, 40 and 60 s (cap);
  a confirmation puts the wait back to 10 s. Lights off does not wait:
  an all-dark send goes at once while an earlier send waits for its
  confirmation, with a new number (the earlier run stops at its next
  call), and everything the earlier send may light stays reserved until
  the dark send has settled (Gustav's re-review of 62c7916).
- Manual control is numbered and delivered on its own schedule: sent
  again with a new number after 10, 20, 40 and 60 s until a confirmation
  of any of its latest eight numbers says a run reached every board (a
  run that called 1A and failed on 1B confirms nothing). Its confirmation
  releases nothing: while it may hold, everything sent stays reserved. It
  counts as waiting for `rack_sends_unconfirmed`; going back to Automatic
  drops it (the picture sent ends it). A reconnect delivers it again at
  once, and no confirmation of a Manual send from before the reconnect
  counts for it (Gustav's re-review of 7d0895e).
- A send sent before Manual control is superseded by it (its blueprint run
  stopped and will never confirm it): leaving Manual - Lights off or any
  picture - goes at once with a new number instead of waiting for that
  send's retry, even when the superseded send was itself dark. Everything
  sent stays reserved until the new send has settled. Such a superseded
  send is no longer waited for (it will never be confirmed), so it raises
  no `rack_sends_unconfirmed` on its own; an unconfirmed Manual send still
  does (Gustav's re-review of dbda525).
- An unconfirmed schedule stays bounded: past 32 operations the two oldest
  become one, with every state either may leave (past 64 states: anything
  at all), settling no earlier than either and answering to the newer
  number.
- The grid sensor names the newest send (attribute `send`). Right before
  each of its calls the blueprint checks that its run's number is still
  that one and stops otherwise, so a run held up (a slow board, a stalled
  call) makes no call after a newer send - a Lights off, a Manual change,
  a resend - went out. A call already in flight when the newer send goes
  out can still land; that is why everything an unconfirmed send may light
  stays reserved until a later send is confirmed (FIFO), and a superseded
  send never settles anything itself.
- Each run numbers its sends from a random start, so a confirmation the
  blueprint sends for the run before a reload matches nothing. A
  confirmation that is malformed, for a number this run did not give or for
  a rack it does not send to, settles nothing (anyone can fire an event).
- A timed locator's hold goes with its send: once confirmation + 2 s + the
  hold have passed, the located bin is no longer reserved (the board ended
  it itself). Manual control freezes a located bin past its hold, so holds
  sent before Manual control no longer end anything.
- On such a rack the grid sensor's `picture`, `locator` and `levels` are
  what the controller last sent (dark at 1 % before its first send): an
  older paint blueprint that still repaints them can only repeat a send
  that was admitted.

**No second sender.** The grid sensor says who sends to the rack (attribute
`driver`): `boards` - the integration calls the rack's 0.0.48 boards, and
the paint blueprint sends nothing from any trigger (no paint, levels,
reconnect or sync repaint); `events` - a rack of older boards, and the
blueprint makes only the controller's sends; `blueprint` (or none, before
0.0.48) - everything as in 0.0.47. The blueprint has to be re-imported with
0.0.48.

**Upgrade combinations** (Gustav, 17:51Z):

| Integration | Firmware | Paint blueprint | What sends |
|---|---|---|---|
| 0.0.48 | 0.0.48 | 0.0.48 | the integration only (`driver: boards`) |
| 0.0.48 | older | 0.0.48 | the blueprint, only the controller's confirmed sends (`driver: events`) |
| 0.0.48 | 0.0.48 | older | the integration, and the old blueprint too - raised in Repairs, not silent (below) |
| 0.0.48 | mixed in a rack | 0.0.48 | the integration to the 0.0.48 board; the older one's rows held at full white (8.5) - see below |
| 0.0.48 | unavailable | any | nothing; every reservation kept (8.5) |

*Mixed in a rack* is safe but not usable: with 1A upgraded and 1B still
older, 1B's seven rows have no owner the integration can confirm, so they
are reserved at full white, 7 x 74 x 61 mA = 31.598 A, far over the 14 A
budget, and every increase on every rack waits. Upgrade all three boards
before activating the 0.0.48 integration (Gustav approved this
conservative handling in his review of 888e0d7).

An older blueprint cannot be stopped from Home Assistant, so it is found
and raised instead:

- `paint_blueprint_outdated`: a paint blueprint copy under
  `blueprints/automation` without the 0.0.48 send branch that an automation
  uses, while any rack has a driver (checked when the link starts, when
  automations reload and hourly).
- `board_outside_actions`: a 0.0.48 board the controller drives reported
  an action it did not send (the `x` count, 7); shown until 10 minutes pass
  without another. The controller already reserves everything such a board
  may show until it confirms a new picture and levels (8.1).
- `rack_sends_unconfirmed`: a send to a rack of older boards unconfirmed
  for a minute (no automation for the rack, one switched off, an older
  blueprint, an unreachable board).

**Lights off and decreases.** Lights off is an all-dark replace paint, a
provable decrease: it is admitted whatever is unknown or contested (8.2.1),
so the dashboard's Lights off always reaches every reachable board.

**Reload.** Closing the link stops its timer and listeners and drops every
queued call; a call already in flight finishes, and its report counts in
the next run only if that run established the boot and owns the session.

### 8.7 Diagnostics and the dashboard (stage 5)

Gustav approved this stage on 2026-12-17 (22:42Z) with his four decisions
(sensor on the ESPHome device, one per older rack, the 60 s Repairs issue,
chips always visible) and the amendments below, which are part of it.
It covers the rest of the 0.0.48 priorities: per-board diagnostics, detecting
missed or delayed commands (P2) and board health on the dashboard (P3).
Phase 7 (README, release notes, version bump) stays separate.

**1. The inventory.** Diagnostics are built from the board directory, every
board it knows - reporting, unverified, unplaced, suspect after a reflash,
offline, older - and enriched with what the controller holds where it holds
the board. A board the controller reserves outside its specs (unplaced,
suspect, not reporting) stays listed with that reservation. Per rack, the
rows no board covers and what they are reserved at are listed too, so the
shown current can be reconciled board by board:
`estimate = standing + each board's highest + uncovered rows + boards held
outside the controller`.

**2. A delivery sensor per board.** Each 0.0.48 board gets one diagnostic
enum sensor, *Delivery*, attached to the board's existing ESPHome device
(matched by its MAC; its unique id is the board's key, so renaming the
ESPHome device keeps the entity). States: `confirmed`, `pending`,
`unknown`, `unconfirmed`, `offline`. A board the controller does not hold
(unverified, unplaced, suspect) is `unknown` with the reason. Attributes:

- `rack`, `rows` (e.g. `A-G`), `firmware` (`reporting`), `status` (the
  directory's) and `reserved_a`;
- `pending_reason` while not confirmed - why, from the controller's own
  decision, not from elapsed time:
  - `awaiting_dispatch`: commands are queued and no call was made yet;
  - `awaiting_report`: calls were made and no report covers them yet;
  - `dispatch_failed`: the last call to the board could not be made, failed
    or timed out;
  - `awaiting_session`: the boot or session is not established yet;
  - `power_budget`: nothing outstanding, the change waits for room;
  - `contested`: nothing outstanding, increases are held (section 5.2);
  - `topology_incomplete`: the board is not placed, or its placement or
    limits are not trusted;
  - `awaiting_request`: nothing asked yet;
- `confirmed_picture`, `confirmed_levels` and `behind` (what it confirmed is
  not what is asked);
- `boot`, `session`;
- timestamps, never elapsed seconds (a healthy idle installation writes
  nothing): `last_report_at`, `last_confirmed_at`, `failing_since`,
  `last_failure_at`;
- `last_failure_reason` (`no_action`, `call_failed`, `timed_out`,
  `missed_report`, `dropped` from a full queue);
- `queued` and `queued_since` (copies handed to the dispatcher with no
  outcome yet, and since when the oldest waits: a stalled queue shows here,
  apart from failures) and `unanswered` (calls made, no report covering
  them yet). Queue membership is tracked apart from the reservations: a
  command dropped or failed before its call stays reserved and is queued
  nowhere (re-review of 58e9c4d). Each copy has its own enqueue time and
  leaves the queue exactly once: when its call starts, or when it is
  dropped or finds no action before it; a call that fails or times out
  after it started takes no other copy off (re-review of c9600dc);
- timing: `last_confirmation_ms`, `slowest_confirmation_ms`,
  `slow_confirmations` (over 5 s), each measured from the command's first
  actual call - a retry never restarts it. **Settlement is not delivery**
  (review of 09d111f, P2-2): a report with a newer number settles an older
  command's reservation, but a command that never had its call (superseded
  or run out in the queue) gets no timing; every queue drop - `dropped`,
  `superseded`, `expired` - is counted in the board's `dropped`, and only a
  full queue is a failure. A missed report counts from a call made, a
  failed call from the failure itself; a queued or dropped command is never
  blamed on the board. A dispatch failure belongs to its command: a call
  made for it, or a report settling it, resolves it, so a later request
  never inherits it; counters and the last failure stay as history
  (re-review of c9600dc);
- this run's counters: `sent`, `retried`, `dropped`, `timed_out`, `failed`,
  `legacy_actions`, `outside_actions`.

A rack of older boards cannot be told apart board by board, so it gets one
*Delivery* sensor per rack, on the integration's own device, `unconfirmed`
or `offline`, with `awaiting_since`, `last_send`, `last_confirmed`,
`next_resend_at`, `manual_delivery` and the counters that apply.

**3. Repairs.** `board_unconfirmed` (naming the boards) is raised for a
genuine delivery or communication failure only: an online board whose
commands went unanswered (`awaiting_report` past the 5 s retry, or
`dispatch_failed`) or whose session is not established while it reports -
including a new boot whose challenge goes unanswered while the previous
session is still held (review of 09d111f, P2-1; counted from the report of
the new boot) - continuously for 60 s counted from the **original**
failure - a retry never
restarts it. A board waiting for power (`power_budget`), held by contention
or not placed never raises it, however long. It clears itself when the board
confirms.

**4. Diagnostics download.** A `boards` section built by an explicit
allowlist: rack names and board identifiers are replaced by consistent
aliases (`rack_1`, `board_1`, ...), reports are exported as decoded fields
without the Location, and no MAC, device id, entity id or Location appears
anywhere (a test searches the whole serialized download).

**5. The lighting API and the dashboard.** `/api/cellartracker/lighting`
(open to every signed-in user, like the inventory) adds per rack a `boards`
list with each board's name, rows, delivery, pending reason, reservation,
last confirmation, retries and failure reason, the rack's uncovered rows,
and the controller's estimate and effective budget. Every rack card shows
one compact chip per board, readable without colour - *1A ✓*,
*Rack 2 · Waiting for power* - and its uncovered rows, and the card shows
the line *Estimated current · 11.8 / 14.0 A* against the effective budget.
Over the budget, or with an incomplete estimate, it reads *Reserved current*
(no measurement) with the full value and the actual reasons rack by rack:
a placement unconfirmed, waiting for a board, a board offline, older
firmware, uncovered rows and what they hold, Manual control, boards on no
rack, a lowered budget; a power wait is a consequence and is not listed
(review of 09d111f, P3-2). An overview dot is neutral while a board has not
confirmed. Tapping a chip shows its details.

Chip labels: a board covering the whole rack, or a rack of older boards,
is the rack's name; boards sharing a rack are its number and a letter for
the first row they cover, in row order, with uncovered rows keeping their
place - each position counted once - so 1B stays 1B while 1A is suspect,
offline or forgotten (review of 09d111f, P2-3). Boards that overlap are
told apart by name (numbered if the names collide too); each chip carries
a stable opaque id (a hash of the board key) by which the page keeps its
details open. Boards on no rack get a row of their own.

An older rack's diagnostics wait for, and show resends of, the same sends as
`awaiting()`: none that Manual control superseded (review of 09d111f,
P3-1); their reservations are unchanged. Elapsed times are worked out in the page.
Opening or refreshing the page sends nothing to any board.

**Acceptance** (Gustav, 22:42Z): Rack 2 power-limited for 10 minutes raises
nothing; a lost command with repeated retries raises after 60 s from the
original failure; a confirmation after 75 s clears it; 1B suspect after a
reflash stays listed with its reservation; mixed firmware on rack 1 shows
the uncovered rows and the incomplete estimate; a renamed ESPHome device
keeps the same entity; a reload duplicates no entity, listener or timer;
healthy boards idle for an hour write no state; the download leaks no
Location or full MAC; opening the dashboard repeatedly sends nothing.

## 9. Shared scenarios

`tests/board_protocol_vectors.txt` lists command scenarios (tab separated, the
format is in its header) with the verdict and exact report after steps. It
covers the acceptance table, a late brightness change, levels under a
locator, same-number retries, a retry of a lost locate, boot targeting and
reboot, bad commands, Manual control, legacy actions, probes (and a probe
after a reboot), a finite locator kept across later commands, and a rack 1
lower half; the common scenarios run on all three geometries (rack 2, 1A,
1B), with the bin grammar, each rack's last valid bin and the first bins past
its edges, and a locator on the other half of rack 1, and sessions: nothing taken before the
first open, an open starting both channels again and refusing the old
session, the same nonce opening a new session, a late open from an earlier
run, a locator's hold and identity across an open, Manual control across an
open, and a probe needing no session.
`run_scenarios` in the reference model reproduces it in
`tests/test_board_protocol.py`, and every board's `take_v2` (the C++ each
sequenced action decides with, lifted from the node YAML) reproduces it in
`tests/cpp/test_board_protocol.cpp`.
