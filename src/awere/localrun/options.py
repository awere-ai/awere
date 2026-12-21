"""What one invocation sets for the attempt it starts, beside the lock and the change set:
`AttemptOptions`, made by the command line (or a test) for the run layer and local
runner. The experiment layer identifies an imported setup from the experiment and
the selected source.

None of it is in the lock. The local runner splits it: the credential values, the sandbox
request and the launcher go to the host pool, the network choice to the planning of the
routes' sources and to the attempt (S9 9.8, S10 10.6.1), the test addresses to the
mediator, and the views setting into the attempt's engineering settings, which journal it
(S8 8.2). The engineering settings themselves are no option: each verb takes them from its
own source (the run spec, the latest attempt, the checkpoint's attempt).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from awere.attempt.netrecovery import NetworkChoice
from awere.attempt.store import AuthoredInput
from awere.launch.local import LocalProcessLauncher
from awere.localrun.network import NetworkTesting
from awere.lock.lock import Lock
from awere.sandbox.planning import SandboxRequest


@dataclass(frozen=True, slots=True)
class AttemptOptions:
    """The invocation's options of the attempt that a run, rerun, restore or derive starts."""

    credentials: Mapping[str, str] | None = field(default=None, repr=False)
    """Invocation-local plaintext values by credential id. They are
    resolved before any host starts and never recorded."""
    check_launch: Callable[[Lock], None] | None = None
    """Read-only invocation checks shared by planning and starting."""
    before_launch: Callable[[Lock], None] | None = None
    """Invocation checks and notices before resolving credentials or starting hosts."""
    sandbox: SandboxRequest | None = None
    """The isolation request of the command line (`--backend`, ...); None asks for the
    defaults."""
    views: str = "all"
    """What the attempt keeps of the views its components emit: `all`, `off` or `sync=K`
    (S8 8.2). It is the attempt's own setting, never inherited, and recorded in
    `run.attempt_started`."""
    network_choice: NetworkChoice | None = None
    """The source modes of routes and the acknowledgement of effects of a
    rerun, restore or derive (`--source`, `--acknowledge-effects`)."""
    launcher: LocalProcessLauncher | None = None
    """The local-process launcher; None makes one in the run directory. Set by the
    conformance suites and the tests only."""
    network_testing: NetworkTesting | None = None
    """Route addresses and trusted certificates that only the framework's tests and
    `component check` set."""
    authored_input: AuthoredInput | None = field(default=None, repr=False)
    """The original document, kept only on the attempt record."""
    allow_no_sandbox: bool = False
    allow_path: tuple[Path, ...] = ()
    """Consent for this invocation of an imported setup."""
    imported_experiment: Path | None = None
    """The experiment directory of an imported setup, determined by the experiment layer."""


__all__ = ["AttemptOptions"]
