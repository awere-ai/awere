"""The in-process test driver."""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import pytest

import awere_sdk as sdk
from awere_sdk.testing import Driver, Sent


@sdk.schema(id="driver.config", version="1.0")
class Config(sdk.Struct):
    step: int = 1


@sdk.schema(id="driver.number", version="1.0")
class Number(sdk.Struct):
    n: int


@dataclass
class CounterState:
    total: int = 0
    seen: list[int] = field(default_factory=list)


class Counter(sdk.Component[Config, CounterState]):
    deterministic = True
    lookahead = "1/10"
    numbers = sdk.In(Number)
    totals = sdk.Out(Number)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> CounterState:
        ctx.set_timer(self.tick, after=1, key="first")
        return CounterState()

    @numbers.handler
    def on_number(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        self.state.seen.append(input.value.n)
        ctx.emit(self.totals, Number(n=self.state.total), after="1/10")

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.evidence({"tick": event.key, "at": str(event.time)})
        if event.key == "first":
            ctx.set_timer(self.tick, after=1, key="second")
        else:
            ctx.end("done", "two ticks", after="1/2")


@sdk.schema(id="driver.question", version="1.0")
class Question(sdk.Struct):
    q: int


@sdk.schema(id="driver.answer", version="1.0")
class Answer(sdk.Struct):
    a: int


class Asker(sdk.Component[Config, list[int]]):
    ask = sdk.Request(Question, Answer)
    go = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> list[int]:
        ctx.set_timer(self.go, after=1)
        return []

    @go.handler
    def on_go(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.wake_on_replies(ctx.request(self.ask, Question(q=3), tag="t"))

    @ask.handler
    def on_answer(self, ctx: sdk.Context, reply: sdk.Reply[Answer]) -> None:
        assert reply.request.tag == "t"
        self.state.append(reply.value.a)


class Doubler(sdk.Component[Config, None]):
    serve = sdk.Serve(Question, Answer)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @serve.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Question, Answer]
    ) -> None:
        ctx.reply(request, Answer(a=2 * request.value.q), after="1/4")


def test_inputs_timers_outputs_evidence_and_end() -> None:
    with Driver(Counter, config=Config()) as driver:
        driver.inject(Counter.numbers, Number(n=2), at="1/2")
        driver.inject(Counter.numbers, Number(n=5), at="1/2")
        assert driver.timers == {"tick/first": Fraction(1)}
        driver.run_until(1)
        assert [(o.time, o.value) for o in driver.outputs(Counter.totals)] == [
            (Fraction(3, 5), Number(n=2)),
            (Fraction(3, 5), Number(n=7)),
        ]
        assert driver.state.seen == [2, 5]
        assert driver.evidence == [{"tick": "first", "at": "1"}]
        driver.run()
        assert driver.ended is not None and driver.ended.time == Fraction(5, 2)
        assert driver.ended.outcome == "done"


def test_capture_and_restore_continue_identically() -> None:
    with Driver(Counter, config=Config()) as driver:
        driver.inject(Counter.numbers, Number(n=4), at=0)
        driver.run_until("1/2")
        driver.inject(Counter.numbers, Number(n=1), at=1)
        with driver.restored(driver.capture()) as restored:
            assert restored.state == driver.state
            assert restored.timers == driver.timers
            done = len(driver.outputs(Counter.totals))
            driver.run()
            restored.run()
            assert (
                restored.outputs(Counter.totals)
                == driver.outputs(Counter.totals)[done:]
            )
            assert restored.evidence == driver.evidence
            assert restored.ended == driver.ended


def test_requests_and_replies() -> None:
    with Driver(Asker, config=Config()) as asker:
        asker.run_until(1)
        (sent,) = asker.requests(Asker.ask)
        assert sent.value == Question(q=3)
        asker.reply(sent, Answer(a=6), at=2)
        asker.run()
        assert asker.state == [6]
    with Driver(Doubler, config=Config()) as doubler:
        sent = doubler.request(Doubler.serve, Question(q=4), at=1)
        doubler.run()
        assert [(r.time, r.value) for r in doubler.replies(sent)] == [
            (Fraction(5, 4), Answer(a=8))
        ]


def test_values_go_through_their_schema() -> None:
    with Driver(Counter, config=Config()) as driver:
        with pytest.raises(sdk.SchemaError):
            driver.inject(Counter.numbers, {"n": 1}, at=0)  # type: ignore[arg-type]


@dataclass
class HoldingState:
    log: list[str] = field(default_factory=list)


class Holding(sdk.Component[Config, HoldingState]):
    """Asks at once and waits for the reply; `moves` arrive meanwhile."""

    ask = sdk.Request(Question, Answer)
    moves = sdk.In(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> HoldingState:
        return HoldingState()

    @moves.handler
    def on_move(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.log.append(
            f"move {input.value.n} now={ctx.now} at={input.effective}"
        )
        if input.value.n == 1:
            ctx.wake_on_replies(ctx.request(self.ask, Question(q=1)))

    @ask.handler
    def on_answer(self, ctx: sdk.Context, reply: sdk.Reply[Answer]) -> None:
        self.state.log.append(f"reply now={ctx.now}")


def test_a_reply_releases_the_held_inputs_into_its_batch() -> None:
    """S4 4.5.2 item 1: an input held by `wake_on` takes effect in the reply's batch,
    at the reply's time; the component's clock never goes back."""
    with Driver(Holding, config=Config()) as driver:
        driver.inject(Holding.moves, Number(n=1), at=1)
        driver.inject(Holding.moves, Number(n=2), at=2)
        driver.run_until(3)
        assert driver.state.log == ["move 1 now=1 at=1"]
        (sent,) = driver.requests(Holding.ask)
        driver.reply(sent, Answer(a=0), at=5)
        driver.inject(Holding.moves, Number(n=3), at=7)
        assert driver.step()
        # One batch at 5, in original order (S4 4.7.2 item 5: collapsed batches).
        assert driver.state.log == [
            "move 1 now=1 at=1",
            "move 2 now=5 at=5",
            "reply now=5",
        ]
        driver.run()
        assert driver.state.log[-1] == "move 3 now=7 at=7"
        assert driver.now == 7


def test_restored_drivers_belong_to_the_driver_that_made_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The documented idiom `d.restored(d.capture()).state == d.state` leaves no
    working directory behind."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with Driver(Counter, config=Config()) as driver:
        driver.inject(Counter.numbers, Number(n=4), at=0)
        driver.run_until("1/2")
        assert driver.restored(driver.capture()).state == driver.state
        with driver.restored(driver.capture()) as alone:
            assert alone.state == driver.state
        assert len(list(tmp_path.iterdir())) == 2
    assert list(tmp_path.iterdir()) == []


@sdk.schema(id="driver.anything", version="1.0")
class Anything(sdk.Struct):
    value: sdk.JsonValue


@dataclass
class LaterState:
    table: dict[str, int] = field(default_factory=dict)


class Later(sdk.Component[Config, LaterState]):
    """Schedules its state for later and changes it before then."""

    deterministic = True
    changes = sdk.In(Number)
    out = sdk.Out(Anything)

    def initialize(self, ctx: sdk.Context, config: Config) -> LaterState:
        return LaterState(table={"n": 0})

    @changes.handler
    def on_change(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        if input.value.n == 0:
            ctx.emit(self.out, Anything(value=self.state.table), after=5)
        else:
            self.state.table["n"] = input.value.n


def test_a_restored_run_emits_what_an_uninterrupted_one_does() -> None:
    """A deferred output does not share the author's state: a change between its
    scheduling and its emission changes neither the uninterrupted nor the restored
    run."""
    with Driver(Later, config=Config()) as driver:
        driver.inject(Later.changes, Number(n=0), at=0)
        driver.run_until("1/2")
        snapshot = driver.capture()
        driver.inject(Later.changes, Number(n=7), at=1)
        driver.run()
        restored = driver.restored(snapshot)
        restored.inject(Later.changes, Number(n=7), at=1)
        restored.run()
        assert driver.state == restored.state == LaterState(table={"n": 7})
        expected = [(Fraction(5), Anything(value={"n": 0}))]
        assert [(o.time, o.value) for o in driver.outputs(Later.out)] == expected
        assert [(o.time, o.value) for o in restored.outputs(Later.out)] == expected


def test_the_wait_state_and_the_instance_are_readable() -> None:
    """Public read-only accessors for what `wake_on` waits for
    and for the component instance."""
    with Driver(Holding, config=Config()) as driver:
        assert driver.waiting is None
        assert isinstance(driver.component, Holding)
        assert driver.component.state is driver.state
        driver.inject(Holding.moves, Number(n=1), at=1)
        driver.run_until(1)
        (sent,) = driver.requests(Holding.ask)
        assert driver.waiting == frozenset({sent.id})
        driver.reply(sent, Answer(a=0), at=2)
        driver.run()
        assert driver.waiting is None


class Sleeper(sdk.Component[Config, None]):
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        ctx.set_timer(self.tick, after=1)
        ctx.wake_on_timers()
        return None

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.wake_on_any()


def test_waiting_on_timers_is_reported() -> None:
    with Driver(Sleeper, config=Config()) as driver:
        assert driver.waiting == "timers"
        driver.run()
        assert driver.waiting is None


def test_a_reply_that_matches_no_open_request_is_refused() -> None:
    """Such a reply was held for ever, silently."""
    with Driver(Holding, config=Config()) as driver:
        driver.inject(Holding.moves, Number(n=1), at=1)
        driver.run_until(1)
        (sent,) = driver.requests(Holding.ask)
        stranger = Sent("subject-rq99", sent.port, Question(q=9), sent.time)
        with pytest.raises(
            sdk.AuthorError, match="'subject-rq99' is not an open request"
        ):
            driver.reply(stranger, Answer(a=9), at=2)
        driver.reply(sent, Answer(a=0), at=2)
        with pytest.raises(sdk.AuthorError, match="has a reply already"):
            driver.reply(sent, Answer(a=1), at=3)
        driver.run()
        # Answered: the request is no longer open.
        with pytest.raises(sdk.AuthorError, match="is not an open request"):
            driver.reply(sent, Answer(a=2), at=4)


def test_a_driver_that_is_never_closed_removes_its_directory_when_collected() -> None:
    import gc

    driver = Driver(Counter, config=Config())
    workdir = driver.workdir
    assert workdir.is_dir()
    del driver
    gc.collect()
    assert not workdir.exists()


def test_closing_a_driver_removes_its_directory_once() -> None:
    driver = Driver(Counter, config=Config())
    workdir = driver.workdir
    driver.close()
    assert not workdir.exists()
    driver.close()


def test_request_tag_order_survives_binary_snapshot() -> None:
    class Tagged(sdk.Component[Config, list[int]]):
        ask = sdk.Request(Question, Answer)
        go = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> list[int]:
            ctx.set_timer(self.go, after=1)
            return []

        @go.handler
        def start(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pending = ctx.request(
                self.ask, Question(q=3), tag={"z": 1, "a": "x" * 1050000}
            )
            assert isinstance(pending.tag, dict)
            self.state.append(int(next(iter(pending.tag)) == "a"))
            ctx.wake_on_replies(pending)

        @ask.handler
        def answer(self, ctx: sdk.Context, reply: sdk.Reply[Answer]) -> None:
            assert isinstance(reply.request.tag, dict)
            self.state.append(int(next(iter(reply.request.tag)) == "a"))

    with Driver(Tagged, config=Config()) as driver:
        driver.run_until(1)
        driver.reply(driver.requests(Tagged.ask)[0], Answer(a=6), at=2)
        with driver.restored(driver.capture()) as restored:
            driver.run()
            restored.run()
            assert driver.state == restored.state == [1, 1]


def test_driver_ignores_ambient_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class Reader(sdk.Component[Config, int]):
        token = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

        def initialize(self, ctx: sdk.Context, config: Config) -> int:
            seen.append(ctx.insecure_credential(self.token))
            return 0

    monkeypatch.setenv("AWERE_CREDENTIAL_TOKEN", "ambient")
    with Driver(Reader, config=Config(), instance="reader"):
        assert seen == ["synthetic-reader-token"]
    with Driver(Reader, config=Config(), credentials={"token": "explicit"}):
        assert seen[-1] == "explicit"


@pytest.mark.parametrize("priority", [(), ("agents-4",)])
def test_held_ties_keep_sender_order_through_restore(priority: tuple[str, ...]) -> None:
    def moves(names: list[int]) -> list[int]:
        with Driver(
            Holding,
            config=Config(),
            instance="agents-5",
            seed=7,
            priority=priority,
            timebase=1,
        ) as driver:
            driver.inject(Holding.moves, Number(n=1), at=1)
            driver.run_until(1)
            (sent,) = driver.requests(Holding.ask)
            for t in (3, 2):
                for n in names:
                    driver.inject(
                        Holding.moves, Number(n=10 * t + n), at=t, sender=f"agents-{n}"
                    )
            driver.reply(sent, Answer(a=0), at=5)
            restored = driver.restored(driver.capture())
            restored.run()
            return [
                int(line.split()[1])
                for line in restored.state.log
                if line.startswith("move ") and "now=5" in line
            ]

    full = moves([4, 3, 2, 1])
    assert full == (
        [24, 21, 22, 23, 34, 32, 31, 33]
        if priority
        else [21, 22, 23, 24, 32, 31, 34, 33]
    )
    for absent in range(1, 5):
        assert moves([n for n in range(1, 5) if n != absent]) == [
            value for value in full if value % 10 != absent
        ]


class Keeper(sdk.Component[Config, None]):
    """Keeps the ctx of its first input and emits with it on the second."""

    numbers = sdk.In(Number)
    totals = sdk.Out(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        self.kept: sdk.Context | None = None

    @numbers.handler
    def on_number(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        if self.kept is None:
            self.kept = ctx
        else:
            self.kept.emit(self.totals, input.value)


def test_a_ctx_kept_after_its_call_raises_instead_of_dropping_the_output() -> None:
    with Driver(Keeper, config=Config()) as driver:
        driver.inject(Keeper.numbers, Number(n=1), at=1)
        driver.inject(Keeper.numbers, Number(n=2), at=2)
        driver.run_until(1)
        with pytest.raises(sdk.AuthorError, match="call that has ended"):
            driver.run()
        assert driver.outputs(Keeper.totals) == []


@pytest.mark.parametrize("served", [False, True])
def test_port_identity_in_driver_and_scenario(served):
    from awere_sdk._component import config_handle

    class Peer(sdk.Component[Config, None]):
        numbers = sdk.In(Number)
        serve = sdk.Serve(Question, Answer)

        def advance(self, ctx, batch):
            pass

    class Child(Doubler if served else Counter):
        pass

    for source in (Peer, Doubler if served else Counter):

        def exercise(scenario, source=source):
            if scenario:
                options = (
                    {"requests": [sdk.send_request(source.serve, Question(q=1), at=0)]}
                    if served
                    else {"injections": [sdk.inject(source.numbers, Number(n=1), at=0)]}
                )
                sdk.Scenario(Child, config=Config(), end=2, **options).document(
                    config_handle(Child)
                )
            else:
                with Driver(Child, config=Config()) as d:
                    if served:
                        d.request(source.serve, Question(q=1))
                    else:
                        d.inject(source.numbers, Number(n=1))

        for scenario in (True, False):
            if source is Peer:
                with pytest.raises(sdk.AuthorError):
                    exercise(scenario)
            else:
                exercise(scenario)


def test_restore_timer_uses_checkpoint():
    class Restored(Counter):
        def restore(self, ctx, config, state, *, previous):
            ctx.set_timer(self.tick, after=9)
            return state

    with Driver(Restored, config=Config()) as d:
        assert d.restored(d.capture()).timers == {"tick/first": Fraction(1)}
    assert "checkpoint" in (sdk.Context.__doc__ or "")


def test_explicit_null_differs_from_omitted_config():
    class Nullable(sdk.Component[sdk.JsonValue, None]):
        config_schema = sdk.alias("driver.nullable", "1.0", sdk.JsonValue)

        def initialize(self, ctx, config):
            return None

        def restore(self, ctx, config, state, *, previous):
            return state

    with Driver(Nullable, config="initial") as d:
        saved = d.capture()
        assert d.restored(saved)._engine.component.config == "initial"
        assert d.restored(saved, config=None)._engine.component.config is None
