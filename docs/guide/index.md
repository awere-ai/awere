---
seo_title: Guide to experiments
description: Design, run and verify reproducible studies that connect AI agents, simulators and services.
---

# Overview

A study uses runs in an experiment to answer a question about how AI agents
interact with one another and their environment. The programs in a study exchange messages. AWERE decides
when to deliver each message, records what happens and can continue from
a saved point.

<div class="awere-figure" role="img" aria-labelledby="component-network-desc">
--8<-- "docs/assets/diagrams/component-network.svg"
</div>

## The parts

A **[component](components/index.md)** is a packaged program. Each running
copy is an **instance** with its own process. In a game, one component might
set the rules and two agents play. Other studies connect several simulators,
send requests through a router or let agents talk directly to one another.

Messages and timers are ordered by **[logical time](time/index.md)**, the run’s
own clock.

A **run spec** states which components take part, how they are configured and how
they are connected. Planning checks it and resolves it to a
**[lock](projects/lock.md)**, which names the exact code, settings and inputs.

Executing a lock gives a **[run](runs/index.md)**. Its **journal** records every
decision and result, and its **checkpoints** are the points from which it can
continue. Components add **[evidence](evidence/index.md)** for later analysis.

At isolation level L2 every instance runs in a
**[sandbox](sandbox/index.md)**. Its network requests go through AWERE’s
mediator, which applies the granted routes and records each exchange.

A run can be **exported** to one file. A separate program, `awere-verify`, checks
that file and reports which forms of
**[reproducibility](reproducibility/index.md)** its records support.

## When it fits

AWERE is made for studies in which agents act over time: they keep state, wait
for each other, call models or tools, and you want to go back to a point, change
something and compare. If you only score independent answers of a model, an
evaluation harness is simpler. AWERE also contains no simulator. Yours runs as a
component.

## Related ideas

In a reinforcement-learning interface such as
[Gymnasium](https://gymnasium.farama.org/api/env/), the program that holds the
agent calls `step()` on the environment. With AWERE, the environment and agents
are separate components. AWERE calls each of them when a message or timer is due.
It handles the loop when several agents take part, react at different speeds
or pause for a checkpoint.

## What AWERE guarantees, and what it cannot

AWERE guarantees its own behaviour and the rules it enforces where a component
meets the outside: messages, time, files, network and records. It cannot see
inside a component. Whether a component is deterministic, or saves all of its
state, is a claim of its author, which
[tests](testing/index.md) can support or contradict but not prove.

## If you want to …

| Goal | Read |
|---|---|
| Write a component | [A component in full](components/component.md) |
| Add and remove agents during a run | [Dynamic instances](components/dynamic-instances.md) |
| Decide what a component must save | [State and data](state/index.md) |
| Set up an experiment and install code or data | [Component projects and experiments](projects/index.md) |
| Start a run, or pause and stop it | [Plan and run](runs/plan-and-run.md), [Control a live run](runs/control.md) |
| Compare two versions from the same point | [Restore, derive and rerun](runs/restore-derive-rerun.md) |
| Understand why something stopped | [Failures and holds](runs/failures.md) |
| Give an agent access to a model or a website | [Routes and credentials](sandbox/routes-and-credentials.md) |
| Share or check results | [Export and import](reproducibility/export-and-import.md), [Verify a run or an experiment](reproducibility/verify.md) |
| Bring an existing study to AWERE | [Migrate](migrate/index.md) |

## See also

- [Glossary](glossary.md)
- [Guarantees and status](../reference/guarantees-and-status.md): what this
  release supports.
- [Specification](../spec/README.md): the exact rules.
