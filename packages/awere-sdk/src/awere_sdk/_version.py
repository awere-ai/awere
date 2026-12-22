"""The version of the `awere-sdk` distribution.

It is a literal, not the installed metadata: an editable install keeps the version it
was installed with, so the source says what the code is. `[project].version` in
`pyproject.toml` is the same string (`tests/unit/test_version.py` checks it).
"""

from typing import Final

__version__: Final = "0.9.1"
"""The version of the installed SDK source."""
