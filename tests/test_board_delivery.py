"""Stage 5: a Delivery sensor per board and per rack of older boards.

docs/board-protocol.md 8.7 (Gustav 22:42Z): each 0.0.48 board's sensor sits
on its existing ESPHome device, matched by MAC, with the board's key as its
unique id, so renaming the ESPHome device keeps the entity. A rack of older
boards gets one sensor on the integration's device. Attributes are
timestamps, never elapsed seconds: healthy boards idle for an hour write no
state, and a reload leaves no duplicate entity, listener or timer.
"""

from __future__ import annotations

import asyncio

from test_board_directory import KEY
from test_board_link import Cellar, legacy_cellar

from cellar_tracker.board_power import Want
from cellar_tracker.board_protocol import Levels
from cellar_tracker.const import SIGNAL_BOARD_HEALTH
from cellar_tracker.sensor import DELIVERY_STATES, async_track_board_delivery

ENTRY = "entry1"
CELLAR_DEVICE = {"identifiers": {("cellar_tracker", ENTRY)}}
AMBER = (255, 140, 40)
ROW = "U" * 7 + "." * 42


class Added:
    """What Home Assistant's entity platform does with added entities."""

    def __init__(self, hass):
        self.hass = hass
        self.entities = []

    def __call__(self, entities):
        for entity in entities:
            entity.hass = self.hass
            asyncio.run(entity.async_added_to_hass())
            self.entities.append(entity)

    def by_id(self):
        return {e.unique_id: e for e in self.entities}

    def remove_all(self):
        for entity in self.entities:
            for remover in entity.__dict__.get("removers", []):
                remover()
        self.entities = []


def track(cellar):
    added = Added(cellar.hass)
    stop = async_track_board_delivery(cellar.hass, ENTRY, CELLAR_DEVICE, added)
    return added, stop


def uid(key):
    return f"{ENTRY}_delivery_" + "".join(c if c.isalnum() else "_" for c in key)


def health_targets(hass):
    return len(hass.data.get("_dispatcher", {}).get(SIGNAL_BOARD_HEALTH, []))


def confirmed_r2(cellar):
    cellar.link.want("Rack 2", Want(ROW, None, Levels(50, 100, AMBER)))
    cellar.ticks(10)
    assert cellar.link.ctrl.delivery(KEY["r2"]) == "confirmed"


def test_each_board_gets_a_delivery_sensor_on_its_esphome_device():
    cellar = Cellar()
    added, _ = track(cellar)
    cellar.owned_all()
    sensors = added.by_id()
    assert set(sensors) == {uid(KEY[n]) for n in ("1a", "1b", "r2")}
    r2 = sensors[uid(KEY["r2"])]
    assert r2.device_info["connections"] == {("mac", "aa:00:00:00:00:02")}
    assert "identifiers" not in r2.device_info, "the ESPHome device, not a new one"
    assert r2.entity_category == "diagnostic"
    assert r2.translation_key == "board_delivery"
    assert r2.options == DELIVERY_STATES
    confirmed_r2(cellar)
    assert r2.native_value == "confirmed"
    attrs = r2.extra_state_attributes
    assert attrs["rack"] == "Rack 2" and attrs["rows"] == "A-G"
    assert attrs["pending_reason"] is None
    assert attrs["firmware"] == "reporting"
    assert isinstance(attrs["last_confirmed_at"], str), "a timestamp"
    assert "key" not in attrs and "delivery" not in attrs


def test_attributes_are_timestamps_never_elapsed_seconds():
    cellar = Cellar()
    added, _ = track(cellar)
    cellar.owned_all()
    confirmed_r2(cellar)
    for sensor in added.entities:
        for name in sensor.extra_state_attributes:
            assert not name.endswith(("_s", "_seconds", "_ago", "elapsed")), name


def test_a_rack_of_older_boards_gets_one_sensor_on_the_integration_device():
    cellar = legacy_cellar()
    added, _ = track(cellar)
    sensors = added.by_id()
    rack2 = sensors[uid("rack:rack 2")]
    assert rack2.device_info == CELLAR_DEVICE
    assert rack2.translation_key == "rack_delivery"
    assert rack2.translation_placeholders == {"location": "Rack 2"}
    assert rack2.native_value in ("unconfirmed", "unknown")
    assert "next_resend_at" in rack2.extra_state_attributes
    assert uid(KEY["1a"]) in sensors and uid(KEY["1b"]) in sensors
    assert len(sensors) == 3, "the older board itself has no board sensor"


def test_a_board_appearing_later_is_added_once():
    from test_board_directory import add_board
    from test_board_link import BOOTS, SPEC_R2, model

    cellar = Cellar(boards=("1a", "1b"))
    added, _ = track(cellar)
    cellar.owned_all()
    assert uid(KEY["r2"]) not in added.by_id()
    cellar.models["r2"] = model(SPEC_R2, BOOTS["r2"])
    add_board(cellar.hass, "r2")
    cellar.hass.bus.deliver("entity_registry_updated", {"action": "create"})
    cellar.hass.settle()
    cellar.publish("r2")
    cellar.ticks(30)
    ids = [e.unique_id for e in added.entities]
    assert ids.count(uid(KEY["r2"])) == 1
    assert len(ids) == len(set(ids)), "no duplicates however often the signal fires"


def test_renaming_the_esphome_device_keeps_the_same_entity():
    cellar = Cellar()
    added, _ = track(cellar)
    cellar.owned_all()
    before = list(added.entities)
    registry = cellar.hass.device_registry
    for device in registry.devices.values():
        if device.name == "winerackr2led":
            device.name = "cellar-rack-two"
            device.name_by_user = "Cellar rack two"
    cellar.hass.bus.deliver("device_registry_updated", {"action": "update"})
    cellar.hass.settle()
    cellar.ticks(5)
    assert added.entities == before, "no new entity"
    assert uid(KEY["r2"]) in added.by_id()


def test_healthy_boards_idle_for_an_hour_write_no_state():
    cellar = Cellar()
    added, _ = track(cellar)
    cellar.owned_all()
    confirmed_r2(cellar)
    cellar.ticks(30)
    writes = {e.unique_id: e.state_writes for e in added.entities}
    cellar.ticks(3600)
    assert {e.unique_id: e.state_writes for e in added.entities} == writes


def test_a_change_writes_only_the_board_it_concerns():
    cellar = Cellar()
    added, _ = track(cellar)
    cellar.owned_all()
    cellar.ticks(10)
    writes = {e.unique_id: e.state_writes for e in added.entities}
    confirmed_r2(cellar)
    after = {e.unique_id: e.state_writes for e in added.entities}
    assert after[uid(KEY["r2"])] > writes[uid(KEY["r2"])]
    assert after[uid(KEY["1a"])] == writes[uid(KEY["1a"])]


def test_a_forgotten_board_becomes_unavailable():
    from homeassistant.helpers import device_registry as dr

    from cellar_tracker.board_directory import async_forget_board

    cellar = Cellar()
    added, _ = track(cellar)
    cellar.owned_all()
    b = added.by_id()[uid(KEY["1b"])]
    assert b.available is True
    dr.async_get(cellar.hass).remove("dev_1b")
    cellar.hass.bus.deliver("device_registry_updated", {"action": "remove"})
    cellar.hass.settle()
    assert b.available is True, "missing: still listed, offline"
    assert b.native_value == "offline"
    assert asyncio.run(async_forget_board(cellar.hass, KEY["1b"]))
    cellar.hass.settle()
    assert b.available is False
    assert [e.unique_id for e in added.entities].count(uid(KEY["1b"])) == 1


def test_a_reload_leaves_no_duplicate_entity_listener_or_timer():
    cellar = Cellar()
    added, stop = track(cellar)
    cellar.owned_all()
    assert health_targets(cellar.hass) == 1 + len(added.entities)
    # Unload: the platform removes its entities, the entry undoes the tracker.
    added.remove_all()
    stop()
    cellar.reload()
    assert health_targets(cellar.hass) == 0
    again, _ = track(cellar)
    cellar.owned_all()
    assert len(again.entities) == 3
    assert health_targets(cellar.hass) == 1 + 3
    ticks = [t for t in cellar.hass.later if not t[2] and t[0] == 1.0]
    assert len(ticks) == 1, "only the link's tick: the sensors keep no timer"


def test_no_link_no_sensors():
    from test_board_link import Hass

    hass = Hass()
    added = Added(hass)
    stop = async_track_board_delivery(hass, ENTRY, CELLAR_DEVICE, added)
    assert added.entities == []
    stop()
