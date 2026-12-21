"""Cases, the report and the runner of the protocol conformance suite (spec S5 5.16)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from awere.base.canonical import JsonValue
from awere.base.protocol.constants import PROTOCOL_VERSION
from awere.protocol_conformance.peer import (
    KINDS_SEEN,
    Fail,
    HostSetup,
    Peer,
    Skip,
)
from awere.protocol_conformance.session import Session

PASS, FAIL, WARN, SKIP = "pass", "fail", "warn", "skip"
MUST, SHOULD = "must", "should"


class NoCasesSelected(ValueError):
    """The suite's case filters matched nothing."""


@dataclass(frozen=True)
class Case:
    """One check: a name, the rule it checks, whether it is a MUST or a SHOULD."""

    name: str
    spec: str
    level: str
    run: Callable[[Trial], Awaitable[None]]
    description: str = ""


@dataclass
class CaseResult:
    name: str
    spec: str
    level: str
    status: str
    message: str = ""
    seconds: float = 0.0

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "spec": self.spec,
            "level": self.level,
            "status": self.status,
            "message": self.message,
            "seconds": round(self.seconds, 2),
        }


@dataclass
class ProtocolReport:
    """The outcome of a run of the suite against one host implementation."""

    command: tuple[str, ...]
    results: list[CaseResult] = field(default_factory=list)
    kinds: frozenset[str] = frozenset()
    """The message kinds that the run exchanged with the host."""

    @property
    def failed(self) -> list[CaseResult]:
        return [r for r in self.results if r.status == FAIL]

    @property
    def warnings(self) -> list[CaseResult]:
        return [r for r in self.results if r.status == WARN]

    @property
    def skipped(self) -> list[CaseResult]:
        return [r for r in self.results if r.status == SKIP]

    @property
    def ok(self) -> bool:
        """No MUST failed. SHOULD failures are warnings and skipped cases do not count."""
        return not self.failed

    def counts(self) -> dict[str, int]:
        counts = {PASS: 0, FAIL: 0, WARN: 0, SKIP: 0}
        for result in self.results:
            counts[result.status] += 1
        return counts

    def to_json(self) -> dict[str, JsonValue]:
        command: list[JsonValue] = [*self.command]
        kinds: list[JsonValue] = [*sorted(self.kinds)]
        cases: list[JsonValue] = [r.to_json() for r in self.results]
        return {
            "format": "awere.protocol-conformance-report",
            "version": 1,
            "protocol": PROTOCOL_VERSION,
            "command": command,
            "ok": self.ok,
            "counts": self.counts(),
            "message_kinds_exchanged": kinds,
            "cases": cases,
        }

    def format(
        self, *, verbose: bool = False, status_text: Callable[[str], str] = str
    ) -> str:
        lines = []
        for result in self.results:
            if result.status == PASS and not verbose:
                continue
            status = result.status.upper()
            note = f": {result.message}" if result.message else ""
            lines.append(
                f"{status_text(status)}{' ' * (6 - len(status))}{result.name} (S5 {result.spec}, "
                f"{result.level}){note}"
            )
        counts = self.counts()
        lines.append(
            f"{len(self.results)} cases: {counts[PASS]} passed, {counts[FAIL]} failed, "
            f"{counts[WARN]} warnings, {counts[SKIP]} skipped"
            + ("" if self.ok else " -- NOT CONFORMANT")
        )
        return "\n".join(lines)


class Trial:
    """What a case sees: the host to test, the vectors, and the sessions it opened."""

    def __init__(self, setup: HostSetup, vectors: Path | None) -> None:
        self.setup = setup
        self.vectors = vectors
        self._sessions: list[Session] = []
        self._peers: list[Peer] = []

    async def open(
        self,
        setup: HostSetup | None = None,
        *,
        instance: str = "probe-1",
        timebase: int = 10**9,
        limits: Mapping[str, int] | None = None,
        features: frozenset[str] | None = None,
    ) -> Session:
        """Start the host and complete the handshake (`hello`, `welcome`)."""
        session = await Session.open(
            setup or self.setup,
            instance=instance,
            timebase=timebase,
            limits=limits,
            features=features,
        )
        self._sessions.append(session)
        return session

    async def running(
        self,
        *,
        config: object = None,
        credentials: dict[str, str] | None = None,
        instance: str = "probe-1",
        limits: Mapping[str, int] | None = None,
        features: frozenset[str] | None = None,
    ) -> Session:
        """A session in which `credentials` and `initialize` are done."""
        session = await self.open(instance=instance, limits=limits, features=features)
        answer = await session.start(config=config, credentials=credentials)
        if answer.kind != "initialized":
            raise Fail(f"initialize was answered with {answer.kind}")
        return session

    def adopt_peer(self, peer: Peer) -> Peer:
        """Have the peer closed when the case ends."""
        self._peers.append(peer)
        return peer

    async def cleanup(self) -> None:
        for session in self._sessions:
            await session.close_peer()
        for peer in self._peers:
            await peer.close()


CASES: list[Case] = []


def case(
    name: str, spec: str, level: str = MUST
) -> Callable[[Callable[[Trial], Awaitable[None]]], Callable[[Trial], Awaitable[None]]]:
    """Register a case. The docstring of the function is its description."""

    def register(
        function: Callable[[Trial], Awaitable[None]],
    ) -> Callable[[Trial], Awaitable[None]]:
        CASES.append(
            Case(name, spec, level, function, (function.__doc__ or "").strip())
        )
        return function

    return register


async def run_case(entry: Case, setup: HostSetup, vectors: Path | None) -> CaseResult:
    trial = Trial(setup, vectors)
    started = time.monotonic()
    status, message = PASS, ""
    try:
        await asyncio.wait_for(entry.run(trial), 240)
    except Skip as skip:
        status, message = SKIP, str(skip)
    except Fail as failure:
        status = FAIL if entry.level == MUST else WARN
        message = str(failure)
    except TimeoutError:
        status = FAIL if entry.level == MUST else WARN
        message = "the case took more than 240 s"
    except Exception as error:  # noqa: BLE001 - a bug in the suite or the environment
        status = FAIL
        message = f"suite error: {type(error).__name__}: {error}"
    finally:
        await trial.cleanup()
    return CaseResult(
        entry.name, entry.spec, entry.level, status, message, time.monotonic() - started
    )


async def run_suite_async(
    setup: HostSetup,
    *,
    vectors: Path | None = None,
    case: Iterable[str] = (),
    jobs: int = 4,
    cases: Iterable[Case] | None = None,
) -> ProtocolReport:
    """Run the cases against the host that `setup` starts, `jobs` at a time."""
    chosen = list(CASES if cases is None else cases)
    patterns = tuple(case)
    if patterns:
        chosen = [c for c in chosen if any(p in c.name for p in patterns)]
    if not chosen:
        raise NoCasesSelected(
            "no cases match the selection. Use `awere protocol check --list`"
        )
    semaphore = asyncio.Semaphore(max(1, jobs))

    async def one(entry: Case) -> CaseResult:
        async with semaphore:
            return await run_case(entry, setup, vectors)

    KINDS_SEEN.clear()
    results = await asyncio.gather(*(one(entry) for entry in chosen))
    return ProtocolReport(setup.command, list(results), frozenset(KINDS_SEEN))
