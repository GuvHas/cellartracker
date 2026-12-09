"""Run ESPHome's own validator over the example nodes.

The contract tests in test_rack_leds_example.py read the YAML as written. That
misses what ESPHome adds on its own: `captive_portal:`, for one, quietly loads
an HTTP firmware upload (`ota: platform: web_server`) that appears nowhere in
the file. `esphome config` resolves the whole configuration - packages,
substitutions, defaults and auto-loaded components - without compiling, so it
needs no toolchain and no network. What it prints is what the board would be
built from.

ESPHome is a heavy install, so the main test job does not have it and these
tests skip there. The `esphome` CI job installs it from
requirements_esphome.txt and sets REQUIRE_ESPHOME=1, which turns a missing
install into a failure instead of a quiet skip.
"""

from __future__ import annotations

import base64
import functools
import importlib.util
import os
import pathlib
import subprocess
import sys
import tempfile

import pytest
import yaml

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE_FILES = sorted((REPO_ROOT / "examples" / "esphome").glob("winerack*led.yaml"))

_HAVE_ESPHOME = importlib.util.find_spec("esphome") is not None

if not _HAVE_ESPHOME and os.environ.get("REQUIRE_ESPHOME") == "1":
    raise RuntimeError(
        "REQUIRE_ESPHOME=1 but ESPHome is not installed: "
        "pip install -r requirements_esphome.txt"
    )

requires_esphome = pytest.mark.skipif(
    not _HAVE_ESPHOME, reason="ESPHome is not installed (pip install -r requirements_esphome.txt)"
)


def dummy_secrets(node_file: pathlib.Path) -> dict[str, str]:
    """A value for every `!secret` the node names, shaped the way ESPHome checks.

    An API key must be 32 bytes of base64, a password 8 characters or more and
    a DNS domain must start with a dot; anything else is just a placeholder.
    """
    names = set()
    for line in node_file.read_text().splitlines():
        if "!secret" in line and not line.lstrip().startswith("#"):
            names.add(line.split("!secret", 1)[1].split()[0].strip("'\""))
    key = base64.b64encode(bytes(range(32))).decode()
    def value(name: str) -> str:
        if name.endswith("_api_key"):
            return key
        if name.endswith("_domain"):
            return ".lan"
        return "placeholder"

    return {name: value(name) for name in sorted(names)}


class _Resolved(yaml.SafeLoader):
    """Reads `esphome config` output, keeping tagged values as plain text."""


_Resolved.add_multi_constructor(
    "!", lambda loader, suffix, node: loader.construct_scalar(node)  # type: ignore[arg-type]
)


def prepare(node_file: pathlib.Path, directory: pathlib.Path) -> pathlib.Path:
    """Copy the node into `directory` beside a dummy secrets.yaml."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / node_file.name
    target.write_text(node_file.read_text())
    (directory / "secrets.yaml").write_text(yaml.safe_dump(dummy_secrets(node_file)))
    return target


@functools.cache
def run(node_file: pathlib.Path) -> subprocess.CompletedProcess[str]:
    """`esphome config` on a copy of the node beside a dummy secrets.yaml."""
    with tempfile.TemporaryDirectory() as tmp:
        target = prepare(node_file, pathlib.Path(tmp))
        return subprocess.run(
            [sys.executable, "-m", "esphome", "config", str(target)],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )


def resolved(node_file: pathlib.Path) -> dict:
    """The configuration ESPHome would build the node from."""
    result = run(node_file)
    assert result.returncode == 0, result.stdout + result.stderr
    return yaml.load(result.stdout, Loader=_Resolved)


if __name__ == "__main__":
    # `python tests/esphome_config.py NODE.yaml DIR`: what CI's firmware job
    # compiles - the node, with dummy secrets beside it.
    print(prepare(pathlib.Path(sys.argv[1]).resolve(), pathlib.Path(sys.argv[2])))
