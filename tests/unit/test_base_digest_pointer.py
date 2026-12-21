"""The framework's digest and JSON pointer helpers (`awere.base.digest`, `awere.base.pointer`)."""

from __future__ import annotations

import hashlib
import io
from pathlib import Path

import pytest

from awere.base import digest, pointer
from awere.base.canonical import canonical_bytes


def test_digests_are_sha256_of_bytes_values_streams_and_files(tmp_path: Path) -> None:
    data = b"x" * (digest.CHUNK + 3)
    expected = "sha256:" + hashlib.sha256(data).hexdigest()
    assert digest.sha256_text(data) == expected
    assert digest.stream_digest(io.BytesIO(data)) == (expected, len(data))
    (tmp_path / "f").write_bytes(data)
    assert digest.file_digest(tmp_path / "f") == expected
    value = {"b": [1, "2"], "a": None}
    assert digest.canonical_digest(value) == digest.sha256_text(canonical_bytes(value))


@pytest.mark.parametrize(
    ("text", "valid"),
    [
        ("sha256:" + "0" * 64, True),
        ("sha256:" + "a" * 64, True),
        ("sha256:" + "A" * 64, False),
        ("sha256:" + "0" * 63, False),
        ("sha256:" + "0" * 64 + "\n", False),
        ("sha512:" + "0" * 64, False),
    ],
)
def test_the_digest_form(text: str, valid: bool) -> None:
    assert digest.is_digest(text) is valid


def test_tokens_checks_a_pointer_from_input() -> None:
    assert pointer.tokens("") == []
    assert pointer.tokens("/") == [""]
    assert pointer.tokens("/a~1b/~0c/0") == ["a/b", "~c", "0"]
    for bad, problem in (("a", "start"), ("/~", "escape"), ("/~2", "escape")):
        with pytest.raises(pointer.PointerError) as raised:
            pointer.tokens(bad)
        assert raised.value.problem == problem
    # Left to right: the first `~` is followed by `~`.
    with pytest.raises(pointer.PointerError):
        pointer.tokens("/~~01")


def test_split_checks_nothing_and_escape_inverts_unescape() -> None:
    assert pointer.split("") == []
    assert pointer.split("/a~1b/~2") == ["a/b", "~2"]
    for name in ("a/b", "~", "~1", "/~0/"):
        assert pointer.unescape(pointer.escape(name)) == name
        assert pointer.tokens("/" + pointer.escape(name)) == [name]
