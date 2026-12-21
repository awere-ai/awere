"""Mechanical checks for the public vocabulary."""

from __future__ import annotations

import argparse
import ast
import importlib
import importlib.util
import inspect
import json
import re
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from awere_sdk._authoring import framework

from awere.attempt.records import RECORD_TYPES
from awere.cli.parser import build_parser
from awere.component_conformance.faults import CODES
from awere.formats import FORMATS
from tests.support.cli_documents import _spec, versions
from tests.unit.api_baseline import STABLE_MODULES

ROOT = Path(__file__).parents[2]
CODE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)+\Z")
FORMAT = re.compile(r"awere(?:\.[a-z][a-z0-9]*(?:-[a-z0-9]+)*)+\Z")
# The Not column in notes/VOCABULARY.md section 2 pairs these words with their
# replacements. Section 1 covers abbreviations.
RETIRED = re.compile(
    r"archive|artifact|secret|replayable|replayability|folder|sched|seq|lockfile|orchestrator|label",
    re.I,
)
RETIRED_PHRASE = re.compile(r"deviation set|portable run evidence", re.I)
TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)*")


def _retired(text: str) -> list[str]:
    # Vocabulary section 2 uses ZIP archive for the generic container.
    text = re.sub(r"\bZIP archives?\b", "ZIP container", text, flags=re.I)
    # S6A names the local run-spec key a component label.
    text = re.sub(r"\bcomponent labels?\b", "component key", text, flags=re.I)
    bad = []
    for token in TOKEN.findall(text):
        words = re.split(r"[-_]", re.sub(r"([a-z])([A-Z])", r"\1_\2", token).lower())
        words = [word.rstrip("s") if word.endswith("s") else word for word in words]
        if any(RETIRED.fullmatch(word) for word in words):
            bad.append(token)
    if RETIRED_PHRASE.search(text):
        bad.append("retired phrase")
    return bad


def test_terms_table_covers_words_rejected_by_vocabulary_filter() -> None:
    section = (
        (ROOT / "notes/VOCABULARY.md")
        .read_text()
        .split("## 2. Terms\n", 1)[1]
        .split("\n## ", 1)[0]
    )
    table = section.split("| Term | Meaning | Not |\n|---|---|---|\n", 1)[1]
    rows = table.split("\n\n", 1)[0].splitlines()
    not_cells = [row.rsplit("|", 2)[1] for row in rows]
    documented = set(TOKEN.findall(" ".join(not_cells).lower()))
    missing = set(RETIRED.pattern.split("|")) - {"sched", "seq"} - documented
    assert not missing, sorted(missing)


def test_refusal_and_notice_codes_are_subject_problem() -> None:
    # S11 §11.1 distinguishes the SDK's executable version check from the
    # format reader's refusal in S0 §0.4.
    with pytest.raises(framework.Refused) as refused:
        framework.find_awere(
            (sys.executable, "-c", "print('awere 1.0.0')"), "checking the SDK release"
        )
    release_refusal = refused.value.refusals[0].code

    codes: set[str] = set(CODES)
    roots = [ROOT / "src", *(ROOT / "packages").glob("*/src")]
    for root in roots:
        for path in root.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Call):
                    name = (
                        node.func.id
                        if isinstance(node.func, ast.Name)
                        else node.func.attr
                        if isinstance(node.func, ast.Attribute)
                        else ""
                    )
                    if name in {
                        "Refusal",
                        "Notice",
                        "refuse",
                        "refused",
                        "engineering",
                        "validity",
                        "_refused",
                        "ScenarioFault",
                        "PoolError",
                        "ProtocolViolation",
                        "MessageError",
                        "FramingError",
                    }:
                        candidates = list(node.args[:1]) + [
                            keyword.value
                            for keyword in node.keywords
                            if keyword.arg == "code"
                        ]
                        for candidate in candidates:
                            if isinstance(candidate, ast.Constant) and isinstance(
                                candidate.value, str
                            ):
                                codes.add(candidate.value)
                if isinstance(node, ast.Dict):
                    for key, value in zip(node.keys, node.values, strict=True):
                        if (
                            isinstance(key, ast.Constant)
                            and key.value == "code"
                            and isinstance(value, ast.Constant)
                            and isinstance(value.value, str)
                        ):
                            codes.add(value.value)
    for path in (ROOT / "spec/vectors").glob("host-protocol-*.json"):

        def expected_codes(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if key in {"error", "refused"} and isinstance(child, str):
                        codes.add(child)
                    elif key != "ok":
                        expected_codes(child)
            elif isinstance(value, list):
                for child in value:
                    expected_codes(child)

        for case in json.loads(path.read_text())["cases"]:
            expected_codes(case["expected"])
    assert len(codes) > 150
    for code in codes:
        assert CODE.fullmatch(code) and not code.startswith(
            ("invalid_", "unknown_", "unconnected_")
        ), code
        assert not _retired(code), code
        if re.search(r"(?:^|_)versions?(?:_|$)", code) and code.endswith(
            ("unsupported", "unknown")
        ):
            assert code in {"version_unsupported", release_refusal}, code


def test_current_format_identifiers_and_versions() -> None:
    for entry in FORMATS:
        identifier = entry.identifier_text()
        if "<document>" in identifier or identifier.startswith("journal record"):
            continue  # registry families; concrete members checked below
        assert FORMAT.fullmatch(identifier), identifier
        expected = (
            "1.0" if identifier in {"awere.host-protocol", "awere.bootstrap"} else "1"
        )
        assert entry.version_cell() == expected, identifier
        if identifier == "awere.host-protocol":
            assert entry.reads_cell() == "1.0"
        elif identifier == "awere.bootstrap":
            assert entry.reads_cell() == "1.x"
        elif "." in expected:
            assert entry.reads_cell() == expected, identifier
    for identifier, version in versions().items():
        assert FORMAT.fullmatch(identifier) and version == 1
    for root in [
        ROOT / "spec/schema",
        *(ROOT / "packages").glob("*/src/**/schemas"),
        ROOT / "examples",
    ]:
        for path in root.rglob("*.json"):
            document = json.loads(path.read_text())
            if isinstance(document, dict) and document.get("format") == "awere.schema":
                assert document["format_version"] == 1, path
                if document["id"].startswith("awere."):
                    assert document["version"] == "1.0", path
                for name, definition in document["types"].items():
                    if definition.get("type") == "union":
                        # Preserve the discriminants of the report and journal
                        # writers and of a credential identity, which is told apart
                        # by its `use`; renaming them would change stored bytes.
                        by = {
                            ("awere.cli", "Conformance"): "suite",
                            ("awere.install-journal", "Entry"): "pool",
                            ("awere.journal-record", "Network"): "phase",
                            ("awere.journal-record", "Resumed"): "from",
                            ("awere.lock", "CredentialIdentity"): "use",
                            ("awere.run-spec", "CredentialIdentity"): "use",
                        }.get((document["id"], name), "kind")
                        assert definition["by"] == by, path


def test_journal_and_cli_events_use_transition_or_thing_names() -> None:
    things = {
        "evidence",
        "violation",
        "dynamic_instance",
        "pending_end",
        "framework_event",
    }
    for name, record in RECORD_TYPES.items():
        assert name.startswith("run.") and re.fullmatch(
            r"run\.[a-z]+(?:_[a-z]+)*", name
        )
        suffix = name.removeprefix("run.")
        assert (
            suffix in (*things, "network")
            or suffix.endswith(("ed", "up"))
            or suffix == "held"
        ), name
        assert FORMAT.fullmatch(record.format)
        assert record.version == 1
    schema, _ = _spec()
    event = cast(dict[str, Any], schema.document)["types"]["Event"]  # type: ignore[index]
    assert set(event["variants"]) == {  # type: ignore[index]
        "started",
        "command_applied",
        "checkpoint_published",
        "resumed",
        "held",
        "console_closed",
        "ended",
    }


def test_spec_and_docs_do_not_use_retired_terms() -> None:
    bad = []
    paths = [ROOT / "README.md", ROOT / "CHANGELOG.md"]
    for root in [ROOT / "spec", ROOT / "docs", ROOT / "examples", ROOT / "packages"]:
        paths.extend(root.rglob("*.md"))
    for path in paths:
        source = str(path.relative_to(ROOT))
        for number, line in enumerate(path.read_text().splitlines(), 1):
            # External URL paths belong to the publisher. Check the visible link text.
            prose = re.sub(r"\]\(https?://[^)]+\)", "]", line)
            if found := _retired(prose):
                bad.append((source, number, found))
    assert not bad, bad


def test_public_names_and_cli_help_do_not_use_retired_terms() -> None:
    bad = []
    for name in STABLE_MODULES:
        module = importlib.import_module(name)
        for exported in module.__all__:
            if _retired(exported):
                bad.append(f"{name}.{exported}")
            value = getattr(module, exported)
            if inspect.isclass(value) and value.__module__.startswith("awere"):
                members = set(vars(value)) | set(getattr(value, "__annotations__", {}))
                for member in members:
                    if member.startswith("_"):
                        continue
                    if _retired(member):
                        bad.append(f"{name}.{exported}.{member}")
            if callable(value):
                try:
                    parameters = inspect.signature(value).parameters
                except (TypeError, ValueError):
                    continue
                for parameter in parameters:
                    if _retired(parameter):
                        bad.append(f"{name}.{exported}({parameter})")

    def help_text(parser: argparse.ArgumentParser) -> None:
        bad.extend(_retired(parser.format_help()))
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                for child in action.choices.values():
                    help_text(child)

    help_text(build_parser())
    assert not bad, bad


def test_owned_schema_members_do_not_use_retired_names() -> None:
    def walk(value: Any, source: str) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                assert not _retired(key), (source, key)
                walk(item, source)
        elif isinstance(value, list):
            for item in value:
                walk(item, source)

    for path in (ROOT / "spec/schema/awere/schemas").glob("*.json"):
        walk(json.loads(path.read_text())["types"], str(path.relative_to(ROOT)))
    schema, _ = _spec()
    walk(cast(dict[str, Any], schema.document)["types"], "CLI schema")  # type: ignore[index]


def test_sdk_vocabulary_is_current_and_old_names_are_removed() -> None:
    import awere_sdk as sdk
    from awere_sdk.canonical import JsonValue

    from awere import evidence, protocol_conformance

    assert all(
        hasattr(sdk, name)
        for name in ("Input", "TimerEvent", "FileState", "DirectoryState")
    )
    assert all(
        not hasattr(sdk, name)
        for name in ("Item", "Fired", "FileObject", "FolderObject")
    )
    assert (
        "effective" in sdk.Input.__dataclass_fields__
        and "time" not in sdk.Input.__dataclass_fields__
    )
    assert all(
        hasattr(sdk.Context, name)
        for name in (
            "wake_on_replies",
            "wake_on_timers",
            "wake_on_any",
            "insecure_credential",
        )
    )
    assert all(
        not hasattr(sdk.Context, name)
        for name in ("wait_for", "wait_timers", "stop_waiting")
    )
    assert all(
        hasattr(evidence, name) for name in ("CitedObjectReference", "EvidenceReader")
    )
    assert all(
        not hasattr(evidence, name)
        for name in ("ArtifactRef", "EvidenceArchive", "PortableValue")
    )
    # `awere` has its own canonical JSON (`awere.base.canonical`), not the SDK's.
    from awere.base.canonical import JsonValue as FrameworkJsonValue

    assert evidence.JsonValue is FrameworkJsonValue and JsonValue is not None
    assert evidence.EvidenceKind.JOURNAL_RECORD.value == "journal_record"
    # docs/reference/api/schemas.md documents the `sdk.schema` decorator.
    import importlib.util

    assert callable(sdk.schema) and importlib.util.find_spec("awere_sdk.schema") is None
    assert all(
        hasattr(sdk, name)
        for name in (
            *("Struct", "Union", "Schema", "alias", "library", "field"),
            *("Min", "Max", "MinLength", "MaxLength", "Pattern", "MediaTypes"),
            *("Doc", "Name", "In", "Out", "Request", "Serve", "Timer", "Credential"),
            *("Data", "BoundIn", "BoundOut", "BoundRequest", "BoundServe"),
            *("BoundTimer", "BoundCredential", "BoundData", "Reply", "Requested"),
            *("Pending", "Batch", "Scenario", "inject", "send_request"),
        )
    )
    assert all(not hasattr(sdk, name) for name in ("on", "on_timer", "PortValue"))
    assert hasattr(sdk.Context, "set_timer") and not hasattr(sdk.Context, "timer")
    # snapshot() returns the component's state type.
    assert sdk.Component.snapshot.__annotations__["return"] in (
        "S",
        sdk.Component.__type_params__[1],
    )
    assert {"timer", "key", "time"} <= set(sdk.TimerEvent.__dataclass_fields__)
    assert "request" in sdk.Reply.__dataclass_fields__
    from awere_sdk import testing

    assert all(
        hasattr(testing, name)
        for name in ("Driver", "Emitted", "Sent", "Ended", "Snapshot")
    )
    assert hasattr(protocol_conformance, "ProtocolReport")
    assert not hasattr(protocol_conformance, "Report") and not hasattr(
        protocol_conformance, "dump"
    )
    assert importlib.util.find_spec("awere.portable_export") is None
    assert importlib.util.find_spec("awere.resources") is None
    assert importlib.util.find_spec("awere.export") is not None


def test_production_enum_values_use_snake_case() -> None:
    for root in [ROOT / "src", *(ROOT / "packages").glob("*/src")]:
        for path in root.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if not isinstance(node, ast.ClassDef) or not any(
                    isinstance(base, ast.Name) and base.id in {"Enum", "StrEnum"}
                    for base in node.bases
                ):
                    continue
                for member in node.body:
                    if (
                        isinstance(member, ast.Assign)
                        and isinstance(member.value, ast.Constant)
                        and isinstance(member.value.value, str)
                    ):
                        value = member.value.value
                        assert re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", value), (
                            path,
                            node.name,
                            value,
                        )


def test_journal_chain_hash_domains_use_the_format_identity() -> None:
    from unittest.mock import patch

    from awere_sdk.canonical import canonical_bytes

    from awere.storage.repositories.history_index import chain_link, chain_start

    # These documents are hash domains, rather than files with a reader. Their
    # identity must agree with the registry just like a serialized document's.
    with patch(
        "awere.storage.repositories.history_index.canonical_bytes",
        wraps=canonical_bytes,
    ) as encode:
        chain_start("stream")
        chain_link(
            "sha256:" + "0" * 64, "stream", 1, "run.ended", 1, "sha256:" + "1" * 64
        )
    assert encode.call_count == 2
    for call in encode.call_args_list:
        document = call.args[0]
        assert document["format"] == "awere.journal-chain"
        assert FORMAT.fullmatch(document["format"]) and document["version"] == 1
        assert "journal_chain" not in document


def test_vector_case_names_layouts_and_current_members_do_not_use_retired_terms():
    for path in (ROOT / "spec/vectors").glob("*.json"):
        document = json.loads(path.read_text())
        source = str(path.relative_to(ROOT))
        assert not _retired(json.dumps(document.get("layout", ""))), source
        cases = document.get("cases", [])
        if isinstance(cases, dict):
            for name in cases:
                assert not _retired(name), (source, name)
            continue
        for case in cases:
            assert not _retired(case["name"]), (source, case["name"])
            if not path.name.startswith("host-protocol-"):
                continue

            def check_members(value):
                if isinstance(value, dict):
                    for key, child in value.items():
                        assert not _retired(key), (source, case["name"], key)
                        if key != "record":  # arbitrary author evidence is data
                            check_members(child)
                elif isinstance(value, list):
                    for child in value:
                        check_members(child)

            check_members(case["expected"].get("ok", {}))


def test_public_error_literals_do_not_use_retired_terms():
    for root in [ROOT / "src", *(ROOT / "packages").glob("*/src")]:
        for path in root.rglob("*.py"):
            source = str(path.relative_to(ROOT))
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Raise) and node.exc is not None:
                    for value in ast.walk(node.exc):
                        if isinstance(value, ast.Constant) and isinstance(
                            value.value, str
                        ):
                            assert not _retired(value.value), (
                                source,
                                node.lineno,
                                value.value,
                            )


def test_deferred_word_exceptions_do_not_apply_in_unrelated_contexts():
    assert _retired("experiment folder")
    assert _retired("folder")
    assert _retired("Secret")
    assert _retired("secret_unavailable")
    assert _retired("run label")
    assert not _retired("component label")


def test_independent_example_host_protocol_codes_follow_the_same_rules():
    path = ROOT / "examples/own_host/probe/bundle/bin/host"
    codes = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "Violation"
        ):
            if node.args and isinstance(node.args[0], ast.Constant):
                assert isinstance(node.args[0].value, str)
                codes.add(node.args[0].value)
    assert len(codes) >= 10
    for code in codes:
        assert CODE.fullmatch(code) and not code.startswith(("invalid_", "unknown_")), (
            code
        )


def test_study_clock_has_one_name() -> None:
    old = re.compile(r"\bmodel[ -](time|clock)\b", re.I)
    for folder in (
        "spec",
        "docs",
        "src",
        "packages/awere-sdk/src",
        "packages/awere-verify/src",
    ):
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in {".md", ".py", ".svg", ".in", ".js", ".tmpl"}:
                assert not old.search(path.read_text()), path
