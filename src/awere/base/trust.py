"""Where a machine keeps its system certificate authorities (S9 9.6.4, 9.6.8).

Shared by the sandbox, which binds the attempt's CA over the bundle files an image
holds, and by the mediator's upstream client, which loads the machine's roots when it
originates TLS. A standalone Python (uv's python-build-standalone) names only
`/etc/ssl/cert.pem` by default, which Ubuntu does not have; these are the common real
locations to widen to.
"""

from __future__ import annotations

SYSTEM_BUNDLES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/cert.pem",
)
"""The common single-file certificate bundles, most to least likely on Linux."""

SYSTEM_CAPATHS = ("/etc/ssl/certs", "/etc/pki/tls/certs")
"""The common hashed certificate directories: a `capath` holds one certificate per
`<hash>.N` file, loaded on demand. The sandbox does not bind these (only the bundle
files); the upstream client loads them as trust roots."""
