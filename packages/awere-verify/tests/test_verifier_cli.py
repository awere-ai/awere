"""Check verifier report labels and command-line vector runs."""

import pytest
from conftest import EXPORTS, SPEC

from awere_verify import vectors
from awere_verify.cli import main


def test_cli_displays_verification_and_layer_labels(capsys):
    assert main([str(EXPORTS / "run-export-turn-based-fresh.awere-run")]) == 0
    labels = [line.partition(":")[0] for line in capsys.readouterr().out.splitlines()]
    assert labels == ["Run export", "Replay", "Re-execution", "Continuation"]


def test_every_vector_passes():
    pytest.importorskip("cryptography")
    failed = [(f, case) for f, case, ok in vectors.run(SPEC) if ok is not True]
    assert failed == []


def test_the_vectors_subcommand(capsys):
    pytest.importorskip("cryptography")
    assert main(["--vectors", str(SPEC)]) == 0
    assert capsys.readouterr().out.rstrip().endswith("every vector passes")


def test_vectors_skip_sealed_cases_without_the_extra(monkeypatch, capsys):
    monkeypatch.setattr(vectors, "find_spec", lambda name: None)
    assert main(["--vectors", str(SPEC)]) == 0
    out = capsys.readouterr().out
    assert "skip  sealed-export-1.json  all" in out
    assert "skip  exports/  sealed-run-export-1.awere-run" in out
    assert (
        "skip  experiment-export-1.json  experiment-export-1-unread-source.awere-exp"
        in out
    )
    assert "skip  run-export-a3.json  sealed-damaged-tag" in out
    assert out.rstrip().endswith("0 failed, 4 skipped (sealed extra missing)")


def test_vectors_fail_if_every_case_was_skipped(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(vectors, "find_spec", lambda name: None)
    monkeypatch.setattr(
        vectors,
        "FILES",
        {"sealed-export-1.json": vectors.FILES["sealed-export-1.json"]},
    )
    monkeypatch.setattr(vectors, "_exports", lambda *_args, **_kw: ())
    monkeypatch.setattr(vectors, "_experiments", lambda *_args, **_kw: ())
    monkeypatch.setattr(vectors, "_audit_runs", lambda *_args, **_kw: ())
    assert main(["--vectors", str(tmp_path)]) == 1
    assert "0 failed, 1 skipped" in capsys.readouterr().out
