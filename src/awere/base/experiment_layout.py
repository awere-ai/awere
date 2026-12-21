"""Shared experiment pool and working run paths."""

from pathlib import Path

AWERE_DIRECTORY = ".awere"
COMPONENTS = "components"
SCHEMAS = "schemas"
DATA = "data"
RUNS = "runs"
STORE = "store"
CODE = "code"
"""Read-only package bundles unpacked for the current attempt."""
RUN_SCHEMAS = "schemas"
"""Non-built-in schemas named by the run’s locks, laid out as in the schema pool."""
DATABASE_FILENAME = "metadata.sqlite"
STORE_MARKER = DATABASE_FILENAME
CLAIM_FILE = "attempt.claim"
SOURCES = "sources"
POOL_DIRECTORIES = (COMPONENTS, SCHEMAS, DATA, RUNS, SOURCES)


def sibling_pool(component_pool: Path, name: str) -> Path:
    """Locate another pool when an internal caller supplies a component pool path."""
    return component_pool.parent / name


def is_component_pool(directory: Path) -> bool:
    """Recognize component pools, including standalone pools used by the run layer."""
    return directory.name == COMPONENTS
