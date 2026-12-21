# Warehouse

Three robots on an 8 × 5 grid carry two packages each from an origin to a destination. The
world advances on its own timer (one tick per second), applies the latest action it holds
for each robot, resolves moves, pickups, drops and radio messages, and tells each robot what
it can see. Couriers plan one action per observation; actions that arrive between ticks
wait in the world.

The world's state (`WorldState`) is plain data (lists, dicts, numbers, text). It writes the complete state
at each tick as evidence, which an evaluator can read from the run export after the run. The run
ends at tick 19 (`run_ending` world).

`awere read views warehouse-setup` shows the `warehouse.floor` view from each tick after the run.

`awere-sdk example warehouse warehouse-study` names the run spec `warehouse-setup` and the change set `robot-waits`.
In the experiment, run `awere-sdk pack warehouse` and
`awere install warehouse/build/`. Run `awere run warehouse-setup`, then
`awere derive warehouse-setup cp-1-1 -c robot-waits`. From the checkpoint at 3 s, courier B issues
wait actions at the junction. Robot A queues behind B, leaving only C to
deliver its two packages. With the original settings all six arrive.
Couriers prefer a vertical step toward the destination, then a horizontal
one if a rack blocks the way. These routes suit this layout.

## The project

Work in `warehouse-study/warehouse/` to check and pack the components. The project is configured (`pyproject.toml` with `[tool.awere-sdk]`):

| File | What it is |
|---|---|
| `src/warehouse/schemas.py` | the example's own schemas, Python classes; `awere-sdk pack` includes them in the release in `build/` |
| `src/warehouse/world.py` | `WarehouseWorld`, packed as `build/components/warehouse-world` |
| `src/warehouse/courier.py` | `WarehouseCourier`, packed as `build/components/warehouse-courier` |
| `conformance.py` | a scenario per component, which `awere-sdk check` runs |
| `conformance.json`, `run-spec.json` | the run spec and the scenario that uses it in the component conformance suite |

```console
awere-sdk check warehouse.world:WarehouseWorld   # one component alone, with its scenario
awere-sdk pack --component warehouse.world:WarehouseWorld --component warehouse.courier:WarehouseCourier
awere component check conformance.json --schemas build
```
