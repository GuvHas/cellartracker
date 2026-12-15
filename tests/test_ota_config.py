"""How the rack controllers take firmware updates, and who can send one.

Updates go one way only: ESPHome's native OTA, encrypted and authenticated
with each node's API key. Home Assistant drives it through the ESPHome Device
Builder's Firmware update entity; a laptop running `esphome run` goes through
the same check. Nothing else on the board accepts firmware.

The tests below read the YAML as written. The ones marked `requires_esphome`
also ask ESPHome what it resolves the node to, because a component can load an
upload path on its own: `captive_portal:` brings `ota: platform: web_server`
with it, an HTTP upload form with no login.
"""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml
from esphome_config import NODE_FILES, requires_esphome, resolved

nodes = pytest.mark.parametrize("node_file", NODE_FILES, ids=lambda p: p.stem)


class _Loader(yaml.SafeLoader):
    """The node as written, with `!secret` and `!lambda` kept as text."""


_Loader.add_multi_constructor(
    "!",
    lambda loader, suffix, node: loader.construct_scalar(node),  # type: ignore[arg-type]
)


def load(node_file: pathlib.Path) -> dict:
    return yaml.load(node_file.read_text(), Loader=_Loader)


def network_ota(node: dict) -> dict:
    (ota,) = node["ota"]
    return ota


# --------------------------------------------------------------------------
# One upload path, keyed by the API key
# --------------------------------------------------------------------------
@nodes
def test_the_only_ota_platform_is_esphomes_own(node_file):
    assert [o["platform"] for o in load(node_file)["ota"]] == ["esphome"]


@nodes
def test_uploads_are_encrypted_with_the_api_key(node_file):
    """A bare `encryption:` reuses `api: encryption: key`, and the node then
    refuses a plaintext upload outright."""
    ota = network_ota(load(node_file))
    assert "encryption" in ota
    assert ota["encryption"] is None, "a bare `encryption:` inherits the API key"
    assert "key" in load(node_file)["api"]["encryption"]


@nodes
def test_there_is_no_password_or_plaintext_fallback(node_file):
    ota = network_ota(load(node_file))
    assert "password" not in ota
    assert "allow_plaintext_upload" not in (ota["encryption"] or {})


@nodes
def test_there_is_no_http_firmware_upload(node_file):
    """`web_server` and `captive_portal` each bring an HTTP upload form. The
    captive portal's has no login at all, only the hotspot's password."""
    node = load(node_file)
    assert "web_server" not in node
    assert "captive_portal" not in node


@nodes
def test_the_fallback_hotspot_stays(node_file):
    """Without the captive portal the hotspot still comes up when Wi-Fi is
    lost, and an encrypted OTA to 192.168.4.1 can still reach the board."""
    ap = load(node_file)["wifi"]["ap"]
    assert {"ssid", "password"} <= set(ap)


@nodes
def test_rollback_and_safe_mode_are_left_on(node_file):
    """A new image is only kept once it boots cleanly; until then a crash
    loop goes back to the previous slot. Both are ESPHome's defaults, and
    turning either off removes that."""
    node = load(node_file)
    advanced = node["esp32"].get("framework", {}).get("advanced", {})
    assert advanced.get("enable_ota_rollback", True) is True
    assert not (node.get("safe_mode") or {}).get("disabled", False)


@nodes
def test_the_board_uses_all_8_mb_of_its_flash(node_file):
    """The E8's ESP32-WROOM-32UE has 8 MB of flash. ESPHome assumes 4 MB unless
    told, which gives each OTA slot 1.75 MB instead of 3.75 MB."""
    assert load(node_file)["esp32"]["flash_size"] == "8MB"


@nodes
def test_the_partition_table_cannot_be_rewritten_over_the_network(node_file):
    """`allow_partition_access` lets an OTA upload replace the partition table
    and the bootloader. A power cut during that leaves a board that only a USB
    flash brings back, so the move to 8 MB is a one-time USB flash instead."""
    assert "allow_partition_access" not in network_ota(load(node_file))


@nodes
def test_the_build_is_trimmed_for_the_e8s_chip(node_file):
    """What rack 2's boot log suggested: the E8's ESP32 is rev 3.1 and its
    flash needs only the generic driver, so the build leaves out the
    workarounds for older chips and the other vendors' drivers, and uses
    SRAM1 as 40 KB more IRAM."""
    advanced = load(node_file)["esp32"]["framework"]["advanced"]
    assert advanced["flash_chip"] == "generic"
    assert advanced["minimum_chip_revision"] == "3.1"
    assert advanced["sram1_as_iram"] is True


def test_every_node_takes_updates_the_same_way():
    blocks = {f.stem: network_ota(load(f)) for f in NODE_FILES}
    first = next(iter(blocks.values()))
    assert all(block == first for block in blocks.values()), blocks


# --------------------------------------------------------------------------
# What ESPHome actually builds
# --------------------------------------------------------------------------
@requires_esphome
@nodes
def test_esphome_resolves_exactly_one_upload_path(node_file):
    """Catches a component that loads an upload path the YAML never names."""
    platforms = [o["platform"] for o in resolved(node_file)["ota"]]
    assert platforms == ["esphome"]


@requires_esphome
@nodes
def test_esphome_builds_with_rollback(node_file):
    """ESPHome switches rollback off by itself when OTA or safe mode is
    missing, so this one flag proves all three are there."""
    config = resolved(node_file)
    assert config["esp32"]["framework"]["advanced"]["enable_ota_rollback"] is True


@requires_esphome
@nodes
def test_esphome_builds_for_8_mb(node_file):
    assert resolved(node_file)["esp32"]["flash_size"] == "8MB"


# --------------------------------------------------------------------------
# Home Assistant can see an update happen
# --------------------------------------------------------------------------
def firmware_sensor(node: dict) -> dict:
    (sensor,) = [t for t in node["text_sensor"] if t.get("id") == "ota_status"]
    return sensor


@nodes
def test_each_board_has_a_firmware_update_sensor(node_file):
    """Covers what the Device Builder's update entity does not: an upload from
    a laptop, and how a failed one ended."""
    sensor = firmware_sensor(load(node_file))
    assert sensor["platform"] == "template"
    assert sensor["name"] == "Firmware update"
    assert sensor["entity_category"] == "diagnostic"


@nodes
def test_the_sensor_reads_idle_after_every_boot(node_file):
    """A successful update ends in a reboot; the sensor must not sit on
    "In progress" or unknown afterwards."""
    on_boot = load(node_file)["esphome"]["on_boot"]
    actions = [a for step in on_boot for a in step.get("then", [])]
    assert {"text_sensor.template.publish": {"id": "ota_status", "state": "Idle"}} in actions


@nodes
def test_state_changes_feed_the_sensor_through_the_shared_labels(node_file):
    (step,) = network_ota(load(node_file))["on_state_change"]
    body = step["lambda"]
    assert "${ota_state_text}" in body, "paste the substitution, do not retype the labels"
    assert "ota_label_to_publish(state," in body, "the labels reach the sensor through it"
    assert "id(ota_status).publish_state(" in body


@nodes
def test_progress_is_not_sent_once_per_chunk(node_file):
    """on_state_change fires In progress for every chunk of the upload. Sending
    each to Home Assistant is the kind of message flood that dropped rack 2's
    API connection in October (PR #38), so only a change is published."""
    (step,) = network_ota(load(node_file))["on_state_change"]
    body = step["lambda"]
    assert "${ota_label_to_publish}" in body, "paste the tested rule, do not retype it"
    assert "ota_label_to_publish(state, id(ota_status).state)" in body
    assert "!= text" not in body and ".state !=" not in body


def test_every_board_shares_the_same_labels():
    labels = {f.stem: load(f)["substitutions"]["ota_state_text"] for f in NODE_FILES}
    assert len(set(labels.values())) == 1, labels


# --------------------------------------------------------------------------
# The rack goes dark while an update is written, and comes back if it fails
# --------------------------------------------------------------------------
def global_var(node: dict, name: str) -> dict:
    (var,) = [g for g in node["globals"] if g["id"] == name]
    return var


def lambda_sets(action: dict, value: str) -> bool:
    return "lambda" in action and f"id(ota_active) = {value};" in action["lambda"]


def render_body(node: dict) -> str:
    (script,) = [s for s in node["script"] if s["id"] == "render"]
    return script["then"][0]["lambda"]


@nodes
def test_the_board_remembers_an_update_is_running(node_file):
    """Not restored: a board that boots is never mid-upload."""
    var = global_var(load(node_file), "ota_active")
    assert var["type"] == "bool"
    assert var["restore_value"] is False
    assert var["initial_value"] == "false"


@nodes
def test_an_update_darkens_the_rack(node_file):
    """Strands off and the 12 V relay open while flash is erased and written,
    so a dark rack shows an update is running.

    The upload holds the main loop, so the lights would never send the black
    frame render asks for, and the power supply's keep_on_time would never run
    out: on_begin has to send the frames and open the relay itself."""
    node = load(node_file)
    begin = network_ota(node)["on_begin"]
    assert lambda_sets(begin[0], "true"), "flag first, so the render below paints dark"
    assert begin[1] == {"script.execute": "render"}
    flush = begin[2]["lambda"]
    assert "${strand_ids}" in flush
    assert "->write_state(light);" in flush
    # The driver drops a frame sent within one frame time of the last, and the
    # blocked loop never retries it: wait that out before sending.
    assert flush.index("delay(10);") < flush.index("write_state") < flush.index("on_powerdown()")
    for light in node["light"]:
        assert "max_refresh_rate" not in light, light["id"]
    # Never zero the supply's claim count under a strand still holding one.
    assert "if (!id(led_rail)->is_enabled()) id(led_rail)->on_powerdown();" in flush
    assert len(begin) == 3


@nodes
def test_the_update_flush_covers_every_strand(node_file):
    node = load(node_file)
    listed = re.findall(r"id\((row_[a-n])\)", node["substitutions"]["strand_ids"])
    assert listed == [light["id"] for light in node["light"]]


@nodes
def test_a_locator_hold_still_expires_across_an_update(node_file):
    """The hold timer is the only thing that clears a timed locator. Stopping
    it at the start of an update that then fails would leave the locator lit
    for good and the rest of the rack dark. Left running, it expires on time;
    the render it triggers mid-upload paints dark anyway."""
    ota = network_ota(load(node_file))
    for hook in ("on_begin", "on_error", "on_abort"):
        assert {"script.stop": "hold_locator"} not in ota[hook], hook


@nodes
@pytest.mark.parametrize("hook", ["on_error", "on_abort"])
def test_a_failed_update_brings_the_picture_back(node_file, hook):
    """The board keeps running the old firmware, so it must look like it."""
    actions = network_ota(load(node_file))[hook]
    assert lambda_sets(actions[0], "false")
    assert actions[-1] == {"script.execute": "render"}


@nodes
def test_render_paints_nothing_during_an_update(node_file):
    """A dashboard click or a locator timeout mid-upload calls render too; it
    must keep the rack dark, and leave cell_state alone for afterwards."""
    body = render_body(load(node_file))
    assert "id(ota_active)" in body
    assert body.index("id(ota_active)") < body.index("esphome::light::LightState *strand[")
    assert "id(cell_state)[i] =" not in body
