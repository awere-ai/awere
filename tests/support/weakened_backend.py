"""A backend with one protection taken off, for tests that a probe fails without it."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from awere.sandbox.backend import Backend, SandboxCommand, Slot
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.check import reference_profile
from awere.sandbox.proberoot import ProbeRoot, probe_root
from awere.sandbox.probes import GROUPS, ProbeResult, run_suite
from awere.sandbox.profile import SandboxProfile


class Weakened:
    """Bubblewrap with one protection taken off its command after the rule check, which a
    defect in the framework or in the backend would do."""

    name = "bubblewrap"
    levels = frozenset({"L2"})
    own_namespaces = Bubblewrap.own_namespaces

    def __init__(
        self,
        *,
        drop: tuple[str | Slot, ...] = (),
        rewrite: dict[str, str] | None = None,
        filter_program: bytes | None = None,
        extra_descriptors: tuple[int, ...] = (),
        extra: tuple[str, ...] = (),
        declare: tuple[str, ...] = (),
        no_limits: bool = False,
    ) -> None:
        self.inner = Bubblewrap()
        self.extra = extra
        self.drop = drop
        self.rewrite = rewrite or {}
        self.filter_program = filter_program
        self.extra_descriptors = extra_descriptors
        self.declare = declare
        self.no_limits = no_limits

    def availability(self):  # noqa: ANN201
        return self.inner.availability()

    def capabilities(self):  # noqa: ANN201
        return self.inner.capabilities()

    def expected_mounts(self, command: SandboxCommand, profile: SandboxProfile):  # noqa: ANN201
        # What the backend would declare, not what a defect added to the command.
        original = self.inner.command(profile)
        mounts = dict(self.inner.expected_mounts(original, profile))
        mounts.update({place: "declared by the test" for place in self.declare})
        return mounts

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        command = self.inner.command(profile)
        argv: list[str | Slot] = []
        position = 0
        items = list(command.argv)
        while position < len(items):
            item = items[position]
            if item in self.drop:
                position += 1
                continue
            if isinstance(item, str) and item in self.rewrite:
                item = self.rewrite[item]
            argv.append(item)
            position += 1
        if self.extra:
            at = argv.index("--chdir")
            argv[at:at] = list(self.extra)
        return replace(
            command,
            argv=tuple(argv),
            seccomp=self.filter_program
            if self.filter_program is not None
            else command.seccomp,
            descriptors=(*command.descriptors, *self.extra_descriptors),
            rlimits={} if self.no_limits else command.rlimits,
        )


def suite(
    backend: Backend,
    tmp_path: Path,
    groups: tuple[str, ...] = GROUPS,
    *,
    root: ProbeRoot | None = None,
    external: bool = True,
) -> list[ProbeResult]:
    chosen = root or probe_root()
    return run_suite(
        backend,
        reference_profile(chosen),
        chosen,
        tmp_path / "work",
        groups=groups,
        external=external,
    )


def failed(results: list[ProbeResult]) -> list[str]:
    return [result.id for result in results if not result.passed]
