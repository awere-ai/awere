"""Explicit retained outputs and owned, reclaimable local runtime scratch.

Only directories allocated here are cleanup targets. Persistent run roots,
component external paths and shared caches are never adopted implicitly.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, cast

from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.versions import version_error

_MARKER = ".awere-owner.json"
_MARKER_VERSION = 1
_PREFIX = ".awere-scratch-"
_LIMIT = 128


def _check_marker_version(document: dict[str, Any], marker: Path) -> None:
    if document.get("format") != "awere.workspace-owner" or "version" not in document:
        return
    version = document.get("version")
    if type(version) is int and version == _MARKER_VERSION:
        return
    raise version_error(
        "awere.workspace-owner",
        version,
        lambda message: Refused(
            Refusal(
                "version_unsupported",
                f"reading workspace ownership marker {marker}",
                message,
                "remove the obsolete scratch directory only after its processes have ended, then rerun",
                RefusalClass.VALIDITY,
                "/version",
            )
        ),
    )


def _process_identity(pid: int) -> dict:
    # Linux start ticks and boot identity distinguish PID reuse. Refusal to read
    # either leaves ownership unknown, never grants deletion rights.
    stat = Path(f"/proc/{pid}/stat").read_text()
    return {
        "pid": pid,
        "start": stat.rsplit(")", 1)[1].split()[19],
        "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
    }


def process_alive(pid: int) -> bool:
    """Whether a process with this id exists (one we may not signal still exists)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ended(identity: dict) -> bool:
    if (
        set(identity) != {"pid", "start", "boot"}
        or type(identity["pid"]) is not int
        or identity["pid"] <= 0
    ):
        return False
    try:
        current = _process_identity(identity["pid"])
    except FileNotFoundError:
        try:
            os.kill(identity["pid"], 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
        return False
    except (OSError, ValueError, IndexError):
        return False
    return current != identity


class OwnedWorkspace:
    """Allocate scratch, promote explicit outputs, and clean after close.

    Use as an outer context around RunSession, or supply ``workspace=`` to the
    session. All consumers must finish before close. Component authors may use
    this same context in initialize/close for their own writable directories;
    The framework never removes an arbitrary component path. Register any independently
    surviving child with watch_process before allowing it to use scratch.
    """

    def __init__(self, container: Path) -> None:
        if not isinstance(container, Path):
            raise TypeError("scratch container must be pathlib.Path")
        if container.is_symlink():
            raise ValueError("scratch container cannot be a symlink")
        self._owner = _process_identity(os.getpid())
        container.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._container = container.resolve(strict=True)
        self.reclaimed, self.residuals = self.reclaim(self.container)
        self._root = Path(tempfile.mkdtemp(prefix=_PREFIX, dir=self.container))
        self._children: list[dict] = []
        self._closed = False
        try:
            self._write_marker()
        except BaseException:
            shutil.rmtree(self.root)
            raise

    @property
    def root(self) -> Path:
        """Read-only identity of this newly allocated cleanup root."""
        return self._root

    @property
    def container(self) -> Path:
        """Explicit container whose marked, ended-owner roots may be reclaimed."""
        return self._container

    def _write_marker(self) -> None:
        temporary = self.root / (_MARKER + ".partial")
        temporary.write_bytes(
            canonical_bytes(
                {
                    "format": "awere.workspace-owner",
                    "version": _MARKER_VERSION,
                    "owner": self._owner,
                    "children": self._children,
                }
            )
        )
        temporary.chmod(0o600)
        temporary.replace(self.root / _MARKER)

    def watch_process(self, pid: int) -> None:
        """Protect scratch from reclamation while an owned child is alive."""
        self._require_open()
        identity = _process_identity(pid)
        self._children = [child for child in self._children if not _ended(child)]
        if identity not in self._children:
            if len(self._children) >= 1024:
                raise ValueError("workspace child ownership exceeds bound")
            self._children.append(identity)
            self._write_marker()

    def path(self, name: str) -> Path:
        """Name a scratch path; only one simple child name is admitted."""
        self._require_open()
        if (
            not isinstance(name, str)
            or not name
            or name in {".", ".."}
            or name.startswith(".awere-")
            or Path(name).name != name
        ):
            raise ValueError("scratch child must be one non-reserved path name")
        return self.root / name

    @classmethod
    def reclaim(cls, container: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Bounded startup cleanup of allocated roots with provably ended owners.

        Incomplete/unknown markers and live owners are retained. A known marker
        format with another version is refused before any deletion. Failed residuals
        are returned (at most 32 names); no durable cleanup-history ledger grows.
        No traversal of stores, payloads, arbitrary paths or mounts is required.
        """
        reclaimed, residuals = [], []
        if container.is_symlink() or not container.is_dir():
            raise ValueError("scratch container must be a real directory")
        examined = 0
        with os.scandir(container) as entries:
            for entry in entries:
                if not entry.name.startswith(_PREFIX) or not entry.is_dir(
                    follow_symlinks=False
                ):
                    continue
                examined += 1
                if examined > _LIMIT:
                    break
                root = Path(entry.path)
                marker = root / _MARKER
                try:
                    if (
                        marker.is_symlink()
                        or marker.stat().st_size > 128 * 1024
                        or root.stat().st_dev != container.stat().st_dev
                    ):
                        continue
                    value = cast(
                        "dict[str, Any]", require_canonical_json(marker.read_bytes())
                    )
                    if not isinstance(value, dict):
                        continue
                    _check_marker_version(value, marker)
                    if (
                        set(value) != {"format", "version", "owner", "children"}
                        or value.get("format") != "awere.workspace-owner"
                        or type(value["version"]) is not int
                        or value["version"] != _MARKER_VERSION
                        or not isinstance(value["children"], list)
                        or len(value["children"]) > 1024
                        or not _ended(value["owner"])
                        or not all(_ended(c) for c in value["children"])
                    ):
                        continue
                    # Atomic rename claims deletion ownership against concurrent
                    # startup sweeps. Failed removals retain the original marker.
                    claimed = root.with_name(root.name + ".reclaiming")
                    root.rename(claimed)
                    shutil.rmtree(claimed)
                    reclaimed.append(str(root))
                except FileNotFoundError:
                    continue
                except (OSError, TypeError, ValueError, KeyError):
                    if len(residuals) < 32:
                        residuals.append(str(root))
        return tuple(reclaimed), tuple(residuals)

    def close(self) -> None:
        """Close logs and remove own scratch only after registered children end."""
        if self._closed:
            return
        if _process_identity(os.getpid()) != self._owner:
            raise RuntimeError("workspace may only be closed by its original owner")
        if any(not _ended(child) for child in self._children):
            raise RuntimeError(
                "workspace cleanup refused while an owned child is alive"
            )
        try:
            shutil.rmtree(self.root)
        except OSError as error:
            self.residuals = (str(self.root),)
            raise RuntimeError(f"workspace cleanup incomplete: {self.root}") from error
        self._closed = True

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("workspace is closed")

    def __enter__(self) -> OwnedWorkspace:
        self._require_open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


__all__ = ["OwnedWorkspace"]
