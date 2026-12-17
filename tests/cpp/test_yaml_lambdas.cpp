// The maths in the ESPHome YAML, compiled and run on a workstation.
// =============================================================================
//
// Every #include of a .inc below is a block of C++ lifted verbatim out of the
// `substitutions:` of examples/esphome/winerack*led.yaml by yaml_lambda.py.
// Nothing in this file retypes the firmware's arithmetic - the wrappers set up
// the same names an addressable_lambda has in scope (`kRow`, `it`, `cell_rgb`)
// and then include the shipped text.
//
// Which is the point: an inline YAML lambda is normally only testable by
// flashing a board. Here the characters that reach the ESP32 are the characters
// doctest runs, so a test cannot pass against a copy that has drifted from what
// ships. If the YAML is edited, this file compiles the edit.
//
// The other half of the harness is FakeLight::operator[], which is std::vector
// ::at: an index past the end of a strand throws here and gets caught, where on
// the board it would write into whatever sits next in RAM.

#define DOCTEST_CONFIG_IMPLEMENT_WITH_MAIN
#include <doctest/doctest.h>

#include <cstring>
#include <set>
#include <string>
#include <vector>
#include <stdexcept>

#include "esphome_stubs.h"

// -----------------------------------------------------------------------------
// Rack 1 - a full 14 rows by 13 columns
// -----------------------------------------------------------------------------
namespace rack1 {

// These mirror the substitutions of the same name. They are duplicated here
// rather than generated because a test that derives its expectations from the
// thing under test proves nothing; the Python suite checks they agree.
constexpr int kRows = 14;
constexpr int kCols = 13;
constexpr int kBinWidthMm = 95;
constexpr int kStripDensity = 60;  // LEDs per metre
constexpr int kFullStrand = 74;    // 13 bins, every row

/// What a lambda sees as `id(cell_rgb)`: the whole envelope, row-major.
uint8_t cell_rgb[kRows * kCols * 3];

void clear_cells() {
  for (uint8_t &channel : cell_rgb) channel = 0;
}

void set_cell(int row, int col, Color colour) {
  uint8_t *rgb = &cell_rgb[static_cast<size_t>((row * kCols + col) * 3)];
  rgb[0] = colour.r;
  rgb[1] = colour.g;
  rgb[2] = colour.b;
}

/// The shipped `bin_first_led`, called. The parameters are named unlike the
/// lambda's so that -Wshadow stays useful over the included text.
int first_led(int at_col, int from_a, int count_a, int from_b, int count_b,
              int *out_leds = nullptr) {
#include "rack1a/bin_first_led.inc"
  return bin_first_led(at_col, from_a, count_a, from_b, count_b, out_leds);
}

struct Extent {
  int first_a;
  int bins_a;
  int first_b;
  int bins_b;
};

/// The shipped `row_extent`, for one row.
Extent extent_of(int kRow) {
#include "rack1a/row_extent.inc"
  return Extent{kFirstA, kBinsA, kFirstB, kBinsB};
}

/// Where bin (row, col) starts on its row's strand, through the shipped table.
int led_of(int row, int col) {
  const Extent e = extent_of(row);
  return first_led(col, e.first_a, e.bins_a, e.first_b, e.bins_b);
}

/// How many LEDs bin (row, col) owns, or 0 if the rack has no such bin.
int leds_of(int row, int col) {
  const Extent e = extent_of(row);
  int leds = 0;
  if (first_led(col, e.first_a, e.bins_a, e.first_b, e.bins_b, &leds) < 0) return 0;
  return leds;
}

/// A whole strand painted by the shipped `paint_row` - the three lines of a
/// light's lambda, in the order the light has them.
void paint(FakeLight &it, int kRow) {
#include "rack1a/row_extent.inc"
#include "rack1a/bin_first_led.inc"
#include "rack1a/paint_row.inc"
}

/// The strand length a row's light declares as `num_leds`.
int strand_leds(int /*row*/) { return kFullStrand; }

bool parse(const char *written, int *out_column, int *out_row) {
#include "rack1a/parse_bin_id.inc"
  return parse_bin_id(written, out_column, out_row);
}

}  // namespace rack1

// -----------------------------------------------------------------------------
// Rack 1's other half - rows H-N, on the second board
// -----------------------------------------------------------------------------
// The same rack in a second file. Everything above reads rack 1A; this exists
// so that 1B's copy of the maths is compiled and run too, not just compared as
// text by the Python suite.
namespace rack1b {

int first_led(int at_col, int from_a, int count_a, int from_b, int count_b,
              int *out_leds = nullptr) {
#include "rack1b/bin_first_led.inc"
  return bin_first_led(at_col, from_a, count_a, from_b, count_b, out_leds);
}

rack1::Extent extent_of(int kRow) {
#include "rack1b/row_extent.inc"
  return rack1::Extent{kFirstA, kBinsA, kFirstB, kBinsB};
}

int led_of(int row, int col) {
  const rack1::Extent e = extent_of(row);
  return first_led(col, e.first_a, e.bins_a, e.first_b, e.bins_b);
}

int leds_of(int row, int col) {
  const rack1::Extent e = extent_of(row);
  int leds = 0;
  if (first_led(col, e.first_a, e.bins_a, e.first_b, e.bins_b, &leds) < 0) return 0;
  return leds;
}

/// 1B paints from the same envelope-wide cell_rgb a lambda on 1A would see.
using rack1::cell_rgb;

void paint(FakeLight &it, int kRow) {
#include "rack1b/row_extent.inc"
#include "rack1b/bin_first_led.inc"
#include "rack1b/paint_row.inc"
}

}  // namespace rack1b

// -----------------------------------------------------------------------------
// Rack 2 - a plain 7 x 7
// -----------------------------------------------------------------------------
namespace rack2 {

constexpr int kRows = 7;
constexpr int kCols = 7;
constexpr int kStrand = 40;  // 7 bins of 95 mm at 60 LEDs/m

uint8_t cell_rgb[kRows * kCols * 3];

int first_led(int at_col, int from_a, int count_a, int from_b, int count_b,
              int *out_leds = nullptr) {
#include "rack2/bin_first_led.inc"
  return bin_first_led(at_col, from_a, count_a, from_b, count_b, out_leds);
}

struct Extent {
  int first_a;
  int bins_a;
  int first_b;
  int bins_b;
};

Extent extent_of(int kRow) {
#include "rack2/row_extent.inc"
  return Extent{kFirstA, kBinsA, kFirstB, kBinsB};
}

int led_of(int row, int col) {
  const Extent e = extent_of(row);
  return first_led(col, e.first_a, e.bins_a, e.first_b, e.bins_b);
}

/// How many LEDs bin (row, col) owns, or 0 if the rack has no such bin.
int leds_of(int row, int col) {
  const Extent e = extent_of(row);
  int leds = 0;
  if (first_led(col, e.first_a, e.bins_a, e.first_b, e.bins_b, &leds) < 0) return 0;
  return leds;
}

void paint(FakeLight &it, int kRow) {
#include "rack2/row_extent.inc"
#include "rack2/bin_first_led.inc"
#include "rack2/paint_row.inc"
}

}  // namespace rack2

// =============================================================================
// LEDs per bin, in logical column order (bin 1 first), as the power model sees
// them. tests/test_board_power_model.py holds the same three tables and checks
// board_power, power.py and its own rendering oracle against them, so the
// Python costing and the firmware's coordinates cannot drift apart. Rack 2 is
// fed from bin 7, so its 5-LED bins fall on bins 3 and 6, not 2 and 5.
// =============================================================================

TEST_SUITE("LEDs per bin for the power model") {
  TEST_CASE("1A, 1B and rack 2, every column") {
    const int rack1_counts[13] = {6, 5, 6, 6, 5, 6, 6, 6, 5, 6, 6, 5, 6};
    const int rack2_counts[7] = {6, 6, 5, 6, 6, 5, 6};
    for (int row = 0; row < 7; row++) {
      for (int col = 0; col < 13; col++) {
        CHECK(rack1::leds_of(row, col) == rack1_counts[col]);
        CHECK(rack1b::leds_of(row, col) == rack1_counts[col]);
      }
      for (int col = 0; col < 7; col++) CHECK(rack2::leds_of(row, col) == rack2_counts[col]);
    }
  }
}

// =============================================================================
// The direction the data line runs
// =============================================================================
//
// The strips run horizontally along the back of the rack, one per bin row, and
// DIN enters at the bin-1 end of every row of rack 1 so that all the feeds come
// up one riser at the side. Bin 1 is pixel 0 and the bin numbers count up along
// the strand from there. Rack 2 is fed from the bin-7 end; see its own suite.

TEST_SUITE("left-to-right indexing") {
  using namespace rack1;

  TEST_CASE("bin 1 of a full row is the first LED on the strand") {
    CHECK(led_of(12, 0) == 0);  // M1
  }

  TEST_CASE("bin 13 of a full row is the last LEDs on the strand") {
    CHECK(led_of(12, 12) == 68);  // M13
    CHECK(68 + leds_of(12, 12) == kFullStrand);
  }

  TEST_CASE("bin numbers count up along the strand") {
    CHECK(led_of(8, 0) == 0);    // I1
    CHECK(led_of(8, 1) == 6);    // I2
    CHECK(led_of(8, 2) == 11);   // I3
    CHECK(led_of(8, 6) == 34);   // I7, the middle of the base
    CHECK(led_of(8, 12) == 68);  // I13
  }

  TEST_CASE("the pixel index rises with the column") {
    for (int col = 1; col < kCols; col++) {
      CAPTURE(col);
      CHECK(led_of(12, col) > led_of(12, col - 1));
    }
  }

  TEST_CASE("every row starts at bin 1, so every feed is at the same side") {
    for (int row = 0; row < kRows; row++) {
      CAPTURE(row);
      CHECK(led_of(row, 0) == 0);
    }
  }
}

// =============================================================================
// 95 mm bins on a 60/m strip
// =============================================================================
//
// A bin is 5.7 LEDs. Giving every bin six would put bin 13 four LEDs - 65 mm -
// past its own wall. The shipped maths places each bin by position instead, so
// these check the thing that matters physically: where the LEDs are.

TEST_SUITE("bins placed by position") {
  using namespace rack1;

  TEST_CASE("every bin owns five or six LEDs") {
    for (int col = 0; col < kCols; col++) {
      CAPTURE(col);
      CHECK(leds_of(12, col) >= 5);
      CHECK(leds_of(12, col) <= 6);
    }
  }

  TEST_CASE("a bin's first LED is within one LED of its wall, all the way along") {
    // In units of 1/2000 m so everything stays an integer: the first LED's
    // centre is (2 * led + 1) * 1000 / density, the wall is 2 * col * width.
    for (int col = 0; col < kCols; col++) {
      CAPTURE(col);
      const int centre = (2 * led_of(12, col) + 1) * 1000;
      const int wall = 2 * col * kBinWidthMm * kStripDensity;
      CHECK(centre - wall >= 0);
      CHECK(centre - wall < 2000);
    }
  }

  TEST_CASE("a full row is the 74 LEDs inside 13 bins") {
    // 13 * 95 mm = 1235 mm, and 74 LEDs at 60/m is 1233 mm.
    int total = 0;
    for (int col = 0; col < kCols; col++) total += leds_of(12, col);
    CHECK(total == kFullStrand);
  }

  TEST_CASE("every LED on every strand belongs to exactly one bin") {
    for (int row = 0; row < kRows; row++) {
      CAPTURE(row);
      std::set<int> owned;
      for (int col = 0; col < kCols; col++) {
        const int first = led_of(row, col);
        for (int i = 0; i < leds_of(row, col); i++) CHECK(owned.insert(first + i).second);
      }
      CHECK(static_cast<int>(owned.size()) == strand_leds(row));
      CHECK(*owned.begin() == 0);
      CHECK(*owned.rbegin() == strand_leds(row) - 1);
    }
  }
}

// =============================================================================
// The section that used to be the U's opening
// =============================================================================
//
// Rack 1 was a U, with no bins at A5-H9, until that section was filled in.
// Rows A-H are now whole rows like I-M: bin 10 is five bins of strip further
// on than it was, and the bins of the old opening have pixels.

TEST_SUITE("the filled-in section") {
  using namespace rack1;

  TEST_CASE("every bin of the old opening has LEDs") {
    for (int row = 0; row < 8; row++) {
      for (int col = 4; col < 9; col++) {
        CAPTURE(row);
        CAPTURE(col);
        CHECK(led_of(row, col) >= 0);
        CHECK(leds_of(row, col) >= 5);
      }
    }
  }

  TEST_CASE("row A is placed exactly like row M") {
    for (int col = 0; col < kCols; col++) {
      CAPTURE(col);
      CHECK(led_of(0, col) == led_of(12, col));
      CHECK(leds_of(0, col) == leds_of(12, col));
    }
  }

  TEST_CASE("bin 10 is where an unbroken strip puts it") {
    CHECK(led_of(0, 9) == 51);  // A10, no longer 23 straight across a jumper
    CHECK(led_of(8, 9) == 51);  // I10
  }
}

// =============================================================================
// A split row, which the maths still supports
// =============================================================================
//
// `bin_first_led` still takes two pieces chained by a jumper with no pixels,
// so a rack with a gap in a row can be described in `rack_table` again. These
// drive it with the old U's row - bins 1-4 and 10-13 - directly.

TEST_SUITE("split rows") {
  using namespace rack1;

  TEST_CASE("the second piece starts on the pixel after the first piece ends") {
    CHECK(first_led(3, 0, 4, 9, 4) == 17);  // bin 4
    CHECK(first_led(9, 0, 4, 9, 4) == 23);  // bin 10, straight across the jumper
    CHECK(first_led(12, 0, 4, 9, 4) == 40); // bin 13
  }

  TEST_CASE("bins in the gap are on neither piece") {
    for (int col = 4; col < 9; col++) {
      CAPTURE(col);
      CHECK(first_led(col, 0, 4, 9, 4) == -1);
    }
  }
}

TEST_SUITE("bounds") {
  using namespace rack1;

  TEST_CASE("a column past the end of the rack is not on any row") {
    CHECK(led_of(12, 13) == -1);
    CHECK(led_of(0, 13) == -1);
    CHECK(led_of(12, 99) == -1);
  }

  TEST_CASE("a negative column is refused rather than indexed backwards") {
    CHECK(led_of(12, -1) == -1);
    CHECK(led_of(0, -1) == -1);
    CHECK(led_of(0, -100) == -1);
  }

  TEST_CASE("a row with no bins has no LEDs") {
    CHECK(first_led(0, 0, 0, 0, 0) == -1);
    CHECK(first_led(0, 0, -3, 0, 0) == -1);
  }

  TEST_CASE("a lone second piece starts at pixel 0") {
    // Not a row this rack has, but the formula should not invent a first piece.
    CHECK(first_led(9, 0, 0, 9, 4) == 0);
  }

  TEST_CASE("no bin ever runs past the end of its own strand") {
    for (int row = 0; row < kRows; row++) {
      const int leds = strand_leds(row);
      for (int col = 0; col < kCols; col++) {
        CAPTURE(row);
        CAPTURE(col);
        const int first = led_of(row, col);
        if (first < 0) continue;
        CHECK(first + leds_of(row, col) <= leds);
      }
    }
  }

  TEST_CASE("two bins on one row never light the same LED") {
    for (int row = 0; row < kRows; row++) {
      std::set<int> lit;
      int expected = 0;
      for (int col = 0; col < kCols; col++) {
        const int first = led_of(row, col);
        if (first < 0) continue;
        expected += leds_of(row, col);
        for (int i = 0; i < leds_of(row, col); i++) {
          CAPTURE(row);
          CAPTURE(col);
          CHECK(lit.insert(first + i).second);
        }
      }
      CHECK(static_cast<int>(lit.size()) == expected);
    }
  }
}

// =============================================================================
// The row table
// =============================================================================

TEST_SUITE("row extents") {
  using namespace rack1;

  TEST_CASE("every row is one piece of thirteen") {
    for (int row = 0; row < kRows; row++) {
      CAPTURE(row);
      const Extent e = extent_of(row);
      CHECK(e.first_a == 0);
      CHECK(e.bins_a == 13);
      CHECK(e.bins_b == 0);
    }
  }

  TEST_CASE("a row outside the rack carries nothing") {
    // kRow is a literal in each light, so this cannot happen from a strand -
    // but light_bin passes a row that came off the network.
    for (int row : {-1, 14, 9999}) {
      CAPTURE(row);
      CHECK(extent_of(row).bins_a == 0);
      CHECK(extent_of(row).bins_b == 0);
    }
  }

  TEST_CASE("the rack has all 182 bins of its 14 by 13 envelope") {
    int bins = 0;
    for (int row = 0; row < kRows; row++) bins += extent_of(row).bins_a + extent_of(row).bins_b;
    CHECK(bins == 182);
    CHECK(kRows * kCols == 182);
  }

  TEST_CASE("the strands add up to 1036 pixels") {
    int total = 0;
    for (int row = 0; row < kRows; row++) total += strand_leds(row);
    CHECK(total == 1036);
  }
}

// =============================================================================
// The painter, as shipped
// =============================================================================

TEST_SUITE("painting a strand") {
  using namespace rack1;

  TEST_CASE("bin 1 lands on the first LEDs") {
    clear_cells();
    set_cell(12, 0, Color(0, 110, 0));  // M1, ready
    FakeLight it(kFullStrand);
    paint(it, 12);

    for (int i = 0; i < 6; i++) {
      CAPTURE(i);
      CHECK(it[i] == Color(0, 110, 0));
    }
    CHECK(it[6].is_black());  // bin 2's first LED
    CHECK(it.lit() == 6);
  }

  TEST_CASE("bin 13 lands on the last LEDs") {
    clear_cells();
    set_cell(12, 12, Color(140, 0, 0));  // M13, past its window
    FakeLight it(kFullStrand);
    paint(it, 12);

    CHECK(it[kFullStrand - 1] == Color(140, 0, 0));
    CHECK(it[68] == Color(140, 0, 0));
    CHECK(it[67].is_black());
    CHECK(it.lit() == 6);
  }

  TEST_CASE("neighbouring bins meet at their wall, with no LED shared") {
    // The bin wall between them is the divider; there is no dark gap to keep.
    clear_cells();
    set_cell(12, 0, Color(0, 110, 0));   // M1
    set_cell(12, 1, Color(140, 0, 0));   // M2
    FakeLight it(kFullStrand);
    paint(it, 12);

    CHECK(it[5] == Color(0, 110, 0));
    CHECK(it[6] == Color(140, 0, 0));
    CHECK(it[10] == Color(140, 0, 0));
    CHECK(it[11].is_black());
    CHECK(it.lit() == 6 + 5);
  }

  TEST_CASE("a row of the old arms paints all thirteen bins") {
    clear_cells();
    for (int col = 0; col < kCols; col++) set_cell(2, col, Color(0, 45, 120));
    FakeLight it(kFullStrand);
    paint(it, 2);

    CHECK(it.lit() == kFullStrand);  // every pixel on it belongs to a bin
    CHECK(it[0] == Color(0, 45, 120));
    CHECK(it[kFullStrand - 1] == Color(0, 45, 120));
  }

  TEST_CASE("a bin in the old opening is drawn") {
    clear_cells();
    set_cell(0, 6, Color(150, 55, 0));  // A7
    FakeLight it(kFullStrand);
    paint(it, 0);
    CHECK(it.lit() == leds_of(0, 6));
    CHECK(it[led_of(0, 6)] == Color(150, 55, 0));
  }

  TEST_CASE("no row can write past the end of its strand") {
    // The bug this whole harness exists for. FakeLight indexes through
    // vector::at, so an overrun throws instead of quietly corrupting the
    // next strand's buffer.
    clear_cells();
    for (int row = 0; row < kRows; row++)
      for (int col = 0; col < kCols; col++) set_cell(row, col, Color(150, 55, 0));

    for (int row = 0; row < kRows; row++) {
      CAPTURE(row);
      FakeLight it(strand_leds(row));
      CHECK_NOTHROW(paint(it, row));
    }
  }

  TEST_CASE("a fully lit rack lights every LED of every bin and no others") {
    clear_cells();
    for (int row = 0; row < kRows; row++)
      for (int col = 0; col < kCols; col++) set_cell(row, col, Color(150, 55, 0));

    int lit = 0;
    for (int row = 0; row < kRows; row++) {
      FakeLight it(strand_leds(row));
      paint(it, row);
      lit += it.lit();
    }
    CHECK(lit == 1036);  // every powered pixel: there are no gaps
  }

  TEST_CASE("painting clears what was there before") {
    clear_cells();
    set_cell(12, 0, Color(0, 110, 0));
    FakeLight it(kFullStrand);
    paint(it, 12);
    CHECK(it.lit() == 6);

    clear_cells();
    paint(it, 12);
    CHECK(it.lit() == 0);
  }
}

// =============================================================================
// Rack 1's two boards
// =============================================================================

TEST_SUITE("the two halves of rack 1") {
  TEST_CASE("both halves place every bin of the rack on the same LEDs") {
    for (int row = 0; row < rack1::kRows; row++) {
      for (int col = 0; col < rack1::kCols; col++) {
        CAPTURE(row);
        CAPTURE(col);
        CHECK(rack1b::led_of(row, col) == rack1::led_of(row, col));
        CHECK(rack1b::leds_of(row, col) == rack1::leds_of(row, col));
      }
    }
  }

  TEST_CASE("rows H to N paint on the second board as they would on the first") {
    using namespace rack1;
    clear_cells();
    for (int row = 0; row < kRows; row++)
      for (int col = 0; col < kCols; col++) set_cell(row, col, Color(150, 55, 0));

    for (int row = 7; row < kRows; row++) {
      CAPTURE(row);
      FakeLight on_a(strand_leds(row));
      FakeLight on_b(strand_leds(row));
      paint(on_a, row);
      CHECK_NOTHROW(rack1b::paint(on_b, row));
      CHECK(on_b.lit() == on_a.lit());
      CHECK(on_b.lit() == strand_leds(row));
    }
  }
}

// =============================================================================
// Rack 2, which shares every line of the maths and none of the shape
// =============================================================================

TEST_SUITE("the second rack") {
  TEST_CASE("every row is one piece of seven bins") {
    for (int row = 0; row < rack2::kRows; row++) {
      CAPTURE(row);
      CHECK(rack2::extent_of(row).first_a == 0);
      CHECK(rack2::extent_of(row).bins_a == 7);
      CHECK(rack2::extent_of(row).bins_b == 0);
    }
  }

  TEST_CASE("it is fed from the bin-7 end, so bin 7 is pixel zero and bin 1 the far end") {
    for (int row = 0; row < rack2::kRows; row++) {
      CAPTURE(row);
      CHECK(rack2::led_of(row, 6) == 0);
      CHECK(rack2::led_of(row, 0) == 34);
      CHECK(34 + rack2::leds_of(row, 0) == rack2::kStrand);
    }
  }

  TEST_CASE("the pixel index falls as the bin number rises") {
    for (int col = 1; col < rack2::kCols; col++) {
      CAPTURE(col);
      CHECK(rack2::led_of(0, col) < rack2::led_of(0, col - 1));
    }
  }

  TEST_CASE("every LED on a strand belongs to exactly one bin") {
    for (int row = 0; row < rack2::kRows; row++) {
      int owner[rack2::kStrand];
      for (int &o : owner) o = -1;
      for (int col = 0; col < rack2::kCols; col++) {
        int leds = 0;
        const int base = rack2::first_led(col, 0, 7, 0, 0, &leds);
        for (int i = 0; i < leds; i++) {
          CAPTURE(row);
          CAPTURE(col);
          REQUIRE(base + i < rack2::kStrand);
          CHECK(owner[base + i] == -1);
          owner[base + i] = col;
        }
      }
      for (int o : owner) CHECK(o != -1);
    }
  }

  TEST_CASE("a column off either side of the rack is not on any row") {
    CHECK(rack2::led_of(0, 7) == -1);
    CHECK(rack2::led_of(0, -1) == -1);
  }

  TEST_CASE("no row can write past the end of its strand") {
    for (uint8_t &channel : rack2::cell_rgb) channel = 200;
    for (int row = 0; row < rack2::kRows; row++) {
      CAPTURE(row);
      FakeLight it(rack2::kStrand);
      CHECK_NOTHROW(rack2::paint(it, row));
    }
  }

  TEST_CASE("both racks place the same bins on the same LEDs") {
    // Different files, same bins and same strip. A bin lit six LEDs wide on
    // one rack and five on the other, in the same position, would mean the
    // two had drifted apart. Rack 2 is fed from the other end, so its bin
    // `col` sits where rack 1 has the bin the same distance from its feed.
    for (int col = 0; col < rack2::kCols; col++) {
      CAPTURE(col);
      CHECK(rack2::led_of(0, col) == rack1::led_of(12, 6 - col));
      CHECK(rack2::leds_of(0, col) == rack1::leds_of(12, 6 - col));
    }
    FakeLight it(rack2::kStrand);
    for (uint8_t &channel : rack2::cell_rgb) channel = 0;
    rack2::cell_rgb[(6 * rack2::kCols + 0) * 3 + 1] = 110;  // G1
    rack2::paint(it, 6);
    CHECK(it.lit() == rack1::leds_of(12, 6));
    CHECK(it.lit() == rack2::leds_of(6, 0));
    // G1 is the far end of row G from the feed: its LEDs are the strand's last.
    CHECK_FALSE(it[rack2::kStrand - 1].is_black());
    CHECK(it[0].is_black());
  }
}

// =============================================================================
// Bin ids
// =============================================================================

TEST_SUITE("bin ids") {
  using rack1::parse;

  TEST_CASE("a row letter and a column number") {
    int column = -1, row = -1;
    REQUIRE(parse("A1", &column, &row));
    CHECK(row == 0);
    CHECK(column == 0);

    REQUIRE(parse("M13", &column, &row));
    CHECK(row == 12);
    CHECK(column == 12);
  }

  TEST_CASE("separators, padding and case are all the same bin") {
    for (const char *written : {"D2", "d2", "D-2", "D 2", "D02", "  D2  ", "d_2"}) {
      CAPTURE(written);
      int column = -1, row = -1;
      REQUIRE(parse(written, &column, &row));
      CHECK(row == 3);
      CHECK(column == 1);
    }
  }

  TEST_CASE("what is not a bin id") {
    for (const char *written : {"", "A", "7", "AA", "A0", "-", "12A", "A1B"}) {
      CAPTURE(written);
      int column = -1, row = -1;
      CHECK_FALSE(parse(written, &column, &row));
    }
  }

  TEST_CASE("a bin number too long to be a bin is refused, not overflowed") {
    for (const char *written : {"A1000", "A999999999999999999999999", "A2147483648"}) {
      CAPTURE(written);
      int column = -1, row = -1;
      CHECK_FALSE(parse(written, &column, &row));
    }
    // Leading zeros are not digits that count towards the limit.
    int column = -1, row = -1;
    REQUIRE(parse("A0000000013", &column, &row));
    CHECK(column == 12);
    REQUIRE(parse("A999", &column, &row));
    CHECK(column == 998);
  }

  TEST_CASE("null arguments are refused rather than dereferenced") {
    int column = 0, row = 0;
    CHECK_FALSE(parse(nullptr, &column, &row));
    CHECK_FALSE(parse("A1", nullptr, &row));
    CHECK_FALSE(parse("A1", &column, nullptr));
  }

  TEST_CASE("parsing does not decide whether the rack has that bin") {
    // A8 is a well-formed bin id for rack 2, which does not have that bin. The
    // parser says where it would be; the row table says whether it exists.
    int column = -1, row = -1;
    REQUIRE(parse("A8", &column, &row));
    CHECK(row == 0);
    CHECK(column == 7);

    CHECK(rack2::led_of(row, column) == -1);
  }
}

// -----------------------------------------------------------------------------
// The Firmware update sensor's label for each OTA state
// -----------------------------------------------------------------------------
// Each node lifts the same `ota_state_text`; all three are compiled and must
// agree, so Home Assistant shows one vocabulary for every board.
namespace ota_labels {

const char *rack1a(ota::OTAState in) {
#include "rack1a/ota_state_text.inc"
  return ota_state_text(in);
}
const char *rack1b(ota::OTAState in) {
#include "rack1b/ota_state_text.inc"
  return ota_state_text(in);
}
const char *rack2(ota::OTAState in) {
#include "rack2/ota_state_text.inc"
  return ota_state_text(in);
}

TEST_SUITE("firmware update sensor") {
  TEST_CASE("every OTA state has its own label") {
    CHECK(std::string(rack1a(ota::OTA_STARTED)) == "Started");
    CHECK(std::string(rack1a(ota::OTA_IN_PROGRESS)) == "In progress");
    CHECK(std::string(rack1a(ota::OTA_COMPLETED)) == "Completed");
    CHECK(std::string(rack1a(ota::OTA_ABORT)) == "Aborted");
    CHECK(std::string(rack1a(ota::OTA_ERROR)) == "Error");
  }

  TEST_CASE("a state this firmware does not know is Unknown, not a crash") {
    // 7 fits the enum's range, so the cast is defined behaviour.
    CHECK(std::string(rack1a(static_cast<ota::OTAState>(7))) == "Unknown");
  }

  TEST_CASE("the three boards use the same labels") {
    for (int s = 0; s <= 4; s++) {
      const auto state = static_cast<ota::OTAState>(s);
      CAPTURE(s);
      CHECK(std::string(rack1a(state)) == rack1b(state));
      CHECK(std::string(rack1a(state)) == rack2(state));
    }
  }
}

}  // namespace ota_labels

// -----------------------------------------------------------------------------
// The locator's colour: what light_bin stores from the r, g, b it is sent
// -----------------------------------------------------------------------------
// The action's r, g and b are ints and a Color channel is a byte, so an
// unchecked 300 used to land as 44 and -1 as 255. Home Assistant's blueprint
// bounds them, but anything can call the action directly.
namespace locator {

Color rack1a(int red, int green, int blue) {
#include "rack1a/locate_colour.inc"
  return locate_colour(red, green, blue);
}
Color rack1b(int red, int green, int blue) {
#include "rack1b/locate_colour.inc"
  return locate_colour(red, green, blue);
}
Color rack2(int red, int green, int blue) {
#include "rack2/locate_colour.inc"
  return locate_colour(red, green, blue);
}

const Color kDefault(150, 120, 0);  // colour_locate

TEST_SUITE("locator colour") {
  TEST_CASE("a colour inside 0-255 is used as sent") {
    CHECK(rack1a(10, 20, 30) == Color(10, 20, 30));
    CHECK(rack1a(255, 255, 255) == Color(255, 255, 255));
    CHECK(rack1a(0, 0, 1) == Color(0, 0, 1));
  }

  TEST_CASE("a channel above 255 is full, not wrapped") {
    CHECK(rack1a(300, 0, 0) == Color(255, 0, 0));
    CHECK(rack1a(0, 256, 1000) == Color(0, 255, 255));
  }

  TEST_CASE("a negative channel is off, not wrapped") {
    CHECK(rack1a(-1, 40, 0) == Color(0, 40, 0));
  }

  TEST_CASE("all zero asks for the default locator colour") {
    CHECK(rack1a(0, 0, 0) == kDefault);
  }

  TEST_CASE("nothing left after clamping is the default too, not a dark locator") {
    CHECK(rack1a(-5, -5, -5) == kDefault);
    CHECK(rack1a(-5, 0, 0) == kDefault);
  }

  TEST_CASE("the three boards agree") {
    const int samples[][3] = {{0, 0, 0}, {300, -1, 7}, {12, 34, 56}, {-9, -9, -9}};
    for (const auto &s : samples) {
      CAPTURE(s[0]);
      CAPTURE(s[1]);
      CAPTURE(s[2]);
      CHECK(rack1a(s[0], s[1], s[2]) == rack1b(s[0], s[1], s[2]));
      CHECK(rack1a(s[0], s[1], s[2]) == rack2(s[0], s[1], s[2]));
    }
  }
}

}  // namespace locator

// -----------------------------------------------------------------------------
// light_row's input: which row, and which states
// -----------------------------------------------------------------------------
// light_rack refused a grid holding an unknown state; light_row stored one and
// took "AB" or "A7" for row A. Both now read their input through these.
namespace row_input {

int row1a(const char *written) {
#include "rack1a/parse_row.inc"
  return parse_row(written);
}
int row2(const char *written) {
#include "rack2/parse_row.inc"
  return parse_row(written);
}
bool state1a(char letter) {
#include "rack1a/state_ok.inc"
  return state_ok(letter);
}
bool state2(char letter) {
#include "rack2/state_ok.inc"
  return state_ok(letter);
}

TEST_SUITE("light_row input") {
  TEST_CASE("a row is one letter, either case") {
    CHECK(row1a("A") == 0);
    CHECK(row1a("a") == 0);
    CHECK(row1a("N") == 13);
    CHECK(row1a("z") == 25);  // the action checks it against the rack
  }

  TEST_CASE("anything else is not a row") {
    for (const char *bad : {"", "AB", "A7", "7", "-", " A", "A ", "\xC3\x85"}) {
      CAPTURE(bad);
      CHECK(row1a(bad) == -1);
    }
    CHECK(row1a(nullptr) == -1);
  }

  TEST_CASE("the states are the seven the boards draw, either case") {
    for (char ch : std::string(".NARUPWnarupw")) {
      CAPTURE(ch);
      CHECK(state1a(ch));
    }
    for (char ch : {'x', 'G', ' ', '0', '\0', static_cast<char>(0xC3)}) {
      CAPTURE(static_cast<int>(ch));
      CHECK_FALSE(state1a(ch));
    }
  }

  TEST_CASE("both racks read input alike") {
    for (const char *text : {"A", "g", "AB", ""}) CHECK(row1a(text) == row2(text));
    for (int c = -128; c < 128; c++) {
      const char ch = static_cast<char>(c);
      CHECK(state1a(ch) == state2(ch));
    }
  }
}

}  // namespace row_input

// -----------------------------------------------------------------------------
// When the Firmware update sensor sends Home Assistant a new value
// -----------------------------------------------------------------------------
// on_state_change fires In progress for every chunk of an upload. Only a
// change of label is sent: one message per chunk is the kind of flood that
// dropped rack 2's API connection in October. nullptr means "send nothing".
namespace ota_publish {

const char *rack1a(ota::OTAState now, const std::string &showing) {
#include "rack1a/ota_state_text.inc"
#include "rack1a/ota_label_to_publish.inc"
  return ota_label_to_publish(now, showing);
}
const char *rack2(ota::OTAState now, const std::string &showing) {
#include "rack2/ota_state_text.inc"
#include "rack2/ota_label_to_publish.inc"
  return ota_label_to_publish(now, showing);
}

std::string sent(const char *label) { return label == nullptr ? "(nothing)" : label; }

TEST_SUITE("firmware update sensor publishing") {
  TEST_CASE("an upload is reported once per stage, not once per chunk") {
    std::string showing = "Idle";
    std::vector<std::string> messages;
    const ota::OTAState upload[] = {ota::OTA_STARTED,     ota::OTA_IN_PROGRESS,
                                    ota::OTA_IN_PROGRESS, ota::OTA_IN_PROGRESS,
                                    ota::OTA_IN_PROGRESS, ota::OTA_COMPLETED};
    for (ota::OTAState state : upload) {
      if (const char *label = rack1a(state, showing)) {
        messages.emplace_back(label);
        showing = label;
      }
    }
    CHECK(messages == std::vector<std::string>{"Started", "In progress", "Completed"});
  }

  TEST_CASE("the same state again sends nothing") {
    CHECK(rack1a(ota::OTA_IN_PROGRESS, "In progress") == nullptr);
    CHECK(rack1a(ota::OTA_ERROR, "Error") == nullptr);
  }

  TEST_CASE("a retry after a failure is reported") {
    CHECK(sent(rack1a(ota::OTA_STARTED, "Error")) == "Started");
    CHECK(sent(rack1a(ota::OTA_STARTED, "Aborted")) == "Started");
  }

  TEST_CASE("a failure mid-upload is reported") {
    CHECK(sent(rack1a(ota::OTA_ERROR, "In progress")) == "Error");
    CHECK(sent(rack1a(ota::OTA_ABORT, "In progress")) == "Aborted");
  }

  TEST_CASE("both racks publish alike") {
    for (int s = 0; s <= 4; s++) {
      const auto state = static_cast<ota::OTAState>(s);
      for (const char *showing : {"Idle", "Started", "In progress", "Completed"}) {
        CHECK(sent(rack1a(state, showing)) == sent(rack2(state, showing)));
      }
    }
  }
}

}  // namespace ota_publish

// ---------------------------------------------------------------------------
// set_levels: the levels and Ambient's colour, checked whole before any of
// them is stored.
// ---------------------------------------------------------------------------
namespace levels_input {

bool accept1a(int level, int locate_level, int r, int g, int b) {
#include "rack1a/accept_levels.inc"
  return accept_levels(level, locate_level, r, g, b);
}
bool accept2(int level, int locate_level, int r, int g, int b) {
#include "rack2/accept_levels.inc"
  return accept_levels(level, locate_level, r, g, b);
}

TEST_SUITE("set_levels input") {
  TEST_CASE("levels from 1 to 100 % and any lit colour are taken") {
    for (int level : {1, 2, 50, 99, 100}) {
      CAPTURE(level);
      CHECK(accept1a(level, 100, 255, 140, 40));
      CHECK(accept1a(100, level, 255, 140, 40));
    }
    CHECK(accept1a(10, 100, 1, 0, 0));
    CHECK(accept1a(10, 100, 0, 0, 255));
    CHECK(accept1a(10, 100, 255, 255, 255));
  }

  TEST_CASE("a level of 0 or above 100 is refused: off is not a level") {
    for (int level : {-1, 0, 101, 255, 1000}) {
      CAPTURE(level);
      CHECK_FALSE(accept1a(level, 100, 255, 140, 40));
      CHECK_FALSE(accept1a(100, level, 255, 140, 40));
    }
  }

  TEST_CASE("a channel outside 0-255 is refused") {
    CHECK_FALSE(accept1a(50, 50, 256, 0, 0));
    CHECK_FALSE(accept1a(50, 50, 0, -1, 10));
    CHECK_FALSE(accept1a(50, 50, 10, 10, 300));
  }

  TEST_CASE("a black Ambient is refused: the rack would look off") {
    CHECK_FALSE(accept1a(50, 50, 0, 0, 0));
  }

  TEST_CASE("both racks read the levels alike") {
    for (int level : {-1, 0, 1, 100, 101})
      for (int channel : {-1, 0, 1, 255, 256}) {
        CHECK(accept1a(level, level, channel, 0, 0) == accept2(level, level, channel, 0, 0));
        CHECK(accept1a(50, 50, channel, channel, channel) ==
              accept2(50, 50, channel, channel, channel));
      }
  }
}

}  // namespace levels_input
