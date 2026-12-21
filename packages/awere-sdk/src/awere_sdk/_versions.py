"""The version refusal shared by AWERE-owned readers (S0 §0.4)."""

from collections.abc import Callable, Mapping

from awere_sdk._version import __version__

REQUIRED_AWERE_FIX = (
    f"install awere {__version__}: awere-sdk {__version__} requires the awere release"
    " of its own version"
)
"""The fix when `awere` is not the release of this SDK's version (lockstep: each
release bumps both)."""

READS = {
    "awere.bootstrap": "1.x",
    "awere.host-protocol": "1.0",
}
"""Formats of which this release reads a version other than 1."""


def version_message(format_id: str, version: object) -> str:
    reads = READS.get(format_id, "1")
    return f"version {version} of {format_id}; this release reads version {reads}."


def version_fix(format_id: str) -> str:
    """How to obtain a version the host supports."""
    if format_id == "awere.bootstrap":
        return "use a launcher that writes awere.bootstrap version 1.x (S5 5.2.2)"
    supported = f"this release reads only version {READS.get(format_id, '1')}"
    if format_id == "awere.sdk-state":
        return f"{supported}; rerun to produce current SDK state"
    return f"{supported}; read the data with the release that wrote it"


def version_error(
    format_id: str,
    version: object,
    error: Callable[[str], Exception] = ValueError,
) -> Exception:
    exception = error(version_message(format_id, version))
    setattr(exception, "version_unsupported", True)
    setattr(exception, "code", "version_unsupported")
    fix = version_fix(format_id)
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
    version: int | str = 1,
    *,
    member: str = "version",
) -> None:
    """Check format identity and a present version (`version`) before interpreting
    content."""
    if not isinstance(document, Mapping) or document.get("format") != format_id:
        raise error(f"not an {format_id} document")
    if member not in document:
        raise error(f"{format_id}: missing required member /{member}")
    found = document[member]
    if type(found) is not type(version) or found != version:
        raise version_error(format_id, found, error)
