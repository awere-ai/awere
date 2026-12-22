"""Classify source fences before Markdown expands snippets and highlights code."""

import re
from collections.abc import Collection
from itertools import groupby
from pathlib import Path

FENCE = re.compile(
    r"(?:^<!-- edit (\S+) -->\n)?^([ \t]*(?:`{3,}|~{3,}))([^\n]*)\n(.*?)^\2[ \t]*$",
    re.M | re.S,
)
INCLUDE = re.compile(r'--8<-- "([^":]+)(?::([^"]+))?"')
TURN_AGENT_INCLUDE = Path("docs/_snippets/guides/turn_agent.py")
FILES = {
    "python": "component.py",
    "json": "run-spec.json",
    "jsonc": "scenario.json",
    "toml": "pyproject.toml",
}


def turn_agent_snippet(root: Path) -> str:
    agent = root / (
        "packages/awere-sdk/src/awere_sdk/_authoring/examples/turn-based/src/turn_based/agent.py"
    )
    setup, decorator, handler = agent.read_text(encoding="utf-8").partition(
        "\n    @observation.handler\n"
    )
    if not decorator:
        raise ValueError(f"missing observation handler in {agent}")
    return (
        f"# --8<-- [start:setup]\n{setup.rstrip()}\n# --8<-- [end:setup]\n\n"
        f"# --8<-- [start:handler]{decorator}{handler.rstrip()}\n# --8<-- [end:handler]\n"
    )


def load_edit_lines(output: Path) -> dict[str, int]:
    """Read the starting lines published with the session transcripts."""
    starts = {}
    for path in sorted(output.glob("*-edit-lines.txt")):
        for row in path.read_text().splitlines():
            name, number = row.split()
            line = int(number)
            if line < 1 or name in starts:
                raise ValueError(f"{path}: invalid or duplicate line for edit {name}")
            starts[name] = line
    return starts


def blocks(
    source: str,
    page: Path,
    root: Path,
    edit_lines: dict[str, int],
    coloured: Collection[str] = (),
) -> str:
    """Give each block its label and opt in to copying only commands and files."""

    def render(match: re.Match[str]) -> str:
        edit_name, fence, info, body = match.groups()
        lang = info.strip("{} .").split(" ", 1)[0]
        snippet = INCLUDE.fullmatch(body.strip())
        title = re.search(r'title="([^"]+)"', info)
        if lang == "console" and snippet and snippet[1].startswith("docs/_sessions/"):
            # A console transcript interleaves shell prompts and their results.
            text = (root / snippet[1]).read_text()
            section = text.split(f"--8<-- [start:{snippet[2]}]\n")[1].split(
                "--8<-- [end:"
            )[0]
            parts = []
            for command, lines in groupby(
                section.splitlines(), lambda line: line.startswith("$ ")
            ):
                code = "\n".join(line[2:] if command else line for line in lines)
                parts.append(f"{fence}{'bash' if command else 'text'}\n{code}\n{fence}")
            return blocks("\n\n".join(parts), page, root, edit_lines, coloured)
        if lang == "text" and page.parent == Path("reference/cli"):
            kind, name = "help", "Help"
        elif lang == "text" and title and title[1] == "Project layout":
            kind, name = "layout", title[1]
        elif title or lang in FILES:
            kind = "file"
            if title:
                name = title[1]
            elif snippet:
                name = Path(snippet[1]).name
            elif "tutorial" in page.parts:
                raise ValueError(f"{page}: a tutorial file needs a title")
            elif lang in {"json", "jsonc"}:
                format_id = re.match(r'\s*\{\s*"format":\s*"awere\.([\w-]+)"', body)
                if format_id:
                    stem = format_id[1].removeprefix("conformance-")
                    name = f"{stem}.json"
                elif page.stem == "S7A-export-formats":
                    name = "export.json"
                elif page.stem == "sdk-state":
                    name = "sdk-state.json"
                elif page.stem.startswith("conformance-"):
                    name = "scenario.json"
                else:
                    name = FILES[lang]
            else:
                name = FILES[lang]
        elif lang in {"sh", "bash", "console"}:
            kind, name = "command", "Terminal"
        elif lang == "text" or "tutorial" not in page.parts:
            kind, name = "output", "Output"
        else:
            raise ValueError(f"{page}: unknown tutorial code block {info!r}")
        copy = "" if kind in {"output", "layout", "help"} else " .copy"
        patch = info.endswith(" edit")
        if edit_name or patch:
            if not title:
                raise ValueError(f"{page}: an edit needs a file name")
            start = 0
            if edit_name:
                start = edit_lines.get(edit_name, 0)
            if not start and (
                edit_name
                or page.parent == Path("tutorial")
                or page == Path("guide/projects/author-loop.md")
            ):
                raise ValueError(
                    f"{page}: missing recorded line for edit {edit_name!r}"
                )
            if snippet:
                body = (root / snippet[1]).read_text()
            rows = body.splitlines(keepends=True)
            if patch:
                signs = {"+": "a", "-": "r", " ": "c", "\n": "c"}
                kinds = "".join(signs[row[0]] for row in rows)
                body = "".join(row[1:] if row != "\n" else row for row in rows)
            else:
                kinds = "c" * len(rows)
            # Pygments drops blank lines at either end of the block.
            leading = len(body) - len(body.lstrip("\n"))
            body = body[leading:]
            trailing = max(0, len(body) - len(body.rstrip("\n")) - 1)
            copy = f" .edit-{start}-{leading}-{trailing}-{kinds}"
        highlight = re.search(r'hl_lines="[^"]+"', info)
        attrs = f' title="{name}"' + (" " + highlight[0] if highlight else "")
        if kind == "output" and page.parent == Path("tutorial") and snippet:
            path = Path(snippet[1])
            if (
                path.parent == Path("docs/_snippets/out")
                and snippet[2] is None
                and path.stem in coloured
            ):
                attrs = f" .awere-record-{path.stem}{attrs}"
        return f"{fence}{{.{lang or 'text'} .awere-{kind}{copy}{attrs}}}\n{body}{fence}"

    return FENCE.sub(render, source)


def highlighted_outputs(source: str, coloured: dict[str, str]) -> str:
    """Apply terminal styles inside the usual output box after highlighting."""
    return re.sub(
        r'<div class="awere-output awere-record-([\w-]+) highlight">'
        r"(.*?<code>).*?</code>",
        lambda match: (
            '<div class="awere-output highlight">'
            + match[2]
            + coloured[match[1]]
            + "</code>"
        ),
        source,
        flags=re.S,
    )


def inline_options(source: str) -> str:
    """Keep shell options in inline code together without altering copied text."""

    def mark(match: re.Match[str]) -> str:
        if match[1] is None:
            return match[0]
        code = re.sub(
            r"(?<!\S)--?[a-zA-Z0-9][\w-]*",
            r'<span class="awere-option">\g<0></span>',
            match[1],
        )
        return f"<code>{code}</code>"

    return re.sub(
        r"<pre\b[^>]*>.*?</pre>|<code>([^<]+)</code>", mark, source, flags=re.S
    )


def highlighted_edits(source: str) -> str:
    """Mark whole lines after highlighting, keeping each file's own lexer."""

    def edit(match: re.Match[str]) -> str:
        start, leading, trailing, kinds, header, code = match.groups()
        highlighted = code.splitlines() if int(leading) < len(kinds) else []
        lines = [""] * int(leading) + highlighted + [""] * int(trailing)
        number = int(start)
        append = all(kind == "a" for kind in kinds)
        rows = []
        for kind, row in zip(kinds, lines, strict=True):
            action = {"a": "Added", "r": "Removed", "c": "Context"}[kind]
            cue = (
                ""
                if kind == "c"
                else f'<span class="awere-visually-hidden">{action} </span>'
            )
            gutter = ""
            if number and (kind != "a" or append):
                gutter = (
                    '<span class="edit-line-number" aria-hidden="true" '
                    f'data-line="{number}"></span>'
                )
                number += 1
            rows.append(
                f'<span class="edit-{action.lower()}">{gutter}{cue}{row}</span>'
            )
        return (
            '<div class="awere-file awere-edit highlight">'
            + header
            + "\n".join(rows)
            + "\n</code>"
        )

    return re.sub(
        r'<div class="awere-file edit-(\d+)-(\d+)-(\d+)-([arc]*) highlight">'
        r"(.*?<code>)(.*?)</code>",
        edit,
        source,
        flags=re.S,
    )
