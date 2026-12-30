# Dynamic instances

Most runs have a fixed set of instances. A **dynamic group** is a set of
instances of one component whose members are added and removed while the run
goes on, for example characters that are born and die in a simulated world.

<div class="awere-figure" role="img" aria-labelledby="dynamic-instances-desc">
--8<-- "docs/assets/diagrams/dynamic-instances.svg"
</div>

## The group

The run spec declares the group and the [lock](../projects/lock.md) fixes it: the
component, the connections of each member, the largest number of members at one
time (`max_instances`), the sandbox level and network routes, and the
**manager**. The manager is the one instance that may add and remove members.

A group has exactly one manager so that its adds and removals have one order, the
order of the manager’s outputs. Ids and the capacity limit then never depend on
which of two components happened to run first. Use several groups if several
components need to add instances.

Changes of membership are part of the simulated world, so they come from inside
the run. A user who wants a different set [derives](../runs/index.md) a new run.

## Adding and removing

The manager sends `add` or `remove` on a port with the built-in schema
`awere.dynamic-instances`. A change requested at (*t*, *m*) takes effect at
(*t*, *m* + 1), and the reply arrives at the same position.

**Adding.** The request gives the group, the new member’s configuration and
an optional free-text name. AWERE assigns the id `<group>-N`, where *N*
counts the adds of that group. The id is the member’s instance name. AWERE
starts, initializes and connects the instance. The member receives every
output sent to it through the group’s connections from its activation on, and
nothing from before. Its first timers can fire at (*t*, *m* + 1).

**Removing.** The instance still processes everything that takes effect before
the removal. Later inputs are recorded as dropped. Its earlier outputs remain
part of the run.

A request can be refused: the group is full (`max_instances`), the group or
instance is unknown, or the requester is not its manager. A refusal is an
ordinary reply that the manager has to handle, and the run continues. A member
whose process fails to start is different. That is a
[failure](../runs/failures.md).

A member that ends itself keeps its place until the manager removes it. Ids are
never reused. If several requests are open, give each a `tag` and read
`reply.request.tag`. The SDK sets the wire `reference` and matches the reply.
A hand-written host sets its own `reference`, which the framework echoes.

## A group in a run spec

Start with two packed components in `world/` and `agent/`. The configuration
of the manager `arena` lists the names to assign. Each agent accepts
a configuration such as `{"name": "red"}`.

```json
--8<-- "docs/_snippets/guides/arena.json"
```

Merge the group below at the top level. In each connection `instance`
stands for each active member. The world broadcasts observations
and receives actions.

```json
--8<-- "docs/_snippets/guides/agent-group.json"
```

Copy `credential_identities` and `network` from the
[route example](../sandbox/routes-and-credentials.md#bind-the-routes).
Leave out the example’s `instances`. In the agent class, declare the
[bound name](../sandbox/bind-a-provider.md) and the position of its key:

```python
key = sdk.Mediated(
    "api", header="authorization", prefix="Bearer ", environment="API_KEY"
)
network = (sdk.Need("provider", bound=True, credentials=(key,)),)
```

The group grants access to the route and binds the network name
`provider` to its host. The `credentials` map binds the agent’s `api` need
to the credential identity `provider`. Use `--credential provider=ENV_VAR` with the name
of the variable holding the key.

## Replace members at capacity

Begin the manager module with `import awere_sdk as sdk` and
`from awere_sdk import dynamic_instances as group`. AWERE answers
requests on `dyn` directly. Give the agent a string input `obs` and a string
output `act`, both using the manager’s `arena.message` schema.

```{.python}
--8<-- "docs/_snippets/guides/replace-agents.py:ports"
```

Inside `World`, keep the assigned ids in state and record each action.

```{.python}
--8<-- "docs/_snippets/guides/replace-agents.py:inputs"
```

At 1 s the empty list on `replace` fills the group. At 5 s the second
injection supplies the ids to replace. This [task](../time/tasks.md) waits
for every removal reply before it starts adding. A refusal raises `sdk.Fail`.

```{.python}
--8<-- "docs/_snippets/guides/replace-agents.py:remove"
```

Pass each agent its own configuration in the add request. Wait for every
new id before broadcasting `ready`.

```{.python}
--8<-- "docs/_snippets/guides/replace-agents.py:add"
```

## Effect on parallel work

A new member could send a message as soon as it exists. Receivers connected to
the group therefore cannot run ahead of the moment at which the manager might
add one, and a member cannot run past the moment at which the manager might
remove it. Give the manager a
[lookahead](../time/index.md#scheduling) if its model allows one, or use fixed
instances if membership does not change.

## Checkpoints

A checkpoint holds the current members, their state and the group’s counter. A
restored run assigns the same next id as the original would have. A derived run
continues the counter and keeps the existing members.

## Testing a manager

A component with a dynamic-instance request port can be checked alone. The
conformance suite adds a group with the component as its manager and a stub
component as its members, and answers `add` and `remove` as in a run.

Use a run-spec scenario to test how real members and their manager work
together. See [Conformance scenarios](../../reference/conformance-scenarios.md#dynamic-instances)
for configuring the stub group.

## Related ideas

An Erlang supervisor with the strategy
[`simple_one_for_one`](https://www.erlang.org/doc/system/sup_princ.html#simple)
also manages instances of one process that are added while the system runs. Its
purpose is to keep them alive by restarting them. An AWERE manager decides
membership as part of the model, and recovery from failures stays with AWERE.

## See also

- [Send directed outputs](directed-outputs.md): send each member its own observation.
- [Built-in schemas](../../reference/built-in-schemas.md): the request and reply
  types in Python.
- [Conformance scenarios](../../reference/conformance-scenarios.md): how to write
  one.
- [S3 §3.8](../../spec/S3-ports-and-compatibility.md#38-dynamic-instances) and
  [S4 §4.6.3](../../spec/S4-time-and-scheduling.md#463-dynamic-instance-terms):
  the exact rules.
