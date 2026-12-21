"""The JSON form of ports and configurations: `json=True`, a
`sdk.JsonValue` configuration, `to_json()` and `from_json()`."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal

import pytest

import awere_sdk as sdk
from awere_sdk.testing import Driver

type Side = Literal["black", "white"]


@sdk.schema(id="j.move", version="1.0")
class Move(sdk.Struct):
    source: str
    target: str
    side: Side = "white"
    note: str | None = None


@sdk.schema(id="j.event", version="1.0")
class Event(sdk.Union, by="kind"):
    turn: int


class Started(Event, variant="started"):
    first: Side = "white"


class Stopped(Event, variant="stopped"):
    reason: str


@sdk.schema(id="j.picture", version="1.0")
class Picture(sdk.Struct):
    image: Annotated[sdk.Object, sdk.MediaTypes("image/png")]


MOVES = sdk.alias("j.moves", "1.0", list[Move])
LEVELS = sdk.alias("j.levels", "1.0", dict[str, int])


@sdk.schema(id="j.config", version="1.0")
class Config(sdk.Struct):
    limit: int = 3


# to_json and from_json ------------------------------------------------------------------


def test_a_struct_to_json_is_what_encode_gives_as_json() -> None:
    move = Move(source="e2", target="e4")
    assert (
        move.to_json()
        == json.loads(move.encode())
        == {
            "source": "e2",
            "target": "e4",
        }
    )
    full = Move(source="e2", target="e4", side="black", note="x")
    assert full.to_json() == json.loads(full.encode())
    assert full.to_json() == {
        "note": "x",
        "side": "black",
        "source": "e2",
        "target": "e4",
    }


def test_a_struct_from_json_applies_the_defaults_and_validates() -> None:
    value = {"source": "e2", "target": "e4"}
    assert Move.from_json(value) == Move.decode(b'{"source":"e2","target":"e4"}')
    assert Move.from_json(value).side == "white"
    with pytest.raises(sdk.SchemaError) as error:
        Move.from_json({"source": "e2"})
    assert "target" in str(error.value)
    with pytest.raises(sdk.SchemaError) as error:
        Move.from_json({"source": "e2", "target": "e4", "extra": 1})
    assert error.value.pointer in ("", "/extra")
    with pytest.raises(sdk.SchemaError):
        Move.from_json({"source": "e2", "target": float("nan")})  # not portable
    with pytest.raises(sdk.SchemaError):
        Move.from_json({"source": "e2", "target": object()})  # type: ignore[dict-item]


def test_the_results_are_fresh_containers() -> None:
    value = {"source": "e2", "target": "e4"}
    move = Move.from_json(value)
    value["source"] = "changed"
    assert move.source == "e2"
    result = move.to_json()
    assert isinstance(result, dict)
    result["source"] = "changed"  # type: ignore[index]
    assert move.to_json() == {"source": "e2", "target": "e4"}


def test_a_union_round_trips_through_its_variant() -> None:
    stopped = Stopped(turn=4, reason="draw")
    value = stopped.to_json()
    assert value == {"kind": "stopped", "reason": "draw", "turn": 4}
    assert value == json.loads(stopped.encode())
    assert Event.from_json(value) == stopped
    assert Stopped.from_json(value) == stopped
    assert Event.from_json({"kind": "started", "turn": 1}) == Started(turn=1)
    with pytest.raises(sdk.SchemaError):
        Started.from_json(value)  # a stopped event is not a started one
    with pytest.raises(sdk.SchemaError):
        Event.from_json({"kind": "unknown", "turn": 1})


def test_a_schema_converts_the_values_of_an_alias_root() -> None:
    moves = [Move(source="a1", target="a2"), Move(source="b1", target="b2", note="n")]
    value = MOVES.to_json(moves)
    assert value == [
        {"source": "a1", "target": "a2"},
        {"note": "n", "source": "b1", "target": "b2"},
    ]
    assert MOVES.from_json(value) == moves
    assert LEVELS.from_json({"a": 1}) == {"a": 1}
    assert LEVELS.to_json({"a": 1}) == {"a": 1}
    with pytest.raises(sdk.SchemaError) as error:
        LEVELS.from_json({"a": "one"})
    assert error.value.pointer == "/a"
    with pytest.raises(sdk.SchemaError):
        MOVES.to_json([{"source": "a1"}])  # type: ignore[list-item]


def test_a_schema_with_an_object_position_has_no_json_form() -> None:
    picture = Picture(image=sdk.Object(b"png", "image/png"))
    with pytest.raises(sdk.SchemaError, match="no JSON form"):
        picture.to_json()
    with pytest.raises(sdk.SchemaError, match="no JSON form"):
        Picture.from_json({"image": {}})
    blobs = sdk.alias(
        "j.blobs", "1.0", list[Annotated[sdk.Object, sdk.MediaTypes("a/b")]]
    )
    with pytest.raises(sdk.SchemaError, match="no JSON form"):
        blobs.to_json([])
    with pytest.raises(sdk.SchemaError, match="no JSON form"):
        blobs.from_json([])


# Ports ----------------------------------------------------------------------------------


@dataclass
class Seen:
    inputs: list[Any]


class Referee(sdk.Component[sdk.JsonValue, Seen]):
    """JSON ports and a JSON configuration."""

    config_schema = Config
    moves = sdk.In(Move, json=True)
    verdicts = sdk.Out(Move, json=True)
    typed = sdk.In(Move)
    echo = sdk.Out(Move)
    ask = sdk.Request(Move, Move, json=True)
    serve = sdk.Serve(Move, Move, json=True)
    go = sdk.Timer()
    config_seen: Any = None

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> Seen:
        Referee.config_seen = config
        ctx.set_timer(self.go, after=1)
        return Seen([])

    @moves.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[sdk.JsonValue]) -> None:
        self.state.inputs.append(input.value)
        ctx.emit(self.verdicts, input.value)

    @typed.handler
    def on_typed(self, ctx: sdk.Context, input: sdk.Input[Move]) -> None:
        self.state.inputs.append(input.value)
        ctx.emit(self.echo, input.value)

    @go.handler
    def on_go(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.wake_on_replies(ctx.request(self.ask, {"source": "a1", "target": "a2"}))

    @ask.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[sdk.JsonValue]) -> None:
        self.state.inputs.append(reply.value)

    @serve.handler
    def on_serve(
        self, ctx: sdk.Context, request: sdk.Requested[sdk.JsonValue, sdk.JsonValue]
    ) -> None:
        ctx.reply(request, request.value)


def test_a_json_port_takes_and_gives_json_values_as_committed() -> None:
    with Driver(Referee, config={"limit": 5}) as driver:
        # Defaults are not applied on the way in (side is absent, not "white").
        driver.inject(Referee.moves, {"source": "e2", "target": "e4"})
        driver.run_until(0)
        assert driver.state.inputs == [{"source": "e2", "target": "e4"}]
        assert driver.outputs(Referee.verdicts)[0].value == {
            "source": "e2",
            "target": "e4",
        }
        # The class-typed port beside it still gives instances.
        driver.inject(Referee.typed, Move(source="a1", target="a2"))
        driver.run_until(0)
        assert driver.state.inputs[-1] == Move(source="a1", target="a2")
        assert driver.outputs(Referee.echo)[0].value == Move(source="a1", target="a2")


def test_a_json_port_validates_what_goes_in_and_what_comes_out() -> None:
    with Driver(Referee, config={}) as driver:
        with pytest.raises(sdk.SchemaError) as error:
            driver.inject(Referee.moves, {"source": "e2"})
        assert "target" in str(error.value)
        with pytest.raises(sdk.SchemaError):
            driver.inject(Referee.moves, Move(source="a1", target="a2"))  # type: ignore[arg-type]


def test_an_emit_to_a_json_port_is_validated_at_the_call() -> None:
    class Bad(sdk.Component[Config, None]):
        out = sdk.Out(Move, json=True)
        go = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.go, after=0)

        @go.handler
        def on_go(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            ctx.emit(self.out, {"source": "a1"})

    with Driver(Bad, config=Config()) as driver:
        with pytest.raises(sdk.SchemaError) as error:
            driver.run()
        assert "target" in str(error.value) and "port" in str(error.value)


def test_requests_and_serves_apply_json_to_both_directions() -> None:
    with Driver(Referee, config={}) as driver:
        driver.run_until(1)
        [sent] = driver.requests(Referee.ask)
        assert sent.value == {"source": "a1", "target": "a2"}
        with pytest.raises(sdk.SchemaError):
            driver.reply(sent, {"source": "b1"})
        driver.reply(sent, {"source": "b1", "target": "b2"})
        driver.run()
        assert driver.state.inputs[-1] == {"source": "b1", "target": "b2"}
        request = driver.request(Referee.serve, {"source": "c1", "target": "c2"})
        driver.run()
        [reply] = driver.replies(request)
        assert reply.value == {"source": "c1", "target": "c2"}


def test_a_json_port_declares_the_same_schema_in_the_manifest() -> None:
    from awere_sdk._manifest import manifest_document

    ports = {p["name"]: p for p in manifest_document(Referee, "m:Referee")["ports"]}
    assert ports["moves"]["schema"] == {"id": "j.move", "version": "1.0"}
    assert ports["verdicts"]["schema"] == {"id": "j.move", "version": "1.0"}
    assert ports["typed"]["schema"] == ports["moves"]["schema"]


def test_json_true_with_an_object_position_is_refused_at_class_creation() -> None:
    with pytest.raises(sdk.DeclarationError, match="takes the schema class"):

        class Pictures(sdk.Component[Config, None]):  # noqa: F841
            image = sdk.In(Picture, json=True)

    with pytest.raises(sdk.DeclarationError, match="takes the schema class"):

        class Painter(sdk.Component[Config, None]):  # noqa: F841
            image = sdk.Request(Move, Picture, json=True)

    # Without json=True the same schema is a port like any other.
    class Gallery(sdk.Component[Config, None]):
        image = sdk.Out(Picture)

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            return None

    assert Gallery.image.schema._json is False


def test_json_must_be_a_bool() -> None:
    with pytest.raises(sdk.AuthorError, match="json is True or False"):
        sdk.In(Move, json="yes")  # type: ignore[call-overload]


# Configurations -------------------------------------------------------------------------


def test_a_json_configuration_is_the_validated_json_value() -> None:
    Referee.config_seen = None
    with Driver(Referee, config={"limit": 5}):
        pass
    assert Referee.config_seen == {"limit": 5}
    Referee.config_seen = None
    with Driver(Referee, config={}):
        pass
    assert Referee.config_seen == {}  # no default applied: the value as committed
    with pytest.raises(sdk.SchemaError):
        Driver(Referee, config={"limit": "many"})


class Rebound(sdk.Component[sdk.JsonValue, int]):
    config_schema = Config
    restored_with: list[Any] = []

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> int:
        return 0

    def restore(
        self,
        ctx: sdk.Context,
        config: sdk.JsonValue,
        state: int,
        *,
        previous: sdk.JsonValue,
    ) -> int:
        Rebound.restored_with = [config, previous]
        return state


def test_a_json_configuration_survives_a_restore_and_a_rebind() -> None:
    with Driver(Rebound, config={"limit": 5}) as driver:
        snapshot = driver.capture()
        driver.restored(snapshot)
        assert Rebound.restored_with == [{"limit": 5}, {"limit": 5}]
        driver.restored(snapshot, config={"limit": 9})
        assert Rebound.restored_with == [{"limit": 9}, {"limit": 5}]
        with pytest.raises(sdk.SchemaError):
            driver.restored(snapshot, config={"limit": "x"})


def test_the_configuration_forms_of_a_class_are_checked_at_creation() -> None:
    # The schema class: instances.
    class Plain(sdk.Component[Config, None]):
        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            assert isinstance(config, Config)

    with Driver(Plain, config=Config()):
        pass

    # The schema's type, set through config_schema: instances.
    class Listing(sdk.Component[list[Move], None]):
        config_schema = MOVES

        def initialize(self, ctx: sdk.Context, config: list[Move]) -> None:
            assert config == [Move(source="a", target="b")]

    with Driver(Listing, config=[Move(source="a", target="b")]):
        pass

    with pytest.raises(sdk.DeclarationError, match="without a config_schema"):

        class NoSchema(sdk.Component[sdk.JsonValue, None]):  # noqa: F841
            pass

    with pytest.raises(sdk.DeclarationError, match="neither the schema's type"):

        class Mismatch(sdk.Component[Config, None]):  # noqa: F841
            config_schema = MOVES

    with pytest.raises(sdk.DeclarationError, match="neither the schema's type"):

        class Untyped(sdk.Component[dict[str, int], None]):  # noqa: F841
            config_schema = MOVES

    with pytest.raises(sdk.DeclarationError, match="object position"):

        class Gallery(sdk.Component[sdk.JsonValue, None]):  # noqa: F841
            config_schema = Picture


def test_a_json_configuration_is_in_the_manifest_as_its_schema() -> None:
    from awere_sdk._manifest import manifest_document

    assert manifest_document(Referee, "m:Referee")["config_schema"] == {
        "id": "j.config",
        "version": "1.0",
    }


def test_a_scenario_takes_the_port_forms_and_the_json_configuration() -> None:
    from awere_sdk._component import config_handle

    scenario = sdk.Scenario(
        Referee,
        config={"limit": 2},
        end=2,
        injections=[
            sdk.inject(Referee.moves, {"source": "e2", "target": "e4"}, at=0),
            sdk.inject(Referee.typed, Move(source="a1", target="a2"), at=1),
        ],
        requests=[
            sdk.send_request(Referee.serve, {"source": "c1", "target": "c2"}, at=1)
        ],
    )
    handle = config_handle(Referee)
    assert handle is not None
    document, _ = scenario.document(handle)
    assert document["config"] == {"limit": 2}
    assert [item["value"] for item in document["injections"]] == [  # type: ignore[union-attr, index]
        {"source": "e2", "target": "e4"},
        {"source": "a1", "target": "a2"},
    ]
    bad = sdk.Scenario(
        Referee,
        config={},
        end=1,
        injections=[sdk.inject(Referee.moves, {"source": "e2"}, at=0)],
    )
    with pytest.raises(sdk.SchemaError):
        bad.document(handle)


def test_a_scenarios_json_configuration_is_plain_json() -> None:
    """The configuration of a `Component[sdk.JsonValue, ...]` is the JSON
    value, in a scenario too; an instance of the schema class is refused."""
    from awere_sdk._component import config_handle

    handle = config_handle(Referee)
    assert handle is not None
    document, _ = sdk.Scenario(Referee, config={"limit": 2}, end=1).document(handle)
    assert document["config"] == {"limit": 2}
    with pytest.raises(sdk.SchemaError, match="not a JSON value"):
        sdk.Scenario(Referee, config=Config(limit=2), end=1).document(handle)  # type: ignore[arg-type]
    document, _ = sdk.Scenario(
        Referee, config=Config(limit=2).to_json(), end=1
    ).document(handle)
    assert document["config"] == {"limit": 2}


def test_a_scenario_names_its_dynamic_group_only_when_it_differs() -> None:
    """The check declares the group `member` of `max_instances` 3 for a component with a
    dynamic-instance request port; a scenario writes `dynamic_instances` only for another."""
    from awere_sdk._component import config_handle

    handle = config_handle(Referee)
    assert handle is not None

    def written(**group: object) -> object:
        scenario = sdk.Scenario(Referee, config={}, end=1, **group)  # type: ignore[arg-type]
        return scenario.document(handle)[0].get("dynamic_instances")

    assert written() is None
    assert written(dynamic_group="agents") == {
        "group": "agents",
        "max_instances": 3,
    }
    assert written(max_instances=1) == {"group": "member", "max_instances": 1}
    assert written(dynamic_group="agents", max_instances=5) == {
        "group": "agents",
        "max_instances": 5,
    }
