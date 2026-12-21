"""Read an authored run spec."""

from collections.abc import Mapping
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.lock.reading import DeclarationError
from awere.lock.runspec import RunSpec
from awere.runs.refusals import declaration_refusal


def read_spec(
    path_or_document: Path | str | bytes | Mapping[str, JsonValue],
) -> RunSpec:
    """Read a run spec (`awere.run-spec`) strictly.

    A `Path` or `str` names a JSON file; bytes or a mapping give its contents. The
    run spec is authored as JSON; there is no Python builder.

    Raises:
        Refused: the file is not JSON, or the document breaks the format
            (a validity refusal; its `pointer` is the JSON pointer of the
            offending member).
    """
    document: object = path_or_document
    if isinstance(path_or_document, (str, Path, bytes)):
        try:
            raw = (
                path_or_document
                if isinstance(path_or_document, bytes)
                else Path(path_or_document).read_bytes()
            )
            document = parse_json_bytes(raw)
        except (OSError, ValueError) as error:
            where = (
                "" if isinstance(path_or_document, bytes) else f"{path_or_document}: "
            )
            raise declaration_refusal(
                DeclarationError("", f"{where}{error}"), "the run spec"
            ) from None
    try:
        return RunSpec.from_document(cast(JsonValue, document))
    except DeclarationError as error:
        raise declaration_refusal(error, "the run spec") from None
