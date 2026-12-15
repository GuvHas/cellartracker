// What every pixel of every board shows, from the state the actions leave.
// =============================================================================
//
// The `render` script decides the picture in two steps, and both are blocks of
// C++ in each node's `substitutions:` that this file includes verbatim:
//
//   compose_cells   cell_state + locator + OTA flag -> one colour per bin
//   strand_command  whether a strand is switched on (Rack effect), off, or
//                   left alone
//
// The light's effect then paints the strand with `paint_row`. A strand that is
// off shows nothing, whatever its buffer holds. The harness below runs those
// three blocks for every strand of a board and returns what the strips would
// show, pixel by pixel.
//
// Expectations are not derived from the code under test. The palette is
// written out below, and which bin a pixel belongs to comes from geometry: a
// pixel belongs to the bin its centre lies in, counting 95 mm bins from the
// feed end of a 60 LEDs/m strip.

#include <doctest/doctest.h>

#include <algorithm>
#include <cctype>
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
  bool rack_effect{false};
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
constexpr int kRack = 1;
constexpr int kOff = 2;

// =============================================================================
// One namespace per board, each including its own file's text
// =============================================================================

namespace rack1a {
constexpr int kRows = 14, kCols = 13, kFirstRow = 0, kNodeRows = 7, kStrandLeds = 74;
uint8_t cell_rgb[kRows * kCols * 3];

void compose(const uint8_t *states, int located, Color locator, bool updating) {
#include "rack1a/colour_of.inc"
#include "rack1a/compose_cells.inc"
  compose_cells(states, located, locator, updating, cell_rgb);
}
bool lit(int row) {
#include "rack1a/row_lit.inc"
  return row_lit(cell_rgb, row);
}
int command(bool want_lit, bool is_on, bool running_rack, bool at_full, bool leave_alone) {
#include "rack1a/strand_command.inc"
  return strand_command(want_lit, is_on, running_rack, at_full, leave_alone);
}
bool hands(bool manual_flag, bool updating_flag) {
#include "rack1a/hands_off.inc"
  return hands_off(manual_flag, updating_flag);
}
void paint(FakeLight &it, int kRow) {
#include "rack1a/row_extent.inc"
#include "rack1a/bin_first_led.inc"
#include "rack1a/paint_row.inc"
}
/// light_rack (replace = false) or replace_rack (true): the state they leave.
int picture(const std::string &in_grid, bool in_replace, uint8_t *in_cells, int *in_located,
            bool *in_manual) {
#include "rack1a/state_ok.inc"
#include "rack1a/accept_grid.inc"
#include "rack1a/take_picture.inc"
  return take_picture(in_grid, in_replace, in_cells, in_located, in_manual);
}
}  // namespace rack1a

namespace rack1b {
constexpr int kRows = 14, kCols = 13, kFirstRow = 7, kNodeRows = 7, kStrandLeds = 74;
uint8_t cell_rgb[kRows * kCols * 3];

void compose(const uint8_t *states, int located, Color locator, bool updating) {
#include "rack1b/colour_of.inc"
#include "rack1b/compose_cells.inc"
  compose_cells(states, located, locator, updating, cell_rgb);
}
bool lit(int row) {
#include "rack1b/row_lit.inc"
  return row_lit(cell_rgb, row);
}
int command(bool want_lit, bool is_on, bool running_rack, bool at_full, bool leave_alone) {
#include "rack1b/strand_command.inc"
  return strand_command(want_lit, is_on, running_rack, at_full, leave_alone);
}
bool hands(bool manual_flag, bool updating_flag) {
#include "rack1b/hands_off.inc"
  return hands_off(manual_flag, updating_flag);
}
void paint(FakeLight &it, int kRow) {
#include "rack1b/row_extent.inc"
#include "rack1b/bin_first_led.inc"
#include "rack1b/paint_row.inc"
}
/// light_rack (replace = false) or replace_rack (true): the state they leave.
int picture(const std::string &in_grid, bool in_replace, uint8_t *in_cells, int *in_located,
            bool *in_manual) {
#include "rack1b/state_ok.inc"
#include "rack1b/accept_grid.inc"
#include "rack1b/take_picture.inc"
  return take_picture(in_grid, in_replace, in_cells, in_located, in_manual);
}
}  // namespace rack1b

namespace rack2 {
constexpr int kRows = 7, kCols = 7, kFirstRow = 0, kNodeRows = 7, kStrandLeds = 40;
uint8_t cell_rgb[kRows * kCols * 3];

void compose(const uint8_t *states, int located, Color locator, bool updating) {
#include "rack2/colour_of.inc"
#include "rack2/compose_cells.inc"
  compose_cells(states, located, locator, updating, cell_rgb);
}
bool lit(int row) {
#include "rack2/row_lit.inc"
  return row_lit(cell_rgb, row);
}
int command(bool want_lit, bool is_on, bool running_rack, bool at_full, bool leave_alone) {
#include "rack2/strand_command.inc"
  return strand_command(want_lit, is_on, running_rack, at_full, leave_alone);
}
bool hands(bool manual_flag, bool updating_flag) {
#include "rack2/hands_off.inc"
  return hands_off(manual_flag, updating_flag);
}
void paint(FakeLight &it, int kRow) {
#include "rack2/row_extent.inc"
#include "rack2/bin_first_led.inc"
#include "rack2/paint_row.inc"
}
/// light_rack (replace = false) or replace_rack (true): the state they leave.
int picture(const std::string &in_grid, bool in_replace, uint8_t *in_cells, int *in_located,
            bool *in_manual) {
#include "rack2/state_ok.inc"
#include "rack2/accept_grid.inc"
#include "rack2/take_picture.inc"
  return take_picture(in_grid, in_replace, in_cells, in_located, in_manual);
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
  std::vector<Strand> strands;
};

struct Board {
  const char *name;
  int rows, cols, first_row, node_rows, strand_leds;
  bool fed_from_last_column;
  void (*compose)(const uint8_t *, int, Color, bool);
  bool (*lit)(int);
  int (*command)(bool, bool, bool, bool, bool);
  bool (*hands)(bool, bool);
  void (*paint)(FakeLight &, int);
  int (*picture)(const std::string &, bool, uint8_t *, int *, bool *);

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

  /// One run of `render` followed by one frame of every strand's effect.
  /// The render script's order: whether its hands are off the strands, then
  /// the picture (left as it was when they are), then each strand's command.
  Frame render(BoardState &s) const {
    const bool leave_alone = hands(s.manual, s.updating);
    if (!leave_alone) {
      std::vector<uint8_t> states(s.cells.begin(), s.cells.end());
      compose(states.data(), s.located, s.locator, s.updating);
    }
    Frame frame;
    for (int i = 0; i < node_rows; i++) {
      Strand &strand = s.strands[static_cast<size_t>(i)];
      const int row = first_row + i;
      switch (command(lit(row), strand.on, strand.rack_effect, strand.brightness >= 0.999f,
                      leave_alone)) {
        case kRack:
          strand.on = true;
          strand.rack_effect = true;
          strand.brightness = 1.0f;  // render's turn_on sets full brightness
          break;
        case kOff:
          strand.on = false;
          break;
        default:
          break;
      }
      FakeLight it(strand_leds);
      if (strand.on && strand.rack_effect) {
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

const Board kRack1a{"rack 1A", rack1a::kRows, rack1a::kCols, rack1a::kFirstRow,
                    rack1a::kNodeRows, rack1a::kStrandLeds, false,
                    rack1a::compose, rack1a::lit, rack1a::command, rack1a::hands, rack1a::paint,
                    rack1a::picture};
const Board kRack1b{"rack 1B", rack1b::kRows, rack1b::kCols, rack1b::kFirstRow,
                    rack1b::kNodeRows, rack1b::kStrandLeds, false,
                    rack1b::compose, rack1b::lit, rack1b::command, rack1b::hands, rack1b::paint,
                    rack1b::picture};
const Board kRack2{"rack 2", rack2::kRows, rack2::kCols, rack2::kFirstRow,
                   rack2::kNodeRows, rack2::kStrandLeds, true,
                   rack2::compose, rack2::lit, rack2::command, rack2::hands, rack2::paint,
                    rack2::picture};

const Board *const kBoards[] = {&kRack1a, &kRack1b, &kRack2};

/// The state letter of bin (row, col) in a row-major grid.
char state_at(const Board &board, const std::string &grid, int row, int col) {
  return grid[static_cast<size_t>(row * board.cols + col)];
}

/// Every pixel of every strand of `board` against `expected(row, col)`.
template <typename Expect>
void check_every_pixel(const Board &board, const Frame &frame, Expect expected) {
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
      CHECK(pixels[static_cast<size_t>(p)] == expected(row, col));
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
      // lit, on, running the Rack effect, at full brightness, hands off
      CHECK(board->command(true, false, false, true, false) == kRack);
      CHECK(board->command(true, false, true, true, false) == kRack);
      CHECK(board->command(true, true, false, true, false) == kRack);  // another effect or colour
      CHECK(board->command(true, true, true, true, false) == kKeep);   // already showing the rack
      CHECK(board->command(true, true, true, false, false) == kRack);  // dimmed by hand
      CHECK(board->command(false, true, true, true, false) == kOff);
      CHECK(board->command(false, true, false, true, false) == kOff);
      CHECK(board->command(false, true, true, false, false) == kOff);
      CHECK(board->command(false, false, false, true, false) == kKeep);
      CHECK(board->command(false, false, true, true, false) == kKeep);
      // Hands off: whatever the row and the strand, nothing is called.
      for (int bits = 0; bits < 16; bits++)
        CHECK(board->command(bits & 1, bits & 2, bits & 4, bits & 8, true) == kKeep);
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
      board->compose(states.data(), -1, Color(), false);
      for (int i = 0; i < board->node_rows; i++) {
        const Strand &strand = state.strands[static_cast<size_t>(i)];
        CHECK(board->command(board->lit(board->first_row + i), strand.on, strand.rack_effect,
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
      state.strands[0].rack_effect = false;
      state.strands[0].own_colour = Color(255, 255, 255);
      const Frame frame = board->render(state);
      CHECK(state.strands[0].rack_effect);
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
    rack1a::compose(states.data(), -1, Color(), false);
    rack1b::compose(states.data(), -1, Color(), false);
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
      rack1a::compose(s1.data(), -1, Color(), false);
      rack2::compose(s2.data(), -1, Color(), false);
      CHECK(Color(rack1a::cell_rgb[0], rack1a::cell_rgb[1], rack1a::cell_rgb[2]) ==
            Color(rack2::cell_rgb[0], rack2::cell_rgb[1], rack2::cell_rgb[2]));
    }
  }

  TEST_CASE("strand_command and hands_off are the same rule on every board") {
    for (int bits = 0; bits < 32; bits++) {
      const bool a = bits & 1, b = bits & 2, c = bits & 4, d = bits & 8, e = bits & 16;
      CHECK(kRack1a.command(a, b, c, d, e) == kRack1b.command(a, b, c, d, e));
      CHECK(kRack1a.command(a, b, c, d, e) == kRack2.command(a, b, c, d, e));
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
    state.strands[0].rack_effect = false;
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
          CHECK(strand.rack_effect);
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

}  // namespace render_test
