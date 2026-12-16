// What every pixel of every board shows, from the state the actions leave.
// =============================================================================
//
// The `render` script decides the picture in two steps, and both are blocks of
// C++ in each node's `substitutions:` that this file includes verbatim:
//
//   compose_cells   cell_state + locator + OTA flag -> one colour per bin
//   pulse_target    which bin, if any, breathes
//   strand_command  whether a strand is switched on (to the Rack effect, or
//                   Locate for the row that breathes), off, or left alone
//
// The light's effect then paints the strand with `paint_row` and
// `paint_pulse`, on every frame, at the board's own clock. A strand that is
// off shows nothing, whatever its buffer holds. The harness below runs those
// blocks for every strand of a board and returns what the strips would show,
// pixel by pixel, at any millisecond - which is what the pulse tests step.
//
// Expectations are not derived from the code under test. The palette is
// written out below, and which bin a pixel belongs to comes from geometry: a
// pixel belongs to the bin its centre lies in, counting 95 mm bins from the
// feed end of a 60 LEDs/m strip.

#include <doctest/doctest.h>

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

#include "esphome_stubs.h"

namespace render_test {

// --- The palette, written out ------------------------------------------------
const Color kReady(0, 110, 0);
const Color kUrgent(150, 55, 0);
const Color kPast(140, 0, 0);
const Color kAging(0, 45, 120);
const Color kNoWindow(35, 35, 35);
const Color kBlack(0, 0, 0);

Color palette(char state) {
  switch (state) {
    case 'R': return kReady;
    case 'U': return kUrgent;
    case 'P': return kPast;
    case 'A': return kAging;
    case 'N': return kNoWindow;
    default: return kBlack;
  }
}

/// The bin column whose 95 mm span holds the centre of pixel `led`, counted
/// from the feed end. In integers: centre = (2 led + 1) * 1000 / (2 * 60) mm.
int bin_from_feed(int led) { return (2 * led + 1) * 1000 / (2 * 60 * 95); }

/// A strand switched by `strand_command`, as ESPHome's light would hold it.
struct Strand {
  bool on{false};
  // The running effect's index, as ESPHome counts them: 0 none (a colour),
  // 1 Rack, 2 Locate.
  int effect{0};
  // The light's brightness, 0-1, which ESPHome applies to the effect's frame.
  float brightness{1.0f};
  // What the light last showed for itself while not running the Rack effect,
  // such as a colour picked by hand. Unused unless a test sets it.
  Color own_colour{};
  std::vector<Color> pixels;
};

/// What a board's strips show: one vector of pixels per strand, in row order.
using Frame = std::vector<std::vector<Color>>;

// The commands, as the shipped strand_command returns them.
constexpr int kKeep = 0;
constexpr int kOn = 1;
constexpr int kOff = 2;

// The effects, by index: what each strand lists, in order.
constexpr int kNoEffect = 0;
constexpr int kRackEffect = 1;
constexpr int kLocateEffect = 2;

// =============================================================================
// One namespace per board, each including its own file's text
// =============================================================================

namespace rack1a {
constexpr int kRows = 14, kCols = 13, kFirstRow = 0, kNodeRows = 7, kStrandLeds = 74;
uint8_t cell_rgb[kRows * kCols * 3];
// The globals the effect lambda reads besides cell_rgb.
int pulse_cell = -1;
uint32_t locate_started = 0;

void compose(const uint8_t *states, int located, Color locator, bool updating, int in_level,
             int in_locate_level, Color in_ambient) {
#include "rack1a/colour_of.inc"
#include "rack1a/scale_colour.inc"
#include "rack1a/compose_cells.inc"
  compose_cells(states, located, locator, updating, in_level, in_locate_level, in_ambient, cell_rgb);
}
Color scale(Color in_full, int in_level) {
#include "rack1a/scale_colour.inc"
  return scale_colour(in_full, in_level);
}
bool lit(int row) {
#include "rack1a/row_lit.inc"
  return row_lit(cell_rgb, row);
}
int command(bool want_lit, int want_effect, bool is_on, int in_running, bool at_full,
            bool leave_alone) {
#include "rack1a/strand_command.inc"
  return strand_command(want_lit, want_effect, is_on, in_running, at_full, leave_alone);
}
int effect_for(int in_pulse_cell, int in_row) {
#include "rack1a/strand_effect.inc"
  return strand_effect(in_pulse_cell, in_row);
}
bool hands(bool manual_flag, bool updating_flag) {
#include "rack1a/hands_off.inc"
  return hands_off(manual_flag, updating_flag);
}
int target(int in_located, bool in_leave, bool in_updating, uint32_t in_period) {
#include "rack1a/pulse_target.inc"
  return pulse_target(in_located, in_leave, in_updating, in_period);
}
/// One frame of a strand's effect - Rack and Locate run the same text.
void paint(FakeLight &it, int kRow) {
#include "rack1a/row_extent.inc"
#include "rack1a/bin_first_led.inc"
#include "rack1a/paint_row.inc"
#include "rack1a/paint_pulse.inc"
}
float level(uint32_t in_elapsed, uint32_t in_period) {
#include "rack1a/pulse_level.inc"
  return pulse_level(in_elapsed, in_period);
}
Color dimmed(Color in_full, float in_level) {
#include "rack1a/pulse_colour.inc"
  return pulse_colour(in_full, in_level);
}
/// light_bin, once the bin is accepted: the state it leaves.
void locate(int in_cell, Color in_colour, uint32_t in_now, int *in_located, int *in_r, int *in_g,
            int *in_b, uint32_t *in_started, bool *in_manual) {
#include "rack1a/start_locate.inc"
  start_locate(in_cell, in_colour, in_now, in_located, in_r, in_g, in_b, in_started, in_manual);
}
/// light_rack (replace = false) or replace_rack (true): the state they leave.
int picture(const std::string &in_grid, bool in_replace, uint8_t *in_cells, int *in_located,
            bool *in_manual) {
#include "rack1a/state_ok.inc"
#include "rack1a/accept_grid.inc"
#include "rack1a/take_picture.inc"
  return take_picture(in_grid, in_replace, in_cells, in_located, in_manual);
}
/// Points the effect lambda's globals at a board's state before a frame.
void set_pulse(int in_pulse_cell, uint32_t in_started) {
  pulse_cell = in_pulse_cell;
  locate_started = in_started;
}
}  // namespace rack1a

namespace rack1b {
constexpr int kRows = 14, kCols = 13, kFirstRow = 7, kNodeRows = 7, kStrandLeds = 74;
uint8_t cell_rgb[kRows * kCols * 3];
// The globals the effect lambda reads besides cell_rgb.
int pulse_cell = -1;
uint32_t locate_started = 0;

void compose(const uint8_t *states, int located, Color locator, bool updating, int in_level,
             int in_locate_level, Color in_ambient) {
#include "rack1b/colour_of.inc"
#include "rack1b/scale_colour.inc"
#include "rack1b/compose_cells.inc"
  compose_cells(states, located, locator, updating, in_level, in_locate_level, in_ambient, cell_rgb);
}
Color scale(Color in_full, int in_level) {
#include "rack1b/scale_colour.inc"
  return scale_colour(in_full, in_level);
}
bool lit(int row) {
#include "rack1b/row_lit.inc"
  return row_lit(cell_rgb, row);
}
int command(bool want_lit, int want_effect, bool is_on, int in_running, bool at_full,
            bool leave_alone) {
#include "rack1b/strand_command.inc"
  return strand_command(want_lit, want_effect, is_on, in_running, at_full, leave_alone);
}
int effect_for(int in_pulse_cell, int in_row) {
#include "rack1b/strand_effect.inc"
  return strand_effect(in_pulse_cell, in_row);
}
bool hands(bool manual_flag, bool updating_flag) {
#include "rack1b/hands_off.inc"
  return hands_off(manual_flag, updating_flag);
}
int target(int in_located, bool in_leave, bool in_updating, uint32_t in_period) {
#include "rack1b/pulse_target.inc"
  return pulse_target(in_located, in_leave, in_updating, in_period);
}
/// One frame of a strand's effect - Rack and Locate run the same text.
void paint(FakeLight &it, int kRow) {
#include "rack1b/row_extent.inc"
#include "rack1b/bin_first_led.inc"
#include "rack1b/paint_row.inc"
#include "rack1b/paint_pulse.inc"
}
float level(uint32_t in_elapsed, uint32_t in_period) {
#include "rack1b/pulse_level.inc"
  return pulse_level(in_elapsed, in_period);
}
Color dimmed(Color in_full, float in_level) {
#include "rack1b/pulse_colour.inc"
  return pulse_colour(in_full, in_level);
}
/// light_bin, once the bin is accepted: the state it leaves.
void locate(int in_cell, Color in_colour, uint32_t in_now, int *in_located, int *in_r, int *in_g,
            int *in_b, uint32_t *in_started, bool *in_manual) {
#include "rack1b/start_locate.inc"
  start_locate(in_cell, in_colour, in_now, in_located, in_r, in_g, in_b, in_started, in_manual);
}
/// light_rack (replace = false) or replace_rack (true): the state they leave.
int picture(const std::string &in_grid, bool in_replace, uint8_t *in_cells, int *in_located,
            bool *in_manual) {
#include "rack1b/state_ok.inc"
#include "rack1b/accept_grid.inc"
#include "rack1b/take_picture.inc"
  return take_picture(in_grid, in_replace, in_cells, in_located, in_manual);
}
/// Points the effect lambda's globals at a board's state before a frame.
void set_pulse(int in_pulse_cell, uint32_t in_started) {
  pulse_cell = in_pulse_cell;
  locate_started = in_started;
}
}  // namespace rack1b

namespace rack2 {
constexpr int kRows = 7, kCols = 7, kFirstRow = 0, kNodeRows = 7, kStrandLeds = 40;
uint8_t cell_rgb[kRows * kCols * 3];
// The globals the effect lambda reads besides cell_rgb.
int pulse_cell = -1;
uint32_t locate_started = 0;

void compose(const uint8_t *states, int located, Color locator, bool updating, int in_level,
             int in_locate_level, Color in_ambient) {
#include "rack2/colour_of.inc"
#include "rack2/scale_colour.inc"
#include "rack2/compose_cells.inc"
  compose_cells(states, located, locator, updating, in_level, in_locate_level, in_ambient, cell_rgb);
}
Color scale(Color in_full, int in_level) {
#include "rack2/scale_colour.inc"
  return scale_colour(in_full, in_level);
}
bool lit(int row) {
#include "rack2/row_lit.inc"
  return row_lit(cell_rgb, row);
}
int command(bool want_lit, int want_effect, bool is_on, int in_running, bool at_full,
            bool leave_alone) {
#include "rack2/strand_command.inc"
  return strand_command(want_lit, want_effect, is_on, in_running, at_full, leave_alone);
}
int effect_for(int in_pulse_cell, int in_row) {
#include "rack2/strand_effect.inc"
  return strand_effect(in_pulse_cell, in_row);
}
bool hands(bool manual_flag, bool updating_flag) {
#include "rack2/hands_off.inc"
  return hands_off(manual_flag, updating_flag);
}
int target(int in_located, bool in_leave, bool in_updating, uint32_t in_period) {
#include "rack2/pulse_target.inc"
  return pulse_target(in_located, in_leave, in_updating, in_period);
}
/// One frame of a strand's effect - Rack and Locate run the same text.
void paint(FakeLight &it, int kRow) {
#include "rack2/row_extent.inc"
#include "rack2/bin_first_led.inc"
#include "rack2/paint_row.inc"
#include "rack2/paint_pulse.inc"
}
float level(uint32_t in_elapsed, uint32_t in_period) {
#include "rack2/pulse_level.inc"
  return pulse_level(in_elapsed, in_period);
}
Color dimmed(Color in_full, float in_level) {
#include "rack2/pulse_colour.inc"
  return pulse_colour(in_full, in_level);
}
/// light_bin, once the bin is accepted: the state it leaves.
void locate(int in_cell, Color in_colour, uint32_t in_now, int *in_located, int *in_r, int *in_g,
            int *in_b, uint32_t *in_started, bool *in_manual) {
#include "rack2/start_locate.inc"
  start_locate(in_cell, in_colour, in_now, in_located, in_r, in_g, in_b, in_started, in_manual);
}
/// light_rack (replace = false) or replace_rack (true): the state they leave.
int picture(const std::string &in_grid, bool in_replace, uint8_t *in_cells, int *in_located,
            bool *in_manual) {
#include "rack2/state_ok.inc"
#include "rack2/accept_grid.inc"
#include "rack2/take_picture.inc"
  return take_picture(in_grid, in_replace, in_cells, in_located, in_manual);
}
/// Points the effect lambda's globals at a board's state before a frame.
void set_pulse(int in_pulse_cell, uint32_t in_started) {
  pulse_cell = in_pulse_cell;
  locate_started = in_started;
}
}  // namespace rack2

// =============================================================================
// The harness: a board's state in, every pixel out
// =============================================================================

/// What a board holds between actions: its globals and its strands.
struct BoardState {
  std::string cells;  // cell_state, one letter per bin of the envelope
  int located{-1};
  Color locator{150, 120, 0};
  bool updating{false};
  bool manual{false};  // the board's manual_control global
  uint32_t now{0};      // millis()
  uint32_t started{0};  // locate_started: when the last light_bin landed
  int pulse{-1};        // pulse_cell: the bin that breathes, as render left it
  // What set_levels left: the overview and locator levels in %, and the
  // ambient colour a `W` bin is drawn in. A fresh board is at 100 %.
  int level{100};
  int locate_level{100};
  Color ambient{255, 140, 40};
  uint32_t pulse_ms{2000};  // locate_pulse_ms; 0 holds the locator steady
  std::vector<Strand> strands;
};

struct Board {
  const char *name;
  int rows, cols, first_row, node_rows, strand_leds;
  bool fed_from_last_column;
  void (*compose)(const uint8_t *, int, Color, bool, int, int, Color);
  Color (*scale)(Color, int);
  bool (*lit)(int);
  int (*command)(bool, int, bool, int, bool, bool);
  int (*effect_for)(int, int);
  bool (*hands)(bool, bool);
  int (*target)(int, bool, bool, uint32_t);
  void (*paint)(FakeLight &, int);
  float (*level)(uint32_t, uint32_t);
  Color (*dimmed)(Color, float);
  void (*start)(int, Color, uint32_t, int *, int *, int *, int *, uint32_t *, bool *);
  int (*picture)(const std::string &, bool, uint8_t *, int *, bool *);
  void (*set_pulse)(int, uint32_t);

  /// Sends the board light_bin for `bin`, already accepted, at `s.now`.
  /// `colour` is what locate_colour made of the r, g, b sent.
  void locate(BoardState &s, int bin, Color colour) const {
    int r = 0, g = 0, b = 0;
    start(bin, colour, s.now, &s.located, &r, &g, &b, &s.started, &s.manual);
    s.locator = Color(r, g, b);
  }

  /// Sends the board light_rack (replace = false) or replace_rack (true).
  /// Returns the verdict, and changes nothing unless it is accepted.
  int send(BoardState &s, const std::string &grid, bool replace) const {
    std::vector<uint8_t> cells(s.cells.begin(), s.cells.end());
    const int verdict = picture(grid, replace, cells.data(), &s.located, &s.manual);
    s.cells.assign(cells.begin(), cells.end());
    return verdict;
  }

  BoardState fresh(const std::string &grid) const {
    BoardState s;
    s.cells = grid;
    s.strands.resize(static_cast<size_t>(node_rows));
    return s;
  }

  /// Strand calls the last `render` made: each one is a state message to
  /// Home Assistant.
  mutable int calls{0};

  /// One run of `render` followed by one frame of every strand's effect.
  /// The render script's order: whether its hands are off the strands, then
  /// the picture (left as it was when they are), which bin breathes, then
  /// each strand's command.
  Frame render(BoardState &s) const {
    const bool leave_alone = hands(s.manual, s.updating);
    if (!leave_alone) {
      std::vector<uint8_t> states(s.cells.begin(), s.cells.end());
      compose(states.data(), s.located, s.locator, s.updating, s.level, s.locate_level, s.ambient);
    }
    s.pulse = target(s.located, leave_alone, s.updating, s.pulse_ms);
    calls = 0;
    for (int i = 0; i < node_rows; i++) {
      Strand &strand = s.strands[static_cast<size_t>(i)];
      const int row = first_row + i;
      const int wanted = effect_for(s.pulse, row);
      switch (command(lit(row), wanted, strand.on, strand.effect, strand.brightness >= 0.999f,
                      leave_alone)) {
        case kOn:
          strand.on = true;
          strand.effect = wanted;
          strand.brightness = 1.0f;  // render's turn_on sets full brightness
          calls++;
          break;
        case kOff:
          strand.on = false;
          calls++;
          break;
        default:
          break;
      }
    }
    return frame(s);
  }

  /// One frame of every strand's effect at `s.now`, with no render before
  /// it: what the strips show between actions, as the effects keep running.
  Frame frame(BoardState &s) const {
    set_pulse(s.pulse, s.started);
    fake_millis = s.now;
    Frame frame;
    for (int i = 0; i < node_rows; i++) {
      Strand &strand = s.strands[static_cast<size_t>(i)];
      const int row = first_row + i;
      FakeLight it(strand_leds);
      if (strand.on && strand.effect != kNoEffect) {
        paint(it, row);
        for (int p = 0; p < strand_leds; p++) {
          const Color full = it[p];
          it[p] = Color(static_cast<int>(full.r * strand.brightness + 0.5f),
                        static_cast<int>(full.g * strand.brightness + 0.5f),
                        static_cast<int>(full.b * strand.brightness + 0.5f));
        }
      } else if (strand.on) {
        for (int p = 0; p < strand_leds; p++) it[p] = strand.own_colour;
      }
      std::vector<Color> pixels;
      for (int p = 0; p < strand_leds; p++) pixels.push_back(it[p]);
      strand.pixels = pixels;
      frame.push_back(pixels);
    }
    return frame;
  }

  /// The bin column pixel `led` of a strand lights, from geometry alone.
  int column_of(int led) const {
    const int from_feed = bin_from_feed(led);
    return fed_from_last_column ? cols - 1 - from_feed : from_feed;
  }
};

#define RACK_BOARD(ns, label, mirrored)                                                     \
  Board {                                                                                   \
    label, ns::kRows, ns::kCols, ns::kFirstRow, ns::kNodeRows, ns::kStrandLeds, mirrored,   \
        ns::compose, ns::scale, ns::lit, ns::command, ns::effect_for, ns::hands, ns::target, ns::paint, \
        ns::level, ns::dimmed, ns::locate, ns::picture, ns::set_pulse                        \
  }
const Board kRack1a = RACK_BOARD(rack1a, "rack 1A", false);
const Board kRack1b = RACK_BOARD(rack1b, "rack 1B", false);
const Board kRack2 = RACK_BOARD(rack2, "rack 2", true);
#undef RACK_BOARD

const Board *const kBoards[] = {&kRack1a, &kRack1b, &kRack2};

/// The state letter of bin (row, col) in a row-major grid.
char state_at(const Board &board, const std::string &grid, int row, int col) {
  return grid[static_cast<size_t>(row * board.cols + col)];
}

/// Whether two colours are within `tolerance` of each other on every channel.
bool close(const Color &a, const Color &b, int tolerance) {
  return std::abs(a.r - b.r) <= tolerance && std::abs(a.g - b.g) <= tolerance &&
         std::abs(a.b - b.b) <= tolerance;
}

/// Every pixel of every strand of `board` against `expected(row, col)`, to
/// within `tolerance` per channel (0: exactly).
template <typename Expect>
void check_every_pixel(const Board &board, const Frame &frame, Expect expected, int tolerance = 0) {
  REQUIRE(frame.size() == static_cast<size_t>(board.node_rows));
  for (int i = 0; i < board.node_rows; i++) {
    const int row = board.first_row + i;
    const auto &pixels = frame[static_cast<size_t>(i)];
    REQUIRE(pixels.size() == static_cast<size_t>(board.strand_leds));
    for (int p = 0; p < board.strand_leds; p++) {
      const int col = board.column_of(p);
      CAPTURE(board.name);
      CAPTURE(row);
      CAPTURE(p);
      CAPTURE(col);
      REQUIRE(col >= 0);
      REQUIRE(col < board.cols);
      const Color want = expected(row, col);
      const Color got = pixels[static_cast<size_t>(p)];
      if (tolerance == 0)
        CHECK(got == want);
      else
        CHECK_MESSAGE(close(got, want, tolerance), got, " is not within ", tolerance, " of ", want);
    }
  }
}

/// A grid holding every state, in a pattern that differs on every row so a
/// row or column painted in the wrong place cannot match by luck.
std::string every_state_grid(const Board &board) {
  const std::string letters = ".NARUP";
  std::string grid;
  for (int row = 0; row < board.rows; row++)
    for (int col = 0; col < board.cols; col++)
      grid += letters[static_cast<size_t>((row * 5 + col * 7 + row * col) % 6)];
  return grid;
}

int cell(const Board &board, int row, int col) { return row * board.cols + col; }

// =============================================================================

TEST_SUITE("render: what every pixel shows") {
  TEST_CASE("every status colour and every empty bin, on every pixel of every board") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_grid(*board);
      BoardState state = board->fresh(grid);
      const Frame frame = board->render(state);
      check_every_pixel(*board, frame, [&](int row, int col) {
        return palette(state_at(*board, grid, row, col));
      });
    }
  }

  TEST_CASE("an empty rack lights nothing and leaves every strand off") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(std::string(static_cast<size_t>(board->rows * board->cols), '.'));
      const Frame frame = board->render(state);
      check_every_pixel(*board, frame, [](int, int) { return kBlack; });
      for (const Strand &strand : state.strands) CHECK_FALSE(strand.on);
    }
  }

  TEST_CASE("a letter the palette does not know is drawn as empty") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(std::string(static_cast<size_t>(board->rows * board->cols), 'X'));
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });
    }
  }

  TEST_CASE("a row that empties is switched off, and the rest stay as they are") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      std::string grid = every_state_grid(*board);
      for (int col = 0; col < board->cols; col++) grid[static_cast<size_t>(cell(*board, board->first_row, col))] = 'R';
      BoardState state = board->fresh(grid);
      board->render(state);
      REQUIRE(state.strands[0].on);

      for (int col = 0; col < board->cols; col++) state.cells[static_cast<size_t>(cell(*board, board->first_row, col))] = '.';
      const Frame frame = board->render(state);
      CHECK_FALSE(state.strands[0].on);
      check_every_pixel(*board, frame, [&](int row, int col) {
        return palette(state_at(*board, state.cells, row, col));
      });
    }
  }

  TEST_CASE("a locator lights its bin in the locator colour and nothing else") {
    for (const Board *board : kBoards) {
      // The last row this board drives, second bin: away from every edge case
      // of pixel 0 on either feed direction.
      const int row = board->first_row + board->node_rows - 1;
      BoardState state = board->fresh(every_state_grid(*board));
      state.located = cell(*board, row, 1);
      state.locator = Color(10, 20, 30);
      const Frame frame = board->render(state);
      check_every_pixel(*board, frame, [&](int r, int c) {
        return r == row && c == 1 ? Color(10, 20, 30) : kBlack;
      });
      // Only the strand holding the bin is left on.
      for (int i = 0; i < board->node_rows; i++) CHECK(state.strands[static_cast<size_t>(i)].on == (board->first_row + i == row));
    }
  }

  TEST_CASE("a locator on the other half of rack 1 leaves this half dark") {
    const std::string grid = every_state_grid(kRack1a);
    BoardState on_a = kRack1a.fresh(grid);
    BoardState on_b = kRack1b.fresh(grid);
    on_a.located = on_b.located = cell(kRack1a, 10, 4);  // K5, on 1B
    check_every_pixel(kRack1a, kRack1a.render(on_a), [](int, int) { return kBlack; });
    check_every_pixel(kRack1b, kRack1b.render(on_b), [](int r, int c) {
      return r == 10 && c == 4 ? Color(150, 120, 0) : kBlack;
    });
  }

  TEST_CASE("when the locator ends the overview comes back exactly") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_grid(*board);
      BoardState state = board->fresh(grid);
      board->render(state);
      state.located = cell(*board, board->first_row, 0);
      board->render(state);
      state.located = -1;
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, grid, r, c));
      });
    }
  }

  TEST_CASE("an OTA update is dark, locator or not, and the picture returns after it") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_grid(*board);
      BoardState state = board->fresh(grid);
      board->render(state);

      state.updating = true;
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });
      for (const Strand &strand : state.strands) CHECK_FALSE(strand.on);

      state.located = cell(*board, board->first_row, 2);
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });

      state.updating = false;
      state.located = -1;
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, grid, r, c));
      });
    }
  }

  TEST_CASE("the two halves of rack 1 together draw the whole rack, once") {
    const std::string grid = every_state_grid(kRack1a);
    BoardState on_a = kRack1a.fresh(grid);
    BoardState on_b = kRack1b.fresh(grid);
    const Frame a = kRack1a.render(on_a);
    const Frame b = kRack1b.render(on_b);
    // 1A draws rows A-G and 1B rows H-N; each is checked against the whole
    // grid, so a half drawing the other's rows would fail here.
    check_every_pixel(kRack1a, a, [&](int r, int c) { return palette(state_at(kRack1a, grid, r, c)); });
    check_every_pixel(kRack1b, b, [&](int r, int c) { return palette(state_at(kRack1b, grid, r, c)); });
    CHECK(kRack1a.first_row + kRack1a.node_rows == kRack1b.first_row);
    CHECK(kRack1b.first_row + kRack1b.node_rows == kRack1a.rows);
  }

  TEST_CASE("rack 2 is drawn from its bin-7 end") {
    std::string grid(49, '.');
    grid[static_cast<size_t>(cell(kRack2, 0, 0))] = 'R';  // A1, the far end
    grid[static_cast<size_t>(cell(kRack2, 0, 6))] = 'P';  // A7, pixel 0
    BoardState state = kRack2.fresh(grid);
    const Frame frame = kRack2.render(state);
    CHECK(frame[0][0] == kPast);
    CHECK(frame[0][39] == kReady);
    check_every_pixel(kRack2, frame, [&](int r, int c) { return palette(state_at(kRack2, grid, r, c)); });
  }
}

TEST_SUITE("render: switching strands") {
  TEST_CASE("the command for every combination") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      for (int wanted : {kRackEffect, kLocateEffect}) {
        const int other = wanted == kRackEffect ? kLocateEffect : kRackEffect;
        CAPTURE(wanted);
        // lit, wanted effect, on, running effect, at full brightness, hands off
        CHECK(board->command(true, wanted, false, kNoEffect, true, false) == kOn);
        CHECK(board->command(true, wanted, false, wanted, true, false) == kOn);
        CHECK(board->command(true, wanted, true, kNoEffect, true, false) == kOn);  // a colour
        CHECK(board->command(true, wanted, true, other, true, false) == kOn);  // the other effect
        CHECK(board->command(true, wanted, true, wanted, true, false) == kKeep);  // already showing it
        CHECK(board->command(true, wanted, true, wanted, false, false) == kOn);  // dimmed by hand
        CHECK(board->command(false, wanted, true, wanted, true, false) == kOff);
        CHECK(board->command(false, wanted, true, kNoEffect, true, false) == kOff);
        CHECK(board->command(false, wanted, true, wanted, false, false) == kOff);
        CHECK(board->command(false, wanted, false, kNoEffect, true, false) == kKeep);
        CHECK(board->command(false, wanted, false, wanted, true, false) == kKeep);
        // Hands off: whatever the row and the strand, nothing is called.
        for (int bits = 0; bits < 8; bits++)
          for (int running = kNoEffect; running <= kLocateEffect; running++)
            CHECK(board->command(bits & 1, wanted, bits & 2, running, bits & 4, true) == kKeep);
      }
    }
  }

  TEST_CASE("hands are off the strands under manual control, but never during an update") {
    for (const Board *board : kBoards) {
      CHECK_FALSE(board->hands(false, false));
      CHECK(board->hands(true, false));
      CHECK_FALSE(board->hands(true, true));
      CHECK_FALSE(board->hands(false, true));
    }
  }

  TEST_CASE("a second render of the same picture calls no strand") {
    // Every call sends Home Assistant a state message; a render that changes
    // nothing must send none.
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(every_state_grid(*board));
      board->render(state);
      std::vector<uint8_t> states(state.cells.begin(), state.cells.end());
      board->compose(states.data(), -1, Color(), false, 100, 100, Color(255, 140, 40));
      for (int i = 0; i < board->node_rows; i++) {
        const Strand &strand = state.strands[static_cast<size_t>(i)];
        CHECK(board->command(board->lit(board->first_row + i), kRackEffect, strand.on, strand.effect,
                             strand.brightness >= 0.999f, false) == kKeep);
      }
    }
  }

  TEST_CASE("a row of a colour set by hand is taken back for the rack picture") {
    // Today's rule, kept by this extraction: automatic rendering owns a lit
    // row. (Manual control changes that on purpose, in its own tests.)
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(every_state_grid(*board));
      board->render(state);
      state.strands[0].effect = kNoEffect;
      state.strands[0].own_colour = Color(255, 255, 255);
      const Frame frame = board->render(state);
      CHECK(state.strands[0].effect == kRackEffect);
      check_every_pixel(*board, frame, [&](int r, int c) { return palette(state_at(*board, state.cells, r, c)); });
    }
  }
}

TEST_SUITE("render: the boards agree") {
  TEST_CASE("the same row of the same picture is the same pixels on rack 1A and 1B") {
    // 1B's text is compiled too; drawing a row of 1A's on 1B's functions must
    // give 1A's pixels.
    const std::string grid = every_state_grid(kRack1a);
    std::vector<uint8_t> states(grid.begin(), grid.end());
    rack1a::compose(states.data(), -1, Color(), false, 100, 100, Color(255, 140, 40));
    rack1b::compose(states.data(), -1, Color(), false, 100, 100, Color(255, 140, 40));
    CHECK(std::memcmp(rack1a::cell_rgb, rack1b::cell_rgb, sizeof rack1a::cell_rgb) == 0);
    for (int row = 0; row < kRack1a.rows; row++) {
      CAPTURE(row);
      CHECK(rack1a::lit(row) == rack1b::lit(row));
      FakeLight on_a(74), on_b(74);
      rack1a::paint(on_a, row);
      rack1b::paint(on_b, row);
      for (int p = 0; p < 74; p++) CHECK(on_a[p] == on_b[p]);
    }
  }

  TEST_CASE("a bin of one state is the same colour on both racks") {
    for (char state : std::string(".NARUPX")) {
      CAPTURE(state);
      std::string grid1(182, state), grid2(49, state);
      std::vector<uint8_t> s1(grid1.begin(), grid1.end()), s2(grid2.begin(), grid2.end());
      rack1a::compose(s1.data(), -1, Color(), false, 100, 100, Color(255, 140, 40));
      rack2::compose(s2.data(), -1, Color(), false, 100, 100, Color(255, 140, 40));
      CHECK(Color(rack1a::cell_rgb[0], rack1a::cell_rgb[1], rack1a::cell_rgb[2]) ==
            Color(rack2::cell_rgb[0], rack2::cell_rgb[1], rack2::cell_rgb[2]));
    }
  }

  TEST_CASE("strand_command and hands_off are the same rule on every board") {
    for (int bits = 0; bits < 16; bits++) {
      const bool a = bits & 1, c = bits & 2, e = bits & 4, f = bits & 8;
      for (int b = kRackEffect; b <= kLocateEffect; b++) {
        for (int d = kNoEffect; d <= kLocateEffect; d++) {
          CHECK(kRack1a.command(a, b, c, d, e, f) == kRack1b.command(a, b, c, d, e, f));
          CHECK(kRack1a.command(a, b, c, d, e, f) == kRack2.command(a, b, c, d, e, f));
        }
      }
    }
    for (int bits = 0; bits < 4; bits++) {
      const bool a = bits & 1, b = bits & 2;
      CHECK(kRack1a.hands(a, b) == kRack1b.hands(a, b));
      CHECK(kRack1a.hands(a, b) == kRack2.hands(a, b));
    }
  }
}

TEST_SUITE("pictures: light_rack and replace_rack") {
  constexpr int kOk = 0, kWrongLength = 1, kUnknownState = 2;

  std::string blank(const Board &board) {
    return std::string(static_cast<size_t>(board.rows * board.cols), '.');
  }

  TEST_CASE("a grid is stored upper case and drawn on every pixel") {
    for (const Board *board : kBoards) {
      for (bool replace : {false, true}) {
        BoardState state = board->fresh(blank(*board));
        std::string sent = every_state_grid(*board);
        for (char &ch : sent) ch = static_cast<char>(std::tolower(static_cast<unsigned char>(ch)));
        REQUIRE(board->send(state, sent, replace) == kOk);
        CHECK(state.cells == every_state_grid(*board));
        check_every_pixel(*board, board->render(state), [&](int r, int c) {
          return palette(state_at(*board, every_state_grid(*board), r, c));
        });
      }
    }
  }

  TEST_CASE("a grid of the wrong length changes nothing, locator included") {
    for (const Board *board : kBoards) {
      for (bool replace : {false, true}) {
        const std::string before = every_state_grid(*board);
        BoardState state = board->fresh(before);
        state.located = 3;
        const size_t cells = static_cast<size_t>(board->rows * board->cols);
        for (size_t length : {size_t{0}, cells - 1, cells + 1}) {
          CHECK(board->send(state, std::string(length, 'R'), replace) == kWrongLength);
          CHECK(state.cells == before);
          CHECK(state.located == 3);
        }
      }
    }
  }

  TEST_CASE("one unknown state anywhere changes nothing, not even the cells before it") {
    for (const Board *board : kBoards) {
      for (bool replace : {false, true}) {
        const std::string before = every_state_grid(*board);
        BoardState state = board->fresh(before);
        state.located = 3;
        std::string sent(static_cast<size_t>(board->rows * board->cols), 'R');
        sent.back() = 'X';
        CHECK(board->send(state, sent, replace) == kUnknownState);
        CHECK(state.cells == before);
        CHECK(state.located == 3);
      }
    }
  }

  TEST_CASE("light_rack under a locator keeps the locator, and the new picture shows when it ends") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(blank(*board));
      const int bin = cell(*board, board->first_row, 2);
      state.located = bin;
      REQUIRE(board->send(state, every_state_grid(*board), false) == kOk);
      CHECK(state.located == bin);
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return cell(*board, r, c) == bin ? Color(150, 120, 0) : kBlack;
      });
      state.located = -1;  // the hold runs out
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, every_state_grid(*board), r, c));
      });
    }
  }

  TEST_CASE("replace_rack ends a locator and shows the new picture in one render") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(blank(*board));
      state.located = cell(*board, board->first_row, 2);
      board->render(state);
      REQUIRE(board->send(state, every_state_grid(*board), true) == kOk);
      CHECK(state.located == -1);
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, every_state_grid(*board), r, c));
      });
    }
  }

  TEST_CASE("replace_rack goes straight from one picture to the next, with no dark frame") {
    // The old dashboard paint was clear_all then light_rack: a render of an
    // empty rack in between, which switched every strand off and on again.
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(every_state_grid(*board));
      board->render(state);
      std::string next = every_state_grid(*board);
      std::rotate(next.begin(), next.begin() + 1, next.end());
      REQUIRE(board->send(state, next, true) == kOk);
      std::vector<bool> was_on;
      for (const Strand &strand : state.strands) was_on.push_back(strand.on);
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, next, r, c));
      });
      // A strand lit before and after was never switched.
      for (size_t i = 0; i < state.strands.size(); i++)
        if (was_on[i]) CHECK(state.strands[i].on == board->lit(board->first_row + static_cast<int>(i)));
    }
  }

  TEST_CASE("the boards agree about every grid") {
    for (bool replace : {false, true}) {
      for (const std::string &sent : {std::string(), std::string("R"), std::string(49, 'R'),
                                      std::string(181, 'R'), std::string(182, 'r'),
                                      std::string(183, 'R'), std::string(182, '?')}) {
        uint8_t a[182] = {}, b[182] = {};
        int la = 5, lb = 5;
        bool ma = true, mb = true;
        CHECK(rack1a::picture(sent, replace, a, &la, &ma) ==
              rack1b::picture(sent, replace, b, &lb, &mb));
        CHECK(std::memcmp(a, b, sizeof a) == 0);
        CHECK(la == lb);
        CHECK(ma == mb);
      }
      // Rack 2 is a different size: the same letters over its own envelope.
      for (int c = 1; c < 128; c++) {
        const char letter = static_cast<char>(c);
        uint8_t a[182] = {}, r2[49] = {};
        int la = 5, l2 = 5;
        bool ma = true, m2 = true;
        CAPTURE(c);
        CHECK(rack1a::picture(std::string(182, letter), replace, a, &la, &ma) ==
              rack2::picture(std::string(49, letter), replace, r2, &l2, &m2));
        CHECK(a[0] == r2[0]);
        CHECK(la == l2);
        CHECK(ma == m2);
      }
    }
  }
}

TEST_SUITE("manual control") {
  /// A board showing `grid` in Automatic, then put under manual control,
  /// with row 0 set to a colour by hand and row 1 dimmed by hand.
  BoardState under_manual(const Board &board, const std::string &grid) {
    BoardState state = board.fresh(grid);
    board.render(state);
    state.manual = true;
    state.strands[0].effect = kNoEffect;
    state.strands[0].on = true;
    state.strands[0].own_colour = Color(255, 0, 255);
    state.strands[1].brightness = 0.5f;
    return state;
  }

  /// What a board under manual control shows: row 0 the hand-set colour, row
  /// 1 the picture at half brightness, every other row the picture.
  template <typename Picture>
  auto manual_frame(const Board &board, Picture picture_at) {
    return [&board, picture_at](int r, int c) {
      if (r == board.first_row) return Color(255, 0, 255);
      const Color full = picture_at(r, c);
      if (r == board.first_row + 1)
        return Color(static_cast<int>(full.r * 0.5f + 0.5f), static_cast<int>(full.g * 0.5f + 0.5f),
                     static_cast<int>(full.b * 0.5f + 0.5f));
      return full;
    };
  }

  std::string lit_rack(const Board &board) {
    // Every row lit, so every strand is on before manual control starts.
    std::string grid = every_state_grid(board);
    for (int r = 0; r < board.rows; r++) grid[static_cast<size_t>(cell(board, r, 0))] = 'R';
    return grid;
  }

  TEST_CASE("a background repaint under manual control changes no pixel") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      const std::string before = lit_rack(*board);
      BoardState state = under_manual(*board, before);
      const auto expected = manual_frame(*board, [&](int r, int c) {
        return palette(state_at(*board, before, r, c));
      });
      check_every_pixel(*board, board->render(state), expected);

      std::string next(static_cast<size_t>(board->rows * board->cols), 'P');
      REQUIRE(board->send(state, next, false) == 0);  // light_rack
      CHECK(state.manual);
      check_every_pixel(*board, board->render(state), expected);
    }
  }

  TEST_CASE("a locator's hold running out under manual control changes no pixel") {
    for (const Board *board : kBoards) {
      const std::string before = lit_rack(*board);
      BoardState state = under_manual(*board, before);
      state.located = -1;
      check_every_pixel(*board, board->render(state), manual_frame(*board, [&](int r, int c) {
        return palette(state_at(*board, before, r, c));
      }));
    }
  }

  TEST_CASE("a firmware update is dark under manual control too") {
    for (const Board *board : kBoards) {
      BoardState state = under_manual(*board, lit_rack(*board));
      state.updating = true;
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });
      for (const Strand &strand : state.strands) CHECK_FALSE(strand.on);
    }
  }

  TEST_CASE("replace_rack ends manual control: every row back on the picture, at full brightness") {
    for (const Board *board : kBoards) {
      BoardState state = under_manual(*board, lit_rack(*board));
      const std::string next = every_state_grid(*board);
      REQUIRE(board->send(state, next, true) == 0);
      CHECK_FALSE(state.manual);
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, next, r, c));
      });
      for (const Strand &strand : state.strands) {
        if (strand.on) {
          CHECK(strand.effect == kRackEffect);
          CHECK(strand.brightness == doctest::Approx(1.0f));
        }
      }
    }
  }

  TEST_CASE("light_rack does not end manual control, and a refused replace_rack does not either") {
    for (const Board *board : kBoards) {
      BoardState state = under_manual(*board, lit_rack(*board));
      REQUIRE(board->send(state, every_state_grid(*board), false) == 0);
      CHECK(state.manual);
      CHECK(board->send(state, "R", true) != 0);
      CHECK(state.manual);
    }
  }

  TEST_CASE("in Automatic a row dimmed by hand is put back to full brightness") {
    for (const Board *board : kBoards) {
      const std::string grid = lit_rack(*board);
      BoardState state = board->fresh(grid);
      board->render(state);
      state.strands[1].brightness = 0.3f;
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, grid, r, c));
      });
    }
  }
}


// =============================================================================
// The pulsing locator
// =============================================================================
//
// What it is meant to look like, written out rather than taken from the code:
// the located bin breathes smoothly between 100 % and 20 % of its colour, a
// raised cosine that starts at full brightness when light_bin lands, dims to
// 20 % half a period later and is back at full after one period. The default
// period is two seconds. A channel that is lit never rounds down to dark, so
// the strand is never sent an all-black frame mid-pulse and the LED rail stays
// claimed.

TEST_SUITE("pulsing locator") {
  constexpr uint32_t kDefaultPeriod = 2000;
  const Color kLocator(150, 120, 0);
  const double kPi = 3.14159265358979323846;

  /// The brightness the spec asks for, `t` ms into a pulse of `period` ms.
  double spec_level(uint32_t t, uint32_t period) {
    if (period == 0) return 1.0;
    const double phase = static_cast<double>(t % period) / static_cast<double>(period);
    return 0.2 + 0.8 * 0.5 * (1.0 + std::cos(2.0 * kPi * phase));
  }

  /// A colour at that brightness: each lit channel scaled and rounded, never
  /// below 1; a dark channel stays dark.
  Color spec_dim(Color full, double lvl) {
    auto ch = [lvl](uint8_t c) -> int {
      if (c == 0) return 0;
      const long v = std::lround(c * lvl);
      return static_cast<int>(v < 1 ? 1 : v);
    };
    return Color(ch(full.r), ch(full.g), ch(full.b));
  }

  /// A board showing its overview, then located on `bin` at `at` ms with the
  /// board's own locator colour, as the dashboard does it.
  BoardState located(const Board &board, int bin, uint32_t at, Color colour = Color(150, 120, 0)) {
    BoardState state = board.fresh(every_state_grid(board));
    state.now = at > 5000 ? at - 5000 : 0;
    board.render(state);
    state.now = at;
    board.locate(state, bin, colour);
    board.render(state);
    return state;
  }

  /// The bin the tests locate on `board`: its last row, second bin.
  int test_bin(const Board &board) { return cell(board, board.first_row + board.node_rows - 1, 1); }

  /// A pixel of that bin, from geometry: the first whose centre lies in it.
  size_t test_pixel(const Board &board) {
    int p = 0;
    while (board.column_of(p) != 1) p++;
    return static_cast<size_t>(p);
  }

  /// Only `bin` lit, in `colour`.
  auto only(const Board &board, int bin, Color colour) {
    return [&board, bin, colour](int r, int c) { return cell(board, r, c) == bin ? colour : kBlack; };
  }

  TEST_CASE("the located bin breathes from full down to 20 % and back over two seconds") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      const int bin = test_bin(*board);
      const uint32_t at = 777777;
      BoardState state = located(*board, bin, at);
      // The ends of the breath exactly; everything between to within one
      // step of rounding.
      state.now = at;
      check_every_pixel(*board, board->frame(state), only(*board, bin, kLocator));
      state.now = at + kDefaultPeriod / 2;
      check_every_pixel(*board, board->frame(state), only(*board, bin, Color(30, 24, 0)));
      state.now = at + kDefaultPeriod;
      check_every_pixel(*board, board->frame(state), only(*board, bin, kLocator));
      for (uint32_t t = 0; t <= 2 * kDefaultPeriod; t += 100) {
        CAPTURE(t);
        state.now = at + t;
        check_every_pixel(*board, board->frame(state),
                          only(*board, bin, spec_dim(kLocator, spec_level(t, kDefaultPeriod))), 1);
      }
    }
  }

  TEST_CASE("a colour sent with light_bin breathes the same way") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      const Color sent(10, 200, 40);
      BoardState state = located(*board, bin, 1000, sent);
      state.now = 1000 + kDefaultPeriod / 2;
      check_every_pixel(*board, board->frame(state), only(*board, bin, Color(2, 40, 8)));
      state.now = 1000 + kDefaultPeriod / 4;
      check_every_pixel(*board, board->frame(state),
                        only(*board, bin, spec_dim(sent, spec_level(kDefaultPeriod / 4, kDefaultPeriod))), 1);
    }
  }

  TEST_CASE("the breathing curve: full at the start, 20 % half way, smooth and periodic, for any period") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      for (uint32_t period : {500u, 1000u, 2000u, 3500u, 10000u}) {
        CAPTURE(period);
        CHECK(board->level(0, period) == doctest::Approx(1.0f));
        CHECK(board->level(period / 2, period) == doctest::Approx(0.2f).epsilon(0.001));
        CHECK(board->level(period, period) == doctest::Approx(1.0f));
        float before = board->level(0, period);
        for (uint32_t t = 0; t < period; t++) {
          CAPTURE(t);
          const float now = board->level(t, period);
          CHECK(now >= 0.2f - 1e-4f);
          CHECK(now <= 1.0f + 1e-4f);
          CHECK(now == doctest::Approx(spec_level(t, period)).epsilon(0.001));
          // Falling for the first half, rising for the second.
          if (t > 0 && t <= period / 2) CHECK(now <= before + 1e-6f);
          if (t > period / 2) CHECK(now >= before - 1e-6f);
          CHECK(board->level(t + period, period) == doctest::Approx(now).epsilon(0.001));
          before = now;
        }
      }
      // Period 0 turns the pulse off: a steady locator.
      for (uint32_t t : {0u, 1u, 999u, 4000000000u}) CHECK(board->level(t, 0) == doctest::Approx(1.0f));
    }
  }

  TEST_CASE("a lit channel never dims to dark, so a pulse never sends an all-black frame") {
    for (const Board *board : kBoards) {
      CHECK(board->dimmed(Color(1, 1, 0), 0.2f) == Color(1, 1, 0));
      CHECK(board->dimmed(Color(2, 0, 3), 0.2f) == Color(1, 0, 1));
      CHECK(board->dimmed(Color(150, 120, 0), 0.2f) == Color(30, 24, 0));
      CHECK(board->dimmed(Color(255, 255, 255), 1.0f) == Color(255, 255, 255));
      CHECK(board->dimmed(Color(0, 0, 0), 1.0f) == Color(0, 0, 0));

      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0, Color(1, 0, 1));
      for (uint32_t t = 0; t < kDefaultPeriod; t += 20) {
        state.now = t;
        check_every_pixel(*board, board->frame(state), only(*board, bin, Color(1, 0, 1)));
      }
    }
  }

  TEST_CASE("frames 20 ms apart change by a few steps at most: a breath, not a flash") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0);
      const int strand = board->node_rows - 1;
      const size_t pixel = test_pixel(*board);
      Color before = board->frame(state)[static_cast<size_t>(strand)][pixel];
      REQUIRE(before == kLocator);
      for (uint32_t t = 20; t <= 2 * kDefaultPeriod; t += 20) {
        state.now = t;
        const Color now = board->frame(state)[static_cast<size_t>(strand)][pixel];
        CAPTURE(t);
        CHECK(close(now, before, 5));
        before = now;
      }
    }
  }

  TEST_CASE("the pulse runs on the board alone: no strand is called while it breathes") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0);
      // The breathing row runs Locate, the fast effect; every other row is
      // dark under a locator.
      for (int i = 0; i < board->node_rows; i++) {
        const Strand &strand = state.strands[static_cast<size_t>(i)];
        if (board->first_row + i == bin / board->cols) {
          CHECK(strand.on);
          CHECK(strand.effect == kLocateEffect);
        } else {
          CHECK_FALSE(strand.on);
        }
      }
      // Frames alone animate it; a render half way through, as a background
      // repaint would cause, calls nothing.
      std::vector<Color> seen;
      for (uint32_t t = 0; t <= kDefaultPeriod; t += 20) {
        state.now = t;
        seen.push_back(board->frame(state)[static_cast<size_t>(board->node_rows - 1)][test_pixel(*board)]);
      }
      CHECK(std::count(seen.begin(), seen.end(), seen.front()) < static_cast<long>(seen.size()));
      state.now = 1234;
      board->render(state);
      CHECK(board->calls == 0);
    }
  }

  TEST_CASE("a dashboard paint ends the pulse in the very next frame") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0);
      state.now = 700;  // mid-breath
      board->frame(state);
      std::string next = every_state_grid(*board);
      std::rotate(next.begin(), next.begin() + 3, next.end());
      REQUIRE(board->send(state, next, true) == 0);  // replace_rack
      // The same millisecond: no dimmed pixel left anywhere.
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, next, r, c));
      });
      for (const Strand &strand : state.strands)
        if (strand.on) CHECK(strand.effect == kRackEffect);
      for (uint32_t t = 720; t <= 3000; t += 260) {
        state.now = t;
        check_every_pixel(*board, board->frame(state), [&](int r, int c) {
          return palette(state_at(*board, next, r, c));
        });
      }
    }
  }

  TEST_CASE("the hold running out ends the pulse and the overview comes back exactly") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0);
      state.now = 1300;
      state.located = -1;  // hold_locator
      check_every_pixel(*board, board->render(state), [&](int r, int c) {
        return palette(state_at(*board, every_state_grid(*board), r, c));
      });
      for (const Strand &strand : state.strands)
        if (strand.on) CHECK(strand.effect == kRackEffect);
    }
  }

  TEST_CASE("a background light_rack keeps the pulse in step, and its picture shows when the hold ends") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 10000);
      state.now = 10600;
      std::string next(static_cast<size_t>(board->rows * board->cols), 'P');
      REQUIRE(board->send(state, next, false) == 0);  // light_rack
      board->render(state);
      CHECK(board->calls == 0);
      for (uint32_t t = 600; t <= 2600; t += 250) {
        CAPTURE(t);
        state.now = 10000 + t;
        check_every_pixel(*board, board->frame(state),
                          only(*board, bin, spec_dim(kLocator, spec_level(t, kDefaultPeriod))), 1);
      }
      state.located = -1;
      check_every_pixel(*board, board->render(state), [](int, int) { return kPast; });
    }
  }

  TEST_CASE("locating again restarts the breath at full brightness, on the new bin only") {
    for (const Board *board : kBoards) {
      const int first = test_bin(*board);
      const int second = cell(*board, board->first_row, board->cols - 1);
      BoardState state = located(*board, first, 0);
      state.now = kDefaultPeriod / 2;  // the first bin at its dimmest
      board->locate(state, second, kLocator);
      check_every_pixel(*board, board->render(state), only(*board, second, kLocator));
      state.now += kDefaultPeriod / 2;
      check_every_pixel(*board, board->frame(state), only(*board, second, Color(30, 24, 0)));

      // The same bin again restarts it too.
      board->locate(state, second, kLocator);
      check_every_pixel(*board, board->render(state), only(*board, second, kLocator));
    }
  }

  TEST_CASE("a board that comes back breathes from the light_bin Home Assistant sends again") {
    // Recovery after a reconnect: the board rebooted dark, and the paint
    // blueprint sends the picture, then light_bin for the hold that is left.
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      BoardState state = board->fresh(std::string(static_cast<size_t>(board->rows * board->cols), '.'));
      state.now = 4321;
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });
      REQUIRE(board->send(state, every_state_grid(*board), false) == 0);
      board->render(state);
      board->locate(state, bin, kLocator);
      check_every_pixel(*board, board->render(state), only(*board, bin, kLocator));
      state.now = 4321 + kDefaultPeriod / 2;
      check_every_pixel(*board, board->frame(state), only(*board, bin, Color(30, 24, 0)));
    }
  }

  TEST_CASE("the pulse keeps time across the 49.7-day wrap of millis()") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      const uint32_t at = UINT32_MAX - 999u;  // 1000 ms before the wrap
      BoardState state = located(*board, bin, at);
      state.now = 0;  // wrapped: 1000 ms later
      check_every_pixel(*board, board->frame(state), only(*board, bin, Color(30, 24, 0)));
      state.now = 1000;
      check_every_pixel(*board, board->frame(state), only(*board, bin, kLocator));
    }
  }

  TEST_CASE("manual control holds the locator steady, and Automatic picks the breath up again") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0);
      state.now = 500;
      state.manual = true;  // set_manual_control
      board->render(state);
      CHECK(board->calls == 0);
      for (uint32_t t = 500; t <= 2500; t += 250) {
        state.now = t;
        check_every_pixel(*board, board->frame(state), only(*board, bin, kLocator));
      }
      state.now = 3000;
      state.manual = false;
      board->render(state);
      check_every_pixel(*board, board->frame(state), only(*board, bin, Color(30, 24, 0)));
    }
  }

  TEST_CASE("a firmware update puts the pulse out, and an aborted one brings it back in step") {
    for (const Board *board : kBoards) {
      const int bin = test_bin(*board);
      BoardState state = located(*board, bin, 0);
      state.now = 300;
      state.updating = true;
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });
      for (const Strand &strand : state.strands) CHECK_FALSE(strand.on);
      state.now = 5000;
      state.updating = false;
      check_every_pixel(*board, board->render(state),
                        only(*board, bin, spec_dim(kLocator, spec_level(5000, kDefaultPeriod))), 1);
    }
  }

  TEST_CASE("a locator on the other half of rack 1 leaves this half dark, with no Locate strand") {
    BoardState on_a = located(kRack1a, cell(kRack1a, 10, 4), 0);  // K5, on 1B
    BoardState on_b = located(kRack1b, cell(kRack1b, 10, 4), 0);
    for (uint32_t t : {0u, 500u, 1000u}) {
      on_a.now = on_b.now = t;
      check_every_pixel(kRack1a, kRack1a.frame(on_a), [](int, int) { return kBlack; });
      check_every_pixel(kRack1b, kRack1b.frame(on_b), only(kRack1b, cell(kRack1b, 10, 4),
                                                         spec_dim(kLocator, spec_level(t, kDefaultPeriod))), 1);
    }
    for (const Strand &strand : on_a.strands) CHECK_FALSE(strand.on);
  }

  TEST_CASE("which row runs Locate, and which bin breathes") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      for (int row = 0; row < board->rows; row++) {
        CHECK(board->effect_for(-1, row) == kRackEffect);
        for (int col : {0, board->cols - 1}) {
          const int bin = cell(*board, row, col);
          CHECK(board->effect_for(bin, row) == kLocateEffect);
          CHECK(board->effect_for(bin, (row + 1) % board->rows) == kRackEffect);
        }
      }
      // Hands off (manual) or updating: nothing breathes.
      CHECK(board->target(5, false, false, 2000) == 5);
      CHECK(board->target(-1, false, false, 2000) == -1);
      CHECK(board->target(5, true, false, 2000) == -1);
      CHECK(board->target(5, false, true, 2000) == -1);
      CHECK(board->target(5, true, true, 2000) == -1);
    }
  }

  TEST_CASE("light_bin starts a pulse now, ends manual control, and keeps the colour") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(every_state_grid(*board));
      state.manual = true;
      state.now = 98765;
      board->locate(state, 7, Color(1, 2, 3));
      CHECK(state.located == 7);
      CHECK(state.started == 98765);
      CHECK(state.locator == Color(1, 2, 3));
      CHECK_FALSE(state.manual);
    }
  }

  TEST_CASE("the boards agree about the pulse") {
    for (uint32_t t = 0; t < 4000; t += 7) {
      CHECK(kRack1a.level(t, 2000) == kRack1b.level(t, 2000));
      CHECK(kRack1a.level(t, 2000) == kRack2.level(t, 2000));
    }
    for (int c = 0; c < 256; c += 5) {
      const Color full(c, 255 - c, c / 2);
      CHECK(kRack1a.dimmed(full, 0.37f) == kRack1b.dimmed(full, 0.37f));
      CHECK(kRack1a.dimmed(full, 0.37f) == kRack2.dimmed(full, 0.37f));
    }
  }
}


// =============================================================================
// Brightness, Ambient and the steady locator (0.0.47)
// =============================================================================
//
// The oracle for a level is written out here, not taken from the code: a
// channel is scaled to level/100 and rounded half up, and a channel that is
// lit stays lit, however low the level - a bin that holds a bottle never
// sends a black frame. A level outside 1-100 counts as the nearest end.

/// `channel` at `level` %, by the rule above.
int oracle_channel(int channel, int level) {
  const int at = level < 1 ? 1 : (level > 100 ? 100 : level);
  if (channel == 0) return 0;
  const int scaled = (channel * at + 50) / 100;
  return scaled < 1 ? 1 : scaled;
}
Color oracle_scale(Color full, int level) {
  return Color(oracle_channel(full.r, level), oracle_channel(full.g, level),
               oracle_channel(full.b, level));
}

const int kPresetLevels[] = {1, 10, 25, 50, 80, 100};

/// A grid of every state and `W`, in a pattern that differs on every row.
std::string every_state_and_ambient_grid(const Board &board) {
  const std::string letters = ".NARUPW";
  std::string grid;
  for (int row = 0; row < board.rows; row++)
    for (int col = 0; col < board.cols; col++)
      grid += letters[static_cast<size_t>((row * 5 + col * 3 + row * col) % 7)];
  return grid;
}

TEST_SUITE("brightness: every pixel at every level") {
  TEST_CASE("a colour at a level: the oracle, for every channel and every level, on every board") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      for (int level = 1; level <= 100; level++) {
        for (int c = 0; c < 256; c++) {
          const Color full(c, 255 - c, c / 3);
          REQUIRE(board->scale(full, level) == oracle_scale(full, level));
        }
      }
    }
  }

  TEST_CASE("a level outside 1-100 counts as the nearest end") {
    for (const Board *board : kBoards) {
      const Color amber(150, 55, 0);
      CHECK(board->scale(amber, 0) == board->scale(amber, 1));
      CHECK(board->scale(amber, -40) == board->scale(amber, 1));
      CHECK(board->scale(amber, 101) == amber);
      CHECK(board->scale(amber, 1000) == amber);
      CHECK(board->scale(amber, 100) == amber);
    }
  }

  TEST_CASE("at 1 % every palette colour and the ambient colour stay lit, never black") {
    for (const Board *board : kBoards) {
      for (char state : std::string("NARUP")) {
        const Color dim = board->scale(palette(state), 1);
        CAPTURE(state);
        CHECK((dim.r | dim.g | dim.b) != 0);
      }
      const Color warm = board->scale(Color(255, 140, 40), 1);
      CHECK(warm == Color(3, 1, 1));
      CHECK(board->scale(palette('U'), 1) == Color(2, 1, 0));
    }
  }

  TEST_CASE("the overview at each preset level, on every pixel of every board") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_grid(*board);
      for (int level : kPresetLevels) {
        CAPTURE(level);
        BoardState state = board->fresh(grid);
        state.level = level;
        const Frame frame = board->render(state);
        check_every_pixel(*board, frame, [&](int row, int col) {
          return oracle_scale(palette(state_at(*board, grid, row, col)), level);
        });
      }
    }
  }

  TEST_CASE("an occupied bin at 1 % keeps its row switched on") {
    for (const Board *board : kBoards) {
      std::string grid(static_cast<size_t>(board->rows * board->cols), '.');
      const int row = board->first_row + 2;
      grid[static_cast<size_t>(cell(*board, row, 0))] = 'N';
      BoardState state = board->fresh(grid);
      state.level = 1;
      board->render(state);
      CHECK(state.strands[2].on);
      CHECK(state.strands[2].effect == kRackEffect);
    }
  }

  TEST_CASE("W is drawn in the ambient colour at the overview level, gaps of the grid stay dark") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_and_ambient_grid(*board);
      for (int level : kPresetLevels) {
        CAPTURE(level);
        BoardState state = board->fresh(grid);
        state.level = level;
        const Frame frame = board->render(state);
        check_every_pixel(*board, frame, [&](int row, int col) {
          const char letter = state_at(*board, grid, row, col);
          return oracle_scale(letter == 'W' ? Color(255, 140, 40) : palette(letter), level);
        });
      }
    }
  }

  TEST_CASE("an ambient colour set from Home Assistant is the one drawn") {
    for (const Board *board : kBoards) {
      const std::string grid(static_cast<size_t>(board->rows * board->cols), 'W');
      BoardState state = board->fresh(grid);
      state.ambient = Color(200, 90, 10);
      state.level = 25;
      const Frame frame = board->render(state);
      check_every_pixel(*board, frame, [&](int, int) { return Color(50, 23, 3); });
    }
  }

  TEST_CASE("the grid takes W in either case and stores it upper case") {
    for (const Board *board : kBoards) {
      std::string sent(static_cast<size_t>(board->rows * board->cols), 'w');
      sent[0] = 'W';
      BoardState state = board->fresh(std::string(sent.size(), '.'));
      CHECK(board->send(state, sent, true) == 0);
      CHECK(state.cells == std::string(sent.size(), 'W'));
    }
  }

  TEST_CASE("the locator has its own level: dim overview, full locator") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_grid(*board);
      BoardState state = board->fresh(grid);
      state.level = 10;
      const int bin = cell(*board, board->first_row + 1, 2);
      board->locate(state, bin, Color(150, 120, 0));
      // Steady, so the frame is the locator's colour and nothing else.
      state.pulse_ms = 0;
      for (int locate_level : {100, 30, 1}) {
        CAPTURE(locate_level);
        state.locate_level = locate_level;
        const Frame frame = board->render(state);
        check_every_pixel(*board, frame, [&](int row, int col) {
          return cell(*board, row, col) == bin ? oracle_scale(Color(150, 120, 0), locate_level)
                                               : kBlack;
        });
      }
    }
  }

  TEST_CASE("when the locator ends the overview comes back at the level set meanwhile") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_and_ambient_grid(*board);
      BoardState state = board->fresh(grid);
      state.level = 80;
      board->locate(state, cell(*board, board->first_row, 0), Color(150, 120, 0));
      board->render(state);
      state.level = 25;  // changed while the locator runs
      board->render(state);
      state.located = -1;  // the hold runs out
      const Frame frame = board->render(state);
      check_every_pixel(*board, frame, [&](int row, int col) {
        const char letter = state_at(*board, grid, row, col);
        return oracle_scale(letter == 'W' ? Color(255, 140, 40) : palette(letter), 25);
      });
    }
  }

  TEST_CASE("a firmware update is dark at any level, and the picture returns at that level") {
    for (const Board *board : kBoards) {
      const std::string grid = every_state_grid(*board);
      BoardState state = board->fresh(grid);
      state.level = 50;
      state.updating = true;
      check_every_pixel(*board, board->render(state), [](int, int) { return kBlack; });
      state.updating = false;
      check_every_pixel(*board, board->render(state), [&](int row, int col) {
        return oracle_scale(palette(state_at(*board, grid, row, col)), 50);
      });
    }
  }

  TEST_CASE("the breath runs between 20 % and 100 % of the locator's own level") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(std::string(static_cast<size_t>(board->rows * board->cols), '.'));
      const int bin = cell(*board, board->first_row, 0);
      state.locate_level = 50;
      board->locate(state, bin, Color(150, 120, 0));
      board->render(state);
      const Color at_level = oracle_scale(Color(150, 120, 0), 50);  // (75, 60, 0)
      state.now = state.started;
      const Frame start = board->frame(state);
      state.now = state.started + 1000;  // half a breath
      const Frame half = board->frame(state);
      const int led = board->fed_from_last_column ? board->strand_leds - 1 : 0;
      CHECK(start[0][static_cast<size_t>(led)] == at_level);
      CHECK(half[0][static_cast<size_t>(led)] == board->dimmed(at_level, 0.2f));
    }
  }
}

TEST_SUITE("the steady locator") {
  TEST_CASE("with locate_pulse_ms 0 nothing breathes, so the located row runs Rack, not Locate") {
    for (const Board *board : kBoards) {
      CAPTURE(board->name);
      for (int row = 0; row < board->rows; row++) {
        const int bin = cell(*board, row, 0);
        CHECK(board->target(bin, false, false, 0) == -1);
        CHECK(board->effect_for(board->target(bin, false, false, 0), row) == kRackEffect);
        CHECK(board->effect_for(board->target(bin, false, false, 2000), row) == kLocateEffect);
      }
    }
  }

  TEST_CASE("a steady locator shows its bin at full colour on every frame, and no strand is called again") {
    for (const Board *board : kBoards) {
      BoardState state = board->fresh(std::string(static_cast<size_t>(board->rows * board->cols), '.'));
      state.pulse_ms = 0;
      const int bin = cell(*board, board->first_row, 0);
      board->locate(state, bin, Color(150, 120, 0));
      board->render(state);
      CHECK(state.strands[0].effect == kRackEffect);
      for (uint32_t t : {0u, 500u, 1000u, 1500u}) {
        state.now = state.started + t;
        const Frame frame = board->frame(state);
        const int led = board->fed_from_last_column ? board->strand_leds - 1 : 0;
        CHECK(frame[0][static_cast<size_t>(led)] == Color(150, 120, 0));
      }
      board->render(state);
      CHECK(board->calls == 0);
    }
  }
}

}  // namespace render_test
