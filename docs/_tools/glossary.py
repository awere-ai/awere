"""Generate the glossary's index and term pages in the staged docs tree."""

import json
import re
from itertools import groupby
from pathlib import Path
from urllib.parse import unquote

ENTRY = re.compile(r"^## (.+) \{ #([\w-]+) \}$", re.M)
RELATIVE_LINK = re.compile(r"(?<=\]\()(?!(?:[\w+.-]+:|[/#]))(?=\S)")
LEGACY_LINK = re.compile(
    r'(?<=\shref=")((?:(?:https://awere\.dev)?/(?:[^"#]*/)?guide/|'
    r'(?:\.\.?/)*(?:guide/)?)glossary/)(?:index\.html)?#([^"]+)(?=")'
)
GLOSSARY = "guide/glossary"


def read_glossary(index: Path) -> dict[str, tuple[str, str]]:
    _, *parts = ENTRY.split(index.read_text(encoding="utf-8"))
    entries = {}
    for term, key, body in zip(parts[::3], parts[1::3], parts[2::3], strict=True):
        if key in entries:
            raise ValueError(f"duplicate glossary entry {key}")
        entries[key] = (term, body.strip())
    if not entries:
        raise ValueError("the glossary has no entries")
    return entries


def definitions(entries: dict[str, tuple[str, str]]) -> dict[str, str]:
    return {key: body.splitlines()[0] for key, (_, body) in entries.items() if body}


def stage_glossary(docs: Path, entries: dict[str, tuple[str, str]]) -> dict[str, str]:
    index = docs / f"{GLOSSARY}.md"
    keys = sorted(entries, key=lambda key: entries[key][0].casefold())
    summaries = definitions(entries)
    index_lines = [
        "---\nglossary_index: true\nhide: [toc]\n"
        "description: Look up AWERE terms and find the guides that explain how to use them.\n"
        "---\n\n# Glossary\n",
        '<div class="awere-glossary" markdown="block">',
    ]
    pages = {}
    for letter, group in groupby(keys, key=lambda key: entries[key][0][0].upper()):
        label = f"glossary-letter-{letter.lower()}"
        index_lines.extend(
            [
                f'<section class="awere-glossary-group" aria-labelledby="{label}" markdown="block">',
                f'<p class="awere-glossary-letter" id="{label}">{letter}</p>\n',
            ]
        )
        for key in group:
            term, body = entries[key]
            path = f"{GLOSSARY}/{key}"
            pages[path] = term
            index_lines.append(f"- [{term}](glossary/{key}.md){{ #{key} }}")
            text = RELATIVE_LINK.sub("../", body)
            summary = summaries.get(key, "").replace("`", "")
            page = docs / f"{path}.md"
            page.parent.mkdir(exist_ok=True)
            page.write_text(
                "---\nglossary_term: true\nhide: [toc]\n"
                f"description: {json.dumps(summary, ensure_ascii=False)}\n---\n\n# {term}\n\n"
                f"{text}\n\n[Back to glossary](../glossary.md){{ .awere-glossary-back }}\n",
                encoding="utf-8",
            )
        index_lines.append("\n</section>")
    index_lines.append("</div>\n")
    index.write_text("\n".join(index_lines), encoding="utf-8")
    return pages


def link_to_terms(source: str, terms: dict[str, str], page: str) -> str:
    def link(match: re.Match[str]) -> str:
        key = unquote(match[2])
        if key not in terms:
            raise ValueError(f"{page}: no glossary entry for {key}")
        return f"{match[1]}{key}/"

    return LEGACY_LINK.sub(link, source)
