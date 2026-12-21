"""The abstract host interface of the run controller (S5, S2 2.4).

The controller launches, calls, captures, restores and terminates hosts only
through a `Hosts`. The real runner implements it over the launcher and host
protocol 1.0. Tests implement it in process. A pool reports a failure by raising
`HostFailure` with the class of S5 5.12. The pool enforces the watchdog limits
that each `Launch` carries (S4 4.15, S5 5.8): only the pool knows when a request
was fully written and its answer fully read, so queueing before dispatch is
never counted. The controller records the failure and follows the preset.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Protocol

from awere.attempt.snapshots import Entries, SnapshotValue
from awere.attempt.views import ViewSink
from awere.base.canonical import JsonValue
from awere.base.launch.containment import DEBUG_MODE_TAG
from awere.base.refusal import Refusal
from awere.schedule.model import CallRequest, Objects, Result, TimerSet
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore

if TYPE_CHECKING:
    from awere.network.attempt import NetworkAttempt

FAILURE_CLASSES = (
    "component_error",
    "watchdog_timeout",
    "host_lost",
    "launch_failure",
    "protocol_violation",
)
"""The failure classes of S5 5.12: where a failure was observed, never why."""
FINDERS = ("framework", "host", "launcher")


class HostFailure(Exception):
    """A failure observed at a host boundary (S5 5.12).

    Attributes:
        failure_class: one of `FAILURE_CLASSES`.
        finder: who observed it: `framework`, `host` or `launcher`.
        message: text for a human reader.
        code: an optional stable code chosen by the component author.
        detail: an optional exception chain or traceback (private data).
        diagnosis: the component's own claim about the cause (untrusted).
        uncertain: an operation of uncertain outcome was made during the call,
            for example an external effect dispatched but not confirmed.
        repeats: why a repeat of the call would send again a request that the
            failed execution had sent (S10 10.5 item 3), or empty.
        retryable: false for an engineering failure that is never retried, such
            as a declaration mismatch at the handshake (S5 5.6).
        validity: a validity failure besides `protocol_violation`, such as a
            `launch_failure` caused by a digest mismatch (S5 5.12 item 3).
    """

    def __init__(
        self,
        failure_class: str,
        message: str,
        *,
        finder: str = "host",
        code: str | None = None,
        detail: str | None = None,
        diagnosis: object = None,
        uncertain: bool = False,
        repeats: str = "",
        retryable: bool = True,
        validity: bool = False,
    ) -> None:
        if failure_class not in FAILURE_CLASSES:
            raise ValueError(f"unknown failure class {failure_class!r}")
        if finder not in FINDERS:
            raise ValueError(f"unknown finder {finder!r}")
        super().__init__(f"{failure_class}: {message}")
        self.failure_class = failure_class
        self.message = message
        self.finder = finder
        self.code = code
        self.detail = detail
        self.diagnosis = diagnosis
        self.uncertain = uncertain
        self.repeats = repeats
        self.retryable = retryable
        self.validity = validity or failure_class == "protocol_violation"


@dataclass(frozen=True, slots=True)
class Launch:
    """What a host is launched for: an instance or a dynamic instance."""

    instance: str
    attempt: str
    component: tuple[str, str]
    """The (package digest, manifest digest) of the lock."""
    config: object
    group: str | None = None
    name: str | None = None
    add_time: int | None = None
    """For a dynamic instance: the time of its add (its `initialize` time)."""
    limits: Mapping[str, float | None] = field(default_factory=dict)
    """The watchdog limits in seconds per call type (S4 4.15, S6); None or an
    absent call type is unbounded. `launch` is the launch watchdog (S5 5.2.3)
    and `transfer_progress` the object-transfer progress limit (S5 5.10.2)."""
    directories: Mapping[str, CitedObjectReference] = field(default_factory=dict)
    """The `awere.directory-tree` to write back for each snapshot directory, by path,
    before the host starts."""
    listeners: tuple[int, ...] = ()
    """The loopback ports of an instance with routes, the proxy's first (S9 9.6.4)."""
    listener_excluded_ports: tuple[int, ...] = ()
    """At debug, never hand over an ephemeral listener on one of these pin ports."""
    trust: str = ""
    """The attempt's CA certificate (PEM), when its routes terminate TLS."""


@dataclass(frozen=True, slots=True)
class MeasuredClock:
    """A running advance's monotonic clock, for predicting dispatch wakes only."""

    written_ns: int
    timebase: int

    def ticks_at(self, instant_ns: int) -> int:
        """Elapsed whole ticks if the call is still running at this instant."""
        return max(0, instant_ns - self.written_ns) * self.timebase // 1_000_000_000

    def deadline_ns(self, ticks: int) -> int:
        """First monotonic nanosecond with at least this many elapsed ticks."""
        return self.written_ns - (-ticks * 1_000_000_000 // self.timebase)


@dataclass(frozen=True, slots=True)
class Answer:
    """An `advanced` answer: the scheduler result and, for a measured
    component, its duration in ticks rounded up (S4 4.8)."""

    result: Result
    duration: int | None = None
    evidence: int = 0
    round_trip: int | None = None
    """For a measured component, the connection's round-trip estimate in
    nanoseconds, recorded as metadata (S7B 7B.3)."""
    charge: int = 0
    """The network time of the call in ticks (S4 4.5.6), from its settled exchanges.
    A pool of real hosts answers zero: the attempt computes the charge from the
    mediator's settlements (`awere.network.attempt`)."""
    task_steps: tuple[str, ...] | None = None
    """The tasks that ran in the call, and `handler` for a plain handler (protocol 1.0,
    S5 5.7.2); None from a host that names none."""
    """Evidence messages received during the call (S5 5.7.3)."""


@dataclass(frozen=True, slots=True)
class Evidence:
    """An evidence record a host sent during a call, its objects complete (S5
    5.7.3, S2 2.8). It is the component's claim, not framework-observed."""

    instance: str
    execution: str
    sequence: int
    record: object
    object_pointers: Objects = ()
    """The objects inside the record (S5 5.7.3)."""
    tag: str | None = None
    """`caught_up` for a replayed call (S10 10.6 item 2)."""


type EvidenceSink = Callable[[Evidence], None]
"""Persists one evidence record; the receipt is sent after it returns."""


@dataclass(frozen=True, slots=True)
class HostLog:
    """The end of a failed host's standard error, credentials redacted: private
    diagnostic data (S5 5.2.1 item 5), stored with the failure record."""

    exit_status: int | None
    """The host's own exit status; None when the framework ended it."""
    stderr_tail: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RestoreRefused:
    """`refused{reason}` to `restore`: a normal answer, not a failure (S5 5.7.1).

    Also what a restore that failed because the framework could not serve an object
    of the snapshot is reported as (`framework` true; S5 5.10.2 item 5): that is not
    the component's refusal, and the attempt holds."""

    reason: str
    framework: bool = False


@dataclass(frozen=True, slots=True)
class Restored:
    """`restored`."""


@dataclass(frozen=True, slots=True)
class Captured:
    """`captured{snapshot}`: entries, some possibly `unchanged`, and the tree of each
    snapshot directory, walked after the host answered."""

    entries: Mapping[str, SnapshotValue] = field(default_factory=dict)
    directories: Mapping[str, CitedObjectReference] = field(default_factory=dict)
    open_tasks: tuple[str, ...] = ()
    """The ids of the open tasks, in start order (protocol 1.0, S5 5.7.4)."""


@dataclass(frozen=True, slots=True)
class Outputs:
    """The output directories of an instance whose host ended (S11 11.3): the
    tree of each directory that could be read, and for each that could not the code and
    the text of the refusal."""

    trees: Mapping[str, CitedObjectReference] = field(default_factory=dict)
    refused: Mapping[str, tuple[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Containment:
    """What the hosts of an attempt run in (S9 9.16.2): the record of
    `run.attempt_started`, None for `debug` throughout, and the run's tags for it."""

    document: Mapping[str, JsonValue] | None = None
    tags: Sequence[str] = (DEBUG_MODE_TAG,)


class NetworkPackages(Protocol):
    """The network packages of an attempt (S9 9.6.9), as the controller drives them: started
    before any host, cut with each checkpoint, shut down at the end."""

    async def start(
        self,
        network: NetworkAttempt,
        kept: Mapping[str, object],
        objects: ObjectStore | None = None,
    ) -> tuple[str, Refusal] | None:
        """Start the packages that a live route needs, from the kept trees of a restore
        (`kept`, the checkpoint's `packages` member); the package and refusal of the
        first that cannot start or does not get ready, None when all are ready."""
        ...

    async def cut(self, network: NetworkAttempt) -> dict[str, object]:
        """The checkpoint's `packages` member (S9 9.6.9 item 5)."""
        ...

    async def shutdown(self) -> None:
        """End every package of the attempt."""
        ...


class Hosts[H](Protocol):
    """Launch, call, capture, restore and terminate hosts (S5 5.2-5.13).

    `H` is the pool's host handle, opaque to the controller. Every method may
    raise `HostFailure`. The pool times each call against the limits of the
    host's `Launch`: a call over its limit is a `watchdog_timeout` (S4 4.15).
    The controller calls `terminate` after a failure; a terminated host is
    never reused (S5 5.13 item 4).
    """

    packages: NetworkPackages | None
    """The attempt's network packages; None without packages (and in a pool of in-process
    components)."""

    on_measured_write: Callable[[], None] | None
    """Wake the controller when a live measured request has been fully written."""

    @property
    def emits_views(self) -> bool:
        """Whether the hosts emit views (S8): the attempt keeps a view store, attached
        with `attach_views`, only then; False in a pool of in-process components."""
        ...

    def containment_record(self) -> Containment:
        """What this attempt's hosts run in."""
        ...

    def attach(self, objects: ObjectStore, evidence: EvidenceSink) -> None:
        """The run's object store and evidence sink: the objects that hosts send
        are stored there and the objects the framework references are served
        from it (S5 5.10); every evidence record goes to `evidence` (S7 7.5.1)."""
        ...

    def attach_views(self, sink: ViewSink) -> None:
        """Send the views that hosts emit to the attempt's view store (S8)."""
        ...

    async def launch(self, launch: Launch) -> H:
        """Start a host and complete the handshake (S5 5.2, 5.6)."""
        ...

    async def initialize(self, host: H, t0: int) -> Sequence[TimerSet]:
        """`initialize`: the initial timers (S2 2.4)."""
        ...

    async def restore(
        self, host: H, snapshot: Entries, t: int
    ) -> Restored | RestoreRefused:
        """`restore` from a snapshot at the component's τ time `t`."""
        ...

    async def call(self, host: H, request: CallRequest, *, tag: str | None) -> Answer:
        """`advance`. `tag` is ``caught_up`` for a replayed call (S10 10.6)."""
        ...

    def elapsed(self, host: H) -> int | None:
        """Measured advance time in flight, in ticks rounded down (S4 4.6.2).

        None before dispatch is fully written or when no advance is in flight.
        Progress stops growing at answer arrival, before its objects are complete.
        """
        ...

    def measuring(self, host: H) -> MeasuredClock | None:
        """The clock while elapsed time can still grow, until answer arrival."""
        ...

    async def capture(self, host: H) -> Captured:
        """`capture` between two calls (S2 2.7)."""
        ...

    async def captured_ok(self, host: H) -> None:
        """The framework stored the last capture: it is the host's baseline."""
        ...

    async def terminate(self, host: H) -> None:
        """Terminate a host through its launcher (S5 5.13 item 3)."""
        ...

    def host_log(self, instance: str) -> HostLog | None:
        """The log of the latest host of `instance` that ended since the last call,
        once; None when there is none (a pool without logs always answers None)."""
        ...

    def output_directories(self, instance: str) -> Outputs | None:
        """The output directories that the latest host of `instance` left when it ended,
        once; None when it declared none or they were taken."""
        ...

    async def close(self, host: H, reason: str) -> None:
        """`close` gracefully (S5 5.13 item 1)."""
        ...

    def code_matches(self, instance: str, component: tuple[str, str]) -> bool:
        """Whether the code for `instance` is the locked one (S7 7.2.2, 7.11.5)."""
        ...

    def check_code(self) -> Sequence[tuple[str, Sequence[str]]]:
        """At the end of an attempt: verify the code that the attempt ran again and
        release it (S5 5.2.1 item 3). `(package digest, changed paths)` for each
        package whose code changed while it ran; a pool without code answers `[]`."""
        ...
