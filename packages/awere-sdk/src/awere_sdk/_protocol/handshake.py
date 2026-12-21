"""Version, feature and limit negotiation (spec S5 5.6). No I/O.

The framework chooses the highest common version, checks the token and the
instance, compares the declarations with the manifest (a hook), takes the
intersection of the features and refuses when a required feature is missing. Limits
are the minimum of both sides, but never below the floors (frame 1 MiB, chunk
64 KiB, window 1).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from awere_sdk._protocol.constants import (
    CHUNK_HEADER_SIZE,
    CHUNK_SIZE_FLOOR,
    EVIDENCE_WINDOW_FLOOR,
    FEATURE_MINOR,
    FRAME_LIMIT_FLOOR,
    FRAMEWORK_FEATURES,
    KNOWN_FEATURES,
    MAJOR,
    SUPPORTED_MINOR_MAX,
)
from awere_sdk._protocol.errors import ProtocolViolation
from awere_sdk._refusal import Refusal, RefusalClass
from awere_sdk._versions import version_message
from awere_sdk._wire import host_protocol_1 as wire

DeclarationCheck = Callable[[wire.Declarations], str | None]
"""Compares the hello declarations with the manifest of the lock (not with lock
overrides). Returns None when they agree, otherwise a text that names the
difference."""

TokenCheck = Callable[[str | None], bool]
"""Checks the optional token in `hello` when the framework profile supplies a check."""


@dataclass(frozen=True)
class FrameworkProfile:
    """What the framework offers on one connection, and what it expects."""

    expected_instance: str
    versions: dict[int, tuple[int, int]] = field(
        default_factory=lambda: {MAJOR: (0, SUPPORTED_MINOR_MAX)}
    )
    features: frozenset[str] = FRAMEWORK_FEATURES
    required_features: frozenset[str] = frozenset()
    """Features that the lock requires, for example `wake_on`."""
    frame_limit: int = 16 << 20
    chunk_size: int = 1 << 20
    evidence_window: int = 8
    max_digests: int = 1024
    max_requests: int = 1024
    max_timers: int = 4096
    heartbeat: wire.Heartbeat | None = None
    staging: str | None = None
    check_declarations: DeclarationCheck | None = None
    check_token: TokenCheck | None = None


@dataclass(frozen=True)
class Accepted:
    welcome: wire.WelcomeBody


@dataclass(frozen=True)
class RefusedHello:
    refusal: Refusal
    failure: wire.FailureBody | None = None
    """A `launch_failure` that the framework records (declaration mismatch)."""

    @property
    def code(self) -> str:
        """`version`, `versions`, `token`, `instance`, `declarations` or `features`."""
        return self.refusal.code


def combine_limits(
    host: wire.HostLimits, profile: FrameworkProfile
) -> wire.FrameworkLimits:
    """The limits in use: minimum of both sides, never below the floors."""
    frame = max(FRAME_LIMIT_FLOOR, min(host.frame_limit, profile.frame_limit))
    chunk = max(CHUNK_SIZE_FLOOR, min(host.chunk_size, profile.chunk_size))
    chunk = min(chunk, frame - CHUNK_HEADER_SIZE)
    window = max(
        EVIDENCE_WINDOW_FLOOR, min(host.evidence_window, profile.evidence_window)
    )
    return wire.FrameworkLimits(
        chunk_size=chunk,
        evidence_window=window,
        frame_limit=frame,
        max_digests=profile.max_digests,
        max_requests=profile.max_requests,
        max_timers=profile.max_timers,
    )


def choose_version(
    hello: wire.HelloBody, profile: FrameworkProfile
) -> wire.VersionChoice | Refusal:
    """The highest common major, then the highest common minor (5.6 item 1)."""
    return choose_from_ranges(
        {key: (span.minor_min, span.minor_max) for key, span in hello.versions.items()},
        profile.versions,
    )


def choose_from_ranges(
    versions: Mapping[str, tuple[int, int]], supported: Mapping[int, tuple[int, int]]
) -> wire.VersionChoice | Refusal:
    """`choose_version` for the host's ranges as `{major: (minor_min, minor_max)}` and
    the framework's. The ranges are nonnegative and ordered, and the choice lies in
    both. The protocol suite's scripted framework calls this too."""
    offered: dict[int, tuple[int, int]] = {}
    for key, (low, high) in versions.items():
        if not key.isascii() or not key.isdecimal() or key != str(int(key)):
            return Refusal(
                "protocol_versions_invalid",
                "hello versions",
                f"the key {key!r} is not a major version in decimal",
                'key `versions` by the major version, for example "1"',
                RefusalClass.ENGINEERING,
            )
        if low < 0 or high < 0 or low > high:
            return Refusal(
                "protocol_versions_invalid",
                "hello versions",
                f"major {key} lists minor_min {low} and minor_max {high}",
                "list a nonempty range of nonnegative minor versions, minor_min up to"
                " minor_max",
                RefusalClass.ENGINEERING,
            )
        offered[int(key)] = (low, high)
    for major in sorted(set(offered) & set(supported), reverse=True):
        low = max(offered[major][0], supported[major][0])
        high = min(offered[major][1], supported[major][1])
        if low <= high:
            return wire.VersionChoice(major=major, minor=high)
    theirs = (
        ", ".join(f"{k}.{a}-{k}.{b}" for k, (a, b) in sorted(offered.items())) or "none"
    )
    return Refusal(
        "version_unsupported",
        "protocol version",
        version_message("awere.host-protocol", theirs),
        f"use a common protocol version: host {theirs}; framework "
        + ", ".join(
            f"{major}.{low}-{major}.{high}"
            for major, (low, high) in sorted(supported.items())
        ),
        RefusalClass.ENGINEERING,
    )


def negotiate(
    hello: wire.HelloBody, profile: FrameworkProfile
) -> Accepted | RefusedHello:
    """Answer a hello with a welcome, or refuse it (5.6)."""
    choice = choose_version(hello, profile)
    if isinstance(choice, Refusal):
        return RefusedHello(choice)
    if profile.check_token is not None and not profile.check_token(hello.token):
        return RefusedHello(
            Refusal(
                "token_invalid",
                "hello token",
                "the bootstrap token is missing or wrong",
                "start the host with the bootstrap file written for this launch",
                RefusalClass.VALIDITY,
            ),
        )
    if hello.instance != profile.expected_instance:
        return RefusedHello(
            Refusal(
                "instance_invalid",
                "hello instance",
                f"the host named instance {hello.instance!r}; this connection serves {profile.expected_instance!r}",
                "start the host with the bootstrap file written for this launch",
                RefusalClass.VALIDITY,
            ),
        )
    if profile.check_declarations is not None:
        difference = profile.check_declarations(hello.declarations)
        if difference is not None:
            return RefusedHello(
                Refusal(
                    "declarations_invalid",
                    "declarations",
                    f"the host's declarations differ from the manifest: {difference}",
                    "rebuild the component so that its declarations match its manifest, or correct the manifest",
                    RefusalClass.ENGINEERING,
                ),
                wire.FailureBody(
                    class_="launch_failure",
                    finder="framework",
                    message=f"declarations differ from the manifest: {difference}",
                ),
            )
    features = {
        feature
        for feature in hello.features & profile.features
        if FEATURE_MINOR.get(feature, 0) <= choice.minor
    }
    missing = profile.required_features - features
    if missing:
        return RefusedHello(
            Refusal(
                "features_unsupported",
                "features",
                f"the lock requires {', '.join(sorted(missing))}, which the host or the framework lacks",
                "use a host that offers the required features, or remove the requirement from the lock",
                RefusalClass.ENGINEERING,
            ),
        )
    heartbeat = profile.heartbeat if "real_component" in features else None
    staging = profile.staging if "shared_object_store" in features else None
    return Accepted(
        wire.WelcomeBody(
            features=frozenset(features),
            heartbeat=heartbeat,
            limits=combine_limits(hello.limits, profile),
            staging=staging,
            version=choice,
        )
    )


@dataclass(frozen=True)
class HostProfile:
    """What a host offers in its hello."""

    instance: str
    implementation: wire.Implementation
    declarations: wire.Declarations
    versions: dict[int, tuple[int, int]] = field(
        default_factory=lambda: {MAJOR: (0, SUPPORTED_MINOR_MAX)}
    )
    features: frozenset[str] = frozenset()
    frame_limit: int = 16 << 20
    chunk_size: int = 1 << 20
    evidence_window: int = 8
    token: str | None = None
    max_object_size: int = 1 << 30
    """The largest object this host accepts from the framework. The default suits a
    host that holds objects in memory; the SDK's host program keeps them as files and
    takes the protocol's largest, `MAX_OBJECT_BYTES` (512 GiB)."""

    def hello_body(self) -> wire.HelloBody:
        return wire.HelloBody(
            declarations=self.declarations,
            features=frozenset(self.features & KNOWN_FEATURES),
            implementation=self.implementation,
            instance=self.instance,
            limits=wire.HostLimits(
                chunk_size=self.chunk_size,
                evidence_window=self.evidence_window,
                frame_limit=self.frame_limit,
            ),
            token=self.token,
            versions={
                str(major): wire.VersionRange(minor_min=low, minor_max=high)
                for major, (low, high) in self.versions.items()
            },
        )


def check_welcome(welcome: wire.WelcomeBody, profile: HostProfile) -> None:
    """A host's duty: the welcome must be one that its hello allows."""
    span = profile.versions.get(welcome.version.major)
    if span is None or not span[0] <= welcome.version.minor <= span[1]:
        raise ProtocolViolation(
            "version_unsupported",
            version_message(
                "awere.host-protocol",
                f"{welcome.version.major}.{welcome.version.minor}",
            ),
        )
    stray = welcome.features - profile.features
    if stray:
        raise ProtocolViolation(
            "welcome_invalid", f"features not offered: {sorted(stray)}"
        )
    later = sorted(
        feature
        for feature in welcome.features
        if FEATURE_MINOR.get(feature, 0) > welcome.version.minor
    )
    if later:
        raise ProtocolViolation(
            "welcome_invalid",
            f"features of a later minor version than {welcome.version.minor}: {later}",
        )
    limits = welcome.limits
    if (
        limits.frame_limit < FRAME_LIMIT_FLOOR
        or limits.chunk_size < CHUNK_SIZE_FLOOR
        or limits.evidence_window < EVIDENCE_WINDOW_FLOOR
        or limits.chunk_size > limits.frame_limit - CHUNK_HEADER_SIZE
    ):
        raise ProtocolViolation("welcome_invalid", "limits below the floors of 5.6")
    if (
        limits.frame_limit > max(profile.frame_limit, FRAME_LIMIT_FLOOR)
        or limits.chunk_size > max(profile.chunk_size, CHUNK_SIZE_FLOOR)
        or limits.evidence_window > max(profile.evidence_window, EVIDENCE_WINDOW_FLOOR)
    ):
        raise ProtocolViolation("welcome_invalid", "limits above the host's own maxima")
    if min(limits.max_digests, limits.max_requests, limits.max_timers) < 1:
        raise ProtocolViolation("welcome_invalid", "bounds below 1")
