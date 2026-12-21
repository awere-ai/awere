"""The version refusal shared by AWERE-owned readers (S0 §0.4)."""

from collections.abc import Callable, Mapping

RUN_SPEC_FORMAT = "awere.run-spec"
RUN_SPEC_FORMAT_VERSION = 1

READS = {
    "awere.bootstrap": "1.x",
    "awere.host-protocol": "1.0",
}
"""Formats for which the accepted versions differ from the default."""


_AUTHORED_SECTIONS = {
    RUN_SPEC_FORMAT: "S6A",
    "awere.change-set": "S10 10.8.1",
    "awere.conformance-scenario": "S2 2.13",
    "awere.manifest": "S2 2.3",
    "awere.release": "S2 2.3.1",
    "awere.experiment": "S7 7.4.1",
}


def version_message(format_id: str, version: object) -> str:
    reads = READS.get(format_id, "1")
    return f"version {version} of {format_id}; this release reads version {reads}."


def version_fix(format_id: str) -> str:
    """How to obtain a supported version, given who writes the format."""
    reads = READS.get(format_id, "1")
    if format_id == "awere.bootstrap":
        return "use a launcher that writes awere.bootstrap version 1.x (S5 5.2.2)"
    section = _AUTHORED_SECTIONS.get(format_id)
    if section is not None:
        return f"write {format_id} version {reads} as described in {section}"
    return f"this release reads only version {reads}; read the data with the release that wrote it"


def version_error(
    format_id: str,
    version: object,
    error: Callable[[str], Exception] = ValueError,
    *,
    fix: str | None = None,
) -> Exception:
    exception = error(version_message(format_id, version))
    setattr(exception, "version_unsupported", True)
    setattr(exception, "code", "version_unsupported")
    fix = fix or version_fix(format_id)
    setattr(exception, "fix", fix)
    return exception


def find_version_error(error: BaseException) -> BaseException | None:
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "version_unsupported", False):
            return error
        following = error.__cause__ or error.__context__
        if following is None:
            break
        error = following
    return None


def check_version(
    document: object,
    format_id: str,
    error: Callable[[str], Exception] = ValueError,
    highest: int | str = 1,
    *,
    member: str = "version",
) -> None:
    """Check format identity and a present version equal to the current version, before interpreting
    content."""
    if not isinstance(document, Mapping) or document.get("format") != format_id:
        raise error(f"not an {format_id} document")
    if member not in document:
        raise error(f"{format_id}: missing required member /{member}")
    version = document[member]
    if type(version) is not type(highest) or version != highest:
        raise version_error(format_id, version, error)
