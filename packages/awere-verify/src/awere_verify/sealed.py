"""S7A 7A.5 and sealed-export-1.json: reading a sealed export with the master key
(vectors/sealed-export-1.json). The only module that imports ``cryptography`` (the extra
`sealed`); HKDF and HMAC are the standard library's."""

import hashlib
import hmac
import io
import zipfile
import zlib

from . import canonical, records
from .wire import EngineeringRefusal, as_dict

CHUNK, TAG = 65536, 16
SUITES = ("aes-256-gcm+hkdf-sha256", "chacha20-poly1305+hkdf-sha256")


def _cipher(suite, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305

    return dict(zip(SUITES, (AESGCM, ChaCha20Poly1305), strict=True))[suite](key)


HEX = r"[0-9a-f]"
ENCRYPTION = records.fields(
    kind=records.enum("aead"),
    suite=records.enum(*SUITES),
    key_id=records.pattern(HEX + "{32}"),
    salt=records.pattern(HEX + "{64}"),
    wrapped_key=records.pattern(HEX + "{96}"),
)
ENVELOPE = records.fields(
    format=records.enum("awere.sealed-export"),
    version=records.anything,
    container=records.fields(
        format=records.enum("awere.run-export", "awere.checkpoint-file"),
        version=records.integer(1),
    ),
    protect_data=records.boolean,
    tags=records.listof(records.text, order=str),
    protection=records.mapof(records.anything),
)


def hkdf(ikm, salt, info, length):
    """HKDF-SHA256 (RFC 5869); an empty salt is 32 zero bytes."""
    prk = hmac.new(salt or bytes(32), ikm, hashlib.sha256).digest()
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out, i = out + block, i + 1
    return out[:length]


def key_id(master):
    """HKDF-SHA256(master, empty salt, `awere-seal/1 key-id`), 16 bytes (sealed-export-1.json)."""
    return hkdf(master, b"", b"awere-seal/1 key-id", 16).hex()


def unwrap(master, option):
    """The data key, unwrapped with the key-wrapping key (sealed-export-1.json)."""
    suite, salt = option["suite"], bytes.fromhex(option["salt"])
    kwk = hkdf(master, salt, b"awere-seal/1 key-wrap " + suite.encode(), 32)
    return _cipher(suite, kwk).decrypt(
        bytes(12), bytes.fromhex(option["wrapped_key"]), b"awere-seal/1 data-key"
    )


def object_name(data_key, salt, path):
    """The stored name `objects/hmac-sha256/<hex>` of an object (S7A 7A.5)."""
    key = hkdf(data_key, salt, b"awere-seal/1 object-name", 32)
    return (
        "objects/hmac-sha256/"
        + hmac.new(
            key, ("sha256:" + path[len("objects/sha256-") :]).encode(), hashlib.sha256
        ).hexdigest()
    )


def open_member(suite, data_key, salt, path, sealed):
    """The plaintext of a sealed member: chunks of 64 KiB, nonce = index (11 bytes) +
    last-chunk flag.
    """
    return b"".join(
        _plaintext_chunks(suite, data_key, salt, path, io.BytesIO(sealed), len(sealed))
    )


def _plaintext_chunks(suite, data_key, salt, path, stream, remaining):
    aead = _cipher(
        suite, hkdf(data_key, salt, b"awere-seal/1 member\x00" + path.encode(), 32)
    )
    ad = b"awere-seal/1 chunk\x00" + salt + path.encode()
    index = 0
    while True:
        size = min(remaining, CHUNK + TAG)
        chunk = stream.read(size)
        if len(chunk) != size:
            raise ValueError(f"sealed member {path} is truncated")
        remaining -= size
        nonce = index.to_bytes(11, "big") + (b"\x00" if remaining else b"\x01")
        yield aead.decrypt(nonce, chunk, ad)
        if not remaining:
            return
        index += 1


class Plaintext(io.RawIOBase):
    """Adapt authenticated chunks to buffered reads and line iteration."""

    def __init__(self, chunks, name):
        self.chunks, self.name = chunks, name
        self.pending = memoryview(b"")

    def readable(self):
        return True

    def readinto(self, buffer):
        from cryptography.exceptions import InvalidTag

        if not self.pending:
            try:
                self.pending = memoryview(next(self.chunks, b""))
            except InvalidTag:
                raise ValueError(f"member {self.name} fails authentication") from None
        length = min(len(buffer), len(self.pending))
        buffer[:length] = self.pending[:length]
        self.pending = self.pending[length:]
        return length


def plaintext_size(size):
    """Plaintext length, or None for an ill-formed sealed length."""
    n = max(1, -(-size // (CHUNK + TAG)))
    plain = size - TAG * n
    return plain if plain >= 0 and max(1, -(-plain // CHUNK)) == n else None


class Sealed:
    """The sealed layer of an Export: checks the envelope and member sizes, then opens
    members with the key.
    """

    def __init__(self, exp, master, format_="awere.run-export"):
        from .container import PROTECTION, TAGS, KeyNeeded, Unreadable

        if any(i.compress_type != zipfile.ZIP_STORED for i in exp.zip.infolist()):
            raise Unreadable("sealed export member is compressed")
        if exp.infos["envelope.json"].file_size > 1024 * 1024:
            raise Unreadable("sealed export envelope is large")
        try:
            env = canonical.decode_canonical(exp.zip.read(exp.infos["envelope.json"]))
        except (
            canonical.DecodeError,
            KeyError,
            ValueError,
            RuntimeError,
            OSError,
            EOFError,
            zipfile.BadZipFile,
            zlib.error,
        ) as e:
            raise Unreadable(
                f"envelope.json cannot be read as canonical awere-json-1: {e}"
            ) from None
        header = as_dict(env)
        enc = as_dict(header.get("protection")).get("encryption")
        for document, formats in (
            (header, ("awere.sealed-export",)),
            (
                as_dict(header.get("container")),
                ("awere.run-export", "awere.checkpoint-file"),
            ),
        ):
            format_id, version = document.get("format"), document.get("version")
            if (
                format_id in formats
                and "version" in document
                and (type(version) is not int or version != 1)
            ):
                raise Unreadable(records.unsupported(format_id, version, "1"))
        if (
            records.check(ENVELOPE, env)
            or records.check(ENCRYPTION, enc)
            or records.check(PROTECTION, env["protection"])
            or any(tag not in TAGS for tag in env["tags"])
        ):
            raise Unreadable(
                "envelope.json is not an awere.sealed-export envelope of version 1"
            )
        if env["container"]["format"] != format_:
            raise Unreadable(
                f"the envelope holds {env['container']}, not an {format_} this "
                "verifier reads"
            )
        bad = [
            n
            for n, i in exp.infos.items()
            if n != "envelope.json" and plaintext_size(i.file_size) is None
        ]
        if bad:
            exp.fail("container", f"sealed members of ill-formed size: {bad[:5]}")
        try:
            from cryptography.exceptions import InvalidTag
        except ImportError:
            raise EngineeringRefusal(
                "a sealed export requires cryptography: install awere-verify[sealed]"
            ) from None
        if master is None:
            raise KeyNeeded("a sealed export: the master key is needed (--key ENV)")
        exp.key_id = enc["key_id"]
        if key_id(master) != enc["key_id"]:
            raise KeyNeeded(
                f"the master key is not the key {enc['key_id']} of this export"
            )
        try:
            self.data_key = unwrap(master, enc)
        except InvalidTag:
            raise Unreadable(
                "the wrapped data key fails authentication with the matching master key"
            ) from None
        except ImportError:
            raise EngineeringRefusal(
                "a sealed export requires cryptography: install awere-verify[sealed]"
            ) from None
        self.envelope = env
        self.suite = enc["suite"]
        self.salt = bytes.fromhex(enc["salt"])

    def stored(self, name):
        """The stored name of a logical member."""
        return (
            object_name(self.data_key, self.salt, name)
            if name.startswith("objects/sha256-")
            else name
        )

    def open(self, name, data):
        """The plaintext of a member; one that fails authentication is unreadable."""
        from cryptography.exceptions import InvalidTag

        try:
            return open_member(self.suite, self.data_key, self.salt, name, data)
        except InvalidTag:
            raise ValueError(f"member {name} fails authentication") from None

    def reader(self, name, stream, size):
        """Read the plaintext as a bounded stream of verified chunks."""
        return io.BufferedReader(
            Plaintext(
                _plaintext_chunks(
                    self.suite, self.data_key, self.salt, name, stream, size
                ),
                name,
            )
        )

    def check(self, exp):
        """S7A 7A.5: the envelope's protect_data, tags and protection equal the
        decrypted root's.
        """
        content = exp.content
        for k in ("protect_data", "tags", "protection"):
            if not canonical.same(self.envelope[k], content[k]):
                exp.fail("container", f"the envelope's {k} differs from the root's")
        if not canonical.same(
            self.envelope["container"],
            {"format": exp.root["format"], "version": exp.root["version"]},
        ):
            exp.fail(
                "container",
                "the envelope's container is not the decrypted root's format and "
                "version",
            )
