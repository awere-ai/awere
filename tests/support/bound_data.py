"""A packaged bound-data reader shared by debug and containment integration tests."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from awere.base.tar import Entry, write_tar_file
from awere.directories.sources import install_data
from awere.localrun.component_pool import ComponentPool, PackageResolver
from awere.localrun.options import AttemptOptions
from awere.localrun.run import RunResult, run_local
from awere.sandbox.planning import SandboxRequest
from tests.support.packing import pack_sdk
from tests.support.run_runs import run
from tests.support.sdk_examples import SCHEMA_POOL

SOURCE = """import json
import os
from pathlib import Path
import awere_sdk as sdk

@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"

class Reader(sdk.Component[Config, int]):
    deterministic = True
    IMAGE_DECLARATION
    corpus = sdk.Data(mount=__MOUNT__, mode="ro", bound=True, optional=__OPTIONAL__)
    tick = sdk.Timer()

    def initialize(self, ctx, config):
        if config.name == "fail":
            raise RuntimeError("intentional failure")
        ctx.set_timer(self.tick, after=1)
        return 0

    @tick.handler
    def on_tick(self, ctx, event):
        path = self.corpus.path
        try:
            added = path / "new-file"
            added.write_text("write")
            added.unlink()
            writable = True
        except OSError:
            writable = False
        ctx.evidence({"content": (path / "file").read_text(), "path": str(path),
            "map": json.loads(os.environ["AWERE_DATA_MOUNTS"]),
            "writable": writable, "scratch": str(ctx.scratch),
            "placed": (ctx.scratch / "relative-corpus").exists()})
        self.state += 1
        ctx.set_timer(self.tick, after=1)
"""


def prepare(
    base: Path,
    *,
    image: str | None = None,
    optional: bool = False,
    bound: bool = True,
    source_kind: str = "digest",
    relative: bool = False,
) -> tuple[dict[str, Any], PackageResolver, Path]:
    source = base / "source"
    source.mkdir(parents=True)
    mount = "relative-corpus" if relative else "/data/bound-input"
    (source / "reader.py").write_text(
        SOURCE.replace(
            "IMAGE_DECLARATION",
            "" if image is None else f"image = sdk.Image({image!r})",
        )
        .replace("__MOUNT__", repr(mount))
        .replace("__OPTIONAL__", repr(optional))
    )
    package = pack_sdk(source, base / "packages" / "reader")
    if optional:
        (package / "data").mkdir()
        write_tar_file(
            package / "data" / "corpus.tar", [Entry("file", False, b"default")]
        )
    host = base / "host-data"
    host.mkdir()
    (host / "file").write_text("experimenter")
    resolver = PackageResolver(
        ComponentPool(base / "pool" / "components"), base, SCHEMA_POOL
    )
    bindings = {}
    if bound:
        if source_kind == "digest":
            digest, _, _ = install_data(base / "pool" / "data", host)
            bindings = {"corpus": {"digest": digest}}
        else:
            bindings = {"corpus": {"path": str(host)}}
    document = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"reader": {"path": str(package)}},
        "instances": {
            "reader": {
                "component": "reader",
                "config": {},
                "launch": {
                    "launcher": "local",
                    "environment": {"AWERE_DATA_MOUNTS": "invalid launch value"},
                },
                "data_bindings": bindings,
            }
        },
        "options": {
            "isolation": "debug" if image is None else "L2",
            "end": {"logical_end": "3"},
            "checkpoints": ["1"],
        },
    }
    return document, resolver, host


def exercise(
    base: Path, image: str, *, optional: bool = False, bound: bool = True
) -> RunResult:
    document, resolver, host = prepare(
        base, image=image, optional=optional, bound=bound
    )
    result = run(
        run_local(
            document,
            resolver,
            base / "run",
            seed=1,
            options=AttemptOptions(sandbox=SandboxRequest()),
        )
    )
    assert result.state == "succeeded", result.failures
    seen = [item.record for item in result.evidence]
    assert seen
    for item in seen:
        assert item["content"] == ("experimenter" if bound else "default")
        assert item["path"] == "/data/bound-input"
        assert item["map"] == {"corpus": "/data/bound-input"}
        assert item["writable"] is False
    assert (host / "file").read_text() == "experimenter"
    return result
