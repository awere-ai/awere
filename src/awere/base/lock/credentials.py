"""Value-free credential needs, identities and grants (S2 2.3, S6A A.3, S9 9.8)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from awere.base.canonical import JsonValue
from awere.base.lock.reading import (
    DeclarationError,
    choice,
    join,
    mapping,
    members,
    name,
    sequence,
    text,
    unique,
)

CREDENTIAL_USES = (
    "request_signature",
    "oauth2",
    "database",
    "ssh",
    "data_decryption",
    "insecure_plaintext",
)
"""The uses of a manifest need (S2 2.3). Network needs use positions (S9 9.8)."""
NETWORK_USES = ("mediated", "substitution", "substitution_key")
"""The uses of an identity that a route or substitution names (S6A); no need has one."""
SCOPELESS_USES = ("substitution", "substitution_key")
_ID = re.compile(r"[a-z][a-z0-9-]*\Z", re.ASCII)


def credential_id(value: object, path: str) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise DeclarationError(
            path, "expected a credential id matching [a-z][a-z0-9-]*"
        )
    return value


def _scope(value: JsonValue, path: str) -> JsonValue:
    if not isinstance(value, (str, dict)) or not value:
        raise DeclarationError(path, "expected a nonempty scope string or object")
    return value


@dataclass(frozen=True, slots=True)
class CredentialNeed:
    name: str
    use: str
    scope: JsonValue
    destination: bool = False

    def to_document(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "use": self.use,
            "destination" if self.destination else "scope": self.scope,
        }


def credential_needs(
    value: object, path: str, uses: tuple[str, ...] = CREDENTIAL_USES
) -> tuple[CredentialNeed, ...]:
    result = []
    for index, item in enumerate(sequence(value, path)):
        where = join(path, index)
        body = members(
            item, where, required=("name", "use"), optional=("scope", "destination")
        )
        if ("scope" in body) == ("destination" in body):
            raise DeclarationError(
                where, "a need requires exactly one of destination and scope"
            )
        key = "destination" if "destination" in body else "scope"
        result.append(
            CredentialNeed(
                name(body["name"], join(where, "name")),
                choice(body["use"], join(where, "use"), uses),
                _scope(body[key], join(where, key)),
                key == "destination",
            )
        )
    unique([need.name for need in result], path, "credential need names")
    return tuple(sorted(result, key=lambda need: need.name))


@dataclass(frozen=True, slots=True)
class CredentialIdentity:
    use: str
    scope: JsonValue = None
    """A nonempty string or object; None for the uses in `SCOPELESS_USES`."""
    account: str | None = None
    placeholder: str | None = None
    """What a client holds in place of the credential (S9 9.8)."""

    def to_document(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {"use": self.use}
        if self.scope is not None:
            result["scope"] = self.scope
        if self.account is not None:
            result["account"] = self.account
        if self.placeholder is not None:
            result["placeholder"] = self.placeholder
        return result


def credential_identities(
    value: object,
    path: str,
    uses: tuple[str, ...] = (*CREDENTIAL_USES, *NETWORK_USES),
) -> dict[str, CredentialIdentity]:
    result = {}
    for key, item in mapping(value, path).items():
        where = join(path, key)
        credential_id(key, where)
        body = members(
            item,
            where,
            required=("use",),
            optional=("scope", "account", "placeholder"),
        )
        use = choice(body["use"], join(where, "use"), uses)
        if "scope" not in body and use not in SCOPELESS_USES:
            raise DeclarationError(join(where, "scope"), "missing required member")
        if ("placeholder" in body) != (use == "mediated"):
            raise DeclarationError(
                join(where, "placeholder"),
                "missing required member"
                if use == "mediated"
                else "only an identity of the use mediated has a placeholder",
            )
        result[key] = CredentialIdentity(
            use,
            _scope(body["scope"], join(where, "scope")) if "scope" in body else None,
            text(body["account"], join(where, "account"))
            if "account" in body
            else None,
            text(body["placeholder"], join(where, "placeholder"))
            if "placeholder" in body
            else None,
        )
    return result


def credential_grants(value: object, path: str) -> dict[str, str]:
    return {
        name(key, join(path, key)): credential_id(item, join(path, key))
        for key, item in mapping(value, path).items()
    }
