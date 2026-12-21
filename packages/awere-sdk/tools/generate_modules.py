"""The SDK's development script for its own generated modules.

    python packages/awere-sdk/tools/generate_modules.py [--check]

It regenerates, from the built-in schema package `spec/schema/awere/` of the
repository:

- `awere_sdk/_wire/host_protocol_1.py`: the host's private wire bindings of
  `awere.host-protocol` 1.0 (`awere_sdk._authoring.wire_generate`);
- `awere_sdk/_runs/cli_1.py`: the typed documents of the `awere` command line
  from the CLI schema, as bindings for `awere_sdk.runs`;
- `awere_sdk/dynamic_instances.py`: `awere.dynamic-instances` 1.0 as schema classes, the
  generated module of others' schemas that authors import, with the `__all__` of a
  public module;
- `awere_sdk/_probe_schemas.py`: the probe's schemas `awere.probe.*` as schema classes.

The files are checked in and never edited by hand. With `--check` it writes nothing
and exits 1 when a file is not what it would write; the SDK's tests run that check.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "awere_sdk"
BUILTINS = Path(__file__).resolve().parents[3] / "spec" / "schema" / "awere" / "schemas"
PROBE_SCHEMAS = (
    "probe.answer-1.0.json",
    "probe.ask-1.0.json",
    "probe.binary-1.0.json",
    "probe.command-1.0.json",
    "probe.config-1.0.json",
    "probe.document-1.0.json",
    "probe.out-1.0.json",
)


def outputs() -> dict[Path, str]:
    """Every generated file and its text."""
    from awere_sdk._authoring.generate import generate_module
    from awere_sdk._authoring.wire_generate import generate_bindings
    from awere_sdk._lang.document import read_schema
    from awere_sdk.canonical import parse_json_bytes

    protocol = BUILTINS / "host-protocol-1.0.json"
    dynamic = BUILTINS / "dynamic-instances-1.0.json"
    cli = BUILTINS / "cli-1.0.json"
    return {
        PACKAGE / "_runs" / "cli_1.py": generate_bindings(read_schema(cli), cli.name),
        PACKAGE / "_wire" / "host_protocol_1.py": generate_bindings(
            read_schema(protocol), protocol.name
        ),
        PACKAGE / "dynamic_instances.py": _public(
            generate_module(
                [parse_json_bytes(dynamic.read_bytes())],
                title="awere.dynamic-instances 1.0, the built-in schema of the ports"
                " of dynamic instances (S3 3.8)",
            ),
            DYNAMIC_INSTANCES_DOC,
        ),
        PACKAGE / "_probe_schemas.py": generate_module(
            [
                parse_json_bytes((BUILTINS / name).read_bytes())
                for name in PROBE_SCHEMAS
            ],
            title="the schemas of the conformance probe (spec/conformance/probe.md)",
        ),
    }


DYNAMIC_INSTANCES_DOC = """Messages for adding and removing instances during a run.

The manager of a dynamic group sends `DynamicInstanceAdd` or `DynamicInstanceRemove` on
its dynamic-instance request port. AWERE answers on the reply port with
`DynamicInstanceAdded`, `DynamicInstanceRemoved` or `DynamicInstanceRefused`. These are
the types of the built-in schema `awere.dynamic-instances` 1.0.
"""


def _public(text: str, doc: str) -> str:
    """A generated module with `__all__` (its classes, `type` aliases and handles) and
    a docstring for readers of the API reference; the generator's own header becomes
    a comment."""
    import re

    header, _, rest = text.partition("\n")
    assert header.startswith('"""') and header.endswith('Do not edit."""'), header
    text = f'"""{doc}"""\n\n# {header.strip(chr(34))}\n{rest}'
    names = re.findall(r"^(?:class|type) (\w+)\b", text, re.MULTILINE)
    names += re.findall(r"^(\w+_?SCHEMA|SCHEMA) = ", text, re.MULTILINE)
    listed = "".join(f'    "{name}",\n' for name in sorted(names))
    text = re.sub(
        r"^(SCHEMA = \w+)$",
        r'\1\n"""The root of this built-in schema."""',
        text,
        flags=re.MULTILINE,
    )
    return f"{text}\n__all__ = [\n{listed}]\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="write nothing; exit 1 if a file is stale"
    )
    options = parser.parse_args(argv)
    stale = []
    for path, text in outputs().items():
        try:
            current = path.read_text(encoding="utf-8")
        except OSError:
            current = None
        if current == text:
            continue
        if options.check:
            stale.append(path)
        else:
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path}")
    for path in stale:
        print(f"{path} is out of date", file=sys.stderr)
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
