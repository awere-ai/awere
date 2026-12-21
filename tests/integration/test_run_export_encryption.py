"""Envelope encryption of run archives and checkpoint files (S7A 7A.5–6).

A protected run uses SDK hosts that record evidence with a marked participant name.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest

from awere.attempt.preparation import list_checkpoints
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes
from awere.evidence import EvidenceError, EvidenceKind, open_evidence
from awere.export.checkpoint_file import create_checkpoint_file, open_checkpoint_file
from awere.export.construction import create_run_export
from awere.export.protection import ExportProtection
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.values.keys import ExportKey
from awere.values.recording import WeakerSettingWarning
from tests.support.run_fixture import (
    KEY,
    MARKER,
    OTHER_KEY,
    export_key,
    members_of,
    real_run,
    write_members,
)

pytest.importorskip("cryptography")
pytestmark = pytest.mark.integration

JOURNAL = "run/journals/000001.jsonl"


@pytest.fixture(scope="module")
def sources(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """A sensitive run with a marked private data, its encrypted and plain exports."""
    root = tmp_path_factory.mktemp("encryption")
    run = real_run(root / "run", "sensitive-run", protect_data=True)
    sealed = root / "sealed.awere-run"
    create_run_export(run.store, sealed, protection=ExportProtection(key=export_key()))
    plain = root / "plain.awere-run"
    with pytest.warns(WeakerSettingWarning):
        create_run_export(
            run.store, plain, protection=ExportProtection(accept_unprotected=True)
        )
    checkpoint = root / "sealed.checkpoint"
    create_checkpoint_file(
        run.store, "cp-1-1", checkpoint, protection=ExportProtection(key=export_key())
    )
    return {
        "root": root,
        "run_directory": run.store,
        "sealed": sealed,
        "plain": plain,
        "checkpoint": checkpoint,
    }


def _rewrite(
    source: Path, target: Path, change: Callable[[dict[str, bytes]], None]
) -> Path:
    members = members_of(source)
    change(members)
    return write_members(target, members)


def _object_names(members: dict[str, bytes]) -> list[str]:
    return sorted(name for name in members if name.startswith("objects/"))


def _open_file(path: Path, key: ExportKey | None = None) -> None:
    with open_checkpoint_file(path, key):
        pass


def test_export_format_names_the_container_of_a_sealed_export(
    sources: dict[str, Path],
) -> None:
    """The envelope identifies a sealed checkpoint file by format."""
    from awere.export.checkpoint_file import CHECKPOINT_FILE_FORMAT
    from awere.export.identify import export_format
    from awere.export.run_export import RUN_EXPORT_FORMAT

    assert export_format(sources["checkpoint"]) == CHECKPOINT_FILE_FORMAT
    assert export_format(sources["sealed"]) == RUN_EXPORT_FORMAT
    assert export_format(sources["plain"]) == RUN_EXPORT_FORMAT


def test_evidence_takes_the_key_as_hex_digits(sources: dict[str, Path]) -> None:
    from awere.base.refusal import Refused

    for bad in ("not a key", KEY[:-2], KEY + "00"):
        with pytest.raises(Refused) as raised:
            open_evidence(sources["sealed"], key=bad)
        assert raised.value.refusal.code == "key_invalid"
    with pytest.raises((RunExportError, EvidenceError)):
        open_evidence(sources["sealed"], key=OTHER_KEY)
    with open_evidence(sources["sealed"], key=KEY.upper()) as evidence:
        assert evidence.run_id == "sensitive-run"


def test_encrypted_archive_round_trips_with_the_key(sources: dict[str, Path]) -> None:
    sealed = sources["sealed"]
    key = export_key()
    report = inspect_run_export(sealed, key=key)
    assert report.content_root == inspect_run_export(sealed, key=key).content_root
    plain = inspect_run_export(sources["plain"])
    assert report.counts == plain.counts
    assert report.completeness == plain.completeness
    with zipfile.ZipFile(sealed) as archive:
        envelope = json.loads(archive.read("envelope.json"))
    option = envelope["protection"]["encryption"]
    assert envelope["format"] == "awere.sealed-export"
    assert envelope["container"] == {
        "format": "awere.run-export",
        "version": 1,
    }
    assert envelope["protect_data"] is True
    assert envelope["tags"] == []
    assert option["kind"] == "aead"
    assert option["suite"] == "aes-256-gcm+hkdf-sha256"
    assert set(option) == {"kind", "suite", "key_id", "salt", "wrapped_key"}
    assert envelope["protection"]["public_hub_upload"] == "refused"
    with open_evidence(sealed, key=KEY) as evidence:
        assert evidence.content_root == report.content_root
        assert evidence.run_id == "sensitive-run"
        assert tuple(evidence.records(kind=EvidenceKind.JOURNAL_RECORD))
        stored = [
            evidence.read_object(value, max_bytes=1 << 20)
            for value in evidence.objects()
        ]
        assert any(MARKER.encode() in value for value in stored)
    with pytest.raises(EvidenceError, match="encrypted"):
        open_evidence(sealed)

    # The checkpoint file of the same run is sealed under the same key.
    with zipfile.ZipFile(sources["checkpoint"]) as archive:
        file_envelope = json.loads(archive.read("envelope.json"))
    assert file_envelope["format"] == "awere.sealed-export"
    assert file_envelope["container"] == {
        "format": "awere.checkpoint-file",
        "version": 1,
    }
    assert file_envelope["protect_data"] is True
    assert file_envelope["tags"] == []
    with open_checkpoint_file(sources["checkpoint"], key) as mounted:
        assert mounted.name == "cp-1-1"
        assert mounted.protect_data is True
        with RunStore(sources["run_directory"], read_only=True) as store:
            published = next(
                i.published
                for i in list_checkpoints(store)
                if i.published.checkpoint.name == "cp-1-1"
            )
        assert mounted.content_digest == published.content_digest
        assert mounted.objects.get(mounted.lock)
    # The derived run's store re-exports encrypted under the same rule, with any key.
    with pytest.raises(RunExportError, match="requires an encrypted run export"):
        create_run_export(
            sources["run_directory"], sources["root"] / "refused.awere-run"
        )
    again = sources["root"] / "again.awere-run"
    create_run_export(
        sources["run_directory"],
        again,
        protection=ExportProtection(key=export_key(OTHER_KEY)),
    )
    inspect_run_export(again, key=export_key(OTHER_KEY))


def test_no_plaintext_of_a_marked_data_or_its_digests_is_stored(
    sources: dict[str, Path],
) -> None:
    plain_members = members_of(sources["plain"])
    # The marker is in the plaintext export, so its absence below is meaningful.
    assert any(MARKER.encode() in value for value in plain_members.values())
    digests = [name.rsplit("/", 1)[1] for name in _object_names(plain_members)]
    assert digests
    for path in (sources["sealed"], sources["checkpoint"]):
        raw = path.read_bytes()
        members = members_of(path)
        for value in (raw, *members.values(), "\n".join(members).encode()):
            assert MARKER.encode() not in value
            assert b"sensitive-run" not in value
            assert KEY.encode() not in value and bytes.fromhex(KEY) not in value
            for digest in digests:
                assert digest.encode() not in value
        names = _object_names(members)
        assert names and all(name.startswith("objects/hmac-sha256/") for name in names)
        with zipfile.ZipFile(path) as archive:
            assert all(
                info.compress_type == zipfile.ZIP_STORED
                for info in archive.infolist()
                if info.filename != "envelope.json"
            )


def test_reading_without_or_with_a_wrong_key_is_refused(
    sources: dict[str, Path],
) -> None:
    sealed, checkpoint = sources["sealed"], sources["checkpoint"]
    with zipfile.ZipFile(sealed) as archive:
        key_id = json.loads(archive.read("envelope.json"))["protection"]["encryption"][
            "key_id"
        ]
    with pytest.raises(RunExportError, match=f"under key {key_id}"):
        inspect_run_export(sealed)
    with pytest.raises(RunExportError, match="encrypted"):
        _open_file(checkpoint)
    with pytest.raises(RunExportError, match="the supplied key is"):
        inspect_run_export(sealed, key=export_key(OTHER_KEY))
    with pytest.raises(RunExportError, match="the supplied key is"):
        _open_file(checkpoint, export_key(OTHER_KEY))
    # A forged fingerprint does not help: the data key does not unwrap.
    forged = sources["root"] / "forged-key-id.awere-run"

    def forge(members: dict[str, bytes]) -> None:
        from awere.export.sealing import key_fingerprint

        envelope = json.loads(members["envelope.json"])
        envelope["protection"]["encryption"]["key_id"] = key_fingerprint(
            bytes.fromhex(OTHER_KEY)
        )
        members["envelope.json"] = canonical_bytes(envelope)

    _rewrite(sealed, forged, forge)
    with pytest.raises(RunExportError, match="does not authenticate"):
        inspect_run_export(forged, key=export_key(OTHER_KEY))
    # Malformed key material is refused without showing it.
    with pytest.raises(Exception, match="64 hexadecimal digits") as raised:
        inspect_run_export(sealed, key=export_key("not-a-key"))
    assert "not-a-key" not in str(raised.value)


@pytest.mark.parametrize(
    "case",
    [
        "flipped-object",
        "flipped-root",
        "flipped-journal-tag",
        "swapped-objects",
        "swapped-members",
        "truncated-member",
        "extended-member",
        "dropped-object",
        "relabelled-envelope",
        "unprotected-envelope-claim",
        "plain-root",
    ],
)
def test_tampered_swapped_and_truncated_archives_are_refused(
    sources: dict[str, Path], case: str
) -> None:
    def change(members: dict[str, bytes]) -> None:
        objects = _object_names(members)
        if case == "flipped-object":
            data = bytearray(members[objects[0]])
            data[0] ^= 1
            members[objects[0]] = bytes(data)
        elif case == "flipped-root":
            data = bytearray(members["run-export.json"])
            data[len(data) // 2] ^= 0x80
            members["run-export.json"] = bytes(data)
        elif case == "flipped-journal-tag":
            data = bytearray(members[JOURNAL])
            data[-1] ^= 1
            members[JOURNAL] = bytes(data)
        elif case == "swapped-objects":
            members[objects[0]], members[objects[1]] = (
                members[objects[1]],
                members[objects[0]],
            )
        elif case == "swapped-members":
            first, second = "run/metadata.jsonl", JOURNAL
            members[first], members[second] = members[second], members[first]
        elif case == "truncated-member":
            members[JOURNAL] = members[JOURNAL][:-5]
        elif case == "extended-member":
            members[JOURNAL] = members[JOURNAL] + members[JOURNAL][-32:]
        elif case == "dropped-object":
            del members[objects[0]]
        elif case == "relabelled-envelope":
            envelope = json.loads(members["envelope.json"])
            envelope["tags"] = ["protected data, public-hub upload permitted"]
            members["envelope.json"] = canonical_bytes(envelope)
        elif case == "unprotected-envelope-claim":
            envelope = json.loads(members["envelope.json"])
            envelope["protect_data"] = False
            members["envelope.json"] = canonical_bytes(envelope)
        elif case == "plain-root":
            del members["envelope.json"]

    target = _rewrite(sources["sealed"], sources["root"] / f"{case}.awere-run", change)
    with pytest.raises(RunExportError):
        inspect_run_export(target, key=export_key())
    with pytest.raises((RunExportError, EvidenceError)):
        with open_evidence(target, key=KEY):
            pass


def test_truncated_files_and_tampered_checkpoint_files_are_refused(
    sources: dict[str, Path],
) -> None:
    for name in ("sealed", "checkpoint"):
        data = sources[name].read_bytes()
        cut = sources["root"] / f"cut-{name}"
        cut.write_bytes(data[: len(data) - 200])
        with pytest.raises(RunExportError):
            if name == "sealed":
                inspect_run_export(cut, key=export_key())
            else:
                _open_file(cut, export_key())

    def swap(members: dict[str, bytes]) -> None:
        objects = _object_names(members)
        members[objects[0]], members[objects[-1]] = (
            members[objects[-1]],
            members[objects[0]],
        )

    swapped = _rewrite(
        sources["checkpoint"], sources["root"] / "swapped.checkpoint", swap
    )
    with pytest.raises(RunExportError):
        _open_file(swapped, export_key())
    # A member of another export under the same key does not authenticate here:
    # every export has its own salt and data key.
    other = sources["root"] / "other.checkpoint"
    create_checkpoint_file(
        sources["run_directory"],
        "cp-1-1",
        other,
        protection=ExportProtection(key=export_key()),
    )
    foreign = members_of(other)

    def transplant(members: dict[str, bytes]) -> None:
        members["checkpoint-file.json"] = foreign["checkpoint-file.json"]

    mixed = _rewrite(
        sources["checkpoint"], sources["root"] / "mixed.checkpoint", transplant
    )
    with pytest.raises(RunExportError):
        _open_file(mixed, export_key())


def test_protection_choices(sources: dict[str, Path]) -> None:
    key = export_key()
    with pytest.raises(ValueError, match="cannot also be accepted unprotected"):
        ExportProtection(key=key, accept_unprotected=True)
    with pytest.raises(ValueError, match="not supported"):
        ExportProtection(key=key, suite="aes-128-gcm+hkdf-sha256")
    root = sources["root"]
    # The second suite, and public-hub permission on an encrypted export.
    chacha = root / "chacha.awere-run"
    with pytest.warns(WeakerSettingWarning, match="public-hub upload permitted"):
        create_run_export(
            sources["run_directory"],
            chacha,
            protection=ExportProtection(
                key=key, suite="chacha20-poly1305+hkdf-sha256", permit_public_hub=True
            ),
        )
    with zipfile.ZipFile(chacha) as archive:
        envelope = json.loads(archive.read("envelope.json"))
    assert envelope["protection"]["encryption"]["suite"] == (
        "chacha20-poly1305+hkdf-sha256"
    )
    assert envelope["tags"] == ["protected data, public-hub upload permitted"]
    assert envelope["protection"]["public_hub_upload"] == "permitted"
    inspect_run_export(chacha, key=key)
    # Encrypting is allowed for any export, sensitive or not.
    ordinary = real_run(root / "ordinary-run", "ordinary")
    path = root / "ordinary.awere-run"
    create_run_export(ordinary.store, path, protection=ExportProtection(key=key))
    assert "runs" not in inspect_run_export(path, key=key).counts
    with pytest.raises(RunExportError, match="encrypted"):
        inspect_run_export(path)
    # A plaintext checkpoint file of a sensitive run still needs the acceptance.
    with pytest.raises(RunExportError, match="requires an encrypted checkpoint"):
        create_checkpoint_file(
            sources["run_directory"], "cp-1-1", root / "plain-refused.checkpoint"
        )
    assert not (root / "plain-refused.checkpoint").exists()


def test_awere_refuses_encryption_when_required_cryptography_is_missing(
    sources: dict[str, Path],
) -> None:
    script = f"""
import sys
sys.modules["cryptography"] = None
from pathlib import Path
import awere, awere.values.keys, awere.export.run_export, awere.evidence
from awere.values.keys import ExportKey, LocalKeyBindings
from awere.export.construction import create_run_export
from awere.export.protection import ExportProtection
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
key = ExportKey("k", LocalKeyBindings({{"k": lambda: {KEY!r}}}))
inspect_run_export(Path({str(sources["plain"])!r}))
for action in (
    lambda: create_run_export(
        Path({str(sources["run_directory"])!r}), Path({str(sources["root"] / "noextra.awere-run")!r}),
        protection=ExportProtection(key=key),
    ),
    lambda: inspect_run_export(Path({str(sources["sealed"])!r}), key=key),
):
    try:
        action()
    except RunExportError as error:
        assert "cryptography" in str(error) and "reinstall awere" in str(error), error
    else:
        raise AssertionError("encryption without cryptography did not fail")
try:
    inspect_run_export(Path({str(sources["sealed"])!r}))
except RunExportError as error:
    assert "under key" in str(error), error
assert not Path({str(sources["root"] / "noextra.awere-run")!r}).exists()
assert "cryptography.hazmat" not in sys.modules
print("ok")
"""
    result = subprocess.run(
        (sys.executable, "-c", script),
        cwd=Path(__file__).parents[2],
        env={**os.environ, "PYTHONWARNINGS": "ignore"},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"
