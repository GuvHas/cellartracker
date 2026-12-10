"""Fail a firmware build that leaves too little room.

Reads the RAM and Flash lines `esphome compile` prints at the end of a build
(the same PlatformIO format on both ESP32 toolchains) and exits non-zero when:

- the image uses more than FLASH_LIMIT of its app slot. Each board has two
  3.75 MB slots (8 MB of flash) and an update is written into the spare one,
  so the image has to fit there with room for the next release to grow. A
  board not yet moved to 8 MB over USB still has 1.75 MB slots; the summary
  shows the image size, so check it against that until every board is moved;
- static RAM is above RAM_LIMIT, which is what is left for the heap that an
  OTA upload, the API and the LED buffers share;
- either line is missing, so a build check that cannot read its numbers
  never passes by default.

Usage: python tests/firmware_size.py build.log
"""

from __future__ import annotations

import os
import re
import sys

FLASH_LIMIT = 0.80
RAM_LIMIT = 0.75

_LINE = re.compile(r"^(RAM|Flash):\s+\[[^\]]*\]\s+[\d.]+%\s+\(used (\d+) bytes from (\d+) bytes\)")


class SizeError(Exception):
    """The build is too big, or its size could not be read."""


def parse(log: str) -> dict[str, tuple[int, int]]:
    """The last RAM and Flash report in `log`, as (used, total) bytes."""
    sizes: dict[str, tuple[int, int]] = {}
    for line in log.splitlines():
        match = _LINE.match(line.strip())
        if match:
            sizes[match[1].lower()] = (int(match[2]), int(match[3]))
    return sizes


def check(log: str) -> dict[str, float]:
    """The fraction used of each region; raises SizeError past a limit."""
    sizes = parse(log)
    used: dict[str, float] = {}
    for region, label, limit in (("flash", "Flash", FLASH_LIMIT), ("ram", "RAM", RAM_LIMIT)):
        if region not in sizes:
            raise SizeError(f"no {label}: line in the build log")
        taken, total = sizes[region]
        if total <= 0:
            raise SizeError(f"{label}: total of {total} bytes")
        used[region] = taken / total
        if used[region] > limit:
            raise SizeError(
                f"{label} is {used[region]:.1%} full ({taken} of {total} bytes), "
                f"over the {limit:.0%} limit"
            )
    return used


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    with open(argv[1], encoding="utf-8", errors="replace") as handle:
        log = handle.read()
    try:
        used = check(log)
    except SizeError as err:
        print(f"::error::{err}")
        return 1
    sizes = parse(log)
    report = (
        f"| Region | Used | Of | Limit |\n| --- | --- | --- | --- |\n"
        f"| Flash (app slot) | {used['flash']:.1%} | {sizes['flash'][1]} bytes "
        f"| {FLASH_LIMIT:.0%} |\n"
        f"| RAM (static) | {used['ram']:.1%} | {sizes['ram'][1]} bytes | {RAM_LIMIT:.0%} |\n"
    )
    print(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
