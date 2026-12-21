"""The exceptions of the SDK's public API."""

from __future__ import annotations

import re
from typing import Literal

from awere_sdk.canonical import JsonValue, canonical_bytes


class AuthorError(Exception):
    """The component broke the SDK's contract (for example, a handler is missing)."""


class DeclarationError(AuthorError):
    """A declaration that the SDK refuses, and its fix (pack and check report it as
    `component_declaration_invalid`, with the fix)."""

    def __init__(self, message: str, fix: str) -> None:
        super().__init__(f"{message}; {fix}")
        self._message = message
        self.fix = fix

    def __reduce__(self) -> tuple[object, ...]:
        """Rebuild from the original message before appending the fix."""
        return type(self), (self._message, self.fix), self.__dict__


class SchemaError(AuthorError):
    """A failure to represent a declaration or value in a schema.

    Args:
        message: Description of the schema problem.
        pointer: JSON pointer of the offending member, or the empty
            string for the entire value or an invalid schema class.
    """

    def __init__(self, message: str, pointer: str = "") -> None:
        super().__init__(message)
        self.pointer = pointer


class SchemaPythonError(SchemaError):
    """A schema class or alias has no form in the schema language
    (`schema_python_invalid`, or `schema_name_clash` when `code` says so)."""

    def __init__(self, message: str, code: str = "schema_python_invalid") -> None:
        super().__init__(message)
        self.code = code


class Fail(Exception):
    """Report a component failure with an optional code and diagnosis.

    The framework records this as `component_error` and redacts credentials.

    Args:
        message: Description of the failure.
        code: Stable machine-readable code chosen by the component author.
        diagnosis: The component's account of the cause, as plain JSON data.

    Raises:
        AuthorError: If the diagnosis cannot be represented as AWERE JSON.
    """

    def __init__(
        self,
        message: str,
        code: str | None = None,
        diagnosis: JsonValue = None,
    ) -> None:
        try:
            canonical_bytes(diagnosis)
        except (TypeError, ValueError) as error:
            raise AuthorError(
                f"the diagnosis of a Fail is not plain data ({error}); use text, "
                "numbers, lists and maps"
            ) from None
        super().__init__(message)
        self.message = message
        self.code = code
        self.diagnosis = diagnosis


class Refuse(Exception):
    """Raised by `restore` to refuse a snapshot: a normal answer, not a failure."""


class Invalid(Exception):
    """Reject a configuration in `Component.check_config` at an RFC 6901 pointer."""

    def __init__(self, pointer: str, message: str) -> None:
        if (
            not isinstance(pointer, str)
            or re.fullmatch(r"(?:/(?:[^~/]|~[01])*)*", pointer) is None
        ):
            raise AuthorError("sdk.Invalid requires an RFC 6901 configuration pointer")
        if not isinstance(message, str):
            raise AuthorError("sdk.Invalid requires a text message")
        where = pointer if pointer else "the configuration root"
        super().__init__(f"config_check_failed at {where}: {message}")
        self.pointer = pointer
        self.message = message

    def __reduce__(self) -> tuple[object, ...]:
        """Keep the pointer when another process raised this."""
        return type(self), (self.pointer, self.message), self.__dict__


class NetworkError(ConnectionError):
    """An AWERE condition reported by a network exchange.

    Args:
        code: Condition code from the mediator.
        status: HTTP status of the condition response.
        network: Sequence number of the network settlement, when available.
        resolved: Whether the mediator reports a resolution, when available.
    """

    def __init__(
        self,
        code: str,
        status: int,
        network: int | None = None,
        *,
        resolved: bool | None = None,
    ) -> None:
        self.code = code
        self.status = status
        self.network = network
        self.resolved = resolved
        super().__init__(
            f"AWERE network condition: {code} (HTTP {status}, network {network})"
        )

    def __reduce__(self) -> tuple[object, ...]:
        """Keep the condition when another process raised this."""
        return type(self), (self.code, self.status, self.network), self.__dict__

    @property
    def outcome(self) -> Literal["denied", "failed", "uncertain"]:
        """The retry classification of the mediator condition (S9 9.10.6)."""
        if self.status == 403:
            return "denied"
        if self.status in (502, 504) and self.resolved is True:
            return "failed"
        return "uncertain"


def network_error(exc: BaseException) -> NetworkError | None:
    """Find the first network condition in an exception's traceback chain or group."""
    pending = [exc]
    seen: set[int] = set()
    while pending:
        cause = pending.pop()
        if id(cause) in seen:
            continue
        seen.add(id(cause))
        if isinstance(cause, NetworkError):
            return cause
        if isinstance(cause, BaseExceptionGroup):
            pending.extend(cause.exceptions)
        # An explicit `raise ... from None` hides the context in the traceback.
        if cause.__context__ is not None and not cause.__suppress_context__:
            pending.append(cause.__context__)
        if cause.__cause__ is not None:
            pending.append(cause.__cause__)
    return None
