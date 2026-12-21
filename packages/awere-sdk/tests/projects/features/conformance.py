"""The scenarios of the fixture components."""

from features.asking import Client, Server
from features.dynamic_instances import Census
from features.jsonform import Json
from features.mounted import Mounted
from features.pictures import Pictures
from features.schemas import Config, Picture, Question
from features.scripted import Scripted
from features.timers import Timers
from features.workdir import Workdir

import awere_sdk as sdk

scenarios = [
    sdk.Scenario(Timers, config=Config(), end=4, deterministic=True),
    sdk.Scenario(Mounted, config=Config(), end=4, deterministic=True),
    sdk.Scenario(Client, config=Config(), end=3, deterministic=True),
    sdk.Scenario(
        Server,
        config=Config(),
        end=3,
        requests=[sdk.send_request(Server.question, Question(q=2), at=0)],
        deterministic=True,
    ),
    sdk.Scenario(
        Pictures,
        config=Config(),
        end=3,
        requests=[
            sdk.send_request(
                Pictures.pictures,
                Picture(caption="one", image=sdk.Object(b"\x89PNG", "image/png")),
                at=0,
            )
        ],
        deterministic=True,
    ),
    sdk.Scenario(Workdir, config=Config(), end=4, deterministic=True),
    sdk.Scenario(
        Json,
        config={"period": 1},
        end=4,
        injections=[sdk.inject(Json.moves, {"source": "e2", "target": "e4"}, at=0)],
        requests=[sdk.send_request(Json.serve, {"source": "c1", "target": "c2"}, at=1)],
        deterministic=True,
    ),
    sdk.Scenario(Scripted, config=Config(), end=4, deterministic=True),
    sdk.Scenario(
        Census,
        config=Config(),
        end=8,
        deterministic=True,
        dynamic_group="agents",
        max_instances=2,
    ),
]
