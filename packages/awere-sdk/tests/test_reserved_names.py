"""A declaration named `config` or `state` is refused at class creation: the SDK sets
`self.config` and `self.state`, so the declaration would be shadowed silently."""

from __future__ import annotations

import types
from collections.abc import Callable
from typing import Any

import pytest

import awere_sdk as sdk
from awere_sdk._declarations import declared_of


@sdk.schema(id="reserved.value", version="1.0")
class Value(sdk.Struct):
    n: int = 0


_DECLARATIONS: dict[str, Callable[[], Any]] = {
    "In": lambda: sdk.In(Value),
    "Out": lambda: sdk.Out(Value),
    "Request": lambda: sdk.Request(Value, Value),
    "Serve": lambda: sdk.Serve(Value, Value),
    "Timer": lambda: sdk.Timer(),
    "Credential": lambda: sdk.Credential(use="http_header", scope="api.example.com"),
    "Data": lambda: sdk.Data(mount="data/x"),
}


@pytest.mark.parametrize("reserved", ["config", "state"])
@pytest.mark.parametrize("kind", sorted(_DECLARATIONS))
def test_a_declaration_named_config_or_state_is_refused(
    kind: str, reserved: str
) -> None:
    body: dict[str, Any] = {reserved: _DECLARATIONS[kind]()}
    with pytest.raises(sdk.DeclarationError) as raised:
        types.new_class(
            "Reserved", (sdk.Component[Value, None],), {}, lambda ns: ns.update(body)
        )
    assert f"Reserved.{reserved} is a declaration named '{reserved}'" in str(
        raised.value
    )
    assert f"self.{reserved}" in str(raised.value)
    assert "another attribute name" in raised.value.fix


@pytest.mark.parametrize("reserved", ["config", "state"])
def test_the_refusal_also_covers_a_declaration_of_a_mixin(reserved: str) -> None:
    mixin = type("Mixin", (), {reserved: sdk.Out(Value)})
    with pytest.raises(sdk.DeclarationError, match=f"declaration named '{reserved}'"):
        types.new_class("Reserved", (mixin, sdk.Component[Value, None]))


@pytest.mark.parametrize("reserved", ["config", "state"])
def test_a_wire_name_of_config_or_state_is_allowed(reserved: str) -> None:
    """Only the attribute is reserved; `name=` gives the declaration the wire name."""

    class Fine(sdk.Component[Value, None]):
        out = sdk.Out(Value, name=reserved)

        def initialize(self, ctx: sdk.Context, config: Value) -> None:
            return None

    assert set(declared_of(Fine).ports) == {reserved}


def _refusal(body: dict[str, object]) -> str:
    """The message of the first refusal for a component class with `body`."""
    with pytest.raises(sdk.AuthorError) as caught:
        types.new_class(
            "Refused", (sdk.Component[Value, None],), {}, lambda ns: ns.update(body)
        )
    return str(caught.value)


def _both_ports(name: str) -> dict[str, object]:
    return {"a": sdk.In(Value, name=name), "b": sdk.Out(Value, name=name)}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # The configuration schema comes first.
        ({"ports": ["x"], "config_schema": 1, "state": sdk.Timer()}, "is not a schema"),
        ({"config_schema": 1, "state": sdk.Timer()}, "is not a schema"),
        # Then the declarations in order of definition, each with its own checks.
        ({"state": sdk.Timer(), "a": sdk.Out(Value, name="1")}, "named 'state'"),
        ({"a": sdk.Out(Value, name="1"), "state": sdk.Timer()}, "the port name '1'"),
        ({**_both_ports("x"), "t": sdk.Timer(name="~t")}, "two ports are named 'x'"),
        ({"t": sdk.Timer(name="~t"), **_both_ports("x")}, "a timer's name"),
        # The handlers last.
        ({"a": sdk.In(Value), "t": sdk.Timer()}, "no handler for port 'a', timer 't'"),
    ],
)
def test_the_refusals_of_a_class_come_in_a_fixed_order(
    body: dict[str, object], expected: str
) -> None:
    assert expected in _refusal(body)


def test_override_hides_base_declarations():
    class Base(sdk.Component[Value, None]):
        inp = sdk.In(Value)
        wake = sdk.Timer()

        @inp.handler
        @wake.handler
        def receive(self, ctx, event):
            pass

    class Child(Base):
        inp = None
        wake = None

    declared = declared_of(Child)
    assert not declared.ports and not declared.handlers and not declared.timers


@pytest.mark.parametrize(
    "name", ["on", "on_timer", "PortValue", "Item", "Fired", "nothing"]
)
def test_unknown_module_attribute(name):
    with pytest.raises(AttributeError) as error:
        getattr(sdk, name)
    assert type(error.value) is AttributeError
