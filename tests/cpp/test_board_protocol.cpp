// The sequenced board protocol (0.0.48), run through the boards' own C++.
//
// tests/board_protocol_vectors.txt lists command scenarios with the verdict
// and the exact Display state report after each step. The integration's
// reference model reproduces them in tests/test_board_protocol.py; here each
// board's take_v2 - and report_text, picture_text and report_crc32 - must
// reproduce them byte for byte. docs/board-protocol.md is the specification.

#include <doctest/doctest.h>

#include <cctype>
#include <cstdint>
#include <cstring>
#include <fstream>
#include <sstream>
#include <string>
#include <vector>

#include "esphome_stubs.h"

namespace {

/// What one board holds: the globals the actions read and write.
struct Sim {
  uint32_t boot{0};
  uint8_t cells[182]{};
  bool sent{false};
  int located{-1};
  int lit_r{0}, lit_g{0}, lit_b{0};
  uint32_t locate_seq{0};
  uint32_t locate_session{0};
  uint32_t session{0}, session_nonce{0};
  bool must_reboot{false};
  uint32_t started{0};
  bool manual{false};
  int level{100}, locate_level{100};
  int amb_r{0}, amb_g{0}, amb_b{0};
  uint32_t pseq{0}, lseq{0}, refused{0}, legacy{0}, counter{0}, probe{0};
  bool published{false};
  long hold_left{-1};  // seconds; -1 while no hold timer runs
  std::vector<std::string> reports;
};

struct V2Args {
  int kind{0};
  std::string boot;
  long long pseq{0}, lseq{0};
  std::string grid;
  bool replace{false};
  std::string bin;
  int red{0}, green{0}, blue{0}, seconds{0}, level{0}, locate_level{0};
  int amb_r{0}, amb_g{0}, amb_b{0};
  bool manual{false};
  int nonce{0};
  std::string session;
};

struct LegacyArgs {
  std::string action, grid, bin, row, states;
  int red{0}, green{0}, blue{0}, seconds{0}, level{0}, locate_level{0};
  int amb_r{0}, amb_g{0}, amb_b{0};
  bool manual{false};
};

/// The hold_locator script's clamp.
long held_for(int w_seconds) { return w_seconds < 0 ? 0 : (w_seconds > 3600 ? 3600 : w_seconds); }

}  // namespace

// Rack geometry, as each node's rack_rows / rack_cols substitutions.
namespace r1a {
constexpr int kRackRows = 14;
constexpr int kRackCols = 13;
#define RACK_DIR rack1a
#include "board_protocol_glue.h"
#undef RACK_DIR
}  // namespace r1a

namespace r1b {
constexpr int kRackRows = 14;
constexpr int kRackCols = 13;
#define RACK_DIR rack1b
#include "board_protocol_glue.h"
#undef RACK_DIR
}  // namespace r1b

namespace r2 {
constexpr int kRackRows = 7;
constexpr int kRackCols = 7;
#define RACK_DIR rack2
#include "board_protocol_glue.h"
#undef RACK_DIR
}  // namespace r2

namespace {

struct Ops {
  void (*boot)(Sim &, uint32_t, int, int, int);
  int (*v2)(Sim &, const V2Args &);
  bool (*legacy)(Sim &, const LegacyArgs &);
  void (*tick)(Sim &, long);
};

const Ops kR1a{r1a::boot, r1a::v2, r1a::legacy, r1a::tick};
const Ops kR1b{r1b::boot, r1b::v2, r1b::legacy, r1b::tick};
const Ops kR2{r2::boot, r2::v2, r2::legacy, r2::tick};

std::vector<std::string> split(const std::string &line, char sep) {
  std::vector<std::string> out;
  std::string part;
  std::istringstream in(line);
  while (std::getline(in, part, sep)) out.push_back(part);
  return out;
}

int num(const std::string &text) { return std::stoi(text); }
uint32_t hex(const std::string &text) { return static_cast<uint32_t>(std::stoul(text, nullptr, 16)); }

void levels(const std::vector<std::string> &a, size_t at, int &level, int &locate, int &r, int &g,
            int &b) {
  level = num(a[at]);
  locate = num(a[at + 1]);
  r = num(a[at + 2]);
  g = num(a[at + 3]);
  b = num(a[at + 4]);
}

std::string verdict_name(int w_verdict) {
  switch (w_verdict) {
    case 0: return "applied";
    case 1: return "idempotent";
    case 2: return "ignored";
    default: return "refused";
  }
}

struct Result {
  std::string scenario;
  int step;
  std::string want, got;
};

std::vector<Result> run_scenarios(int *per_board = nullptr) {
  std::vector<Result> out;
  std::ifstream file(BOARD_PROTOCOL_VECTORS);
  std::string line, scenario, verdict;
  int step = 0;
  Sim sim;
  const Ops *ops = nullptr;
  int amb[3] = {0, 0, 0};
  while (std::getline(file, line)) {
    if (line.empty() || line[0] == '#') continue;
    const auto a = split(line, '\t');
    const std::string &word = a[0];
    step++;
    if (word == "scenario") {
      scenario = a[1];
      step = 0;
      ops = nullptr;
    } else if (word == "board") {
      const auto shape = split(a[2], '.');
      ops = a[1] == "Rack 2" ? &kR2 : (shape[0] == "0" ? &kR1a : &kR1b);
      if (per_board != nullptr) per_board[ops == &kR1a ? 0 : (ops == &kR1b ? 1 : 2)]++;
      const auto rgb = split(a[4], '.');
      for (int i = 0; i < 3; i++) amb[i] = num(rgb[static_cast<size_t>(i)]);
      ops->boot(sim, hex(a[3]), amb[0], amb[1], amb[2]);
    } else if (ops == nullptr) {
      out.push_back({scenario, step, "a board line", word});
    } else if (word == "tick") {
      ops->tick(sim, std::stol(a[1]));
    } else if (word == "reboot") {
      ops->boot(sim, hex(a[1]), amb[0], amb[1], amb[2]);
    } else if (word == "verdict") {
      out.push_back({scenario, step, a[1], verdict});
    } else if (word == "expect") {
      out.push_back({scenario, step, a[1], sim.reports.empty() ? "" : sim.reports.back()});
    } else if (word == "reports") {
      out.push_back({scenario, step, a[1], std::to_string(sim.reports.size())});
    } else if (word == "paint") {
      V2Args w;
      w.kind = 0;
      w.boot = a[1];
      w.session = a[2];
      w.pseq = std::stoll(a[3]);
      w.lseq = std::stoll(a[4]);
      w.grid = a[5];
      w.replace = a[6] == "1";
      levels(a, 7, w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b);
      verdict = verdict_name(ops->v2(sim, w));
    } else if (word == "locate") {
      V2Args w;
      w.kind = 1;
      w.boot = a[1];
      w.session = a[2];
      w.pseq = std::stoll(a[3]);
      w.lseq = std::stoll(a[4]);
      w.grid = a[5];
      w.bin = a[6];
      w.red = num(a[7]);
      w.green = num(a[8]);
      w.blue = num(a[9]);
      w.seconds = num(a[10]);
      levels(a, 11, w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b);
      verdict = verdict_name(ops->v2(sim, w));
    } else if (word == "levels") {
      V2Args w;
      w.kind = 2;
      w.boot = a[1];
      w.session = a[2];
      w.lseq = std::stoll(a[3]);
      levels(a, 4, w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b);
      verdict = verdict_name(ops->v2(sim, w));
    } else if (word == "manual") {
      V2Args w;
      w.kind = 3;
      w.boot = a[1];
      w.session = a[2];
      w.pseq = std::stoll(a[3]);
      w.manual = a[4] == "1";
      verdict = verdict_name(ops->v2(sim, w));
    } else if (word == "open") {
      V2Args w;
      w.kind = 5;
      w.boot = a[1];
      w.nonce = static_cast<int>(std::stoll(a[2]));
      verdict = verdict_name(ops->v2(sim, w));
    } else if (word == "probe") {
      V2Args w;
      w.kind = 4;
      w.boot = a[1];
      w.nonce = static_cast<int>(std::stoll(a[2]));
      verdict = verdict_name(ops->v2(sim, w));
    } else if (word == "legacy") {
      LegacyArgs w;
      w.action = a[1];
      if (w.action == "light_rack" || w.action == "replace_rack") {
        w.grid = a[2];
      } else if (w.action == "light_rack_levels" || w.action == "replace_rack_levels") {
        w.grid = a[2];
        levels(a, 3, w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b);
      } else if (w.action == "set_levels") {
        levels(a, 2, w.level, w.locate_level, w.amb_r, w.amb_g, w.amb_b);
      } else if (w.action == "light_bin") {
        w.bin = a[2];
        w.red = num(a[3]);
        w.green = num(a[4]);
        w.blue = num(a[5]);
        w.seconds = num(a[6]);
      } else if (w.action == "set_manual_control") {
        w.manual = a[2] == "1";
      } else if (w.action == "light_row") {
        w.row = a[2];
        w.states = a.size() > 3 ? a[3] : "";
      }
      verdict = ops->legacy(sim, w) ? "applied" : "refused";
    } else {
      out.push_back({scenario, step, "a known line", word});
    }
  }
  return out;
}

}  // namespace

void open_session(Sim &sim, int nonce = 7001) {
  V2Args w;
  w.kind = 5;
  w.boot = "8fa21c04";
  w.nonce = nonce;
  REQUIRE(r2::v2(sim, w) == 0);
}

V2Args dark_paint(const std::string &session, long long seq) {
  V2Args w;
  w.kind = 0;
  w.boot = "8fa21c04";
  w.session = session;
  w.pseq = seq;
  w.lseq = seq;
  w.grid = std::string(49, '.');
  w.replace = true;
  w.level = w.locate_level = 50;
  w.amb_r = 1;
  return w;
}

TEST_SUITE("board protocol") {
  TEST_CASE("every board reproduces the shared scenarios exactly") {
    const auto results = run_scenarios();
    REQUIRE(results.size() >= 40);
    for (const auto &r : results) {
      CAPTURE(r.scenario);
      CAPTURE(r.step);
      CHECK(r.got == r.want);
    }
  }

  TEST_CASE("every board's own copy runs the common scenarios") {
    int per_board[3] = {0, 0, 0};
    run_scenarios(per_board);
    CHECK(per_board[0] >= 16);  // rack 1A
    CHECK(per_board[1] >= 16);  // rack 1B
    CHECK(per_board[2] >= 16);  // rack 2
  }

  TEST_CASE("a board restarts rather than wrap its report counter") {
    Sim sim;
    r2::boot(sim, 1, 255, 140, 40);
    sim.counter = 0xFFFFFFFFu;
    CHECK_FALSE(r2::publish(sim));
  }

  TEST_CASE("a bin id with an embedded NUL is refused, not cut short") {
    Sim sim;
    r2::boot(sim, 0x8fa21c04u, 255, 140, 40);
    open_session(sim);
    V2Args w;
    w.kind = 1;
    w.session = "1";
    w.boot = "8fa21c04";
    w.pseq = 1;
    w.lseq = 1;
    w.grid = std::string(49, '.');
    w.bin = std::string("A1\0bad", 6);
    w.level = w.locate_level = 50;
    w.amb_r = 1;
    CHECK(r2::v2(sim, w) == 3);
    CHECK(sim.pseq == 0);
  }

  TEST_CASE("a hold longer than an hour is clamped like hold_locator") {
    Sim sim;
    r2::boot(sim, 0x8fa21c04u, 255, 140, 40);
    open_session(sim);
    V2Args w;
    w.kind = 1;
    w.session = "1";
    w.boot = "8FA21C04";  // either case
    w.pseq = 1;
    w.lseq = 1;
    w.grid = std::string(49, '.');
    w.bin = "a1";
    w.seconds = 7200;
    w.level = w.locate_level = 50;
    w.amb_r = 1;
    CHECK(r2::v2(sim, w) == 0);
    CHECK(sim.hold_left == 3600);
  }

  TEST_CASE("a board restarts rather than wrap its session counter") {
    Sim sim;
    r2::boot(sim, 0x8fa21c04u, 255, 140, 40);
    sim.session = 0xFFFFFFFFu;
    sim.session_nonce = 9;
    V2Args w;
    w.kind = 5;
    w.boot = "8fa21c04";
    w.nonce = 10;
    const size_t reports = sim.reports.size();
    r2::v2(sim, w);
    CHECK(sim.must_reboot);
    CHECK(sim.session == 0xFFFFFFFFu);
    CHECK(sim.reports.size() == reports);
  }

  TEST_CASE("a session is a plain decimal of the current session, nothing else") {
    Sim sim;
    r2::boot(sim, 0x8fa21c04u, 255, 140, 40);
    for (int i = 0; i < 12; i++) open_session(sim, 100 + i);  // session 12
    for (const char *bad : {"", "0", "012", "12 ", "+12", "-12", "1a", "4294967308", "11", "13",
                            "99999999999"}) {
      CAPTURE(bad);
      CHECK(r2::v2(sim, dark_paint(bad, 1)) == 3);
    }
    CHECK(sim.pseq == 0);
    CHECK(r2::v2(sim, dark_paint("12", 1)) == 0);
  }

  TEST_CASE("the longest report fits the board's buffer") {
    Sim sim;
    r2::boot(sim, 0xffffffffu, 255, 255, 255);
    sim.counter = 0xFFFFFFFEu;
    sim.pseq = sim.lseq = 2147483647u;
    sim.legacy = sim.refused = 0xFFFFFFFFu;
    sim.probe = 2147483647u;
    sim.session = 0xFFFFFFFFu;
    sim.session_nonce = 2147483647u;
    sim.manual = true;
    r2::publish(sim);
    CHECK(sim.reports.back().find("|q2147483647|e4294967295.2147483647|h750.7") !=
          std::string::npos);
  }
}
