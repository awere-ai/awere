"""Plan, run and read back the turn-based example with `awere_sdk.runs`."""

import json
import subprocess
import tempfile
from pathlib import Path

from awere_sdk import runs

with tempfile.TemporaryDirectory() as directory:
    study = Path(directory) / "study"
    subprocess.run(
        ["awere-sdk", "example", "turn-based", str(study)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["awere-sdk", "pack", "turn-based"],
        cwd=study,
        check=True,
        capture_output=True,
        text=True,
    )
    experiment = runs.Experiment(study)
    experiment.install(study / "turn-based/build")
    spec = "turn-based-setup"
    planned = experiment.plan(spec)
    result = experiment.run(spec)
    trajectory = list(experiment.read_trajectory(result))
    evidence = list(experiment.read_evidence(result))
    summary = {
        "state": result.state,
        "outputs": sum(line.part == "outputs" for line in trajectory),
        "evidence": len(evidence),
        "lock": result.lock_digest == planned.lock_digest,
    }
print(json.dumps(summary, sort_keys=True))
