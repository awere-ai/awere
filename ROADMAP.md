# Roadmap

This page says where AWERE is heading. It lists directions, not commitments: items can change,
move or be dropped, and none has a date. For what works today, see
[guarantees and status](https://awere.dev/latest/reference/guarantees-and-status/).

The first components built on AWERE are public at
[awere-ai/components](https://github.com/awere-ai/components): message schemas for language
models, an agent and a chat room. Much of what follows comes from building them and from the
first experiments that used them.

## Next release (0.10): changes of formats

0.10 changes how runs, run specs and change sets are written, so that later features have
a simpler base. It needs existing run specs to be rewritten. It also brings installing from
an address, which the public component packages need.

- **Install a release from an address.** `awere install URL --digest` fetches a published
  release file and checks it against the digest you give.
- **One history per run.** Continuing from a checkpoint always starts a new run that carries
  the history before the cut, so every run can be read, exported and verified by itself.
  Restore and derive become one operation, and reading the evidence of a run gives only the
  records that count.
- **Configuration is the initial input.** A component's configuration stays as it was given
  for the whole lineage of a run. To change a setting on a branch, you send the component a
  message, which it handles like any other input and may refuse.
- **A tidier run spec.** Settings grouped by what they are about, and several instances that
  share their settings written once.
- **Stricter state handling.** A derive rebinds an instance only to a version of the same
  component; the SDK refuses a state field whose type changed and reads a configuration
  written under an earlier minor version of its schema.

## After 0.10

- **Checkpoints asked for by components, with names.** A component that the run spec allows
  can ask for a checkpoint where it matters, for example when a resource runs out.
- **Evidence as data.** An export of a run's evidence for analysis, and a Python interface
  to read it.
- **Schemas that travel with the project.** `awere-sdk schema sync` copies the schema
  document into the project, so a fresh checkout packs without a cache.
- **More parallel multi-agent runs.** While a model call is in flight, AWERE will use the part
  of the reply already received to work out how early the call can end. Other agents can then
  continue sooner, and logical time stays fully deterministic.
- **`ctx.random`.** A random source for components, derived from the run's seed. It is saved
  with the snapshot and replays exactly.
- **A registry for component packages.** Its design starts after 0.10.

## Later

- **Resource limits** for memory, CPU, processes and disk, recorded in the lock.
- **Registration of plans and results** in a public append-only log, to show that a plan existed before its results.
- **Cost accounting**: prices per route, spending during a run, and an optional budget.
- **WebSocket and other long-lived connections** through the mediator.
- **Isolation stronger than L2**, based on virtual machines.
- **Cheaper writable data**, without a full copy for every instance.
- **Smaller stores and exports**, once measurements show where the bytes are.

## Under consideration

- Controlling a live run from another process, then running on remote machines and clusters
  (SSH, Slurm, Kubernetes).
- SDKs in other languages. The [host protocol](https://awere.dev/latest/spec/) is
  language-neutral, so this is a good area for contributors.

## Taking part

If one of these matters to your work, or something is missing, open an issue and describe your
use case. Please also open one before starting a large change; see
[CONTRIBUTING.md](CONTRIBUTING.md).
