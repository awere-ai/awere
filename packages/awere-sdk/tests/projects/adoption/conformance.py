from adoption.counter import Continuable, Deterministic, Recorded, Snapshotless
from adoption.schemas import Config

import awere_sdk as sdk

scenarios = [
    sdk.Scenario(component, config=Config(), end=3)
    for component in (Recorded, Continuable, Deterministic, Snapshotless)
]
