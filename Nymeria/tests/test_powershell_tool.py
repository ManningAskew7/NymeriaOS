"""powershell_execute: interpreter resolution, the .ps1 launch and its exit-code
mapping, output encoding, tree kill, background jobs, guard wiring and
registration. Real-interpreter tests skip where no PowerShell is installed."""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, cast

import pytest
from langchain_core.runnables import RunnableConfig

from nymeria.tools import bash_background as bg
from nymeria.tools.bash import bash_execute
from nymeria.tools.powershell import SCRIPT_PREFIX, powershell_execute

HAS_POWERSHELL = bool(shutil.which("pwsh") or shutil.which("powershell"))
needs_powershell = pytest.mark.skipif(not HAS_POWERSHELL, reason="PowerShell not installed")
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows process tree")


class _Settings:
    def __init__(self, project_root: Path):
        self.project_root = project_root
        self.nymeria_confine_file_to_workspace = False


def _config(thread_id: str = "thread-1", user_id: str = "user-1") -> RunnableConfig:
    return cast(
        RunnableConfig,
        {"configurable": {"thread_id": thread_id, "user_id": user_id}},
    )


def _project_root(tmp_path: Path, monkeypatch) -> Path:
    project = tmp_path / "project"
    project.mkdir(exist_ok=True)
    monkeypatch.setattr(
        "nymeria.tools.execution_environment.get_settings",
        lambda: _Settings(project),
    )
    return project


def _ps() -> Callable[..., str]:
    return cast(Callable[..., str], getattr(powershell_execute, "func"))


def _bash() -> Callable[..., str]:
    return cast(Callable[..., str], getattr(bash_execute, "func"))


def _wait_until(predicate, *, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    assert predicate()


def _windows_pid_alive(pid: int) -> bool:
    # os.kill(pid, 0) TERMINATES the process on Windows, so ask the kernel.
    import ctypes

    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


@pytest.fixture
def scratch_temp(tmp_path, monkeypatch) -> Path:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    return scratch


def setup_function(_function) -> None:
    bg.reset_registry_for_tests()


def teardown_function(_function) -> None:
    bg.reset_registry_for_tests()


# --- 1. interpreter resolution ---


def _fake_which(available: dict[str, str]):
    return lambda name, *a, **k: available.get(name)


def test_prefers_pwsh_over_windows_powershell(monkeypatch, scratch_temp):
    from nymeria.tools import powershell as ps

    monkeypatch.setattr(
        ps.shutil, "which", _fake_which({"pwsh": "/x/pwsh", "powershell": "/x/powershell"})
    )

    launch, error = ps._prepare_powershell_launch("'a'")

    assert error is None and launch is not None
    assert isinstance(launch.popen_arg, list)
    assert launch.popen_arg[0] == "/x/pwsh"
    # A -Command wrapper dot-sources the script file, by its quoted path.
    assert launch.popen_arg[-2] == "-Command"
    assert f". '{launch.script_path}'" in launch.popen_arg[-1]
    assert launch.shell is False
    assert launch.shell_name == "powershell"
    os.unlink(launch.script_path)


def test_falls_back_to_windows_powershell(monkeypatch, scratch_temp):
    from nymeria.tools import powershell as ps

    monkeypatch.setattr(ps.shutil, "which", _fake_which({"powershell": "/x/powershell"}))

    launch, error = ps._prepare_powershell_launch("'a'")

    assert error is None and launch is not None
    assert isinstance(launch.popen_arg, list)
    assert launch.popen_arg[0] == "/x/powershell"
    os.unlink(launch.script_path)


def test_no_interpreter_is_an_error_and_runs_nothing(tmp_path, monkeypatch, scratch_temp):
    from nymeria.tools import powershell as ps

    _project_root(tmp_path, monkeypatch)
    monkeypatch.setattr(ps.shutil, "which", _fake_which({}))

    def _fail_popen(*args, **kwargs):
        raise AssertionError("nothing may run without an interpreter")

    monkeypatch.setattr("nymeria.tools.bash.subprocess.Popen", _fail_popen)

    for background in (False, True):
        result = _ps()("'a'", run_in_background=background, config=_config())
        assert result.startswith("[Error]")
        assert "PowerShell is not installed" in result
    assert not list(scratch_temp.iterdir())


def test_script_file_is_the_agents_script_as_written(monkeypatch, scratch_temp):
    from nymeria.tools import powershell as ps

    monkeypatch.setattr(ps.shutil, "which", _fake_which({"pwsh": "/x/pwsh"}))

    launch, _ = ps._prepare_powershell_launch("using namespace System.Text\n'héllo'")
    assert launch is not None
    data = Path(launch.script_path).read_bytes()
    os.unlink(launch.script_path)

    assert data.startswith(b"\xef\xbb\xbf")
    lines = data[3:].decode("utf-8").splitlines()
    # Nothing in front: `using` stays first and error line numbers are the
    # agent's own. Only the status line follows.
    assert lines[0] == "using namespace System.Text"
    assert lines[1] == "'héllo'"
    assert lines[2:] == ["$global:__nymeria_ok = $?"]
    assert Path(launch.script_path).name.startswith(SCRIPT_PREFIX)


def test_named_block_script_gets_no_status_line(monkeypatch, scratch_temp):
    from nymeria.tools import powershell as ps

    script = "begin { $n = 0 }\nprocess { $n++ }\nend { \"n=$n\" }"

    assert ps.build_script(script) == script + "\n"


def test_a_quote_in_the_temp_path_is_escaped_in_the_wrapper():
    from nymeria.tools import powershell as ps

    argv = ps.powershell_argv("/x/pwsh", "C:/tmp/it's here.ps1")

    assert ". 'C:/tmp/it''s here.ps1'" in argv[-1]


# --- 2-5. real interpreter ---


@needs_powershell
def test_multiline_script_runs_in_full(tmp_path, monkeypatch, scratch_temp):
    _project_root(tmp_path, monkeypatch)
    script = (
        "function Get-Greeting($name) { \"hello $name\" }\n"
        "if ($true) {\n"
        "  Get-Greeting 'world'\n"
        "} else {\n"
        "  'never'\n"
        "}\n"
        "$text = @\"\n"
        "here-one\n"
        "here-two\n"
        "\"@\n"
        "$text\n"
    )

    result = _ps()(script)

    assert "hello world" in result
    assert "never" not in result
    assert "here-one" in result and "here-two" in result
    assert "[exit code" not in result
    # The temp script is gone once the call returns.
    assert not list(scratch_temp.glob(f"{SCRIPT_PREFIX}*"))


@needs_powershell
def test_non_ascii_output_is_intact(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)

    result = _ps()("'h\u00e9llo \u2713'")

    assert "h\u00e9llo \u2713" in result


@needs_powershell
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ("exit 7", "[exit code: 7]"),
        ("Get-Item -LiteralPath 'Z:/definitely/not/here'", "[exit code: 1]"),
        ("throw 'boom'", "[exit code: 1]"),
        ("'clean'", None),
        # Strict mode and Stop leak into the wrapper's scope (dot-sourced);
        # a clean script must still read as clean.
        ("Set-StrictMode -Version Latest\n$ErrorActionPreference = 'Stop'\n'hi'", None),
        (
            "Set-StrictMode -Version Latest\n$ErrorActionPreference = 'Stop'\n"
            "Get-Item -LiteralPath 'Z:/definitely/not/here'\n'never'",
            "[exit code: 1]",
        ),
        ("using namespace System.Text\n[StringBuilder]::new('sb').ToString()", None),
        ("param([string]$Name = 'dflt')\n\"name=$Name\"", None),
        ("'r'\nreturn\n'never'", None),
        ("begin { $n = 0 }\nprocess { $n++ }\nend { \"n=$n\" }", None),
    ],
)
def test_exit_code_is_the_last_statements(tmp_path, monkeypatch, script, expected):
    _project_root(tmp_path, monkeypatch)

    result = _ps()(script)

    if expected is None:
        assert "[exit code" not in result
    else:
        assert expected in result


@needs_powershell
@windows_only
def test_native_exit_code_passes_through(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)

    assert "[exit code: 3]" in _ps()("cmd /c exit 3")
    # The last native failure stays the exit code through later cmdlets
    # (PowerShell itself would exit 0), matching Claude Code's own tool...
    assert "[exit code: 3]" in _ps()("cmd /c exit 3\n'after'")
    # ...until a later native program succeeds.
    assert "[exit code" not in _ps()("cmd /c exit 3\ncmd /c exit 0")
    # A top-level return still reaches the exit-code mapping.
    assert "[exit code: 3]" in _ps()("cmd /c exit 3\nreturn")
    # A handled native code can be cleared by the script itself.
    assert "[exit code" not in _ps()("cmd /c exit 1\n$global:LASTEXITCODE = 0")
    # A failed cmdlet followed by success is a success.
    assert "[exit code" not in _ps()("Get-Item -LiteralPath 'Z:/not/here'\n'after'")


@needs_powershell
def test_progress_and_colour_codes_never_reach_the_output(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)

    result = _ps()(
        "Write-Progress -Activity busy -PercentComplete 50\n"
        "Write-Error 'visible error'\n"
        "'done'"
    )

    assert "done" in result
    assert "visible error" in result
    assert "CLIXML" not in result
    assert "\x1b" not in result


# --- 6. tree kill on Windows (both tools) ---


@needs_powershell
def test_error_line_numbers_are_the_agents_own(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)

    result = _ps()("'one'\n'two'\nGet-Item -LiteralPath 'Z:/line3'")

    assert re.search(r"\.ps1:3\b", result), result


@needs_powershell
@windows_only
def test_foreground_runs_never_change_the_backends_console_code_page(
    tmp_path, monkeypatch
):
    import ctypes

    _project_root(tmp_path, monkeypatch)
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    before = kernel32.GetConsoleOutputCP()

    _ps()("'x'")
    _bash()("echo x")

    assert kernel32.GetConsoleOutputCP() == before


def _grandchild_script() -> str:
    # A child that starts a long-lived grandchild, prints its pid, then waits.
    return (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        "print('GRANDPID=%d' % p.pid, flush=True); time.sleep(60)"
    )


@windows_only
@needs_powershell
def test_powershell_timeout_kills_the_whole_tree(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)

    result = _ps()(f'& "{sys.executable}" -c "{_grandchild_script()}"', timeout_seconds=3)

    assert "timed out" in result
    match = re.search(r"GRANDPID=(\d+)", result)
    assert match is not None
    _wait_until(lambda: not _windows_pid_alive(int(match.group(1))))


@windows_only
def test_bash_timeout_kills_the_whole_tree_on_windows(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)

    result = _bash()(f'"{sys.executable}" -c "{_grandchild_script()}"', timeout_seconds=3)

    assert "timed out" in result
    match = re.search(r"GRANDPID=(\d+)", result)
    assert match is not None
    _wait_until(lambda: not _windows_pid_alive(int(match.group(1))))


# --- 7. background jobs ---


@needs_powershell
def test_background_job_is_labelled_powershell_and_captures_output(tmp_path, monkeypatch):
    _project_root(tmp_path, monkeypatch)
    submitted: list[bg.BackgroundJobRecord] = []
    monkeypatch.setattr(bg, "_submit_completion_prompt", submitted.append)

    result = _ps()(
        "'bg-line-one'\n'bg-line-two'\nexit 4",
        run_in_background=True,
        config=_config(),
    )
    match = re.search(r"job_id: ([0-9a-f]+)", result)
    assert match is not None, result
    record = bg.get_registry().get(match.group(1))
    assert record is not None
    try:
        assert record.shell == "powershell"
        _wait_until(lambda: bool(submitted), timeout=30.0)
        completed = submitted[0]
        assert completed.exit_code == 4
        output = Path(completed.stdout_path).read_text(encoding="utf-8")
        assert "bg-line-one" in output and "bg-line-two" in output
        prompt = bg.build_completion_prompt(completed)
        assert prompt.startswith("[Background powershell job")
        # The watcher removed the temp script once the job exited.
        assert record.script_path
        _wait_until(lambda: not os.path.exists(record.script_path))
    finally:
        bg.cleanup_output_files(record.stdout_path, record.stderr_path)


# --- 8. guard wiring ---


def test_guard_blocks_before_anything_is_written_or_run(tmp_path, monkeypatch, scratch_temp):
    _project_root(tmp_path, monkeypatch)

    def _fail_popen(*args, **kwargs):
        raise AssertionError("a blocked script must not run")

    monkeypatch.setattr("nymeria.tools.bash.subprocess.Popen", _fail_popen)

    result = _ps()("Format-Volume -DriveLetter D")

    assert result.startswith("[Blocked]")
    assert not list(scratch_temp.iterdir())


# --- 9. registration ---


def test_registered_as_moderate_catalog_tool():
    import nymeria.tools as tools
    from nymeria.tools.metadata import SecurityLevel, get_tool_metadata

    assert "powershell_execute" in tools.CATALOG_TOOLS
    assert "powershell_execute" not in tools.seed_tool_names()
    metadata = get_tool_metadata("powershell_execute")
    assert metadata is not None
    assert metadata.security_level == SecurityLevel.MODERATE


@pytest.mark.parametrize(("platform", "included"), [("win32", True), ("linux", False)])
def test_fresh_defaults_include_it_only_on_windows(monkeypatch, platform, included):
    import nymeria.tools as tools

    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform=platform))

    assert ("powershell_execute" in tools.fresh_default_thread_tool_names()) is included


@pytest.mark.parametrize(
    ("hosting", "included"), [(None, True), ("local", True), ("docker", False)]
)
def test_init_wizard_seeds_it_on_windows_except_inside_docker(
    monkeypatch, hosting, included
):
    import nymeria.tools as tools
    from nymeria.onboarding import HostingOption
    from nymeria.setup.state import WizardState
    from nymeria.setup.tool_seed import default_thread_tools_for_state

    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform="win32"))
    state = WizardState()
    if hosting is not None:
        state.hosting = HostingOption(hosting)

    names = default_thread_tools_for_state(state)

    assert ("powershell_execute" in names) is included


@pytest.mark.parametrize(("on_disk", "kept"), [(True, True), (False, False)])
def test_reconfigure_keeps_the_profiles_platform_tool_decision(monkeypatch, on_disk, kept):
    # A reconfigure must neither re-add a platform tool the operator removed
    # nor list it as a user-added tool (which would carry it into Docker).
    import nymeria.tools as tools
    from nymeria.setup.hydrate import _apply_tool_picks
    from nymeria.setup.state import WizardState
    from nymeria.setup.tool_seed import default_thread_tools_for_state

    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform="win32"))
    profile = tools.core_seed_tool_names() + ["web_search_ddgs", "fetch_url_nymeria"]
    if on_disk:
        profile.append("powershell_execute")
    state = WizardState()

    _apply_tool_picks(state, profile)

    assert "powershell_execute" not in (state.unmanaged_tools or [])
    assert ("powershell_execute" in default_thread_tools_for_state(state)) is kept


def test_docker_carrier_never_carries_a_windows_hosts_platform_tools(monkeypatch):
    import nymeria.tools as tools
    from nymeria.config.init_seed_env import INIT_DEFAULT_THREAD_TOOLS_ENV
    from nymeria.onboarding import HostingOption
    from nymeria.setup.state import WizardState
    from nymeria.setup.tool_seed import docker_init_seed_env

    monkeypatch.setattr(tools, "sys", SimpleNamespace(platform="win32"))
    state = WizardState()
    state.hosting = HostingOption.DOCKER

    # No picks: nothing differs from the container's own first-boot default.
    assert INIT_DEFAULT_THREAD_TOOLS_ENV not in docker_init_seed_env(state)


def test_dream_agent_cannot_use_it():
    from nymeria.core.dreaming.invoke import DEFAULT_DREAM_DISABLED_CORE_TOOLS

    assert "powershell_execute" in DEFAULT_DREAM_DISABLED_CORE_TOOLS


# --- 13. runtime context ---


def test_description_names_the_interpreter_in_use(monkeypatch):
    from nymeria.tools import execution_environment as ee
    from nymeria.tools import powershell as ps

    monkeypatch.setattr(ps.shutil, "which", _fake_which({"pwsh": "C:/PS/7/pwsh.exe"}))
    monkeypatch.setattr(ps, "powershell_version_label", lambda exe: "pwsh 7.6.0")
    env = ee.ExecutionEnvironment(
        platform_label="Windows 11",
        default_cwd="C:\\repo",
        process_cwd="C:\\repo",
        shell_executable="cmd.exe",
        available_shells=("pwsh", "cmd"),
        in_container=False,
        path_separator="\\",
    )

    ee.configure_environment_aware_tool_descriptions([powershell_execute], env)

    description = powershell_execute.description or ""
    assert "Interpreter: pwsh 7.6.0 (C:/PS/7/pwsh.exe)" in description
    assert "Default cwd when working_directory is omitted: C:\\repo" in description


def test_description_says_when_no_interpreter_exists(monkeypatch):
    from nymeria.tools import execution_environment as ee
    from nymeria.tools import powershell as ps

    monkeypatch.setattr(ps.shutil, "which", _fake_which({}))
    env = ee.ExecutionEnvironment(
        platform_label="Linux 6",
        default_cwd="/repo",
        process_cwd="/repo",
        shell_executable="/bin/sh",
        available_shells=("sh",),
        in_container=False,
        path_separator="/",
    )

    ee.configure_environment_aware_tool_descriptions([powershell_execute], env)

    assert "Interpreter: none found" in (powershell_execute.description or "")


@pytest.mark.parametrize(
    ("path", "label"),
    [
        ("C:\\Windows\\System32\\bash.exe", "bash (WSL launcher)"),
        (
            "C:\\Users\\me\\AppData\\Local\\Microsoft\\WindowsApps\\bash.exe",
            "bash (WSL launcher)",
        ),
        (
            "C:\\Program Files\\Git\\bin\\bash.exe",
            "bash (Git Bash, C:\\Program Files\\Git\\bin\\bash.exe)",
        ),
    ],
)
def test_windows_bash_is_labelled_by_what_it_is(monkeypatch, path, label):
    from nymeria.tools import execution_environment as ee

    monkeypatch.setattr(ee, "os", SimpleNamespace(name="nt", environ={}, path=os.path))

    assert ee._shell_label("bash", path) == label


def test_git_bash_off_path_is_listed_by_full_path(tmp_path, monkeypatch):
    from nymeria.tools import execution_environment as ee

    git_bash = tmp_path / "Git" / "bin" / "bash.exe"
    git_bash.parent.mkdir(parents=True)
    git_bash.write_bytes(b"")
    monkeypatch.setattr(
        ee, "os", SimpleNamespace(name="nt", environ={"ProgramFiles": str(tmp_path)}, path=os.path)
    )
    monkeypatch.setattr(
        ee.shutil,
        "which",
        _fake_which({"bash": "C:\\Windows\\System32\\bash.exe", "cmd": "C:\\cmd.exe"}),
    )

    shells = ee._detect_shells()

    assert "bash (WSL launcher)" in shells
    assert f"Git Bash ({git_bash})" in shells
