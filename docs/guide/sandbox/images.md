# Images

Pin the interpreter, libraries and tools for a sandboxed component by
declaring an OCI image. AWERE installs nothing in it.

## Run in an image, at L2

Use the manifest digest for a single platform. The optional reference
tells AWERE where to fetch a missing image.

```python
class Agent(sdk.Component[Config, State]):
    image = sdk.Image(
        "sha256:5f1c...",  # the digest of one platform's image manifest
        reference="docker.io/library/python:3.12-slim",  # where to fetch it, optional
    )
```

Set the digest on the class, in `[tool.awere-sdk]` or with
`awere-sdk pack --image DIGEST`. Keep the declarations consistent.
Changing the digest changes the package. Include `/bin/sh` and put Python
3.12.3 or later on the image's `PATH` as `python3`. Install the component's
third-party dependencies for that interpreter. The bundle supplies `awere_sdk`.

Check the environment with `awere-sdk check chess.agent:Agent --isolation L2`
or `awere component check PACKAGE --isolation L2`. Write under
`/awere/work` or a writable mount. Declare [snapshot directories](../state/snapshot-and-output-directories.md)
for files needed after restore. See [image requirements and debug overrides](../../reference/cli/awere.md#image-requirements).

Fetch an existing image by digest or import a local OCI layout, a tar of
one or a `docker save` file.

```bash
awere install docker.io/library/python@sha256:…
awere install ./image-layout
awere list images
```

In a terminal, AWERE shows download progress for both `awere install REFERENCE`
and an automatic pull at the start of a run.

### Add Python packages to a registry image

Build a new image. For example, save this as `Dockerfile` in an empty directory:

```dockerfile
FROM python:3.12-slim
RUN python3 -m pip install --no-cache-dir httpx==0.28.1
```

```bash
docker build -t study-python:1 .
docker save -o study-python.tar study-python:1
awere install study-python.tar
awere list images
```

Use the new manifest digest in `sdk.Image` and repack. Remove the old
`reference` or replace it with a reference to the published result.
On another machine, install the saved tar file or pull the published image.

### An image without a registry or a container engine

On a machine with neither, build the image as an OCI layout and import it with
`awere install DIR`. The [Python image builder](image-build.md#build-a-python-image-without-docker)
implements the following recipe.

1. Make a root directory. Put in it a static `busybox` as `bin/busybox` with `bin/sh` linked to it
   (for `/bin/sh`), and a relocatable CPython (for example python-build-standalone) with `python3`
   linked in `usr/bin`.
2. Copy the shared libraries that the interpreter and the wheels link (`ldd` lists them) to the same
   paths, and check that every one was found; a library that `ldd` misses fails only at the run.
3. Install the component's third-party dependencies into the interpreter's `site-packages`
   (`uv pip install --target`, offline from a wheel cache), but not `awere_sdk`. Leave out
   leftovers such as `pip`.
4. Make `tmp` (mode 1777) and `var/tmp`. `awere` adds the mount points it needs to the unpacked
   root, but an image that has them is clear about what it holds.
5. Write the root as one tar layer, then the OCI layout around it: `oci-layout`, a config blob (the
   `rootfs` with the layer's `diff_id`, `architecture`, `os`), a manifest blob and `index.json`.
   The digest to declare is the manifest's `sha256`.
6. Run `awere install layout-dir`, then `awere list images`. Both use the same
   configured image store.

The same bytes give the same digest only if the layer is reproducible: sort the tar entries, fix
the times and the owners, and write bytecode with unchecked-hash `.pyc` files, or none. Compiled
standard-library `.pyc` files differ from run to run otherwise.

### From a SIF file

Import an Apptainer or Singularity SIF directly, without a container engine:

```sh
awere install environment.sif
awere list images
```

Declare the resulting OCI manifest digest. Use an unencrypted primary
Squashfs partition and install `unsquashfs` from squashfs-tools 4.5.1 or later.
If the environment scripts fail to parse, use plain exports or supply
the environment explicitly, including `PATH`.

```sh
awere install environment.sif --no-image-environment --env PATH=/usr/bin:/bin --env MODEL=/opt/model
```

See [SIF conversion](../../reference/cli/awere.md#sif-conversion) for script
order, removed files and size limits.

Specification — [S9 Containment](../../spec/S9-containment.md)

[See the image examples](https://github.com/awere-ai/awere/tree/main/examples/images).
