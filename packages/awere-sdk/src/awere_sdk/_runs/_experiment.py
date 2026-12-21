"""`Experiment`, `RunPath` and their readers (`awere_sdk.runs`).

One method per `awere` command. Each builds the argument vector, runs the command and
returns the decoded document; the layer adds no semantics.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal, Self, TypedDict, Unpack

from awere_sdk._authoring.framework import Awere
from awere_sdk._runs import _process, cli_1
from awere_sdk._runs._live import LiveAttempt
from awere_sdk.canonical import JsonValue

type Spec = os.PathLike[str] | str | Mapping[str, JsonValue]
"""A run spec name, JSON file path, or document."""
type Changes = (
    os.PathLike[str] | str | Mapping[str, JsonValue] | Sequence[Mapping[str, JsonValue]]
)
"""A change-set name, file path, document or sequence of changes."""
type RunRef = str | cli_1.RunResult
"""A run selector (S11 11.2 item 2), or the result of a run."""


class _PlanOptions(TypedDict, total=False):
    credentials: Mapping[str, str] | None
    views: str | None
    backend: str | None
    allow_no_sandbox: bool
    allow_path: Sequence[os.PathLike[str] | str]
    allow_environment_mismatch: bool
    accept_probe_failure: Sequence[str] | None


KEY_VARIABLE = "AWERE_SDK_KEY"
SOURCE_KEY_VARIABLE = "AWERE_SDK_SOURCE_KEY"
"""The variables that carry keys to the child. A key is a value, not a variable name,
for this layer: it travels in the environment and never in the argument vector."""


def run_id(run: RunRef) -> str:
    return run if isinstance(run, str) else run.run_id


class _Call:
    """The pieces of one command line: its arguments and the environment it needs."""

    def __init__(self, *words: str) -> None:
        self.words: list[str] = [*words]
        self.env: dict[str, str] = {}
        self.descriptors: tuple[int, ...] = ()

    def option(self, flag: str, value: object | None) -> None:
        if value is not None:
            self.words += [flag, str(value)]

    def flag(self, flag: str, on: bool) -> None:
        if on:
            self.words.append(flag)

    def key(self, key: str | None, *, source: bool = False) -> None:
        if key is not None:
            variable = SOURCE_KEY_VARIABLE if source else KEY_VARIABLE
            self.env[variable] = key
            self.words += ["--source-key" if source else "--key", variable]

    def credentials(self, credentials: Mapping[str, str] | None) -> None:
        for index, (identifier, value) in enumerate((credentials or {}).items()):
            variable = f"AWERE_SDK_CREDENTIAL_{index}"
            self.env[variable] = value
            self.option("--credential", f"{identifier}={variable}")


def _in_memory(value: Changes | None) -> bool:
    return value is not None and not isinstance(value, (str, os.PathLike))


def _plan_input_descriptor() -> int:
    create = getattr(os, "memfd_create", None)
    if create is not None:
        return create("awere-plan")

    # Python builds with older Linux headers can omit the wrapper.
    import ctypes

    create_memfd = ctypes.CDLL(None, use_errno=True).memfd_create
    descriptor = create_memfd(b"awere-plan", 1)  # MFD_CLOEXEC
    if descriptor < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return descriptor


@contextmanager
def _json_file(
    value: os.PathLike[str] | str | Mapping[str, JsonValue] | Sequence[Mapping],
    base: os.PathLike[str] | str | None,
    *,
    descriptors: list[int] | None = None,
) -> Iterator[str]:
    """Use a path as given, or write a document in a fresh temporary directory.
    With `base`, make the document-relative paths of S11 11.2 item 5 absolute
    before writing. Without it, only absolute paths make sense in the document.
    Plans pass anonymous inputs in memory through a descriptor."""
    if isinstance(value, (str, os.PathLike)):
        argument = os.fspath(value)
        if (
            not isinstance(value, str)
            and "/" not in argument
            and not argument.endswith(".json")
        ):
            argument = "./" + argument
        yield argument
        return
    # Rebase a private copy without changing the caller's document.
    document = deepcopy(dict(value)) if isinstance(value, Mapping) else deepcopy(value)
    if base is not None and isinstance(document, dict):
        directory = Path(base).absolute()
        if document.get("format") == "awere.run-spec":
            components = document.get("components")
            if isinstance(components, dict):
                for component in components.values():
                    if isinstance(component, dict):
                        path = component.get("path")
                        if isinstance(path, str):
                            component["path"] = str(directory / path)
        elif document.get("format") == "awere.change-set":
            changes = document.get("changes")
            if isinstance(changes, list):
                for change in changes:
                    if not isinstance(change, dict) or change.get("kind") != "rebind":
                        continue
                    component = change.get("component")
                    if isinstance(component, str) and not component.startswith(
                        "sha256:"
                    ):
                        change["component"] = str(directory / component)
    if descriptors is not None:
        descriptor = _plan_input_descriptor()
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(document, stream, sort_keys=True)
            stream.flush()
            descriptors.append(descriptor)
            yield f"/proc/self/fd/{descriptor}"
        return
    with tempfile.TemporaryDirectory(prefix="awere-sdk-") as temporary:
        path = Path(temporary) / "document.json"
        path.write_text(json.dumps(document, sort_keys=True), encoding="utf-8")
        yield str(path)


class _Command:
    """What `Experiment` and `RunPath` share: finding `awere` and running it."""

    def __init__(self, awere: str | Sequence[str] | None) -> None:
        self._awere_option = awere
        self._awere: Awere | None = None

    @property
    def awere(self) -> tuple[str, ...]:
        """The argument vector for the matching AWERE command.

        Command discovery runs on first access.

        Raises:
            Refused: If the command is unavailable or incompatible.
        """
        return self._command().command

    def _command(self) -> Awere:
        if self._awere is None:
            self._awere = _process.command_of(self._awere_option)
        return self._awere

    def _run(self, call: _Call, expected: str) -> Any:
        return _process.call(
            self._command(),
            call.words,
            expected=expected,
            env=call.env,
            descriptors=call.descriptors,
        )

    def _lines(self, call: _Call, expected: str) -> Iterator[Any]:
        return _process.lines(
            self._command(), call.words, expected=expected, env=call.env
        )


class _Reader(_Command):
    """The `read` commands, for a run of an experiment or for a path."""

    def _target(self, run: RunRef | None, *rest: str) -> list[str]:
        raise NotImplementedError

    def _read(
        self,
        what: str,
        run: RunRef | None,
        *rest: str,
        key: str | None,
        expect_root: str | None,
        flags: Sequence[str] = (),
    ) -> _Call:
        call = _Call("read", what, *self._target(run, *rest), *flags)
        call.key(key)
        call.option("--expect-root", expect_root)
        return call

    def _spec(
        self,
        run: RunRef | None,
        attempt: int | None,
        key: str | None,
        expect_root: str | None,
    ) -> cli_1.Input:
        call = self._read("spec", run, key=key, expect_root=expect_root)
        call.option("--attempt", attempt)
        return self._run(call, "awere.cli.input")

    def _summary(
        self, run: RunRef | None, key: str | None, expect_root: str | None
    ) -> cli_1.Summary:
        call = self._read("summary", run, key=key, expect_root=expect_root)
        return self._run(call, "awere.cli.summary")

    def _checkpoints(
        self, run: RunRef | None, key: str | None, expect_root: str | None
    ) -> cli_1.Checkpoints:
        call = self._read("checkpoints", run, key=key, expect_root=expect_root)
        return self._run(call, "awere.cli.checkpoints")

    def _checkpoint(
        self,
        run: RunRef | None,
        checkpoint: str,
        key: str | None,
        expect_root: str | None,
    ) -> cli_1.CheckpointView:
        call = self._read(
            "checkpoints", run, checkpoint, key=key, expect_root=expect_root
        )
        return self._run(call, "awere.cli.checkpoint")

    def _trajectory(
        self,
        run: RunRef | None,
        batches: bool,
        lineage: bool,
        key: str | None,
        expect_root: str | None,
    ) -> Iterator[cli_1.TrajectoryLine]:
        flags = [
            *(["--batches"] if batches else []),
            *(["--lineage"] if lineage else []),
        ]
        call = self._read(
            "trajectory", run, key=key, expect_root=expect_root, flags=flags
        )
        return self._lines(call, "awere.cli.trajectory")

    def _trajectory_digest(
        self,
        run: RunRef | None,
        lineage: bool,
        key: str | None,
        expect_root: str | None,
    ) -> cli_1.TrajectoryDigest:
        flags = ["--digest", *(["--lineage"] if lineage else [])]
        call = self._read(
            "trajectory", run, key=key, expect_root=expect_root, flags=flags
        )
        # With `--digest` the trajectory stream contains one document.
        return _process.call(
            self._command(),
            call.words,
            expected="awere.cli.trajectory-digest",
            env=call.env,
            stream=True,
        )

    def _records(
        self, run: RunRef | None, key: str | None, expect_root: str | None
    ) -> Iterator[cli_1.RecordLine]:
        call = self._read("records", run, key=key, expect_root=expect_root)
        return self._lines(call, "awere.cli.record")

    def _evidence(
        self, run: RunRef | None, key: str | None, expect_root: str | None
    ) -> Iterator[cli_1.EvidenceLine]:
        call = self._read("evidence", run, key=key, expect_root=expect_root)
        return self._lines(call, "awere.cli.evidence")

    def _object(
        self,
        run: RunRef | None,
        digest: str,
        out: os.PathLike[str] | str,
        key: str | None,
        expect_root: str | None,
    ) -> cli_1.ObjectWritten:
        call = self._read(
            "object",
            run,
            digest,
            key=key,
            expect_root=expect_root,
            flags=["--out", os.fspath(out)],
        )
        return self._run(call, "awere.cli.object")

    def _object_bytes(
        self,
        run: RunRef | None,
        digest: str,
        key: str | None,
        expect_root: str | None,
    ) -> bytes:
        directory = Path(tempfile.mkdtemp(prefix="awere-sdk-object-"))
        try:
            target = directory / "object"
            self._object(run, digest, target, key, expect_root)
            return target.read_bytes()
        finally:
            shutil.rmtree(directory, ignore_errors=True)


class RunPath(_Reader):
    """Read a run directory, run export or checkpoint file.

    Args:
        path: Path to inspect.
        awere: Command line or argument vector for the matching AWERE release. Defaults
            to the executable beside the current interpreter, then to PATH.
    """

    def __init__(
        self,
        path: os.PathLike[str] | str,
        *,
        awere: str | Sequence[str] | None = None,
    ) -> None:
        super().__init__(awere)
        self.path = Path(path)

    def _target(self, run: RunRef | None, *rest: str) -> list[str]:
        return [*rest, "--path", str(self.path)]

    def read_spec(
        self,
        *,
        attempt: int | None = None,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.Input:
        """Read the original input of attempt N, or the first input by default."""
        return self._spec(None, attempt, key, expect_root)

    def read_summary(
        self, *, key: str | None = None, expect_root: str | None = None
    ) -> cli_1.Summary:
        """Read the run summary.

        Args:
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            Run metadata, attempts and checkpoint information.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._summary(None, key, expect_root)

    def read_checkpoints(
        self, *, key: str | None = None, expect_root: str | None = None
    ) -> cli_1.Checkpoints:
        """List the available checkpoints.

        Args:
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            Checkpoint entries and their capture positions.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._checkpoints(None, key, expect_root)

    def read_checkpoint(
        self,
        checkpoint: str,
        *,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.CheckpointView:
        """Inspect one checkpoint.

        Args:
            checkpoint: Checkpoint name or digest.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The checkpoint and its captured component entries.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._checkpoint(None, checkpoint, key, expect_root)

    def read_trajectory(
        self,
        *,
        batches: bool = False,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> Iterator[cli_1.TrajectoryLine]:
        """Stream trajectory records in order.

        Closing the iterator ends the command.

        Args:
            batches: Include batch records in the trajectory.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Yields:
            One decoded trajectory record per line.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._trajectory(None, batches, False, key, expect_root)

    def read_trajectory_digest(
        self, *, key: str | None = None, expect_root: str | None = None
    ) -> cli_1.TrajectoryDigest:
        """Read the trajectory digest.

        Args:
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The digest document for the selected trajectory.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._trajectory_digest(None, False, key, expect_root)

    def read_records(
        self, *, key: str | None = None, expect_root: str | None = None
    ) -> Iterator[cli_1.RecordLine]:
        """Stream the run’s journal records.

        Closing the iterator ends the command.

        Args:
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Yields:
            One decoded journal record per line.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._records(None, key, expect_root)

    def read_evidence(
        self, *, key: str | None = None, expect_root: str | None = None
    ) -> Iterator[cli_1.EvidenceLine]:
        """Stream the evidence recorded by the run.

        Closing the iterator ends the command.

        Args:
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Yields:
            One decoded evidence record per line.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._evidence(None, key, expect_root)

    def read_object(
        self,
        digest: str,
        *,
        out: os.PathLike[str] | str,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.ObjectWritten:
        """Write a stored object to a file.

        Args:
            digest: Content digest in `sha256:<hex>` form.
            out: Destination file for the object bytes.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The digest, file path and size of the written object.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._object(None, digest, out, key, expect_root)

    def object_bytes(
        self,
        digest: str,
        *,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> bytes:
        """Read a stored object into memory.

        Args:
            digest: Content digest in `sha256:<hex>` form.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The raw contents of the object.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._object_bytes(None, digest, key, expect_root)


class Experiment(_Reader):
    """Work with an AWERE experiment through its command line.

    A run outcome is reported in its result state. Keys and credentials
    are passed in the child environment.

    Args:
        path: Experiment directory.
        awere: Command line or argument vector for the matching AWERE release. Defaults
            to the executable beside the current interpreter, then to PATH.
        views: Default view policy for run commands: `all`, `off` or `sync=K`.
        backend: Default containment backend for run commands.
        allow_environment_mismatch: Allow image-declaring components to run at debug containment.
        accept_probe_failure: Named probe failures to accept.

    Examples:
        ```python
        from awere_sdk.runs import Experiment

        exp = Experiment.init("study")
        exp.install("build")
        result = exp.run("run-spec.json")
        assert result.state == "succeeded"
        ```
    """

    def __init__(
        self,
        path: os.PathLike[str] | str,
        *,
        awere: str | Sequence[str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> None:
        super().__init__(awere)
        self.path = Path(path)
        self.views = views
        """The `--views` of a run command that gives none (`all`, `off`, `sync=K`)."""
        self.backend = backend
        """The `--backend` of a run command that gives none."""
        self.allow_environment_mismatch = allow_environment_mismatch
        """Whether a run command that gives none passes `--allow-environment-mismatch`,
        to run a component that declares an image at `debug`."""
        self.accept_probe_failure = tuple(accept_probe_failure or ())
        """The named probe failures accepted by default for run commands."""
        self.initialized: cli_1.Initialized | None = None
        """The document of `Experiment.init`, for an experiment that it made."""

    @classmethod
    def init(
        cls,
        path: os.PathLike[str] | str,
        *,
        name: str | None = None,
        description: str | None = None,
        from_export: os.PathLike[str] | str | None = None,
        trusted: bool = False,
        protect_data: bool = False,
        key: str | None = None,
        source_key: str | None = None,
        expect_root: str | None = None,
        awere: str | Sequence[str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> Self:
        """Initialize an experiment directory.

        Args:
            path: Directory to initialize.
            name: Optional experiment name.
            description: Optional description of the experiment.
            from_export: Optional experiment export to import.
            trusted: Treat the loaded experiment as your own. Use for your own export or one you trust.
            protect_data: Enable project data protection.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            source_key: Opening key for source run archives when loading an export.
            expect_root: Expected content root to verify when opening an export.
            awere: Command line or argument vector for the matching AWERE release. Defaults
                to the executable beside the current interpreter, then to PATH.
            views: Default view policy for run commands: `all`, `off` or `sync=K`.
            backend: Default containment backend for run commands.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.

        Returns:
            An experiment whose `initialized` field holds the response document.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        experiment = cls(
            path,
            awere=awere,
            views=views,
            backend=backend,
            allow_environment_mismatch=allow_environment_mismatch,
            accept_probe_failure=accept_probe_failure,
        )
        call = _Call("init", str(experiment.path))
        call.option("--from", None if from_export is None else os.fspath(from_export))
        call.flag("--trusted", trusted)
        call.option("--name", name)
        call.option("--description", description)
        call.flag("--protect-data", protect_data)
        call.key(key)
        call.key(source_key, source=True)
        call.option("--expect-root", expect_root)
        experiment.initialized = experiment._run(call, "awere.cli.init")
        return experiment

    def _call(self, *words: str) -> _Call:
        call = _Call(*words)
        call.words += ["--experiment", str(self.path)]
        return call

    def _target(self, run: RunRef | None, *rest: str) -> list[str]:
        assert run is not None
        return [run_id(run), *rest, "--experiment", str(self.path)]

    # The commands that put things in the experiment -------------------------------

    def install(self, package: os.PathLike[str] | str) -> cli_1.Installed:
        """Install a packed release or component package in the experiment.

        Args:
            package: Path to the packed release or component package.

        Returns:
            The installed release or package and its placement result.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call("install", os.fspath(package))
        return self._run(call, "awere.cli.install")

    def _add_named(
        self,
        group: str,
        name: str,
        file: Spec | None,
        source: RunRef | None,
        attempt: int | None,
        key: str | None,
    ) -> cli_1.Specs:
        with ExitStack() as stack:
            path = [] if file is None else [stack.enter_context(_json_file(file, None))]
            call = self._call("add", group, name, *path)
            call.option("--from-run", None if source is None else run_id(source))
            call.option("--attempt", attempt)
            call.key(key)
            return self._run(call, "awere.cli.specs")

    def _remove_named(
        self, group: str, name: str, kind: Literal["run_spec", "change_set"]
    ) -> cli_1.Specs:
        result: cli_1.Removed = self._run(
            self._call("remove", group, name), "awere.cli.remove"
        )
        (item,) = result.items
        if not result.deleted or item.digest is None:
            raise _process.AwereError(
                "awere did not return the removed document's digest"
            )
        return cli_1.Specs(
            format="awere.cli.specs",
            version=1,
            kind=kind,
            documents=(cli_1.NamedDocument(name=item.name, digest=item.digest),),
        )

    def add_spec(
        self,
        name: str,
        file: Spec | None = None,
        *,
        from_run: RunRef | None = None,
        key: str | None = None,
    ) -> cli_1.Specs:
        """Save a spec file or document, or recover the authored spec of a run's first attempt."""
        return self._add_named("spec", name, file, from_run, None, key)

    def list_specs(self) -> cli_1.Specs:
        """List names and digests of the saved run specs."""
        return self._run(self._call("list", "specs"), "awere.cli.specs")

    def show_spec(self, name: str) -> cli_1.Specs:
        """Read the original text and digest of a named run spec."""
        return self._run(self._call("show", "spec", name), "awere.cli.specs")

    def remove_spec(self, name: str) -> cli_1.Specs:
        """Remove a named run spec and return its digest."""
        return self._remove_named("spec", name, "run_spec")

    def add_change(
        self,
        name: str,
        file: Spec | None = None,
        *,
        from_run: RunRef | None = None,
        attempt: int | None = None,
        key: str | None = None,
    ) -> cli_1.Specs:
        """Save a change-set file or document, or recover the changes of a run's selected attempt."""
        return self._add_named("change", name, file, from_run, attempt, key)

    def list_changes(self) -> cli_1.Specs:
        """List names and digests of the saved change sets."""
        return self._run(self._call("list", "changes"), "awere.cli.specs")

    def show_change(self, name: str) -> cli_1.Specs:
        """Read the original text and digest of a named change set."""
        return self._run(self._call("show", "change", name), "awere.cli.specs")

    def remove_change(self, name: str) -> cli_1.Specs:
        """Remove a named change set and return its digest."""
        return self._remove_named("change", name, "change_set")

    def import_file(
        self,
        file: os.PathLike[str] | str,
        *,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.Imported:
        """Import a run export or checkpoint file into the experiment’s sources.

        Args:
            file: Path to the run export or checkpoint file.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            Source location and whether it was added.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call("import", os.fspath(file))
        call.key(key)
        call.option("--expect-root", expect_root)
        return self._run(call, "awere.cli.import")

    def list_runs(self) -> cli_1.Listing:
        """List the runs and sources in the experiment.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._run(self._call("list", "runs"), "awere.cli.list")

    def list_schemas(self) -> cli_1.Schemas:
        """List the experiment’s installed schema documents.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._run(self._call("list", "schemas"), "awere.cli.schemas")

    def show_schema(self, selector: str) -> cli_1.SchemaDocument:
        """Read one installed schema and its digest.

        Args:
            selector: Schema ID@VERSION, or an ID with exactly one installed version.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._run(
            self._call("show", "schema", selector), "awere.cli.schema-document"
        )

    def gc(self, *, confirm: bool = False) -> cli_1.Garbage:
        """Inspect or remove unreferenced experiment data.

        Args:
            confirm: Delete unreferenced data. The default reports what can be removed.

        Returns:
            The affected data and whether it was deleted.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call("gc")
        call.flag("--confirm", confirm)
        return self._run(call, "awere.cli.gc")

    # Plans and runs ----------------------------------------------------------------

    def _plan(self, call: _Call, descriptors: Sequence[int] = ()) -> cli_1.Plan:
        call.flag("--plan", True)
        call.descriptors = tuple(descriptors)
        return self._run(call, "awere.cli.plan")

    def plan(
        self,
        spec: Spec,
        *,
        base: os.PathLike[str] | str | None = None,
        name: str | None = None,
        seed: int | None = None,
        save: str | None = None,
        **options: Unpack[_PlanOptions],
    ) -> cli_1.Plan:
        """Resolve a run spec to a lock without starting an attempt.

        Supply absolute component paths or `base` for a spec given as a document.
        The attempt options have the same meaning as in `run`.
        """
        descriptors: list[int] = []
        with _json_file(spec, base, descriptors=descriptors) as path:
            call = self._start(
                ["run", path], name=name, seed=seed, save=save, **options
            )
            call.flag("--in-memory-input", _in_memory(spec))
            return self._plan(call, descriptors)

    def plan_rerun(
        self,
        run: RunRef,
        *,
        name: str | None = None,
        key: str | None = None,
        **options: Unpack[_PlanOptions],
    ) -> cli_1.Plan:
        """Check a fresh attempt of the source lock, using the options of `rerun`."""
        return self._plan(
            self._start(["rerun", run_id(run)], name=name, key=key, **options)
        )

    def plan_restore(
        self,
        run: RunRef,
        checkpoint: str,
        *,
        changes: Changes | None = None,
        base: os.PathLike[str] | str | None = None,
        **options: Unpack[_PlanOptions],
    ) -> cli_1.Plan:
        """Check a continuation from a checkpoint, using the options of `restore`."""
        descriptors: list[int] = []
        with _changes(changes, base, descriptors=descriptors) as path:
            call = self._start(
                ["restore", run_id(run), checkpoint], changes=path, **options
            )
            call.flag("--in-memory-input", _in_memory(changes))
            return self._plan(call, descriptors)

    def plan_derive(
        self,
        run: RunRef,
        checkpoint: str | None = None,
        *,
        changes: Changes | None = None,
        base: os.PathLike[str] | str | None = None,
        name: str | None = None,
        key: str | None = None,
        **options: Unpack[_PlanOptions],
    ) -> cli_1.Plan:
        """Check a new run from a source checkpoint, using the options of `derive`."""
        words = ["derive", run_id(run), *([] if checkpoint is None else [checkpoint])]
        descriptors: list[int] = []
        with _changes(changes, base, descriptors=descriptors) as path:
            call = self._start(words, changes=path, name=name, key=key, **options)
            call.flag("--in-memory-input", _in_memory(changes))
            return self._plan(call, descriptors)

    def _start(
        self,
        words: Sequence[str],
        *,
        name: str | None = None,
        seed: int | None = None,
        save: str | None = None,
        credentials: Mapping[str, str] | None = None,
        key: str | None = None,
        changes: str | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> _Call:
        call = self._call(*words)
        call.option("--name", name)
        call.option("--seed", seed)
        call.option("--save", save)
        call.option("--changes", changes)
        call.option("--views", views or self.views)
        call.option("--backend", backend or self.backend)
        call.flag("--allow-no-sandbox", allow_no_sandbox)
        for path in allow_path:
            call.option("--allow-path", os.fspath(path))
        call.flag(
            "--allow-environment-mismatch",
            allow_environment_mismatch or self.allow_environment_mismatch,
        )
        for probe in (
            self.accept_probe_failure
            if accept_probe_failure is None
            else accept_probe_failure
        ):
            call.option("--accept-probe-failure", probe)
        call.credentials(credentials)
        call.key(key)
        return call

    def run(
        self,
        spec: Spec,
        *,
        base: os.PathLike[str] | str | None = None,
        name: str | None = None,
        seed: int | None = None,
        save: str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> cli_1.RunResult:
        """Start a run in the foreground.

        Args:
            spec: Run spec name, JSON file path, or run-spec document.
            base: Directory for relative component paths in an in-memory spec.
            name: Name for the new run. Defaults to the saved name or file name of the spec.
            seed: Seed to pass to the planner.
            save: Optional name to save the file under after planning.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.

        Returns:
            The run result with state `succeeded`, `failed` or `stopped`.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        with _json_file(spec, base) as path:
            call = self._start(
                ["run", path],
                name=name,
                seed=seed,
                save=save,
                credentials=credentials,
                views=views,
                backend=backend,
                allow_no_sandbox=allow_no_sandbox,
                allow_path=allow_path,
                allow_environment_mismatch=allow_environment_mismatch,
                accept_probe_failure=accept_probe_failure,
            )
            call.flag("--in-memory-input", _in_memory(spec))
            return self._run(call, "awere.cli.run")

    def rerun(
        self,
        run: RunRef,
        *,
        name: str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
        key: str | None = None,
    ) -> cli_1.RunResult:
        """Start a new run from the source run’s lock.

        Args:
            run: Run selector or an earlier run result.
            name: Optional name for the new run.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.

        Returns:
            The run result with state `succeeded`, `failed` or `stopped`.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._start(
            ["rerun", run_id(run)],
            name=name,
            credentials=credentials,
            views=views,
            backend=backend,
            allow_no_sandbox=allow_no_sandbox,
            allow_path=allow_path,
            allow_environment_mismatch=allow_environment_mismatch,
            accept_probe_failure=accept_probe_failure,
            key=key,
        )
        return self._run(call, "awere.cli.run")

    def restore(
        self,
        run: RunRef,
        checkpoint: str,
        *,
        changes: Changes | None = None,
        base: os.PathLike[str] | str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> cli_1.RunResult:
        """Continue a run from one of its checkpoints.

        Args:
            run: Run selector or an earlier run result.
            checkpoint: Name or digest of the checkpoint.
            changes: Change-set name, file path, document or list of changes.
            base: Directory for relative rebind paths in an in-memory change set.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.

        Returns:
            The run result with state `succeeded`, `failed` or `stopped`.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        with _changes(changes, base) as path:
            call = self._start(
                ["restore", run_id(run), checkpoint],
                credentials=credentials,
                views=views,
                backend=backend,
                allow_no_sandbox=allow_no_sandbox,
                allow_path=allow_path,
                allow_environment_mismatch=allow_environment_mismatch,
                accept_probe_failure=accept_probe_failure,
                changes=path,
            )
            call.flag("--in-memory-input", _in_memory(changes))
            return self._run(call, "awere.cli.run")

    def derive(
        self,
        run: RunRef,
        checkpoint: str | None = None,
        *,
        changes: Changes | None = None,
        base: os.PathLike[str] | str | None = None,
        name: str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
        key: str | None = None,
    ) -> cli_1.RunResult:
        """Start a new run from a checkpoint of a run or source.

        Args:
            run: Run selector or an earlier run result.
            checkpoint: Name or digest. May be omitted for a source that is one checkpoint file.
            changes: Change-set name, file path, document or list of changes.
            base: Directory for relative rebind paths in an in-memory change set.
            name: Name for the new run. Defaults to the saved name or file name of the change set.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.

        Returns:
            The run result with state `succeeded`, `failed` or `stopped`.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        words = ["derive", run_id(run), *([] if checkpoint is None else [checkpoint])]
        with _changes(changes, base) as path:
            call = self._start(
                words,
                name=name,
                credentials=credentials,
                views=views,
                backend=backend,
                allow_no_sandbox=allow_no_sandbox,
                allow_path=allow_path,
                allow_environment_mismatch=allow_environment_mismatch,
                accept_probe_failure=accept_probe_failure,
                key=key,
                changes=path,
            )
            call.flag("--in-memory-input", _in_memory(changes))
            return self._run(call, "awere.cli.run")

    def start_run(
        self,
        spec: Spec,
        *,
        base: os.PathLike[str] | str | None = None,
        name: str | None = None,
        seed: int | None = None,
        save: str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> LiveAttempt:
        """Start a run with a live console.

        Args:
            spec: Run spec name, JSON file path, or run-spec document.
            base: Directory for relative component paths in an in-memory spec.
            name: Name for the new run. Defaults to the saved name or file name of the spec.
            seed: Seed to pass to the planner.
            save: Optional name to save the file under after planning.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.

        Returns:
            A context manager for the attempt. Read its events or call `wait()`
            for the outcome or a command refusal.

        Raises:
            Refused: If the matching command cannot be located or started.
        """
        return self._live(
            spec,
            base,
            lambda path: self._start(
                ["run", path],
                name=name,
                seed=seed,
                save=save,
                credentials=credentials,
                views=views,
                backend=backend,
                allow_no_sandbox=allow_no_sandbox,
                allow_path=allow_path,
                allow_environment_mismatch=allow_environment_mismatch,
                accept_probe_failure=accept_probe_failure,
            ),
        )

    def start_rerun(
        self,
        run: RunRef,
        *,
        name: str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
        key: str | None = None,
    ) -> LiveAttempt:
        """Start a rerun with a live console.

        Args:
            run: Run selector or an earlier run result.
            name: Optional name for the new run.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.

        Returns:
            A context manager for the attempt. Read its events or call `wait()`
            for the outcome or a command refusal.

        Raises:
            Refused: If the matching command cannot be located or started.
        """
        call = self._start(
            ["rerun", run_id(run)],
            name=name,
            credentials=credentials,
            views=views,
            backend=backend,
            allow_no_sandbox=allow_no_sandbox,
            allow_path=allow_path,
            allow_environment_mismatch=allow_environment_mismatch,
            accept_probe_failure=accept_probe_failure,
            key=key,
        )
        return LiveAttempt(self._command(), call.words, call.env)

    def start_restore(
        self,
        run: RunRef,
        checkpoint: str,
        *,
        changes: Changes | None = None,
        base: os.PathLike[str] | str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
    ) -> LiveAttempt:
        """Start a restored attempt with a live console.

        Args:
            run: Run selector or an earlier run result.
            checkpoint: Name or digest of the checkpoint.
            changes: Change-set name, file path, document or list of changes.
            base: Directory for relative rebind paths in an in-memory change set.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.

        Returns:
            A context manager for the attempt. Read its events or call `wait()`
            for the outcome or a command refusal.

        Raises:
            Refused: If the matching command cannot be located or started.
        """
        return self._live(
            changes,
            base,
            lambda path: self._start(
                ["restore", run_id(run), checkpoint],
                credentials=credentials,
                views=views,
                backend=backend,
                allow_no_sandbox=allow_no_sandbox,
                allow_path=allow_path,
                allow_environment_mismatch=allow_environment_mismatch,
                accept_probe_failure=accept_probe_failure,
                changes=path,
            ),
        )

    def start_derive(
        self,
        run: RunRef,
        checkpoint: str | None = None,
        *,
        changes: Changes | None = None,
        base: os.PathLike[str] | str | None = None,
        name: str | None = None,
        credentials: Mapping[str, str] | None = None,
        views: str | None = None,
        backend: str | None = None,
        allow_no_sandbox: bool = False,
        allow_path: Sequence[os.PathLike[str] | str] = (),
        allow_environment_mismatch: bool = False,
        accept_probe_failure: Sequence[str] | None = None,
        key: str | None = None,
    ) -> LiveAttempt:
        """Start a derived run with a live console.

        Args:
            run: Run selector or an earlier run result.
            checkpoint: Name or digest. May be omitted for a source that is one checkpoint file.
            changes: Change-set name, file path, document or list of changes.
            base: Directory for relative rebind paths in an in-memory change set.
            name: Name for the new run. Defaults to the saved name or file name of the change set.
            credentials: Credential values by identity. They are passed in the child environment.
            views: View policy: `all`, `off` or `sync=K`.
            backend: Containment backend for the attempt.
            allow_no_sandbox: Allow this imported setup to run without a sandbox for this call.
            allow_path: Paths outside the experiment that this imported setup may use for this call.
            allow_environment_mismatch: Allow image-declaring components to run at debug containment.
            accept_probe_failure: Named probe failures to accept.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.

        Returns:
            A context manager for the attempt. Read its events or call `wait()`
            for the outcome or a command refusal.

        Raises:
            Refused: If the matching command cannot be located or started.
        """
        words = ["derive", run_id(run), *([] if checkpoint is None else [checkpoint])]
        return self._live(
            changes,
            base,
            lambda path: self._start(
                words,
                name=name,
                credentials=credentials,
                views=views,
                backend=backend,
                allow_no_sandbox=allow_no_sandbox,
                allow_path=allow_path,
                allow_environment_mismatch=allow_environment_mismatch,
                accept_probe_failure=accept_probe_failure,
                key=key,
                changes=path,
            ),
        )

    def _live(
        self,
        value: Any,
        base: os.PathLike[str] | str | None,
        build: Callable[[Any], _Call],
    ) -> LiveAttempt:
        """Start an attempt; the change set file written for `value` (with the header
        of S10 10.8.1, as `restore` and `derive` write it) lives as long as the
        command."""
        stack = ExitStack()
        try:
            path = stack.enter_context(_changes(value, base))
            call = build(path)
            call.flag("--in-memory-input", _in_memory(value))
            attempt = LiveAttempt(self._command(), call.words, call.env, cleanup=stack)
        except BaseException:
            stack.close()
            raise
        return attempt

    # Exports and lineage -----------------------------------------------------------

    def export_run(
        self,
        run: RunRef,
        out: os.PathLike[str] | str,
        *,
        key: str | None = None,
        allow_unencrypted: bool = False,
    ) -> cli_1.Exported:
        """Write a run export.

        Args:
            run: Run selector or an earlier run result.
            out: Path for the new run export.
            key: Encryption key for the export as 64 hexadecimal digits.
            allow_unencrypted: Allow an unencrypted export when the command would otherwise require a key.

        Returns:
            The export path and content root.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call("export", "run", run_id(run), "--out", os.fspath(out))
        call.key(key)
        call.flag("--allow-unencrypted", allow_unencrypted)
        return self._run(call, "awere.cli.export")

    def export_checkpoint(
        self,
        run: RunRef,
        checkpoint: str,
        out: os.PathLike[str] | str,
        *,
        key: str | None = None,
        source_key: str | None = None,
        allow_unencrypted: bool = False,
    ) -> cli_1.Exported:
        """Export a checkpoint to a file.

        Args:
            run: Run selector or an earlier run result.
            checkpoint: Name or digest of the checkpoint.
            out: Path for the new checkpoint file.
            key: Encryption key for the export as 64 hexadecimal digits.
            source_key: Opening key for an encrypted source as 64 hexadecimal digits.
            allow_unencrypted: Allow an unencrypted export when the command would otherwise require a key.

        Returns:
            The checkpoint export path and content root.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call(
            "export", "checkpoint", run_id(run), checkpoint, "--out", os.fspath(out)
        )
        call.key(key)
        call.key(source_key, source=True)
        call.flag("--allow-unencrypted", allow_unencrypted)
        return self._run(call, "awere.cli.export")

    def export_experiment(
        self,
        out: os.PathLike[str] | str,
        *,
        data: bool = False,
        complete: bool = False,
        accept_carriers: bool = False,
        attach: Sequence[os.PathLike[str] | str] = (),
        key: str | None = None,
        source_key: str | None = None,
        allow_unencrypted: bool = False,
    ) -> cli_1.Exported:
        """Write an experiment export.

        Args:
            out: Path for the new experiment export.
            data: Include the referenced data trees in the archive.
            complete: Refuse unless the exported experiment is self-contained.
            accept_carriers: Accept plaintext carriers in a protected experiment export.
            attach: Files or directories to include in the attachments area.
            key: Encryption key for the export as 64 hexadecimal digits.
            source_key: Opening key for already-sealed source run archives.
            allow_unencrypted: Allow an unencrypted export when the command would otherwise require a key.

        Returns:
            The export path, content root and what the export carries.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call("export", "experiment", "--out", os.fspath(out))
        call.flag("--data", data)
        call.flag("--complete", complete)
        call.flag("--accept-carriers", accept_carriers)
        for path in attach:
            call.option("--attach", os.fspath(path))
        call.key(key)
        call.key(source_key, source=True)
        call.flag("--allow-unencrypted", allow_unencrypted)
        return self._run(call, "awere.cli.export")

    def read_lineage(self, run: RunRef, *, key: str | None = None) -> cli_1.Lineage:
        """Read the chain of sources for a run.

        Args:
            run: Run selector or an earlier run result.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.

        Returns:
            The available levels and whether lineage is partial.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        call = self._call("read", "lineage", run_id(run))
        call.key(key)
        return self._run(call, "awere.cli.lineage")

    # The readers of a run ----------------------------------------------------------

    def read_spec(
        self,
        run: RunRef,
        *,
        attempt: int | None = None,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.Input:
        """Read the original input of attempt N, or the first input by default."""
        return self._spec(run, attempt, key, expect_root)

    def read_summary(
        self, run: RunRef, *, key: str | None = None, expect_root: str | None = None
    ) -> cli_1.Summary:
        """Read the run summary.

        Args:
            run: Run selector or an earlier run result.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            Run metadata, attempts and checkpoint information.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._summary(run, key, expect_root)

    def read_checkpoints(
        self, run: RunRef, *, key: str | None = None, expect_root: str | None = None
    ) -> cli_1.Checkpoints:
        """List the available checkpoints.

        Args:
            run: Run selector or an earlier run result.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            Checkpoint entries and their capture positions.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._checkpoints(run, key, expect_root)

    def read_checkpoint(
        self,
        run: RunRef,
        checkpoint: str,
        *,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.CheckpointView:
        """Inspect one checkpoint.

        Args:
            run: Run selector or an earlier run result.
            checkpoint: Checkpoint name or digest.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The checkpoint and its captured component entries.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._checkpoint(run, checkpoint, key, expect_root)

    def read_trajectory(
        self,
        run: RunRef,
        *,
        batches: bool = False,
        lineage: bool = False,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> Iterator[cli_1.TrajectoryLine]:
        """Stream trajectory records in order.

        Closing the iterator ends the command.

        Args:
            run: Run selector or an earlier run result.
            batches: Include batch records in the trajectory.
            lineage: Include the trajectory prefixes of the run’s sources.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Yields:
            One decoded trajectory record per line.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._trajectory(run, batches, lineage, key, expect_root)

    def read_trajectory_digest(
        self,
        run: RunRef,
        *,
        lineage: bool = False,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.TrajectoryDigest:
        """Read the trajectory digest.

        Args:
            run: Run selector or an earlier run result.
            lineage: Include the trajectory prefixes of the run’s sources.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The digest document for the selected trajectory.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._trajectory_digest(run, lineage, key, expect_root)

    def read_records(
        self, run: RunRef, *, key: str | None = None, expect_root: str | None = None
    ) -> Iterator[cli_1.RecordLine]:
        """Stream the run’s journal records.

        Closing the iterator ends the command.

        Args:
            run: Run selector or an earlier run result.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Yields:
            One decoded journal record per line.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._records(run, key, expect_root)

    def read_evidence(
        self, run: RunRef, *, key: str | None = None, expect_root: str | None = None
    ) -> Iterator[cli_1.EvidenceLine]:
        """Stream the evidence recorded by the run.

        Closing the iterator ends the command.

        Args:
            run: Run selector or an earlier run result.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Yields:
            One decoded evidence record per line.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._evidence(run, key, expect_root)

    def read_object(
        self,
        run: RunRef,
        digest: str,
        *,
        out: os.PathLike[str] | str,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> cli_1.ObjectWritten:
        """Write a stored object to a file.

        Args:
            run: Run selector or an earlier run result.
            digest: Content digest in `sha256:<hex>` form.
            out: Destination file for the object bytes.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The digest, file path and size of the written object.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._object(run, digest, out, key, expect_root)

    def object_bytes(
        self,
        run: RunRef,
        digest: str,
        *,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> bytes:
        """Read a stored object into memory.

        Args:
            run: Run selector or an earlier run result.
            digest: Content digest in `sha256:<hex>` form.
            key: Opening key as 64 hexadecimal digits, passed in the child environment.
            expect_root: Expected content root to verify when opening an export.

        Returns:
            The raw contents of the object.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        return self._object_bytes(run, digest, key, expect_root)


@contextmanager
def _changes(
    changes: Changes | None,
    base: os.PathLike[str] | str | None,
    *,
    descriptors: list[int] | None = None,
) -> Iterator[str | None]:
    if changes is None:
        yield None
        return
    document = changes
    if not isinstance(changes, (str, os.PathLike, Mapping)):
        # The list of changes goes into the change set document of S10 10.8.1.
        document = {
            "format": "awere.change-set",
            "version": 1,
            "changes": list(changes),
        }
    with _json_file(document, base, descriptors=descriptors) as path:
        yield path
