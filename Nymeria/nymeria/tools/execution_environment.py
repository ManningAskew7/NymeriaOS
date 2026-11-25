"""Runtime execution environment helpers for shell and file tools."""

from __future__ import annotations

import os
import platform
import shutil
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from langchain_core.tools import BaseTool

from ..config import get_settings


# Original (pre-configure) description per tool name, so re-configuring is
# idempotent. Reload-survivable (#277): pushed by core at boot and after tool
# reloads, so this module re-executing mid-storm must not drop the bases.
_DESCRIPTION_BASES: dict[str, str] = globals().get("_DESCRIPTION_BASES", {})
_SHELL_TOOL_NAMES = {"bash_execute", "powershell_execute"}
_FILE_TOOL_NAMES = {"file_read", "file_write", "file_edit", "file_list"}


@dataclass(frozen=True)
class ExecutionEnvironment:
    """Detected runtime context exposed to tool descriptions."""

    platform_label: str
    default_cwd: str
    process_cwd: str
    shell_executable: str
    available_shells: tuple[str, ...]
    in_container: bool
    path_separator: str
    resource_root: str = ""
    workspace_dir: str = ""


def default_tool_cwd() -> Path:
    """Return the default cwd used by shell and relative file paths."""
    try:
        return get_settings().project_root.resolve()
    except Exception:
        return Path.cwd().resolve()


def get_workspace_dir() -> Path:
    """The agent workspace: where ``file_list`` looks by default, the only
    root chat attachments deliver from, and (with confinement on) the only
    root the mutating file tools may write. Several call sites mirror the
    expression rather than import it (``core/agent_results.py``,
    ``core/generated_image_context.py``, ``tools/image_generation.py``,
    ``api/routers/workspace.py``); ``core/snapshot.py``'s copy is the
    deliberate one (it must not import the tools package). The directory is
    created by the Docker shapes only; slim has none unless the env var is
    set, and the description injector says so.
    """
    return Path(os.environ.get("NYMERIA_WORKSPACE_DIR", "/workspace")).resolve()


def resource_root(user_id: str | None = None) -> Path:
    """Root of the Nymeria resource stores (the runtime data dir).

    v1 is single-user: the acting user id is accepted but ignored so that a
    future per-user resource root is a one-function change. Callers that know
    the acting user should pass it (multi-user principle, section 5 of the
    resource-filesystem-layout plan, backlog #75).
    """
    del user_id  # v1: one shared root for all users.
    try:
        return get_settings().data_dir.resolve()
    except Exception:
        return (default_tool_cwd() / "data").resolve()


def resolve_tool_path(raw_path: str | os.PathLike[str]) -> Path:
    """Resolve absolute or relative tool paths against ``default_tool_cwd``."""
    path = Path(raw_path).expanduser()
    if not path.is_absolute():
        path = default_tool_cwd() / path
    return path.resolve()


def resolve_tool_working_directory(working_directory: str | None) -> Path:
    """Resolve an optional working directory against ``default_tool_cwd``."""
    if working_directory is None or str(working_directory).strip() == "":
        return default_tool_cwd()
    return resolve_tool_path(working_directory)


@lru_cache(maxsize=1)
def detect_execution_environment() -> ExecutionEnvironment:
    """Detect shell/runtime facts once per process."""
    system = platform.system() or os.name
    release = platform.release()
    platform_label = f"{system} {release}".strip()
    default_cwd = str(default_tool_cwd())
    process_cwd = str(Path.cwd().resolve())

    available_shells = _detect_shells()

    if os.name == "nt":
        shell_executable = os.environ.get("COMSPEC") or "cmd.exe"
    else:
        shell_executable = shutil.which("sh") or "/bin/sh"

    return ExecutionEnvironment(
        platform_label=platform_label,
        default_cwd=default_cwd,
        process_cwd=process_cwd,
        shell_executable=shell_executable,
        available_shells=available_shells,
        in_container=_detect_container(),
        path_separator=os.sep,
        resource_root=str(resource_root()),
        workspace_dir=str(get_workspace_dir()),
    )


_SHELL_CANDIDATES = ("bash", "sh", "zsh", "fish", "pwsh", "powershell", "cmd")


def _detect_shells() -> tuple[str, ...]:
    """Shells on PATH, labelled so the model can tell them apart on Windows:
    there a bare ``bash`` is usually the WSL launcher (it starts a Linux
    distro, not a Windows shell), and Git Bash is normally NOT on PATH, so it
    is looked up at its standard install paths and named by full path."""
    labels = []
    for name in _SHELL_CANDIDATES:
        path = shutil.which(name)
        if path:
            labels.append(_shell_label(name, path))
    if os.name == "nt" and not any("Git Bash" in label for label in labels):
        git_bash = _git_bash_path()
        if git_bash:
            labels.append(f"Git Bash ({git_bash})")
    return tuple(labels)


def _shell_label(name: str, path: str) -> str:
    if os.name != "nt" or name != "bash":
        return name
    lowered = path.lower().replace("/", "\\")
    if lowered.endswith("\\system32\\bash.exe") or "\\windowsapps\\" in lowered:
        return "bash (WSL launcher)"
    if "\\git\\" in lowered:
        return f"bash (Git Bash, {path})"
    return f"bash ({path})"


def _git_bash_path() -> str:
    roots = [
        os.environ.get("ProgramW6432", ""),
        os.environ.get("ProgramFiles", ""),
        os.environ.get("ProgramFiles(x86)", ""),
    ]
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        roots.append(os.path.join(local, "Programs"))
    for root in roots:
        if not root:
            continue
        candidate = os.path.join(root, "Git", "bin", "bash.exe")
        if os.path.isfile(candidate):
            return candidate
    return ""


def reset_execution_environment_cache() -> None:
    """Clear cached detection results for tests."""
    detect_execution_environment.cache_clear()


def configure_environment_aware_tool_descriptions(
    tools: Iterable[BaseTool],
    env: ExecutionEnvironment | None = None,
) -> None:
    """Patch selected tool descriptions with the current execution profile."""
    env = env or detect_execution_environment()
    for tool in tools:
        name = getattr(tool, "name", "")
        if name not in _SHELL_TOOL_NAMES and name not in _FILE_TOOL_NAMES:
            continue
        base = _DESCRIPTION_BASES.setdefault(name, (tool.description or "").strip())
        if name == "powershell_execute":
            tool.description = _powershell_description(base, env)
        elif name in _SHELL_TOOL_NAMES:
            tool.description = _shell_description(base, env)
        elif name in _FILE_TOOL_NAMES:
            tool.description = _file_description(base, env)


def configure_current_tool_descriptions(
    env: ExecutionEnvironment | None = None,
) -> None:
    """Apply environment-aware descriptions to the CURRENT seed + catalog
    tool objects.

    One composition shared by boot (``core/agent.py``) and the post-reload
    path (``core/agent_tools.py``), so the two cannot drift; a package
    reload re-creates the tool objects, which is why the pass must re-run
    after one (#277).
    """
    # Function-local import: this module is imported BY the package.
    from . import CATALOG_TOOLS, SEED_TOOLS

    configure_environment_aware_tool_descriptions(
        [*SEED_TOOLS, *CATALOG_TOOLS.values()], env
    )


def _detect_container() -> bool:
    if Path("/.dockerenv").exists():
        return True
    try:
        cgroup = Path("/proc/1/cgroup").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    markers = ("docker", "containerd", "kubepods", "podman")
    return any(marker in cgroup.lower() for marker in markers)


def _shell_description(base: str, env: ExecutionEnvironment) -> str:
    shell_names = ", ".join(env.available_shells) if env.available_shells else "none detected"
    container = "yes" if env.in_container else "no"
    syntax_hint = _syntax_hint(env)
    return (
        f"{base}\n\n"
        "Runtime context:\n"
        f"- Platform: {env.platform_label}; container: {container}.\n"
        f"- Default cwd when working_directory is omitted: {env.default_cwd}.\n"
        f"- Process cwd: {env.process_cwd}.\n"
        f"- subprocess shell=True executable: {env.shell_executable}.\n"
        f"- Available shells: {shell_names}.\n"
        f"- Path separator: {env.path_separator!r}.\n"
        f"- {syntax_hint}\n"
        f"{_foreground_cap_line()}"
        f"{_resource_root_line(env)}"
        "- Cwd is not stateful between calls; use working_directory for one-off directory changes."
    )


def _powershell_description(base: str, env: ExecutionEnvironment) -> str:
    container = "yes" if env.in_container else "no"
    return (
        f"{base}\n\n"
        "Runtime context:\n"
        f"- Platform: {env.platform_label}; container: {container}.\n"
        f"- Default cwd when working_directory is omitted: {env.default_cwd}.\n"
        f"- Process cwd: {env.process_cwd}.\n"
        f"- {_powershell_interpreter_line()}\n"
        f"- Path separator: {env.path_separator!r}.\n"
        f"{_foreground_cap_line()}"
        f"{_resource_root_line(env)}"
        "- Location is not stateful between calls; use working_directory for "
        "one-off directory changes."
    )


def _powershell_interpreter_line() -> str:
    try:
        # Function-local: powershell imports bash, which imports this module.
        from .powershell import powershell_version_label, resolve_powershell

        executable = resolve_powershell()
        if executable is None:
            return (
                "Interpreter: none found (neither pwsh nor powershell is on "
                "PATH), so every call returns an error; use bash_execute."
            )
        return f"Interpreter: {powershell_version_label(executable)} ({executable})."
    except Exception:  # noqa: BLE001 - a description must never fail to build
        return "Interpreter: pwsh when installed, else powershell."


def _foreground_cap_line() -> str:
    """The deployment's real foreground timeout cap, so the model's first long
    request is not a wasted call (the base description can only describe the
    formula)."""
    try:
        # Function-local: bash imports this module.
        from .bash import _effective_foreground_cap

        cap = _effective_foreground_cap()
    except Exception:  # noqa: BLE001 - a description must never fail to build
        return ""
    return (
        f"- Foreground timeout cap: {cap}s (a larger timeout_seconds is refused; "
        "use run_in_background=true for longer commands).\n"
    )


def _file_description(base: str, env: ExecutionEnvironment) -> str:
    return (
        f"{base}\n\n"
        "Runtime path context:\n"
        f"- Relative path arguments (file_path, path) resolve from: {env.default_cwd}.\n"
        "- Absolute paths are accepted, subject to each tool's safety checks.\n"
        f"{_workspace_line(env)}"
        f"{_resource_root_line(env)}"
        "- Shell cd commands do not change file tool paths; cwd is not stateful."
    )


def _workspace_line(env: ExecutionEnvironment) -> str:
    """One-line pointer to the agent workspace, if one is known (#257: the
    model was never told where its own files live)."""
    if not env.workspace_dir:
        return ""
    if not Path(env.workspace_dir).is_dir():
        return (
            f"- Agent workspace: none on this deployment ({env.workspace_dir} "
            "does not exist and NYMERIA_WORKSPACE_DIR is unset), so file_list "
            "with no path lists the default cwd and chat attachments cannot "
            "be delivered from disk.\n"
        )
    return (
        f"- Agent workspace (your own files; file_list's default root, and the "
        f"only root attachments deliver from): {env.workspace_dir}.\n"
    )


def _resource_root_line(env: ExecutionEnvironment) -> str:
    """One-line pointer to the Nymeria resource stores, if a root is known."""
    if not env.resource_root:
        return ""
    return (
        f"- Nymeria resource root (config and resource stores; map: "
        f"README.md there, or the nymeria-resources skill): {env.resource_root}.\n"
    )


def _syntax_hint(env: ExecutionEnvironment) -> str:
    shells = set(env.available_shells)
    if os.name == "nt":
        # cmd.exe /c stops at the first line break, so bash_execute runs a
        # multi-line command from a temp batch file (nymeria/windows_shell.py).
        multi_line = (
            " A multi-line command runs as a batch file: every line runs and "
            "the exit code is the last line's, but in it %% stands for a "
            "literal % and a for-loop variable is written %%i. A line break "
            "inside a double-quoted argument (a multi-line python -c \"...\") "
            "cannot work in cmd and is refused."
        )
        if "pwsh" in shells or "powershell" in shells:
            return (
                "Use Windows cmd syntax: commands run through cmd.exe /c. For "
                "PowerShell, use powershell_execute rather than "
                "powershell -Command here." + multi_line
            )
        return "Use Windows cmd syntax: commands run through cmd.exe /c." + multi_line
    if "bash" in shells:
        return "Use POSIX shell syntax by default; wrap Bash-specific syntax with bash -lc '...'."
    return "Use POSIX /bin/sh-compatible syntax by default."
