# Write evidence and views

A view is a display update for someone watching or replaying a run.
Views may be dropped, so record observations you need for analysis with `ctx.evidence`.

## Declare and emit a view

The warehouse world declares `views = (sdk.View("warehouse.floor", version=1),)`.
Choose a format name you own and agree on a version with the viewer.
Declare each name once.

On each tick, the warehouse writes its full state as evidence and sends a
separate frame for display.

```python
ctx.evidence(self.state_record())
ctx.view(self.floor_view(), format="warehouse.floor", sync=True)
```

The frame includes the tick, floor dimensions, blocked cells, robot positions,
and package status. Positions are zero-based `[column, row]` pairs. Each frame
has `sync=True`, so a viewer can draw it independently after joining or missing
an update. For a larger display, you can send patches with `sync=False` between
complete frames. See the [format and validation rules](../../reference/evidence-records.md#view-formats).

Keep views light and leave out objects and credentials. The component builds
frames even when nobody watches or when `--views off` discards them. Keep run
decisions independent of who is watching. With measured time, record the view
setting as part of the experiment. Protect exported views like other component
data. See [retention and gaps](../../reference/evidence-records.md#view-retention).

## Read the warehouse views

From the root of an AWERE checkout, with `awere` and `awere-sdk` installed, run
these commands. The subshell leaves you at the checkout root for the viewer.

```sh
awere-sdk example warehouse my-warehouse
(
    cd my-warehouse
    awere-sdk pack warehouse
    awere install warehouse/build/
    awere run warehouse-setup --views all
    awere read views warehouse-setup
)
```

In a unit test, `driver.views` collects `(format, sync, data)` tuples in emission
order. `awere-sdk check` exercises the component with the conformance suite.

[Watch a run](../runs/watch-a-run.md#try-the-warehouse-viewer) draws these frames
in the terminal. See [Read a run](read-a-run.md) to recover evidence from each
attempt.

Specification — [S8 Observation](../../spec/S8-observation.md)
