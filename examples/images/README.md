# A Python runtime image for L2

On Linux x86-64, get a trusted Python 3.12 `x86_64-unknown-linux-gnu-install_only.tar.gz`
file from [python-build-standalone releases](https://github.com/astral-sh/python-build-standalone/releases)
and a static BusyBox with the `sh` and `dirname` applets. The builder takes local
files and uses the machine's `ldd` and shared libraries. It runs offline, without
Docker or Podman.

```sh
python3.12 examples/images/build_python_image.py /path/to/python.tar.gz ./image-layout \
  --busybox /path/to/busybox
awere install ./image-layout
```

The script prints the OCI manifest digest. Set `image = "sha256:..."` in your
project's `[tool.awere-sdk]` and pack again before running at L2.
Use `awere remove image DIGEST` to delete the image from the shared image store.

For extra dependencies, install them into a separate directory with
`uv pip install --offline --python 3.12 --target DIR -r requirements.txt` from
your wheel cache and give the builder `--site-packages DIR`. Use trusted wheels
for Linux x86-64 and leave the SDK
out of that directory. The builder checks the interpreter and native extensions
with `ldd`, using the interpreter's own library directory. Install any missing
system library in a default search directory of the host's dynamic loader and retry.
The image uses those standard directories and the binaries' own library paths.
The same input files and host library bytes produce the same digest.
