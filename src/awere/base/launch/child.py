"""Python children that run the code of the process that starts them.

A child is started with `-I`, so that no environment variable or user site reaches it. `-I`
also drops `PYTHONPATH`, so a child would import whichever `awere` its interpreter has
installed, which is not the parent's when the parent loaded `awere` from a checkout or
another build. `command` starts the child through a short bootstrap that puts the directory
the parent's `awere` was loaded from first on `sys.path`, checks that the `awere` it then
imports is that package, and fails with a clear error if it is not, before any `awere` code
of the child runs.
"""

from __future__ import annotations

import os

MISMATCH_STATUS = 97
"""The exit status of a child that does not run the code of its parent."""

BOOTSTRAP = (
    "import os, sys\n"
    "expected, module = sys.argv[1], sys.argv[2]\n"
    "sys.argv[:] = [module, *sys.argv[3:]]\n"
    "sys.path.insert(0, os.path.dirname(expected))\n"
    "try:\n"
    "    import awere\n"
    "    found = os.path.realpath(os.path.dirname(awere.__file__))\n"
    "except ImportError as error:\n"
    "    found = 'not importable (%s)' % error\n"
    "if found != expected:\n"
    "    sys.stderr.write('awere child: the parent runs awere from %s, this process '\n"
    "                     'would run it from %s\\n' % (expected, found))\n"
    "    sys.exit(97)\n"
    "import runpy\n"
    "runpy.run_module(module, run_name='__main__', alter_sys=True)\n"
)


def package_directory() -> str:
    """The directory that this process loaded the `awere` package from."""
    here = os.path.realpath(__file__)  # awere/base/launch/child.py
    return os.path.dirname(os.path.dirname(os.path.dirname(here)))


def command(
    python: str,
    module: str,
    *arguments: str,
    package: str | None = None,
) -> list[str]:
    """The command of `python -I -m module arguments` that runs this process's `awere`.

    `package` names the directory the child must load `awere` from; this process's own
    unless a test forces a mismatch.
    """
    expected = package if package is not None else package_directory()
    return [python, "-I", "-B", "-c", BOOTSTRAP, expected, module, *arguments]
