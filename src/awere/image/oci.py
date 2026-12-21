"""The OCI image manifest and configuration, read strictly."""

from __future__ import annotations

from dataclasses import dataclass

from awere.base.canonical import parse_json_bytes
from awere.base.digest import is_digest, sha256_text
from awere.image.errors import fail
from awere.image.stream import MEDIA_LAYER_TAR

MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
INDEX_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
)
CONFIG_TYPES = (
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
)
JSON_LIMIT = 4 << 20
"""The most bytes of a manifest, configuration or index that is read."""
MAX_LAYERS = 256


@dataclass(frozen=True, slots=True)
class Descriptor:
    """A blob a manifest names."""

    media_type: str
    digest: str
    size: int


@dataclass(frozen=True, slots=True)
class Manifest:
    """One platform's image manifest and the bytes it was read from."""

    digest: str
    raw: bytes
    config: Descriptor
    layers: tuple[Descriptor, ...]


@dataclass(frozen=True, slots=True)
class Config:
    """What the store needs of the image configuration."""

    os: str
    architecture: str
    diff_ids: tuple[str, ...]
    created: str | None


def check_digest(text: str) -> str:
    """`text` if it is a `sha256:<64 hex>` digest; otherwise a refusal."""
    if not is_digest(text):
        fail(
            "image_digest_invalid",
            "reading an image digest",
            f"{text[:80]!r} is not `sha256:` and 64 lowercase hexadecimal digits",
            "name the image by the sha256 digest of one platform's manifest",
        )
    return text


def _json(raw: bytes, what: str) -> dict[str, object]:
    if len(raw) > JSON_LIMIT:
        fail(
            "image_manifest_invalid",
            f"reading the {what}",
            f"it is larger than {JSON_LIMIT} bytes",
            "use a well-formed image",
        )
    try:
        value = parse_json_bytes(raw)
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        fail(
            "image_manifest_invalid",
            f"reading the {what}",
            "it is not a JSON object",
            "use a well-formed image",
        )
    return value


def _descriptor(value: object, what: str) -> Descriptor:
    if not isinstance(value, dict):
        fail(
            "image_manifest_invalid",
            "reading the manifest",
            f"the {what} descriptor is not an object",
            "use a well-formed image",
        )
    media = value.get("mediaType")
    digest = value.get("digest")
    size = value.get("size")
    if (
        not isinstance(media, str)
        or not isinstance(digest, str)
        or isinstance(size, bool)
        or not isinstance(size, int)
        or size < 0
        or not is_digest(digest)
    ):
        fail(
            "image_manifest_invalid",
            "reading the manifest",
            f"the {what} descriptor lacks a media type, a sha256 digest or a size",
            "use a well-formed image",
        )
    return Descriptor(media, digest, size)


def describe_index(index: dict[str, object]) -> str:
    """The manifests an index names, as `platform digest` for a refusal's fix."""
    found: list[str] = []
    manifests = index.get("manifests")
    for item in manifests[:20] if isinstance(manifests, list) else []:
        if not isinstance(item, dict):
            continue
        platform = item.get("platform")
        if isinstance(platform, dict) and platform.get("os") == "unknown":
            continue  # an attestation, not an environment
        label = "unknown"
        if isinstance(platform, dict):
            label = "/".join(
                str(platform[key])
                for key in ("os", "architecture", "variant")
                if key in platform
            )
        found.append(f"{label} {item.get('digest')}")
    return "; ".join(found)


def parse_manifest(raw: bytes, digest: str) -> Manifest:
    """The image manifest `raw`, which must have the digest `digest`. An index (a list of
    manifests) is refused: its digest names no single environment."""
    if sha256_text(raw) != digest:
        fail(
            "image_digest_mismatch",
            "checking the manifest",
            f"the manifest hashes to {sha256_text(raw)}, not {digest}",
            "check the digest, or fetch the image again",
        )
    document = _json(raw, "manifest")
    media = document.get("mediaType")
    if media in INDEX_TYPES or ("manifests" in document and "layers" not in document):
        fail(
            "image_index_digest",
            "reading the manifest",
            f"{digest} is an index of several platforms' manifests, which names no"
            " single environment",
            "use the digest of one platform's manifest: " + describe_index(document),
        )
    if media is not None and media not in MANIFEST_TYPES:
        fail(
            "image_unsupported",
            "reading the manifest",
            f"the manifest has the media type {str(media)[:100]!r}",
            "use an OCI or Docker v2 image manifest",
        )
    if document.get("schemaVersion") != 2:
        fail(
            "image_unsupported",
            "reading the manifest",
            "the manifest is not schema version 2",
            "use an OCI or Docker v2 image manifest",
        )
    config = _descriptor(document.get("config"), "config")
    if config.media_type not in CONFIG_TYPES:
        fail(
            "image_unsupported",
            "reading the manifest",
            f"the configuration has the media type {config.media_type[:100]!r}",
            "use an OCI image configuration",
        )
    layers = document.get("layers")
    if not isinstance(layers, list) or not layers or len(layers) > MAX_LAYERS:
        fail(
            "image_manifest_invalid",
            "reading the manifest",
            f"`layers` is not a list of 1 to {MAX_LAYERS} layers",
            "use a well-formed image",
        )
    described = tuple(_descriptor(layer, "layer") for layer in layers)
    for layer in described:
        if layer.media_type not in MEDIA_LAYER_TAR:
            fail(
                "image_unsupported",
                "reading the manifest",
                f"a layer has the media type {layer.media_type[:100]!r}",
                "use layers of media type tar, tar+gzip or tar+zstd",
            )
    return Manifest(digest, raw, config, described)


def parse_config(raw: bytes, layers: int) -> Config:
    """The configuration `raw` of an image with `layers` layers: a Linux image."""
    document = _json(raw, "configuration")
    os_name = document.get("os")
    architecture = document.get("architecture")
    if os_name != "linux":
        fail(
            "image_unsupported",
            "reading the configuration",
            f"the image is for the operating system {str(os_name)[:40]!r}, not linux",
            "use a Linux image",
        )
    rootfs = document.get("rootfs")
    diff_ids: tuple[str, ...] = ()
    if isinstance(rootfs, dict):
        listed = rootfs.get("diff_ids")
        if isinstance(listed, list) and all(
            isinstance(item, str) and is_digest(item) for item in listed
        ):
            diff_ids = tuple(str(item) for item in listed)
    if len(diff_ids) != layers:
        fail(
            "image_manifest_invalid",
            "reading the configuration",
            f"`rootfs.diff_ids` has {len(diff_ids)} entries for {layers} layers",
            "use a well-formed image",
        )
    created = document.get("created")
    return Config(
        "linux",
        architecture if isinstance(architecture, str) else "unknown",
        diff_ids,
        created if isinstance(created, str) else None,
    )
