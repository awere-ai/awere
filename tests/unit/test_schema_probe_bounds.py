"""Schema detection stays bounded on packed and development bundles."""

from contextlib import contextmanager
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

from awere.base.limits import EXPORT_STRUCTURAL_LIMIT
from awere.base.schema_package import carried_schema
from awere.package.content import Content
from awere.package.inspection import carried_schema_content


def test_schema_detection_skips_oversized_bundle_members(tmp_path):
    candidate = b'{"format":"awere.schema"'
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    with (bundle / "candidate").open("wb") as stream:
        stream.write(candidate)
        stream.truncate(EXPORT_STRUCTURAL_LIMIT + 1)
    assert carried_schema(bundle) is None

    @contextmanager
    def part(_):
        yield iter(
            [
                (
                    SimpleNamespace(path="candidate", size=EXPORT_STRUCTURAL_LIMIT + 1),
                    (candidate,),
                )
            ]
        )

    content = Mock(part=Mock(side_effect=part))
    assert carried_schema_content(cast(Content, content)) is None
    content.part.assert_called_once()
