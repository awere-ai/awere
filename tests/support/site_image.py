"""An image for the example site (`examples/network/package/site`), or for the
token latency model (`examples/network/latency-tokens`) or the hostile model
of the release probes, made from this machine, so that `awere containment check --network-package DIR` runs
its probes with no registry:

    python -m tests.support.site_image OUT [tokens|hostile]
    awere containment check --network-package OUT/site        (or OUT/tokens, OUT/hostile)

It builds an image from this machine's Python and the libraries it links (the recipe of
`docs/component-authoring/own-environment.md`, as the framework's tests make theirs),
puts it in the image store (`AWERE_IMAGE_STORE`, or the default one), and writes the
package to `OUT/site` (or `OUT/tokens`, `OUT/hostile`) with the image's digest in its
manifest. The digest is of this
machine's files: another machine makes an image of its own. A package that is
published names the digest of an image its author built and published.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

from awere.image.store import Store
from awere.launch.probes.latency import write_package
from tests.support.sandbox_image import install_host_image

ROOT = Path(__file__).resolve().parents[2]
SITE = ROOT / "examples" / "network" / "package" / "site"
TOKENS = ROOT / "examples" / "network" / "latency-tokens"
PACKAGES = {"site": SITE, "tokens": TOKENS}


def make(
    out: Path, store: Store | None = None, package: str = "site"
) -> tuple[Path, str]:
    """The package `package` (`site`, `tokens` or `hostile`) with a local image in
    `store`: its directory and digest."""
    with tempfile.TemporaryDirectory(prefix="site-image-") as work:
        digest = install_host_image(store or Store(), Path(work))
    site = out / package
    if package == "hostile":
        write_package(site, digest)
    else:
        shutil.copytree(PACKAGES[package], site)
    manifest = json.loads((site / "manifest.json").read_text(encoding="utf-8"))
    manifest["image"] = {"digest": digest}
    (site / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return site, digest


def main() -> None:
    if len(sys.argv) not in (2, 3) or sys.argv[2:] not in ([], ["tokens"], ["hostile"]):
        sys.exit("usage: python -m tests.support.site_image OUT [tokens|hostile]")
    site, digest = make(Path(sys.argv[1]), package=(sys.argv[2:] or ["site"])[0])
    print(f"image {digest}\nawere containment check --network-package {site}")


if __name__ == "__main__":
    main()
