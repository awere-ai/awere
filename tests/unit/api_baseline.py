"""Modules covered by the public Python API snapshot.

The snapshot covers the framework's `__version__` and the public modules listed
in `docs/reference/python-api.md`.
"""

STABLE_MODULES = (
    "awere",
    "awere_sdk",
    "awere_sdk.canonical",
    "awere_sdk.runs",
    "awere_sdk.testing",
)

OPEN_ANNOTATION_MODULES = (
    "awere_sdk",
    "awere_sdk.runs",
    "awere_sdk.testing",
)
"""SDK modules whose annotations are recorded but exempt from the closure check.

The SDK uses generic annotations for values such as those carried by typed ports
and schema handles.
"""
