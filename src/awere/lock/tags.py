"""The tag registry of the network (spec S9 9.16.3) and the presets and tags that
the routes give each instance at planning (S9 9.7.3).

Network tags use `snake_case` identifiers from `TAGS`; the accepted probe-failure tag
keeps the text template specified in S9 9.16.3. Network tag parameters (an instance,
a count, an address) are sibling members of the tag, never part of the identifier. The format
table `spec/formats.md` lists the registry (`awere.formats`). Pure: a lock's routes
and grants in, presets and tags out; the tags that records give (`network_outside_
execution`, `non_restorable_external_state`, `live_external_calls_in_rerun`,
`uncertain_calls_unacknowledged`) are computed from the records when they are read
(`awere.runs.network`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Tag:
    identifier: str
    parameters: tuple[str, ...]
    condition: str
    defined: str


TAGS: tuple[Tag, ...] = (
    Tag(
        "mediator_unconfined",
        (),
        "the debug mediator runs without Landlock",
        "S9 9.6.3",
    ),
    Tag(
        "containment not as claimed: probe ID failed",
        ("probe",),
        "a named preflight probe failure was accepted; inherited by derives and reruns",
        "S9 9.16.1",
    ),
    Tag(
        "outside_help_possible",
        ("instance",),
        "an instance with a `real` route",
        "S9 9.7.3",
    ),
    Tag(
        "inter_component_covert_channel_possible",
        ("instance",),
        "an instance with a `real` route, when a second instance also has one",
        "S9 9.7.3, 9.12",
    ),
    Tag(
        "wildcard_with_credential",
        ("instance",),
        "an instance with `*` to `real` and a real credential",
        "S9 9.7.3",
    ),
    Tag(
        "loopback_network_route",
        ("instance", "route", "address", "port"),
        "an instance with a route pinned to loopback",
        "S9 9.6.2",
    ),
    Tag(
        "private_network_route",
        ("instance", "address"),
        "an instance with a `private` route",
        "S9 9.6.2",
    ),
    Tag(
        "network_outside_execution",
        ("instance", "count"),
        "a request of the instance outside an execution was denied, or one was still"
        " open when its call answered",
        "S9 9.6.8, S7 7.7.1",
    ),
    Tag(
        "non_restorable_external_state",
        (),
        "a `real` route was used live",
        "S9 9.10.5",
    ),
    Tag(
        "uncertain_calls_unacknowledged",
        ("count",),
        "uncertain calls on `side_effects: false` routes were repeated",
        "S9 9.10.7",
    ),
    Tag(
        "live_external_calls_in_rerun",
        ("count",),
        "a derived run or rerun made live requests",
        "S9 9.14",
    ),
    Tag(
        "restore_duplicates_overlapped",
        ("count",),
        "a restore served equal overlapping requests that had different replies",
        "S7 7.12.5",
    ),
    Tag(
        "package_requests_lost",
        ("count",),
        "a restore of network packages lost requests open at the cut",
        "S9 9.6.9",
    ),
    Tag(
        "package_requests_unconsumed",
        ("count",),
        "a restore of network packages, with requests settled and not yet consumed",
        "S9 9.6.9",
    ),
    Tag("package_lost", ("package",), "a network package exited", "S9 9.6.9"),
)
IDENTIFIERS = frozenset(tag.identifier for tag in TAGS)


def probe_failure_tag(probe: str) -> str:
    """The run tag for one explicitly accepted failed probe (S9 9.16.3)."""
    return f"containment not as claimed: probe {probe} failed"


def probe_failure_tags(tags: Sequence[str]) -> tuple[str, ...]:
    """The probe-failure tags a derived run or rerun inherits from its source."""
    return tuple(
        tag
        for tag in tags
        if tag.startswith("containment not as claimed: probe ")
        and tag.endswith(" failed")
    )


type Grants = Mapping[str, Sequence[str]]


def presets(
    routes: Mapping[str, Mapping[str, object]],
    grants: Grants,
    credentialed: Mapping[str, bool],
) -> dict[str, tuple[str, list[dict[str, object]]]]:
    """Each instance's or group's preset and its tags (S9 9.7.3), from the routes it
    lists; `credentialed` says whether it holds a real credential on a route."""

    def live(key: str) -> bool:
        route = routes.get(key, {})
        return route.get("target") == "real" and "recording" not in route

    online = sorted(name for name, listed in grants.items() if any(map(live, listed)))
    result: dict[str, tuple[str, list[dict[str, object]]]] = {}
    for name, listed in sorted(grants.items()):
        tags: list[dict[str, object]] = []
        if name in online:
            tags.append({"tag": "outside_help_possible"})
            if len(online) > 1:
                tags.append({"tag": "inter_component_covert_channel_possible"})
            if "*" in listed and live("*") and credentialed.get(name, False):
                tags.append({"tag": "wildcard_with_credential"})
        for key in listed:
            pin = routes.get(key, {}).get("pin")
            if isinstance(pin, Mapping):
                tags.append(
                    {
                        "tag": "loopback_network_route",
                        "route": key,
                        "address": pin["address"],
                        "port": pin["port"],
                    }
                )
            if routes.get(key, {}).get("private") is True:
                tags.append({"tag": "private_network_route", "address": key})
        result[name] = ("web" if name in online else "offline", tags)
    return result
