// The Display state report and its picture fingerprint, as the boards build
// them (0.0.48). The same vectors are read by tests/test_board_report.py, so
// the boards and the integration agree on every fingerprint byte for byte.

#include <doctest/doctest.h>

#include <cstdint>
#include <cstdio>
#include <cstring>
#include <fstream>
#include <string>
#include <utility>
#include <vector>

#include "esphome_stubs.h"

namespace {

std::vector<std::pair<std::string, uint32_t>> vectors() {
  std::vector<std::pair<std::string, uint32_t>> out;
  std::ifstream file(BOARD_REPORT_VECTORS);
  std::string line;
  while (std::getline(file, line)) {
    if (line.empty() || line[0] == '#') continue;
    const auto tab = line.find('\t');
    out.emplace_back(line.substr(0, tab),
                     static_cast<uint32_t>(std::stoul(line.substr(tab + 1), nullptr, 16)));
  }
  return out;
}

namespace r1a {
uint32_t crc(const std::string &w_text) {
#include "rack1a/report_crc32.inc"
  return report_crc32(w_text);
}
std::string picture(const uint8_t *w_cells, bool w_sent, int w_located, int r, int g, int b,
                    uint32_t w_session, uint32_t seq) {
#include "rack1a/picture_text.inc"
  return picture_text(w_cells, w_sent, w_located, r, g, b, w_session, seq);
}
std::string report(uint32_t w_boot, uint32_t w_counter, uint32_t w_pseq, uint32_t w_lseq,
                   uint32_t pic, int w_level, int w_locate, int ar, int ag, int ab, bool w_manual,
                   uint32_t w_legacy, uint32_t w_refused, uint32_t w_probe = 0,
                   uint32_t w_session = 0, uint32_t w_nonce = 0) {
#include "rack1a/report_text.inc"
  return report_text(w_boot, w_counter, w_pseq, w_lseq, pic, w_level, w_locate, ar, ag, ab, w_manual,
                     w_legacy, w_refused, w_probe, w_session, w_nonce);
}
}  // namespace r1a

namespace r1b {
uint32_t crc(const std::string &w_text) {
#include "rack1b/report_crc32.inc"
  return report_crc32(w_text);
}
std::string report(uint32_t w_boot, uint32_t w_counter, uint32_t w_pseq, uint32_t w_lseq,
                   uint32_t pic, int w_level, int w_locate, int ar, int ag, int ab, bool w_manual,
                   uint32_t w_legacy, uint32_t w_refused, uint32_t w_probe = 0,
                   uint32_t w_session = 0, uint32_t w_nonce = 0) {
#include "rack1b/report_text.inc"
  return report_text(w_boot, w_counter, w_pseq, w_lseq, pic, w_level, w_locate, ar, ag, ab, w_manual,
                     w_legacy, w_refused, w_probe, w_session, w_nonce);
}
}  // namespace r1b

namespace r2 {
uint32_t crc(const std::string &w_text) {
#include "rack2/report_crc32.inc"
  return report_crc32(w_text);
}
std::string picture(const uint8_t *w_cells, bool w_sent, int w_located, int r, int g, int b,
                    uint32_t w_session, uint32_t seq) {
#include "rack2/picture_text.inc"
  return picture_text(w_cells, w_sent, w_located, r, g, b, w_session, seq);
}
std::string report(uint32_t w_boot, uint32_t w_counter, uint32_t w_pseq, uint32_t w_lseq,
                   uint32_t pic, int w_level, int w_locate, int ar, int ag, int ab, bool w_manual,
                   uint32_t w_legacy, uint32_t w_refused, uint32_t w_probe = 0,
                   uint32_t w_session = 0, uint32_t w_nonce = 0) {
#include "rack2/report_text.inc"
  return report_text(w_boot, w_counter, w_pseq, w_lseq, pic, w_level, w_locate, ar, ag, ab, w_manual,
                     w_legacy, w_refused, w_probe, w_session, w_nonce);
}
}  // namespace r2

std::vector<uint8_t> cells(const std::string &grid, size_t size) {
  std::vector<uint8_t> out(size, 0);
  for (size_t i = 0; i < grid.size() && i < size; i++) out[i] = static_cast<uint8_t>(grid[i]);
  return out;
}

std::string repeat(const std::string &unit, int times) {
  std::string out;
  for (int i = 0; i < times; i++) out += unit;
  return out;
}

}  // namespace

TEST_SUITE("board report") {
  TEST_CASE("the fingerprint is CRC-32/ISO-HDLC on every board") {
    const auto all = vectors();
    REQUIRE(all.size() >= 6);
    for (const auto &[text, want] : all) {
      CAPTURE(text);
      CHECK(r1a::crc(text) == want);
      CHECK(r1b::crc(text) == want);
      CHECK(r2::crc(text) == want);
    }
  }

  TEST_CASE("a board that has been sent nothing holds the boot picture") {
    const auto empty = cells("", 49);
    CHECK(r2::picture(empty.data(), false, -1, 0, 0, 0, 0, 0) == "-|-|0.0.0|0");
    // Not the cells: a board whose first row was set by hand holds a picture.
    const auto by_hand = cells(std::string(7, '.') + "R" + std::string(41, '.'), 49);
    CHECK(r2::picture(by_hand.data(), false, -1, 0, 0, 0, 0, 0) == "-|-|0.0.0|0");
    CHECK(r2::picture(by_hand.data(), true, -1, 0, 0, 0, 0, 0) ==
          std::string(7, '.') + "R" + std::string(41, '.') + "|-|0.0.0|0");
  }

  TEST_CASE("the picture text names the grid, the located bin and its command") {
    const std::string grid = repeat("RUUPANW", 7);
    const auto held = cells(grid, 49);
    CHECK(r2::picture(held.data(), true, -1, 0, 0, 0, 0, 0) == grid + "|-|0.0.0|0");
    // C5 on a 7-column rack: row 2, column 4.
    CHECK(r2::picture(held.data(), true, 2 * 7 + 4, 150, 120, 0, 7, 41) ==
          grid + "|C5|150.120.0|7.41");
    // A legacy light_bin locator (number 0) is "0", whatever the session.
    CHECK(r2::picture(held.data(), true, 18, 150, 120, 0, 7, 0) == grid + "|C5|150.120.0|0");
    // The texts the vectors file fingerprints: the session is in the identity.
    int found = 0;
    for (const auto &[text, want] : vectors()) {
      for (uint32_t session : {7u, 8u}) {
        if (text == grid + "|C5|150.120.0|" + std::to_string(session) + ".41") {
          CHECK(r2::crc(r2::picture(held.data(), true, 18, 150, 120, 0, session, 41)) == want);
          found++;
        }
      }
    }
    CHECK(found == 2);
  }

  TEST_CASE("rack 1's 13 columns put N13 last") {
    const std::string grid = repeat(".", 182);
    const auto held = cells(grid, 182);
    CHECK(r1a::picture(held.data(), true, 181, 1, 2, 3, 2, 7) == grid + "|N13|1.2.3|2.7");
    CHECK(r1a::picture(held.data(), true, 182, 1, 2, 3, 2, 7) == grid + "|-|0.0.0|0");
  }

  TEST_CASE("each board reports its own Location, rows, strand limit and feed column") {
    CHECK(r1a::report(0x8fa21c04u, 184, 41, 9, 0x3f9a21c0u, 50, 70, 255, 140, 40, false, 0, 0) ==
          "v1|Rack 1|0.7.14.13|b8fa21c04|s184|c41.9|p3f9a21c0|l50.70.255.140.40|m0|x0.0|q0|e0.0|h1300.1");
    CHECK(r1b::report(1, 0, 0, 0, 0, 100, 100, 255, 140, 40, true, 3, 12, 99, 3, 1849302211u) ==
          "v1|Rack 1|7.7.14.13|b00000001|s0|c0.0|p00000000|l100.100.255.140.40|m1|x3.12|q99"
          "|e3.1849302211|h1300.1");
    CHECK(r2::report(0xffffffffu, 4294967295u, 2147483647u, 0, 0xffffffffu, 1, 1, 1, 0, 0, false,
                     4294967295u, 4294967295u, 2147483647u, 4294967295u, 2147483647u) ==
          "v1|Rack 2|0.7.7.7|bffffffff|s4294967295|c2147483647.0|pffffffff|l1.1.1.0.0|m0"
          "|x4294967295.4294967295|q2147483647|e4294967295.2147483647|h750.7");
  }
}
