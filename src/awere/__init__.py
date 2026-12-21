"""AWERE: run reproducible experiments from independently implemented components.

`awere` is used through its command line, AWERE's normative interface for
experimenters (spec S11): an experiment directory holds the component pool, the runs and
the imported sources, and every command reads and writes JSON documents with `--json` and
`--jsonl`. Programs in any language, Python included, drive it as a child process. The
modules of this package are not a Python interface; the only public name is `__version__`.

Components are programs in any language that speak the host protocol (spec S5). Python
components are written with a separate distribution that has its own command for
packing them. `awere` depends on no other AWERE distribution. Verified run exports are read
with `awere read` and `awere export`; host and component authors check their work with
`awere protocol check` and `awere component check`.
"""

from awere.version import __version__

# The import binds the submodule `version` as an attribute of the package (which ruff
# cannot see); only `__version__` is public.
del version  # noqa: F821

__all__ = ["__version__"]
