"""Opening an archive of a run verifies it within bounded memory and fails typed.

A finished harness run is grown with filler journal records and with evidence
records that own random objects (`tests/support/run_fixture.grow`): the
journal and the object table become large while the run stays valid for the
archive. A large archive is opened in a subprocess whose address space is
limited; a verification that runs out of memory or resources raises
`EvidenceError`; verification memory does not grow with the number of records.

Memory is measured in fresh interpreters, so that what other tests left in the
process (lazily built state, the garbage collector's generations) is not counted.
The reader whose address space is limited has one malloc arena and starts its
sampling thread only when asked, after a first sample; the peaks of `_verify_peaks`
are taken after one untraced verification of the first archive.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import textwrap
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.evidence import EvidenceError, open_evidence
from awere.export.construction import create_run_export
from awere.export.entry_objects import ExportObjects
from awere.values.common import CitedObjectReference
from tests.support.run_fixture import paged_run

pytestmark = pytest.mark.integration

OBJECTS = 14
OBJECT_BYTES = 16 * 1024 * 1024
HEADROOM = 64 * 1024 * 1024
"""Address space a reader may add after importing AWERE; under a third of the archive."""


def _archive(tmp_path: Path, name: str, **growth: Any) -> Path:
    """An archive of one finished run grown as `growth` says (see `grow`)."""
    fixture = paged_run(tmp_path / name, name, **growth)
    archive = tmp_path / f"{name}.awere-run"
    create_run_export(fixture.store, archive)
    return archive


_READER = textwrap.dedent(
    """
    import resource, sys, threading
    from pathlib import Path
    from awere.evidence import EvidenceError, open_evidence

    def virtual() -> int:
        with open("/proc/self/status") as status:
            for line in status:
                if line.startswith("VmSize:"):
                    return int(line.split()[1]) * 1024
        raise SystemExit("no VmSize")

    path, headroom = Path(sys.argv[1]), int(sys.argv[2])
    sampling = sys.argv[3] == "sample"
    def resident() -> int:
        with open("/proc/self/statm") as statm:
            return int(statm.read().split()[1]) * 4096

    start, peak, stop = resident(), 0, threading.Event()

    def sample() -> None:
        global peak
        while not stop.wait(0.005):
            peak = max(peak, resident())

    if sampling:
        # The reader waits for the first sample, so that what the thread holds when
        # the limit is set does not depend on when it first runs.
        threading.Thread(target=sample, daemon=True).start()
        while not peak:
            stop.wait(0.001)
    # glibc loads libgcc_s lazily for pthread_exit; under the limit that load can fail
    # and abort the process, so load it before the limit is set.
    try:
        import ctypes
        ctypes.CDLL("libgcc_s.so.1")
    except OSError:
        pass
    limit = virtual() + headroom
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    try:
        with open_evidence(path) as evidence:
            count = sum(1 for _ in evidence.objects())
            big = max(evidence.objects(), key=lambda value: value.size)
            evidence.read_object(big, max_bytes=big.size)
    except EvidenceError as error:
        print("typed", error)
        raise SystemExit(0)
    stop.set()
    print("verified", count, max(peak, resident()) - start)
    """
)


def _run_reader(
    archive: Path, headroom: int, *, sample: bool
) -> subprocess.CompletedProcess[str]:
    """The reader in a fresh process limited to `headroom` bytes of address space past
    what it holds after importing. One malloc arena: the arena of a second thread
    would reserve address space that the limit then does not see."""
    return subprocess.run(
        (
            sys.executable,
            "-c",
            _READER,
            os.fspath(archive),
            str(headroom),
            "sample" if sample else "",
        ),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env={**os.environ, "MALLOC_ARENA_MAX": "1"},
    )


def test_a_large_archive_opens_within_a_small_address_space_budget(
    tmp_path: Path,
) -> None:
    archive = _archive(tmp_path, "large", evidence=OBJECTS, object_bytes=OBJECT_BYTES)
    assert archive.stat().st_size > 3 * HEADROOM
    result = _run_reader(archive, HEADROOM, sample=True)
    assert result.returncode == 0, result.stderr
    kind, count, grown = result.stdout.split()
    assert kind == "verified", result.stdout
    assert int(count) >= OBJECTS
    # Resident memory grew by far less than the archive: objects are streamed.
    assert int(grown) < HEADROOM // 2, result.stdout


LARGE_RECORD = 8 * 1024 * 1024
"""A journal record that verification must hold whole: more than the memory a reader
has already mapped but not used when the limit is set (a few MiB of malloc and
obmalloc free space, which varies with the environment and the code imported)."""


def test_a_budget_too_small_for_verification_is_a_typed_error(tmp_path: Path) -> None:
    """No address space past what the reader holds after importing: verification
    itself runs out, because the archive holds a record larger than any free space
    the reader already has. With room, the same archive verifies. The reader has one
    thread, so where it runs out does not depend on timing."""
    archive = _archive(
        tmp_path,
        "small",
        evidence=2,
        object_bytes=1024 * 1024,
        records=1,
        padding=LARGE_RECORD,
    )
    result = _run_reader(archive, 0, sample=False)
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("typed "), result.stdout
    assert "verification ran out of memory" in result.stdout
    roomy = _run_reader(archive, HEADROOM, sample=False)
    assert roomy.returncode == 0, roomy.stderr
    assert roomy.stdout.startswith("verified "), roomy.stdout


@pytest.mark.parametrize(
    ("failure", "message"),
    (
        (MemoryError(), "ran out of memory"),
        (RecursionError(), "nested too deeply"),
        (OSError(28, "No space left on device"), "resource error"),
        (sqlite3.OperationalError("database or disk is full"), "resource error"),
    ),
)
def test_resource_failures_during_verification_are_typed_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: BaseException,
    message: str,
) -> None:
    archive = _archive(tmp_path, "typed", evidence=2, object_bytes=64 * 1024)
    # The object rows are checked in `container`, shared with checkpoint files.
    import awere.export.container as container

    def fail(*unused: object) -> str:
        raise failure

    monkeypatch.setattr(container, "hash_member", fail)
    with pytest.raises(EvidenceError, match=message):
        open_evidence(archive)
    monkeypatch.undo()
    with open_evidence(archive) as evidence:
        assert sum(1 for _ in evidence.objects()) >= 2


def test_verification_reads_a_snapshot_document_shared_by_many_checkpoints_once_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Six checkpoints own snapshot documents that repeat when a component's state
    does not change: the archive holds each document once, and verification reads it
    once for each checkpoint that owns it (not once per component or entry)."""
    fixture = paged_run(tmp_path / "shared", "shared", checkpoints=6, vary=False)
    archive = tmp_path / "shared.awere-run"
    create_run_export(fixture.store, archive)
    reads: Counter[str] = Counter()
    original = ExportObjects.get

    def counting(self: ExportObjects, cited_object: CitedObjectReference) -> bytes:
        if cited_object.media_type == "application/vnd.awere.snapshot+json":
            reads[cited_object.locator] += 1
        return original(self, cited_object)

    monkeypatch.setattr(ExportObjects, "get", counting)
    with open_evidence(archive):
        pass
    with RunStore(fixture.store, read_only=True) as store:
        owners = Counter(
            capture.snapshot.locator
            for item in list_checkpoints(store)
            for capture in item.published.checkpoint.components.values()
            if capture.snapshot is not None
        )
    assert sum(owners.values()) >= 6
    assert set(reads) == set(owners)
    # Sharing happened: fewer distinct documents than checkpoints times components.
    assert len(owners) < sum(owners.values())
    assert all(reads[locator] <= owners[locator] for locator in owners)


_PEAKS = textwrap.dedent(
    """
    import gc, sys, tracemalloc
    from pathlib import Path
    from awere.export import container
    from awere.export.verification import inspect_run_export

    segment_records, archives = int(sys.argv[1]), [Path(p) for p in sys.argv[2:]]
    if segment_records:
        container.MANIFEST_SEGMENT_RECORDS = segment_records
    inspect_run_export(archives[0])  # what a first verification builds, once
    peaks = []
    for archive in archives:
        gc.collect()
        tracemalloc.start()
        try:
            inspect_run_export(archive)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
    print(*peaks)
    """
)


def _verify_peaks(*archives: Path, segment_records: int = 0) -> list[int]:
    """The peak traced memory of verifying each archive, in a fresh interpreter after
    one untraced verification of the first; `segment_records` is the segment size the
    archives were written with, when it is not the default."""
    result = subprocess.run(
        (sys.executable, "-c", _PEAKS, str(segment_records), *map(os.fspath, archives)),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return [int(peak) for peak in result.stdout.split()]


def test_verification_memory_is_independent_of_record_count(tmp_path: Path) -> None:
    small, large = _verify_peaks(
        _archive(tmp_path, "few", records=2_000, evidence=100),
        _archive(tmp_path, "many", records=40_000, evidence=100),
    )
    print(f"verify peak: 2k records {small} B, 40k records {large} B")
    # Twenty times the records: the same peak within a small allowance.
    assert large - small < 512 * 1024
    assert large < 16 * 1024 * 1024


def test_object_table_is_segmented_and_streamed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.export import container

    monkeypatch.setattr(container, "MANIFEST_SEGMENT_RECORDS", 64)
    small = _archive(tmp_path, "objects-few", records=100, evidence=100)
    large = _archive(tmp_path, "objects-many", records=100, evidence=2_000)
    with zipfile.ZipFile(large) as opened:
        segments = [
            name for name in opened.namelist() if name.startswith("manifest/objects/")
        ]
        root = opened.getinfo("run-export.json").file_size
    # The root holds segment descriptors, not one row per object.
    assert len(segments) > 20 and root < 16 * 1024
    small_peak, large_peak = _verify_peaks(small, large, segment_records=64)
    per_object = (large_peak - small_peak) / 1_900
    print(f"verify peak: 100 objects {small_peak} B, 2000 objects {large_peak} B")
    # What remains per object is the ZIP central directory entry of its member.
    assert per_object < 2_048
