"""Check credential override ids; resolve values only before hosts start (S9 9.8)."""

from __future__ import annotations

from collections.abc import Collection, Mapping

from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.lock.lock import Lock


def _routes(lock: Lock) -> list[Mapping[str, object]]:
    routes = lock.network.get("routes", {})
    assert isinstance(routes, Mapping)
    return [route for route in routes.values() if isinstance(route, Mapping)]


def _rules(route: Mapping[str, object]) -> list[Mapping[str, object]]:
    rules = route.get("substitutions", [])
    return (
        [rule for rule in rules if isinstance(rule, Mapping)]
        if isinstance(rules, list)
        else []
    )


def _route_identities(lock: Lock) -> set[str]:
    """The identities that the routes name: credentials, and the values and keys of
    substitutions (S9 9.8), which are supplied like a credential."""
    found: set[str] = set()
    for route in _routes(lock):
        credentials = route.get("credentials", [])
        if isinstance(credentials, list):
            found.update(item for item in credentials if isinstance(item, str))
        for rule in _rules(route):
            derived = rule.get("derived")
            for identifier in (
                rule.get("value"),
                derived.get("key") if isinstance(derived, Mapping) else None,
            ):
                if isinstance(identifier, str):
                    found.add(identifier)
    return found


def check_credential_overrides(lock: Lock, overrides: Collection[str]) -> set[str]:
    """Validate override ids and return all granted ids, and those the routes name,
    without accessing values."""
    required = {
        identifier
        for instance in lock.instances.values()
        for identifier in instance.credentials.values()
    }
    required.update(
        identifier
        for group in lock.dynamic_instances
        for identifier in group.credentials.values()
    )
    required |= _route_identities(lock)
    unknown = sorted(set(overrides) - required)
    if unknown:
        raise Refused(
            Refusal(
                "credential_not_granted",
                f"resolving credential {unknown[0]}",
                "no instance or dynamic-instance group grants this credential id",
                "use an id granted by the lock",
                RefusalClass.ENGINEERING,
            )
        )
    return required


def fixed_text(lock: Lock) -> list[tuple[str, str]]:
    """The fixed placeholders and prefixes of the lock, each with what holds it."""
    found = [
        (f"the placeholder of {identifier}", identity.placeholder)
        for identifier, identity in sorted(lock.credential_identities.items())
        if identity.placeholder is not None
    ]
    routes = lock.network.get("routes", {})
    assert isinstance(routes, Mapping)
    for key, route in sorted(routes.items()):
        if not isinstance(route, Mapping):
            continue
        for index, rule in enumerate(_rules(route)):
            where = f"substitution {index} of the route {key}"
            derived = rule.get("derived")
            for text in (
                rule.get("placeholder"),
                derived.get("prefix") if isinstance(derived, Mapping) else None,
            ):
                if isinstance(text, str):
                    found.append((where, text))
    return found


def placeholder_collisions(
    fixed: Collection[tuple[str, str]], values: Mapping[str, str]
) -> None:
    """No fixed placeholder and no prefix equals or contains a credential or a
    substitution value (S9 9.8, `placeholder_collision`). The refusal names the
    holders, never a value."""
    for where, text in fixed:
        for identifier, value in sorted(values.items()):
            if value and value in text:
                raise Refused(
                    Refusal(
                        "placeholder_collision",
                        f"reading the value of credential {identifier}",
                        f"{where} equals or contains it, which would expose it",
                        "choose a placeholder or prefix that holds no credential or"
                        " substituted value",
                        RefusalClass.VALIDITY,
                    )
                )


def credential_utf8(identifier: str, value: str) -> bytes:
    """Validate a credential without including its contents in the refusal."""
    try:
        return value.encode("utf-8")
    except UnicodeEncodeError:
        raise Refused(
            Refusal(
                "credential_invalid",
                f"reading the value of credential {identifier}",
                "the value is not valid UTF-8",
                "supply a UTF-8 credential value",
                RefusalClass.ENGINEERING,
            )
        ) from None


def credential_values(
    lock: Lock,
    overrides: Mapping[str, str],
    prefixes: Collection[tuple[str, str]] = (),
    absent: Collection[str] = (),
    unchecked: set[str] | None = None,
) -> dict[str, str]:
    """The values of every identity that the lock grants or names, read from the
    invocation; `prefixes` are the position prefixes of the granted network needs, each
    with what declares it, which are checked with the lock's fixed placeholders.

    A substitution key may be absent: recorded routes work without it, and planning
    refuses a live route with a rule derived from it (`substitution_key_missing`,
    S9 9.8). `absent` are the identities that only routes which cannot go live name
    (`netrecovery.absent_identities`); their value may be missing too, since no request
    on them originates (S9 9.8)."""
    required = check_credential_overrides(lock, overrides)
    optional = {
        identifier
        for identifier, identity in lock.credential_identities.items()
        if identity.use == "substitution_key"
    }
    optional.update(absent)
    values = {}
    for identifier in sorted(required):
        try:
            value = overrides.get(identifier)
        except Refused as error:
            if unchecked is None or any(
                r.code != "credential_unavailable" for r in error.refusals
            ):
                raise
            unchecked.add(identifier)
            continue
        utf8 = credential_utf8(identifier, value) if isinstance(value, str) else b""
        identity = lock.credential_identities.get(identifier)
        if (
            identity is not None
            and isinstance(value, str)
            and identity.use == "substitution_key"
            and len(utf8) < 32
        ):
            raise Refused(
                Refusal(
                    "substitution_key_short",
                    f"reading substitution key {identifier}",
                    "the key is shorter than 32 bytes in UTF-8",
                    f"supply at least 32 bytes through --credential {identifier}=ENV",
                    RefusalClass.ENGINEERING,
                )
            )
        if identifier in optional and not value:
            if unchecked is not None and identifier in overrides:
                unchecked.add(identifier)
            continue
        if not isinstance(value, str) or not value:
            if unchecked is not None:
                unchecked.add(identifier)
                continue
            raise Refused(
                Refusal(
                    "credential_unavailable",
                    f"resolving credential {identifier}",
                    "the invocation has no nonempty value for this credential",
                    f"use --credential {identifier}=ENV",
                    RefusalClass.ENGINEERING,
                )
            )
        values[identifier] = value
    placeholder_collisions([*fixed_text(lock), *prefixes], values)
    return values
