"""Project discovery and the layout, lock, pools, runs and sources under .awere/."""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock, get_ident
from typing import TYPE_CHECKING, Literal, NoReturn, cast

from awere.base import experiment_layout
from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.digest import file_digest
from awere.base.experiment_layout import STORE_MARKER
from awere.base.filesystem import remove_tree
from awere.base.pointer import escape
from awere.base.refusal import RefusalClass, Refused
from awere.base.refusing import refuse
from awere.base.schema_package import is_schema_document
from awere.base.versions import version_fix, version_message
from awere.experiment import transaction
from awere.experiment.discovery import (
    EXPERIMENT_FILE as EXPERIMENT_FILE,
)
from awere.experiment.discovery import (
    EXPERIMENT_FORMAT as EXPERIMENT_FORMAT,
)
from awere.experiment.discovery import (
    marker,
    read_descriptor,
    root_descriptor,
)
from awere.experiment.ids import (
    RunIdError,
    check_name,
    check_run_id,
    is_run_id,
    mint_run_id,
)
from awere.experiment.index import EMPTY_INDEX
from awere.experiment.layout import (
    INDEX_FILE as INDEX_FILE,
)
from awere.experiment.layout import (
    JOURNAL_FILE as JOURNAL_FILE,
)
from awere.experiment.layout import (
    REMOVAL_PREFIX as REMOVAL_PREFIX,
)
from awere.experiment.layout import (
    entry_mode,
    rename_new,
)
from awere.runs.support import SourceKind

if TYPE_CHECKING:
    from awere.localrun.component_pool import ComponentPool
    from awere.runs.views import Summary
    from awere.schemas.pool import Added, SchemaPool

AWERE_DIRECTORY = experiment_layout.AWERE_DIRECTORY
COMPONENTS = experiment_layout.COMPONENTS
DATA = experiment_layout.DATA
RUNS = experiment_layout.RUNS
STORE = experiment_layout.STORE
SCHEMAS = experiment_layout.SCHEMAS
SOURCES = experiment_layout.SOURCES
POOL_DIRECTORIES = experiment_layout.POOL_DIRECTORIES
EXPERIMENT_FORMAT_VERSION = 1
EXPORT_SUFFIX = ".awere-run"
CHECKPOINT_SUFFIX = ".awere-ckpt"
SPECS = "specs"
CHANGES = "changes"
TEMPORARY = "tmp"
IMPORT_MARKER = "imported"
GITIGNORE = "/*\n!/.gitignore\n!/experiment.json\n!/index.json\n!/specs/\n!/changes/\n"
DESCRIPTOR_FIX = (
    "replace the descriptor from version control, or delete it and run `awere init`"
)
MARKER_FIX = (
    ".awere must be a real directory: remove or rename the entry, then run `awere init`"
)
type LockMode = Literal["shared", "exclusive"]
MINT_ATTEMPTS = 16
"""How often a new run id is minted again when its directory exists already."""

type Place = Literal["runs", "sources"]


def _unknown_import(location: Path) -> str:
    """Why `import` does not take the file `location`; a schema document is told that it
    belongs in a schema package."""
    try:
        with location.open("rb") as stream:
            head = stream.read(1 << 20)
    except OSError:
        head = b""
    if is_schema_document(head):
        return (
            "the file is a schema document: install the packed release that supplies it"
        )
    return "the file is neither a run export nor a contract 1.0 checkpoint file"


def _invalid_descriptor(path: Path, why: str, pointer: str | None = None) -> NoReturn:
    refuse(
        "experiment_invalid",
        f"reading {path}",
        why,
        DESCRIPTOR_FIX,
        RefusalClass.VALIDITY,
        pointer,
    )


def check_descriptor(path: Path, document: object) -> dict[str, str | bool]:
    """Validate the current experiment descriptor."""
    if not isinstance(document, dict) or document.get("format") != EXPERIMENT_FORMAT:
        _invalid_descriptor(path, f"not an {EXPERIMENT_FORMAT} document", "/format")
    document = cast(dict[str, JsonValue], document)
    if "version" not in document:
        _invalid_descriptor(path, "missing required member /version", "/version")
    version = document["version"]
    if type(version) is not int or version != EXPERIMENT_FORMAT_VERSION:
        refuse(
            "version_unsupported",
            f"reading {path}",
            version_message(EXPERIMENT_FORMAT, version),
            version_fix(EXPERIMENT_FORMAT),
            RefusalClass.VALIDITY,
            "/version",
        )
    allowed = {"format", "version", "name", "description", "protect_data"}
    unknown = sorted(set(document) - allowed)
    if unknown:
        pointer = "/" + escape(unknown[0])
        _invalid_descriptor(
            path,
            f"unknown member {pointer}. Accepted members: {', '.join(sorted(allowed))}",
            pointer,
        )
    description: dict[str, str | bool] = {}
    for member in ("name", "description"):
        if member not in document:
            continue
        value = document[member]
        if not isinstance(value, str):
            _invalid_descriptor(path, f"/{member} is not text", f"/{member}")
        description[member] = value
    if "protect_data" in document:
        value = document["protect_data"]
        if type(value) is not bool:
            _invalid_descriptor(path, "/protect_data is not a Boolean", "/protect_data")
        description["protect_data"] = value
    return description


def _refuse_root_descriptor(location: Path, document: dict[str, JsonValue]) -> NoReturn:
    path = location / EXPERIMENT_FILE
    check_descriptor(path, document)
    _invalid_descriptor(path, f"the descriptor belongs in {AWERE_DIRECTORY}/")


_lock_guard = Lock()
_holds: dict[tuple[int, int, int, int], tuple[LockMode, int]] = {}


def _reset_child_holds() -> None:
    global _lock_guard
    _lock_guard = Lock()
    _holds.clear()


os.register_at_fork(after_in_child=_reset_child_holds)


@contextmanager
def _lock_attempt(
    root: Path, mode: LockMode, *, blocking: bool
) -> Iterator[Callable[[], bool]]:
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    held = False
    pid = os.getpid()
    try:
        info = os.fstat(descriptor)
        key = pid, info.st_dev, info.st_ino, get_ident()
        flag = fcntl.LOCK_SH if mode == "shared" else fcntl.LOCK_EX
        if not blocking:
            flag |= fcntl.LOCK_NB

        def acquire() -> bool:
            nonlocal held
            with _lock_guard:
                current = _holds.get(key)
                if current is not None and (
                    mode == "exclusive" or current[0] == "exclusive"
                ):
                    refuse(
                        "experiment_lock_conflict",
                        f"acquiring the {mode} experiment lock on {root}",
                        f"this thread already holds the {current[0]} lock on {root}",
                        "release the held lock before acquiring a conflicting mode",
                        RefusalClass.ENGINEERING,
                    )
            try:
                fcntl.flock(descriptor, flag)
            except BlockingIOError:
                if blocking:
                    raise
                return False
            with _lock_guard:
                _holds[key] = (mode, 1 if current is None else current[1] + 1)
                held = True
                return True

        yield acquire
    finally:
        with _lock_guard:
            os.close(descriptor)
            if held and os.getpid() == pid:
                held_mode, count = _holds[key]
                if count == 1:
                    del _holds[key]
                else:
                    _holds[key] = (held_mode, count - 1)


@contextmanager
def directory_lock(root: Path, mode: LockMode) -> Iterator[None]:
    """Hold a lock on the directory inode. Close it before changing lock modes."""
    with _lock_attempt(root, mode, blocking=True) as acquire:
        acquire()
        yield


def publish_awere(source: Path, project: Path, *, require_empty: bool = False) -> None:
    """Durably publish .awere, checking that the load target is still empty."""
    transaction._sync_tree(source)
    if require_empty and (
        project.is_symlink() or not project.is_dir() or any(project.iterdir())
    ):
        _experiment_exists(project, "the destination must be a real empty directory")
    try:
        rename_new(source, project / AWERE_DIRECTORY)
    except FileExistsError:
        _experiment_exists(project, ".awere appeared before publication")
    transaction._sync(project)


def _experiment_exists(project: Path, why: str) -> NoReturn:
    refuse(
        "experiment_exists", f"initializing {project}", why, "choose a new directory"
    )


def _write_missing(path: Path, data: bytes) -> bool:
    """Publish a complete file without replacing an existing entry."""
    if entry_mode(path) is not None:
        return False
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".init-") as temporary:
        temporary.write(data)
        temporary.flush()
        os.chmod(temporary.name, 0o644)
        try:
            os.link(temporary.name, path)
        except FileExistsError:
            return False
    return True


def _init_metadata(root: Path) -> None:
    _write_missing(root / ".gitignore", GITIGNORE.encode("utf-8"))
    _write_missing(root / INDEX_FILE, EMPTY_INDEX)


def _pool_directories(root: Path) -> None:
    for name in POOL_DIRECTORIES:
        path = _owned_directory(root, name)
        path.mkdir(exist_ok=True)


def _owned_directory(root: Path, name: str) -> Path:
    path = root / name
    mode = entry_mode(path)
    if mode is not None and not stat.S_ISDIR(mode):
        refuse(
            "experiment_invalid",
            f"using {path}",
            "expected a real directory",
            f"replace {path} with a directory or remove the entry",
        )
    return path


def _working_store(directory: Path) -> Path | None:
    """Return the owned store of a run directory with a regular database."""
    store = directory / STORE
    for path in (directory, store):
        mode = entry_mode(path)
        if mode is None or not stat.S_ISDIR(mode):
            return None
    mode = entry_mode(store / STORE_MARKER)
    return store if mode is not None and stat.S_ISREG(mode) else None


def _store_not_created(directory: Path) -> bool:
    store = directory / STORE
    mode = entry_mode(store)
    return mode is None or (
        stat.S_ISDIR(mode) and entry_mode(store / STORE_MARKER) is None
    )


def _has_no_run(directory: Path) -> bool:
    from awere.attempt.store import RunStore
    from awere.values.errors import StorageError, StoreLayoutMissingError
    from awere.values.storage import MetadataKind

    try:
        store = _working_store(directory)
        if store is None:
            return _store_not_created(directory)
        database = store / STORE_MARKER
        if database.stat().st_size == 0:
            return not any(
                entry_mode(database.with_name(f"{database.name}-{part}")) is not None
                for part in ("wal", "journal")
            )
        with RunStore(store, read_only=True) as opened, opened.storage.read_snapshot():
            return not opened.storage.metadata.list(
                MetadataKind.RUN
            ) and not opened.storage.metadata.list(MetadataKind.ATTEMPT)
    except Refused as error:
        return isinstance(error.__cause__, StoreLayoutMissingError)
    except (OSError, StorageError, ValueError):
        return False


def _regular_file(path: Path) -> bool:
    mode = entry_mode(path)
    return mode is not None and stat.S_ISREG(mode)


def checkpoint_file_name(run_id: str, checkpoint: str) -> str:
    """The `sources/` name of an imported checkpoint file."""
    return f"{run_id}.{checkpoint.replace(':', '-')}{CHECKPOINT_SUFFIX}"


def source_name(name: str) -> tuple[str, str | None] | None:
    """(run id, checkpoint digest or None) of a `sources/` entry name, or None."""
    if name.endswith(CHECKPOINT_SUFFIX):
        stem = name[: -len(CHECKPOINT_SUFFIX)]
        run_id, _, digest = stem.rpartition(".")
        hex_part = digest[len("sha256-") :]
        if (
            not digest.startswith("sha256-")
            or not is_run_id(run_id)
            or len(hex_part) != 64
            or any(c not in "0123456789abcdef" for c in hex_part)
        ):
            return None
        return run_id, "sha256:" + hex_part
    if name.endswith(EXPORT_SUFFIX):
        run_id = name[: -len(EXPORT_SUFFIX)]
        return (run_id, None) if is_run_id(run_id) else None
    return None


@dataclass(frozen=True, slots=True)
class Entry:
    """A run of the directory: one in `runs/`, or a source in `sources/`."""

    run_id: str
    place: Place
    kind: SourceKind
    path: Path
    checkpoint: str | None = None
    """The checkpoint digest of an imported checkpoint file."""


@dataclass(frozen=True, slots=True)
class Installed:
    """What `Experiment.install_path` did."""

    kind: Literal["package", "data", "release"]
    path: Path
    """Where it is in the directory."""
    added: bool
    """False when the same content was there already."""
    digest: str | None = None
    """The package digest of a component package, the digest of a data directory."""
    schemas: tuple[Added, ...] = ()
    """The documents of an installed release."""
    state: Literal["installed", "completed", "unchanged"] | None = None
    components: tuple[tuple[str, str, bool], ...] = ()
    notice: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class Imported:
    """What `Experiment.import_path` did."""

    kind: Literal["run_export", "checkpoint_file"]
    path: Path
    """Where it is in the directory."""
    added: bool
    """False when the same content was there already."""
    run_id: str | None = None
    digest: str | None = None
    """The checkpoint digest of a checkpoint file, the content root of a run export."""
    note: str | None = None


class Experiment:
    """An experiment directory."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.repaired = False
        self.root = self.path / AWERE_DIRECTORY
        try:
            mode = entry_mode(self.root) if self.path.is_dir() else None
        except OSError as error:
            refuse(
                "experiment_invalid",
                f"finding {self.root}",
                str(error),
                "check the project directory permissions",
            )
        if mode is None:
            if (
                self.path.is_dir()
                and (document := root_descriptor(self.path)) is not None
            ):
                _refuse_root_descriptor(self.path, document)
            refuse(
                "experiment_not_found",
                f"using the experiment directory {self.path}",
                f"{self.path} has no experiment marker",
                "use `-e DIR` or run inside an experiment directory (`awere init DIR` creates one)",
            )
        if not stat.S_ISDIR(mode):
            refuse(
                "experiment_invalid",
                f"using {self.root}",
                ".awere is not a real directory",
                MARKER_FIX,
            )
        self.descriptor()

    def descriptor(self) -> dict[str, str | bool]:
        """Read the current project descriptor."""
        descriptor = self.root / EXPERIMENT_FILE
        try:
            document = read_descriptor(descriptor)
        except FileNotFoundError:
            refuse(
                "experiment_invalid",
                f"reading {descriptor}",
                "the descriptor is missing",
                f"run `awere init` in {self.path} to write it",
            )
        except (OSError, ValueError) as error:
            _invalid_descriptor(descriptor, str(error))
        return check_descriptor(descriptor, document)

    @property
    def description(self) -> dict[str, str]:
        return {
            key: value
            for key, value in self.descriptor().items()
            if isinstance(value, str)
        }

    @property
    def protect_data(self) -> bool:
        return self.descriptor().get("protect_data") is True

    @classmethod
    def discover(cls, start: Path) -> Experiment | None:
        """Use the nearest marker, including an invalid marker that must be repaired."""
        for directory in (start, *start.parents):
            try:
                mode, document = marker(directory)
            except OSError as error:
                refuse(
                    "experiment_invalid",
                    f"finding .awere in {directory}",
                    str(error),
                    "check the project directory permissions",
                )
            if mode is not None:
                return cls(directory)
            if document is not None:
                _refuse_root_descriptor(directory, document)
        return None

    @classmethod
    def create(
        cls,
        path: Path | str,
        *,
        name: str | None = None,
        description: str | None = None,
        protect_data: bool = False,
    ) -> Experiment:
        """Publish a new .awere directory or repair its missing descriptor."""
        location = Path(path)
        if location.is_symlink() or (location.exists() and not location.is_dir()):
            refuse(
                "directory_invalid",
                f"creating the experiment directory {location}",
                "expected a real directory",
                "choose another path",
            )
        document: dict[str, JsonValue] = {
            "format": EXPERIMENT_FORMAT,
            "version": EXPERIMENT_FORMAT_VERSION,
        }
        if name is not None:
            document["name"] = name
        if description is not None:
            document["description"] = description
        if protect_data is not False:
            document["protect_data"] = protect_data
        root = location / AWERE_DIRECTORY
        check_descriptor(root / EXPERIMENT_FILE, document)
        data = canonical_bytes(document)
        mode = entry_mode(root)
        if mode is None:
            created_parents = []
            child = location.resolve()
            while not child.is_dir():
                created_parents.append(child.parent)
                child = child.parent
            location.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                prefix=".awere-init-", dir=location
            ) as staging:
                staged = Path(staging) / AWERE_DIRECTORY
                staged.mkdir()
                _pool_directories(staged)
                (staged / EXPERIMENT_FILE).write_bytes(data)
                _init_metadata(staged)
                publish_awere(staged, location)
            for parent in created_parents:
                transaction._sync(parent)
        else:
            if not stat.S_ISDIR(mode):
                _experiment_exists(location, MARKER_FIX)
            with (
                directory_lock(root, "exclusive"),
                transaction.hold_view(root, writer=True),
            ):
                descriptor = root / EXPERIMENT_FILE
                if entry_mode(descriptor) is not None:
                    _experiment_exists(location, f"it already has {EXPERIMENT_FILE}")
                _pool_directories(root)
                _init_metadata(root)
                if not _write_missing(descriptor, data):
                    _experiment_exists(
                        location, "a descriptor appeared before publication"
                    )
        experiment = cls(location)
        experiment.repaired = mode is not None
        return experiment

    @contextmanager
    def lock(self, mode: LockMode) -> Iterator[None]:
        """Hold a shared read view or exclusive publication lock on .awere."""
        with (
            directory_lock(self.root, mode),
            transaction.hold_view(self.root, writer=(mode == "exclusive")),
        ):
            yield

    @asynccontextmanager
    async def async_lock(self, mode: LockMode) -> AsyncIterator[None]:
        """Wait for the experiment lock without blocking other asynchronous starts."""
        import asyncio

        with _lock_attempt(self.root, mode, blocking=False) as acquire:
            while not acquire():
                await asyncio.sleep(0.01)
            with transaction.hold_view(self.root, writer=(mode == "exclusive")):
                yield

    @property
    def name(self) -> str | None:
        return self.description.get("name")

    @property
    def index_path(self) -> Path:
        return self.root / INDEX_FILE

    @property
    def journal_path(self) -> Path:
        return self.root / JOURNAL_FILE

    @property
    def pool(self) -> ComponentPool:
        from awere.localrun.component_pool import ComponentPool

        view = transaction.current(self.root)
        return ComponentPool(
            _owned_directory(self.root, COMPONENTS),
            data_directory=self.data_directory,
            schemas_directory=self.schema_pool.directory,
            hidden=frozenset() if view is None else view.paths("components"),
            hidden_schemas=frozenset() if view is None else view.paths("schemas"),
            hidden_data=frozenset() if view is None else view.paths("data"),
        )

    @property
    def schema_pool(self) -> SchemaPool:
        from awere.schemas.pool import SchemaPool

        view = transaction.current(self.root)
        return SchemaPool(
            _owned_directory(self.root, SCHEMAS),
            hidden=frozenset() if view is None else view.paths("schemas"),
        )

    @property
    def data_directory(self) -> Path:
        return _owned_directory(self.root, DATA)

    @property
    def runs_directory(self) -> Path:
        return _owned_directory(self.root, RUNS)

    @property
    def sources_directory(self) -> Path:
        return _owned_directory(self.root, SOURCES)

    @property
    def specs_directory(self) -> Path:
        return _owned_directory(self.root, SPECS)

    @property
    def changes_directory(self) -> Path:
        return _owned_directory(self.root, CHANGES)

    @property
    def temporary_directory(self) -> Path:
        return _owned_directory(self.root, TEMPORARY)

    # Runs -------------------------------------------------------------------------

    @staticmethod
    def validate_run_name(name: str | None) -> None:
        try:
            check_name(name) if name is not None else None
        except RunIdError as error:
            refuse(
                "run_name_invalid",
                f"naming a run {name!r}",
                str(error),
                "choose another name",
                RefusalClass.VALIDITY,
            )

    def new_run_directory(self, name: str | None) -> tuple[str, Path]:
        """Mint a run id and create its directory in `runs/`.

        Raises:
            Refused: `name` is not a valid run name.
        """
        self.validate_run_name(name)
        self.runs_directory.mkdir(exist_ok=True)
        for _ in range(MINT_ATTEMPTS):
            run_id = mint_run_id(name)
            directory = self.runs_directory / run_id
            try:
                directory.mkdir()
            except FileExistsError:
                continue
            return run_id, directory
        raise RuntimeError("no fresh run id could be minted")

    @contextmanager
    def starting_run(self, name: str | None) -> Iterator[tuple[str, Path]]:
        """Make a run directory visible with its start lock already held for readers."""
        runs = self.runs_directory
        runs.mkdir(exist_ok=True)
        with contextlib.ExitStack() as start:
            with directory_lock(runs, "exclusive"):
                run_id, directory = self.new_run_directory(name)
                start.enter_context(directory_lock(directory, "exclusive"))
            yield run_id, directory

    def start_status(
        self, directory: Path, *, remove: bool = False
    ) -> Literal["live", "abandoned"] | None:
        """Distinguish an in-progress start from an unlocked directory with no run."""
        if not is_run_id(directory.name):
            return None
        try:
            descriptor = os.open(
                directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            )
        except FileNotFoundError:
            return "abandoned"
        try:
            try:
                mode = fcntl.LOCK_EX if remove else fcntl.LOCK_SH
                fcntl.flock(descriptor, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                return "live"
            if not _has_no_run(directory):
                return None
            if remove:
                remove_tree(directory)
            return "abandoned"
        finally:
            os.close(descriptor)

    def discard(self, directory: Path) -> None:
        """Remove a failed start's directory if it published no run or attempt."""
        if directory.parent == self.runs_directory and _has_no_run(directory):
            shutil.rmtree(directory, ignore_errors=True)

    def recorded_id(self, directory: Path) -> str | None:
        """The run id recorded in a run directory's store, or None without one."""
        store = _working_store(directory)
        if store is None:
            return None
        from awere.attempt.store import RunStore

        try:
            with RunStore(store, read_only=True) as opened:
                return opened.run()[0]
        except Exception:  # noqa: BLE001 - an unreadable store is reported elsewhere
            return None

    def check_run(self, run_id: str, command: str) -> str:
        """`run_id` if it is a run id; a path or any other text never names a run."""
        try:
            return check_run_id(run_id)
        except RunIdError as error:
            refuse(
                "run_id_invalid",
                f"{command} of run {run_id!r}",
                str(error),
                "name a run that `awere list` shows",
                RefusalClass.VALIDITY,
            )

    def _checked(self, directory: Path) -> Path:
        recorded = self.recorded_id(directory)
        if recorded is not None and recorded != directory.name:
            refuse(
                "run_renamed",
                f"use of the run directory {directory}",
                f"the directory was renamed: the run it holds is {recorded}",
                f"rename it back to {recorded}",
            )
        return directory

    def entries(self, *, include_starting: bool = False) -> Iterator[Entry]:
        """The runs in `runs/` and the sources in `sources/`, in name order."""
        runs = self.runs_directory
        if runs.is_dir():
            hold = (
                directory_lock(runs, "shared")
                if include_starting
                else contextlib.nullcontext()
            )
            with hold:
                directories = sorted(runs.iterdir())
            for directory in directories:
                if directory.name.startswith(REMOVAL_PREFIX):
                    continue
                if _working_store(directory) is not None or (
                    include_starting
                    and is_run_id(directory.name)
                    and not directory.is_symlink()
                    and directory.is_dir()
                    and _store_not_created(directory)
                ):
                    yield Entry(directory.name, "runs", "run_directory", directory)
        if self.sources_directory.is_dir():
            for path in sorted(self.sources_directory.iterdir()):
                parsed = source_name(path.name)
                if parsed is None or not _regular_file(path):
                    continue
                run_id, checkpoint = parsed
                kind: SourceKind = (
                    "run_export" if checkpoint is None else "checkpoint_file"
                )
                yield Entry(run_id, "sources", kind, path, checkpoint)

    def renamed(self) -> list[tuple[Path, str]]:
        """The run directories whose name is not the run id they hold."""
        found: list[tuple[Path, str]] = []
        if not self.runs_directory.is_dir():
            return found
        for directory in sorted(self.runs_directory.iterdir()):
            if directory.name.startswith(REMOVAL_PREFIX):
                continue
            recorded = self.recorded_id(directory)
            if recorded is not None and recorded != directory.name:
                found.append((directory, recorded))
        return found

    def run_directory(self, run_id: str, *, command: str = "use") -> Path:
        """The directory of the run `run_id` in `runs/`.

        Raises:
            Refused: there is no such run in `runs/` (an imported one is named as
                such), or its directory was renamed.
        """
        self.check_run(run_id, command)
        directory = self.runs_directory / run_id
        if _working_store(directory) is not None:
            return self._checked(directory)
        if any(e.run_id == run_id for e in self.entries() if e.place == "sources"):
            refuse(
                "run_imported",
                f"{command} of run {run_id}",
                "the run is an imported source: imported runs are never continued",
                "derive a new run from it (`awere derive`), or rerun it "
                "(`awere rerun`)",
            )
        self.unknown(run_id, command)

    def unknown(self, run_id: str, command: str) -> NoReturn:
        for directory, recorded in self.renamed():
            if recorded == run_id:
                refuse(
                    "run_renamed",
                    f"{command} of run {run_id}",
                    f"its directory was renamed to {directory.name}",
                    f"rename it back to {run_id}",
                )
        refuse(
            "run_unknown",
            f"{command} of run {run_id}",
            f"the experiment {self.path} has no run {run_id} in "
            f"{AWERE_DIRECTORY}/{RUNS}/ or {AWERE_DIRECTORY}/{SOURCES}/",
            "name a run that `awere list` shows, or import it with "
            "`awere import FILE -e DIR`",
        )

    def candidates(self, run_id: str, checkpoint: str | None = None) -> list[Path]:
        """Where the run `run_id` is in the directory, the most complete first: its run
        directory, its run export, then its checkpoint files (only the one of
        `checkpoint`, a digest, when given)."""
        if not is_run_id(run_id):
            return []  # a path never names a copy of a run (`source` refuses it)
        found: list[Path] = []
        directory = self.runs_directory / run_id
        if _working_store(directory) is not None:
            found.append(self._checked(directory))
        files = [
            e for e in self.entries() if e.place == "sources" and e.run_id == run_id
        ]
        found += [e.path for e in files if e.kind == "run_export"]
        found += [
            e.path
            for e in files
            if e.kind == "checkpoint_file"
            and (checkpoint is None or e.checkpoint == checkpoint)
        ]
        return found

    def locate(self, run_id: str, checkpoint: str) -> list[Path]:
        """The candidates for the source of a derivation (`RunHistory.lineage`)."""
        return self.candidates(run_id, checkpoint)

    def source(self, run_id: str, command: str) -> Path:
        """The most complete copy of the run `run_id`: in `runs/` or `sources/`."""
        self.check_run(run_id, command)
        found = self.candidates(run_id)
        if not found:
            self.unknown(run_id, command)
        return found[0]

    # Import -----------------------------------------------------------------------

    def install_path(
        self, path: Path | str, *, components: tuple[str, ...] = ()
    ) -> Installed:
        """Install a verified release or package into the experiment."""
        from awere.experiment.installing import install

        return install(self, Path(path), components=components)

    def install_data(
        self,
        path: Path | str,
        *,
        name: str | None = None,
    ) -> Installed:
        """Install a verified immutable directory in the data pool."""
        from awere.experiment.installing import install_tree

        return install_tree(self, Path(path), name=name)

    def import_path(
        self,
        path: Path | str,
        *,
        key: str | None = None,
        expect_root: str | None = None,
    ) -> Imported:
        """Import a run export or a checkpoint file into `sources/`, kept as it is
        (an encrypted file stays encrypted). `expect_root` is the content root it must
        have.

        Raises:
            Refused: the path is neither, the file does not verify (an encrypted one
                needs its key) or has another content root, the run id is malformed,
                or another run or file of the same id is there.
        """
        from zipfile import BadZipFile

        from awere.export.container import check_load_size
        from awere.runs.history import inspect
        from awere.runs.support import source_kind

        location = Path(path)
        with contextlib.ExitStack() as lifetime:
            with self.lock("shared"):
                before = transaction.current(self.root)
                assert before is not None
                workspace = lifetime.enter_context(transaction.staging(self.root))
                staged = workspace / "source" / location.name
                staged.parent.mkdir()
                if location.is_dir():
                    refuse(
                        "source_not_importable",
                        f"import of {location}",
                        "it is a directory: `import` takes a run export or a checkpoint file",
                        "install a release or component package with `awere install DIR`",
                    )
                try:
                    kind = source_kind(location)
                except Refused as refused:
                    if refused.refusal.code != "file_unknown":
                        raise
                    refuse(
                        "file_unknown",
                        f"import of {location}",
                        _unknown_import(location),
                        "import a run export or checkpoint file, or install the packed release that provides the schema",
                    )
                try:
                    check_load_size(location)
                    shutil.copyfile(location, staged)
                    check_load_size(staged)
                except (OSError, BadZipFile, UnicodeError) as error:
                    refuse(
                        "run_export_unreadable",
                        f"import of {location}",
                        str(error),
                        "check the file",
                        RefusalClass.VALIDITY,
                    )
                if source_kind(staged) != kind:
                    refuse(
                        "source_changed",
                        f"import of {location}",
                        "the source changed kind while it was copied",
                        "leave the source unchanged and import it again",
                    )
                summary = inspect(staged, key=key)
                if expect_root is not None and summary.content_root != expect_root:
                    refuse_root(
                        f"import of {location}", expect_root, summary.content_root
                    )
                if not is_run_id(summary.run_id):
                    refuse(
                        "run_id_invalid",
                        f"import of {location}",
                        f"the run id {summary.run_id!r} was not minted by AWERE",
                        "rerun the experiment with this release, which mints run ids",
                        RefusalClass.VALIDITY,
                    )
            with self.lock("exclusive"):
                after = transaction.current(self.root)
                assert after is not None
                transaction.revalidate_index(self.root, before, after)
                return self._import_verified(location, staged, kind, summary, key)

    def _import_verified(
        self,
        location: Path,
        staged: Path,
        kind: SourceKind,
        summary: Summary,
        key: str | None,
    ) -> Imported:
        run_id = summary.run_id
        stopped = f"import of {location}"
        if (self.runs_directory / run_id).exists():
            refuse(
                "run_exists",
                stopped,
                f"the run {run_id} is a run of this experiment already ({AWERE_DIRECTORY}/{RUNS}/)",
                "nothing to import; read or derive from it in place",
            )
        assert summary.content_root is not None
        present = [
            e for e in self.entries() if e.place == "sources" and e.run_id == run_id
        ]
        for entry in present:  # the same file again changes nothing
            if _same_bytes(staged, entry.path):
                return Imported(
                    "run_export" if entry.kind == "run_export" else "checkpoint_file",
                    entry.path,
                    False,
                    run_id=run_id,
                    digest=entry.checkpoint or summary.content_root,
                )
        if kind == "run_export":
            target = self.sources_directory / f"{run_id}{EXPORT_SUFFIX}"
            if present:
                self._conflict(stopped, run_id, present[0].path)
            return self._place_file(
                staged, target, "run_export", run_id, summary.content_root
            )
        info = summary.checkpoints[0]
        for entry in present:
            if entry.kind == "run_export":
                if _carries(entry.path, info.content_digest, key):
                    return Imported(
                        "checkpoint_file",
                        entry.path,
                        False,
                        run_id=run_id,
                        digest=info.content_digest,
                        note="the run's full export is imported already and carries "
                        "this checkpoint",
                    )
                self._conflict(stopped, run_id, entry.path)
            elif entry.checkpoint == info.content_digest:
                self._conflict(stopped, run_id, entry.path)
        target = self.sources_directory / checkpoint_file_name(
            run_id, info.content_digest
        )
        return self._place_file(
            staged, target, "checkpoint_file", run_id, info.content_digest
        )

    def _conflict(self, stopped: str, run_id: str, present: Path) -> NoReturn:
        refuse(
            "source_conflict",
            stopped,
            f"{AWERE_DIRECTORY}/{SOURCES}/{present.name} holds run {run_id} already, and this file is "
            "not the same file: a run id names one run, with one export or one or "
            "more checkpoint files with distinct checkpoints",
            f"preview with `awere remove source {run_id}`, then repeat with `--confirm` before importing the replacement",
            RefusalClass.VALIDITY,
        )

    def _place_file(
        self,
        source: Path,
        target: Path,
        kind: Literal["run_export", "checkpoint_file"],
        run_id: str,
        digest: str,
    ) -> Imported:
        try:
            source.chmod(0o444)
            transaction.publish_one(source, target, self.root)
        except OSError as error:
            refuse(
                "source_publish_failed",
                f"publishing {target.name}",
                str(error),
                "check the experiment permissions and import it again",
            )
        return Imported(kind, target, True, run_id=run_id, digest=digest)


def refuse_root(stopped: str, expected: str, actual: str | None) -> NoReturn:
    """Refuse an export whose content root is not the one `--expect-root` names."""
    refuse(
        "export_root_mismatch",
        stopped,
        f"the export's content root is {actual}, not the expected {expected}",
        "check that this is the export you meant, and where the expected root came"
        " from; do not use an export whose root differs",
        RefusalClass.VALIDITY,
    )


def _same_bytes(first: Path, second: Path) -> bool:
    try:
        return file_digest(first) == file_digest(second)
    except OSError:
        return False


def _carries(archive: Path, checkpoint: str, key: str | None) -> bool:
    from awere.runs.history import open_run

    try:
        with open_run(archive, key=key) as history:
            return any(c.content_digest == checkpoint for c in history.checkpoints())
    except Refused:
        return False
