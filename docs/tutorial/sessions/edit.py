"""Apply the exact file blocks printed in the tutorial."""

import re
import sys
from pathlib import Path

TUTORIAL = Path(__file__).resolve().parent.parent
EDIT = re.compile(
    r'<!-- edit (\S+) -->\n```\w+ title="([^"]+)"( edit)?\n(.*?)^```',
    re.M | re.S,
)


def split_edit(code: str) -> tuple[str, str]:
    """Return original and replacement, including unchanged context."""
    rows = code.splitlines(keepends=True)
    if not rows or any(row[0] not in " +-\n" for row in rows):
        raise ValueError("Expected a space, + or - before each edit line")

    def excluding(sign: str) -> str:
        return "".join(
            row[1:] if row != "\n" else row for row in rows if row[0] != sign
        )

    return excluding("+"), excluding("-")


def apply(root: Path, *names: str) -> dict[str, int]:
    """Apply the blocks and return their starting line numbers in edit order."""
    blocks = {
        name: (path, edit, code)
        for page in (
            *TUTORIAL.glob("*.md"),
            TUTORIAL.parent / "guide/projects/author-loop.md",
        )
        for name, path, edit, code in EDIT.findall(page.read_text())
    }
    starts = {}
    for name in names:
        filename, edit, code = blocks[name]
        path = root / filename
        line = 1
        if edit:
            before, after = split_edit(code)
            source = path.read_text()
            if before and source.count(before) != 1:
                raise ValueError(f"{filename}: expected one match for edit {name}")
            start = source.index(before) if before else len(source)
            line += source.count("\n", 0, start)
            code = source[:start] + after + source[start + len(before) :]
        elif path.exists():
            raise FileExistsError(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(code)
        starts[name] = line
    return starts


if __name__ == "__main__":
    for name, line in apply(Path.cwd(), *sys.argv[1:]).items():
        print(name, line)
