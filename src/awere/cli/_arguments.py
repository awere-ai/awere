"""Argument parsing and help for command tables."""

from __future__ import annotations

import argparse
import re
import sys
import textwrap
from collections.abc import Iterable, Sequence
from typing import Any, NoReturn

SUPPRESS = argparse.SUPPRESS


class _Formatter(argparse.HelpFormatter):
    """Keep AWERE's usage layout and one metavar per option spelling."""

    def _format_args(self, action: argparse.Action, default_metavar: str) -> str:
        metavar = self._metavar_formatter(action, default_metavar)(1)[0]
        match action.nargs:
            case None:
                return metavar
            case 0:
                return ""
            case "?":
                return f"[{metavar}]"
            case "*":
                return f"[{metavar} ...]"
            case "+":
                return f"{metavar} [{metavar} ...]"
            case argparse.PARSER:
                return f"{metavar} ..."
            case _:
                raise ValueError(f"unsupported argument arity: {action.nargs!r}")

    def _invocation(self, action: argparse.Action, names: Sequence[str]) -> str:
        if action.option_strings:
            operands = self._format_args(action, action.dest.upper())
            return ", ".join(f"{name} {operands}".rstrip() for name in names)
        return self._metavar_formatter(action, action.dest)(1)[0]

    def _format_action_invocation(self, action: argparse.Action) -> str:
        return self._invocation(action, action.option_strings)

    def add_argument(self, action: argparse.Action) -> None:
        if action.help is SUPPRESS:
            return
        lengths = [len(self._format_action_invocation(action)) + self._current_indent]
        for sub in self._iter_indented_subactions(action):
            lengths.append(
                len(self._format_action_invocation(sub)) + self._current_indent
            )
        self._action_max_length = max(self._action_max_length, *lengths)
        self._add_item(self._format_action, [action])

    def _format_actions_usage(
        self, actions: Iterable[argparse.Action], groups: Any
    ) -> str:
        actions = tuple(actions)
        visible = [a for a in actions if a.help is not SUPPRESS]
        members = {
            action: group
            for group in groups
            if all(a in actions for a in group._group_actions)
            for action in group._group_actions
        }
        parts = []
        seen = set()
        for action in visible:
            if group := members.get(action):
                if group in seen:
                    continue
                seen.add(group)
                choices = [
                    self._invocation(a, a.option_strings[:1])
                    for a in group._group_actions
                    if a in visible
                ]
                choice = " | ".join(choices)
                parts.append(
                    f"[{choice}]"
                    if not group.required
                    else f"({choice})"
                    if len(choices) > 1
                    else choice
                )
            elif action.option_strings:
                part = self._invocation(action, action.option_strings[:1])
                parts.append(part if action.required else f"[{part}]")
            else:
                parts.append(self._format_args(action, action.dest))
        return " ".join(parts)

    def _format_usage(
        self, usage: str | None, actions: Any, groups: Any, prefix: str | None
    ) -> str:
        prefix = "usage: " if prefix is None else prefix
        if usage is not None:
            return f"{prefix}{usage % {'prog': self._prog}}\n\n"
        optionals = self._format_actions_usage(
            [a for a in actions if a.option_strings], groups
        )
        positionals = self._format_actions_usage(
            [a for a in actions if not a.option_strings], groups
        )
        prog = prefix + self._prog
        line = " ".join(part for part in (prog, optionals, positionals) if part)
        width = self._width - self._current_indent
        if len(line) <= width:
            return line + "\n\n"

        def wrap(text: str, initial: str, indent: str) -> list[str]:
            parts = re.findall(r"\(.*?\)+(?=\s|$)|\[.*?\]+(?=\s|$)|\S+", text)
            lines = []
            line = initial
            for part in parts:
                space = " " if line.strip() else ""
                if len(line) + len(space) + len(part) > width and line.strip():
                    lines.append(line)
                    line, space = indent, ""
                line += space + part
            if line.strip():
                lines.append(line)
            return lines

        if len(prog) <= 0.75 * width:
            indent = " " * (len(prog) + 1)
            lines = (
                wrap(optionals, prog, indent) + wrap(positionals, indent, indent)
                if optionals
                else wrap(positionals, prog, indent)
            )
        else:
            indent = " " * len(prefix)
            lines = wrap(" ".join((optionals, positionals)), indent, indent)
            if len(lines) > 1:
                lines = wrap(optionals, indent, indent) + wrap(
                    positionals, indent, indent
                )
            lines.insert(0, prog)
        return "\n".join(lines) + "\n\n"


class _RawFormatter(_Formatter):
    def _fill_text(self, text: str, width: int, indent: str) -> str:
        return textwrap.indent(text, indent)


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args: Any, raw_help: bool = False, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        kwargs.setdefault("formatter_class", _RawFormatter if raw_help else _Formatter)
        if sys.version_info >= (3, 14):
            kwargs.setdefault("color", False)
        super().__init__(*args, **kwargs)
        self._positionals.title = "positional arguments"
        self._optionals.title = "options"
        self._option_string_actions["--help"].help = "show this help message and exit"

    def parse_args(
        self,
        args: Iterable[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> argparse.Namespace:
        parsed, extra = self.parse_known_args(args, namespace)
        if extra:
            self.error("unrecognized arguments: " + " ".join(extra))
        return parsed

    def parse_known_args(
        self,
        args: Iterable[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> tuple[argparse.Namespace, list[str]]:
        """Bind our command table's options and operands in argument order."""
        arguments = list(sys.argv[1:] if args is None else args)
        if namespace is None:
            namespace = argparse.Namespace()
        for action in self._actions:
            if action.dest is not SUPPRESS and action.default is not SUPPRESS:
                vars(namespace).setdefault(action.dest, action.default)
        for name, value in self._defaults.items():
            vars(namespace).setdefault(name, value)

        positionals = iter(a for a in self._actions if not a.option_strings)
        positional = next(positionals, None)
        groups = {
            action: group
            for group in self._mutually_exclusive_groups
            for action in group._group_actions
        }
        seen: set[argparse.Action] = set()
        group_members: dict[Any, argparse.Action] = {}
        extra: list[str] = []
        operands: list[Any] = []
        literal = False
        index = 0

        def take(
            action: argparse.Action, value: Any, option: str | None = None
        ) -> None:
            if group := groups.get(action):
                member = group_members.setdefault(group, action)
                if member is not action:
                    self._argument_error(
                        action, f"not allowed with argument {_name(member)}"
                    )
            seen.add(action)
            action(self, namespace, value, option)

        while index < len(arguments):
            word = arguments[index]
            index += 1
            if not literal and word == "--":
                literal = True
                continue
            if not literal and self._looks_like_option(word):
                bound, index, unknown = self._consume_option(word, arguments, index)
                for action, option, argument in bound:
                    value = [] if argument is None else self._convert(action, argument)
                    take(action, value, option)
                if unknown is not None:
                    extra.append(unknown)
            elif positional is None:
                extra.append(word)
            elif isinstance(positional, argparse._SubParsersAction):
                self._convert(positional, word)
                seen.add(positional)
                if positional.dest is not SUPPRESS:
                    setattr(namespace, positional.dest, word)
                child, remaining = positional.choices[word].parse_known_args(
                    arguments[index:]
                )
                vars(namespace).update(vars(child))
                extra.extend(remaining)
                break
            elif positional.nargs in ("*", "+"):
                operands.append(self._convert(positional, word))
            else:
                if positional.nargs not in (None, "?"):
                    raise ValueError(
                        f"unsupported positional arity: {positional.nargs!r}"
                    )
                take(positional, self._convert(positional, word))
                positional = next(positionals, None)

        if positional is not None and positional.nargs in ("*", "+") and operands:
            take(positional, operands)
        for action in self._actions:
            if (
                action.nargs == "*"
                and not action.option_strings
                and action.default is None
                and vars(namespace).get(action.dest) is None
            ):
                setattr(namespace, action.dest, [])
        missing = [
            _name(action)
            for action in self._actions
            if action.required and action.nargs != "*" and action not in seen
        ]
        if missing:
            self.error("the following arguments are required: " + ", ".join(missing))
        for group in self._mutually_exclusive_groups:
            if group.required and group not in group_members:
                names = " ".join(
                    _name(a) for a in group._group_actions if a.help is not SUPPRESS
                )
                self.error(f"one of the arguments {names} is required")
        return namespace, extra

    def _looks_like_option(self, word: str) -> bool:
        if (
            word in self._option_string_actions
            or word.partition("=")[0] in self._option_string_actions
        ):
            return True
        return (
            word.startswith("-")
            and len(word) > 1
            and " " not in word
            and re.fullmatch(r"-\d+|-\d*\.\d+", word) is None
        )

    def _consume_option(
        self, word: str, arguments: list[str], index: int
    ) -> tuple[list[tuple[argparse.Action, str, str | None]], int, str | None]:
        bound: list[tuple[argparse.Action, str, str | None]] = []
        options = self._option_string_actions
        option, equals, attached = word.partition("=")
        if option in options:
            argument = attached if equals else None
        elif not word.startswith("--") and word[:2] in options:
            option, argument = word[:2], word[2:]
        else:
            return bound, index, word
        while True:
            action = options[option]
            if action.nargs is None:
                if argument is None:
                    if (
                        index == len(arguments)
                        or arguments[index] == "--"
                        or self._looks_like_option(arguments[index])
                    ):
                        self._argument_error(action, "expected one argument")
                    argument = arguments[index]
                    index += 1
                bound.append((action, option, argument))
                return bound, index, None
            if action.nargs != 0:
                raise ValueError(f"unsupported option arity: {action.nargs!r}")
            if argument is None:
                bound.append((action, option, None))
                return bound, index, None
            if equals or len(option) != 2 or argument.startswith("="):
                self._argument_error(
                    action, f"ignored explicit argument {argument.removeprefix('=')!r}"
                )
            bound.append((action, option, None))
            option, tail = "-" + argument[0], argument[1:]
            if option not in options:
                return bound, index, option + tail
            argument = tail.removeprefix("=") if tail else None
            equals = "=" if tail.startswith("=") else ""

    def _argument_error(self, action: argparse.Action, message: str) -> NoReturn:
        self.error(f"argument {_name(action)}: {message}")

    def _convert(self, action: argparse.Action, text: str) -> Any:
        convert = action.type
        value: Any = text
        if convert is not None:
            if isinstance(convert, str):
                raise TypeError(f"unsupported argument type: {convert!r}")
            try:
                value = convert(text)
            except argparse.ArgumentTypeError as error:
                self._argument_error(action, str(error))
            except (ValueError, TypeError):
                self._argument_error(
                    action,
                    f"invalid {getattr(convert, '__name__', convert)!s} value: {text!r}",
                )
        if action.choices is not None and value not in action.choices:
            choices = ", ".join(map(str, action.choices))
            self._argument_error(
                action, f"invalid choice: {str(value)!r} (choose from {choices})"
            )
        return value


def _name(action: argparse.Action) -> str:
    if action.option_strings:
        return "/".join(action.option_strings)
    if isinstance(action.metavar, tuple):
        return ", ".join(action.metavar)
    if action.metavar is not None:
        return action.metavar
    if action.dest is not SUPPRESS:
        return action.dest
    return "{" + ",".join(map(str, action.choices or ())) + "}"
