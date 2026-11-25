"""Hardline guard against catastrophic shell commands.

This is a small, always-on blocklist that refuses a handful of commands that
would destroy the host or take down Nymeria itself: wiping the disk, formatting
filesystems, fork bombs, shutting the machine down, or killing the Nymeria
process/containers. It applies to every ``bash_execute`` call
(``check_command_guard``) and every ``powershell_execute`` call
(``check_powershell_guard``), admin or not, and has no runtime off switch.

IMPORTANT: this is an accident-and-naive-injection guard, NOT a security
boundary. A determined caller can trivially bypass a textual blocklist
(``r''m -rf /``, ``$(printf rm) -rf /``, ``base64 -d <<<... | sh``, etc.). The
real isolation boundary is the OS/container the backend runs in. The value here
is catching a hallucinated or prompt-injected ``rm -rf /`` before it runs, at
near-zero false-positive cost, not sandboxing an adversary.

Matching model:

- Heredoc bodies are removed first, so writing a script whose CONTENT mentions
  ``reboot`` or ``dd of=/dev/sda`` is not blocked (nothing in a heredoc body is
  executed by the outer command).
- The command is split into shell "segments" on ``; && || | &`` and newlines,
  quote-aware, so operators inside quoted strings do not start a new segment
  (``git commit -m "fix; reboot loop"`` is one segment and safe).
- Common wrapper prefixes (``sudo``, ``nohup``, ``env``, ``exec``, ...) are
  stripped from each segment, including their option values (``sudo -u root
  reboot`` is seen as ``reboot``). A quoted wrapper option value containing
  spaces defeats the (whitespace-tokenized) stripper; accepted, this is an
  accident guard.
- Destructive-verb patterns are anchored at the start of a segment and must be
  the WHOLE leading word, so ``echo "run rm -rf / to wipe"``, ``git commit -m
  "reboot the box"``, and ``reboot-guard --status`` are safe while ``rm -rf /``
  and ``foo && reboot`` are blocked.
- ``bash -c "<payload>"`` (and sh/zsh/dash/ksh) recursively re-checks the
  payload, since that is a common idiom for the model itself to emit; on
  Windows, ``cmd /c <payload>`` gets the same treatment. A ``pwsh`` /
  ``powershell`` command line is read by the PowerShell checker below, which
  follows its ``-Command`` / ``-EncodedCommand`` payload.
- A few patterns that are dangerous regardless of position (fork bombs, ``dd``
  or a redirect onto a raw block device) match anywhere OUTSIDE quoted text.
- A minimal Windows set mirrors the POSIX one for the ``cmd.exe`` builtins the
  tool runs through on that platform: ``format`` of a drive, and recursive
  ``del``/``rd``/``rmdir`` (``/s``) aimed at a drive root or at
  ``%USERPROFILE%`` (the ``rm -rf ~`` twin). ``shutdown /s`` is
  already caught by the POSIX ``shutdown`` verb pattern, and ``taskkill`` of
  Nymeria by the ``pkill`` one.

PowerShell is a different language, so ``check_powershell_guard`` reads a
script with its own rules and the same philosophy:

- Statements split on ``;``, newlines, ``|``, ``&&``, ``||`` and at every
  ``( ) { }``, so a verb inside a script block, an ``if`` body or ``$( )`` is
  still the first word of a statement. Backtick is the escape character
  (backtick-newline continues the line), comments are dropped, and quoted
  strings and here-string bodies are data.
- The first word of a statement is its command, after a call operator
  (``&``, ``.``) or a ``$var =`` assignment, compared case-insensitively
  with any path or module prefix and ``.exe`` removed. A statement that
  starts with a string is an expression, not a command. Declarations are not
  parsed: an enum member or untyped class method named exactly like a
  one-word blocked command (``Shutdown``) reads as that command; accepted.
- Blocked: ``Remove-Item`` (or an alias) with ``-Recurse`` (or an
  abbreviation of it) aimed at a drive root, the user profile or the Windows
  directory; ``Format-Volume``, ``Clear-Disk``, ``Initialize-Disk``,
  ``Remove-Partition``; ``Stop-Computer`` / ``Restart-Computer``;
  ``Stop-Process`` naming Nymeria; and every per-segment check above, because
  PowerShell runs ``shutdown`` or ``format`` like any other shell does.
- A script handed to another interpreter on its command line (``cmd /c``,
  ``bash -c``, a nested ``pwsh -Command`` / ``-EncodedCommand``) or to
  ``Invoke-Expression`` is re-checked recursively.
- Not followed, like their sh twins: a path built from variables, splatting
  or a pipeline (``Get-ChildItem C:\\ | Remove-Item``), .NET calls, and a
  script PowerShell reads from stdin or a file.
"""

from __future__ import annotations

import base64
import re
from typing import NamedTuple, Optional, Pattern

_MAX_RECURSION_DEPTH = 3

# Leading subshell/group punctuation and env-var assignments (FOO=bar cmd)
# that can precede the real verb inside a segment.
_SEGMENT_LEAD = re.compile(r"^[\s(){]*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*")

# Wrapper commands that just run another command. Stripping them (including
# their option values) lets the patterns anchor on the real verb. Short options
# listed here take a SEPARATE value token (``sudo -u root``); everything else
# dash-prefixed is consumed as a lone flag.
_WRAPPER_SHORT_VALUE_OPTS = {
    "sudo": set("ugpCDRTU"),
    "doas": set("uC"),
    "env": set("uCS"),
    "nice": set("n"),
    "ionice": set("cnp"),
    "stdbuf": set("ioe"),
    "timeout": set("ks"),
}
# Long options that take a separate value token (the ``--opt=value`` form is a
# single token and needs no entry).
_WRAPPER_LONG_VALUE_OPTS = {
    "sudo": {
        "--user", "--group", "--prompt", "--close-from", "--chdir", "--chroot",
        "--host", "--role", "--type", "--other-user", "--command-timeout",
    },
    "env": {"--unset", "--split-string", "--chdir"},
    "nice": {"--adjustment"},
    "ionice": {"--class", "--classdata", "--pid"},
    "stdbuf": {"--input", "--output", "--error"},
    "timeout": {"--kill-after", "--signal"},
}
_SIMPLE_WRAPPERS = {"nohup", "setsid", "exec", "command", "builtin", "time"}

_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_TIMEOUT_DURATION_RE = re.compile(r"^[\d.]+[smhd]?$")

# Heredoc opener: << or <<- plus an optionally quoted delimiter word. The
# lookarounds exclude the ``<<<`` here-string operator.
_HEREDOC_OPEN_RE = re.compile(r"(?<!<)<<(?!<)-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")

# Shells whose ``-c <payload>`` should be recursively checked.
_DASH_C_SHELLS = ("bash", "sh", "zsh", "dash", "ksh")
_SHELL_DASH_C_RE = re.compile(rf"^(?:{'|'.join(_DASH_C_SHELLS)})\s+(.*)$", re.IGNORECASE)

# ``cmd /c <payload>`` / ``cmd /k <payload>``: the Windows twin of the
# ``bash -c`` idiom, recursively checked the same way.
_CMD_SLASH_C_RE = re.compile(r"^cmd(?:\.exe)?\s+(.*)$", re.IGNORECASE)

# A cmd target token that means "a whole drive": ``C:``, ``C:\``, ``C:/``,
# ``C:\*``, ``C:\*.*``. Anything below the root (``C:\Users\me\build``) does
# not match.
_WIN_DRIVE_ROOT_RE = re.compile(r"^[a-z]:[\\/]?(?:\*(?:\.\*)?)?$", re.IGNORECASE)

# The whole user profile, the Windows twin of the POSIX ``rm -rf ~`` targets.
_WIN_HOME_ROOT_RE = re.compile(r"^%USERPROFILE%[\\/]?(?:\*(?:\.\*)?)?$", re.IGNORECASE)

# cmd builtin delete verbs and their recursive switch.
_WIN_DELETE_VERBS = {"del", "erase", "rd", "rmdir"}


def _seg(pattern: str) -> Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# End-of-word boundary for a leading destructive verb: whitespace or end of
# segment. Deliberately NOT ``\b``, which would also match before ``-`` or
# ``.`` and block innocent names like ``reboot-guard`` or ``shutdown.sh``.
_END = r"(?=\s|$)"

# (compiled pattern, human reason). Anchored at the start of a command segment
# after wrapper stripping.
_SEGMENT_PATTERNS: list[tuple[Pattern[str], str]] = [
    # Shutting the box down / rebooting.
    (
        _seg(r"^(?:shutdown|reboot|halt|poweroff)" + _END),
        "shuts down or reboots the host",
    ),
    (_seg(r"^init\s+[06]" + _END), "changes runlevel to halt/reboot"),
    (
        _seg(r"^systemctl\s+(?:poweroff|reboot|halt|suspend|hibernate)" + _END),
        "powers off or reboots the host via systemctl",
    ),
    # Formatting a filesystem / wiping a disk's partition signatures.
    (_seg(r"^mkfs(?:\.\w+)?" + _END), "formats a filesystem"),
    (
        _seg(r"^wipefs(?=\s).*\s(?:-a|--all)" + _END),
        "wipes filesystem signatures from a disk",
    ),
    # Killing Nymeria itself (self-termination) or its containers.
    (
        _seg(r"^(?:pkill|killall|taskkill)(?=\s).*\bnymeria\b"),
        "kills the Nymeria process (self-termination)",
    ),
    (
        _seg(r"^systemctl\s+(?:stop|kill|disable)\s+.*nymeria"),
        "stops the Nymeria service (self-termination)",
    ),
    (
        _seg(r"^docker\s+(?:kill|stop|rm)\s+.*nymeria"),
        "kills Nymeria's own container (self-termination)",
    ),
]

# Dangerous anywhere in the command line (outside quoted text).
_ANYWHERE_PATTERNS: list[tuple[Pattern[str], str]] = [
    # Classic fork bomb ``:(){ :|:& };:`` and light spacing variants.
    (
        re.compile(r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"),
        "fork bomb",
    ),
    # dd or a redirect writing onto a raw block device.
    (
        re.compile(
            r"\bdd\b[^\n]*\bof=\s*['\"]?/dev/(?:sd|nvme|hd|vd|disk|mmcblk|xvd)",
            re.IGNORECASE,
        ),
        "writes a raw image onto a block device",
    ),
    (
        re.compile(r">\s*/dev/(?:sd|nvme|hd|vd|disk|mmcblk|xvd)\w*", re.IGNORECASE),
        "redirects output onto a raw block device",
    ),
]

# rm targets that mean "the filesystem root" or "the whole home dir".
_RM_ROOT_TARGETS = {"/", "~", "~/", "$HOME", "${HOME}", '"$HOME"', '"${HOME}"'}
_RM_ROOT_GLOB = re.compile(r"^/(?:\*+/?)+$")  # /* /*/ /** ...


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc body lines (they are data, not commands).

    Best-effort and line-based: after a ``<<DELIM`` opener, lines up to (and
    including) the delimiter line are removed. The opener line itself is kept
    and still scanned. An unterminated heredoc drops the rest of the command.
    """
    if "<<" not in command or "\n" not in command:
        return command
    lines = command.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        match = _HEREDOC_OPEN_RE.search(line)
        i += 1
        if match:
            delimiter = match.group(2)
            while i < len(lines):
                candidate = lines[i]
                i += 1
                if candidate.rstrip() == delimiter or candidate.lstrip("\t").rstrip() == delimiter:
                    break
    return "\n".join(out)


def _split_segments(command: str, *, semicolons: bool = True) -> list[str]:
    """Split a command line into shell segments, quote-aware.

    Splits on ``;``, newlines, ``|``, ``||``, ``&``, ``&&`` occurring outside
    single/double quotes. This is still deliberately coarse (no subshell
    awareness): it only feeds position anchoring for the patterns. With
    ``semicolons=False`` a ``;`` stays inside its segment, as cmd.exe reads it.
    """
    segments: list[str] = []
    current: list[str] = []
    quote: Optional[str] = None
    escaped = False
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\" and quote != "'":
            current.append(ch)
            escaped = True
        elif quote is not None:
            if ch == quote:
                quote = None
            current.append(ch)
        elif ch in "'\"":
            quote = ch
            current.append(ch)
        elif ch == "\n" or (ch == ";" and semicolons):
            segments.append("".join(current))
            current = []
        elif ch in "&|":
            if i + 1 < n and command[i + 1] == ch:
                i += 1
            segments.append("".join(current))
            current = []
        else:
            current.append(ch)
        i += 1
    segments.append("".join(current))
    return segments


def _strip_quoted(command: str) -> str:
    """Return the command with quoted spans blanked out (quotes kept)."""
    out: list[str] = []
    quote: Optional[str] = None
    escaped = False
    for ch in command:
        if escaped:
            out.append(" " if quote else ch)
            escaped = False
        elif ch == "\\" and quote != "'":
            out.append(ch if quote is None else " ")
            escaped = True
        elif quote is not None:
            if ch == quote:
                quote = None
                out.append(ch)
            else:
                out.append(" " if ch != "\n" else "\n")
        elif ch in "'\"":
            quote = ch
            out.append(ch)
        else:
            out.append(ch)
    return "".join(out)


def _strip_wrappers(segment: str) -> str:
    """Strip leading env assignments and wrapper commands (with their option
    values) from a segment, leaving the real verb in the leading position."""
    seg = segment
    for _ in range(8):  # wrappers nest at most a few deep in practice
        seg = _SEGMENT_LEAD.sub("", seg).strip()
        tokens = seg.split()
        if not tokens:
            return ""
        head = tokens[0].lower()
        if head not in _SIMPLE_WRAPPERS and head not in _WRAPPER_SHORT_VALUE_OPTS:
            return seg
        short_value = _WRAPPER_SHORT_VALUE_OPTS.get(head, set())
        long_value = _WRAPPER_LONG_VALUE_OPTS.get(head, set())
        i = 1
        while i < len(tokens):
            token = tokens[i]
            if token == "--":
                i += 1
                break
            if token.startswith("--"):
                i += 2 if "=" not in token and token in long_value else 1
                continue
            if token.startswith("-") and len(token) > 1:
                i += 2 if len(token) == 2 and token[1] in short_value else 1
                continue
            if head == "timeout" and _TIMEOUT_DURATION_RE.match(token):
                i += 1
                continue
            if head == "env" and _ASSIGNMENT_RE.match(token):
                i += 1
                continue
            break
        seg = " ".join(tokens[i:])
    return seg.strip()


def _first_shell_word(text: str) -> str:
    """The first shell word of *text*, honouring a leading quote."""
    text = text.lstrip()
    if not text:
        return ""
    quote = text[0]
    if quote in "'\"":
        escaped = False
        for i in range(1, len(text)):
            ch = text[i]
            if escaped:
                escaped = False
            elif ch == "\\" and quote == '"':
                escaped = True
            elif ch == quote:
                return text[1:i]
        return text[1:]
    return text.split()[0]


def _shell_dash_c_payload(segment: str) -> Optional[str]:
    """The payload of a ``bash -c '<payload>'``-style segment, else None."""
    match = _SHELL_DASH_C_RE.match(segment)
    if not match:
        return None
    rest = match.group(1).lstrip()
    saw_c = False
    while rest.startswith("-"):
        word, _, remainder = rest.partition(" ")
        if word == "--":
            rest = remainder.lstrip()
            break
        if not word.startswith("--") and "c" in word[1:]:
            saw_c = True
        rest = remainder.lstrip()
    if not saw_c or not rest:
        return None
    return _first_shell_word(rest) or None


def _check_windows_segment(segment: str) -> Optional[str]:
    """Block the cmd.exe catastrophes: drive format, recursive delete at a
    drive root. Windows switches use ``/``, so tokenization is shared with the
    POSIX checks but the flag detection is separate."""
    tokens = segment.split()
    if not tokens:
        return None
    head = tokens[0].lower()
    if head == "format":
        if any(re.fullmatch(r"[a-z]:", token, re.IGNORECASE) for token in tokens[1:]):
            return "formats a drive"
        return None
    if head in _WIN_DELETE_VERBS:
        recursive = False
        targets: list[str] = []
        for token in tokens[1:]:
            if token.startswith("/") and len(token) == 2:
                if token[1].lower() == "s":
                    recursive = True
            else:
                targets.append(token.strip("'\""))
        if recursive and any(_WIN_DRIVE_ROOT_RE.match(target) for target in targets):
            return "recursive delete at a drive root"
        if recursive and any(_WIN_HOME_ROOT_RE.match(target) for target in targets):
            return "recursive delete of the user profile root"
    return None


def _cmd_slash_c_payload(segment: str) -> Optional[str]:
    """The payload of a ``cmd /c <payload>``-style segment, else None."""
    match = _CMD_SLASH_C_RE.match(segment)
    if not match:
        return None
    rest = match.group(1).lstrip()
    saw_c = False
    while rest.startswith("/"):
        word, _, remainder = rest.partition(" ")
        if word.lower() in ("/c", "/k"):
            saw_c = True
        rest = remainder.lstrip()
    if not saw_c or not rest:
        return None
    # cmd takes the remainder of the line as the command; honour a leading
    # quote, else check the whole remainder.
    if rest[0] in "'\"":
        return _first_shell_word(rest) or None
    return rest


def _check_rm_segment(segment: str) -> Optional[str]:
    """Block ``rm`` with recursive+force flags against a root-ish target."""
    tokens = segment.split()
    if not tokens or tokens[0].lower() != "rm":
        return None
    recursive = force = False
    targets: list[str] = []
    for token in tokens[1:]:
        if token == "--no-preserve-root":
            return "rm with --no-preserve-root"
        if token.startswith("--"):
            if token == "--recursive":
                recursive = True
            elif token == "--force":
                force = True
        elif token.startswith("-") and len(token) > 1:
            flags = token[1:]
            if "r" in flags or "R" in flags:
                recursive = True
            if "f" in flags:
                force = True
        else:
            targets.append(token.strip("'\""))
    if not (recursive and force):
        return None
    for target in targets:
        if target in _RM_ROOT_TARGETS or _RM_ROOT_GLOB.match(target):
            return "recursive force-delete of a filesystem or home root"
    return None


def _check_segment(segment: str) -> Optional[str]:
    """The checks on one command (a wrapper-stripped segment) that hold in any
    shell, PowerShell included: it runs ``rm``, ``format`` or ``shutdown`` the
    same way."""
    reason = _check_rm_segment(segment) or _check_windows_segment(segment)
    if reason:
        return reason
    for pattern, reason in _SEGMENT_PATTERNS:
        if pattern.search(segment):
            return reason
    return None


# --- PowerShell --------------------------------------------------------------

_PS_INTERPRETERS = ("pwsh", "powershell")
_PS_INVOKE_EXPRESSION = ("invoke-expression", "iex")

# PowerShell reads typographic dashes and quotes (what a web page or a word
# processor makes of the ASCII ones) exactly like the ASCII ones.
_PS_TYPOGRAPHIC = str.maketrans(
    "\u2013\u2014\u2015\u2018\u2019\u201a\u201b\u201c\u201d\u201e",
    "---''''\"\"\"",
)

# One lexical piece of a script. A token that starts bare runs on through
# adjacent quoted and escaped pieces (``a"b c"d`` is the single word ``ab cd``);
# one that starts with a quote ends with it (``"a"b`` is two words). ``#`` opens
# a comment only where a piece starts: inside a word the bare piece has already
# consumed it. ``${name}`` is a variable, not a block.
_PS_LEX_RE = re.compile(
    r"""
      (?P<herestring> @(?P<hq>['"])[ \t]*(?=\r?\n) (?P<hbody>.*?) (?:\r?\n(?P=hq)@|\Z) )
    | (?P<comment> \#[^\n]* | <\#.*?(?:\#>|\Z) )
    | ' (?P<single> (?:[^']|'')* ) '?
    | " (?P<double> (?:[^"`]|`.|"")* ) "?
    | (?P<continuation> `\r?\n )
    | ` (?P<escaped> . )
    | (?P<separator> &&|\|\||[;\n|(){}] )
    | (?P<call> & )
    | (?P<space> [^\S\n]+ )
    | (?P<bare> (?: \$\{[^}\n]*\}? | (?!@['"])[^\s'"`;|&(){}] )+ | . )
    """,
    re.VERBOSE | re.DOTALL,
)
_PS_DOUBLE_QUOTE_ESCAPE_RE = re.compile(r'`(.)|""', re.DOTALL)

# ``=`` and the compound assignment operators.
_PS_ASSIGNMENT_RE = re.compile(r"(?:[-+*/%]|\?\?)?=")

_PS_DELETE_VERBS = {"remove-item", "rm", "del", "erase", "rd", "rmdir", "ri"}

# Delete targets that mean a whole drive, the whole user profile or the Windows
# directory, each with optional trailing separators and an "everything in it"
# wildcard (``C:\``, ``C:\*``, ``~/``). Anything below them does not match.
_PS_ROOT_TAIL = r"[\\/]*(?:\*(?:\.\*)?)?$"
_PS_DELETE_ROOTS: list[tuple[Pattern[str], str]] = [
    (
        _seg(r"^(?:[a-z]:|\$\{?env:systemdrive\}?|[\\/])" + _PS_ROOT_TAIL),
        "recursive delete at a drive root",
    ),
    (
        _seg(r"^(?:~|\$\{?(?:env:)?home\}?|\$\{?env:userprofile\}?)" + _PS_ROOT_TAIL),
        "recursive delete of the user profile root",
    ),
    (
        _seg(
            r"^(?:[a-z]:[\\/]+windows|\$\{?env:(?:systemroot|windir)\}?)(?:[\\/]+system32)?"
            + _PS_ROOT_TAIL
        ),
        "recursive delete of the Windows directory",
    ),
]

# PowerShell-only twins of _SEGMENT_PATTERNS, matched the same way against a
# statement rendered as ``name arg arg ...``.
_PS_SEGMENT_PATTERNS: list[tuple[Pattern[str], str]] = [
    (_seg(r"^(?:stop|restart)-computer" + _END), "shuts down or reboots the host"),
    (_seg(r"^format-volume" + _END), "formats a volume"),
    (_seg(r"^clear-disk" + _END), "wipes a disk"),
    (_seg(r"^initialize-disk" + _END), "initializes a disk"),
    (_seg(r"^remove-partition" + _END), "deletes a disk partition"),
    # ``Stop-Process -Id $PID`` is not here: $PID is the PowerShell process
    # running the script, so that only ends the script itself.
    (
        _seg(r"^(?:stop-process|spps|kill)(?=\s).*\bnymeria\b"),
        "kills the Nymeria process (self-termination)",
    ),
]

# ``pwsh`` / ``powershell`` command-line switches that take no value. Every
# other switch is followed by its value (``-ExecutionPolicy Bypass``,
# ``-WindowStyle Hidden``).
_PS_CLI_VALUELESS_SWITCHES = (
    "noexit",
    "noprofile",
    "nologo",
    "noninteractive",
    "sta",
    "mta",
    "login",
    "interactive",
)


class _PsToken(NamedTuple):
    text: str  # quotes and backtick escapes resolved
    quoted: bool  # a string literal: an expression, never a bare command name


def _powershell_statements(script: str) -> list[list[_PsToken]]:
    """Split a PowerShell script into statements, each a list of tokens.

    A statement ends at ``;``, a newline, ``|``, ``&&``, ``||``, a trailing
    ``&`` and at every ``{ }``, so its first token is a candidate command
    wherever PowerShell nests it. A ``( )`` group is a statement of its own and,
    in the statement around it, one quoted token holding its words: what
    follows the group is still an argument (``Write-Host (Get-Date) reboot``),
    and ``iex("...")`` keeps its payload. A leading call operator ``&`` is kept
    as a token. Deliberately coarse, like the sh splitter: ``$( )`` inside a
    double-quoted string is not followed.
    """
    statements: list[list[_PsToken]] = []
    current: list[_PsToken] = []
    enclosing: list[list[_PsToken]] = []  # statements an open ``(`` interrupted
    glue = False  # the next piece continues current[-1]
    for match in _PS_LEX_RE.finditer(script.translate(_PS_TYPOGRAPHIC)):
        kind, text = match.lastgroup, match.group()
        piece: Optional[str] = None
        if kind == "bare":
            piece = text
        elif kind == "single":
            piece = match.group("single").replace("''", "'")
        elif kind == "double":
            piece = _PS_DOUBLE_QUOTE_ESCAPE_RE.sub(
                lambda escape: escape.group(1) or '"', match.group("double")
            )
        elif kind == "herestring":
            piece = match.group("hbody")
        elif kind == "escaped":
            piece = match.group("escaped")
        if piece is not None:
            if glue:
                current[-1] = _PsToken(current[-1].text + piece, False)
            else:
                current.append(_PsToken(piece, kind in ("single", "double", "herestring")))
            glue = not current[-1].quoted
            continue
        # Whitespace, a comment, a line continuation or an operator: the token ends.
        glue = False
        if kind == "call" and not current:
            current.append(_PsToken("&", False))
        elif text == "(":
            enclosing.append(current)
            current = []
        elif text == ")" and enclosing:
            if current:
                statements.append(current)
            group = _PsToken(" ".join(token.text for token in current), True)
            current = enclosing.pop()
            current.append(group)
        elif kind in ("separator", "call"):
            # A lone word before ``{`` is a keyword, a ``switch`` label or a
            # cmdlet taking a script block, never a command of its own.
            if current and not (text == "{" and len(current) == 1):
                statements.append(current)
            current = []
    if current:
        statements.append(current)
    statements.extend(group for group in reversed(enclosing) if group)  # never closed
    return statements


def _program_name(word: str) -> str:
    """The bare lower-case program name of a command word: any directory (or
    PowerShell module) prefix and a ``.exe`` suffix dropped."""
    return re.split(r"[\\/]", word)[-1].lower().removesuffix(".exe")


def _check_powershell_delete(args: list[str]) -> Optional[str]:
    """Block a recursive ``Remove-Item`` aimed at a drive, home or Windows root."""
    recursive = False
    targets: list[str] = []
    for arg in args:
        if arg.startswith("-"):
            switch, _, value = arg[1:].partition(":")
            if "recurse".startswith(switch.lower()):  # parameters match by prefix
                recursive = True
            elif value:  # the ``-Path:C:\`` spelling
                targets.append(value)
        else:
            targets.extend(arg.split(","))  # ``C:\, D:\`` is a list of paths
    if recursive:
        for target in targets:
            for pattern, reason in _PS_DELETE_ROOTS:
                if pattern.match(target):
                    return reason
    return None


def _powershell_cli_payload(name: str, args: list[str]) -> Optional[str]:
    """The script a ``pwsh`` / ``powershell`` command line carries inline, else
    ``None`` (a script file, stdin, or nothing to run).

    Follows PowerShell's own argument parsing: switches start with ``-`` or
    ``/``, match by prefix, and everything after ``-Command`` is the script.
    """
    i = 0
    while i < len(args):
        arg = args[i]
        if arg[:1] not in ("-", "/"):
            # A bare first argument: Windows PowerShell 5.1 runs it as the
            # command, PowerShell 7 treats it as a script file.
            return " ".join(args[i:]) if name == "powershell" else None
        key = arg[1:].lstrip("-").lower()
        i += 1
        if "commandwithargs".startswith(key) or key == "cwa":
            return " ".join(args[i:]) or None
        if "encodedcommand".startswith(key) or key == "ec":
            try:
                return base64.b64decode(args[i], validate=True).decode("utf-16-le", "replace")
            except (IndexError, ValueError):  # no value, or not base64
                return None
        if "file".startswith(key):
            return None
        valueless = any(switch.startswith(key) for switch in _PS_CLI_VALUELESS_SWITCHES)
        if not valueless and i < len(args) and args[i][:1] not in ("-", "/"):
            i += 1
    return None


def _dash_c_argument(args: list[str]) -> Optional[str]:
    """The ``-c`` script among a shell's already-split arguments, else None."""
    saw_c = False
    for arg in args:
        if not arg.startswith("-"):
            return arg if saw_c else None
        saw_c = saw_c or (not arg.startswith("--") and "c" in arg)
    return None


def _assigned_command(tokens: list[_PsToken]) -> list[_PsToken]:
    """Drop leading assignments: ``$var = cmd``, ``[int] $a, $b = cmd`` and a
    hashtable ``key = cmd`` execute their right-hand side."""
    start = 0
    while start < len(tokens):
        # An expression can hold the operator after several words, a hashtable
        # key only right after itself (elsewhere ``=`` is a plain argument).
        expression = tokens[start].text[:1] in ("$", "[")
        reach = len(tokens) if expression else min(start + 2, len(tokens))
        for i in range(start + 1, reach):
            if not tokens[i].quoted and _PS_ASSIGNMENT_RE.fullmatch(tokens[i].text):
                start = i + 1
                break
        else:
            break
    return tokens[start:]


def _check_powershell_statement(tokens: list[_PsToken], depth: int) -> Optional[str]:
    """Check one statement: find its command, apply the PowerShell checks and
    the shared ones, then follow a script it hands to another interpreter."""
    tokens = _assigned_command(tokens)
    called = False
    while tokens and not tokens[0].quoted and tokens[0].text in ("&", "."):
        tokens, called = tokens[1:], True
    if not tokens or (tokens[0].quoted and not called):
        return None  # nothing left, or an expression such as a bare string
    name = _program_name(tokens[0].text)
    if len(name.split()) != 1:
        return None  # a file name with spaces, or a path ending in a separator
    args = [token.text for token in tokens[1:]]

    if name in _PS_DELETE_VERBS:
        reason = _check_powershell_delete(args)
        if reason:
            return reason
    segment = " ".join([name, *args])
    for pattern, reason in _PS_SEGMENT_PATTERNS:
        if pattern.search(segment):
            return reason
    reason = _check_segment(_strip_wrappers(segment))
    if reason:
        return reason

    # A script handed to another interpreter, or back to this one.
    if name in _PS_INTERPRETERS:
        payload = _powershell_cli_payload(name, args)
        return check_powershell_guard(payload, depth + 1) if payload else None
    if name in _PS_INVOKE_EXPRESSION:
        # A switch is dropped, but ``-Command:"..."`` carries the script.
        payload = " ".join(
            arg.partition(":")[2] if arg.startswith("-") else arg for arg in args
        ).strip()
        return check_powershell_guard(payload, depth + 1) if payload else None
    payload = _dash_c_argument(args) if name in _DASH_C_SHELLS else _cmd_slash_c_payload(segment)
    return check_command_guard(payload, depth + 1) if payload else None


def check_powershell_guard(script: str, _depth: int = 0) -> Optional[str]:
    """Return a human-readable block reason for a PowerShell script (one line
    or many), or ``None`` if it is allowed.

    The ``powershell_execute`` twin of :func:`check_command_guard`, with the
    same meaning of ``None``: not on the hardline list, which is NOT an
    assertion that the script is safe (see the module docstring).
    """
    if _depth > _MAX_RECURSION_DEPTH:
        return None
    statements = _powershell_statements(script)
    for index, tokens in enumerate(statements):
        reason = _check_powershell_statement(tokens, _depth)
        if not reason and index and _is_bare_invoke_expression(tokens):
            # ``'...' | iex``: the script arrives through the pipeline, so
            # check the strings of the statement before it.
            piped = "\n".join(token.text for token in statements[index - 1] if token.quoted)
            reason = check_powershell_guard(piped, _depth + 1) if piped else None
        if reason:
            return reason
    return None


def _is_bare_invoke_expression(tokens: list[_PsToken]) -> bool:
    """An ``iex`` / ``Invoke-Expression`` given no script argument."""
    tokens = _assigned_command(tokens)
    if not tokens or tokens[0].quoted or _program_name(tokens[0].text) not in _PS_INVOKE_EXPRESSION:
        return False
    return all(token.text.startswith("-") and ":" not in token.text for token in tokens[1:])


def _check_powershell_command_line(segment: str, depth: int) -> Optional[str]:
    """Check a sh/cmd segment that launches PowerShell, else return None.

    The PowerShell checker reads the same text (its quoting is close enough to
    both shells' for a command line), finds the launch and follows its
    payload, so this costs no recursion level. ``&`` makes a quoted program
    path a command in PowerShell terms.
    """
    if _program_name(_first_shell_word(segment)) not in _PS_INTERPRETERS:
        return None
    # cmd and sh write a quote inside a double-quoted payload as ``\"`` (and sh
    # a literal dollar as ``\$``). Where reading it that way leaves a quote
    # unclosed, the backslash ends a path instead (``"... C:\"``).
    if segment.replace('\\"', "").count('"') % 2 == 0:
        segment = segment.replace('\\"', '`"')
    return check_powershell_guard("& " + segment.replace("\\$", "$"), depth)


def check_command_guard(command: str, _depth: int = 0) -> Optional[str]:
    """Return a human-readable block reason, or ``None`` if the command is allowed.

    ``None`` means "not on the hardline list": it is NOT an assertion that the
    command is safe (see the module docstring).
    """
    if not command or not command.strip() or _depth > _MAX_RECURSION_DEPTH:
        return None

    command = _strip_heredoc_bodies(command)

    unquoted = _strip_quoted(command)
    for pattern, reason in _ANYWHERE_PATTERNS:
        if pattern.search(unquoted):
            return reason

    for raw_segment in _split_segments(command):
        segment = _strip_wrappers(raw_segment)
        if not segment:
            continue
        reason = _check_segment(segment) or _check_powershell_command_line(segment, _depth)
        if reason:
            return reason
        payload = _shell_dash_c_payload(segment) or _cmd_slash_c_payload(segment)
        if payload:
            reason = check_command_guard(payload, _depth + 1)
            if reason:
                return reason

    # cmd.exe does not split at ``;``, so ``powershell -c Get-Date; Stop-Computer``
    # hands PowerShell the whole line; read a PowerShell launch that way too
    # (under sh this over-blocks, which is the safe side).
    if ";" in command:
        for raw_segment in _split_segments(command, semicolons=False):
            if ";" in raw_segment:
                reason = _check_powershell_command_line(_strip_wrappers(raw_segment), _depth)
                if reason:
                    return reason

    return None
