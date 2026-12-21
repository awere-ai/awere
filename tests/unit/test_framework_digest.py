"""The digest of the AWERE code a process runs (S7 7.3.2): the `awere` package, which
depends on no other AWERE distribution."""

from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path

from awere.base.tar import TreeFile, source_entries
from awere.framework_digest import digest_of, framework_digest, package_roots


def copies(tmp_path: Path) -> tuple[Path, Path]:
    """A copy of the `awere` package, and a second package beside it (`other`), which
    the framework digest of `awere` alone does not cover."""
    (root,) = package_roots()
    target = tmp_path / "lib" / root.name
    shutil.copytree(root, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    other = tmp_path / "lib" / "other"
    other.mkdir()
    (other / "__init__.py").write_text("x = 1\n")
    return target, other


def test_the_digest_frames_files_as_a_bundle_and_is_computed_once(
    tmp_path: Path,
) -> None:
    first = framework_digest()
    assert first.startswith("sha256:") and len(first) == len("sha256:") + 64
    assert framework_digest() is first  # cached for the process
    # It frames the files of the `awere` package as a bundle's files are framed in the
    # package digest: path (`awere/...`), executable bit, length, bytes.
    core, other = copies(tmp_path)
    shutil.rmtree(other)
    lib = core.parent
    digest = hashlib.sha256()
    for entry in source_entries(lib):
        assert isinstance(entry.source, TreeFile)
        with entry.source.open() as stream:
            name, data = entry.path.encode(), stream.read()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(b"\x01" if entry.executable else b"\x00")
        digest.update(len(data).to_bytes(8, "big") + data)
    assert first == f"sha256:{digest.hexdigest()}"


def test_it_covers_the_awere_package_only(tmp_path: Path) -> None:
    core, other = copies(tmp_path)
    assert package_roots() == (Path(package_roots()[0]),)
    assert package_roots()[0].name == "awere"
    plain = digest_of(core)
    (other / "added.py").write_text("x = 1\n")
    assert digest_of(core) == plain
    (core / "version.py").write_bytes((core / "version.py").read_bytes() + b"#\n")
    assert digest_of(core) != plain


def test_bytecode_is_not_part_of_it(tmp_path: Path) -> None:
    core, _ = copies(tmp_path)
    plain = digest_of(core)
    for root in (core,):
        (root / "__pycache__").mkdir(exist_ok=True)
        (root / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"\0byte-code")
        (root / "stray.pyc").write_bytes(b"\0")
        (root / "stray.pyo").write_bytes(b"\0")
    assert digest_of(core) == plain


def test_a_changed_file_a_new_file_and_the_executable_bit_change_it(
    tmp_path: Path,
) -> None:
    core, _ = copies(tmp_path)
    plain = digest_of(core)
    version = core / "version.py"
    original = version.read_bytes()
    version.write_bytes(original + b"# changed\n")
    assert digest_of(core) != plain
    version.write_bytes(original)
    assert digest_of(core) == plain
    (core / "added.py").write_text("x = 1\n")
    assert digest_of(core) != plain
    (core / "added.py").unlink()
    version.chmod(0o755)
    assert digest_of(core) != plain


def test_a_linked_file_is_followed_not_refused(tmp_path: Path) -> None:
    core, _ = copies(tmp_path)
    plain = digest_of(core)
    target = tmp_path / "outside.py"
    target.write_text("x = 1\n")
    os.symlink(target, core / "linked.py")
    linked = digest_of(core)
    assert linked != plain
    (core / "linked.py").unlink()
    shutil.copyfile(target, core / "linked.py")
    assert digest_of(core) == linked  # the same as a regular file of those bytes


def test_a_dangling_link_is_skipped(tmp_path: Path) -> None:
    """A link to nothing is not a regular file, so it is skipped."""
    core, _ = copies(tmp_path)
    plain = digest_of(core)
    os.symlink(tmp_path / "nowhere.py", core / "dangling.py")
    assert digest_of(core) == plain


def test_the_run_and_the_attempt_record_it(tmp_path: Path) -> None:
    from tests.support.run_fixture import real_run

    fixture = real_run(tmp_path / "run", "digest")
    from awere.attempt.store import RunStore

    with RunStore(fixture.store, read_only=True) as store:
        _, record = store.run()
        assert record["framework_digest"] == framework_digest()
        (attempt_id, _), *_ = store.attempts()
        (_, started), *_ = store.read(attempt_id)
        assert started.record_type == "run.attempt_started"
        assert started.payload["framework_digest"] == framework_digest()


def test_a_directory_link_cycle_is_refused(tmp_path: Path) -> None:
    """Links are followed, so a cycle is detected by the real
    paths of the directories on the way, not walked without end."""
    import pytest

    from awere.framework_digest import LinkCycle

    core, _ = copies(tmp_path)
    plain = digest_of(core)
    (core / "loop").symlink_to(core, target_is_directory=True)
    with pytest.raises(LinkCycle, match="links back"):
        digest_of(core)
    (core / "loop").unlink()
    # A link to a directory elsewhere is followed and covered.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "extra.py").write_text("x = 1\n")
    (core / "linked").symlink_to(elsewhere, target_is_directory=True)
    assert digest_of(core) != plain
