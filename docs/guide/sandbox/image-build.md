# Build a Python image without Docker

Build a Python 3.12 image offline on Linux and import it into the
[image store](../../reference/cli/awere.md#image-requirements).

Get the image builder from the repository. The installed packages omit it.
The script,
[`examples/images/build_python_image.py`](https://github.com/awere-ai/awere/blob/main/examples/images/build_python_image.py),
makes a Python 3.12 image from local files, offline. On Linux x86-64 it needs a
[python-build-standalone](https://github.com/astral-sh/python-build-standalone/releases)
`install_only` file for `x86_64-unknown-linux-gnu`, and a static BusyBox:

```bash
python build_python_image.py python.tar.gz ./image-layout --busybox /path/to/busybox
awere install ./image-layout
```

The import prints the image digest, platform, layer count and total size.

The builder runs with Python 3.12 or newer. If uv already manages CPython 3.12 on
this machine, put that installation in a tar file with `python/` as the top-level
directory and pass it to the builder.

In your project, set the [package image](images.md) to the imported digest
and raise the release version. Update the component versions in your draft
and set `options.isolation` to `L2`. Substitute your draft’s path below.

```bash
uv run awere-sdk pack
uv run awere install build/
uv run awere run drafts/run-spec.json
```

Read the summary’s isolation and each instance’s containment level and backend.
[Verify the export](../reproducibility/verify.md) to check which reproducibility
claims the records support.

Specification — [S9 Containment](../../spec/S9-containment.md)
