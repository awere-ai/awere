---
description: Save a component's state at a checkpoint, restore it in a new process and evolve its snapshot format.
---

# Restore a component and evolve its state

Save the state a component needs between calls and restore it under a new configuration or code version.

## Save state

Declare the type of `self.state` as `State` in `sdk.Component[Config, State]`.
Return the initial value from `initialize` and the value to continue with
from `restore`.

```python
@dataclass
class WorldState:
    turn: int = 0
    moves: list[str] = field(default_factory=list)
```

Use [supported state types](../../reference/sdk-state.md#python-state-values).
Define state dataclasses at module level so restore can find them by name.
Capture refuses a list or dict reached from two fields because it would come
back as two. Each attempt gets fresh scratch space and data mounts. Capture
the [files needed after restore](files-and-directories.md).

Recreate clients, caches, subprocess handles and derived settings in both
`initialize` and `restore`. Other attributes are transient. The
[example World](packaged-data.md#declare-the-entry) rebuilds `self.max_turns`
this way.

Set `restorable = False` when the component cannot capture all the state it needs to
continue. Pack then declares `snapshot: false`. A deterministic component with this
declaration can recover by initializing and running again with its recorded inputs.
Snapshot directories and overrides of `snapshot()` or `restore()` require
`restorable = True`.

### Computing the state at a capture

By default `snapshot()` returns `self.state`. Override it to compute a value
only at capture. For example, a World whose state declares `files` and
`turn` can capture its workspace on demand.

```python
def snapshot(self) -> WorldState:
    return WorldState(files=sdk.DirectoryState(self.workspace), turn=self.turn)
```

Keep the hook free of side effects. It receives no context and may run at
any call boundary. The `capture_every_boundary` check compares results
with and without those captures. A wrong return type raises `sdk.AuthorError`.

## Restore

A derive may change the configuration with `set_config`. AWERE sends the
configuration to use now. The SDK saves the earlier one in its snapshot.
In `restore(ctx, config, state, *, previous)`, `config` is the current
configuration, `state` is the captured state and `previous` comes from
the snapshot.

If only `initialize` can apply your settings, keep the default check or raise
`sdk.Refuse` on a change. The default `restore` compares `config` and
`previous` after applying schema defaults. It returns `state` if they match
and refuses the snapshot otherwise. To accept a change, override `restore`
and apply `config` there, as the agent in the `turn-based` example does:

```python
def restore(
    self, ctx: sdk.Context, config: Config, state: AgentState, *, previous: Config
) -> AgentState:
    state.agent_id = config.agent_id
    return state
```

A restore that cannot use a snapshot raises `sdk.Refuse(reason)`; the attempt then holds with
your reason.

If a derive changes the configuration schema, accept `previous=None`
explicitly or let the default restore refuse the snapshot. See
[configuration changes and objects](../../reference/sdk-state.md#configuration-changes-and-objects).

`self.config` is the configuration in force: the SDK sets it before `initialize`, `restore` and
every handler, so a handler may read it there instead of keeping a copy in the state or in an
attribute. A snapshot keeps it, and a derive's `set_config` replaces it before `restore` runs.
An open [task](../time/schedule-tasks.md#configuration) keeps the values it read
before its pending await. A read of `self.config` after that await sees the new
configuration.

Use `sdk.Object` for bytes kept in memory and `sdk.FileState` for larger
files. Never put a granted credential in either.

## Evolve a snapshot

Add new fields with defaults that represent a snapshot taken before the field existed. Use deterministic factories. A snapshot that already contains the field keeps its value. A snapshot missing it receives the current default, so changing a released default changes what that snapshot restores to.

When a field changes meaning, give it a new name. For example, to switch
from seconds to ticks, add `delay_ticks: int | None = None`. Keep `delay`
and convert it in `restore` when `state.delay_ticks is None`. Do this between
tasks. Changing a field’s type annotation alone leaves its saved value in
the old type. See the [state format](../../reference/sdk-state.md#configuration-changes-and-objects) for refusal codes.

Specification — [S2 Component model](../../spec/S2-component-model.md), [S7 §7.11](../../spec/S7-persistence.md), [SDK state format](../../reference/sdk-state.md)
