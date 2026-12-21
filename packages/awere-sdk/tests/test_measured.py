"""A measured component (S4 4.4.2, 4.8 item 8): the manifest and `hello` declare it,
its host offers the feature, its result has no `t_end`, and a delay is a completion
timer that falls due after the call, never activity inside it."""

from __future__ import annotations

from typing import Any

from engine_support import Base, call, item, make, outs, timers_of

import awere_sdk as sdk
from awere_sdk._manifest import declarations, features_of, manifest_document


class Measured(Base):
    duration_source = "measured"

    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        ctx.emit(self.out, "later", after="1/2")


def test_the_declaration_reaches_the_manifest_hello_and_features() -> None:
    document = manifest_document(Measured, "m:Measured")
    assert document["duration_source"] == "measured"
    assert "measured" in document["protocol"]["features"]  # type: ignore[index, operator]
    assert declarations(Measured, 10).duration_source == "measured"
    assert "measured" in features_of(Measured)
    assert manifest_document(Base, "m:Base")["duration_source"] == "declared"
    assert declarations(Base, 10).duration_source == "model"
    assert "measured" not in features_of(Base)


def test_a_measured_result_has_no_end_time_and_a_delay_is_a_timer() -> None:
    body = call(make(Measured()), inputs=(item(at=0),), bound=None)
    assert body.t_end is None and outs(body) == []
    # Under no bound a declared component would emit inside the call at 1/2 s.
    assert sorted(timers_of(body).values()) == [5]


def test_an_unknown_duration_source_is_an_author_error() -> None:
    class Wrong(Base):
        duration_source = "model"  # type: ignore[assignment]

    try:
        manifest_document(Wrong, "m:Wrong")
    except sdk.AuthorError as error:
        assert "declared or measured" in str(error)
    else:
        raise AssertionError("refused")
