"""How `awere-sdk check` exercises each component of the chess example alone.

The runs as a whole are checked with the run-spec scenarios `conformance.json` and
`conformance-text.json` (`awere component check conformance.json`).
"""

import awere_sdk as sdk
from chess_game.direct_agent import DirectAgent
from chess_game.schemas import (
    Action,
    ConverterConfig,
    DirectConfig,
    Observation,
    TacticalConfig,
    TextConfig,
    TextRequest,
    TextResponse,
    WorldConfig,
)
from chess_game.tactical_agent import TacticalAgent
from chess_game.text_agent import TextAgent
from chess_game.text_converter import TextConverter
from chess_game.world import ChessWorld

START = "rnbqkbnr/pppppppp/8/8/8/8/PPPPPPPP/RNBQKBNR w KQkq - 0 1"
OPENING = Observation(
    position=START,
    side_to_move="white",
    legal_moves=sorted(
        ["a2a3", "a2a4", "b1a3", "b1c3", "b2b3", "b2b4", "c2c3", "c2c4", "d2d3", "d2d4"]
        + [
            "e2e3",
            "e2e4",
            "f2f3",
            "f2f4",
            "g1f3",
            "g1h3",
            "g2g3",
            "g2g4",
            "h2h3",
            "h2h4",
        ]
    ),
    result="*",
    ply=0,
)

world = sdk.Scenario(
    ChessWorld,
    config=WorldConfig(maximum_plies=4),
    end=3,
    injections=[
        sdk.inject(ChessWorld.white_action, Action(move="e2e4"), at="1/2"),
        sdk.inject(ChessWorld.black_action, Action(move="e7e5"), at=1),
        sdk.inject(ChessWorld.white_action, Action(move="g1f3"), at="3/2"),
        sdk.inject(ChessWorld.black_action, Action(move="b8c6"), at=2),
    ],
    deterministic=True,
    run_ending=True,
)

direct_agent = sdk.Scenario(
    DirectAgent,
    config=DirectConfig(seed=7, strategy="hashed"),
    end=1,
    injections=[sdk.inject(DirectAgent.observation, OPENING, at="1/10")],
    deterministic=True,
)

tactical_agent = sdk.Scenario(
    TacticalAgent,
    config=TacticalConfig(),
    end=1,
    injections=[sdk.inject(TacticalAgent.observation, OPENING, at="1/10")],
    deterministic=True,
)

text_agent = sdk.Scenario(
    TextAgent,
    config=TextConfig(selection="last"),
    end=1,
    injections=[
        sdk.inject(
            TextAgent.request,
            TextRequest(text="choose one", choices=OPENING.legal_moves),
            at="1/10",
        )
    ],
    deterministic=True,
)

text_converter = sdk.Scenario(
    TextConverter,
    config=ConverterConfig(),
    end=1,
    injections=[
        sdk.inject(TextConverter.observation, OPENING, at="1/10"),
        sdk.inject(
            TextConverter.response,
            TextResponse(text="h2h4", choices=OPENING.legal_moves),
            at="1/2",
        ),
    ],
    deterministic=True,
)
