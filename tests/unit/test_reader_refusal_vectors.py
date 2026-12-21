"""Public refusal vectors at operational document entry points."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.store import AuthoredInput, check_attempt_input
from awere.base.canonical import canonical_bytes
from awere.base.launch.bootstrap import BootstrapError, parse_bootstrap
from awere.base.refusal import Refused
from awere.experiment import named, operations
from awere.experiment.directory import Experiment
from awere.experiment.index import parse_index
from awere.runs import read_changes, read_spec
from tests.support.vectors import VECTOR_DIRECTORY
from tests.unit.test_release import VECTORS, _input, _layout

CASES = json.loads((VECTOR_DIRECTORY / "a3-reader-refusals.json").read_bytes())
INDEX = json.loads((VECTOR_DIRECTORY / "experiment-index-1.json").read_bytes())


@pytest.mark.parametrize(
    "case",
    [
        case
        for case in INDEX["cases"]
        if case["name"] in {"missing-releases", "missing-data", "unknown-extra"}
    ],
    ids=lambda c: c["name"],
)
def test_closed_index(case: dict[str, Any], tmp_path: Path) -> None:
    with pytest.raises(Refused) as refused:
        parse_index(tmp_path, canonical_bytes(case["document"]))
    assert refused.value.refusal.code == case["expected"]


@pytest.mark.parametrize("case", CASES["release"], ids=lambda c: c["name"])
def test_release_refusals(case: dict[str, Any], tmp_path: Path) -> None:
    source, destination = tmp_path / "source", tmp_path / "out"
    _layout(
        source,
        _input(
            next(
                c
                for c in VECTORS["cases"]
                if c["name"] == "two-components-with-foreign-schema"
            )
        ),
    )
    if remove := case.get("remove_schema"):
        schema, _, version = remove.partition("@")
        (source / "schemas" / schema / f"{version}.json").unlink()
        manifest = source / "awere-release.json"
        document = json.loads(manifest.read_bytes())
        document["schemas"] = [
            entry
            for entry in document["schemas"]
            if (entry["id"], entry["version"]) != (schema, version)
        ]
        manifest.write_bytes(canonical_bytes(document))
    experiment = Experiment.create(destination)
    for path, document in case["pool"].items():
        target = experiment.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(canonical_bytes(document))
    index_before = experiment.index_path.read_bytes()
    with pytest.raises(Refused) as refused:
        operations.install(
            experiment, source, components=tuple(case.get("components", ()))
        )
    assert refused.value.refusal.code == case["expected"]
    assert experiment.index_path.read_bytes() == index_before


@pytest.mark.parametrize("case", CASES["experiment"], ids=lambda c: c["name"])
def test_experiment_refusals(case: dict[str, Any], tmp_path: Path) -> None:
    assert case["operation"] == "init", case
    old = tmp_path / "old"
    old.mkdir()
    for path, text in case["files"].items():
        (old / path).write_text(text)
    with pytest.raises(Refused) as refused:
        Experiment.create(old)
    assert refused.value.refusal.code == case["expected"]
    for path, text in case["files"].items():
        assert (old / path).read_text() == text


@pytest.mark.parametrize("kind", ["run_spec", "change_set"])
@pytest.mark.parametrize("case", CASES["authored"]["cases"], ids=lambda c: c["name"])
def test_authored_headers(kind: str, case: dict[str, Any], tmp_path: Path) -> None:
    document = CASES["authored"][kind + "_base"] | case.get("set", {})
    if "remove" in case:
        del document[case["remove"]]
    path = tmp_path / "input.json"
    path.write_bytes(canonical_bytes(document))
    reader = read_spec if kind == "run_spec" else read_changes
    with pytest.raises(Refused) as refused:
        reader(path)
    assert refused.value.refusal.code == case["expected"]
    if "pointer" in case:
        assert refused.value.refusal.pointer == case["pointer"]
    if "detail" in case:
        assert case["detail"] in refused.value.refusal.why


def _text(value: dict[str, Any] | str) -> str:
    if isinstance(value, str):
        return value
    return (
        value.get("initial", "")
        + value["repeat"] * value["count"]
        + value.get("final", "")
    )


@pytest.mark.parametrize("case", CASES["stored_input"], ids=lambda c: c["name"])
def test_stored_input_refusals(case: dict[str, Any]) -> None:
    with pytest.raises(Refused) as refused:
        if "attempt_payload" in case:
            history = SimpleNamespace(
                run_id="R",
                observed=SimpleNamespace(
                    attempts=lambda: [("R:attempt-1", case["attempt_payload"])]
                ),
            )
            kind = "run_spec" if case["operation"] == "add spec --from-run" else None
            named.recorded(cast(Any, history), kind=kind)
        elif "name_argument" in case:
            named.check_name(case["name_argument"])
        else:
            authored = AuthoredInput.from_bytes(
                case["kind"], None, _text(case["text"]).encode()
            )
            check_attempt_input(
                "R", 1, {case["payload_member"]: _text(case["payload_value"])}, authored
            )
    assert refused.value.refusal.code == case["expected"]
    if "limit" in case:
        assert (
            "64 MiB" if case["limit"] == 2**26 else "32 MiB"
        ) in refused.value.refusal.why


def test_bootstrap_refuses_unsupported_major() -> None:
    case = CASES["other_headers"][0]
    with pytest.raises(BootstrapError) as refused:
        parse_bootstrap(canonical_bytes(case["document"]))
    assert getattr(refused.value, "code", None) == case["expected"]
