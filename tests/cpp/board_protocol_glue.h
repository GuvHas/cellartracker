// The sequenced and legacy actions of one board, for test_board_protocol.cpp.
// Included once per board inside its own namespace, with RACK_DIR naming the
// directory of that board's lifted lambdas (rack1a, rack1b, rack2). No
// include guard on purpose.
//
// take_v2 makes every decision a sequenced action takes; what is here around
// it mirrors the action YAML (hold timer, publishing). The legacy actions are
// mirrored from their YAML too, so the scenarios can check that each one is
// counted and published.

#define BP_STR2(x) #x
#define BP_STR(x) BP_STR2(x)
#define BP_INC(name) BP_STR(RACK_DIR/name.inc)

inline std::string report(Sim &sim) {
#include BP_INC(report_crc32)
#include BP_INC(picture_text)
#include BP_INC(report_text)
  const std::string text =
      picture_text(sim.cells, sim.sent, sim.located, sim.lit_r, sim.lit_g, sim.lit_b,
                   sim.locate_session, sim.locate_seq);
  return report_text(sim.boot, sim.counter, sim.pseq, sim.lseq, report_crc32(text), sim.level,
                     sim.locate_level, sim.amb_r, sim.amb_g, sim.amb_b, sim.manual, sim.legacy,
                     sim.refused, sim.probe, sim.session, sim.session_nonce);
}

/// The publish_display_state script. Returns false where the board restarts.
inline bool publish(Sim &sim) {
  if (sim.published) {
    if (sim.counter == 0xFFFFFFFFu) return false;
    sim.counter++;
  }
  sim.published = true;
  sim.reports.push_back(report(sim));
  return true;
}

/// on_boot: a new boot id, every cell dark, defaults, the first report.
inline void boot(Sim &sim, uint32_t w_boot, int w_ar, int w_ag, int w_ab) {
  sim = Sim{};
  sim.boot = w_boot;
  std::memset(sim.cells, '.', sizeof sim.cells);
  sim.amb_r = w_ar;
  sim.amb_g = w_ag;
  sim.amb_b = w_ab;
  publish(sim);
}

inline int v2(Sim &sim, const V2Args &w) {
#include BP_INC(state_ok)
#include BP_INC(accept_grid)
#include BP_INC(accept_levels)
#include BP_INC(parse_bin_id)
#include BP_INC(locate_colour)
#include BP_INC(start_locate)
#include BP_INC(take_v2)
  const V2Command command{w.kind, w.boot, static_cast<int>(w.pseq), static_cast<int>(w.lseq),
                          w.grid, w.replace, w.bin, w.red, w.green, w.blue, w.seconds, w.level,
                          w.locate_level, w.amb_r, w.amb_g, w.amb_b, w.manual, w.nonce,
                          w.session};
  const V2Board held{sim.boot,  sim.cells,     &sim.sent,         &sim.located,  &sim.lit_r,
                     &sim.lit_g, &sim.lit_b,   &sim.locate_seq,   &sim.started,  &sim.manual,
                     &sim.level, &sim.locate_level, &sim.amb_r,   &sim.amb_g,    &sim.amb_b,
                     &sim.pseq,  &sim.lseq,    &sim.refused,      &sim.probe,
                     &sim.session, &sim.session_nonce, &sim.locate_session};
  int todo = 0;
  const int verdict = take_v2(command, millis(), held, &todo);
  if (todo & kV2StopHold) sim.hold_left = -1;
  if (todo & kV2StartHold) sim.hold_left = held_for(w.seconds);
  if (todo & kV2Reboot) {
    sim.must_reboot = true;  // open_v2 restarts the board instead: no report
    return verdict;
  }
  (void) kV2Render;
  (void) kV2Applied;
  (void) kV2Idempotent;
  (void) kV2Ignored;
  (void) kV2Refused;
  (void) kV2Paint;
  (void) kV2Locate;
  (void) kV2Levels;
  (void) kV2Manual;
  (void) kV2Probe;
  (void) kV2Open;
  publish(sim);
  return verdict;
}

/// The legacy actions as their YAML runs them; true where one was taken.
inline bool legacy(Sim &sim, const LegacyArgs &w) {
#include BP_INC(state_ok)
#include BP_INC(accept_grid)
#include BP_INC(take_picture)
#include BP_INC(accept_levels)
#include BP_INC(parse_bin_id)
#include BP_INC(parse_row)
#include BP_INC(locate_colour)
#include BP_INC(start_locate)
  const std::string &act = w.action;
  bool taken = false;
  bool pictured = false;  // ends the boot picture
  if (act == "light_rack" || act == "replace_rack") {
    const bool repl = act == "replace_rack";
    taken = take_picture(w.grid, repl, sim.cells, &sim.located, &sim.manual) == kGridOk;
    pictured = taken;
    if (taken && repl) sim.hold_left = -1;
  } else if (act == "light_rack_levels" || act == "replace_rack_levels") {
    const bool repl = act == "replace_rack_levels";
    if (accept_levels(w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b) &&
        take_picture(w.grid, repl, sim.cells, &sim.located, &sim.manual) == kGridOk) {
      sim.level = w.level;
      sim.locate_level = w.locate_level;
      sim.amb_r = w.amb_r;
      sim.amb_g = w.amb_g;
      sim.amb_b = w.amb_b;
      taken = pictured = true;
      if (repl) sim.hold_left = -1;
    }
  } else if (act == "set_levels") {
    if (accept_levels(w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b)) {
      sim.level = w.level;
      sim.locate_level = w.locate_level;
      sim.amb_r = w.amb_r;
      sim.amb_g = w.amb_g;
      sim.amb_b = w.amb_b;
      taken = true;
    }
  } else if (act == "light_bin") {
    int col = 0, row = 0;
    if (parse_bin_id(w.bin.c_str(), &col, &row) && row < kRackRows && col < kRackCols) {
      start_locate(row * kRackCols + col, locate_colour(w.red, w.green, w.blue), millis(),
                   &sim.located, &sim.lit_r, &sim.lit_g, &sim.lit_b, &sim.started, &sim.manual);
      sim.locate_seq = 0;
      sim.locate_session = 0;
      sim.hold_left = w.seconds > 0 ? held_for(w.seconds) : -1;
      taken = true;
    }
  } else if (act == "clear_all") {
    sim.hold_left = -1;
    std::memset(sim.cells, '.', static_cast<size_t>(kRackRows * kRackCols));
    sim.located = -1;
    sim.manual = false;
    taken = pictured = true;
  } else if (act == "set_manual_control") {
    sim.manual = w.manual;
    taken = true;
  } else if (act == "light_row") {
    const int r = parse_row(w.row.c_str());
    bool ok = r >= 0 && r < kRackRows && w.states.length() <= static_cast<size_t>(kRackCols);
    for (char ch : w.states)
      if (!state_ok(ch)) ok = false;
    if (ok) {
      for (int c = 0; c < kRackCols; c++)
        sim.cells[r * kRackCols + c] =
            c < static_cast<int>(w.states.length())
                ? static_cast<uint8_t>(toupper(static_cast<unsigned char>(w.states[static_cast<size_t>(c)])))
                : static_cast<uint8_t>('.');
      taken = pictured = true;
    }
  }
  (void) kGridWrongLength;
  (void) kGridUnknownState;
  if (!taken) return false;
  if (pictured) sim.sent = true;
  sim.legacy++;
  publish(sim);
  return true;
}

/// Time passing: a hold that runs out clears the locator and publishes.
inline void tick(Sim &sim, long w_seconds) {
  if (sim.hold_left < 0) return;
  sim.hold_left -= w_seconds;
  if (sim.hold_left <= 0) {
    sim.hold_left = -1;
    sim.located = -1;
    publish(sim);
  }
}

#undef BP_INC
#undef BP_STR
#undef BP_STR2
