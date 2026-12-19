"""Test harness for the CellarTracker integration.

Generics here use ``typing.Generic`` with a UP046 suppression rather than PEP
695 type parameters. CI runs 3.12 and 3.13 where the modern form is valid, but
the development container runs 3.11, and a harness that cannot be imported
locally is a harness nobody runs before pushing.

Home Assistant is a very heavy test dependency (``pytest-homeassistant-custom-component``
pulls in the full HA core). These unit tests exercise *our* logic - error
classification, the reauth flow, inventory parsing - none of which needs a running
Home Assistant. So we stub the handful of ``homeassistant.*`` symbols the
integration imports.

Anything that genuinely needs HA's flow engine or entity registry belongs in a
separate integration-test suite (see F-19 in the review).
"""

from __future__ import annotations

import asyncio
import dataclasses
import enum
import json as _json
import pathlib
import sys
import types
import typing
from datetime import UTC
from datetime import datetime as _datetime

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "custom_components"))


def _module(name: str, **attrs: object) -> types.ModuleType:
    """Register a stub module in ``sys.modules``."""
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    sys.modules[name] = mod
    return mod


# --- homeassistant.exceptions -------------------------------------------------
class ConfigEntryAuthFailed(Exception):
    """Stub of homeassistant.exceptions.ConfigEntryAuthFailed."""


class ConfigEntryNotReady(Exception):
    """Stub of homeassistant.exceptions.ConfigEntryNotReady."""


class HomeAssistantError(Exception):
    """Stub of homeassistant.exceptions.HomeAssistantError.

    Keeps the translation arguments so a test can check the error would render
    from strings.json rather than be a bare message.
    """

    def __init__(
        self, *args, translation_domain=None, translation_key=None, translation_placeholders=None
    ):
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders


class ServiceValidationError(HomeAssistantError):
    """Stub of homeassistant.exceptions.ServiceValidationError (a HomeAssistantError)."""

    def __init__(
        self, *args, translation_domain=None, translation_key=None, translation_placeholders=None
    ):
        super().__init__(*args)
        self.translation_domain = translation_domain
        self.translation_key = translation_key
        self.translation_placeholders = translation_placeholders


class UpdateFailed(Exception):
    """Stub of homeassistant.helpers.update_coordinator.UpdateFailed."""


# --- homeassistant.helpers.update_coordinator ---------------------------------
_DataT = typing.TypeVar("_DataT")
_RuntimeT = typing.TypeVar("_RuntimeT")
_CoordinatorT = typing.TypeVar("_CoordinatorT")


class DataUpdateCoordinator(typing.Generic[_DataT]):  # noqa: UP046
    """Minimal stand-in that records what the real base class would receive.

    ``config_entry`` is captured explicitly rather than absorbed into
    ``**kwargs``: Home Assistant 2024.11 added it and is making it mandatory,
    so a test has to be able to see whether we passed it.
    """

    def __init__(
        self, hass, logger, *, name=None, config_entry=None, update_interval=None, **kwargs
    ):
        self.hass = hass
        self.logger = logger
        self.name = name
        self.config_entry = config_entry
        self.update_interval = update_interval
        self.init_kwargs = kwargs
        self.data = None

    async def async_config_entry_first_refresh(self):
        """No-op: tests that want data drive _async_update_data directly."""
        return


# --- homeassistant.config_entries --------------------------------------------
class ConfigEntry(typing.Generic[_RuntimeT]):  # noqa: UP046
    """Lightweight config entry double.

    Generic like the real one since 2024.11, so ConfigEntry[WineCellarData]
    is a usable annotation rather than a TypeError at import.
    """

    def __init__(self, *, entry_id="test_entry", data=None, options=None, title="alice"):
        self.entry_id = entry_id
        self.data = data or {}
        self.options = options or {}
        self.title = title
        self.unload_callbacks = []
        # Home Assistant 2024.6+: where an integration keeps its live objects.
        self.runtime_data = None

    def as_dict(self):
        """The shape diagnostics redacts; runtime_data is deliberately absent."""
        return {
            "entry_id": self.entry_id,
            "title": self.title,
            "data": dict(self.data),
            "options": dict(self.options),
        }

    def async_on_unload(self, callback):
        self.unload_callbacks.append(callback)
        return callback

    def add_update_listener(self, listener):
        return listener


class _Aborted(Exception):
    """Raised by the stub when a flow helper would abort."""


class _FlowBase:
    """Shared fake for ConfigFlow/OptionsFlow result helpers.

    Each helper returns a plain dict describing what HA would have done, so tests
    can assert on flow outcomes without HA's data_entry_flow engine.
    """

    hass = None
    context: dict

    def __init_subclass__(cls, **kwargs):
        # Swallow the `domain=DOMAIN` keyword the real ConfigFlow accepts.
        kwargs.pop("domain", None)
        super().__init_subclass__(**kwargs)

    def async_show_form(self, *, step_id, data_schema=None, errors=None, **kwargs):
        return {
            "type": "form",
            "step_id": step_id,
            "data_schema": data_schema,
            "errors": errors or {},
            **kwargs,
        }

    def async_create_entry(self, *, title, data, **kwargs):
        return {"type": "create_entry", "title": title, "data": data}

    def async_abort(self, *, reason, **kwargs):
        return {"type": "abort", "reason": reason}

    async def async_set_unique_id(self, unique_id):
        self.unique_id = unique_id

    def _abort_if_unique_id_configured(self):
        if any(getattr(e, "unique_id", None) == self.unique_id for e in self._existing_entries):
            raise _Aborted("already_configured")

    # Entries Home Assistant already has for this domain.
    _existing_entries: list = []

    def _async_current_entries(self, include_ignore=False):
        return list(self._existing_entries)

    # --- reauth helpers (HA >= 2024.11) ---
    def _get_reauth_entry(self):
        return self.hass.config_entries.async_get_entry(self.context["entry_id"])

    def async_update_reload_and_abort(
        self, entry, *, data_updates=None, reason="reauth_successful", **kwargs
    ):
        if data_updates:
            entry.data = {**entry.data, **data_updates}
        return {"type": "abort", "reason": reason, "entry": entry}


class ConfigFlow(_FlowBase):
    """Stub of homeassistant.config_entries.ConfigFlow."""


class OptionsFlow(_FlowBase):
    """Stub of homeassistant.config_entries.OptionsFlow."""

    config_entry: ConfigEntry


_module("homeassistant")
_module(
    "homeassistant.const",
    CONF_PASSWORD="password",
    CONF_USERNAME="username",
    CONF_SCAN_INTERVAL="scan_interval",
    PERCENTAGE="%",
    EVENT_STATE_CHANGED="state_changed",
    EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config"),
)
_module(
    "homeassistant.config_entries",
    ConfigEntry=ConfigEntry,
    ConfigFlow=ConfigFlow,
    OptionsFlow=OptionsFlow,
)


class SupportsResponse(enum.StrEnum):
    """Stub of homeassistant.core.SupportsResponse."""

    NONE = "none"
    OPTIONAL = "optional"
    ONLY = "only"


class ServiceCall:
    """Stub of homeassistant.core.ServiceCall: just the data a handler reads."""

    def __init__(self, hass, domain, service, data=None, context=None, return_response=False):
        self.hass = hass
        self.domain = domain
        self.service = service
        self.data = data or {}
        self.context = context
        self.return_response = return_response


def _callback(func):
    """Stub of homeassistant.core.callback: marks the function like upstream."""
    func._hass_callback = True
    return func


class _Event(typing.Generic[_DataT]):  # noqa: UP046
    """Stub of homeassistant.core.Event, generic over its data like upstream."""


class CoreState(enum.Enum):
    """Stub of homeassistant.core.CoreState."""

    not_running = "NOT_RUNNING"
    starting = "STARTING"
    running = "RUNNING"
    stopping = "STOPPING"
    final_write = "FINAL_WRITE"
    stopped = "STOPPED"


_module(
    "homeassistant.core",
    HomeAssistant=object,
    CoreState=CoreState,
    Event=_Event,
    callback=_callback,
    SupportsResponse=SupportsResponse,
    ServiceCall=ServiceCall,
    ServiceResponse=dict,
)
_module(
    "homeassistant.exceptions",
    ConfigEntryAuthFailed=ConfigEntryAuthFailed,
    ConfigEntryNotReady=ConfigEntryNotReady,
    HomeAssistantError=HomeAssistantError,
    ServiceValidationError=ServiceValidationError,
)
_module("homeassistant.helpers")
_module(
    "homeassistant.helpers.update_coordinator",
    DataUpdateCoordinator=DataUpdateCoordinator,
    UpdateFailed=UpdateFailed,
)
_module(
    "homeassistant.helpers.entity",
    EntityCategory=types.SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config"),
)


@dataclasses.dataclass(frozen=True, kw_only=True)
class EntityDescription:
    """Stub of homeassistant.helpers.entity.EntityDescription."""

    key: str
    translation_key: str | None = None
    device_class: object = None
    entity_category: object = None
    icon: str | None = None
    name: str | None = None


@dataclasses.dataclass(frozen=True, kw_only=True)
class SensorEntityDescription(EntityDescription):
    """Stub of homeassistant.components.sensor.SensorEntityDescription."""

    native_unit_of_measurement: str | None = None
    options: list[str] | None = None
    state_class: object = None
    suggested_display_precision: int | None = None


class DeviceEntryType(enum.StrEnum):
    """Stub of homeassistant.helpers.device_registry.DeviceEntryType."""

    SERVICE = "service"


class DeviceInfo(dict):
    """Stub of homeassistant.helpers.device_registry.DeviceInfo.

    A TypedDict upstream, so a plain dict at runtime; subclassing dict keeps
    the tests reading it exactly as Home Assistant would.
    """

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


# Attached after definition: the helpers.entity stub is registered above.
sys.modules["homeassistant.helpers.entity"].EntityDescription = EntityDescription


class FakeDeviceRegistry:
    """Stub of the device registry: ``devices`` keyed by device id, as upstream.

    Each device carries only what the firmware check reads. An ESPHome board
    built with ``esphome: project:`` is registered with the project's two
    halves as manufacturer and model, and "<project version> (ESPHome x)" as
    its software version.
    """

    def __init__(self):
        self.devices = {}

    def add(
        self,
        device_id,
        *,
        name,
        manufacturer="guvhas",
        model="cellartracker",
        sw_version=None,
        name_by_user=None,
        connections=frozenset(),
        disabled_by=None,
        config_entries=frozenset(),
    ):
        self.devices[device_id] = types.SimpleNamespace(
            id=device_id,
            config_entries=set(config_entries),
            name=name,
            name_by_user=name_by_user,
            manufacturer=manufacturer,
            model=model,
            sw_version=sw_version,
            connections=set(connections),
            disabled_by=disabled_by,
        )
        return self.devices[device_id]

    def remove(self, device_id):
        self.devices.pop(device_id, None)

    def async_get(self, device_id):
        return self.devices.get(device_id)


def _device_registry(hass):
    if getattr(hass, "device_registry", None) is None:
        hass.device_registry = FakeDeviceRegistry()
    return hass.device_registry


_module(
    "homeassistant.helpers.device_registry",
    CONNECTION_NETWORK_MAC="mac",
    DeviceEntryType=DeviceEntryType,
    DeviceInfo=DeviceInfo,
    EVENT_DEVICE_REGISTRY_UPDATED="device_registry_updated",
    async_get=_device_registry,
)


# --- homeassistant.helpers.issue_registry -------------------------------------
class IssueSeverity(enum.StrEnum):
    """Stub of homeassistant.helpers.issue_registry.IssueSeverity."""

    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"


class FakeIssueRegistry:
    """Stub of the issue registry: ``issues`` keyed by (domain, issue_id)."""

    def __init__(self):
        self.issues = {}


def _issue_registry(hass):
    if getattr(hass, "issue_registry", None) is None:
        hass.issue_registry = FakeIssueRegistry()
    return hass.issue_registry


def _async_create_issue(hass, domain, issue_id, **kwargs):
    _issue_registry(hass).issues[(domain, issue_id)] = types.SimpleNamespace(
        domain=domain, issue_id=issue_id, **kwargs
    )


def _async_delete_issue(hass, domain, issue_id):
    _issue_registry(hass).issues.pop((domain, issue_id), None)


_module(
    "homeassistant.helpers.issue_registry",
    IssueSeverity=IssueSeverity,
    async_get=_issue_registry,
    async_create_issue=_async_create_issue,
    async_delete_issue=_async_delete_issue,
)

_module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object)
# HomeAssistantView lives here canonically; components.http merely re-exports it.
_module("homeassistant.helpers.http", HomeAssistantView=object)


@dataclasses.dataclass(frozen=True)
class TextSelectorConfig:
    """Stub of homeassistant.helpers.selector.TextSelectorConfig."""

    multiline: bool = False


class TextSelector:
    """Stub of homeassistant.helpers.selector.TextSelector.

    Callable like the real one, which voluptuous uses to validate the field:
    it accepts a string and returns it unchanged.
    """

    def __init__(self, config=None):
        self.config = config or TextSelectorConfig()

    def __call__(self, value):
        if not isinstance(value, str):
            raise ValueError("expected a string")
        return value


@dataclasses.dataclass(frozen=True)
class NumberSelectorConfig:
    """Stub of homeassistant.helpers.selector.NumberSelectorConfig."""

    min: float | None = None
    max: float | None = None
    step: float | None = None
    unit_of_measurement: str | None = None
    mode: str | None = None


class NumberSelector:
    """Stub of homeassistant.helpers.selector.NumberSelector: returns a float."""

    def __init__(self, config=None):
        self.config = config or NumberSelectorConfig()

    def __call__(self, value):
        number = float(value)
        if self.config.min is not None and number < self.config.min:
            raise ValueError("too small")
        if self.config.max is not None and number > self.config.max:
            raise ValueError("too big")
        return number


class ColorRGBSelector:
    """Stub of homeassistant.helpers.selector.ColorRGBSelector: three channels."""

    def __init__(self, config=None):
        self.config = config

    def __call__(self, value):
        channels = [int(c) for c in value]
        if len(channels) != 3:
            raise ValueError("expected three channels")
        return channels


_module(
    "homeassistant.helpers.selector",
    ColorRGBSelector=ColorRGBSelector,
    NumberSelector=NumberSelector,
    NumberSelectorConfig=NumberSelectorConfig,
    NumberSelectorMode=types.SimpleNamespace(BOX="box", SLIDER="slider"),
    TextSelector=TextSelector,
    TextSelectorConfig=TextSelectorConfig,
)


class section:  # noqa: N801 - named like Home Assistant's
    """Stub of homeassistant.data_entry_flow.section: a nested, collapsible schema."""

    def __init__(self, schema, options=None):
        self.schema = schema
        self.options = options or {}

    def __call__(self, value):
        return self.schema(value)


_module("homeassistant.data_entry_flow", section=section)
# The real ConfigType is dict[str, Any]; async_setup takes one.
_module("homeassistant.helpers.typing", ConfigType=dict)


def require_loop_job(target, what):
    """Home Assistant runs a dispatcher target, bus listener, event filter
    or timer action on the event loop only if it is a coroutine function or
    marked @callback; any other plain function becomes an executor job (a
    worker thread). The integration's own targets must never be that
    (Gustav's re-review of 7d0895e, P1: checked against Core 2026.8.0)."""
    import inspect as _inspect

    func = getattr(target, "__func__", target)
    module = getattr(func, "__module__", "") or ""
    if not module.startswith("cellar_tracker"):
        return
    if _inspect.iscoroutinefunction(func) or getattr(func, "_hass_callback", False):
        return
    raise AssertionError(
        f"{what} {func!r} would run in Home Assistant's executor: mark it @callback"
    )


def _async_call_later(hass, delay, action):
    """Stub of helpers.event.async_call_later.

    Nothing runs by itself: the call is recorded on ``hass.later`` as
    ``[delay, action, cancelled]``, and a test fires it when it wants to.
    """
    require_loop_job(action, "timer action")
    timer = [delay, action, False]
    hass.later.append(timer)

    def cancel():
        timer[2] = True

    return cancel


_module("homeassistant.helpers.event", async_call_later=_async_call_later)


def _async_dispatcher_connect(hass, signal, target):
    """Stub of helpers.dispatcher.async_dispatcher_connect, kept in hass.data."""
    require_loop_job(target, "dispatcher target")
    targets = hass.data.setdefault("_dispatcher", {}).setdefault(signal, [])
    targets.append(target)
    return lambda: targets.remove(target)


def _async_dispatcher_send(hass, signal, *args):
    for target in list(hass.data.get("_dispatcher", {}).get(signal, [])):
        target(*args)


_module(
    "homeassistant.helpers.dispatcher",
    async_dispatcher_connect=_async_dispatcher_connect,
    async_dispatcher_send=_async_dispatcher_send,
)


class FakeEntityRegistry:
    """Stub of the entity registry: entity ids by (domain, platform, unique id),
    and entries by entity id with the fields the board directory reads."""

    def __init__(self):
        self._ids = {}
        self.entities = {}

    def add(self, domain, platform, unique_id, entity_id):
        self._ids[(domain, platform, unique_id)] = entity_id

    def async_get_entity_id(self, domain, platform, unique_id):
        return self._ids.get((domain, platform, unique_id))

    def add_entry(self, entity_id, *, device_id, unique_id, platform="esphome", disabled_by=None):
        domain = entity_id.split(".", 1)[0]
        self.add(domain, platform, unique_id, entity_id)
        self.entities[entity_id] = types.SimpleNamespace(
            entity_id=entity_id,
            domain=domain,
            device_id=device_id,
            unique_id=unique_id,
            platform=platform,
            disabled_by=disabled_by,
        )
        return self.entities[entity_id]


def _async_entries_for_device(registry, device_id, include_disabled_entities=False):
    return [
        e
        for e in registry.entities.values()
        if e.device_id == device_id and (include_disabled_entities or e.disabled_by is None)
    ]


def _entity_registry(hass):
    if getattr(hass, "entity_registry", None) is None:
        hass.entity_registry = FakeEntityRegistry()
    return hass.entity_registry


_module(
    "homeassistant.helpers.entity_registry",
    async_get=_entity_registry,
    async_entries_for_device=_async_entries_for_device,
    EVENT_ENTITY_REGISTRY_UPDATED="entity_registry_updated",
)


def _async_at_started(hass, at_start):
    """Stub of helpers.start.async_at_started: these hass doubles have started."""
    at_start(hass)
    return lambda: None


_module("homeassistant.helpers.start", async_at_started=_async_at_started)
_module("homeassistant.util")
_module("homeassistant.util.dt", utcnow=lambda: _datetime.now(UTC))


def _async_redact_data(data, to_redact):
    """Stub of homeassistant.components.diagnostics.async_redact_data.

    Recurses the way the real helper does, so a test cannot pass by redacting
    only the top level of a nested structure.
    """
    if isinstance(data, list):
        return [_async_redact_data(item, to_redact) for item in data]
    if not isinstance(data, dict):
        return data
    return {
        key: ("**REDACTED**" if key in to_redact else _async_redact_data(value, to_redact))
        for key, value in data.items()
    }


_module("homeassistant.components.diagnostics", async_redact_data=_async_redact_data)
_module(
    "homeassistant.helpers.json",
    # The real helper is orjson-backed; stdlib json is equivalent for our
    # payload, which is only str/int/float.
    json_bytes=lambda data: _json.dumps(data).encode("utf-8"),
)


class FakeRequest:
    """Minimal aiohttp request exposing only the query string."""

    def __init__(self, **query):
        self.query = dict(query)


class StaticPathConfig:
    """Stub of homeassistant.components.http.StaticPathConfig."""

    def __init__(self, url_path, path, cache_headers=True):
        self.url_path = url_path
        self.path = path
        self.cache_headers = cache_headers


def _cv_string(value):
    """Stub of cv.string: scalars become text, containers and None are rejected."""
    import voluptuous as vol

    if value is None or isinstance(value, (list, dict, set, tuple)):
        raise vol.Invalid("string value is None or a container")
    return str(value)


def _config_entry_only_config_schema(domain):
    """Stub of cv.config_entry_only_config_schema; identity is all tests need."""
    return domain


# aiohttp is the real library: views.py builds real responses, and
# cellar_data catches real aiohttp.ClientError.
_module("homeassistant.components")
_module(
    "homeassistant.components.http",
    HomeAssistantView=object,
    StaticPathConfig=StaticPathConfig,
)


def _cv_boolean(value):
    """The real one's spellings: a script may write `true`, "yes" or "on"."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on", "enable"):
        return True
    if text in ("0", "false", "no", "off", "disable"):
        return False
    import voluptuous

    raise voluptuous.Invalid(f"invalid boolean value {value}")


sys.modules["homeassistant.helpers"].config_validation = _module(
    "homeassistant.helpers.config_validation",
    config_entry_only_config_schema=_config_entry_only_config_schema,
    string=_cv_string,
    # The real one: None is [], a list stays a list, anything else is wrapped.
    ensure_list=lambda value: (
        [] if value is None else value if isinstance(value, list) else [value]
    ),
    boolean=_cv_boolean,
)


class SensorEntity:
    """Stub of homeassistant.components.sensor.SensorEntity.

    Home Assistant's Entity base resolves each public property from the
    matching ``_attr_`` attribute. Modelling that here keeps tests reading the
    same surface a Home Assistant instance would, rather than reaching into
    private attributes and passing whatever they find.
    """

    # Home Assistant's Entity: set when the entity is added, None before.
    hass = None
    _attr_device_class = None
    _attr_entity_category = None
    _attr_extra_state_attributes = None
    _attr_icon = None
    _attr_name = None
    _attr_native_unit_of_measurement = None
    _attr_options = None
    _attr_state_class = None
    _attr_translation_key = None
    _attr_translation_placeholders = None
    _attr_unique_id = None

    @property
    def device_class(self):
        return self._described("device_class")

    @property
    def entity_category(self):
        return self._described("entity_category")

    @property
    def extra_state_attributes(self):
        return self._attr_extra_state_attributes

    # The slice of the entity lifecycle the rack sensors use: removers are
    # kept so a test can check a subscription is undone, and writes counted.
    state_writes = 0

    async def async_added_to_hass(self):
        return None

    def async_on_remove(self, remover):
        self.__dict__.setdefault("removers", []).append(remover)

    def async_write_ha_state(self):
        self.state_writes += 1

    @property
    def icon(self):
        return self._described("icon")

    @property
    def name(self):
        return self._described("name")

    @property
    def native_unit_of_measurement(self):
        return self._described("native_unit_of_measurement")

    @property
    def options(self):
        return self._described("options")

    @property
    def state_class(self):
        return self._described("state_class")

    entity_description = None

    def _described(self, attribute):
        """Home Assistant's Entity resolution order: _attr_ then description.

        Modelled here because the integration now carries device class, state
        class, unit, icon and category on a SensorEntityDescription. A stub
        that only read _attr_ would report None for all of them and the tests
        would be measuring the double rather than the entity.
        """
        value = getattr(self, f"_attr_{attribute}", None)
        if value is not None:
            return value
        if self.entity_description is not None:
            return getattr(self.entity_description, attribute, None)
        return None

    @property
    def translation_key(self):
        return self._described("translation_key")

    @property
    def translation_placeholders(self):
        return self._attr_translation_placeholders or {}

    @property
    def unique_id(self):
        return self._attr_unique_id


class CoordinatorEntity(typing.Generic[_CoordinatorT]):  # noqa: UP046
    """Stub of the CoordinatorEntity mixin.

    Generic like the real one, which has been parameterised by its coordinator
    since 2023. Without that, ``CoordinatorEntity[WineCellarData]`` in
    sensor.py is a TypeError at import - and a double that cannot express what
    the real base class expresses is how a typing bug hides.
    """

    def __init__(self, coordinator):
        self.coordinator = coordinator


_module(
    "homeassistant.components.sensor",
    SensorEntity=SensorEntity,
    SensorDeviceClass=types.SimpleNamespace(
        ENUM="enum", MONETARY="monetary", TIMESTAMP="timestamp"
    ),
    SensorEntityDescription=SensorEntityDescription,
    SensorStateClass=types.SimpleNamespace(MEASUREMENT="measurement", TOTAL="total"),
)
sys.modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntity


class SwitchEntity(SensorEntity):
    """Stub of homeassistant.components.switch.SwitchEntity.

    The same Entity surface as the sensor stub, plus ``is_on`` from
    ``_attr_is_on`` as Home Assistant resolves it.
    """

    _attr_is_on = None

    @property
    def is_on(self):
        return self._attr_is_on


_module("homeassistant.components.switch", SwitchEntity=SwitchEntity)


class NumberEntity(SensorEntity):
    """Stub of homeassistant.components.number.NumberEntity.

    Its range, step and mode resolve from ``_attr_`` as Home Assistant's do.
    """

    _attr_native_min_value = None
    _attr_native_max_value = None
    _attr_native_step = None
    _attr_mode = None

    @property
    def native_min_value(self):
        return self._attr_native_min_value

    @property
    def native_max_value(self):
        return self._attr_native_max_value

    @property
    def native_step(self):
        return self._attr_native_step

    @property
    def mode(self):
        return self._attr_mode


class NumberMode(enum.StrEnum):
    AUTO = "auto"
    BOX = "box"
    SLIDER = "slider"


_module("homeassistant.components.number", NumberEntity=NumberEntity, NumberMode=NumberMode)


class SelectEntity(SensorEntity):
    """Stub of homeassistant.components.select.SelectEntity."""

    _attr_current_option = None

    @property
    def current_option(self):
        return self._attr_current_option


_module("homeassistant.components.select", SelectEntity=SelectEntity)


class RestoreEntity:
    """Stub of helpers.restore_state.RestoreEntity.

    ``last_state`` is what Home Assistant saved for the entity before it
    restarted; a test sets it before adding the entity.
    """

    last_state = None

    async def async_get_last_state(self):
        return self.last_state


_module("homeassistant.helpers.restore_state", RestoreEntity=RestoreEntity)


class FakeCoordinator:
    """Stands in for WineCellarData in view tests.

    Renders ``inventory_body`` the same way the real coordinator does: the
    views serve those bytes directly rather than encoding per request, so a
    double without them would not exercise the code path that runs in
    production.
    """

    def __init__(self, *, currency="USD", bottles=None, data=True, year=2026, racks="", idle_off=0):
        from cellar_tracker.analytics import index_by_location_bin
        from cellar_tracker.lighting import LightingOptions
        from cellar_tracker.racks import parse_racks, rack_grid

        self.currency = currency
        self.year = year
        self.racks = parse_racks(racks)
        self.racks_idle_off = idle_off
        self.lighting_options = LightingOptions()
        self.refresh_requests = 0
        if not data:
            self.data = None
            self.inventory_body = b"[]"
        else:
            bottles = bottles or []
            self.data = {
                "total_bottles": len(bottles),
                "total_value": 0.0,
                "bottles": bottles,
                "location_index": index_by_location_bin(bottles),
                "racks": {
                    rack.location: {
                        "grid": rack_grid(bottles, rack, year),
                        "off_rack": 0,
                        "off_rack_bottles": [],
                    }
                    for rack in self.racks
                },
            }
            self.inventory_body = _json.dumps(bottles).encode("utf-8")

    def current_year(self):
        return self.year

    async def async_request_refresh(self):
        self.refresh_requests += 1

    async def async_request_manual_refresh(self):
        await self.async_request_refresh()
        return True


class FakeHttp:
    """Records what the component registered on hass.http."""

    def __init__(self):
        self.registered = []
        self.views = []
        self.static_paths = []

    def register_view(self, view):
        self.registered.append(type(view).__name__)
        self.views.append(view)

    async def async_register_static_paths(self, configs):
        self.static_paths.extend(configs)


class _ViewEntries:
    """The slice of hass.config_entries the views use."""

    def __init__(self, entries):
        self._entries = list(entries)

    def async_entries(self, domain=None):
        return list(self._entries)

    def async_get_entry(self, entry_id):
        return next((e for e in self._entries if e.entry_id == entry_id), None)


class ViewHass:
    """HomeAssistant double carrying config entries and an http/executor surface.

    Still constructed as ``ViewHass({DOMAIN: {entry_id: coordinator}})``: the
    coordinators are turned into loaded config entries here, so tests written
    against the old hass.data lookup keep working unchanged.
    """

    def __init__(self, data=None):
        self.data = data if data is not None else {}
        self.http = FakeHttp()
        entries = []
        for entry_id, coordinator in (self.data.get("cellar_tracker") or {}).items():
            entry = ConfigEntry(entry_id=entry_id)
            entry.runtime_data = coordinator
            entries.append(entry)
        self.config_entries = _ViewEntries(entries)
        self.services = FakeServices(self)
        self.bus = FakeBus()
        self.later = []
        self.entity_registry = FakeEntityRegistry()

    async def async_add_executor_job(self, func, *args):
        return func(*args)


class SetupHass:
    """Enough HomeAssistant to run async_setup_entry and async_unload_entry."""

    def __init__(self, *, unload_ok=True):
        self.data = {}
        self.http = FakeHttp()
        self.config_entries = _SetupEntries(unload_ok)
        self.services = FakeServices(self)
        self.bus = FakeBus()
        # Timers async_call_later recorded (the power budget's settling).
        self.later = []
        # What the state machine holds, entity id -> state string.
        self.states = FakeStates()
        # Coroutines handed to async_create_task, run by run_tasks().
        self.tasks = []

    async def async_add_executor_job(self, func, *args):
        return func(*args)

    def async_create_task(self, coro, *args, **kwargs):
        self.tasks.append(coro)
        _UNRUN.append(coro)

    def run_tasks(self):
        while self.tasks:
            asyncio.run(self.tasks.pop(0))


#: Coroutines SetupHass was handed; those a test never ran are closed after it.
_UNRUN: list = []


@pytest.fixture(autouse=True)
def _close_unrun_tasks():
    yield
    while _UNRUN:
        _UNRUN.pop().close()  # a coroutine that already ran: close() is a no-op


class FakeStates:
    """hass.states: get() answers an object with .state, or None."""

    def __init__(self):
        self.values = {}

    def get(self, entity_id):
        value = self.values.get(entity_id)
        return None if value is None else types.SimpleNamespace(state=value)


class _SetupEntries:
    def __init__(self, unload_ok=True):
        self.unload_ok = unload_ok

    async def async_forward_entry_setups(self, entry, platforms):
        return True

    async def async_unload_platforms(self, entry, platforms):
        return self.unload_ok

    async def async_reload(self, entry_id):
        return True

    def async_entries(self, domain=None):
        return []


class FakeServices:
    """Records registrations and runs calls through the registered schema.

    Validating through the schema, as Home Assistant does, is what makes a
    service test exercise the schema at all rather than only the handler.
    """

    def __init__(self, hass=None):
        self.hass = hass
        self.registered = {}

    def async_register(self, domain, service, handler, schema=None, supports_response=None):
        self.registered[(domain, service)] = types.SimpleNamespace(
            handler=handler,
            schema=schema,
            supports_response=supports_response or SupportsResponse.NONE,
        )

    def has_service(self, domain, service):
        return (domain, service) in self.registered

    async def async_call(
        self, domain, service, data=None, *, blocking=False, return_response=False
    ):
        entry = self.registered[(domain, service)]
        validated = entry.schema(dict(data or {})) if entry.schema else dict(data or {})
        call = ServiceCall(self.hass, domain, service, validated, return_response=return_response)
        return await entry.handler(call)


class FakeBus:
    """Records the events the integration fires, and the listeners it adds."""

    def __init__(self):
        self.events = []
        self.listeners = []

    def async_fire(self, event_type, event_data=None, **kwargs):
        self.events.append((event_type, dict(event_data or {})))

    def async_listen(self, event_type, listener, event_filter=None):
        require_loop_job(listener, "event listener")
        if event_filter is not None:
            require_loop_job(event_filter, "event filter")
            inner = listener

            def listener(event, _inner=inner, _filter=event_filter):
                if _filter(event.data):
                    _inner(event)

        entry = (event_type, listener)
        self.listeners.append(entry)

        def remove():
            self.listeners.remove(entry)

        return remove

    def deliver(self, event_type, data=None):
        """Call the listeners for `event_type`, as an event bus would."""
        event = types.SimpleNamespace(event_type=event_type, data=dict(data or {}))
        for kind, listener in list(self.listeners):
            if kind == event_type:
                listener(event)


class FakeHass:
    """Just enough HomeAssistant to run executor jobs inline."""

    def __init__(self, entries=None):
        self.config_entries = _FakeEntryManager(entries or {})
        self.executor_jobs = []
        self.bus = FakeBus()
        self.services = FakeServices(self)
        # helpers.storage.Store keeps its files here, keyed like the real one.
        self.storage_backend = {}
        self.storage_saves = 0
        self.storage_removed = []
        # Set to an exception instance to make the next load/save raise it.
        self.storage_load_error = None
        self.storage_save_error = None

    async def async_add_executor_job(self, func, *args):
        self.executor_jobs.append(getattr(func, "__name__", repr(func)))
        return func(*args)


class _FakeEntryManager:
    def __init__(self, entries):
        self._entries = entries

    def async_get_entry(self, entry_id):
        return self._entries.get(entry_id)


# --- homeassistant.helpers.aiohttp_client -------------------------------------
class FakeClientResponse:
    """Stand-in for an aiohttp ClientResponse used as an async context manager."""

    def __init__(self, text="", status=200, raise_for_status=None):
        self._text = text
        self.status = status
        self._raise_for_status = raise_for_status

    async def text(self):
        return self._text

    # What Content-Type declared, as aiohttp's ClientResponse.charset reads
    # it. Most exports declare none.
    charset = None

    @property
    def content(self):
        return _FakeStream(self._text.encode("utf-8"))

    def raise_for_status(self):
        if self._raise_for_status is not None:
            raise self._raise_for_status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _FakeStream:
    """The response body as aiohttp's StreamReader hands it out."""

    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]


class _RequestContext:
    def __init__(self, session, response, error, delay):
        self._session = session
        self._response = response
        self._error = error
        self._delay = delay

    async def __aenter__(self):
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return await self._response.__aenter__()

    async def __aexit__(self, *exc_info):
        return False


class FakeSession:
    """Records what was requested and returns a scripted response."""

    def __init__(self, *, text="", status=200, error=None, delay=0, raise_for_status=None):
        self.text = text
        self.status = status
        self.error = error
        self.delay = delay
        self.raise_for_status = raise_for_status
        self.requests = []

    def get(self, url, params=None, **kwargs):
        self.requests.append({"url": url, "params": dict(params or {})})
        response = FakeClientResponse(
            text=self.text, status=self.status, raise_for_status=self.raise_for_status
        )
        return _RequestContext(self, response, self.error, self.delay)


_module(
    "homeassistant.helpers.aiohttp_client",
    async_get_clientsession=lambda hass, *a, **kw: getattr(hass, "session", FakeSession()),
)


# --- homeassistant.helpers.storage --------------------------------------------
_StoreT = typing.TypeVar("_StoreT")


def _storage_backend(hass):
    """The dict standing in for .storage, whichever hass double this is."""
    return hass.__dict__.setdefault("storage_backend", {})


class Store(typing.Generic[_StoreT]):  # noqa: UP046
    """In-memory stand-in for helpers.storage.Store.

    Round-trips through JSON on save, as the real one does, so a test cannot
    pass by storing something Home Assistant would refuse to write.

    Failure modes as Home Assistant 2026.8 and 2026.12 really behave
    (helpers/storage.py, _async_handle_write_data and _async_load_data):

    * ``hass.storage_write_fails`` - True, or a set of keys - makes a save
      fail the way the real one does: the WriteError or SerializationError is
      logged and swallowed, async_save returns normally and nothing is
      written. ``hass.storage_write_failures`` counts those.
    * ``hass.storage_corrupt`` - a set of keys - makes the next load of each
      find invalid JSON: the file is moved aside to ``<key>.corrupt.<time>``, a persistent
      ``homeassistant`` Repairs issue ``storage_corruption_<key>_<time>`` is
      raised, and the load returns None.
    * A stored ``{}`` loads as None.
    * While ``hass.state`` is ``CoreState.stopping`` a save writes nothing: the
      data waits in this Store instance for Home Assistant's final write, and
      this instance's own async_load returns that pending data, not the file.
      Another instance for the same key reads the file.
    * ``hass.storage_on_save`` / ``hass.storage_on_load`` - a callable(key) -
      run after each save / load, so a test can start the shutdown between
      two writes or during a read.

    ``storage_load_error`` / ``storage_save_error`` still raise, for errors
    that do escape (an unsupported version on load, say).
    """

    def __init__(self, hass, version, key, *, private=False, atomic_writes=False, **kwargs):
        self.hass = hass
        self.version = version
        self.key = key
        self.private = private
        self.atomic_writes = atomic_writes
        self._pending = None

    def _fails(self, attribute):
        value = getattr(self.hass, attribute, None)
        return value is True or (isinstance(value, set | frozenset) and self.key in value)

    async def async_load(self):
        await asyncio.sleep(0)  # a real load yields: concurrent callers interleave
        error = getattr(self.hass, "storage_load_error", None)
        if error is not None:
            raise error
        hook = getattr(self.hass, "storage_on_load", None)
        if hook is not None:
            hook(self.key)
        if self._pending is not None:
            return _json.loads(_json.dumps(self._pending))  # as HA: pending first
        backend = _storage_backend(self.hass)
        if self._fails("storage_corrupt") and self.key in backend:
            # The file found corrupt is moved aside: a later write is clean.
            corrupt = self.hass.storage_corrupt
            if isinstance(corrupt, set):
                corrupt.discard(self.key)
            stamp = "2026-12-17T07:00:00+00:00"
            backend[f"{self.key}.corrupt.{stamp}"] = backend.pop(self.key)
            _async_create_issue(
                self.hass,
                "homeassistant",
                f"storage_corruption_{self.key}_{stamp}",
                is_persistent=True,
                translation_key="storage_corruption",
            )
            return None
        stored = backend.get(self.key)
        if stored is None or stored == {}:
            return None
        return _json.loads(_json.dumps(stored))

    async def async_save(self, data):
        await asyncio.sleep(0)  # a real save yields: concurrent callers interleave
        error = getattr(self.hass, "storage_save_error", None)
        if error is not None:
            raise error
        hook = getattr(self.hass, "storage_on_save", None)
        try:
            self._save(data)
        finally:
            if hook is not None:
                hook(self.key)

    def _save(self, data):
        if getattr(self.hass, "state", None) is CoreState.stopping:
            self._pending = data  # waits for EVENT_HOMEASSISTANT_FINAL_WRITE
            return
        self._pending = None
        if self._fails("storage_write_fails"):
            # Home Assistant logs "Error writing config for <key>" and returns.
            self.hass.__dict__["storage_write_failures"] = (
                getattr(self.hass, "storage_write_failures", 0) + 1
            )
            return
        _storage_backend(self.hass)[self.key] = _json.loads(_json.dumps(data))
        self.hass.__dict__["storage_saves"] = getattr(self.hass, "storage_saves", 0) + 1

    async def async_remove(self):
        _storage_backend(self.hass).pop(self.key, None)
        self.hass.__dict__.setdefault("storage_removed", []).append(self.key)


_module("homeassistant.helpers.storage", Store=Store)
