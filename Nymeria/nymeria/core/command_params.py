"""Declared argument schemas for slash commands (backlog #129).

One grammar for every schema'd command: :class:`CommandParam` declares an
argument, :func:`bind_args` parses and validates a command's raw args against
the declared params, and :func:`generated_usage` renders the canonical usage
string so usage copy can never drift from what the dispatcher enforces.

``command_service`` imports this module; nothing here imports from
``command_service`` (one-way dependency, same rule as the executor mixins).

Grammar notes, deliberate and load-bearing:

- Options accept BOTH ``--name value`` and ``--name=value``. Before this
  module the two spellings were supported by different ad-hoc parsers with
  different behavior per command.
- A ``scope`` param is the trailing ``global|thread`` token: it is popped
  from the END of the token list before positionals are assigned, mirroring
  the strongest hand-rolled precedent (``/think``). A command cannot declare
  both ``scope`` and ``rest`` (the pop would steal the last rest word).
- The words come from ``command_split.read_line`` (a command line is not a
  shell line; its docstring has the reading rules). A word that BEGINS
  quoted (``"--json"``) is a value, never an option.
- A ``rest`` param is free text, taken AS TYPED: the source text from its
  first word to its last (runs of white space, line breaks, quote
  characters and backslashes kept). One exception: a tail that is exactly
  one quoted word is that word's content, which is how a form submit (and
  a user) sends leading or trailing spaces.
- Once the first ``rest`` token is consumed, later ``--tokens`` belong to
  that value verbatim, so option-looking words inside a title never error.
  Options therefore must precede free text. A repeatable POSITIONAL is not
  a raw tail: it collects the bare tokens wherever they fall and options
  keep parsing around them, which is the ``/hook create <name ...> --event
  E`` grammar (its hand parser pulled options out of the list from any
  position and joined what was left).
- Binding is STRICT: unknown options and unexpected extra positionals are
  errors. Commands where trailing words must never block execution
  (``/stop``, ``/clear``, ``/restart``) simply stay unadopted.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from .command_split import Word, read_line

ParamKind = Literal["positional", "option", "flag", "rest", "scope"]
ParamType = Literal["str", "int", "bool"]

SCOPE_CHOICES: tuple[str, ...] = ("global", "thread")

_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True)
class CommandParam:
    """One declared argument of a slash command.

    ``choices`` is the statically enforced value set; ``choices_ref`` names a
    DYNAMIC value set ("models", "tools", ...) as advisory metadata for
    consumers (Discord autocomplete, form generation). The dispatcher never
    enforces ``choices_ref``; dynamic validation stays in the handler where
    the live data lives.

    ``no_echo`` keeps a rejected value out of the error copy: a mistyped
    invocation of a command that handles credentials may paste a secret where
    an argument was expected (the ``_parse_provider_values`` precedent).
    """

    name: str
    kind: ParamKind = "positional"
    type: ParamType = "str"
    required: bool = False
    choices: tuple[str, ...] = ()
    choices_ref: str | None = None
    default: str | int | bool | None = None
    repeatable: bool = False
    aliases: tuple[str, ...] = ()
    description: str = ""
    no_echo: bool = False
    # Display override for usage strings and error copy. Names are constrained
    # snake_case identifiers; ``label`` frees the ADVERTISED form ("id-or-title",
    # "on|off|toggle") without widening what the binder enforces. This is the
    # companion of the no-choices rule: when a handler accepts more synonyms
    # than the advertised set, declare no ``choices`` and put the advertised
    # set in ``label``.
    label: str | None = None
    # ``rest`` only. The tail is handed over byte for byte from the raw input:
    # no quote handling, no option scanning. For a value that IS the payload
    # (a credential): tokenizing would strip the quotes out of a password or a
    # JSON key file, refuse a lone double quote, and read a value starting
    # with ``--`` as an unknown option and echo it back.
    verbatim: bool = False
    # ``rest`` only. The value keeps its line breaks and runs of spaces as
    # typed (a note, a prompt). Without it a rest value is one line: each run
    # of white space is one space, which is what a title, a name or a search
    # wants. A tail that is one quoted word keeps its content either way.
    multiline: bool = False

    @property
    def option_spelling(self) -> str:
        """Canonical ``--name`` spelling for option/flag kinds."""
        return "--" + self.name.replace("_", "-")

    @property
    def display(self) -> str:
        """How errors and help refer to this param."""
        if self.kind in ("option", "flag"):
            return self.option_spelling
        return self.label or self.name


@dataclass(frozen=True)
class BoundArgs:
    """Validated, coerced values handed to an adopted handler.

    ``values`` maps param name to its coerced value: absent optional params
    are simply absent (``get`` returns the fallback), absent flags are
    ``False``, absent repeatable params are ``[]``, and declared defaults are
    applied. ``tokens`` and ``rest`` keep the original input readable for the
    rare handler that needs it; new parsing on top of them is a review smell.
    """

    values: dict[str, Any] = field(default_factory=dict)
    tokens: tuple[str, ...] = ()
    rest: str = ""

    def get(self, name: str, default: Any = None) -> Any:
        return self.values.get(name, default)


@dataclass(frozen=True)
class BindError:
    """A validation failure, rendered by the dispatcher in the usage idiom.

    ``unexpected`` carries the first extra positional token verbatim when the
    failure is a strict-extras rejection, so the dispatcher can layer
    subcommand guidance (did-you-mean, valid list) on top for family roots.
    ``missing`` marks a missing-required failure structurally, so the
    dispatcher's generated-picker rescue (backlog #110) never has to match
    on error copy. Extras and invalid values keep it False: only an absent
    argument is rescuable, a wrong one stays an error. ``stray`` marks input
    the declaration has no place for at all (an extra positional, an unknown
    option): the dispatcher never quotes that back in a command family that
    takes secrets, since what did not fit may be one.
    """

    problem: str
    param: str | None = None
    unexpected: str | None = None
    missing: bool = False
    stray: bool = False


def validate_params(command_id: str, params: tuple[CommandParam, ...]) -> None:
    """Registry-construction checks for one command's param declaration.

    Raises ``ValueError`` naming the command and the rule, mirroring
    ``validate_registry()``'s style. Every rule here exists because the
    binder or the usage renderer relies on it.
    """
    seen_names: set[str] = set()
    seen_spellings: set[str] = set()
    saw_optional_positional = False
    saw_free_tail = False  # rest or repeatable positional
    kinds = [p.kind for p in params]
    if kinds.count("rest") > 1:
        raise ValueError(f"Command {command_id} declares more than one rest param")
    if kinds.count("scope") > 1:
        raise ValueError(f"Command {command_id} declares more than one scope param")
    if "rest" in kinds and "scope" in kinds:
        raise ValueError(
            f"Command {command_id} declares both scope and rest params; the "
            "trailing scope pop would steal the last rest word"
        )
    for param in params:
        if not param.verbatim:
            continue
        others = [p for p in params if p is not param]
        if param.kind != "rest" or params[-1] is not param:
            raise ValueError(
                f"Command {command_id} param {param.name!r}: verbatim applies "
                "to a trailing rest param only"
            )
        if any(p.kind != "positional" or p.repeatable or not p.required for p in others):
            raise ValueError(
                f"Command {command_id} param {param.name!r}: a verbatim tail is "
                "located by counting words, so every other param must be a "
                "required single positional"
            )
    for index, param in enumerate(params):
        if not _NAME_RE.match(param.name):
            raise ValueError(
                f"Command {command_id} param {param.name!r} is not a valid "
                "snake_case identifier"
            )
        if param.name in seen_names:
            raise ValueError(f"Command {command_id} duplicates param {param.name}")
        seen_names.add(param.name)

        if param.kind in ("option", "flag"):
            spellings = (param.option_spelling, *param.aliases)
            for spelling in spellings:
                if not spelling.startswith("-"):
                    raise ValueError(
                        f"Command {command_id} param {param.name} alias "
                        f"{spelling!r} must start with '-'"
                    )
                if spelling in seen_spellings:
                    raise ValueError(
                        f"Command {command_id} reuses option spelling {spelling}"
                    )
                seen_spellings.add(spelling)
        elif param.aliases:
            raise ValueError(
                f"Command {command_id} param {param.name}: only options and "
                "flags may declare aliases"
            )

        if param.kind == "flag":
            if param.type != "bool":
                raise ValueError(
                    f"Command {command_id} flag {param.name} must be type bool"
                )
            if param.choices or param.repeatable or param.required:
                raise ValueError(
                    f"Command {command_id} flag {param.name} cannot be "
                    "required, repeatable, or carry choices"
                )
            if param.default not in (None, False):
                raise ValueError(
                    f"Command {command_id} flag {param.name} default must be "
                    "absent or False"
                )
        else:
            if param.type == "bool":
                raise ValueError(
                    f"Command {command_id} param {param.name}: type bool is "
                    "for flags; use choices for on/off positionals"
                )

        if param.choices:
            if param.type != "str":
                raise ValueError(
                    f"Command {command_id} param {param.name}: choices "
                    "require type str"
                )
            if param.default is not None and str(param.default) not in param.choices:
                raise ValueError(
                    f"Command {command_id} param {param.name} default "
                    f"{param.default!r} is not among its choices"
                )

        if param.default is not None and (param.repeatable or param.required):
            # The binder never applies a default to either shape (repeatable
            # absent = [], required absent = error), so a declared default
            # there is a lie waiting to be believed.
            raise ValueError(
                f"Command {command_id} param {param.name}: a default on a "
                "repeatable or required param is never applied"
            )

        if param.kind == "scope":
            if param.choices and param.choices != SCOPE_CHOICES:
                raise ValueError(
                    f"Command {command_id} scope param {param.name} may not "
                    "override the global|thread choice set"
                )
            if param.required or param.repeatable:
                raise ValueError(
                    f"Command {command_id} scope param {param.name} cannot be "
                    "required or repeatable"
                )

        if param.repeatable and param.kind not in ("option", "positional"):
            raise ValueError(
                f"Command {command_id} param {param.name}: only options and "
                "positionals may be repeatable"
            )

        if param.kind == "positional":
            if saw_free_tail:
                raise ValueError(
                    f"Command {command_id} param {param.name}: no positional "
                    "may follow a rest or repeatable positional param"
                )
            if param.required and saw_optional_positional:
                raise ValueError(
                    f"Command {command_id} param {param.name}: required "
                    "positional after an optional one"
                )
            if not param.required:
                saw_optional_positional = True
            if param.repeatable:
                saw_free_tail = True
        if param.kind == "rest":
            if index != len(params) - 1 and any(
                p.kind in ("positional", "rest") for p in params[index + 1 :]
            ):
                raise ValueError(
                    f"Command {command_id} rest param {param.name} must be "
                    "the last value-bearing param"
                )
            saw_free_tail = True


def generated_usage(path: tuple[str, ...], params: tuple[CommandParam, ...]) -> str:
    """Render the canonical usage string in the existing catalog idiom.

    Always starts with ``/`` + the joined path: the CLI inline hint
    prefix-matches typed text against this string and silently disappears on
    drift, so the leading form is an invariant, not a style choice. Path
    tokens render with hyphens: registry paths normalize ``-`` to ``_``
    (``/provider reasoning-passback`` is stored as ``reasoning_passback``),
    but users type and docs advertise the hyphenated form, which is also what
    the CLI hint's prefix match sees. Since #131 wave B every displayed name
    agrees with this (``CommandDefinition.name`` and
    ``command_service._display_path`` fold the same way), so the hint's prefix
    match can no longer miss.
    """
    parts = ["/" + " ".join(token.replace("_", "-") for token in path)]
    for param in params:
        if param.kind == "flag":
            parts.append(f"[{param.option_spelling}]")
            continue
        if param.kind == "scope":
            parts.append("[" + "|".join(SCOPE_CHOICES) + "]")
            continue
        if param.kind == "option":
            value_label = "N" if param.type == "int" else param.name.upper().replace("-", "_")
            if param.choices:
                value_label = "|".join(param.choices)
            if param.label:
                value_label = param.label
            body = f"{param.option_spelling} {value_label}"
            if param.repeatable:
                body += " ..."
            parts.append(body if param.required else f"[{body}]")
            continue
        # positional / rest
        token = param.label or ("|".join(param.choices) if param.choices else param.name)
        if param.repeatable:
            token += " ..."
        parts.append(f"<{token}>" if param.required else f"[{token}]")
    return " ".join(parts)


def params_to_payload(
    params: tuple[CommandParam, ...] | None,
) -> list[dict[str, Any]] | None:
    """Serialize a params declaration for CommandInfo / GET /commands.

    ``None`` (unadopted) stays ``None`` on the wire so consumers can tell
    "no schema" from "schema'd, zero arguments" (``[]``).
    """
    if params is None:
        return None
    payloads: list[dict[str, Any]] = []
    for p in params:
        # dataclasses.asdict, not a hand-written field list: a new field on
        # CommandParam reaches the wire automatically, and the parity test in
        # tests/test_command_params.py holds the pydantic model to the same
        # field set so nothing silently drops at the schema layer.
        payload = dataclasses.asdict(p)
        payload["choices"] = list(p.choices)
        payload["aliases"] = list(p.aliases)
        payloads.append(payload)
    return payloads


def _echo(param: CommandParam | None, token: str) -> str:
    """Quote a rejected value for error copy, unless the param is no_echo."""
    if param is not None and param.no_echo:
        return "the provided value"
    return f"`{token}`"


def _coerce(param: CommandParam, token: str) -> tuple[Any, BindError | None]:
    if param.choices:
        folded = token.casefold()
        for choice in param.choices:
            if choice.casefold() == folded:
                return choice, None
        return None, BindError(
            f"{_echo(param, token)} is not a valid {param.display}. "
            f"Valid: {', '.join(param.choices)}.",
            param=param.name,
        )
    if param.type == "int":
        try:
            return int(token), None
        except ValueError:
            return None, BindError(
                f"{param.display} must be an integer, got {_echo(param, token)}.",
                param=param.name,
            )
    # A plain str: a ``Word``'s offsets mean nothing past the binder.
    return str(token), None


_WHITE_SPACE_RUN = re.compile(r"[ \t\r\n]+")


def _free_text(param: CommandParam, words: Sequence[Word], rest: str) -> str:
    """A rest param's value: the content of a tail that is exactly one
    quoted word, else its source text as typed (quote characters and
    backslashes included), on one line unless the param is ``multiline``."""
    if len(words) == 1 and words[0].quoted:
        return str(words[0])
    text = rest[words[0].start : words[-1].end]
    if param.multiline:
        return text
    return _WHITE_SPACE_RUN.sub(" ", text)


def _bind_verbatim(
    params: tuple[CommandParam, ...],
    tail_param: CommandParam,
    rest: str,
) -> tuple[BoundArgs | None, BindError | None]:
    """Bind leading single-word positionals, then hand the remainder of the
    raw input to ``tail_param`` untouched (see ``CommandParam.verbatim``)."""
    leading = [p for p in params if p is not tail_param]
    pieces = rest.strip().split(None, len(leading))
    values: dict[str, Any] = {}
    for index, param in enumerate(leading):
        if index >= len(pieces):
            return None, BindError(
                f"Missing required argument: {param.display}.",
                param=param.name,
                missing=True,
            )
        coerced, error = _coerce(param, pieces[index])
        if error is not None:
            return None, error
        values[param.name] = coerced
    tail = pieces[len(leading)] if len(pieces) > len(leading) else ""
    if tail:
        values[tail_param.name] = tail
    elif tail_param.required:
        return None, BindError(
            f"Missing required argument: {tail_param.display}.",
            param=tail_param.name,
            missing=True,
        )
    return BoundArgs(values=values, tokens=tuple(pieces), rest=rest), None


def bind_args(
    params: tuple[CommandParam, ...],
    rest: str,
) -> tuple[BoundArgs | None, BindError | None]:
    """Read ``rest`` (the text after the command words) and validate it
    against a params declaration.

    Returns ``(bound, None)`` on success or ``(None, error)`` on failure;
    exactly one side is set.
    """
    verbatim_tail = next((p for p in params if p.verbatim), None)
    if verbatim_tail is not None:
        return _bind_verbatim(params, verbatim_tail, rest)

    line = read_line(rest)
    bound, error, (free_text_start, option_values) = _bind_words(
        params, line.words, rest
    )
    # A quote that never closed was read as an ordinary character. That is
    # the right reading inside a rest param's free text (taken as typed,
    # nothing left to assign) and for an apostrophe opening a word where the
    # declaration has a free tail ("'tis the season", a search for
    # "'90s"). Anywhere else it is an attempt at grouping that went wrong,
    # and reading it would validate a split the user never meant, so fail
    # honestly. An option's value is always such a place. Measured on /hook
    # create: `--cond "command contains rm` bound cond='"command' and
    # quietly renamed the hook. The words that did not fit may hold a
    # secret, hence ``stray``.
    has_free_tail = any(
        p.kind == "rest" or (p.kind == "positional" and p.repeatable)
        for p in params
    )
    for offset in line.unclosed:
        in_free_text = free_text_start is not None and offset >= free_text_start
        in_option_value = any(start <= offset < end for start, end in option_values)
        apostrophe_in_prose = (
            has_free_tail and rest[offset] == "'" and not in_option_value
        )
        if not in_free_text and not apostrophe_in_prose:
            return None, BindError("Unbalanced quote in arguments.", stray=True)
    return bound, error


# What ``_bind_words`` reached besides the values: where a rest param's free
# text starts in ``rest`` (None when no word reached one), and the spans of
# the words taken as an option's value.
_Reach = tuple[int | None, tuple[tuple[int, int], ...]]
_NO_REACH: _Reach = (None, ())


def _bind_words(
    params: tuple[CommandParam, ...],
    words: Sequence[Word],
    rest: str,
) -> tuple[BoundArgs | None, BindError | None, _Reach]:
    """The value grammar over the words of ``rest``, and what it reached
    (``_Reach``)."""
    by_spelling: dict[str, CommandParam] = {}
    for param in params:
        if param.kind in ("option", "flag"):
            by_spelling[param.option_spelling] = param
            for alias in param.aliases:
                by_spelling[alias] = param

    positionals = [p for p in params if p.kind == "positional"]
    rest_param = next((p for p in params if p.kind == "rest"), None)
    scope_param = next((p for p in params if p.kind == "scope"), None)

    tokens = list(words)
    values: dict[str, Any] = {}
    option_values: list[tuple[int, int]] = []

    # Trailing scope token pops FIRST (the /think precedent), so an optional
    # leading positional can never swallow a scope word. Guarded: when the
    # token before it is a value-taking option, the last token is that
    # option's value, not a scope word.
    if scope_param is not None and tokens:
        folded = tokens[-1].casefold()
        prev_is_option_awaiting_value = False
        if len(tokens) >= 2 and not tokens[-2].quoted:
            prev = by_spelling.get(tokens[-2])
            prev_is_option_awaiting_value = (
                prev is not None and prev.kind == "option"
            )
        if folded in SCOPE_CHOICES and not prev_is_option_awaiting_value:
            values[scope_param.name] = folded
            tokens.pop()

    positional_index = 0
    tail_tokens: list[Word] = []
    tail_param = rest_param or next(
        (p for p in positionals if p.repeatable), None
    )
    in_tail = False

    def awaits_value(at: int) -> bool:
        # A quoted "--word" is a value, so it can follow an option.
        return at >= len(tokens) or (
            tokens[at].startswith("--") and not tokens[at].quoted
        )

    index = 0
    while index < len(tokens):
        token = tokens[index]
        if in_tail:
            tail_tokens.append(token)
            index += 1
            continue
        if token.startswith("--") and len(token) > 2 and not token.quoted:
            head, eq, inline_value = token.partition("=")
            param = by_spelling.get(head)
            if param is None:
                return None, BindError(f"Unknown option `{head}`.", stray=True), _NO_REACH
            if param.kind == "flag":
                if eq:
                    return None, BindError(
                        f"{param.display} does not take a value.",
                        param=param.name,
                    ), _NO_REACH
                values[param.name] = True
                index += 1
                continue
            if eq:
                raw_value = inline_value
                option_values.append((token.start, token.end))
                index += 1
            else:
                if awaits_value(index + 1):
                    return None, BindError(
                        f"{param.display} requires a value.", param=param.name
                    ), _NO_REACH
                raw_value = tokens[index + 1]
                option_values.append((raw_value.start, raw_value.end))
                index += 2
            coerced, error = _coerce(param, raw_value)
            if error is not None:
                return None, error, _NO_REACH
            if param.repeatable:
                values.setdefault(param.name, []).append(coerced)
            else:
                values[param.name] = coerced
            continue
        short_param = by_spelling.get(token)
        if short_param is not None and token.startswith("-") and not token.quoted:
            if short_param.kind == "flag":
                values[short_param.name] = True
                index += 1
                continue
            if awaits_value(index + 1):
                return None, BindError(
                    f"{short_param.display} requires a value.",
                    param=short_param.name,
                ), _NO_REACH
            option_values.append((tokens[index + 1].start, tokens[index + 1].end))
            coerced, error = _coerce(short_param, tokens[index + 1])
            if error is not None:
                return None, error, _NO_REACH
            if short_param.repeatable:
                values.setdefault(short_param.name, []).append(coerced)
            else:
                values[short_param.name] = coerced
            index += 2
            continue
        # Bare value token: next non-repeatable positional wins; a repeatable
        # positional is the tail and collects below.
        if positional_index < len(positionals) and not positionals[positional_index].repeatable:
            param = positionals[positional_index]
            coerced, error = _coerce(param, token)
            if error is not None:
                return None, error, _NO_REACH
            values[param.name] = coerced
            positional_index += 1
            index += 1
            continue
        if tail_param is not None:
            tail_tokens.append(token)
            # A rest param takes the raw tail VERBATIM, so an option-looking
            # word inside a title never errors. A repeatable POSITIONAL does
            # not latch: its grammar interleaves bare values with options
            # (``/hook create <name ...> --event E``, ``/hook edit <id>
            # key=value ... --cond "f op v"``), so scanning continues.
            in_tail = tail_param.kind == "rest"
            index += 1
            continue
        return None, BindError(
            f"Unexpected argument {_echo(None, token)}.",
            unexpected=str(token),
            stray=True,
        ), _NO_REACH

    free_text_start: int | None = None
    if tail_param is not None and tail_tokens:
        if tail_param.kind == "rest":
            values[tail_param.name] = _free_text(tail_param, tail_tokens, rest)
            free_text_start = tail_tokens[0].start
        else:
            collected = []
            for token in tail_tokens:
                coerced, error = _coerce(tail_param, token)
                if error is not None:
                    return None, error, _NO_REACH
                collected.append(coerced)
            values[tail_param.name] = collected

    # Defaults, absence shapes, and required checks.
    for param in params:
        if param.name in values:
            continue
        if param.required:
            return None, BindError(
                f"Missing required argument: {param.display}.",
                param=param.name,
                missing=True,
            ), (free_text_start, tuple(option_values))
        if param.kind == "flag":
            values[param.name] = False
        elif param.repeatable:
            values[param.name] = []
        elif param.default is not None:
            values[param.name] = param.default

    return BoundArgs(values=values, tokens=tuple(words), rest=rest), None, (
        free_text_start,
        tuple(option_values),
    )
