"""Envelope encryption of run exports and checkpoint files (S7A 7A.5).

A sealed export is the ordinary ZIP container of its format with every member
encrypted, plus one plaintext member, `envelope.json`, that names the format
inside, protect_data, the tags and the protection document with the
encryption option. The option carries its suite identifier, the master key's
fingerprint, the export's random salt and the wrapped data key; nothing else
about the content is in plaintext.

Construction (byte layouts in spec/vectors/sealed-export-1.json):

- key fingerprint: HKDF-SHA256(master, salt = empty, info = "awere-seal/1
  key-id"), 16 bytes, in hexadecimal;
- key-encryption key: HKDF-SHA256(master, salt, "awere-seal/1 key-wrap " +
  suite), used once to encrypt the random 32-byte data key under the all-zero
  nonce with associated data "awere-seal/1 data-key";
- member key: HKDF-SHA256(data key, salt, "awere-seal/1 member" 0x00 + path);
  member paths are unique, so no two members share a key;
- object names: an object `objects/sha256-<hex>` is stored as
  `objects/hmac-sha256/<HMAC-SHA256(name key, "sha256:<hex>")>`, with the name
  key HKDF-SHA256(data key, salt, "awere-seal/1 object-name"), so a plaintext
  digest never appears;
- member stream: the plaintext is cut into chunks of `CHUNK_BYTES` (the last
  may be shorter; an empty member is one empty chunk). Chunk i is sealed with
  nonce = i as 11 big-endian bytes + 0x01 for the last chunk, else 0x00, and
  associated data "awere-seal/1 chunk" 0x00 + salt + path. A reordered,
  swapped, truncated or extended member fails authentication.

Digests inside the export stay over plaintext (content addressing, closure,
dedup), but they are only inside encrypted members. Without the key a reader can
check the container structure, the envelope and that every member has a
well-formed sealed size; authenticity and content need the key.

AEAD uses the required `cryptography` dependency.
HKDF and HMAC use the standard library.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import io
import os
import re
import zipfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import IO, Literal, Protocol, cast

from awere.base.canonical import canonical_bytes, require_canonical_json
from awere.base.versions import check_version
from awere.values.common import FrozenMap
from awere.values.keys import ExportKey

SEALED_EXPORT_FORMAT = "awere.sealed-export"
SEALED_EXPORT_VERSION = 1
"""Version of the envelope document and the member construction."""
ENVELOPE_PATH = "envelope.json"
CHUNK_BYTES = 65536
"""Plaintext bytes of every member chunk but the last."""
TAG_BYTES = 16
KEY_BYTES = 32
SALT_BYTES = 32
NONCE_BYTES = 12
DEFAULT_SUITE = "aes-256-gcm+hkdf-sha256"
SUITES = {
    "aes-256-gcm+hkdf-sha256": "AESGCM",
    "chacha20-poly1305+hkdf-sha256": "ChaCha20Poly1305",
}
"""AEAD suites by identifier, with the AEAD class that implements each."""

_LABEL = b"awere-seal/1"
_OPTION_FIELDS = {"kind", "suite", "key_id", "salt", "wrapped_key"}
_ENVELOPE_FIELDS = {
    "format",
    "version",
    "container",
    "protect_data",
    "tags",
    "protection",
}
_OBJECT_NAME = re.compile(r"objects/sha256-[0-9a-f]{64}\Z")
_SEALED_OBJECT = re.compile(r"objects/hmac-sha256/[0-9a-f]{64}\Z")
_HEX = re.compile(r"[0-9a-f]*\Z")

type ErrorFactory = Callable[[str], Exception]


class Aead(Protocol):
    """Authenticated encryption with associated data, as one suite implements it."""

    def encrypt(
        self, nonce: bytes, data: bytes, associated_data: bytes | None
    ) -> bytes: ...

    def decrypt(
        self, nonce: bytes, data: bytes, associated_data: bytes | None
    ) -> bytes: ...


class Members(Protocol):
    """ZIP member access shared by plain containers and sealed views."""

    def open(
        self,
        name: str | zipfile.ZipInfo,
        mode: Literal["r", "w"] = "r",
        *,
        force_zip64: bool = False,
    ) -> IO[bytes]: ...

    def read(self, name: str | zipfile.ZipInfo) -> bytes: ...

    def getinfo(self, name: str) -> zipfile.ZipInfo: ...

    def writestr(
        self, zinfo_or_arcname: str | zipfile.ZipInfo, data: bytes
    ) -> None: ...


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    """HKDF-SHA256 (RFC 5869); an empty salt is the hash length of zeros."""
    prk = hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()
    output = b""
    block = b""
    counter = 1
    while len(output) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        output += block
        counter += 1
    return output[:length]


def key_fingerprint(master: bytes) -> str:
    """Key identifier recorded in an export; it reveals nothing about the key."""
    return hkdf_sha256(master, b"", _LABEL + b" key-id", 16).hex()


def aead(suite: str, key: bytes, error: ErrorFactory) -> Aead:
    """AEAD of one suite, from the required `cryptography` package.

    Raises:
        Exception: Built by `error` when the suite is unknown or the required
            dependency is missing from a broken installation.
    """
    name = SUITES.get(suite)
    if name is None:
        raise error(f"encryption suite {suite!r} is not supported by this release")
    if len(key) != KEY_BYTES:
        raise error("encryption keys are 256-bit")
    try:
        module = importlib.import_module("cryptography.hazmat.primitives.ciphers.aead")
    except ImportError as exc:
        raise error(
            "encryption and decryption need cryptography; reinstall awere with its "
            "required dependencies"
        ) from exc
    factory = cast(Callable[[bytes], Aead], getattr(module, name))
    return factory(key)


def chunk_nonce(index: int, final: bool) -> bytes:
    """Nonce of one member chunk: the chunk position and the last-chunk flag."""
    return index.to_bytes(NONCE_BYTES - 1, "big") + (b"\x01" if final else b"\x00")


def sealed_size(plain: int) -> int:
    """Stored size of a member holding `plain` bytes."""
    chunks = max(1, -(-plain // CHUNK_BYTES))
    return plain + chunks * TAG_BYTES


def plain_size(stored: int) -> int | None:
    """Plaintext size of a sealed member, or None when the size is malformed."""
    if stored < TAG_BYTES:
        return None
    chunks = -(-stored // (CHUNK_BYTES + TAG_BYTES))
    plain = stored - chunks * TAG_BYTES
    return plain if sealed_size(plain) == stored else None


@dataclass(frozen=True, slots=True)
class Seal:
    """Keys of one sealed export, derived from its data key.

    Attributes:
        suite: Suite identifier.
        salt: The export's random salt; it also identifies the export.
        option: The encryption option recorded in the protection document.
    """

    suite: str
    salt: bytes
    option: FrozenMap
    # Key material never appears in a representation, a log or a traceback.
    _data_key: bytes = field(repr=False)
    _name_key: bytes = field(repr=False)
    _error: ErrorFactory = field(repr=False)

    @classmethod
    def _from_data_key(
        cls,
        suite: str,
        salt: bytes,
        option: FrozenMap,
        data_key: bytes,
        error: ErrorFactory,
    ) -> Seal:
        name_key = hkdf_sha256(data_key, salt, _LABEL + b" object-name", KEY_BYTES)
        return cls(suite, salt, option, data_key, name_key, error)

    def member_key(self, path: str) -> bytes:
        """Key of one member, bound to its path."""
        return hkdf_sha256(
            self._data_key,
            self.salt,
            _LABEL + b" member\x00" + path.encode("utf-8"),
            KEY_BYTES,
        )

    def associated_data(self, path: str) -> bytes:
        """Associated data of every chunk of one member."""
        return _LABEL + b" chunk\x00" + self.salt + path.encode("utf-8")

    def stored_name(self, path: str) -> str | None:
        """Stored member name of a plaintext member path, or None if invalid."""
        if path == ENVELOPE_PATH:
            return None
        if path.startswith("objects/"):
            if _OBJECT_NAME.fullmatch(path) is None:
                return None
            digest = "sha256:" + path[len("objects/sha256-") :]
            keyed = hmac.new(self._name_key, digest.encode("ascii"), "sha256")
            return "objects/hmac-sha256/" + keyed.hexdigest()
        return path

    def writer(self, archive: zipfile.ZipFile) -> SealedWriter:
        """Sealing view of a ZIP container being written."""
        return SealedWriter(archive, self)


def new_seal(key: ExportKey, suite: str, error: ErrorFactory) -> Seal:
    """Create the keys and encryption option of one new sealed export."""
    # `_material` stays private on purpose: friction on the method that yields a secret.
    master = key._material()
    salt = os.urandom(SALT_BYTES)
    data_key = os.urandom(KEY_BYTES)
    wrapped = aead(suite, _wrapping_key(master, salt, suite), error).encrypt(
        bytes(NONCE_BYTES), data_key, _LABEL + b" data-key"
    )
    option = FrozenMap(
        {
            "kind": "aead",
            "suite": suite,
            "key_id": key_fingerprint(master),
            "salt": salt.hex(),
            "wrapped_key": wrapped.hex(),
        }
    )
    return Seal._from_data_key(suite, salt, option, data_key, error)


def _wrapping_key(master: bytes, salt: bytes, suite: str) -> bytes:
    return hkdf_sha256(
        master, salt, _LABEL + b" key-wrap " + suite.encode("ascii"), KEY_BYTES
    )


def _hex_field(
    value: Mapping[str, object], field: str, size: int, error: ErrorFactory
) -> bytes:
    text = value[field]
    if not isinstance(text, str) or len(text) != 2 * size or not _HEX.fullmatch(text):
        raise error(f"encryption option {field} is malformed")
    return bytes.fromhex(text)


def verify_option(value: object, error: ErrorFactory) -> FrozenMap:
    """Validate an encryption option document; return it canonical."""
    if not isinstance(value, Mapping) or set(value) != _OPTION_FIELDS:
        raise error("encryption option fields are not exact")
    option = cast(Mapping[str, object], value)
    if option["kind"] != "aead":
        raise error("encryption option kind is unsupported")
    if option["suite"] not in SUITES:
        raise error(f"encryption suite {option['suite']!r} is unsupported")
    _hex_field(option, "key_id", 16, error)
    _hex_field(option, "salt", SALT_BYTES, error)
    _hex_field(option, "wrapped_key", KEY_BYTES + TAG_BYTES, error)
    return FrozenMap(dict(option.items()))


def open_seal(option: FrozenMap, key: ExportKey, error: ErrorFactory) -> Seal:
    """Unwrap the data key of one sealed export with the master key.

    Raises:
        Exception: Built by `error` when the key is not the export's key or the
            wrapped data key does not authenticate.
    """
    suite = cast(str, option["suite"])
    salt = bytes.fromhex(cast(str, option["salt"]))
    master = key._material()
    found = key_fingerprint(master)
    if found != option["key_id"]:
        raise error(
            f"the export is encrypted under key {option['key_id']}; the supplied "
            f"key is {found}"
        )
    cipher = aead(suite, _wrapping_key(master, salt, suite), error)
    try:
        data_key = cipher.decrypt(
            bytes(NONCE_BYTES),
            bytes.fromhex(cast(str, option["wrapped_key"])),
            _LABEL + b" data-key",
        )
    except Exception:
        raise error("the wrapped data key does not authenticate") from None
    return Seal._from_data_key(suite, salt, option, data_key, error)


def envelope_document(
    container_format: str,
    container_version: int,
    protect_data: bool,
    tags: tuple[str, ...],
    protection: FrozenMap,
) -> bytes:
    """Canonical bytes of the plaintext envelope of one sealed export."""
    return canonical_bytes(
        {
            "format": SEALED_EXPORT_FORMAT,
            "version": SEALED_EXPORT_VERSION,
            "container": {"format": container_format, "version": container_version},
            "protect_data": protect_data,
            "tags": tags,
            "protection": protection,
        }
    )


@dataclass(frozen=True, slots=True)
class Envelope:
    """Validated plaintext envelope of a sealed export.

    Attributes:
        protect_data: The data protection decision.
        tags: ExportProtection tags the envelope declares.
        protection: ExportProtection document holding the encryption option.
        option: The encryption option.
    """

    protect_data: bool
    tags: list[object]
    protection: dict[str, object]
    option: FrozenMap


def envelope_bytes(archive: zipfile.ZipFile, error: ErrorFactory) -> bytes:
    """Check the physical storage rule before even sniffing the sealed format."""
    if any(info.compress_type != zipfile.ZIP_STORED for info in archive.infolist()):
        raise error("sealed export member is compressed")
    info = archive.getinfo(ENVELOPE_PATH)
    if info.file_size > 1024 * 1024:
        raise error("sealed export envelope is large")
    return archive.read(info)


def read_envelope(
    archive: zipfile.ZipFile,
    infos: Mapping[str, zipfile.ZipInfo],
    container_format: str,
    container_version: int,
    error: ErrorFactory,
) -> Envelope:
    """Read and check the envelope and the stored member structure; no key needed."""
    value = require_canonical_json(envelope_bytes(archive, error))
    check_version(
        value,
        SEALED_EXPORT_FORMAT,
        error,
        highest=SEALED_EXPORT_VERSION,
    )
    if not isinstance(value, dict) or set(value) != _ENVELOPE_FIELDS:
        raise error("sealed export envelope fields are not exact")
    document = cast(dict[str, object], value)
    container = document["container"]
    check_version(
        container,
        container_format,
        error,
        highest=container_version,
    )
    if set(cast(dict[str, object], container)) != {"format", "version"}:
        raise error("sealed export container fields are not exact")
    protection = document["protection"]
    if (
        not isinstance(protection, dict)
        or set(protection) != {"encryption", "redaction", "public_hub_upload"}
        or protection["redaction"] is not None
        or protection["public_hub_upload"] not in ("permitted", "refused")
    ):
        raise error("sealed export envelope protection is malformed")
    option = verify_option(protection["encryption"], error)
    for name, stored in infos.items():
        if name == ENVELOPE_PATH:
            continue
        if name.startswith("objects/") and _SEALED_OBJECT.fullmatch(name) is None:
            raise error("sealed export object member is not a keyed name")
        if plain_size(stored.file_size) is None:
            raise error("sealed export member size is not a sealed size")
    protect_data = document["protect_data"]
    tags = document["tags"]
    if (
        type(protect_data) is not bool
        or not isinstance(tags, list)
        or tags
        not in (
            [],
            ["protected data, public-hub upload permitted"],
            ["host log, public-hub upload permitted"],
        )
    ):
        raise error("sealed export envelope protect_data or tags are malformed")
    return Envelope(protect_data, tags, cast(dict[str, object], protection), option)


class _LogicalInfos(Mapping[str, zipfile.ZipInfo]):
    """Plaintext member index of a sealed container, resolved per lookup.

    Object members are stored under keyed names, which cannot be listed back
    as plaintext paths; the index answers lookups and its length only.
    """

    def __init__(self, reader: SealedReader) -> None:
        self._reader = reader

    def __getitem__(self, name: str) -> zipfile.ZipInfo:
        stored = self._reader.seal.stored_name(name) if isinstance(name, str) else None
        info = self._reader.archive.NameToInfo.get(stored) if stored else None
        if info is None:
            raise KeyError(name)
        logical = zipfile.ZipInfo(name, date_time=info.date_time)
        logical.file_size = cast(int, plain_size(info.file_size))
        logical.compress_size = info.compress_size
        logical.compress_type = zipfile.ZIP_STORED
        logical.create_system = info.create_system
        logical.external_attr = info.external_attr
        return logical

    def __len__(self) -> int:
        return len(self._reader.archive.NameToInfo) - 1

    def __iter__(self) -> Iterator[str]:
        raise TypeError("the members of a sealed container are looked up, not listed")


class SealedReader:
    """Read-only plaintext view of a sealed ZIP container.

    Every read decrypts and authenticates chunk by chunk; a chunk is released
    only after its tag verifies, and the end of a member only after its last
    chunk does.
    """

    def __init__(self, archive: zipfile.ZipFile, seal: Seal) -> None:
        self.archive = archive
        self.seal = seal
        self.NameToInfo = _LogicalInfos(self)

    def getinfo(self, name: str) -> zipfile.ZipInfo:
        return self.NameToInfo[name]

    def open(
        self,
        name: str | zipfile.ZipInfo,
        mode: Literal["r", "w"] = "r",
        *,
        force_zip64: bool = False,
    ) -> IO[bytes]:
        if mode != "r":
            raise self.seal._error("a sealed container is read-only")
        path = name.filename if isinstance(name, zipfile.ZipInfo) else name
        stored = self.seal.stored_name(path)
        info = self.archive.NameToInfo.get(stored) if stored else None
        if info is None:
            raise KeyError(path)
        stream = _UnsealingStream(
            self.archive.open(info, "r"),
            aead(self.seal.suite, self.seal.member_key(path), self.seal._error),
            self.seal.associated_data(path),
            info.file_size,
            self.seal._error,
        )
        return io.BufferedReader(stream, buffer_size=CHUNK_BYTES)

    def read(self, name: str | zipfile.ZipInfo) -> bytes:
        with self.open(name, "r") as stream:
            return stream.read()

    def writestr(self, zinfo_or_arcname: str | zipfile.ZipInfo, data: bytes) -> None:
        raise self.seal._error("a sealed container is read-only")


class SealedWriter:
    """Write-side view: members written through it are sealed when stored."""

    def __init__(self, archive: zipfile.ZipFile, seal: Seal) -> None:
        self.archive = archive
        self.seal = seal

    def getinfo(self, name: str) -> zipfile.ZipInfo:
        raise KeyError(name)

    def read(self, name: str | zipfile.ZipInfo) -> bytes:
        raise self.seal._error("a sealed container is being written")

    def open(
        self,
        name: str | zipfile.ZipInfo,
        mode: Literal["r", "w"] = "r",
        *,
        force_zip64: bool = False,
    ) -> IO[bytes]:
        if mode != "w" or not isinstance(name, zipfile.ZipInfo):
            raise self.seal._error("members of a sealed container are written whole")
        stored = self.seal.stored_name(name.filename)
        if stored is None:
            raise self.seal._error("sealed member path is invalid")
        info = zipfile.ZipInfo(stored, date_time=name.date_time)
        info.compress_type = zipfile.ZIP_STORED
        info.create_system = name.create_system
        info.external_attr = name.external_attr
        stream = _SealingStream(
            self.archive.open(info, "w", force_zip64=True),
            aead(
                self.seal.suite, self.seal.member_key(name.filename), self.seal._error
            ),
            self.seal.associated_data(name.filename),
        )
        return cast(IO[bytes], stream)

    def writestr(self, zinfo_or_arcname: str | zipfile.ZipInfo, data: bytes) -> None:
        with self.open(zinfo_or_arcname, "w") as stream:
            stream.write(data)


class _SealingStream(io.RawIOBase):
    """Seals written bytes chunk by chunk; the last chunk is sealed on close."""

    def __init__(self, target: IO[bytes], cipher: Aead, associated: bytes) -> None:
        super().__init__()
        self._target = target
        self._cipher = cipher
        self._associated = associated
        self._pending = bytearray()
        self._index = 0

    def writable(self) -> bool:
        return True

    def write(self, data: object) -> int:
        view = memoryview(cast(bytes, data)).cast("B")
        position = 0
        while position < len(view):
            if len(self._pending) == CHUNK_BYTES:
                # More data follows, so the held chunk is not the last one.
                self._emit(False)
            take = min(CHUNK_BYTES - len(self._pending), len(view) - position)
            self._pending += view[position : position + take]
            position += take
        return len(view)

    def _emit(self, final: bool) -> None:
        self._target.write(
            self._cipher.encrypt(
                chunk_nonce(self._index, final), bytes(self._pending), self._associated
            )
        )
        self._pending.clear()
        self._index += 1

    def close(self) -> None:
        if not self.closed:
            try:
                self._emit(True)
            finally:
                self._target.close()
        super().close()


class _UnsealingStream(io.RawIOBase):
    """Authenticates and decrypts one sealed member chunk by chunk."""

    def __init__(
        self,
        source: IO[bytes],
        cipher: Aead,
        associated: bytes,
        stored: int,
        error: ErrorFactory,
    ) -> None:
        super().__init__()
        self._source = source
        self._cipher = cipher
        self._associated = associated
        self._remaining = stored
        self._error = error
        self._index = 0
        self._chunk = b""
        self._offset = 0
        if plain_size(stored) is None:
            raise error("sealed member size is not a sealed size")

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: object) -> int:
        target = memoryview(cast(bytearray, buffer)).cast("B")
        while self._offset == len(self._chunk):
            if self._remaining == 0:
                return 0
            self._next()
        count = min(len(target), len(self._chunk) - self._offset)
        target[:count] = self._chunk[self._offset : self._offset + count]
        self._offset += count
        return count

    def _next(self) -> None:
        size = min(self._remaining, CHUNK_BYTES + TAG_BYTES)
        final = size == self._remaining
        data = bytearray()
        while len(data) < size:
            part = self._source.read(size - len(data))
            if not part:
                raise self._error("sealed member is truncated")
            data += part
        try:
            self._chunk = self._cipher.decrypt(
                chunk_nonce(self._index, final), bytes(data), self._associated
            )
        except Exception:
            raise self._error(
                "sealed member does not authenticate: the key, the member or its "
                "position differs, or it was changed or truncated"
            ) from None
        self._offset = 0
        self._index += 1
        self._remaining -= size

    def close(self) -> None:
        if not self.closed:
            self._source.close()
        super().close()
