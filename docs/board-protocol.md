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
* **Channels**: two independent sequence counters per board boot.
  * **pseq**, the picture channel: anything that changes what the board holds
    (grid, locator) or whether it is under Manual control.
  * **lseq**, the levels channel: overview %, locator %, Ambient colour.
* **Sequence number**: 1 to 2147483647 (2^31-1; ESPHome action ints are
  signed 32-bit). 0 means "nothing accepted yet" and is never sent.

## 2. The Display state report

Each board has one diagnostic text sensor, *Display state*:

```
v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0
```

| Field | Format | Meaning |
|---|---|---|
| `v1` | literal | Protocol version. Anything else is invalid. |
| `Rack 1` | 1-32 printable ASCII characters (space to `~`), no `\|`, no surrounding spaces | The `rack_location` substitution |
| `0.7.14.13` | four integers 0-255 | First row, row count, rack rows, rack columns. `first + count <= rack rows`, all counts at least 1 |
| `b8fa21c04` | `b` + 8 lower-case hex, not all zero | Boot id |
| `s184` | `s` + 0-4294967295 | Report counter: 0 for the first report of a boot, +1 per report |
| `c41.9` | `c` + pseq `.` lseq, each 0-2147483647 | Last accepted number per channel |
| `p3f9a21c0` | `p` + 8 lower-case hex | Picture fingerprint (section 3) |
| `l50.70.255.140.40` | five integers | Overview % (1-100), locator % (1-100), Ambient r, g, b (0-255, not all 0) |
| `m0` / `m1` | literal | Manual control off / on |
| `x0.0` | `x` + legacy `.` refused, each 0-4294967295 | Unsequenced (legacy) actions accepted this boot; sequenced commands refused this boot |
| `q0` | `q` + 0-2147483647 | The challenge of the last `probe_v2` this boot answered; 0 for none (section 5.1) |

At most 192 bytes; the longest possible report is 163 (the boards format it
into a 192-byte buffer). The report is ASCII throughout. A report failing any check is **invalid**: the board
counts as unknown (section 8) and a Repairs issue names it.

**When a board publishes**: once at boot (`s0`); after every sequenced
command addressed to it, whatever the verdict (applied, idempotent, ignored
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
<grid>|<bin or ->|<r>.<g>.<b>|<locator id or 0>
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
* `<locator id>`: the pseq of the `locate_v2` that lit it; 0 for a locator lit
  by legacy `light_bin`. A1 for 10 s (pseq 41) and A1 for 120 s (pseq 42)
  fingerprint differently.

A locator whose hold runs out on the board clears the bin: the fingerprint
changes once, then stays. So for a `locate_v2` with a hold, two fingerprints
are expected for its pseq: with the locator and, after the hold, without.

## 4. Sequenced actions

All four carry `boot` (the target boot id, 8 hex digits as a string) and are
additive: every existing action stays as it is (section 7).

| Action | Arguments | Channels |
|---|---|---|
| `paint_v2` | boot, pseq, lseq, grid, replace, level, locate_level, ambient_r/g/b | picture + levels |
| `locate_v2` | boot, pseq, lseq, grid (the picture under the locator), bin, r, g, b, seconds, level, locate_level, ambient_r/g/b | picture + levels |
| `levels_v2` | boot, lseq, level, locate_level, ambient_r/g/b | levels |
| `manual_v2` | boot, pseq, manual | picture |
| `probe_v2` | boot, nonce | neither |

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
sequence number, when: its `boot` is not the board's boot id; any number it
carries is outside 1-2147483647; its grid has the wrong length or a state
outside `.NARUPW` (either case); a level is outside its range or Ambient is
0,0,0; its bin is not on the rack; `seconds` is negative. The board counts it
in the report's `refused` and publishes.

### 4.2 Independent acceptance (requirement 1)

Each channel's part is applied only if its number is **above** the last that
channel accepted this boot; otherwise that part is skipped. For a command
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
change it again in that boot.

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

### 5.2 Numbering

Numbers are per board, per boot, per channel, starting at 1 for each new
boot. They are allocated by the integration and **saved before use**: the
integration stores, per board, the boot id and for each channel the top of a
block of numbers that may have been handed out (block of 64). A number above
the durable block is never handed out: the allocator refuses it
(`AllocationPending`) until the block holding it is saved, so no command is
dispatched under a number a restart could reuse.

Saving is transactional at the allocator: `begin_save()` returns the
snapshot to write (none while another save runs, so saves never overlap),
the integration writes it, and `saved(snapshot)` marks durable exactly what
that snapshot held. A block reserved while the write was running (another
board starting, say) stays pending and is written next. A failed write
(`save_failed()`) makes nothing durable and keeps every block pending.

After a Home Assistant restart, when the first valid report of a board
arrives:

* If the saved boot is the board's current boot, numbering resumes at
  `max(saved top, reported c) + 1` per channel. Numbers from `reported c + 1`
  to the saved top may still be in flight with content nobody remembers:
  the board stays reserved at its maximum until a report shows a number
  above the saved top, which can only come from a command sent since.
  Reconciliation (phase 5) sends one at once, so this is brief.
* If the saved boot is another boot, it is dropped: the board restarted, so
  nothing old can apply. Numbering starts at 1 above the reported c.

Reading only the board's last accepted number would not be enough: a command
numbered above it may still be in flight. The saved block covers that.

**Where the blocks are saved.** In the allocator's own VerifiedStore (8.4):
two copies, `.storage/cellar_tracker.sequences` and
`.storage/cellar_tracker.sequences_mirror` (`board_sequences.py`), read back
through separate Store instances. `saved(snapshot)` follows only a write
both copies read back, and never while Home Assistant is stopping (a write
then only waits in memory for the final write). A write that is not
acknowledged is `save_failed()`: it delays commands, it never lets a number
out. The payload holds each board's block (boot, top per channel), the
tainted boots per board (the last 16), the boards recovered after a loss,
and the `lost` flag.

**No assumption about stopped processes.** An earlier draft assumed that a
command sent by a Home Assistant process cannot reach a board once that
process has stopped. That is not guaranteed (a TCP connection does not
promise to discard what it has buffered, ESPHome accepts several API
connections, and nothing on the board ties a command to the process that
sent it), so nothing here relies on it. What the rules below guarantee
without it:

* every number above what a board reports was saved before it was handed
  out, so a restart **with intact storage** never hands it out again, and
  a number a board took is never handed out again for that boot;
* a store that is missing, damaged, corrupt or rolled back **below what the
  board took** is detected, and the boot gets no number again (tainted).

What they cannot guarantee: a backup that puts **both** copies back to an
older state, when the board took nothing above the restored top, leaves no
trace. Numbers handed out after the backup and never taken are handed out
again, and a delayed command carrying one could be taken under the new
meaning. Only the board can tell one Home Assistant run from another; 5.5
proposes board-enforced sessions for that. Until they exist this gap is
documented by a strict expected-failure test
(`test_a_rollback_the_board_cannot_show_reuses_no_number`) and by the
randomized runs, which check that only such numbers are ever reused.

**Evidence that a board was numbered, kept apart from the allocator.**
Before its first number, the board directory records `sequenced: true` for
the board (8.4) and that write is read back from both of its copies; if it
cannot be, `begin` answers *unavailable* and nothing is numbered. The
directory answers "numbered" only for a mark a copy was read with or both
copies were verified to hold, never for one still in memory: a mark whose
write failed permits nothing, however often `begin` is repeated, and a board
that reboots meanwhile is not tainted for it (no number went out), it
waits too. The flag
is never cleared by reconciliation, a relocation, a legacy reflash or the
board going missing (only `forget_board` removes the record). If the
directory's own records are not whole it answers "cannot say", which counts
as numbered. The board's own report is the other evidence, and no storage
loss can erase it.

**When a boot is established** (`begin(board, boot, c)`), in this order:

| Case | Answer |
|---|---|
| the allocator store cannot be read | *unavailable*: no numbers until it can (read retried). A read that fails later withdraws every permission given before it |
| the boot is tainted | *tainted* |
| the store holds this boot, and c is above its saved top in either channel | **tainted**: the store was rolled back (a backup restored) under numbers the board took |
| the store holds this boot, c at or below the top | *numbering*, resuming at max(top, c) + 1 (numbers c + 1 .. top doubted, as above) |
| the store does not hold this boot and c is above 0 | **tainted**: this boot was numbered by a history that is gone |
| c is 0, the store holds nothing for the board, and the directory says it was numbered (or cannot say) | **tainted** unless a boot of the board was tainted since the store was last lost (the board is *awaiting* a new boot), in which case this is a verified new boot: *numbering* from 1, and the board is recovered |
| the allocator store is lost and the board is not yet recovered | **tainted**, the same way: its first boot after the loss, whatever it reports |
| otherwise (a new board, or a new boot of a known one) | *numbering* from c + 1, once the directory's mark is durable; *unavailable* until then |

Backup rollback, for example: the backup holds boot B with top 64, and
after it numbers ran into a second block (top 128) that the backup lacks.
If the board took 70, the restored store is caught (c 70 above 64): tainted.
If it took only 40, nothing shows the rollback and numbering resumes at 65:
numbers 65-128 were handed out after the backup and never taken, and are
handed out again. This is the gap above; 5.5 closes it.

**A tainted boot** gets no sequenced command ever again; probes carry no
number and continue. The board is unknown at its maximum (8.2) and cannot
get the numbered all-dark recovery paint either. Repairs raises
`board_numbering_lost_<board>`, asking for the board to be restarted (power
cycle, its Restart button, a re-flash); the integration never restarts a
board itself. A boot established later that is not tainted is a verified
new boot: it starts at 1 and refuses every command addressed to another
boot. Taints are saved with the store; if they are lost too, the rules
above taint the next boot again.

**A lost allocator store** (a copy reported corrupt with nothing valid left,
or a damaged copy) keeps `lost: true` from then on. The loss and the
recoveries since are told apart: when the loss is **detected**, every block,
recovery and awaiting mark is dropped (none can be trusted; tainted boots
are kept, refusing more is never unsafe). When a later run reads a whole
payload that **records** an earlier loss, the boards recovered since keep
their blocks like any other board: a recovered boot resumes above its saved
top after a restart and never gets a number twice. Which boards were
numbered is part of what was lost, so every board's first boot after the
detection is tainted, including a board added later: it costs a board added
after a loss one restart. There is no other upper bound in protocol v1: the
report's c is the last number accepted, not the last one sent. **No user
action, including accepting lost board records (8.4), can establish a
bound**; the allocator's history and the directory's are separate stores
with separate recovery.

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

### 5.5 Proposal for review: board-enforced sessions (not implemented)

**Status: proposed, for review before any firmware change.** Nothing in
this section is built yet; sections 2, 4 and 6 describe the boards as they
are on the branch.

**Goal.** A board takes a sequenced command only if it belongs to the Home
Assistant run the board is serving now. Commands from any earlier run are
refused by the board itself, whatever the integration's storage holds,
restored backups included, and however late they arrive.

**On the board**, per boot: `session` (0-4294967295, 0 at boot: none) and
`session_nonce`.

New action `open_v2(boot, nonce)`, `nonce` 1-2147483647:

* another boot, or a nonce out of range: refused (`refused` + 1), published;
* otherwise `session` + 1, `session_nonce` = nonce, and both channels' last
  accepted numbers go back to 0 (numbering is per session, from 1). The
  picture, levels, locator, hold, breathing phase and Manual control do not
  change: opening a session draws nothing. Published.
* **Every open makes a new session**, the same nonce again included. There
  is no idempotent open: an open that arrives late must never bring an
  older session back.
* A board whose `session` is at 4294967295 restarts instead (as the report
  counter does, section 2).

`paint_v2`, `locate_v2`, `levels_v2` and `manual_v2` gain `session` (a
decimal string). A command is taken only if its boot is this boot **and**
its session is the current one (at least 1); then section 4.2 applies per
channel. Anything else is refused (`refused` + 1) and published. `probe_v2`
is unchanged and needs no session. Legacy actions (section 7) are unchanged;
the `legacy` count stays per boot.

The report gains a 12th field, `e<session>.<session_nonce>` (`e0.0` until
the first open):

```
v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e3.1849302211
```

The longest report grows from 163 to 186 bytes, still within 192. No 0.0.48
board has shipped, so the protocol stays `v1`.

**In the integration:**

1. Once a boot is established (5.1), the integration opens a session:
   `open_v2(boot, nonce)` with a fresh random nonce (from the system's
   random source, never derived from anything stored). Unanswered, it is
   repeated like a challenge (every 5 s, three times, then a back-off with
   a fresh nonce).
2. It **owns** session `e` once a report from the established boot, newer
   than any seen, shows `e<e>.<its nonce>`. Its own repeated opens may
   create several sessions with its nonce: the highest one it has seen is
   its own.
3. Until it owns a session the board is at its maximum (8.2) and gets no
   sequenced command.
4. Numbers are per session, from 1, **kept in memory only**. Nothing about
   numbering is stored.
5. A newer report showing another session means its session is gone. That
   report is the board's account of everything taken before the change,
   and every command of the lost session not in it will be refused. The
   outstanding commands of the lost session are dropped and the board goes
   to its maximum until a session is owned again; reconciliation (phase 5)
   then repaints.
6. After a Home Assistant restart the new run opens a new session. Until the
   board takes that open, commands of the old run may still be taken; the
   first report of the new session is published after the open, so it
   already shows them.

**Why it holds.**

* A session number is only learned from a report published after the open
  that made it, and the integration sends under `e` only after seeing its
  own nonce with `e`.
* A run that has stopped learned only sessions made before it stopped. The
  current run's open makes a session above all of them (the counter only
  rises within a boot; a new boot refuses everything sent to the old one).
  So once the board has taken the current run's open, no command of an
  earlier run can match, however late it arrives.
* A late open, from an old run or from our own repeats, makes a newer
  session that nobody holds commands for. It costs the current run its
  session (seen, reopened) and can never revive an old one.
* A nonce that happens to repeat is harmless: the worst case is that we
  claim a session a stray open made, for which no other command exists. The
  nonce only tells two live Home Assistant instances apart.
* Backup rollback: nothing about sessions or numbers is stored, so a
  restored backup has nothing to bring back.
* A board that reboots is at session 0 and refuses every sequenced command
  until it is opened.

**Why the board chooses the session number.** If Home Assistant chose a
random session token and the board accepted commands carrying the token of
the last open, a late `open_v2` from an old run would make the old token
current again and its late commands would be taken. A counter the board
raises on every open cannot go back.

**Costs.**

* One more round trip after each boot is established and after each Home
  Assistant restart, during which the board stays at its maximum.
* Two live Home Assistant instances on one board (a test instance, say)
  would keep taking the session from each other. That is safe, but neither
  confirms anything; a Repairs issue (`board_session_contested_<board>`)
  would name it after repeated losses.
* Firmware: one action, one global pair, the session check in `take_v2`,
  and the report field. Reference model, C++ scenario runner and vectors
  gain sessions (late opens, repeated nonces, restarts mid-command).
* Section 6 is unchanged within a session. A command lost with its session
  is not retried; reconciliation sends a new one under the new session.

**What happens to checkpoint 1.** With sessions, no number can be reused
across runs, so the allocator store, the taint rules and the directory's
`sequenced` mark carry no safety. Two choices:

* **A. Remove them** (recommended): numbers live in memory per session.
  Storage failures and lost or restored backups never block commands, and
  `board_numbering_lost` goes away. The board directory keeps its
  VerifiedStore for placement and topology.
* **B. Keep them as defense in depth**: a second barrier, at the cost of
  everything they cost now (commands wait on storage, boards need a
  restart after a loss).

**Alternatives considered.** Folding the open into `probe_v2` would save
one round trip, but probes are idempotent by design (5.1) and opens must
not be; keeping them apart leaves the approved 5.1 as it is. A stored
session id chosen by the integration fails under backup rollback, for the
same reason the allocator does.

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
with new numbers, not a retry. (`retry_command` in the reference model.)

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

For each board boot the integration keeps **observed** (last valid report),
**expected** (what it last sent: numbers, acceptable fingerprints, levels,
Manual, legacy count at sending), **outstanding** (commands numbered above
the reported c) and **settled** (observed, when nothing is outstanding).

| Report vs expected | Result |
|---|---|
| another boot | stale: says nothing |
| legacy count differs, or an expected number not above its baseline | diverged |
| c above the expected number in either channel | ambiguous: the board took something not numbered by this expected state; board maximum |
| c below the expected number in either channel | pending |
| both numbers reached, fingerprint among the expected ones, levels, Manual and legacy count equal | confirmed |
| both numbers reached, anything else differs | diverged: needs a new request with new numbers |

An outstanding command leaves the reservation only when a report from the
same boot shows a number at or above its own in its channel. A matching
fingerprint alone releases nothing.

### 8.2 Unknown boards and recovering from over budget

A board is **unknown** when it has no established boot (5.1: including while
a candidate boot awaits its probe), no valid report from its current boot,
its report is invalid, its entities are disabled, numbers may be in flight
from before a restart (5.2), its report is ambiguous, or a legacy action
diverged it. An unknown board is reserved at its maximum: strand limit times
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

### 8.3 Older firmware

A board without the Display state sensor (0.0.47 firmware) gets the legacy
actions as in 0.0.47 and its delivery is `unconfirmed`, settled by the 2 s
schedule as before, clearly marked so.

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
| trusted | changed only by a report the boot-freshness tracker vouches for (section 5: the report of an established boot), and only if the LED racks option accepts its Location and size |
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
| unverified | valid report placing it elsewhere, not vouched for | trusted rows, unknown |
| unavailable | reporting, but no entity, no state, `unavailable` or `unknown` | trusted rows, unknown |
| disabled | the device or the Display state entity is disabled | trusted rows, unknown |
| ambiguous | more than one entity matches | trusted rows, unknown |
| invalid | the report does not parse (reason from the parser) | trusted rows, unknown |
| unknown_location | the reported Location is not in the LED racks option | trusted rows, unknown |
| wrong_dimensions | the reported rack size differs from the option | trusted rows, unknown |
| missing | a known reporting board no longer in the device registry | trusted rows, unknown |

**Unplaced boards.** A reporting board that is not `reporting` and has no
trusted placement the racks option accepts is **unplaced** (`Directory.unplaced`): it could be any
rack's board. Phase 4 reserves each unplaced board once, at the largest
board maximum (9.10 A), and not again through any rack's rows.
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
device id, capability, trusted placement and whether it was ever numbered
(`sequenced`, 5.2).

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
| at least one valid | complete, from the newest valid generation | the other copy is rewritten if absent, behind, damaged or corrupt |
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

**Phase 4: the sequence allocator persists the same way, but recovers
differently.** Its blocks go through their own VerifiedStore (5.2). A block
is durable only after both copies read it back, never while Home Assistant
is stopping, so a swallowed or queued write can delay commands but never
reuse a number. Lost allocator history is **not** recovered by
`accept_board_history`: that accepts missing topology records only, and can
never authorize a sequence number. A board whose allocator history is lost
resumes numbering only on a verified new boot (5.2).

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
| `rack_rows_overlap_<rack>` | two boards claim the same rows (duplicates included) |
| `rack_rows_missing_<rack>` | rows of a rack with members that no board claims |

**Lifecycle.** The directory is set up with the config entry, after the
firmware check. Its unload removes its three listeners and the start-up
grace timer, cancels pending write and read retries, hands over unsaved state, removes its
entry in `hass.data` and deletes its issues; a reload starts afresh.

## 9. Shared scenarios

`tests/board_protocol_vectors.txt` lists command scenarios (tab separated, the
format is in its header) with the verdict and exact report after steps. It
covers the acceptance table, a late brightness change, levels under a
locator, same-number retries, a retry of a lost locate, boot targeting and
reboot, bad commands, Manual control, legacy actions, probes (and a probe
after a reboot), a finite locator kept across later commands, and a rack 1
lower half; the common scenarios run on all three geometries (rack 2, 1A,
1B), with the bin grammar, each rack's last valid bin and the first bins past
its edges, and a locator on the other half of rack 1.
`run_scenarios` in the reference model reproduces it in
`tests/test_board_protocol.py`, and every board's `take_v2` (the C++ each
sequenced action decides with, lifted from the node YAML) reproduces it in
`tests/cpp/test_board_protocol.cpp`.
