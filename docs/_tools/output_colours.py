"""Record terminal SGR spans as character offsets in plain Tutorial output."""

import json
import re
from collections.abc import Callable
from hashlib import sha256
from html import escape
from pathlib import Path

ANSI = re.compile(r"\x1b\[([0-9;]*)m")
STYLES = {1: "bold", 2: "dim", 31: "red", 32: "green", 33: "yellow"}
TRANSCRIPT = re.compile(r"(\d+)-[\w-]+\.txt")
MANIFEST = "colours.json"
Span = tuple[int, int, int]
Record = tuple[str, list[Span]]


def is_transcript(name: str) -> bool:
    return bool(TRANSCRIPT.fullmatch(name)) and not name.endswith("-edit-lines.txt")


def digest(plain: str) -> str:
    return sha256(plain.encode("utf-8")).hexdigest()


def record(plain: str, ansi: str, normalize: Callable[[str], str]) -> Record:
    """Check the text and capture the SGR runs emitted by the two CLIs."""
    # SGR contains word characters (the final m). Give normalization non-word
    # markers so a styled run ID still matches at a word boundary.
    markers = {str(code): chr(0xE000 + code) for code in (0, *STYLES)}
    if any(marker in ansi for marker in markers.values()):
        raise ValueError("unexpected character reserved for terminal styles")
    marked = ANSI.sub(lambda match: markers.get(match[1], match[0]), ansi)
    if "\x1b" in marked:
        raise ValueError("unexpected terminal escape")
    parts = re.split("([" + "".join(markers.values()) + "])", normalize(marked))
    if "".join(parts[::2]) != plain:
        raise ValueError("colour capture differs from the plain transcript")
    spans = []
    offset = len(parts[0])
    for marker, text in zip(parts[1::2], parts[2::2], strict=True):
        end = offset + len(text)
        sgr = ord(marker) - 0xE000
        if sgr and text:
            spans.append((offset, end, sgr))
        offset = end
    return digest(plain), spans


def load_manifest(output: Path) -> dict[str, dict[str, Record]]:
    path = output / MANIFEST
    entries = json.loads(path.read_text(encoding="utf-8"))
    # JSON decodes tuples as lists. Keep the same shape as the replay results.
    return {
        stage: {
            name: (checksum, [tuple(span) for span in spans])
            for name, (checksum, spans) in records.items()
        }
        for stage, records in entries.items()
    }


def write_manifest(output: Path, entries: dict[str, dict[str, Record]]) -> None:
    path = output / MANIFEST
    pending = path.with_suffix(".tmp")
    pending.write_text(
        json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    pending.replace(path)


def coloured_outputs(output: Path) -> dict[str, str]:
    """Validate the manifest against every published transcript before rendering."""
    entries = load_manifest(output)
    stages: dict[str, dict[str, Path]] = {}
    for path in sorted(output.glob("*.txt")):
        if is_transcript(path.name):
            stages.setdefault(path.name.split("-", 1)[0], {})[path.name] = path
    rendered = {}
    for stage in sorted(stages.keys() | entries.keys()):
        transcripts = stages.get(stage, {})
        records = entries.get(stage, {})
        if records.keys() != transcripts.keys():
            raise ValueError(
                f"Tutorial {stage}: missing or obsolete output colour records"
            )
        for name, path in transcripts.items():
            plain = path.read_text(encoding="utf-8")
            checksum, spans = records[name]
            if checksum != digest(plain):
                raise ValueError(f"{path}: stale output colour record")
            end = 0
            for start, stop, sgr in spans:
                if not end <= start < stop <= len(plain) or sgr not in STYLES:
                    raise ValueError(f"{path}: invalid output colour span")
                end = stop
            if spans:
                rendered[path.stem] = styled(plain, spans)
    return rendered


def styled(plain: str, spans: list[Span]) -> str:
    parts = []
    end = 0
    for start, stop, sgr in spans:
        parts.append(escape(plain[end:start], quote=False))
        parts.append(
            f'<span class="awere-sgr-{STYLES[sgr]}">{escape(plain[start:stop], quote=False)}</span>'
        )
        end = stop
    parts.append(escape(plain[end:], quote=False))
    return "".join(parts)
