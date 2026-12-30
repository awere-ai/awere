# Files and directories

Save individual files or directory trees whose paths you choose at run time.

## Files and directories in the state

`sdk.FileState(path)` and `sdk.DirectoryState(path)` keep a file or a directory tree of the
component in its state by reference:

```python
@dataclass
class TrainerState:
    model: sdk.FileState
    cache: sdk.DirectoryState


class Trainer(sdk.Component[TrainerConfig, TrainerState]):
    def initialize(self, ctx: sdk.Context, config: TrainerConfig) -> TrainerState:
        (ctx.scratch / "cache").mkdir()
        (ctx.scratch / "model.bin").write_bytes(b"")
        return TrainerState(
            model=sdk.FileState(ctx.scratch / "model.bin"),
            cache=sdk.DirectoryState(ctx.scratch / "cache"),
        )
```

Use an absolute path under `ctx.scratch` or one of the directories in `ctx.workspace`. AWERE stores
it relative to that directory because locations can change between attempts.
Keep a single reference to each path and exclude credentials from names and
contents. Stop writers before capture. A changing file can fail the capture.

Keep symbolic links inside the saved tree. The SDK checks them before
writing so imported data cannot redirect writes elsewhere. Sockets and
devices fail capture. See [file restore rules and size limits](../../reference/sdk-state.md#file-restore).

To keep changes to a writable data mount whose mount path is relative, save
`sdk.DirectoryState(self.entry.path)`. Restore replaces the fresh tree
before calling `restore()`. File state cannot restore a mount at an absolute
path: copy its data into a snapshot directory and copy it back on restore. Elsewhere the destination must be absent or,
for a directory, empty.

Keep `FileState` and `DirectoryState` paths separate from declared
[snapshot directories](snapshot-and-output-directories.md#snapshot-directories).
Overlapping paths fail capture.

- [Capture snapshot and output directories](snapshot-and-output-directories.md)

Specification — [S2 Component model](../../spec/S2-component-model.md), [S7 §7.11](../../spec/S7-persistence.md), [S9 Containment](../../spec/S9-containment.md)
