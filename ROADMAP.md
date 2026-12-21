# Roadmap

This page says where AWERE is heading. It lists directions, not commitments: items can change,
move or be dropped, and none has a date. For what works today, see
[guarantees and status](https://awere.dev/latest/reference/guarantees-and-status/).

## Next release (0.10)

- **More parallel multi-agent runs.** While a model call is in flight, AWERE will use the part
  of the reply already received to work out how early the call can end. Other agents can then
  continue sooner, and logical time stays fully deterministic.
- **Smaller stores and exports.** Objects that share most of their bytes, such as consecutive
  requests of one conversation, will share storage.
- **`ctx.random`.** A random source for components, derived from the run's seed. It is saved
  with the snapshot and replays exactly.

## Later

- **Registration of plans and results** in a public append-only log, to show that a plan existed before its results.
- **Resource limits** for memory, CPU, processes and disk, recorded in the lock.
- **Cost accounting**: prices per route, spending during a run, and an optional budget.
- **WebSocket and other long-lived connections** through the mediator.
- **Isolation stronger than L2**, based on virtual machines.
- **Cheaper writable data**, without a full copy for every instance.

## Under consideration

- Controlling a live run from another process, then running on remote machines and clusters
  (SSH, Slurm, Kubernetes).
- Fetching component packages by digest, and a registry to share them.
- SDKs in other languages. The [host protocol](https://awere.dev/latest/spec/) is
  language-neutral, so this is a good area for contributors.

## Taking part

If one of these matters to your work, or something is missing, open an issue and describe your
use case. Please also open one before starting a large change; see
[CONTRIBUTING.md](CONTRIBUTING.md).
