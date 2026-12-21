"""Views (spec S8): the declaration, the manifest, `ctx.view` and its refusals."""

from __future__ import annotations

from typing import Any

import pytest
from engine_support import Base, Holds, item, make

import awere_sdk as sdk
from awere_sdk._manifest import manifest_document
from awere_sdk._wire import host_protocol_1 as wire

FORMAT = sdk.View("example.board", version=2)


def advance(
    engine: Any, sent: list[tuple[str, bool, object]], **item_options: Any
) -> None:
    engine.advance(
        wire.AdvanceBody(
            bound=wire.BoundNone(),
            execution="e",
            inputs=(item(**item_options),),
            t=0,
        ),
        evidence=lambda record, objects: None,
        view=lambda format, sync, data: sent.append((format, sync, data)),
    )


def test_a_view_declaration_is_a_name_and_a_version() -> None:
    assert FORMAT.format == "example.board" and FORMAT.version == 2
    for bad in ("", "has space", "-x", 3):
        with pytest.raises(sdk.AuthorError, match="view format"):
            sdk.View(bad, version=1)  # type: ignore[arg-type]
    for version in (0, -1, True, 1.5):
        with pytest.raises(sdk.AuthorError, match="positive integer"):
            sdk.View("a.b", version=version)  # type: ignore[arg-type]


def test_a_component_writes_current_manifest_with_views_only_when_it_declares_them() -> (
    None
):
    class Plain(Base):
        pass

    class Viewing(Base):
        views = (FORMAT, sdk.View("example.map", version=1))

    assert manifest_document(Plain, "m:Plain")["version"] == 1
    assert "views" not in manifest_document(Plain, "m:Plain")
    document = manifest_document(Viewing, "m:Viewing")
    assert document["version"] == 1
    assert document["views"] == [
        {"format": "example.board", "version": 2},
        {"format": "example.map", "version": 1},
    ]


def test_views_are_a_tuple_of_distinct_formats() -> None:
    class Twice(Base):
        views = (FORMAT, sdk.View("example.board", version=3))

    class Loose(Base):
        views = [FORMAT]  # type: ignore[assignment]

    with pytest.raises(sdk.AuthorError, match="names a format twice"):
        manifest_document(Twice, "m:Twice")
    with pytest.raises(sdk.AuthorError, match="tuple of sdk.View"):
        manifest_document(Loose, "m:Loose")


def test_a_view_goes_through_the_sink_during_advance_only() -> None:
    class C(Base):
        views = (FORMAT,)

        def initialize(self, ctx: sdk.Context, config: Any) -> None:
            with pytest.raises(sdk.AuthorError, match="only available during advance"):
                ctx.view({"x": 1}, format="example.board")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.view({"board": [1, 2]}, format="example.board")
            ctx.view({"move": 3}, format="example.board", sync=False)

    sent: list[tuple[str, bool, object]] = []
    advance(make(C()), sent)
    assert sent == [
        ("example.board", True, {"board": [1, 2]}),
        ("example.board", False, {"move": 3}),
    ]


def test_a_format_the_class_does_not_declare_is_refused() -> None:
    class C(Base):
        views = (FORMAT,)

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.view({}, format="example.other")

    with pytest.raises(sdk.AuthorError, match="does not declare.*example.board"):
        advance(make(C()), [])

    class Silent(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.view({}, format="example.board")

    with pytest.raises(sdk.AuthorError, match="does not declare"):
        advance(make(Silent()), [])


def test_a_view_holds_no_object_and_no_credential() -> None:
    class C(Holds):
        views = (FORMAT,)
        api = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            if input.value == "object":
                ctx.view(
                    {"blob": sdk.Object(b"x", "text/plain")}, format="example.board"
                )
            else:
                ctx.view(
                    {"leak": ctx.insecure_credential(self.api)}, format="example.board"
                )

    engine = make(C(), credentials={"api": "s3cr3t-value"})
    with pytest.raises(sdk.AuthorError, match="holds no objects"):
        advance(engine, [], value="object")
    with pytest.raises(
        sdk.AuthorError, match="the view at .* holds a granted credential"
    ) as raised:
        advance(engine, [], value="credential")
    assert "s3cr3t-value" not in str(raised.value)
