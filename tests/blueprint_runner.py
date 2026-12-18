"""Run the rack blueprints' actions the way Home Assistant would, in a test.

The blueprints are the transport between the integration and the boards, and
the bugs they can have are about order and timing: two calls where one should
do, a newer request overwritten by an older one, a board that came back and
never got its picture. Asserting on their YAML text cannot show any of that,
so this module executes them.

It is a small interpreter for the part of Home Assistant's script language the
blueprints use - variables, conditions, choose, if, repeat, delay,
wait_template, action calls with continue_on_error - over a fake world:

* entity states and attributes that a test sets and changes,
* a virtual clock that only moves when the test advances it,
* the ESPHome boards, by node name, each available or not. Calling an action
  on a board that is not available fails the way Home Assistant does, with an
  error that ``continue_on_error`` swallows; nothing reaches the board.

Every run of an automation is an asyncio task, so a test can start a second
trigger while the first is waiting in a delay and see what both send. The
automation's ``mode`` is honoured for ``restart``, ``parallel``, ``queued`` and
``single``.

Templates go through jinja2 with the handful of Home Assistant functions,
filters and tests the blueprints use, and results are turned into native
types the way Home Assistant's ``parse_result`` does.
"""

from __future__ import annotations

import ast
import asyncio
import pathlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import jinja2
import yaml


class Input(str):
    """A ``!input name`` reference, resolved when the blueprint is used."""


class _BlueprintLoader(yaml.SafeLoader):
    pass


_BlueprintLoader.add_constructor(
    "!input", lambda loader, node: Input(loader.construct_scalar(node))
)


def load_blueprint(path: pathlib.Path) -> dict[str, Any]:
    return yaml.load(path.read_text(), Loader=_BlueprintLoader)


def _resolve_inputs(value: Any, inputs: dict[str, Any]) -> Any:
    if isinstance(value, Input):
        return inputs[str(value)]
    if isinstance(value, dict):
        return {k: _resolve_inputs(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_inputs(v, inputs) for v in value]
    return value


class ServiceError(Exception):
    """What Home Assistant raises for a call to a board it cannot reach."""


class _Stop(Exception):
    """A failed condition or a `stop`: the run ends quietly."""


@dataclass
class Call:
    """One action call a run made, and whether it reached its target."""

    action: str
    data: dict[str, Any]
    at: float
    delivered: bool


@dataclass
class Board:
    """An ESPHome node as Home Assistant sees it."""

    name: str
    light: str
    available: bool = True
    # A board Home Assistant shows as available can still refuse actions for
    # a moment while its API connection settles: calls before this time fail.
    accepts_from: float = 0.0


@dataclass
class World:
    """Home Assistant's state machine, a clock, and the boards."""

    states: dict[str, tuple[str, dict[str, Any]]] = field(default_factory=dict)
    boards: dict[str, Board] = field(default_factory=dict)
    calls: list[Call] = field(default_factory=list)
    now: float = 0.0
    epoch: datetime = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
    # Called for every delivered call, so a test can model a board (or the
    # integration) reacting to it.
    on_call: Callable[[Call], None] | None = None
    # Seconds of the virtual clock each action takes to come back, as a call
    # to a board over its API does. Other runs carry on meanwhile, so with
    # parallel mode their calls interleave as they would in Home Assistant.
    # A number for every call, or a function of the call for one that is slow.
    call_latency: float | Callable[[Call], float] = 0.0
    # Events the automations fire (event type, data), and a hook for each.
    fired: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    on_event: Callable[[str, dict[str, Any]], None] | None = None
    _changed: asyncio.Condition | None = None

    # --- states ------------------------------------------------------------
    def set(self, entity_id: str, state: str, **attributes: Any) -> None:
        self.states[entity_id] = (state, attributes)

    def set_attr(self, entity_id: str, **attributes: Any) -> None:
        state, attrs = self.states[entity_id]
        self.states[entity_id] = (state, {**attrs, **attributes})

    def state(self, entity_id: str) -> str:
        return self.states.get(entity_id, ("unknown", {}))[0]

    def attr(self, entity_id: str, name: str) -> Any:
        return self.states.get(entity_id, ("unknown", {}))[1].get(name)

    # --- boards ------------------------------------------------------------
    def add_board(self, name: str, light: str) -> Board:
        board = Board(name, light)
        self.boards[name] = board
        self.set(light, "off")
        return board

    def board_available(self, name: str, available: bool) -> None:
        board = self.boards[name]
        board.available = available
        self.set(board.light, "off" if available else "unavailable")

    # --- the clock ---------------------------------------------------------
    @property
    def changed(self) -> asyncio.Condition:
        if self._changed is None:
            self._changed = asyncio.Condition()
        return self._changed

    async def notify(self) -> None:
        async with self.changed:
            self.changed.notify_all()
        # Let every woken run get as far as it can.
        for _ in range(20):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        """Move the clock forward, a step at a time, waking what is due."""
        end = self.now + seconds
        while self.now < end:
            self.now = min(end, self.now + 0.25)
            await self.notify()

    async def sleep(self, seconds: float) -> None:
        until = self.now + seconds
        async with self.changed:
            await self.changed.wait_for(lambda: self.now >= until)

    def utcnow(self) -> datetime:
        return self.epoch + timedelta(seconds=self.now)

    # --- calls -------------------------------------------------------------
    def call(self, action: str, data: dict[str, Any]) -> None:
        domain, _, service = action.partition(".")
        delivered = True
        if domain == "esphome":
            board = next(
                (b for name, b in self.boards.items() if service.startswith(name + "_")), None
            )
            if board is None:
                raise ServiceError(f"Action {action} not found")
            delivered = board.available and self.now >= board.accepts_from
        record = Call(action, data, self.now, delivered)
        self.calls.append(record)
        if not delivered:
            raise ServiceError(f"{action}: the device is not connected")
        if self.on_call is not None:
            self.on_call(record)

    def fire(self, event_type: str, data: dict[str, Any]) -> None:
        self.fired.append((event_type, data))
        if self.on_event is not None:
            self.on_event(event_type, data)

    def sent(self, *, delivered_only: bool = True) -> list[tuple[str, dict[str, Any]]]:
        return [(c.action, c.data) for c in self.calls if c.delivered or not delivered_only]

    def actions(self) -> list[str]:
        return [c.action for c in self.calls if c.delivered]


# =============================================================================
# Templates
# =============================================================================


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value)) if isinstance(value, str) and "." in value else int(value)
    except (TypeError, ValueError):
        return default


def _float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_timestamp(value: Any, default: Any = None) -> Any:
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return default


def make_env(world: World) -> jinja2.Environment:
    env = jinja2.Environment(undefined=jinja2.Undefined)
    env.filters["int"] = _int
    env.filters["float"] = _float
    env.filters["bool"] = lambda v, default=None: (
        v
        if isinstance(v, bool)
        else str(v).lower() in ("true", "on", "yes", "1")
        if str(v).lower() in ("true", "on", "yes", "1", "false", "off", "no", "0")
        else default
    )
    env.filters["as_timestamp"] = _as_timestamp
    env.filters["regex_replace"] = lambda v, find="", replace="": re.sub(find, replace, str(v))
    env.tests["match"] = lambda value, pattern: (
        isinstance(value, str) and re.match(pattern, value) is not None
    )
    env.tests["search"] = lambda value, pattern: (
        isinstance(value, str) and re.search(pattern, value) is not None
    )
    env.tests["list"] = lambda value: isinstance(value, list)
    env.tests["is_state"] = lambda entity_id, state: world.state(entity_id) == state
    env.tests["true"] = lambda value: value is True
    env.globals.update(
        states=world.state,
        state_attr=world.attr,
        is_state=lambda e, s: world.state(e) == s,
        now=world.utcnow,
        utcnow=world.utcnow,
        as_timestamp=_as_timestamp,
        int=_int,
        float=_float,
    )
    return env


def _native(text: str) -> Any:
    """Home Assistant's parse_result: a literal becomes its value."""
    stripped = text.strip()
    if stripped == "":
        return ""
    if stripped in ("True", "False", "None"):
        return ast.literal_eval(stripped)
    try:
        value = ast.literal_eval(stripped)
    except (ValueError, SyntaxError, MemoryError, TypeError):
        return text
    # "0123" and the like stay strings, as in Home Assistant.
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and stripped != str(value)
        and not re.fullmatch(r"-?\d+\.\d+", stripped)
    ):
        return text
    if isinstance(value, str):
        return text
    return value


# =============================================================================
# The interpreter
# =============================================================================


class Run:
    """One run of an automation or script."""

    def __init__(self, runner: Runner, variables: dict[str, Any]):
        self.runner = runner
        self.world = runner.world
        self.vars = dict(variables)

    # --- templates ---------------------------------------------------------
    def render(self, value: Any) -> Any:
        if isinstance(value, str):
            if "{{" not in value and "{%" not in value:
                return value
            text = self.runner.env.from_string(value).render(**self.vars)
            return _native(text)
        if isinstance(value, dict):
            return {k: self.render(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.render(v) for v in value]
        return value

    def test(self, template: str) -> bool:
        result = self.render(template)
        if isinstance(result, str):
            return result.strip().lower() in ("true", "on", "yes", "1")
        return bool(result)

    # --- conditions --------------------------------------------------------
    def condition(self, cond: Any) -> bool:
        if isinstance(cond, list):
            return all(self.condition(c) for c in cond)
        if isinstance(cond, str):
            return self.test(cond)
        kind = cond.get("condition")
        if kind == "template":
            return self.test(cond["value_template"])
        if kind == "trigger":
            ids = cond["id"] if isinstance(cond["id"], list) else [cond["id"]]
            return self.vars["trigger"].get("id") in ids
        if kind == "and":
            return all(self.condition(c) for c in cond["conditions"])
        if kind == "or":
            return any(self.condition(c) for c in cond["conditions"])
        if kind == "not":
            return not any(self.condition(c) for c in cond["conditions"])
        if kind == "state":
            entities = (
                cond["entity_id"] if isinstance(cond["entity_id"], list) else [cond["entity_id"]]
            )
            wanted = cond["state"] if isinstance(cond["state"], list) else [cond["state"]]
            entities = [self.render(e) for e in entities]
            return all(self.world.state(e) in wanted for e in entities)
        raise NotImplementedError(f"condition {cond!r}")

    # --- actions -----------------------------------------------------------
    async def sequence(self, steps: list[dict[str, Any]]) -> None:
        for step in steps or []:
            await self.step(step)

    async def step(self, step: dict[str, Any]) -> None:
        if "variables" in step:
            for key, value in step["variables"].items():
                self.vars[key] = self.render(value)
        elif "choose" in step:
            for option in step["choose"]:
                if self.condition(option.get("conditions", [])):
                    await self.sequence(option["sequence"])
                    return
            await self.sequence(step.get("default", []))
        elif "if" in step:
            if self.condition(step["if"]):
                await self.sequence(step["then"])
            else:
                await self.sequence(step.get("else", []))
        elif "repeat" in step:
            await self.repeat(step["repeat"])
        elif "condition" in step:
            if not self.condition(step):
                raise _Stop
        elif "delay" in step:
            await self.world.sleep(_seconds(self.render(step["delay"])))
        elif "wait_template" in step:
            await self.wait(step)
        elif "stop" in step:
            raise _Stop
        elif "event" in step:
            self.world.fire(self.render(step["event"]), self.render(step.get("event_data", {})))
        elif "action" in step or "service" in step:
            record = self.call(step)
            latency = self.world.call_latency
            seconds = latency(record) if callable(latency) else latency
            if seconds:
                await self.world.sleep(seconds)
        else:
            raise NotImplementedError(f"step {step!r}")

    def call(self, step: dict[str, Any]) -> Call:
        action = self.render(step.get("action") or step.get("service"))
        data = self.render(step.get("data", {})) or {}
        if isinstance(data, str):
            raise TypeError(f"{action}: data rendered to text, not a mapping: {data!r}")
        try:
            self.world.call(action, data)
        except ServiceError:
            if not step.get("continue_on_error"):
                raise
            return Call(action, data, self.world.now, False)
        return self.world.calls[-1]

    async def repeat(self, spec: dict[str, Any]) -> None:
        if "for_each" in spec:
            items = self.render(spec["for_each"])
            for index, item in enumerate(items, start=1):
                self.vars["repeat"] = {"item": item, "index": index, "first": index == 1}
                await self.sequence(spec["sequence"])
            return
        index = 0
        while True:
            index += 1
            self.vars["repeat"] = {"index": index, "first": index == 1}
            if "while" in spec and not self.condition(spec["while"]):
                return
            await self.sequence(spec["sequence"])
            if "until" in spec and self.condition(spec["until"]):
                return
            if index > 1000:
                raise RuntimeError("repeat did not end")

    async def wait(self, step: dict[str, Any]) -> None:
        timeout = step.get("timeout")
        until = None if timeout is None else self.world.now + _seconds(self.render(timeout))
        template = step["wait_template"]

        def done() -> bool:
            return self.test(template) or (until is not None and self.world.now >= until)

        async with self.world.changed:
            await self.world.changed.wait_for(done)
        completed = self.test(template)
        self.vars["wait"] = {"completed": completed}
        if not completed and step.get("continue_on_timeout", True) is False:
            raise _Stop


def _seconds(value: Any) -> float:
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, dict):
        return (
            value.get("hours", 0) * 3600
            + value.get("minutes", 0) * 60
            + value.get("seconds", 0)
            + value.get("milliseconds", 0) / 1000
        )
    h, m, s = (str(value).split(":") + ["0", "0"])[:3]
    return int(h) * 3600 + int(m) * 60 + float(s)


class Runner:
    """A blueprint, given its inputs, ready to be triggered or called."""

    def __init__(self, world: World, blueprint: dict[str, Any], inputs: dict[str, Any]):
        self.world = world
        self.env = make_env(world)
        self.config = _resolve_inputs(
            {k: v for k, v in blueprint.items() if k != "blueprint"}, inputs
        )
        self.inputs = inputs
        self.mode = self.config.get("mode", "single")
        self.tasks: list[asyncio.Task[None]] = []
        self.errors: list[BaseException] = []

    def _base_vars(self, extra: dict[str, Any]) -> dict[str, Any]:
        run = Run(self, extra)
        for key, value in (self.config.get("variables") or {}).items():
            run.vars[key] = run.render(value)
        return run.vars

    async def _execute(self, run: Run, steps: list[dict[str, Any]]) -> None:
        try:
            await run.sequence(steps)
        except _Stop:
            pass
        except asyncio.CancelledError:
            raise
        except BaseException as err:  # noqa: BLE001 - reported to the test
            self.errors.append(err)

    def running(self) -> list[asyncio.Task[None]]:
        self.tasks = [t for t in self.tasks if not t.done()]
        return self.tasks

    async def _start(
        self,
        variables: dict[str, Any],
        steps: list[dict[str, Any]],
        conditions: list[Any] | None = None,
    ) -> None:
        if self.mode == "restart":
            for task in self.running():
                task.cancel()
        elif self.mode == "single" and self.running():
            return
        run = Run(self, {})
        run.vars = self._base_vars(variables)
        if conditions and not run.condition(conditions):
            return
        if self.mode == "queued" and self.running():
            previous = list(self.running())

            async def after() -> None:
                await asyncio.gather(*previous, return_exceptions=True)
                await self._execute(run, steps)

            task = asyncio.ensure_future(after())
        else:
            task = asyncio.ensure_future(self._execute(run, steps))
        self.tasks.append(task)
        for _ in range(20):
            await asyncio.sleep(0)

    # --- automations -------------------------------------------------------
    async def trigger(self, trigger: dict[str, Any]) -> None:
        """Fire the automation with a trigger, as Home Assistant hands it over."""
        trig = {"platform": trigger.get("platform", "state"), **trigger}
        await self._start({"trigger": trig}, self.config["actions"], self.config.get("conditions"))

    async def event(self, event_type: str, data: dict[str, Any]) -> None:
        trig = next(
            t
            for t in self.config["triggers"]
            if t.get("trigger") == "event" and t.get("event_type") == event_type
        )
        await self.trigger(
            {
                "platform": "event",
                "id": trig.get("id"),
                "event": {"event_type": event_type, "data": data},
            }
        )

    async def state_change(self, entity_id: str, from_state: str, to_state: str) -> None:
        """A state change, firing every state trigger that matches it."""
        for trig in self.config["triggers"]:
            if trig.get("trigger") != "state":
                continue
            entities = (
                trig["entity_id"] if isinstance(trig["entity_id"], list) else [trig["entity_id"]]
            )
            if entity_id not in entities or "attribute" in trig:
                continue
            if "from" in trig and trig["from"] is not None and trig["from"] != from_state:
                continue
            if "to" in trig and trig["to"] is not None and trig["to"] != to_state:
                continue
            await self.trigger(
                {
                    "platform": "state",
                    "id": trig.get("id"),
                    "entity_id": entity_id,
                    "from_state": {"state": from_state},
                    "to_state": {"state": to_state},
                }
            )

    async def attribute_change(self, entity_id: str, **attributes: Any) -> None:
        """Attributes changing without the state, firing their attribute triggers.

        As Home Assistant does: a state trigger with ``attribute`` fires when
        that attribute's value changes, and one without it does not.
        """
        state, before = self.world.states[entity_id]
        self.world.set_attr(entity_id, **attributes)
        for trig in self.config["triggers"]:
            if trig.get("trigger") != "state" or trig.get("attribute") not in attributes:
                continue
            entities = (
                trig["entity_id"] if isinstance(trig["entity_id"], list) else [trig["entity_id"]]
            )
            name = trig["attribute"]
            if entity_id not in entities or before.get(name) == attributes[name]:
                continue
            await self.trigger(
                {
                    "platform": "state",
                    "id": trig.get("id"),
                    "entity_id": entity_id,
                    "from_state": {"state": state},
                    "to_state": {"state": state},
                }
            )

    async def homeassistant_start(self) -> None:
        trig = next(t for t in self.config["triggers"] if t.get("trigger") == "homeassistant")
        await self.trigger({"platform": "homeassistant", "id": trig.get("id"), "event": "start"})

    # --- scripts -----------------------------------------------------------
    async def run_script(self, **fields: Any) -> None:
        await self._start(dict(fields), self.config["sequence"])

    async def settle(self) -> None:
        """Run everything that is not waiting on the clock."""
        for _ in range(50):
            await asyncio.sleep(0)
        if self.errors:
            raise self.errors[0]
