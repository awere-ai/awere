# Chess

Standard chess (the `chess` module of `python-chess`) between two policies. The project's
package is `chess_game`, since `chess` is the library's.

| Component | Role |
|---|---|
| `ChessWorld` (`world.py`) | the rules; tells the side to move what it can choose; ends the run (`run_ending`) when the game is over or after `maximum_plies` |
| `DirectAgent` (`direct_agent.py`) | picks the first, the last or a hashed legal move |
| `TacticalAgent` (`tactical_agent.py`) | prefers checks, then captures |
| `TextAgent` (`text_agent.py`) | a generic policy that picks one of the choices in a text request |
| `TextConverter` (`text_converter.py`) | renders observations as text requests and parses the answers |

`run-spec.json`: direct (white) against tactical (black). `run-spec-text.json`: the text
policy plays white through the converter.

Install `python-chess` in the same Python environment as AWERE.

```sh
python -m pip install "python-chess>=1.999,<2"
```

`awere-sdk example chess chess-study` saves the run specs `chess-setup` and `text-player` and the change set
`first-move`. In the experiment, run `awere-sdk pack chess` and
`awere install chess/build/`. Run `awere run chess-setup`, then
`awere derive chess-setup cp-1-1 -c first-move`. From the checkpoint at 5/4 s, white
switches from hashed choices to the first legal move in sorted order.
The starting position and seed 903916 were selected to show a smothered
mate in seven plies. White sacrifices the queen on g8, forcing the rook
to take it and trap its own king. The changed policy moves the rook from
a1 to b1 instead and reaches the ten-ply limit.

The world keeps the starting position and the list of moves, and rebuilds the board from
them; its state (`WorldState`) is plain data, so the SDK captures it at any boundary. Every move
is an evidence record.

## The project

Work in `chess-study/chess/` to check and pack the components. The project is configured (`pyproject.toml` with `[tool.awere-sdk]`):

| File | What it is |
|---|---|
| `src/chess_game/schemas.py` | the example's own schemas, Python classes; `awere-sdk pack` includes them in the release in `build/` |
| `src/chess_game/world.py` | `ChessWorld`, packed as `build/components/chess-world` |
| `src/chess_game/direct_agent.py` | `DirectAgent`, packed as `build/components/direct-agent` |
| `src/chess_game/tactical_agent.py` | `TacticalAgent`, packed as `build/components/tactical-agent` |
| `src/chess_game/text_agent.py` | `TextAgent`, packed as `build/components/text-agent` |
| `src/chess_game/text_converter.py` | `TextConverter`, packed as `build/components/text-converter` |
| `conformance.py` | a scenario per component, which `awere-sdk check` runs |
| `conformance-text.json`, `conformance.json`, `run-spec-text.json`, `run-spec.json` | the run specs and the scenarios that use them in the component conformance suite |

```console
awere-sdk check chess_game.world:ChessWorld   # one component alone, with its scenario
awere-sdk pack --component chess_game.world:ChessWorld --component chess_game.direct_agent:DirectAgent --component chess_game.tactical_agent:TacticalAgent --component chess_game.text_agent:TextAgent --component chess_game.text_converter:TextConverter
awere component check conformance.json --schemas build
```
