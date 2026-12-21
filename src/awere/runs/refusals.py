"""Refusals shared by run spec, change set and history readers."""

from awere.base.lock.reading import DeclarationError
from awere.base.lock.selectors import ReservedComponentName
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.versions import find_version_error


def declaration_refusal(error: DeclarationError, what: str) -> Refused:
    """The validity refusal for a document that breaks its format; it carries the
    JSON pointer of the offending member."""
    version = version_refusal(error, f"reading {what}")
    if version is not None:
        return version
    where = f" at {error.pointer}" if error.pointer else ""
    fix = getattr(error, "fix", "correct the member named by the pointer")
    if (
        what == "the run spec"
        and error.pointer == "/options/isolation"
        and error.reason == "missing required member"
    ):
        fix = 'set options.isolation to "debug" (no sandbox) or "L2" (sandboxed)'
    code = "document_invalid"
    if isinstance(error, ReservedComponentName):
        code = "component_name_reserved"
        fix = "refer to a component name with a different first segment"
    return Refused(
        Refusal(
            code,
            f"reading {what}{where}",
            error.reason,
            fix,
            RefusalClass.VALIDITY,
            error.pointer,
        )
    )


def version_refusal(error: BaseException, stopped: str) -> Refused | None:
    """The shared refusal for a marked format-version error, including its causes."""
    version = find_version_error(error)
    if version is None:
        return None
    return Refused(
        Refusal(
            "version_unsupported",
            stopped,
            getattr(version, "reason", str(version)),
            getattr(version, "fix", "rerun on this release"),
            RefusalClass.VALIDITY,
            getattr(version, "pointer", None),
        )
    )
