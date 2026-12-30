<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/awere-ai/awere/main/docs/_theme/brand/awere-horizontal-reverse.svg">
    <img src="https://raw.githubusercontent.com/awere-ai/awere/main/docs/_theme/brand/awere-horizontal-color.svg" width="50%" alt="AWERE">
  </picture>

  <h1>Agent World Experiment &amp; Reproducibility Engine</h1>
  <p>Run reproducible studies with AI agents.</p>

[Documentation](https://awere.dev/) · [Tutorial](https://awere.dev/latest/tutorial/) · [Specification](https://awere.dev/latest/spec/) · [Contributing](https://github.com/awere-ai/awere/blob/main/CONTRIBUTING.md)

[![PyPI package: awere](https://img.shields.io/badge/PyPI-awere-blue)](https://pypi.org/project/awere/) [![Python 3.12.3 or newer](https://img.shields.io/badge/python-3.12.3%2B-blue)](https://awere.dev/latest/tutorial/before-you-start/) [![Licence](https://img.shields.io/badge/licence-Apache--2.0-blue)](https://github.com/awere-ai/awere/blob/main/LICENSE)

</div>

AWERE is a framework for reproducible experiments with AI agents. It runs on your own machine.
Go back to any saved point of a run, change one decision and see what happens next.

A study is built from components. These are separate programs, such as an
environment and the agents in it, that talk only through messages.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/awere-ai/awere/main/docs/assets/diagrams/readme/how-awere-works-dark.svg">
    <img src="https://raw.githubusercontent.com/awere-ai/awere/main/docs/assets/diagrams/readme/how-awere-works-light.svg" width="760" alt="The world and agent exchange messages through AWERE. Each runs in a sandbox. AWERE schedules their messages and records external requests. You can resume runs from checkpoints, export them and verify them independently.">
  </picture>
</p>

## Why AWERE?

- **[Reproducible](https://awere.dev/latest/tutorial/restore-and-derive/)**. With repeatable code, the same inputs and recorded model replies, you can get the same result again. Go back to a saved point, change one thing and compare.
- **[Sandboxed](https://awere.dev/latest/guide/sandbox/)**. Choose a sandbox to keep agents away from your files and the open network. AWERE records each request it lets through the sandbox. It can attach your API key to a request, so the agent never sees the key.
- **[Verifiable](https://awere.dev/latest/guide/reproducibility/verify/)**. Share a run in one file. A separate program checks the record for inconsistencies without running your code or taking your word for it.
- **[Packaged](https://awere.dev/latest/guide/projects/pack-and-release/)**. Versions and fingerprints identify the exact code, settings, data and saved model replies. An experiment export carries components, run records and saved replies. Use `--data` to include eligible data.

## Quick start

Use Linux, or Windows with WSL2, and Python 3.12.3 or newer.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install awere awere-sdk awere-verify
```

In the `meeting` example, three agents, Ana, Ben and Chloe, look for a day to
meet. A fourth component, the room, gives them turns. The example runs at
`debug`, without a sandbox.

```bash
# Get the example, pack its components and install them
awere-sdk example meeting my-study
cd my-study
awere-sdk pack meeting
awere install meeting/build/

# Run the study and read who said what
awere run meeting-setup
awere read evidence meeting-setup

# Start a new run at checkpoint cp-1-1 with Ben's memory cut to one message
awere derive meeting-setup cp-1-1 -c ben-forgets
awere read evidence ben-forgets

# Export both runs and check the new run against its source
awere export run meeting-setup -o meeting-setup.awere-run
awere export run ben-forgets -o ben-forgets.awere-run
awere-verify ben-forgets.awere-run --source meeting-setup.awere-run
```

`meeting-setup` is a run spec. It names the components, their settings and
their connections. `ben-forgets` is a change set that changes Ben's memory
at the checkpoint. Here, each run takes the name of the run spec or change set
that started it. Compare the two conversations after the checkpoint to see
what Ben's shorter memory changes.

If you ran the derive step twice, use `awere list runs` to find the extra run's
ID and preview removing it with `awere remove run RUN`. Add `--confirm` to
delete it.

The experiment is `my-study/`, and the component project is `my-study/meeting/`. The three attendees use one Python class. Its [reply method](https://github.com/awere-ai/awere/blob/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting/src/meeting/attendee.py) checks the speaker's own calendar and the objections it remembers.

```python
def reply(self, day: str) -> Remark:
    if day and day not in self.config.busy:
        return Remark(text=f"{day} works for me.", day=day)
    reason = f"I can't do {day}. " if day else ""
    for option in DAYS:
        if option not in self.config.busy and option not in self.state.recent:
            return Remark(
                text=f"{reason}How about {option}?", day=option, ruled_out=day
            )
    return Remark(text=reason + "I'm out of ideas.", ruled_out=day)
```

Write a reply bot of your own in [Tutorial 2.1](https://awere.dev/latest/tutorial/write-an-agent/).

Find reusable components in [awere-ai/components](https://github.com/awere-ai/components).

## Distributions

| Distribution | What it provides |
| --- | --- |
| `awere` | The framework and CLI for running studies and exporting their records. |
| `awere-sdk` | The Python component API and CLI for writing, testing and packing components. |
| `awere-verify` | A standalone CLI for checking run and experiment exports. |

## Status

AWERE 0.9 needs Python 3.12.3 or newer. Use Linux, or Windows with WSL2.
The sandbox (isolation level L2) needs x86-64 and bubblewrap or
Apptainer. Formats may change before 1.0. See
[Guarantees and status](https://awere.dev/latest/reference/guarantees-and-status/)
for what this release supports and the
[roadmap](https://github.com/awere-ai/awere/blob/main/ROADMAP.md) for what may come next.

## Citing

To cite AWERE in published work, use the citation in [CITATION.cff](https://github.com/awere-ai/awere/blob/main/CITATION.cff).

## Licence

AWERE is distributed under the [Apache License 2.0](https://github.com/awere-ai/awere/blob/main/LICENSE).
