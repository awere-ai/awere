"""The chess example's own schemas: the schema package `chess`.

`awere-sdk pack` exports them as `build/schemas/`. Each document names its root struct
`Root` (`name="Root"`), as the example's documents always have, so that the documents
and their digests stay the same. Moves are in UCI notation (`e2e4`, `e7e8q`).
"""

import awere_sdk as sdk


@sdk.schema(
    id="chess.observation",
    version="1.0",
    description="What the world tells the side that is to move.",
)
class Observation(sdk.Struct, name="Root"):
    position: str = sdk.field(doc="The position as a FEN string.")
    side_to_move: str = sdk.field(doc="white or black.")
    legal_moves: list[str] = sdk.field(doc="Legal moves in UCI notation, sorted.")
    result: str = sdk.field(
        doc="The standard result token, or * while the game goes on."
    )
    ply: int
    recent_move: str | None = sdk.field(
        default=None, doc="The move just played, if any."
    )


# What a side plays.
@sdk.schema(id="chess.action", version="1.0")
class Action(sdk.Struct, name="Root"):
    move: str = sdk.field(doc="A move in UCI notation.")


# What the text converter offers a text policy: a prompt and the moves to choose from.
@sdk.schema(id="chess.text-request", version="1.0")
class TextRequest(sdk.Struct, name="Root"):
    text: str
    choices: list[str]


# What a text policy answers: the chosen text, and the choices it was offered.
@sdk.schema(id="chess.text-response", version="1.0")
class TextResponse(sdk.Struct, name="Root"):
    text: str
    choices: list[str]


# The world's configuration: where the game starts and how long it may last.
@sdk.schema(id="chess.world-config", version="1.0")
class WorldConfig(sdk.Struct, name="Root"):
    initial_fen: str = sdk.field(
        default="rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1",
        doc="The starting position as a FEN string.",
    )
    maximum_plies: int = 12


# The direct policy's configuration: its strategy (first, last, or a choice hashed
# from the position and the seed) and how long it thinks (a duration, "n" or "n/d").
@sdk.schema(id="chess.direct-config", version="1.0")
class DirectConfig(sdk.Struct, name="Root"):
    seed: int = 0
    strategy: str = "first"
    think: str = "1/4"


# The tactical policy's configuration: how long it thinks.
@sdk.schema(id="chess.tactical-config", version="1.0")
class TacticalConfig(sdk.Struct, name="Root"):
    think: str = "1/4"


# The text policy's configuration: which choice it takes (first or last) and how long
# it thinks.
@sdk.schema(id="chess.text-config", version="1.0")
class TextConfig(sdk.Struct, name="Root"):
    selection: str = "last"
    think: str = "1/4"


# The text converter's configuration: it has none.
@sdk.schema(id="chess.converter-config", version="1.0")
class ConverterConfig(sdk.Struct, name="Root"):
    pass
