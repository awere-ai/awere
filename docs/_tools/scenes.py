"""Compose SVG frames from the explorer's recorded evidence at site build time."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any

ART = Path(__file__).resolve().parents[1] / "assets/explorer/art"
COLORS = ("#1e9fe3", "#e7a35b", "#5bc2e7")
INK = "#12151c"
PAPER = "#f6f4ef"
DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")
type Row = dict[str, Any]
type Layers = dict[str, tuple[str, int, int, int]]


def use(name: str, x: int, y: int, angle: int = 0, key: str = "") -> str:
    attr = f' data-object="{key}"' if key else ""
    return f'<use{attr} href="#{name}" transform="translate({x} {y}) rotate({angle})"/>'


def text(x: int, y: int, value: str, size: int = 18, fill: str = "currentColor") -> str:
    return f'<text x="{x}" y="{y}" text-anchor="middle" font-size="{size}" fill="{fill}">{escape(value)}</text>'


@dataclass
class Drawing:
    name: str
    width: int
    height: int
    base: str = ""
    symbols: dict[str, str] = field(default_factory=dict)

    def svg(self, frame: Row, prefix: str = "") -> str:
        art = (
            (ART / f"{self.name}.svg")
            .read_text()
            .split("<defs>")[1]
            .split("</defs>")[0]
        )
        art += "".join(
            f'<g id="{name}">{body}</g>' for name, body in self.symbols.items()
        )
        messages, parts = [], []
        for key, values in frame["objects"].items():
            layer = messages if key.startswith("message-") else parts
            layer.append(use(*values, key=key))
        scene = f"<defs>{art}</defs>{self.base}"
        if messages:
            scene += f'<g data-chat="" clip-path="url(#{prefix}chat-window)">{"".join(messages)}</g>'
        scene += f'<g data-motion="">{"".join(parts)}</g>'
        scene = scene.replace('id="', f'id="{prefix}').replace(
            'href="#', f'href="#{prefix}'
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" role="img" aria-label="{escape(frame["alt"])}" '
            f'viewBox="0 0 {self.width} {self.height}" font-family="var(--brand-font-text, sans-serif)" font-weight="bold" fill="currentColor">'
            + scene.replace("\n", "")
            + "</svg>"
        )


def floor(state: Row) -> Drawing:
    drawing = Drawing("warehouse", 680, 440)
    drawing.base = """
    <rect x="11" y="12" width="658" height="416" rx="16" stroke="currentColor" stroke-opacity=".42" stroke-width="2" fill="#5bc2e7" fill-opacity=".08"/>
    <rect x="20" y="20" width="640" height="400" rx="9" stroke="currentColor" stroke-opacity=".56" stroke-width="2" fill="none"/>
    <path d="M37 20h60m486 0h60M37 420h60m486 0h60" stroke="#1e9fe3" stroke-width="6"/>
    """
    for x in range(100, 660, 80):
        drawing.base += f'<path d="M{x} 20v400" stroke="currentColor" opacity=".21"/>'
    for y in range(100, 420, 80):
        drawing.base += f'<path d="M20 {y}h640" stroke="currentColor" opacity=".21"/>'
    for x, y in state["blocked"]:
        px, py = 60 + x * 80, 60 + y * 80
        drawing.base += use("shelf", px, py)
        for slot in range(6):
            if (slot + x * 3 + y * 2) % 7 not in (0, 3):
                drawing.base += use(
                    "stock", px + 23 * (slot % 3 - 1), py + slot // 3 * 24 - 13
                )
    for package in state["packages"].values():
        for key, mark in (("origin", "pickup"), ("destination", "dock")):
            x, y = package[key]
            drawing.base += use(mark, 60 + x * 80, 60 + y * 80)
    drawing.symbols["due"] = '<g opacity=".3"><use href="#carton"/></g>'
    for i, robot in enumerate(sorted(state["robots"])):
        color = COLORS[i]
        drawing.symbols[robot] = f'<use href="#truck" fill="{color}"/>'
        drawing.symbols["trail-" + robot] = (
            f'<circle r="4" fill="{color}" stroke="currentColor" stroke-width=".7" opacity=".75"/><path d="M8 0H72" stroke="{color}" stroke-width="3" stroke-dasharray="7 6" opacity=".6"/>'
        )
        drawing.symbols["badge-" + robot] = (
            f'<rect x="-13" y="18" width="26" height="20" rx="6" fill="{INK}" stroke="{color}" stroke-width="2"/>'
            + text(0, 34, robot[-1].upper(), 16, PAPER)
        )
    return drawing


def warehouse(
    drawing: Drawing, states: list[Row], difference: int, changed: bool, data: Row
) -> list[Row]:
    frames = []
    headings: dict[str, int] = {}
    angles = {(0, 1): 90, (0, -1): -90, (1, 0): 0, (-1, 0): 180}
    for i, state in enumerate(states):
        items: Layers = {}
        info = []
        positions = []
        for name, robot in sorted(state["robots"].items()):
            x, y = robot["position"]
            for j, old in enumerate(states[max(0, i - 5) : i]):
                u, v = old["robots"][name]["position"]
                ahead = states[max(0, i - 5) + j + 1]["robots"][name]["position"]
                if [u, v] != ahead:
                    a = angles[ahead[0] - u, ahead[1] - v]
                    items[f"trail-{name}-{u}-{v}"] = (
                        "trail-" + name,
                        60 + 80 * u,
                        60 + 80 * v,
                        a,
                    )
            if i:
                u, v = states[i - 1]["robots"][name]["position"]
                if (u, v) != (x, y):
                    headings[name] = angles[x - u, y - v]
        badges: Layers = {}
        occupied = [robot["position"] for robot in state["robots"].values()]
        for key, package in sorted(state["packages"].items()):
            status = package["status"]
            if status == "scheduled":
                x, y = package["origin"]
                items["due-" + key] = ("due", 60 + 80 * x, 60 + 80 * y, 0)
            if status in ("available", "delivered"):
                x, y = package["destination" if status == "delivered" else "origin"]
                px, py = 60 + 80 * x, 60 + 80 * y
                if [x, y] in occupied:
                    badges[key] = ("beside", px - 24, py - 22, 0)
                else:
                    items[key] = ("carton", px, py, 0)
                if status == "delivered":
                    badges["done-" + key] = ("received", px, py, 0)
        for name, robot in sorted(state["robots"].items()):
            x, y = robot["position"]
            px, py = 60 + 80 * x, 60 + 80 * y
            angle = headings.get(name, 180 if name == "robot-c" else 0)
            items[name] = (name, px, py, angle)
            items["badge-" + name] = ("badge-" + name, px, py, 0)
            carrying = robot["carrying"]
            if carrying:
                items[carrying] = ("carton", px, py, 0)
            finished = all(
                p["status"] == "delivered"
                for p in state["packages"].values()
                if p["owner"] == name
            )
            waiting = (robot["hold"] or {}).get("kind") == "wait" and not finished
            if waiting:
                items["pause-" + name] = ("parked", px, py, 0)
            if changed and i == difference and name == "robot-b":
                items["focus"] = ("focus", px, py, 0)
            label = name[-1].upper()
            previous = states[max(0, i - 1)]["robots"][name]
            if waiting:
                action = "waits"
            elif previous["score"] < robot["score"]:
                action = "delivers a box"
            elif carrying and not previous["carrying"]:
                action = "picks up a box"
            elif previous["position"] != robot["position"]:
                direction = {0: "east", 90: "south", 180: "west", -90: "north"}[angle]
                action = f"moves {direction}" + (" with a box" if carrying else "")
            else:
                action = "is parked" if finished else "is ready"
            info.append(f"{label} {action}.")
            positions.append(f"{label} in column {x + 1}, row {y + 1}")
        items.update(badges)
        arrived = sum(
            package["status"] != "scheduled"
            and states[i - 1]["packages"][key]["status"] == "scheduled"
            for key, package in state["packages"].items()
            if i
        )
        if arrived:
            info.insert(0, f"{arrived} more boxes arrive.")
        score = f"{state['deliveries']} of {len(state['packages'])} delivered"
        frames.append(
            dict(
                objects=items,
                alt=f"Tick {state['tick']}. {score}. " + " ".join(info + positions),
                score=score,
                status=" ".join(info),
                carried=[
                    r["carrying"] for r in state["robots"].values() if r["carrying"]
                ],
            )
        )
    return frames


def board() -> Drawing:
    drawing = Drawing("chess", 410, 410)
    for i in range(8):
        drawing.base += text(47 + i * 45, 403, "abcdefgh"[i]) + text(
            12, 54 + i * 45, str(8 - i)
        )
        for j in range(8):
            color = "#e9e9de" if (i + j) % 2 == 0 else "#71a6be"
            drawing.base += f'<rect x="{25 + j * 45}" y="{25 + i * 45}" width="45" height="45" fill="{color}"/>'
    drawing.symbols["from"] = '<rect width="45" height="45" fill="#ffd292"/>'
    drawing.symbols["to"] = '<rect width="45" height="45" fill="#e7a35b"/>'
    drawing.symbols["mate"] = (
        '<rect width="45" height="45" fill="#5bc2e7"/><path d="M2 3h41v39H2Z" fill="none" stroke="#0b5a88" stroke-width="3"/>'
    )
    drawing.symbols["square"] = (
        '<rect x="0" y="0" width="45" height="45" stroke="#12151c" stroke-width="3" stroke-dasharray="6 3" fill="none"/>'
    )
    return drawing


def square(s: str) -> tuple[int, int]:
    return 25 + 45 * "abcdefgh".index(s[0]), 25 + 45 * (8 - int(s[1]))


def chess(
    drawing: Drawing, states: list[Row], difference: int, changed: bool, data: Row
) -> list[Row]:
    frames = []
    ids: dict[str, str] = {}
    kings: set[str] = set()
    for i, state in enumerate(states):
        start, end = state["move"][:2], state["move"][2:4]
        # Move the identity along with the piece, including the rook
        # on castling and the pawn that becomes a promoted piece.
        moving = {end: start}
        if (
            start in ("e1", "e8")
            and end[0] in "cg"
            and start[1] == end[1]
            and ids.get(start) in kings
        ):
            rank_name = start[1]
            rook_from, rook_to = ("h", "f") if end[0] == "g" else ("a", "d")
            moving[rook_to + rank_name] = rook_from + rank_name
        previous, ids = ids, {}
        kings = set()
        top: Layers = {}
        items: Layers = {
            "start": ("from", *square(start), 0),
            "end": ("to", *square(end), 0),
        }
        pieces = dict(
            zip(
                "kqrbnp",
                ("king", "queen", "rook", "bishop", "knight", "pawn"),
                strict=True,
            )
        )
        positions: dict[str, list[str]] = {"White": [], "Black": []}
        for rank, row in enumerate(state["position"].split()[0].split("/")):
            file = 0
            for piece in row:
                if piece.isdigit():
                    file += int(piece)
                    continue
                cell = "abcdefgh"[file] + str(8 - rank)
                kind = ("l" if piece.isupper() else "d") + piece.lower()
                color = "White" if piece.isupper() else "Black"
                positions[color].append(f"{pieces[piece.lower()]} {cell}")
                if (
                    state["termination_reason"] == "checkmate"
                    and piece.lower() == "k"
                    and color.lower() == state["side_to_move"]
                ):
                    items["mate"] = ("mate", *square(cell), 0)
                key = previous.get(moving.get(cell, cell), "at-" + cell)
                ids[cell] = key
                if piece.lower() == "k":
                    kings.add(key)
                layer = top if cell in moving else items
                layer[key] = ("piece-" + kind, *square(cell), 0)
                file += 1
        items.update(top)
        if changed and i == difference:
            items["focus"] = ("square", *square(end), 0)
        side = "White" if state["side_to_move"] == "black" else "Black"
        last = state["termination_reason"]
        score = {
            "ongoing": f"{side} plays {start}–{end}",
            "checkmate": f"{side} wins by checkmate",
            "maximum_plies": "Draw at the move limit",
        }[last]
        move = f"{side} plays {start}–{end}"
        frames.append(
            dict(
                objects=items,
                score=score,
                alt=f"Turn {i + 1}. {move}. "
                + ". ".join(
                    color + " " + ", ".join(squares)
                    for color, squares in positions.items()
                ),
                status=f"{move}.",
            )
        )
    return frames


def chat(calendars: Row) -> Drawing:
    drawing = Drawing("meeting", 440, 322)
    participants = " · ".join(name.title() for name in calendars)
    drawing.base = (
        '<rect x="1" y="1" width="438" height="204" rx="10" fill="var(--md-default-bg-color)" '
        'stroke="currentColor" stroke-opacity=".28"/>'
        '<path d="M2 30H438V195Q438 204 429 204H11Q2 204 2 195Z" opacity=".07"/>'
        '<path d="M1 30H439" stroke="currentColor" stroke-opacity=".18"/>'
        '<text x="13" y="21" font-size="16">Meeting</text>'
        '<g fill="currentColor" font-weight="normal">'
        f'<text x="426" y="21" text-anchor="end" font-size="15">{escape(participants)}</text>'
    )
    for col, day in enumerate(DAYS):
        drawing.base += text(132 + col * 65, 225, day[:3], 15)
    for row, name in enumerate(calendars):
        y = 245 + row * 30
        drawing.base += text(55, y + 6, name.title(), 16)
        for col in range(len(DAYS)):
            drawing.base += f'<rect x="{107 + col * 65}" y="{y - 12}" width="50" height="24" rx="5" opacity=".065"/>'
    drawing.base += "</g>"
    return drawing


def meeting(
    drawing: Drawing, states: list[Row], difference: int, changed: bool, data: Row
) -> list[Row]:
    """Fill the window from the top, then scroll one row per new message."""
    frames = []
    outcome = states[-1]
    edit = data["change_set"]["changes"][0]
    objections: list[str] = []
    for i, state in enumerate(states[:-1]):
        speaker, words = state["speaker"], state["text"]
        proposal = next(
            day for day in DAYS if f"about {day}?" in words or words.startswith(day)
        )
        time = data["times"][i] / 1e9
        # The same symbol follows a message as it moves up the window.
        bubble = f"line-{int(changed)}-{i}"
        border = (
            'stroke="var(--md-typeset-a-color)" stroke-width="2"'
            if changed and i == difference
            else 'stroke="currentColor" stroke-opacity=".14"'
        )
        drawing.symbols[bubble] = (
            f'<use href="#{speaker}" transform="translate(22 26) scale(.21)"/>'
            f'<path d="M56 1H414Q425 1 425 12V40Q425 51 414 51H56Q46 51 46 41V10L40 1Z" fill="var(--md-default-bg-color)" {border}/>'
            f'<text x="58" y="19" font-size="15" fill="var(--md-typeset-a-color)">{escape(speaker.title())}</text>'
            f'<text x="411" y="19" font-size="14" font-weight="normal" text-anchor="end">{time:g} s</text>'
            f'<text x="58" y="41" font-weight="normal" font-size="16">{escape(words)}</text>'
        )
        first = max(0, i - 2)
        items: Layers = {
            f"message-{j}": (f"line-{int(changed)}-{j}", 5, 35 + (j - first) * 56, 0)
            for j in range(first, i + 1)
        }
        objections.append(
            words.split("do ")[1].split(".")[0] if "can't do" in words else ""
        )
        notes = []
        for row, (person, settings) in enumerate(data["calendars"].items()):
            changed_memory = (
                person == edit["instance"] and changed and i >= data["split"]
            )
            count = edit["set"]["memory"] if changed_memory else settings["memory"]
            remembered = set(objections[-count:]) - {""}
            marks = []
            for j, day in enumerate(DAYS):
                x, y = 132 + j * 65, 245 + row * 30
                if speaker == person and day == proposal and "?" in words:
                    items["proposed"] = ("proposal", x, y, 0)
                if day in settings["busy"] or day in remembered:
                    mark = "busy" if day in settings["busy"] else "memory"
                    items[f"{person}-{j}"] = (mark, x, y, 0)
                    marks.append(f"{day} {'busy' if mark == 'busy' else 'ruled out'}")
                if changed and i == difference and person == "ben" and day == "Monday":
                    items["focus"] = ("day-focus", x, y, 0)
            notes.append(f"{person.title()}: {', '.join(marks)}.")
        score = (
            f"{speaker.title()} {'proposes' if '?' in words else 'accepts'} {proposal}"
        )
        if i == len(states) - 2:
            score = f"{outcome['day']} in {outcome['messages']} messages"
        frames.append(
            dict(
                objects=items,
                score=score,
                alt=f"{time:g} s. {speaker.title()}: {words} {score}. "
                + " ".join(notes),
                status=f"{speaker.title()}: {words}",
            )
        )
    return frames


def storyboard(recording: Row) -> tuple[Drawing, Row]:
    """One picture for each completed step, and where the branch leaves."""
    raw = recording["frames"]
    checkpoint = recording["checkpoint"]
    cut = checkpoint["cut"]["time"]
    prefix = [row for row in raw["run"] if row["t"] < cut]
    original, branch = raw["run"], prefix + raw["derive"]
    difference = next(
        i
        for i, pair in enumerate(zip(original, branch, strict=False))
        if pair[0] != pair[1]
    )
    name = recording["example"]
    before, after = original[difference]["state"], branch[difference]["state"]
    if name == "warehouse":
        scene, render = floor(original[0]["state"]), warehouse
        edit, retry, pace = "B waits", "let B wait", 650
        cause = (
            "B waits at the junction instead of turning north, blocking A behind it."
        )
        matched = (
            before["robots"]["robot-b"]["position"] == [3, 1]
            and after["robots"]["robot-b"]["hold"]["kind"] == "wait"
        )
    elif name == "chess":
        scene, render = board(), chess
        edit, retry = "first legal move", "let White play the first legal move"
        pace = 950
        cause = "White moves the rook to b1 instead of sacrificing the queen on g8, missing mate."
        matched = before["move"] == "d5g8" and after["move"] == "a1b1"
    else:
        scene, render = chat(recording["calendars"]), meeting
        edit, retry, pace = "shorter memory", "give Ben a shorter memory", 1200
        cause = "Ben suggests Monday again. He has forgotten Chloe’s objection."
        matched = after["speaker"] == "ben" and "Monday?" in after["text"]
    if not matched:
        raise ValueError(f"{name}: review the explanation of the first difference")

    tracks, clocks = [], []
    for changed, track in enumerate((original, branch)):
        times = [r["t"] for r in track]
        settings = {**recording, "split": len(prefix), "times": times}
        tracks.append(
            render(
                scene, [r["state"] for r in track], difference, bool(changed), settings
            )
        )
        # A meeting's last record repeats the time of its final message.
        clocks.append([t / 1e9 for t in times[: len(tracks[-1])]])
    if any(a != b for a, b in zip(*clocks, strict=False)):
        raise ValueError(f"{name}: equal steps need equal times")
    return scene, dict(
        tracks=tracks,
        times=max(clocks, key=len),
        checkpoint=checkpoint["name"],
        checkpoint_time=cut / 1e9,
        # The last step completed before the checkpoint.
        cut=len(prefix) - 1,
        difference=difference,
        edit=edit,
        retry=retry,
        pace=pace,
        cause=cause,
    )


def excerpt(change_set: Row, key: str) -> str:
    """The instance and the setting that matters, as they stand in the file."""
    (change,) = change_set["changes"]
    member = "set" if "set" in change else "config"
    config = json.dumps({key: change[member][key]}, indent=2).splitlines()
    if len(change[member]) > 1:
        config.insert(1, "  …")
    rows = [f'"instance": "{change["instance"]}",', f'"{member}": ' + config[0]]
    rows += [
        f"<mark>{escape(row, quote=False)}</mark>" if f'"{key}"' in row else row
        for row in config[1:]
    ]
    return "\n".join(rows)


def panel(drawing: Drawing, show: Row, recording: Row) -> str:
    """The first picture and its alternative need neither a fetch nor a click."""
    name = drawing.name
    prefix = name + "-"
    poster = show["tracks"][0][0]
    titles = {
        "chess": "Can White find mate?",
        "warehouse": "Can all six packages arrive?",
        "meeting": "Will they agree on a day?",
    }
    legends = {
        "warehouse": "Dashed bay: pickup. Blue bay: delivery. Faint box: arrives later. Pause mark: robot waits.",
        "meeting": "× busy · − remembered objection · ● proposed day",
        "chess": "Amber marks the last move. Each player takes one turn at a time.",
    }
    about, setting = {
        "warehouse": ("Three robots and a floor.", "mode"),
        "chess": ("Two players and a board.", "strategy"),
        "meeting": ("Three attendees and a room.", "memory"),
    }[name]

    links = f'<a href="examples/#{name}">Run it yourself →</a>'
    if name == "meeting":
        links += ' <a href="tutorial/run-a-study/">Start the tutorial →</a>'

    def block(kind: str, title: str, code: str) -> str:
        return (
            f'<div class="awere-{kind}"><span class="filename">{title}</span>'
            f"<pre><code>{code}</code></pre></div>"
        )

    def result(run: int) -> str:
        score = escape(show["tracks"][run][-1]["score"])
        return f'<p data-result="">Result: <strong>{score}</strong></p>'

    commands = recording["commands"]
    # An option and its value stay on one line.
    run, derive = (
        re.sub(r"(?<= )-\S+ \S+", r"<span>\g<0></span>", escape(commands[key]))
        for key in ("run", "derive")
    )
    draft = commands["derive"].split(" -c ")[1].split()[0] + ".json"
    slider = '<div role="slider" tabindex="0"{}></div>'
    digests = "".join(
        f"<div>{title} <code>{escape(recording['digests'][track])}</code></div>"
        for track, title in (
            ("run", "Original"),
            ("restore", "Restored"),
            ("derive", "Changed"),
        )
    )
    return "".join(
        [
            f'<section class="study-player" data-example="{name}" data-prefix="{prefix}" aria-label="{name.title()} study">',
            '<div class="study-stage">',
            f'<div class="study-heading"><strong>{titles[name]}</strong><span data-counter=""></span></div>',
            '<div class="study-controls" hidden><button type="button" data-play="">Play</button>',
            '<button type="button" data-step="">Step</button>',
            '<span data-status="" role="status"></span></div>',
            '<div class="study-pictures"><div class="study-view">',
            '<span class="study-track">Original</span>',
            drawing.svg(poster, prefix),
            f'<strong data-score="">{escape(poster["score"])}</strong></div></div>',
            f'<div class="study-legend">{legends[name]}</div>',
            '<div class="study-rail" hidden><div class="study-lines" aria-hidden="true"></div>',
            slider.format("") + slider.format(" hidden") + "</div></div>",
            f'<div class="study-tool"><p>{about} {links}</p>',
            '<div data-part="0">',
            block("command copy", "Terminal", run),
            result(0) + '</div><div data-part="1">',
            block("file", f"drafts/{draft}", excerpt(recording["change_set"], setting)),
            block("command copy", "Terminal", derive),
            result(1) + "</div></div>",
            '<details class="study-details"><summary>All commands and fingerprints</summary>',
            block("command copy", "Terminal", escape("\n".join(recording["session"]))),
            block(
                "file copy",
                "Change set",
                escape(json.dumps(recording["change_set"], indent=2)),
            ),
            f"<p>Trajectory digests · {escape(recording['recorded_on'])}</p>{digests}</details></section>",
        ]
    )


def catalogue(assets: Path) -> str:
    tabs = ['<div data-awere-tabs="Examples">']
    for name in ("warehouse", "meeting", "chess"):
        data = json.loads((assets / f"{name}.json").read_text())
        drawing, show = storyboard(data)
        (assets / f"{name}.frames.json").write_text(
            json.dumps(show, separators=(",", ":"))
        )
        tabs.append(
            f'<div data-tab="{name.title()}">{panel(drawing, show, data)}</div>'
        )
    return "".join(tabs + ["</div>"])
