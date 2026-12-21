"""The schemas of the typing check."""

from typing import Annotated, Literal

import awere_sdk as sdk
from awere_sdk import Object

type Square = Annotated[str, sdk.Pattern("[a-h][1-8]")]
type Piece = Literal["bishop", "king", "knight", "pawn", "queen", "rook"]


@sdk.schema(id="bob.chess.move", version="1.0")
class Move(sdk.Struct):
    """A move of the side to play."""

    source: Square
    target: Square
    promotion: Piece | None = None
    comment: str = sdk.field(
        default="", doc="Free text, never shown to the other side."
    )


@sdk.schema(id="bob.chess.observation", version="1.0")
class Observation(sdk.Union, by="kind"):
    """What the world tells a player."""

    turn: Annotated[int, sdk.Min(0)]


class Board(Observation, variant="board"):
    """The board after the last move."""

    squares: dict[str, Piece] = {}
    image: Annotated[Object, sdk.MediaTypes("image/png")] | None = None


class Over(Observation, variant="over"):
    winner: Literal["black", "draw", "white"]


@sdk.schema(id="bob.chess.world-config", version="1.0")
class WorldConfig(sdk.Struct):
    max_turns: Annotated[int, sdk.Min(1)] = 200
    tags: frozenset[str] = frozenset()


Score = sdk.alias("bob.chess.score", "1.0", int)
