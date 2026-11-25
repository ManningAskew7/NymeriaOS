"""PowerShell execution tool for Nymeria.

A sibling of ``bash_execute`` sharing its machinery (``bash.run_shell_tool``:
the guard, cwd handling, timeout, output capture and spill, Stop, background
jobs listed by ``bash_job``, tree kill). The difference is the launch: the
agent's script is written to a temp ``.ps1`` of its own and dot-sourced by a
short ``-Command`` wrapper run by real PowerShell (pwsh 7 when installed, else
Windows PowerShell 5.1), instead of being passed through ``cmd.exe /c``, which
cannot carry a multi-line script. Keeping the script in its own file, untouched
apart from one trailing line, is what lets ``using`` / ``param`` / top-level
``return`` / strict mode work and keeps PowerShell's error line numbers equal
to the agent's own (all measured on pwsh 7.6 and 5.1, 2026-11-25).

A catalog tool on every OS that checks at call time whether an interpreter is
installed, so the golden tool lists stay OS-independent and pwsh on Linux or
macOS works too. A fresh Windows profile gets it by default
(``tools.fresh_default_thread_tool_names``).
"""

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from functools import lru_cache
from typing import Annotated, Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, tool

from .bash import ShellLaunch, run_shell_tool
from .command_guard import check_powershell_guard
from .registry import ToolGroup, register_tool_group
from ..core.exec_policy import sandbox_argv_launch
from ..subprocess_env import scrubbed_subprocess_env
from ..windows_shell import BATCH_PREFIX

logger = logging.getLogger(__name__)

# Under the bash prefix so the background temp sweep
# (bash_background.sweep_stale_output_files) ages out any script a crash left.
SCRIPT_PREFIX = f"{BATCH_PREFIX}ps-"

# The -Command wrapper around the agent's script file. Before it: output is
# UTF-8 both ways (5.1 otherwise writes, and reads native output, in the
# console code page), progress bars are off (their redraw codes would flood
# captured output), and pwsh 7.2+ prints errors without ANSI colour. After it,
# the end state maps to the exit code: the last NATIVE program's non-zero code
# wins even when cmdlets ran after it (PowerShell would otherwise exit 0 and
# hide it); else a failed last statement gives 1; else 0. An explicit
# ``exit N`` never reaches the mapping, and a terminating error ends the whole
# command with 1. Same rules as Claude Code's own PowerShell tool (measured
# 2026-11-25). The script is DOT-sourced, so its strict mode and error
# preference leak into the wrapper's scope: both are reset before
# $global:LASTEXITCODE is read (unset under strict mode is an error).
_WRAPPER = (
    "$ProgressPreference = 'SilentlyContinue'; "
    "if ($PSStyle) {{ $PSStyle.OutputRendering = 'PlainText' }}; "
    "try {{ [Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false) }} catch {{}}; "
    "$OutputEncoding = [System.Text.UTF8Encoding]::new($false); "
    "$global:__nymeria_ok = $true; "
    ". '{path}'; "
    "Set-StrictMode -Off; $ErrorActionPreference = 'Continue'; "
    "$__nymeria_code = $global:LASTEXITCODE; "
    "if ($__nymeria_code) {{ exit $__nymeria_code }}; "
    "if (-not $global:__nymeria_ok) {{ exit 1 }}; "
    "exit 0"
)

# Appended to the script file: the last statement's success, read by the
# wrapper (``$?`` after a dot-source is always true). Skipped for a script
# built from named blocks (begin/process/end), where a loose statement after
# them is a parse error; such a script exits by its native code alone.
_STATUS_LINE = "\n$global:__nymeria_ok = $?\n"
_NAMED_BLOCK_RE = re.compile(
    r"^\s*(?:begin|process|end|dynamicparam|clean)\s*\{", re.IGNORECASE | re.MULTILINE
)

_VERSION_PROBE_TIMEOUT_SECONDS = 10


@tool
def powershell_execute(
    command: str,
    working_directory: Optional[str] = None,
    timeout_seconds: int = 120,
    run_in_background: bool = False,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg] = None,
) -> str:
    """
    Run a PowerShell script and return the output.

    The script runs under real PowerShell (pwsh 7 when installed, else Windows
    PowerShell 5.1; the one in use is named under Runtime context below), so
    PowerShell syntax works as written: cmdlets, pipelines, variables, and
    multi-line scripts with if/else blocks, functions, loops and here-strings.
    Prefer it over bash_execute for anything PowerShell-specific on Windows,
    and for any multi-line script there. stdout and stderr are returned
    interleaved in the order they were written, as UTF-8, followed by an
    exit-code line when the script fails.

    The exit code: an explicit `exit N` wins; otherwise the last native
    program's code when it failed, even if cmdlets ran after it (cmd /c exit 3
    gives 3); otherwise 1 when the last statement failed or an error was
    uncaught; otherwise 0. A native exit code that is not a failure
    (robocopy's 1, for example) still shows; set $global:LASTEXITCODE = 0
    after handling it if the script should report success.

    Each call is a fresh, non-interactive session with no profile loaded and
    a minimal environment (the same as bash_execute's), so variables,
    functions and the current location from an earlier call are gone; keep
    dependent steps in one script. Anything that prompts (Read-Host,
    Get-Credential, a confirmation) fails instead of waiting: pass -Force or
    -Confirm:$false where a cmdlet would ask.

    Output over ~50k characters is truncated to its tail; the complete output
    is saved to a file whose path is included in the result.

    Args:
        command: The PowerShell script to run (one line or many).
        working_directory: Optional directory to run the script in. Relative
            paths resolve from Nymeria's detected default tool cwd.
        timeout_seconds: Maximum time to wait (default 120s). On timeout the
            script and everything it spawned is killed. Values above the
            deployment's foreground cap (under Runtime context below) are
            rejected; for anything expected to run that long, use
            run_in_background instead.
        run_in_background: If True, start the script as a background job and
            return immediately with its PID, job ID and output file paths;
            manage it with bash_job. From an agent thread, Nymeria submits a
            completion prompt to the same thread when it exits.

    Returns:
        Script output (interleaved stdout + stderr) with an exit-code line on
        failure, or an error/blocked message; with run_in_background=True, the
        job's details.
    """
    return run_shell_tool(
        command,
        working_directory=working_directory,
        timeout_seconds=timeout_seconds,
        run_in_background=run_in_background,
        config=config,
        tool_name="powershell_execute",
        guard=check_powershell_guard,
        prepare=_prepare_powershell_launch,
    )


def resolve_powershell() -> Optional[str]:
    """The interpreter to run: pwsh (PowerShell 7) when on PATH, else Windows
    PowerShell 5.1 (``powershell.exe``), else None. Resolved per call so an
    install or uninstall takes effect without a restart."""
    return shutil.which("pwsh") or shutil.which("powershell")


def powershell_argv(executable: str, script_path: str) -> list[str]:
    argv = [executable, "-NoLogo", "-NoProfile", "-NonInteractive"]
    if sys.platform == "win32":
        # Windows only: elsewhere PowerShell has no execution policy to bypass.
        argv += ["-ExecutionPolicy", "Bypass"]
    # Single-quoted literal path: only ' needs escaping (doubled).
    wrapper = _WRAPPER.format(path=script_path.replace("'", "''"))
    return [*argv, "-Command", wrapper]


def build_script(command: str) -> str:
    """The agent's script file: its text as given, plus the status line."""
    script = command.strip("\r\n")
    if _NAMED_BLOCK_RE.search(script):
        return script + "\n"
    return script + _STATUS_LINE


def _prepare_powershell_launch(
    command: str,
) -> tuple[Optional[ShellLaunch], Optional[str]]:
    executable = resolve_powershell()
    if executable is None:
        return None, (
            "[Error]: PowerShell is not installed on this machine (neither pwsh "
            "nor powershell was found on PATH). Nothing was run. Use "
            "bash_execute instead, or ask the user to install PowerShell 7."
        )
    # UTF-8 WITH a BOM: Windows PowerShell 5.1 reads a BOM-less script in the
    # ANSI code page and would mangle any non-ASCII text in it. Encoded before
    # the file exists, so text that cannot be encoded leaves nothing behind.
    try:
        data = build_script(command).encode("utf-8-sig")
    except UnicodeEncodeError:
        return None, (
            "[Error]: The script contains text that is not valid Unicode (a lone "
            "surrogate). Nothing was run."
        )
    fd, path = tempfile.mkstemp(prefix=SCRIPT_PREFIX, suffix=".ps1")
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    return (
        ShellLaunch(
            command=command,
            popen_arg=powershell_argv(executable, path),
            shell=False,
            shell_name="powershell",
            script_path=path,
        ),
        None,
    )


@lru_cache(maxsize=4)
def powershell_version_label(executable: str) -> str:
    """``"pwsh 7.6.0"`` / ``"powershell 5.1.26100.1"`` for the Runtime context,
    probed once per interpreter per process; the bare program name on any
    failure (a description must never fail to build)."""
    name = os.path.splitext(os.path.basename(executable))[0].lower()
    kwargs: dict = {
        "capture_output": True,
        "timeout": _VERSION_PROBE_TIMEOUT_SECONDS,
        "env": scrubbed_subprocess_env(),
        "stdin": subprocess.DEVNULL,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    try:
        argv = sandbox_argv_launch(
            [
                executable,
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$PSVersionTable.PSVersion.ToString()",
            ],
            kwargs,
        )
        result = subprocess.run(argv, **kwargs)
    except Exception as exc:  # noqa: BLE001 - a description must never fail to build
        logger.debug("PowerShell version probe failed for %s: %s", executable, exc)
        return name
    version = result.stdout.decode("utf-8", errors="replace").strip()
    if result.returncode != 0 or not version or len(version) > 40:
        return name
    return f"{name} {version}"


POWERSHELL_TOOLS = [powershell_execute]


# Register this tool family for catalog auto-discovery (backlog #51).
register_tool_group(ToolGroup(name="powershell", tools=tuple(POWERSHELL_TOOLS)))
