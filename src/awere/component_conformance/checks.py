"""The component conformance checks, run through the real runtime (S2 2.13 item 3).

One suite run is
1. `declarations`: each instance's host is started and its `hello` compared with the
   manifest (S5 5.6);
2. a baseline run of the run spec through the run controller with real hosts;
3. runs under another legal schedule: the smallest bound for every call, and eager
   advance (S4 4.13), compared with the baseline (`bound_invariance`,
   `policy_invariance`);
4. from the baseline's journal, on fresh hosts: `determinism` (the journaled inputs
   give the journaled results), `non_causal_handles` (the same with other environment,
   execution ids and input ids), `capture_every_boundary` and `snapshot_round_trip`
   (capture after every call; a fresh host restored from the capture continues with
   the journaled results).

A failure is put at the door of the instance that caused it where the evidence says
which one that is; the other instances are reported as passed or skipped.
"""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import tempfile
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import partial
from pathlib import Path
from typing import Any, cast

from awere.attempt.catchup import Replay, Script
from awere.attempt.hosts import HostFailure, Launch
from awere.attempt.policy import InstancePolicy
from awere.attempt.recordings import RecordingObjects, lock_recordings
from awere.attempt.records import FAILURE, NETWORK
from awere.attempt.store import RunStore
from awere.attempt.values import AttemptEngineering
from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.duration import format_duration
from awere.base.experiment_layout import STORE
from awere.base.launch.containment import PEER_LAUNCHER
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.component_conformance.harness import (
    VARIED,
    Boundary,
    ConformanceHosts,
    Execution,
    Outcome,
    Variant,
    entries_difference,
    scripts,
    spool_directory,
    text_of,
)
from awere.component_conformance.jobs import (
    Jobs,
    Slots,
    finish_on_cancel,
    process_limit,
)
from awere.component_conformance.report import (
    FAIL,
    NO_GRADE,
    PASS,
    SKIP,
    ComponentReport,
    Exercise,
    grade_subject,
)
from awere.component_conformance.run import SuiteLauncher, run_local
from awere.component_conformance.signature import (
    changed_upstream,
    deliveries,
    describe,
    empty_signature,
    first_difference,
    instance_signatures,
    signature,
)
from awere.localrun.credentials import credential_utf8
from awere.localrun.network import (
    NetworkTesting,
    ServedAgain,
    route_table,
    served_again,
)
from awere.localrun.network_testing import check_pins
from awere.localrun.options import AttemptOptions
from awere.localrun.packages import package_models, package_ports
from awere.localrun.plan import (
    Lock,
    PackageResolver,
    lock_manifests,
    plan_run,
    run_policy,
    scheduler_spec,
)
from awere.localrun.run import RunResult
from awere.sandbox.planning import SandboxRequest, plan_containment
from awere.schedule.model import ViolationKind
from awere.storage.objects.store import LocalObjectStore
from awere.values.storage import ObjectStore

LOOKAHEAD_VIOLATIONS = ("output_below_lower_bound",)
MEASURED_EXEMPTION = (
    "a measured component's durations depend on wall time, so two runs are not"
    " compared (S4 4.8 item 8, 4.14 item 4)"
)
"""The violation kinds of S4 4.5.5 that are a breach of the declared lookahead."""
EAGER_DELTA = 1
"""Ticks of safe time beyond τ that make an eager call under `threshold`."""
ENGINEERING = AttemptEngineering(backoff_base=0.0)


SYNTHETIC_PREFIX = "awere-synthetic-"
"""The start of a synthetic credential value: a check reads no real credential unless
the checker passes it."""


def synthetic_credential() -> str:
    """A fresh random credential value for one credential id of one suite run."""
    return SYNTHETIC_PREFIX + secrets.token_hex(16)


def suite_credentials(lock: Lock, given: Mapping[str, str]) -> dict[str, str]:
    """The credential values of a suite run, by credential id.

    `given` holds real values by need name, for the needs the checker chose; it is read
    only after its needs have been checked, and only for those needs. Every other
    credential id gets a synthetic value. The environment is never read.

    Raises:
        Refused: `given` names a need that no instance declares (the refusal does not
            repeat it), or binds two needs that the run grants one credential id.
    """
    grants = [
        *(instance.credentials for instance in lock.instances.values()),
        *(group.credentials for group in lock.dynamic_instances),
    ]
    declared = sorted({need for granted in grants for need in granted})
    if set(given) - set(declared):
        raise Refused(
            Refusal(
                "credential_need_not_declared",
                "binding a credential for the check",
                "a --credential binding names a need that no component of the check "
                "declares",
                "use --credential NEED=ENV with a declared need: "
                + (", ".join(declared) if declared else "the components declare none"),
                RefusalClass.ENGINEERING,
            )
        )
    needs: dict[str, set[str]] = {}
    for granted in grants:
        for need, identifier in granted.items():
            needs.setdefault(identifier, set()).add(need)
    values: dict[str, str] = {}
    for identifier, granted_needs in sorted(needs.items()):
        bound = sorted(granted_needs & set(given))
        if len(bound) > 1:
            raise Refused(
                Refusal(
                    "conformance_unusable",
                    "binding a credential for the check",
                    f"--credential binds the needs {', '.join(bound)}, which the run "
                    f"grants one credential id, {identifier}",
                    "bind only one of them: one credential has one value",
                    RefusalClass.ENGINEERING,
                )
            )
        value = given[bound[0]] if bound else synthetic_credential()
        if bound:
            credential_utf8(identifier, value)
        values[identifier] = value
    return values


@dataclass
class Settings:
    """What a suite run needs besides the run spec."""

    subjects: tuple[str, ...]
    checks: frozenset[str]
    credentials: Mapping[str, str] = field(repr=False)
    """Real values by need name, for the needs the checker chose (then values by
    credential id, once the suite has planned the run)."""
    seed: int
    work: Path
    timeout: float = 900.0
    restore_points: int = 5
    thorough: bool = False
    """Also run with a middle bound (besides the largest and the smallest)."""
    deterministic: bool = False
    """The subjects give the same outputs on a rerun, also with `deterministic: false`
   : a restored host is compared with the journal."""
    requester: str | None = None
    """The instance of the suite that sends a scenario's requests, on the
    suite's own host program."""
    requests: int = 0
    """How many requests the scenario lists: the requester must send all of them."""
    network: NetworkTesting | None = None
    """Invocation-only overrides for live runs; replays never use them."""
    recording_objects: Mapping[str, RecordingObjects] = field(default_factory=dict)
    sandbox: SandboxRequest = SandboxRequest()
    """`--backend` and `--allow-environment-mismatch` of the invocation (S11 11.3)."""


def journal_failures(root: Path) -> list[dict[str, object]]:
    """The failure records of a run's attempts, in journal order."""
    found: list[dict[str, object]] = []
    with RunStore(root / STORE, read_only=True) as store:
        for attempt_id, _ in store.attempts():
            found.extend(
                dict(record.payload)
                for _, record in store.read(attempt_id)
                if record.record_type == FAILURE
            )
    return found


async def run_checks(
    spec: Mapping[str, JsonValue], resolver: PackageResolver, settings: Settings
) -> ComponentReport:
    report = ComponentReport(settings.subjects, deterministic=settings.deterministic)
    suite = _Suite(spec, resolver, settings, report)
    await suite.run()
    if report.ok:
        for name in report.subjects:
            manifest = suite.manifests[suite.lock.instances[name].component.manifest]
            results = [r for r in report.results if r.subject in (name, None)]
            report.grades[name] = grade_subject(manifest, results)
    else:
        report.grades = dict.fromkeys(report.subjects, NO_GRADE)
    return report


class _Suite:
    def __init__(
        self,
        spec: Mapping[str, JsonValue],
        resolver: PackageResolver,
        settings: Settings,
        report: ComponentReport,
    ) -> None:
        self.spec = spec
        self.resolver = resolver
        self.settings = settings
        self.report = report
        self.failed_runs: set[str] = set()
        self.slots = Slots(1)
        self.served: ServedAgain | None = None
        """The subject run's network while its calls are re-executed."""

    # Helpers ---------------------------------------------------------------------

    def wants(self, check: str) -> bool:
        return check in self.settings.checks

    def launcher(self, name: str) -> SuiteLauncher:
        return SuiteLauncher(self.settings.work / name)

    def measured(self) -> bool:
        return any(
            i.duration_source == "measured" for i in self.lock.instances.values()
        )

    def exemption(self) -> str | None:
        """Why the run has no bound-partition test, or None (S4 4.8 item 8, 4.14)."""
        if self.measured():
            return MEASURED_EXEMPTION
        if any(i.network for i in self.lock.instances.values()):
            return (
                "an instance with routes has one bound partition, the tightest"
                " (S4 4.14 item 3)"
            )
        return None

    def skip_all(self, check: str, why: str) -> None:
        for subject in self.settings.subjects:
            self.report.add(check, subject, SKIP, why)

    # The suite -------------------------------------------------------------------

    async def run(self) -> None:
        settings, report = self.settings, self.report
        try:
            planned = plan_run(
                self.spec, self.resolver, seed=settings.seed, internal_launchers=True
            )
        except (ValueError, KeyError) as error:
            report.add("run", None, FAIL, f"the run spec cannot be read: {error}")
            return
        if planned.lock is None:
            refusal = "; ".join(str(r) for r in planned.refusals)
            report.add("run", None, FAIL, f"planning refused the run spec: {refusal}")
            return
        self.lock = planned.lock
        if settings.recording_objects:
            self.lock, _ = lock_recordings(
                self.lock,
                lambda run, route, mode: (run, None, settings.recording_objects[route]),
            )
        self.notices = planned.notices
        if settings.network is not None:
            check_pins(self.lock.network, settings.network)
        self.settings = replace(
            settings, credentials=suite_credentials(self.lock, settings.credentials)
        )
        try:
            self.manifests = lock_manifests(self.lock, self.resolver)
        except Refused as error:  # the packages cannot enter the suite's pool
            report.add("run", None, FAIL, f"the components cannot be used: {error}")
            return
        self.policy = run_policy(self.lock, self.manifests)
        try:
            self.containment = plan_containment(
                self.lock,
                self.manifests,
                settings.sandbox,
                settings.work / "containment",
                data_pool=self.resolver.data_pool(),
                network=route_table(
                    self.lock,
                    self.manifests,
                    packages=package_ports(self.lock, self.resolver),
                    models=package_models(self.lock, self.resolver),
                ),
            )
        except Refused as error:  # no level is made here: never a silent downgrade
            report.add("run", None, FAIL, f"containment was refused: {error}")
            return
        unknown = [s for s in settings.subjects if s not in self.lock.instances]
        if unknown:
            report.add("run", None, FAIL, f"the run has no instance {unknown}")
            return
        if (
            self.lock.clock == "logical"
            and not self.lock.network
            and not (
                self.measured()
                or any(
                    group.duration_source == "measured"
                    for group in self.lock.dynamic_instances
                )
                or any(item.network for item in self.lock.instances.values())
            )
        ):
            self.slots = Slots(process_limit())
        processes = sum(
            item.launch.launcher != PEER_LAUNCHER
            for item in self.lock.instances.values()
        ) + sum(
            group.max_instances
            for group in self.lock.dynamic_instances
            if group.launch.launcher != PEER_LAUNCHER
        )
        async with Jobs(self.slots) as jobs:
            declarations = (
                jobs.start(self.declarations) if self.wants("declarations") else None
            )
            baseline = jobs.start(
                partial(self.run_variant, "baseline", ENGINEERING), processes=processes
            )
            if declarations is not None:
                await declarations()
            base = self.report_variant("baseline", await baseline())
        if base is None:
            for check in (
                "bound_invariance",
                "policy_invariance",
                "determinism",
                "non_causal_handles",
                "capture_every_boundary",
                "snapshot_round_trip",
            ):
                if self.wants(check):
                    self.skip_all(check, "the baseline run did not complete")
            self.finish_baseline_checks(failed=True)
            return
        self.unanswered_requests(base)
        self.finish_baseline_checks(failed=False)
        await self.after_baseline(base, processes)

    async def after_baseline(self, base: RunResult, processes: int) -> None:
        expected = signature(base.trajectory)
        exempt = self.exemption()
        async with Jobs(self.slots) as jobs:
            bounds = []
            if self.wants("bound_invariance") and exempt is None:
                modes = (
                    ("smallest", "middle") if self.settings.thorough else ("smallest",)
                )
                for mode in modes:
                    role = f"{mode}-bounds"
                    engineering = replace(ENGINEERING, bounds=mode)
                    bounds.append(
                        (
                            role,
                            jobs.start(
                                partial(self.run_variant, role, engineering),
                                processes=processes,
                            ),
                        )
                    )
            eager = None
            if self.wants("policy_invariance") and not self.measured():
                eager = jobs.start(
                    partial(
                        self.run_variant,
                        "eager-advance",
                        replace(
                            ENGINEERING, eager="threshold", eager_delta=EAGER_DELTA
                        ),
                    ),
                    processes=processes,
                )
            replays = jobs.start(partial(self.replays, base), processes=0)
            if self.wants("bound_invariance") and exempt is not None:
                self.skip_all("bound_invariance", exempt)
            for role, run in bounds:
                self.invariance("bound_invariance", role, expected, await run())
            if eager is not None:
                self.invariance(
                    "policy_invariance", "eager-advance", expected, await eager()
                )
            elif self.wants("policy_invariance"):
                self.skip_all("policy_invariance", MEASURED_EXEMPTION)
            replay_report = await replays()
            self.report.results.extend(replay_report.results)
            self.report.exercise.update(replay_report.exercise)

    # Declarations ----------------------------------------------------------------

    async def declarations(self) -> None:
        work = self.settings.work
        pool = ConformanceHosts(
            lock=self.lock,
            resolver=self.resolver,
            launcher=self.launcher("declarations"),
            spool=spool_directory(work, "declarations-spool"),
            credentials=dict(self.settings.credentials),
            code=work / "declarations-code",
            containment=self.containment,
        )
        objects = work / "declarations-objects"
        objects.mkdir(parents=True, exist_ok=True)
        store = LocalObjectStore(objects)
        pool.attach(store)
        network = None
        try:
            network = await self._replay_network(store, (), "declarations-network")
            for name in self.settings.subjects:
                launch = self.launch_of(name)
                if network is not None:
                    launch = network.launch(launch)
                try:
                    host = await pool.launch(launch)
                except HostFailure as failure:
                    self.report.add("declarations", name, FAIL, text_of(failure))
                    continue
                try:
                    if network is not None:
                        await network.launched(name, host)
                finally:
                    await pool.close(host, "conformance")
                self.report.add("declarations", name, PASS)
        finally:
            try:
                if network is not None:
                    await finish_on_cancel(network.shutdown())
            finally:
                store.close()
                pool.check_code()

    def launch_of(self, name: str) -> Launch:
        policy: InstancePolicy = self.policy.instances[name]
        return Launch(
            name, "conformance", policy.component, policy.config, limits=policy.watchdog
        )

    # Runs ------------------------------------------------------------------------

    async def run_variant(
        self, role: str, engineering: AttemptEngineering
    ) -> RunResult | str:
        """One run, or the reason it could not be run."""
        root = self.settings.work / "runs" / role
        timeout = self.settings.timeout
        try:
            if timeout <= 0:
                raise TimeoutError
            async with asyncio.timeout(timeout):
                return await run_local(
                    self.lock,
                    self.notices,
                    self.resolver,
                    root,
                    run_id=f"conformance-{role}",
                    engineering=engineering,
                    recording_objects=self.settings.recording_objects,
                    options=AttemptOptions(
                        credentials=dict(self.settings.credentials),
                        sandbox=self.settings.sandbox,
                        launcher=self.launcher(f"{role}-attempts"),
                        network_testing=self.settings.network,
                    ),
                )
        except TimeoutError:
            return f"the run took more than {timeout:g} s"
        except Refused as error:
            return f"planning refused the run: {error}"

    def report_variant(self, role: str, result: RunResult | str) -> RunResult | None:
        """Report a run in suite order, attributing failures where possible."""
        if isinstance(result, str):
            self.run_problem(role, None, result)
            return None
        self.report.runs[role] = result.state
        if result.state != "succeeded" or result.hold is not None:
            self.failed_runs.add(role)
            why = result.hold.reason.code if result.hold is not None else result.state
            culprits = self.classify(role, result)
            if not culprits:
                self.run_problem(role, None, f"the run ended as {why}")
            for name in sorted(culprits):
                if not self.report.of("run", name):
                    self.run_problem(role, name, f"the run ended as {why}")
            return None
        return result

    def run_problem(self, role: str, subject: str | None, message: str) -> None:
        self.failed_runs.add(role)
        text = message if role == "baseline" else f"{role}: {message}"
        self.report.add("run", subject, FAIL, text)

    def classify(self, role: str, result: RunResult) -> set[str]:
        """Put each failure of a run into the check that it belongs to; the instances
        that had one. The failures are read from the journal: the framework's own findings
        (a protocol violation) are there as well as the hosts' reports."""
        assert result.root is not None
        found = journal_failures(result.root)
        where = "" if role == "baseline" else f"{role}: "
        for failure in found:
            name = str(failure["instance"])
            klass, message = str(failure["class"]), str(failure["message"])
            code = failure.get("code")
            label = code if code == "recording_miss" else klass
            text = f"{where}{label}: {message}"
            logs = result.logs.get(name) or []
            tail = (logs[-1].stderr.strip().splitlines() or [""])[-1] if logs else ""
            if klass == "component_error" and tail:
                text += f" [{tail[:200]}]"
            kind = message.split(":", 1)[0]
            if (
                klass == "protocol_violation"
                and kind == ViolationKind.OUTPUT_RECEIVER_UNKNOWN.value
            ):
                text += (
                    "\n  fix: omit `to=` for framework injections, or use a receiver"
                    " connected to that output port"
                )
            if klass == "protocol_violation" and kind in LOOKAHEAD_VIOLATIONS:
                self.report.add("lookahead", name, FAIL, text)
            elif klass == "protocol_violation":
                self.report.add("obligations", name, FAIL, text)
            elif klass == "launch_failure" and "differs in" in message:
                if not self.report.of("declarations", name):
                    self.report.add("declarations", name, FAIL, text)
            else:
                self.report.add("run", name, FAIL, text)
        return {str(failure["instance"]) for failure in found}

    def unanswered_requests(self, base: RunResult) -> None:
        """A request of the scenario that reached the subject must get a reply by the
        end of the run (S3 3.4); the requester's ends are the trajectory's outputs."""
        requester = self.settings.requester
        if requester is None:
            return
        outputs = cast(list[dict[str, Any]], base.trajectory.to_json()["outputs"])
        replied = {str(o["reply_to"]) for o in outputs if o["reply_to"] is not None}
        open_requests: list[str] = []
        sent = 0
        for output in outputs:
            if output["sender"] != requester or output["request_id"] is None:
                continue
            sent += 1
            deliveries = [str(d) for d in output["deliveries"]]
            if not deliveries or not all(d in replied for d in deliveries):
                seconds = Fraction(output["position"][0], self.lock.timebase)
                open_requests.append(
                    f"{output['port']} at {format_duration(seconds)} s"
                )
        if sent < self.settings.requests:
            self.report.add(
                "run",
                next(iter(self.settings.subjects), None),
                FAIL,
                f"{self.settings.requests - sent} of the scenario's "
                f"{self.settings.requests} request(s) were never sent: the run ended "
                "first (the component ended the run, or a failure stopped it); "
                "have the component keep running until the last request's time",
            )
        if open_requests:
            self.report.add(
                "run",
                next(iter(self.settings.subjects), None),
                FAIL,
                f"{len(open_requests)} request(s) of the scenario were not answered "
                f"before the end of the run ({', '.join(open_requests)}); give the "
                "component time to reply (a later `end`) or have it reply",
            )

    def finish_baseline_checks(self, *, failed: bool) -> None:
        """`run`, `lookahead` and `obligations` for the instances with no failure."""
        report = self.report
        for name in self.settings.subjects:
            if not report.of("run", name) and not failed:
                report.add("run", name, PASS)
            if self.wants("obligations") and not report.of("obligations", name):
                report.add(
                    "obligations",
                    name,
                    SKIP if failed else PASS,
                    "the run did not complete" if failed else "",
                )
            if self.wants("lookahead") and not report.of("lookahead", name):
                ticks = self.lock.instances[name].lookahead.ticks
                if ticks == 0:
                    report.add("lookahead", name, SKIP, "declares lookahead 0")
                else:
                    report.add(
                        "lookahead",
                        name,
                        SKIP if failed else PASS,
                        "the run did not complete" if failed else "",
                    )

    def invariance(
        self,
        check: str,
        role: str,
        expected: dict[str, object],
        result: RunResult | str,
    ) -> None:
        before = len(self.report.results)
        other = self.report_variant(role, result)
        if other is None:
            # The run failed where the baseline did not: the failure's own check
            # has the message; this check fails for the instances that failed.
            culprits = {r.subject for r in self.report.results[before:] if r.subject}
            for name in self.settings.subjects:
                self.report.add(
                    check,
                    name,
                    FAIL if name in culprits or not culprits else SKIP,
                    f"the run under {role} did not complete"
                    if name in culprits or not culprits
                    else f"the run under {role} did not complete (see the other instance)",
                )
            return
        actual = signature(other.trajectory)
        if canonical_bytes(expected) == canonical_bytes(actual):
            for name in self.settings.subjects:
                self.report.add(check, name, PASS)
            return
        left, right = instance_signatures(expected), instance_signatures(actual)
        empty = empty_signature()
        differences = {
            name: first_difference(left.get(name, empty), right.get(name, empty))
            for name in left.keys() | right.keys()
        }
        # If all instance records agree, the run end can still differ in its own
        # right. Otherwise compare the instances on the records that describe them.
        end = ("end", "", expected["end"], actual["end"])
        end_only = canonical_bytes(expected["end"]) != canonical_bytes(
            actual["end"]
        ) and not any(differences.values())
        left_deliveries, right_deliveries = deliveries(expected), deliveries(actual)
        for name in self.settings.subjects:
            difference = end if end_only else differences.get(name)
            policy = self.policy.instances.get(name)
            if difference is None:
                self.report.add(check, name, PASS)
            elif policy is not None and not policy.deterministic and not end_only:
                self.report.add(
                    check,
                    name,
                    SKIP,
                    "the component declares deterministic: false; "
                    "its results are not a function of its inputs",
                )
            elif changed_upstream(difference, left_deliveries, right_deliveries):
                self.report.add(
                    check,
                    name,
                    SKIP,
                    f"under {role}, inputs differ after an upstream output changed",
                )
            else:
                self.report.add(
                    check, name, FAIL, f"under {role}, {describe(difference)}"
                )

    # Re-execution of the journal ---------------------------------------------------

    async def _replay_network(
        self,
        objects: ObjectStore,
        records: Sequence[tuple[str, Mapping[str, object]]],
        directory: str,
    ) -> ServedAgain | None:
        # Listeners and the mediator CA are part of the admitted launch even for
        # hello alone or a run that made no requests. Neither case may go live.
        if not any(
            self.lock.instances[name].network for name in self.settings.subjects
        ):
            return None
        starting = asyncio.create_task(
            served_again(
                self.lock,
                self.manifests,
                scheduler_spec(self.lock, self.manifests),
                records,
                objects,
                self.settings.credentials,
                self.settings.work / directory,
                self.resolver.data_pool(),
                package_ports(self.lock, self.resolver),
                package_models(self.lock, self.resolver),
            )
        )
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            (network,) = await asyncio.gather(starting, return_exceptions=True)
            if isinstance(network, ServedAgain):
                await finish_on_cancel(network.shutdown())
            raise

    def exercised(self, journal: dict[str, Script]) -> dict[str, Exercise]:
        """What the baseline journal shows of each subject: calls, inputs and outputs per port, requests."""
        result: dict[str, Exercise] = {}
        for name, script in journal.items():
            manifest = self.manifests[self.lock.instances[name].component.manifest]
            inputs = dict.fromkeys(
                (p.name for p in manifest.ports if p.direction == "in"), 0
            )
            outputs = dict.fromkeys(
                (p.name for p in manifest.ports if p.direction == "out"), 0
            )
            request_ports = {p.name for p in manifest.ports if p.role == "request"}
            requests = 0
            for step in script.steps:
                if isinstance(step, Replay):
                    for item in step.request.inputs:
                        inputs[item.port] += 1
                        requests += int(item.port in request_ports)
                    for output in step.expected.outputs:
                        outputs[output.port] += 1
                        requests += int(output.request_id is not None)
            result[name] = Exercise(script.calls, inputs, outputs, requests)
        return result

    async def replays(self, base: RunResult) -> ComponentReport:
        report = ComponentReport(self.settings.subjects)
        wanted = [
            c
            for c in (
                "determinism",
                "non_causal_handles",
                "capture_every_boundary",
                "snapshot_round_trip",
            )
            if self.wants(c)
        ]
        root = base.root
        assert root is not None
        with contextlib.closing(RunStore(root / STORE)) as store:
            try:
                journal = scripts(store, self.settings.subjects)
            except Exception as error:  # noqa: BLE001
                for check in wanted:
                    for name in self.settings.subjects:
                        report.add(
                            check,
                            name,
                            SKIP,
                            f"the journal cannot be replayed: {error}",
                        )
                return report
            report.exercise.update(self.exercised(journal))
            if not wanted:
                return report
            objects = store.storage.objects
            plain = self.pool(objects, "replay", Variant())
            varied = self.pool(objects, "handles", VARIED)
            records = [
                (attempt, record.payload)
                for attempt, _ in store.attempts()
                for _, record in store.iterate(attempt, only={NETWORK})
            ]
            network = self.served = await self._replay_network(
                store.storage.objects, records, "replay-network"
            )
            try:
                for name in self.settings.subjects:
                    policy = self.policy.instances[name]
                    launch = self.launch_of(name)
                    script = journal[name]
                    async with Jobs(self.slots) as jobs:
                        await self.subject_replays(
                            name,
                            policy,
                            launch,
                            script,
                            plain,
                            varied,
                            wanted,
                            report,
                            jobs,
                        )
            finally:
                try:
                    if network is not None:
                        self.served = None
                        await finish_on_cancel(network.shutdown())
                finally:
                    plain.check_code()
                    varied.check_code()
        return report

    def execution(
        self, pool: ConformanceHosts, launch: Launch, script: Script
    ) -> Execution:
        """A re-execution of `script`, served the subject run's network."""
        return Execution(pool, launch, script, self.served)

    def pool(
        self,
        objects: ObjectStore,
        role: str,
        variant: Variant,
        *,
        work: Path | None = None,
    ) -> ConformanceHosts:
        credentials = {
            slot: (value if not variant.varied else value + "-other")
            for slot, value in self.settings.credentials.items()
        }
        work = self.settings.work if work is None else work
        pool = ConformanceHosts(
            lock=self.lock,
            resolver=self.resolver,
            launcher=SuiteLauncher(work / f"{role}-attempts"),
            spool=spool_directory(work, f"{role}-spool"),
            credentials=credentials,
            variant=variant,
            code=work / f"{role}-code",
            containment=self.containment,
        )
        pool.attach(objects)
        return pool

    @contextlib.contextmanager
    def replay_pool(
        self, plain: ConformanceHosts, role: str, *, independent: bool = True
    ) -> Iterator[ConformanceHosts]:
        # Concurrent launches of the same instance need separate mutable pool state
        # and code trees. The immutable objects they cite can share the object store.
        if self.slots.limit == 1 or not independent:
            yield plain
            return
        assert plain.objects is not None
        with tempfile.TemporaryDirectory(
            prefix=f".{role}-", dir=self.settings.work
        ) as directory:
            pool = self.pool(plain.objects, role, plain.variant, work=Path(directory))
            try:
                yield pool
            finally:
                pool.check_code()

    async def subject_replays(
        self,
        name: str,
        policy: InstancePolicy,
        launch: Launch,
        script: object,
        plain: ConformanceHosts,
        varied: ConformanceHosts,
        wanted: Sequence[str],
        report: ComponentReport,
        jobs: Jobs,
    ) -> None:
        assert isinstance(script, Script)
        add = report.add
        deterministic = policy.deterministic
        snapshot = policy.snapshot
        scenario_deterministic = self.settings.deterministic
        if script.calls == 0:
            for check in ("determinism", "non_causal_handles", "snapshot_round_trip"):
                if check in wanted:
                    add(check, name, SKIP, "the component was never called")
        # The scenario's `deterministic` claims determinism for its own run, whatever
        # the class claims: the determinism check then runs for this scenario, and the
        # manifest is unchanged.
        if (
            not deterministic
            and not scenario_deterministic
            and "determinism" in wanted
            and script.calls
        ):
            add(
                "determinism",
                name,
                SKIP,
                "the component declares deterministic: false, and the scenario "
                "does not say deterministic",
            )
        compare = deterministic or scenario_deterministic
        round_trip = "snapshot_round_trip" in wanted and script.calls
        replay = (
            jobs.start(lambda: self.execution(plain, launch, script).run())
            if compare and script.calls and "determinism" in wanted
            else None
        )
        handles = (
            jobs.start(
                lambda: self.execution(varied, launch, script).run(
                    capture=snapshot, compare=deterministic
                )
            )
            if "non_causal_handles" in wanted
            and script.calls
            and (deterministic or snapshot)
            else None
        )

        async def capture() -> Outcome:
            with self.replay_pool(
                plain, "capture", independent=replay is not None
            ) as pool:
                return await self.execution(pool, launch, script).run(
                    capture=True, compare=compare
                )

        captures = (
            jobs.start(capture)
            if snapshot and ("capture_every_boundary" in wanted or round_trip)
            else None
        )
        # The journal re-executed without captures, once it has been.
        replayed: Outcome | None = None
        if replay is not None:
            replayed = await replay()
            self.verdict(
                report,
                "determinism",
                name,
                replayed.problem,
                "re-executing the journal",
            )

        async def without_captures() -> Outcome:
            """The journal re-executed without captures: whether the results differ
            because of the captures or without them."""
            nonlocal replayed
            if replayed is None:
                replayed = await self.replay_without_captures(
                    plain, launch, script, captures is not None
                )
            return replayed

        # The same with other handles: the results of a deterministic component, and the
        # captures of a component with snapshots (they hold no handle).
        if "non_causal_handles" in wanted and script.calls:
            if handles is None:
                add(
                    "non_causal_handles",
                    name,
                    SKIP,
                    "the component declares deterministic: false and snapshot: false",
                )
            else:
                outcome = await handles()
                if (
                    snapshot
                    and outcome.problem is not None
                    and outcome.capture_problem is None
                    and outcome.leak is None
                    and (await without_captures()).problem is None
                    and (
                        await self.replay_without_captures(
                            varied, launch, script, False, compare=deterministic
                        )
                    ).problem
                    is None
                ):
                    # The captures changed the results, not the handles: that is
                    # `capture_every_boundary`'s to report.
                    add(
                        "non_causal_handles",
                        name,
                        SKIP,
                        "the captures changed the component's results, so the "
                        "handles could not be compared (see capture_every_boundary)",
                    )
                else:
                    self.verdict(
                        report,
                        "non_causal_handles",
                        name,
                        outcome.problem
                        or (
                            f"a capture failed, so the calls after it were not "
                            f"compared: {outcome.capture_problem}"
                            if outcome.capture_problem is not None
                            else None
                        )
                        or outcome.leak,
                        "with other handles",
                    )
        # Capture at every boundary, and a restore from each.
        if not snapshot:
            for check in ("capture_every_boundary", "snapshot_round_trip"):
                if check in wanted:
                    add(check, name, SKIP, "the component declares snapshot: false")
            return
        if captures is None:
            return
        captured = await captures()
        exercise = report.exercise[name]
        exercise.boundaries = len(captured.boundaries)
        exercise.unchanged = exercise.boundaries > 1 and all(
            entries_difference(first.entries, second.entries) is None
            and first.directories == second.directories
            for first, second in zip(
                captured.boundaries, captured.boundaries[1:], strict=False
            )
        )
        expected = len(script.steps)
        # The results differ with captures and agree without them: the captures
        # changed the component's later behaviour (a capture with a side effect).
        changed_by_capture = (
            compare
            and captured.problem is not None
            and captured.capture_problem is None
            and (await without_captures()).problem is None
        )
        if "capture_every_boundary" in wanted:
            if changed_by_capture:
                add(
                    "capture_every_boundary",
                    name,
                    FAIL,
                    "capturing changed the component's later results: with a capture "
                    f"at every boundary, {captured.problem}, and without captures the "
                    "journal is reproduced; a capture must have no side effects",
                )
            elif captured.capture_problem is not None:
                add(
                    "capture_every_boundary",
                    name,
                    FAIL,
                    f"after {len(captured.boundaries)} of {expected} boundaries: "
                    f"{captured.capture_problem}",
                )
            elif len(captured.boundaries) == expected:
                add("capture_every_boundary", name, PASS, f"{expected} boundaries")
            else:
                add(
                    "capture_every_boundary",
                    name,
                    SKIP,
                    f"the run of the journal stopped after {len(captured.boundaries)} "
                    f"of {expected} boundaries: {captured.problem}",
                )
        if round_trip:
            if changed_by_capture:
                add(
                    "snapshot_round_trip",
                    name,
                    SKIP,
                    "no capture to restore from: capturing changed the component's "
                    "results (see capture_every_boundary)",
                )
                return
            if (
                captured.problem is not None
                and scenario_deterministic
                and not deterministic
            ):
                # Declared reproducible (scenario or option), and it was not.
                add(
                    "snapshot_round_trip",
                    name,
                    FAIL,
                    "deterministic was declared (the scenario's `deterministic: true`), but "
                    "re-executing the journal "
                    f"did not reproduce it: {captured.problem}",
                )
                return
            if (
                captured.capture_problem is not None
                and "capture_every_boundary" not in wanted
            ):
                # Nothing else reports it: a capture that fails (state that cannot be
                # captured, such as one list reached from two places) is a failure.
                add(
                    "snapshot_round_trip",
                    name,
                    FAIL,
                    f"the first capture failed: {captured.capture_problem}",
                )
                return
            if captured.problem is not None or captured.capture_problem is not None:
                add(
                    "snapshot_round_trip",
                    name,
                    SKIP,
                    "no complete capture to restore from: "
                    f"{captured.problem or captured.capture_problem}",
                )
                return
            # Always: a capture of the restored host equals the capture it was
            # restored from. Continuing as the original did needs the journal to be
            # reproducible: deterministic, or the scenario says deterministic.
            problem = await self.restore_boundaries(
                plain, launch, script, captured.boundaries, rest=compare
            )
            self.verdict(report, "snapshot_round_trip", name, problem, "")

    async def replay_without_captures(
        self,
        pool: ConformanceHosts,
        launch: Launch,
        script: Script,
        separate: bool,
        *,
        compare: bool = True,
    ) -> Outcome:
        async with self.slots.reserve(1):
            with self.replay_pool(
                pool, "replay-without-captures", independent=separate
            ) as other:
                return await self.execution(other, launch, script).run(compare=compare)

    async def restore_boundaries(
        self,
        plain: ConformanceHosts,
        launch: Launch,
        script: Script,
        boundaries: list[Boundary],
        *,
        rest: bool,
    ) -> str | None:
        async def restore(boundary: Boundary) -> Outcome:
            with self.replay_pool(plain, f"restore-{boundary.index}") as pool:
                return await self.execution(pool, launch, script).from_boundary(
                    boundary, rest=rest
                )

        points = self.restore_points(boundaries)
        limit = self.slots.limit
        for offset in range(0, len(points), limit):
            async with Jobs(self.slots) as jobs:
                pending = [
                    (boundary, jobs.start(partial(restore, boundary)))
                    for boundary in points[offset : offset + limit]
                ]
                for boundary, outcome in pending:
                    if (problem := (await outcome()).problem) is not None:
                        return f"restored after call {boundary.index}: {problem}"
        return None

    def restore_points(self, boundaries: list[Boundary]) -> list[Boundary]:
        """Evenly spread boundaries, always the first and the last."""
        limit = max(2, self.settings.restore_points)
        if len(boundaries) <= limit:
            return boundaries
        picks = {round(i * (len(boundaries) - 1) / (limit - 1)) for i in range(limit)}
        return [boundaries[i] for i in sorted(picks)]

    def verdict(
        self,
        report: ComponentReport,
        check: str,
        name: str,
        problem: str | None,
        what: str,
    ) -> None:
        if problem is None:
            report.add(check, name, PASS)
        else:
            report.add(check, name, FAIL, f"{what}: {problem}" if what else problem)


async def with_work_directory[T](
    work: Path | None, job: Callable[[Path], Awaitable[T]]
) -> T:
    """Run `job` in `work`, or in a temporary directory that is removed afterwards."""
    if work is not None:
        work.mkdir(parents=True, exist_ok=True)
        return await job(work)
    with tempfile.TemporaryDirectory(prefix="awere-component-") as directory:
        return await job(Path(directory))
