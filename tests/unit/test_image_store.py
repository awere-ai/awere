"""The image store: import, verification before unpacking, the store layout, listing and
removal, and the registry client against a fake registry on loopback."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from awere.base.refusal import Refused
from awere.image import store as store_module
from awere.image.operations import import_file, pull
from awere.image.registry import parse_reference
from awere.image.store import Store
from tests.support.image_fixtures import (
    LAYER_TAR,
    build_image,
    build_index,
    digest,
    docker_save,
    file,
    gz,
    registry,
    symlink,
    tar_bytes,
    tar_of_directory,
    write_layout,
)

LAYER_ONE = tar_bytes(
    [file("bin/tool", b"1", 0o755), file("etc/a", b"a"), symlink("l", "bin")]
)
LAYER_TWO = tar_bytes([file("etc/.wh.a", b""), file("etc/b", b"b")])


def code(caught: pytest.ExceptionInfo[Refused]) -> str:
    return caught.value.refusals[0].code


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "store")


@pytest.fixture
def image():
    return build_image([LAYER_ONE, LAYER_TWO])


def test_import_an_oci_layout_directory(tmp_path: Path, store: Store, image) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    info, added = import_file(store, layout)
    assert added and info.digest == image.manifest_digest
    assert (info.path / "manifest.json").read_bytes() == image.manifest_raw
    assert (info.path / "config.json").read_bytes() == image.config_raw
    root = info.path / "rootfs"
    assert (root / "bin/tool").read_bytes() == b"1"
    assert not (root / "etc/a").exists() and (root / "etc/b").exists()
    assert (root / "tmp").is_dir() and (root / "awere").is_dir()
    assert (info.os, info.architecture, info.layers) == ("linux", "amd64", 2)
    assert store.has(image.manifest_digest)
    assert [i.digest for i in store.images()] == [image.manifest_digest]
    assert sorted(os.listdir(store.root)) == [info.path.name]  # no scratch left


def test_import_is_idempotent(tmp_path: Path, store: Store, image) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    import_file(store, layout)
    again, added = import_file(store, layout)
    assert not added and again.digest == image.manifest_digest


def test_import_a_tar_of_a_layout_and_a_gzip_of_it(
    tmp_path: Path, store: Store
) -> None:
    image = build_image([LAYER_ONE], compress=True)
    layout = write_layout(tmp_path / "layout", [image])
    archive = tar_of_directory(layout, tmp_path / "image.tar")
    info, _ = import_file(store, archive)
    assert info.digest == image.manifest_digest
    store.remove(info.digest)
    zipped = tmp_path / "image.tar.gz"
    zipped.write_bytes(gz(archive.read_bytes()))
    info, added = import_file(store, zipped)
    assert added and (info.path / "rootfs/bin/tool").exists()


@pytest.mark.parametrize("links", [False, True])
def test_import_a_docker_save_archive(
    tmp_path: Path, store: Store, links: bool
) -> None:
    archive = docker_save(tmp_path / "save.tar", [LAYER_ONE, LAYER_TWO], links=links)
    info, added = import_file(store, archive)
    assert added and info.source == "docker-save"
    assert (info.path / "rootfs/etc/b").exists()
    # The manifest is made from the content, so the same archive has the same digest.
    manifest = json.loads((info.path / "manifest.json").read_text())
    assert manifest["layers"][0]["digest"] == digest(LAYER_ONE)
    again, added = import_file(store, archive)
    assert not added and again.digest == info.digest


def test_import_picks_among_several_images_and_through_nested_indexes(
    tmp_path: Path, store: Store
) -> None:
    one = build_image([LAYER_ONE])
    two = build_image([LAYER_TWO])
    layout = write_layout(tmp_path / "layout", [one, two])
    with pytest.raises(Refused) as caught:
        import_file(store, layout)
    assert code(caught) == "image_index_digest"
    assert one.manifest_digest in caught.value.refusals[0].why
    info, _ = import_file(store, layout, digest=two.manifest_digest)
    assert info.digest == two.manifest_digest
    with pytest.raises(Refused) as caught:
        import_file(store, layout, digest=digest(b"nothing"))
    assert code(caught) == "image_source_invalid"
    nested = write_layout(tmp_path / "nested", [one], nested=True)
    assert import_file(store, nested)[0].digest == one.manifest_digest


def test_an_index_digest_is_refused_on_import(tmp_path: Path, store: Store) -> None:
    # An index whose descriptor is read as a manifest: parse_manifest refuses it.
    from awere.image.oci import parse_manifest

    raw, index_digest = build_index([build_image([LAYER_ONE])], ["amd64"])
    with pytest.raises(Refused) as caught:
        parse_manifest(raw, index_digest)
    assert code(caught) == "image_index_digest"
    assert "linux/amd64" in caught.value.refusals[0].fix


def test_a_corrupted_layer_is_refused_before_any_layer_is_unpacked(
    tmp_path: Path, store: Store, image, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    second = layout / "blobs/sha256" / image.layer_digests[1][7:]
    data = bytearray(second.read_bytes())
    data[600] ^= 1
    second.write_bytes(bytes(data))

    def unpacker(*args, **kwargs):
        raise AssertionError("unpacking started before every layer was verified")

    monkeypatch.setattr(store_module, "Unpacker", unpacker)
    with pytest.raises(Refused) as caught:
        import_file(store, layout)
    assert code(caught) == "image_digest_mismatch"
    assert store.images() == [] and os.listdir(store.root) == []


def test_a_wrong_manifest_digest_and_a_wrong_config_are_refused(
    tmp_path: Path, store: Store, image
) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    (layout / "blobs/sha256" / image.manifest_digest[7:]).write_bytes(
        image.manifest_raw + b" "
    )
    with pytest.raises(Refused) as caught:
        import_file(store, layout)
    assert code(caught) == "image_digest_mismatch"
    layout2 = write_layout(tmp_path / "layout2", [image])
    (layout2 / "blobs/sha256" / digest(image.config_raw)[7:]).write_bytes(b"{}")
    with pytest.raises(Refused) as caught:
        import_file(store, layout2)
    assert code(caught) == "image_digest_mismatch"


def test_a_layer_that_does_not_match_its_diff_id_is_refused(
    tmp_path: Path, store: Store
) -> None:
    image = build_image([LAYER_ONE], diff_ids=[digest(b"other")])
    with pytest.raises(Refused) as caught:
        import_file(store, write_layout(tmp_path / "layout", [image]))
    assert code(caught) == "image_digest_mismatch"
    assert os.listdir(store.root) == []


def test_unsafe_layers_leave_nothing_in_the_store(tmp_path: Path, store: Store) -> None:
    hostile = build_image([tar_bytes([symlink("e", "/"), file("e/x")])])
    with pytest.raises(Refused) as caught:
        import_file(store, write_layout(tmp_path / "layout", [hostile]))
    assert code(caught) == "image_layer_unsafe"
    assert os.listdir(store.root) == [] and store.images() == []


def test_size_limits_apply_to_import(tmp_path: Path, store: Store, image) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    with pytest.raises(Refused) as caught:
        import_file(store, layout, max_bytes=1000)
    assert code(caught) == "image_too_large"


def test_a_non_linux_image_is_refused(tmp_path: Path, store: Store) -> None:
    windows = build_image([LAYER_ONE], os_name="windows")
    with pytest.raises(Refused) as caught:
        import_file(store, write_layout(tmp_path / "layout", [windows]))
    assert code(caught) == "image_unsupported"


def test_junk_files_are_refused(tmp_path: Path, store: Store) -> None:
    for name, data in (("a.tar", b"junk" * 200), ("b.tar", b""), ("c.json", b"{}")):
        (tmp_path / name).write_bytes(data)
        with pytest.raises(Refused) as caught:
            import_file(store, tmp_path / name)
        assert code(caught) in ("image_source_invalid", "image_layer_malformed")
    with pytest.raises(Refused) as caught:
        import_file(store, tmp_path / "missing")
    assert code(caught) == "image_source_invalid"


def test_a_layout_cannot_name_a_blob_outside_itself(
    tmp_path: Path, store: Store, image
) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    index = json.loads((layout / "index.json").read_text())
    index["manifests"][0]["digest"] = "sha256:" + "0" * 64
    (layout / "index.json").write_text(json.dumps(index))
    with pytest.raises(Refused) as caught:
        import_file(store, layout)
    assert code(caught) == "image_source_invalid"


# -- the store -------------------------------------------------------------------------


def test_remove_and_unknown_digests(tmp_path: Path, store: Store, image) -> None:
    info, _ = import_file(store, write_layout(tmp_path / "layout", [image]))
    # An image whose directories the sandbox-less owner cannot enter must still go.
    os.chmod(info.path / "rootfs/etc", 0o500)
    store.remove(info.digest)
    assert store.images() == [] and os.listdir(store.root) == []
    with pytest.raises(Refused) as caught:
        store.remove(info.digest)
    assert code(caught) == "image_not_found"
    with pytest.raises(Refused) as caught:
        store.remove("sha256:abc")
    assert code(caught) == "image_digest_invalid"


def test_store_location_follows_the_environment(tmp_path: Path) -> None:
    from awere.image.store import store_path

    assert (
        store_path({"AWERE_IMAGE_STORE": str(tmp_path / "s"), "XDG_CACHE_HOME": "/x"})
        == tmp_path / "s"
    )
    assert (
        store_path({"XDG_CACHE_HOME": str(tmp_path)}) == tmp_path / "awere" / "images"
    )
    assert store_path({"XDG_CACHE_HOME": "relative"}).parts[-3:] == (
        ".cache",
        "awere",
        "images",
    )


def test_incomplete_directories_are_not_images_and_dead_scratch_is_swept(
    tmp_path: Path, store: Store, image
) -> None:
    store.root.mkdir()
    store.path_of("sha256:" + "a" * 64).mkdir()
    (store.root / ".tmp-999999999-ab").mkdir()
    (store.root / ".tmp-999999999-ab" / "f").write_text("x")
    assert store.images() == []
    import_file(store, write_layout(tmp_path / "layout", [image]))
    assert not (store.root / ".tmp-999999999-ab").exists()
    assert len(store.images()) == 1


def test_a_concurrent_writer_of_the_same_image_is_not_an_error(
    tmp_path: Path, store: Store, image, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout = write_layout(tmp_path / "layout", [image])
    real = store_module.Unpacker.add_mount_points

    def racing(self):
        real(self)
        # Another process finishes the same image while this one is unpacking.
        other = Store(store.root)
        other_layout = tmp_path / "other-layout"
        if not other_layout.exists():
            write_layout(other_layout, [image])
            monkeypatch.setattr(store_module.Unpacker, "add_mount_points", real)
            import_file(other, other_layout)

    monkeypatch.setattr(store_module.Unpacker, "add_mount_points", racing)
    info, added = import_file(store, layout)
    assert not added and store.has(info.digest)
    assert os.listdir(store.root) == [info.path.name]


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "10.0.0.2", "::1", "::ffff:192.168.1.2"]
)
@pytest.mark.parametrize("source", ["token", "redirect"])
def test_a_non_loopback_registry_cannot_send_requests_to_private_addresses(
    address: str, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    from types import SimpleNamespace
    from unittest.mock import Mock

    from awere.image.registry import Client

    ref = parse_reference("registry.example/a@sha256:" + "1" * 64)
    client = Client(ref)
    real_connect = client._connect
    base = Mock()
    base.getresponse.return_value = SimpleNamespace(
        status=302,
        getheader=lambda name: "https://target.example/data",
        close=lambda: None,
    )

    def connect(parts, *, public_only):
        if parts.hostname == ref.host:
            assert not public_only
            return base
        return real_connect(parts, public_only=public_only)

    def lookup(host, port, **_kwargs):
        assert host == "target.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (address, port))]

    def no_socket(*_args):
        pytest.fail("the client tried to connect to the refused destination")

    monkeypatch.setattr(client, "_connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "socket", no_socket)
    with pytest.raises(Refused, match="non-public address") as caught:
        if source == "token":
            client._authenticate('Bearer realm="https://target.example/token"')
        else:
            client.manifest()
    assert code(caught) == "image_unavailable"


def test_registry_uses_one_deadline_for_all_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    from awere.image import registry as protocol

    now = 100.0

    def monotonic():
        return now

    monkeypatch.setattr(protocol, "time", Mock(monotonic=monotonic))
    client = protocol.Client(parse_reference("registry.example/a@sha256:" + "1" * 64))
    connection = Mock()
    connection.getresponse.return_value.status = 200

    def connect(*_args, **_kwargs):
        client.remaining()
        return connection

    monkeypatch.setattr(client, "_connect", connect)
    first = client._request("manifests/start", {})
    now += protocol.PULL_SECONDS - 1
    assert client.remaining() == 1
    first.close()
    second = client._request("blobs/next", {})
    try:
        now += 1
        with pytest.raises(Refused, match="overall deadline"):
            second.read(1)
        connection.getresponse.return_value.read.assert_not_called()
    finally:
        second.close()
    with pytest.raises(Refused, match="overall deadline"):
        client._request("blobs/after-deadline", {})
    assert connection.request.call_count == 2


# -- references and the registry -------------------------------------------------------

DIGEST = "sha256:" + "ab" * 32


@pytest.mark.parametrize(
    ("text", "host", "repository"),
    [
        (f"python@{DIGEST}", "docker.io", "library/python"),
        (f"python:3.12-slim@{DIGEST}", "docker.io", "library/python"),
        (f"docker.io/library/python@{DIGEST}", "docker.io", "library/python"),
        (f"someone/tool@{DIGEST}", "docker.io", "someone/tool"),
        (f"ghcr.io/o/r@{DIGEST}", "ghcr.io", "o/r"),
        (f"localhost:5000/x@{DIGEST}", "localhost:5000", "x"),
        (f"127.0.0.1:5000/a/b@{DIGEST}", "127.0.0.1:5000", "a/b"),
    ],
)
def test_references(text: str, host: str, repository: str) -> None:
    reference = parse_reference(text)
    assert (reference.host, reference.repository, reference.digest) == (
        host,
        repository,
        DIGEST,
    )


@pytest.mark.parametrize(
    "text",
    [
        "python",
        "python:3.12",
        f"python@sha256:{'a' * 63}",
        f"python@sha512:{'a' * 128}",
        f"UPPER/case@{DIGEST}",
        f"a/../b@{DIGEST}",
        f"a b@{DIGEST}",
        f"host/with%2f@{DIGEST}",
        f"ghcr.io/@{DIGEST}",
    ],
)
def test_bad_references_are_refused(text: str) -> None:
    with pytest.raises(Refused) as caught:
        parse_reference(text)
    assert code(caught) == "image_digest_invalid"


def test_pull_anonymous(tmp_path: Path, store: Store, image) -> None:
    with registry([image]) as server:
        info, added = pull(store, server.reference(image.manifest_digest))
        assert added and info.reference == server.reference(image.manifest_digest)
        assert (info.path / "rootfs/etc/b").exists()
        before = len(server.requests)
        again, added = pull(store, server.reference(image.manifest_digest))
        assert not added and len(server.requests) == before  # no network when present


def test_pull_with_the_token_flow_and_a_blob_redirect(
    tmp_path: Path, store: Store, image
) -> None:
    with registry([image], token="s3cret") as server:
        # The blobs come from another origin: it must not see the token.
        server.redirect_blobs_to = f"http://localhost:{server.port}"
        pull(store, server.reference(image.manifest_digest))
        cdn = [headers for path, headers in server.requests if path.startswith("/cdn/")]
        assert cdn and all("Authorization" not in headers for headers in cdn)
        registry_calls = [h for p, h in server.requests if p.startswith("/v2/")]
        assert any(h.get("Authorization") == "Bearer s3cret" for h in registry_calls)
        assert any(
            p.startswith("/token?") and "scope=repository%3Ateam%2Fapp%3Apull" in p
            for p, _ in server.requests
        )


def test_pull_of_an_index_digest_is_refused(
    tmp_path: Path, store: Store, image
) -> None:
    raw, _ = build_index([image], ["amd64"])
    with registry([image]) as server:
        index_digest = server.add_index(raw)
        with pytest.raises(Refused) as caught:
            pull(store, server.reference(index_digest))
        assert code(caught) == "image_index_digest"
        assert image.manifest_digest in caught.value.refusals[0].fix
    assert os.listdir(store.root) == [] if store.root.exists() else True


def test_pull_checks_every_byte_against_its_digest(
    tmp_path: Path, store: Store, image
) -> None:
    def flip(name: str, data: bytes) -> bytes:
        return data[:-1] + bytes([data[-1] ^ 1])

    with registry([image], corrupt=flip) as server:
        with pytest.raises(Refused) as caught:
            pull(store, server.reference(image.manifest_digest))
        assert code(caught) == "image_digest_mismatch"
    layer = image.layer_digests[0]
    with registry(
        [image], corrupt=lambda n, d: flip(n, d) if n == layer else d
    ) as server:
        with pytest.raises(Refused) as caught:
            pull(store, server.reference(image.manifest_digest))
        assert code(caught) == "image_digest_mismatch"
    with registry(
        [image], corrupt=lambda n, d: d + b"more" if n == layer else d
    ) as server:
        with pytest.raises(Refused) as caught:
            pull(store, server.reference(image.manifest_digest))
        assert code(caught) == "image_digest_mismatch"
    assert store.images() == [] and os.listdir(store.root) == []


def test_pull_of_the_wrong_manifest_is_refused(
    tmp_path: Path, store: Store, image
) -> None:
    other = build_image([LAYER_TWO])
    with registry([image]) as server:
        server.manifests[other.manifest_digest] = server.manifests[
            image.manifest_digest
        ]
        with pytest.raises(Refused) as caught:
            pull(store, server.reference(other.manifest_digest))
        assert code(caught) == "image_digest_mismatch"


def test_pull_unavailable_names_import(tmp_path: Path, store: Store, image) -> None:
    with registry([image]) as server:
        for options in ({}, {"basic": True}):
            for key, value in options.items():
                setattr(server, key, value)
            with pytest.raises(Refused) as caught:
                pull(store, server.reference(digest(b"absent")))
            assert code(caught) == "image_unavailable"
            assert "awere install" in caught.value.refusals[0].fix
    with pytest.raises(Refused) as caught:  # nothing listens
        pull(store, server.reference(image.manifest_digest))
    assert code(caught) == "image_unavailable"


def test_pull_limits_the_declared_size(tmp_path: Path, store: Store, image) -> None:
    with registry([image]) as server:
        with pytest.raises(Refused) as caught:
            pull(store, server.reference(image.manifest_digest), max_bytes=100)
        assert code(caught) == "image_too_large"
        assert not any(p.startswith("/v2/team/app/blobs") for p, _ in server.requests)


def test_layer_media_types_other_than_tar_are_refused(
    tmp_path: Path, store: Store
) -> None:
    from awere.image.oci import parse_manifest

    image = build_image([LAYER_ONE])
    manifest = json.loads(image.manifest_raw)
    manifest["layers"][0]["mediaType"] = (
        "application/vnd.oci.image.layer.nondistributable.v1.tar"
    )
    raw = json.dumps(manifest).encode()
    with pytest.raises(Refused) as caught:
        parse_manifest(raw, digest(raw))
    assert code(caught) == "image_unsupported"
    assert LAYER_TAR  # the supported spelling is the fixture's default


def test_old_unpackings_are_never_reused(tmp_path: Path, store: Store, image) -> None:
    old = store.root / ("sha256-" + image.manifest_digest[7:])
    old.mkdir(parents=True)
    (old / "unpacked.json").write_text("{}")
    assert not store.has(image.manifest_digest)
    info, added = import_file(store, write_layout(tmp_path / "layout", [image]))
    assert added and old != info.path and store.images() == [info]


def test_store_cleanup_validates_before_opening_a_parent(monkeypatch) -> None:
    from unittest.mock import Mock

    fake = Mock(fsencode=os.fsencode)
    monkeypatch.setattr(store_module, "os", fake)
    store = Store(Path("images"))
    for name in (Path("images/.."), Path("other/child")):
        with pytest.raises(Refused):
            store._delete(name)
    assert not fake.mock_calls


def test_layout_member_walk_never_follows_links(monkeypatch) -> None:
    from unittest.mock import Mock, patch

    from awere.image import source

    fake = Mock(wraps=os)
    for flag in ("O_DIRECTORY", "O_RDONLY", "O_CLOEXEC", "O_NOFOLLOW", "O_NONBLOCK"):
        setattr(fake, flag, getattr(os, flag))
    fake.close = Mock()
    fake.open = Mock(side_effect=[42, NotADirectoryError()])
    monkeypatch.setattr(source, "os", fake)
    with patch.object(
        Path, "open", side_effect=AssertionError("path lookup bypassed the walk")
    ):
        with pytest.raises(Refused):
            source.DirectoryArchive(Path("layout")).open_file("sub/member")
    assert fake.open.call_args.args[0] == b"sub"
    assert fake.open.call_args.args[1] & os.O_NOFOLLOW
    assert fake.open.call_args.kwargs["dir_fd"] == 42
    fake.close.assert_called_once_with(42)


@pytest.mark.parametrize("config_size", [1 << 40, 100])
def test_pull_limits_config_and_layers_before_downloading(
    tmp_path, monkeypatch, config_size
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from awere.base.refusal import Refused
    from awere.image import operations
    from awere.image.store import Store

    client = Mock()
    client.manifest.return_value = SimpleNamespace(
        config=SimpleNamespace(size=config_size),
        layers=[SimpleNamespace(size=100)],
    )
    monkeypatch.setattr(operations, "Client", lambda _: client)
    with pytest.raises(Refused) as refused:
        operations.pull(
            Store(tmp_path), "example.test/image@sha256:" + "1" * 64, max_bytes=150
        )
    assert refused.value.refusal.code == "image_too_large"
    client.download.assert_not_called()


def test_image_tar_index_counts_all_entries(tmp_path):
    import tarfile

    from awere.base.refusal import Refused
    from awere.image.source import TarArchive
    from awere.image.stream import Budget

    path = tmp_path / "image.tar"
    with tarfile.open(path, "w") as archive:
        for index in range(3):
            archive.addfile(tarfile.TarInfo(f"unrelated-{index}"))
    with pytest.raises(Refused) as refused:
        TarArchive(path, Budget(1 << 20, 2))
    assert refused.value.refusal.code == "image_too_large"


def test_the_registry_client_refuses_tls_below_1_2() -> None:
    import socket
    import ssl

    from awere.image import registry

    def dial() -> socket.socket:
        raise AssertionError("the test opens no connection")

    connection = registry._RegistryConnection(
        "registry.test", "registry.test", True, dial, None
    )
    context = connection._tls_context
    assert context is not None
    assert context.minimum_version is ssl.TLSVersion.TLSv1_2
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname
