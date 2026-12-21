"""View verification handles every view size a host may send (S8 8.2, S7A)."""

from __future__ import annotations

import hashlib
import io
import zipfile
from typing import cast

import pytest

from awere.base.canonical import canonical_bytes
from awere.base.viewfiles import MAX_LINE
from awere.export.run_export import RunExportError
from awere.export.sealing import Members
from awere.export.views import check_view_member


def member(
    lines: list[bytes],
) -> tuple[zipfile.ZipFile, zipfile.ZipInfo, dict[str, object]]:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("views/attempt-1/world.jsonl", b"".join(lines))
    archive = zipfile.ZipFile(buffer)
    row: dict[str, object] = {
        "path": "views/attempt-1/world.jsonl",
        "digest": "sha256:" + hashlib.sha256(b"".join(lines)).hexdigest(),
        "lines": len(lines),
        "formats": ["f.x"],
    }
    return archive, archive.getinfo("views/attempt-1/world.jsonl"), row


def line(size: int) -> bytes:
    document = {
        "format": "f.x",
        "version": 1,
        "commit": 1,
        "position": [0, 0],
        "sequence": 1,
        "sync": True,
        "data": {"s": "x" * size},
    }
    return canonical_bytes(document) + b"\n"


@pytest.mark.parametrize("size", [10, 1 << 20, 2 << 20, 16 << 20])
def test_a_view_line_of_any_size_a_host_may_send_verifies(size: int) -> None:
    archive, info, row = member([line(10), line(size)])
    row["lines"] = 2
    check_view_member(cast(Members, archive), info, row)


def test_a_line_beyond_the_bound_is_refused() -> None:
    archive, info, row = member([line(MAX_LINE)])
    with pytest.raises(RunExportError, match="oversized"):
        check_view_member(cast(Members, archive), info, row)


def test_a_last_line_without_its_newline_is_refused() -> None:
    archive, info, row = member([line(10)[:-1]])
    with pytest.raises(RunExportError, match="truncated"):
        check_view_member(cast(Members, archive), info, row)
