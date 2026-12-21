# Watch a run in progress

Follow an experiment as it runs, without changing its course.

## Watch a run

Use `--follow` on the machine running the experiment. It opens the live
directory read-only. Exports and checkpoint files cannot be followed.

```bash
awere read records RUN -e out/study --follow --jsonl      # journal records as they commit
awere read evidence RUN -e out/study --follow --instance world --from 10   # one instance, from logical second 10
awere read progress RUN -e out/study --follow             # where the run is, at most once a second
```

`read trajectory --follow` waits for the attempt to end before printing the trajectory.
For a joined trajectory, wait for the attempt to end and use
`read trajectory --lineage`. Followed reads use `--jsonl` for JSON output.

Read until `awere.cli.ended`. If the process died without recording an
end, interrupt the reader yourself. See [progress fields and stream
termination](../../reference/cli/awere.md#following-a-run).

### Views

A view gives a viewer something to display as the run progresses.
Views may be dropped, so collect results as evidence.

Use `--views sync=K` to keep only sync views that the component emits, at
least K logical seconds apart. Set the policy again on restore or derive. With
measured durations the view setting is an experimental condition.

### Try the warehouse viewer

After [running the warehouse study](../evidence/evidence-and-views.md#read-the-warehouse-views),
run the viewer from the root of a clone of the [AWERE repository](https://github.com/awere-ai/awere)
in the same Python environment that has `awere` installed.

```bash
python -m examples.viewer warehouse-setup -e my-warehouse
```

The viewer draws the floor at each tick. `A`, `B`, and `C` mark the robots, `#`
marks a shelf, `*` marks an available package, and `.` marks open floor.

Start another run in one terminal and leave the checkout as the working directory.

```bash
awere run warehouse-setup -e my-warehouse --name warehouse-live --views all
```

Once the run appears in `awere list runs -e my-warehouse`, use either command
from another terminal at the checkout root. The warehouse runs quickly, so the
reader may display the retained views and the end together.

```bash
awere read views warehouse-live -e my-warehouse --follow --jsonl
python -m examples.viewer warehouse-live -e my-warehouse --follow
```

Each stream has one instance and one format. A `sync` view replaces the whole
display. A patch changes it. After a gap, wait for another `sync`. To draw a new
format, extend `render` in the viewer. Update `Stream.apply` if your format's
patches need more than a dictionary update.

Specification — [S11 Command line](../../spec/S11-command-line.md)
