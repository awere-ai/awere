"""Exercise the manager at the two injections in the Guide’s run spec."""

import json
import runpy

from awere_sdk import dynamic_instances as group
from awere_sdk.testing import Driver

from awere.lock.runspec import RunSpec
from docs._tools.sessions import ROOT

GUIDES = ROOT / "docs/_snippets/guides"


def test_replace_agents_at_capacity() -> None:
    document = json.loads((GUIDES / "arena.json").read_text())
    document.update(json.loads((GUIDES / "agent-group.json").read_text()))
    routes = json.loads((GUIDES / "routes.json").read_text())
    for key in ("credential_identities", "network"):
        document[key] = routes[key]
    spec = RunSpec.from_document(document)
    (agents,) = spec.dynamic_instances
    (manager,) = agents.managers
    names = document["instances"][manager]["config"]
    world = runpy.run_path(str(GUIDES / "replace-agents.py"))["World"]

    with Driver(world, config=names) as driver:
        number = 0
        for trigger in spec.options.injections:
            driver.inject(world.replace, trigger.value, at=trigger.at)
            assert isinstance(trigger.value, list)
            for member in trigger.value:
                assert isinstance(member, str)
                driver.run()
                sent = driver.requests(world.dyn)[-1]
                assert isinstance(sent.value, group.DynamicInstanceRemove)
                assert sent.value.instance == member
                driver.reply(sent, group.DynamicInstanceRemoved(instance=member))

            previous = len(driver.outputs(world.obs))
            for name in names:
                driver.run()
                assert len(driver.outputs(world.obs)) == previous
                sent = driver.requests(world.dyn)[-1]
                assert isinstance(sent.value, group.DynamicInstanceAdd)
                assert sent.value.config == {"name": name}
                number += 1
                instance = f"{agents.id}-{number}"
                driver.reply(
                    sent, group.DynamicInstanceAdded(instance=instance, name="")
                )
            driver.run()
            assert driver.outputs(world.obs)[-1].value == "ready"
        assert driver.state == ["agents-3", "agents-4"]
