"""The image store and `awere install IMAGE` (S9 9.4.9): OCI images, verified by
digest, unpacked safely into a store that every sandbox shares read-only.

The modules: `store` (the store and installing into it), `operations` (pull and import),
`registry` (the registry client), `source` (image files), `oci` (manifests), `unpack` and
`tar` (the hostile-input code), `stream` (digests, limits, decompression) and `errors`."""
