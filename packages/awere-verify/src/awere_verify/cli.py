"""The command line: `awere-verify FILE`, or `--vectors DIR` for the verifier itself."""

import json
import os
import re
import sys
import tempfile
import zipfile
from argparse import ArgumentParser
from pathlib import Path

from . import __version__, experiment, report
from .container import Unreadable
from .terminal import visible_controls
from .wire import MAX_BYTES, EngineeringRefusal, max_decoded_bytes

USAGE = """%(prog)s FILE [--source FILE] [--expect-root DIGEST] [--states DIR]
                    [--key ENV] [--source-key ENV] [--max-size BYTES] [--tmp DIR] [--json]
       %(prog)s --vectors DIR"""
ABOUT = "Check the export of a run or an experiment against the AWERE specification."
EXAMPLE = "Example: awere-verify ben-forgets.awere-run --source meeting-setup.awere-run"
OPTIONS = """\
--expect-root DIGEST the content root that a run export must have
--states DIR write the state at each checkpoint of a run export to DIR, as \
sha256-HEX.json named by the checkpoint's content digest
--key ENV the environment variable with the key of sealed runs
--source-key ENV for an experiment export: the variable with the key of sealed sources
--tmp DIR spool beside the experiment export by default, or in DIR"""
VECTORS = "check the verifier itself against the vectors of the spec directory DIR"
SOURCE = "the export of a run that this run started from (repeat for each)"
FITS = dict.fromkeys(("source", "expect_root", "states"), "run") | dict.fromkeys(
    ("source_key", "tmp"), "experiment"
)
VERSION, SHOWS_VERSION = f"%(prog)s {__version__}", "print the version and exit"
SIZE_HELP = f"limit decoded and materialized bytes (default: {MAX_BYTES})"


def arguments(argv):
    """Parse the command line and find out what kind of file it names."""
    parser = ArgumentParser("awere-verify", USAGE, ABOUT, EXAMPLE, allow_abbrev=False)
    setattr(parser, "color", False)  # Keep argparse output plain on Python 3.14+.
    add = parser.add_argument
    add("--version", action="version", version=VERSION, help=SHOWS_VERSION)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("export", metavar="FILE", nargs="?", help="the export to check")
    what.add_argument("--vectors", metavar="DIR", help=VECTORS)
    add("--source", metavar="FILE", action="append", default=[], help=SOURCE)
    for line in OPTIONS.splitlines():
        option, metavar, text = line.split(" ", 2)
        add(option, metavar=metavar, help=text)
    add("--max-size", type=int, metavar="BYTES", help=SIZE_HELP)
    add("--json", action="store_true", help="print the report as JSON")
    args = parser.parse_args(argv)
    args.kind = kind(args.export) if args.export is not None else None
    if args.max_size is not None and args.max_size < 1:
        parser.error("--max-size BYTES requires a positive integer")
    for name in (*FITS, "key", "json", "max_size"):
        if getattr(args, name) in (None, False, []):
            continue
        flag = "--" + name.replace("_", "-")
        if args.vectors is not None:
            parser.error(f"{flag} cannot be used with --vectors")
        if (needed := FITS.get(name)) and args.kind not in (None, needed):
            parser.error(f"{flag} is for {needed} exports; FILE: {args.kind}")
    return args


def kind(path):
    """What the file says it is, or None when it cannot be opened."""
    try:
        with zipfile.ZipFile(path) as archive:
            return "experiment" if experiment.ROOT in archive.namelist() else "run"
    except Exception:
        return None


def main(argv=None):
    """Check the named file and return the exit status."""
    try:
        args = arguments(sys.argv[1:] if argv is None else argv)
    except SystemExit as error:
        return 2 if error.code else 0
    if args.vectors is not None:
        from . import vectors

        shown = {True: "pass", False: "FAIL", None: "skip"}
        results = []
        for name, case, ok in vectors.run(args.vectors):
            results.append(ok)
            print(visible_controls(f"{shown[ok]}  {name}  {case}"))
        failed, skipped = results.count(False), results.count(None)
        skips = f", {skipped} skipped (sealed extra missing)" if skipped else ""
        print(f"{failed} failed{skips}" if failed or skips else "every vector passes")
        return 1 if failed or (skipped and True not in results) else 0
    states = {} if args.states else None
    module = experiment if args.kind == "experiment" else report
    stopped = args.export
    limit = max_decoded_bytes.set(MAX_BYTES if args.max_size is None else args.max_size)
    try:
        key = read_key(args.key, "--key")
        if module is experiment:
            source_key = read_key(args.source_key, "--source-key")
            doc = experiment.verify(
                args.export, key=key, source_key=source_key, directory=args.tmp
            )
        else:
            doc = report.verify(
                args.export,
                expect_root=args.expect_root,
                sources=args.source,
                key=key,
                states=states,
            )
        if args.json:
            print(json.dumps(doc, indent=2, ensure_ascii=False))
        else:
            print(module.text(doc))
        if states is not None:
            stopped = f"cannot write checkpoint states to {args.states}"
            write_states(args.states, states)
    # Input that no rule anticipated is unreadable too, never a traceback.
    except Exception as error:
        known = isinstance(error, (Unreadable, EngineeringRefusal, OSError))
        why = error if known else f"cannot be read: {error!r:.300}"
        print(visible_controls(f"awere-verify: {stopped}: {why}"), file=sys.stderr)
        return 2
    finally:
        max_decoded_bytes.reset(limit)
    return report.exit_status(doc)


def read_key(name, option):
    """Read a 256-bit hexadecimal master key from an environment variable."""
    if name is None:
        return None
    if not re.fullmatch(r"(?![0-9a-fA-F]{64}$)[A-Za-z_][A-Za-z0-9_]*", name):
        raise Unreadable(f"{option} requires the name of an environment variable")
    try:
        key = bytes.fromhex(os.environ[name])
        if len(key) == 32:
            return key
    except (KeyError, ValueError):
        pass
    raise Unreadable(
        f"{option}: the environment variable is not set to a 256-bit key in hexadecimal"
    )


def write_states(directory, states):
    """Write one file per published checkpoint, `sha256-HEX.json` after its
    content digest, holding the folded awere.framework-state in awere-json-1."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as work:
        temporary = Path(work) / "state.json"
        for content_digest, data in sorted(states.items()):
            temporary.touch(mode=0o600)
            temporary.write_bytes(data)
            temporary.replace(directory / f"{content_digest.replace(':', '-')}.json")
