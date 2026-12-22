"""Choose scratch for private data copies during Apptainer verification."""

import sys
import tempfile
from pathlib import Path

from awere.directories.verification import _unprotected_directory


def private_directory(scratch: Path, fallback: Path = Path("/tmp")) -> Path:
    if _unprotected_directory(scratch) is None:
        return scratch
    private = Path(tempfile.mkdtemp(prefix="awere-verify-", dir=fallback))
    try:
        if _unprotected_directory(private) is not None:
            raise OSError(f"{fallback} cannot keep a private copy of installed data")
        return private
    except BaseException:
        private.rmdir()
        raise


if __name__ == "__main__":
    print(private_directory(Path(sys.argv[1])))
