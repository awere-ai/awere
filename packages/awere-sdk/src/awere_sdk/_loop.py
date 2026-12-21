"""The SDK's deterministic event loop for tasks (docs/component-authoring/tasks.md).

`TaskLoop` is an `asyncio.AbstractEventLoop` with no selector, as Temporal's Python SDK
has for workflows. It runs ready callbacks only when the SDK drives it (`run`), and it is
the running loop only then. Its time is the logical time of the item being delivered:
`call_at` and `call_later` set timers on the integer tick of the component's timebase,
which fire either within the item (a timer due at the current tick) or when the SDK
delivers them (`fire`). It never sleeps and never polls.

Sockets, servers, pipes, name resolution, subprocesses and signal handlers are refused,
because a task does its I/O through `ctx`. `run_in_executor` (and so `asyncio.to_thread`)
runs the function inline. A thread started while the loop runs, and
`call_soon_threadsafe` from another thread, are refused: re-execution could not reproduce
them. A callback scheduled on the loop of one task from another task, or from outside any
task, is refused as well: tasks are independent.

Each task has a loop of its own. A refusal is raised where it happens and also recorded,
so that the SDK reports it at the end of the item even when the code that made it
caught the exception.
"""

from __future__ import annotations

import asyncio
import collections
import heapq
import itertools
import sys
import threading
from asyncio import events
from collections.abc import Callable
from contextvars import Context
from typing import Any

from awere_sdk._errors import AuthorError

THREADS = (
    "a task uses no threads; for pydantic-ai, run the agent inside"
    " pydantic_ai._utils.disable_threads() (or use only async tools and functions)"
)
INDEPENDENT = (
    "tasks are independent: coordinate through self.state and handlers, or make the"
    " component serial (the default task mode)"
)


class Violations:
    """The refusals of the loops of one engine, reported at the end of an item."""

    def __init__(self) -> None:
        self.found: list[str] = []

    def add(self, message: str) -> AuthorError:
        self.found.append(message)
        return AuthorError(message)

    def take(self) -> str | None:
        if not self.found:
            return None
        first = self.found[0]
        self.found.clear()
        return first


class TaskTimer(asyncio.TimerHandle):
    """A timer of a task's loop: its tick, and its number once the SDK made it a timer
    of the framework (`~task-<task>-<number>`)."""

    __slots__ = ("tick", "sequence", "number", "fired")

    tick: int
    sequence: int
    number: int | None
    fired: bool


def _refused(name: str) -> Callable[..., Any]:
    def method(self: TaskLoop, *args: object, **kwargs: object) -> Any:
        raise self.violations.add(f"a task does no I/O: use ctx ({name})")

    method.__name__ = name
    return method


_REFUSED = (
    "create_connection create_datagram_endpoint create_server create_unix_connection"
    " create_unix_server connect_accepted_socket start_tls sendfile sock_recv"
    " sock_recv_into sock_recvfrom sock_recvfrom_into sock_sendall sock_sendto"
    " sock_connect sock_accept sock_sendfile getaddrinfo getnameinfo connect_read_pipe"
    " connect_write_pipe subprocess_exec subprocess_shell add_reader remove_reader"
    " add_writer remove_writer add_signal_handler remove_signal_handler"
).split()


class TaskLoop(asyncio.AbstractEventLoop):
    """The loop of one task. `now` is in ticks of `timebase` per second."""

    def __init__(
        self, violations: Violations, timebase: int, now: int, name: str
    ) -> None:
        self.violations = violations
        self.timebase = timebase
        self.now = now
        self.name = name
        """The task, for messages (`task 3 of on_observation`)."""
        self._ready: collections.deque[asyncio.Handle] = collections.deque()
        self._timers: list[tuple[int, int, TaskTimer]] = []
        self._sequence = itertools.count()
        self._running = False
        self._feeding = False
        self._closed = False
        self._thread = threading.get_ident()
        self._exception_handler: Any = None
        self._task_factory: Any = None
        self._finalize: list[Any] = []
        self.errors: list[dict[str, Any]] = []
        """The contexts given to `call_exception_handler` while the loop ran."""
        self.on_cancel: Callable[[TaskTimer], None] | None = None
        """Called when a timer that the framework holds is cancelled."""
        self._children: dict[asyncio.Task[Any], None] = {}
        """The asyncio tasks of the loop that are not known to be done, in creation
        order (`asyncio.all_tasks` is a set: its order is not deterministic)."""

    # Time and timers --------------------------------------------------------------------

    def time(self) -> float:
        """The logical time in seconds (exact in ticks up to 2**53 ticks: about 104
        logical days at the nanosecond timebase)."""
        return self.now / self.timebase

    def call_at_tick(
        self,
        tick: int,
        callback: Callable[..., object],
        *args: Any,
        context: Context | None = None,
    ) -> TaskTimer:
        self._guard("call_at")
        tick = max(tick, self.now)
        handle = TaskTimer(tick / self.timebase, callback, args, self, context)
        handle.tick = tick
        handle.sequence = next(self._sequence)
        handle.number = None
        handle.fired = False
        heapq.heappush(self._timers, (tick, handle.sequence, handle))
        return handle

    def call_at(  # type: ignore[override]
        self,
        when: float,
        callback: Callable[..., object],
        *args: Any,
        context: Context | None = None,
    ) -> TaskTimer:
        return self.call_at_tick(
            round(when * self.timebase), callback, *args, context=context
        )

    def call_later(  # type: ignore[override]
        self,
        delay: float,
        callback: Callable[..., object],
        *args: Any,
        context: Context | None = None,
    ) -> TaskTimer:
        return self.call_at_tick(
            self.now + round(delay * self.timebase), callback, *args, context=context
        )

    def _timer_handle_cancelled(self, handle: asyncio.TimerHandle) -> None:
        if isinstance(handle, TaskTimer) and not handle.fired:
            handle.fired = True  # no longer pending
            if handle.number is not None and self.on_cancel is not None:
                self.on_cancel(handle)

    def unpromoted(self) -> list[TaskTimer]:
        """The pending timers that the framework does not hold yet, in time order."""
        return [
            handle
            for _, _, handle in sorted(self._timers)
            if handle.number is None and not handle.fired and not handle.cancelled()
        ]

    def prune(self) -> None:
        """Forget the timers that fired or were cancelled."""
        self._timers = [
            entry
            for entry in self._timers
            if not entry[2].fired and not entry[2].cancelled()
        ]
        heapq.heapify(self._timers)

    def pending_timers(self) -> list[TaskTimer]:
        return [
            handle
            for _, _, handle in sorted(self._timers)
            if not handle.fired and not handle.cancelled()
        ]

    def fire(self, handle: TaskTimer, now: int) -> None:
        """Deliver a timer that the framework held: time moves to the batch time."""
        self.now = now
        self._take(handle)
        self.run()

    def _take(self, handle: TaskTimer) -> None:
        self._timers = [entry for entry in self._timers if entry[2] is not handle]
        heapq.heapify(self._timers)
        if not handle.fired and not handle.cancelled():
            handle.fired = True
            self._ready.append(handle)

    def _due(self) -> bool:
        """Move the local timers due at the current tick to the ready callbacks."""
        due = [
            handle
            for tick, _, handle in sorted(self._timers)
            if tick <= self.now and handle.number is None
        ]
        for handle in due:
            self._take(handle)
        return bool(self._ready)

    # Callbacks ------------------------------------------------------------------------

    def _guard(self, what: str) -> None:
        if self._running or self._feeding:
            if threading.get_ident() != self._thread:
                raise self.violations.add(f"{THREADS} ({what} from another thread)")
            return
        running = events._get_running_loop()
        if isinstance(running, TaskLoop):
            raise self.violations.add(f"{running.name} woke {self.name}; {INDEPENDENT}")
        raise self.violations.add(
            f"code outside {self.name} (a handler, or another thread) woke it; a task is"
            f" woken only by its own awaits; {INDEPENDENT}"
        )

    def call_soon(  # type: ignore[override]
        self,
        callback: Callable[..., object],
        *args: Any,
        context: Context | None = None,
    ) -> asyncio.Handle:
        self._guard("call_soon")
        # A new asyncio task schedules its first step here, whoever created it.
        owner = getattr(callback, "__self__", None)
        if isinstance(owner, asyncio.Task):
            self._children.setdefault(owner)
        handle = asyncio.Handle(callback, args, self, context)
        self._ready.append(handle)
        return handle

    def call_soon_threadsafe(  # type: ignore[override]
        self,
        callback: Callable[..., object],
        *args: Any,
        context: Context | None = None,
    ) -> asyncio.Handle:
        if threading.get_ident() != self._thread:
            raise self.violations.add(
                f"{THREADS} (call_soon_threadsafe from another thread)"
            )
        return self.call_soon(callback, *args, context=context)

    def run_in_executor(
        self, executor: Any, func: Callable[..., Any], *args: Any
    ) -> Any:
        """Runs `func` at once, inline: deterministic, and libraries that hand small
        synchronous work to threads keep working."""
        future = self.create_future()
        try:
            future.set_result(func(*args))
        except BaseException as error:  # noqa: BLE001 - delivered through the future
            future.set_exception(error)
        return future

    def set_default_executor(self, executor: Any) -> None:
        raise self.violations.add(f"{THREADS} (set_default_executor)")

    def feeding(self) -> _Feeding:
        """While the SDK hands the task its trigger or the result of an await."""
        return _Feeding(self)

    def run(self) -> None:
        """Run ready callbacks, and the local timers that come due, until none is ready.
        The loop is the running loop only here."""
        self._thread = threading.get_ident()
        hooks = sys.get_asyncgen_hooks()
        previous = events._get_running_loop()
        try:
            events._set_running_loop(self)
            if asyncio.get_running_loop() is not self:
                raise RuntimeError("Python did not install the task event loop")
            sys.set_asyncgen_hooks(firstiter=None, finalizer=self._finalize.append)
            self._running = True
            while True:
                while self._finalize:
                    self.create_task(self._finalize.pop(0).aclose())
                if not self._ready and not self._due():
                    break
                handle = self._ready.popleft()
                if not handle.cancelled():
                    handle._run()
        finally:
            self._running = False
            sys.set_asyncgen_hooks(*hooks)
            events._set_running_loop(previous)
            self._children = {t: None for t in self._children if not t.done()}

    # Futures and tasks ----------------------------------------------------------------

    def create_future(self) -> asyncio.Future[Any]:
        return asyncio.Future(loop=self)

    def create_task(  # type: ignore[override]
        self, coro: Any, *, name: str | None = None, context: Context | None = None
    ) -> asyncio.Task[Any]:
        if self._task_factory is not None:
            task = self._task_factory(self, coro, context=context)
        else:
            task = asyncio.Task(coro, loop=self, name=name, context=context)
        self._children.setdefault(task)
        return task

    def live_tasks(self) -> list[asyncio.Task[Any]]:
        """The asyncio tasks of the loop that are not done, in creation order."""
        self._children = {task: None for task in self._children if not task.done()}
        found = list(self._children)
        # A task that neither create_task nor call_soon saw (an eager task created
        # directly) comes last, in name order.
        found += sorted(
            (t for t in asyncio.all_tasks(self) if t not in self._children),
            key=lambda t: t.get_name(),
        )
        return found

    def set_task_factory(self, factory: Any) -> None:
        self._task_factory = factory

    def get_task_factory(self) -> Any:
        return self._task_factory

    # The rest of the protocol ---------------------------------------------------------

    def run_forever(self) -> None:
        raise self.violations.add("a task does not run an event loop (run_forever)")

    def run_until_complete(self, future: Any) -> Any:
        raise self.violations.add(
            "a task does not run an event loop (run_until_complete)"
        )

    def stop(self) -> None:
        pass

    def is_running(self) -> bool:
        return self._running

    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True

    async def shutdown_asyncgens(self) -> None:
        pass

    async def shutdown_default_executor(self, timeout: float | None = None) -> None:
        pass

    def get_debug(self) -> bool:
        return False

    def set_debug(self, enabled: bool) -> None:
        pass

    def get_exception_handler(self) -> Any:
        return self._exception_handler

    def set_exception_handler(self, handler: Any) -> None:
        self._exception_handler = handler

    def default_exception_handler(self, context: dict[str, Any]) -> None:
        if self._running:
            self.errors.append(context)

    def call_exception_handler(self, context: dict[str, Any]) -> None:
        if self._exception_handler is not None:
            self._exception_handler(self, context)
        else:
            self.default_exception_handler(context)


for _name in _REFUSED:
    setattr(TaskLoop, _name, _refused(_name))


class _Feeding:
    def __init__(self, loop: TaskLoop) -> None:
        self._loop = loop

    def __enter__(self) -> None:
        self._loop._thread = threading.get_ident()
        self._loop._feeding = True

    def __exit__(self, *exc: object) -> None:
        self._loop._feeding = False


_THREAD_EVENTS = frozenset(
    {"_thread.start_new_thread", "_thread.start_joinable_thread"}
)
_installed = False
_install_lock = threading.Lock()


def _audit(event: str, args: tuple[object, ...]) -> None:
    if event in _THREAD_EVENTS:
        running = events._get_running_loop()
        if isinstance(running, TaskLoop) and running.is_running():
            raise running.violations.add(f"{THREADS} ({running.name} started a thread)")


def install_thread_check() -> None:
    """Refuse a thread that a task starts (once per process: an audit hook)."""
    global _installed
    with _install_lock:
        if not _installed:
            sys.addaudithook(_audit)
            _installed = True
