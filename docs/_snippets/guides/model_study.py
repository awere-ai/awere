# --8<-- [start:setup]
import json
import os
import subprocess
import sys
from pathlib import Path

from awere_sdk import runs


def setup(count):
    spec = json.loads(Path("drafts/meeting-setup.json").read_text())
    source = Path("../model-bot-reference/drafts/model-live.json")
    live = json.loads(source.read_text())
    spec["network"] = live["network"]
    spec["credential_identities"] = live["credential_identities"]
    route = spec["network"]["routes"]["openrouter.ai"]
    route["limits"]["requests"] = 18
    spec["options"]["isolation"] = "L2"
    spec["options"]["failure_preset"] = "strict"
    spec["components"] = dict.fromkeys([*spec["components"], "meeting.guest"], "0.2.0")
    for name in ["ana", "ben", "chloe"][:count]:
        person = spec["instances"][name]
        person["component"] = "meeting.guest"
        for field in ("network", "network_bindings", "credentials"):
            person[field] = live["instances"]["bot"][field]
    return spec


# --8<-- [end:setup]


# --8<-- [start:compare]
def compare(study, key):
    print("Models Trial Day      Messages Same")
    for count in (1, 2, 3):
        for trial in (1, 2, 3):
            name = f"run-{count}-{trial}"
            live = study.run(setup(count), name=name, credentials={"provider": key})
            if live.state != "succeeded":
                print(name, live.state)
                continue
            copy = name + "-recorded"
            command = ["awere", "rerun", name, "--name", copy]
            command += ["--source", "openrouter.ai=recorded"]
            recorded = subprocess.run(
                [*command, "--json"], capture_output=True, text=True
            )
            if recorded.returncode:
                state = (
                    json.loads(recorded.stdout).get("state")
                    if recorded.stdout
                    else None
                )
                print(copy, state or f"exit {recorded.returncode}")
                continue
            rows = [item.record for item in study.read_evidence(live)]
            other = [item.record for item in study.read_evidence(copy)]
            result = rows[-1]
            print(count, trial, result["day"], result["messages"], rows == other)


if __name__ == "__main__":
    study = runs.Experiment(Path.cwd())
    if sys.argv[1:] == ["--run"]:
        compare(study, os.environ["OPENROUTER_API_KEY"])
    else:
        for count in (1, 2, 3):
            study.plan(setup(count))
            print(f"Model agents planned: {count}")
# --8<-- [end:compare]
