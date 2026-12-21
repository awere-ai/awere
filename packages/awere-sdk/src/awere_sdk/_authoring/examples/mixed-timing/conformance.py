"""How `awere-sdk check` exercises each component of the mixed-timing example alone.

The run as a whole is checked with the run-spec scenario `conformance.json`
(`awere component check conformance.json`).
"""

import awere_sdk as sdk
from mixed_timing.converter import MixedTimingConverter
from mixed_timing.observer import MixedTimingObserver
from mixed_timing.schemas import Config, Message, Tick
from mixed_timing.sink import MixedTimingSink
from mixed_timing.world import MixedTimingWorld

world = sdk.Scenario(
    MixedTimingWorld, config=Config(period="10"), end=35, deterministic=True
)

converter = sdk.Scenario(
    MixedTimingConverter,
    config=Config(),
    end=25,
    injections=[
        sdk.inject(MixedTimingConverter.raw, Tick(tick=1), at=10),
        sdk.inject(MixedTimingConverter.raw, Tick(tick=2), at=20),
    ],
    deterministic=True,
)

observer = sdk.Scenario(
    MixedTimingObserver,
    config=Config(),
    end=25,
    injections=[
        sdk.inject(MixedTimingObserver.tick, Tick(tick=1), at=10),
        sdk.inject(MixedTimingObserver.tick, Tick(tick=2), at=20),
    ],
    deterministic=True,
)

sink = sdk.Scenario(
    MixedTimingSink,
    config=Config(),
    end=25,
    injections=[
        sdk.inject(MixedTimingSink.message, Message(converted=True, tick=1), at=11),
        sdk.inject(MixedTimingSink.message, Message(converted=True, tick=2), at=21),
    ],
    deterministic=True,
)
