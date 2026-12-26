"""``install.sh --nym`` and ``install.ps1 -Nym``: the terminal client's install route.

The real scripts run; only the network is a stand-in (a ``curl`` on PATH that
copies files, two shadowed cmdlets on Windows). HOME and USERPROFILE point at a
temporary directory, so nothing on the machine is touched.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RELEASES = "https://github.com/ManningAskew7/NymeriaOS/releases/download"
LINUX = "nym-x86_64-unknown-linux-musl.tar.gz"

needs_sh = pytest.mark.skipif(sys.platform == "win32", reason="install.sh is for Linux and macOS")
needs_windows = pytest.mark.skipif(sys.platform != "win32", reason="install.ps1 is for Windows")

_TOOLS = (
    "sh awk basename cat chmod cp env gzip head ls mkdir mktemp mv rm sed tar tr sha256sum shasum".split()
)


def _releases(*releases: tuple[str, list[str]]) -> str:
    """GitHub's answer, newest release first, cut to what the scripts read."""
    return json.dumps(
        [
            {
                "tag_name": tag,
                "prerelease": True,
                "assets": [
                    {"name": name, "browser_download_url": f"{RELEASES}/{tag}/{name}"}
                    for name in names
                ],
            }
            for tag, names in releases
        ]
    )


def _tar(program: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, text in (("nym", program), ("LICENSE", "terms")):
            info = tarfile.TarInfo(name)
            info.size = len(text.encode())
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(text.encode()))
    return buffer.getvalue()


@dataclass
class Machine:
    """A bare Linux machine: a few tools on PATH, a stand-in network, a home."""

    root: Path
    system: str = "Linux"
    arch: str = "x86_64"

    @property
    def web(self) -> Path:
        return self.root / "web"

    @property
    def tools(self) -> Path:
        return self.root / "tools"

    @property
    def nym(self) -> Path:
        return self.root / "home" / ".local" / "bin" / "nym"

    def set_up(self) -> Machine:
        for directory in (self.web, self.tools, self.root / "home"):
            directory.mkdir()
        for tool in _TOOLS:
            found = shutil.which(tool)
            if found:
                (self.tools / tool).symlink_to(found)
        # A url is a file named after it; anything else is a 404.
        self._script(
            "curl",
            'echo "$2" >> "$WEB/asked"\n'
            'file="$WEB/$(echo "${2#https://}" | tr "/?" "__")"\n'
            '[ -f "$file" ] || exit 22\n'
            'cp "$file" "$4"\n',
        )
        for never in ("uv", "nymeria", "docker", "git"):
            self._script(never, f'echo {never} >> "$WEB/ran"\n')
        return self

    def _script(self, name: str, body: str) -> None:
        path = self.tools / name
        path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        path.chmod(0o755)

    def serve(self, url: str, content: bytes) -> None:
        name = url.removeprefix("https://").replace("/", "_").replace("?", "_")
        (self.web / name).write_bytes(content)

    def list_releases(self, *releases: tuple[str, list[str]], text: str | None = None) -> None:
        self.serve(
            "https://api.github.com/repos/ManningAskew7/NymeriaOS/releases?per_page=20",
            (text or _releases(*releases)).encode(),
        )

    def release(self, tag: str, archive: str, content: bytes, digest: str | None = None) -> None:
        digest = digest or hashlib.sha256(content).hexdigest()
        self.serve(f"{RELEASES}/{tag}/{archive}", content)
        self.serve(f"{RELEASES}/{tag}/{archive}.sha256", f"{digest}  {archive}\n".encode())

    def install(self, *args: str, path: str = "") -> subprocess.CompletedProcess[str]:
        self._script("uname", f'case "$1" in -s) echo {self.system};; -m) echo {self.arch};; *) echo {self.system} {self.arch};; esac\n')
        return subprocess.run(
            [str(self.tools / "sh"), str(ROOT / "install.sh"), *args],
            env={
                "PATH": f"{path}{self.tools}",
                "HOME": str(self.root / "home"),
                "TMPDIR": str(self.root),
                "WEB": str(self.web),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def asked(self) -> list[str]:
        log = self.web / "asked"
        return log.read_text(encoding="utf-8").split() if log.exists() else []

    def ran(self) -> str:
        log = self.web / "ran"
        return log.read_text(encoding="utf-8") if log.exists() else ""


@pytest.fixture
def machine(tmp_path: Path) -> Machine:
    return Machine(tmp_path).set_up()


NEW = '#!/bin/sh\necho "nym 0.2.0-beta.9"\n'
OLD = '#!/bin/sh\necho "nym 0.2.0-beta.8"\n'


@needs_sh
def test_nym_installs_only_the_terminal_client(machine: Machine) -> None:
    machine.list_releases(("v0.2.0-beta.9", ["nymeriaos-0.2.0b9.whl", LINUX, f"{LINUX}.sha256"]))
    machine.release("v0.2.0-beta.9", LINUX, _tar(NEW))

    done = machine.install("--nym")

    assert done.returncode == 0, done.stderr
    assert machine.nym.read_text(encoding="utf-8") == NEW
    assert os.access(machine.nym, os.X_OK)
    assert "Installed nym 0.2.0-beta.9" in done.stdout
    assert "not on your PATH" in done.stderr
    assert machine.ran() == "", "no uv, no wizard, no Docker"
    # Nothing is left behind: no staged copy, no work directory.
    assert [p.name for p in machine.nym.parent.iterdir()] == ["nym"]
    assert {p.name for p in machine.root.iterdir()} == {"web", "tools", "home"}


@needs_sh
@pytest.mark.parametrize("compact", [True, False])
def test_the_newest_release_that_has_the_file_is_used(machine: Machine, compact: bool) -> None:
    # A release cut without the client (or still building) is passed over, and
    # an older one that has it is not reached. GitHub indents for some clients.
    text = _releases(
        ("v0.2.0-beta.10", ["nymeriaos-0.2.0b10.whl"]),
        ("v0.2.0-beta.9", [f"{LINUX}.sha256", LINUX]),
        ("v0.2.0-beta.8", [LINUX]),
    )
    if not compact:
        text = json.dumps(json.loads(text), indent=2)
    machine.list_releases(text=text)
    machine.release("v0.2.0-beta.9", LINUX, _tar(NEW))

    done = machine.install("--nym", path=f"{machine.nym.parent}:")

    assert done.returncode == 0, done.stderr
    assert machine.asked()[1:] == [
        f"{RELEASES}/v0.2.0-beta.9/{LINUX}",
        f"{RELEASES}/v0.2.0-beta.9/{LINUX}.sha256",
    ]
    assert "PATH" not in done.stderr


@needs_sh
@pytest.mark.parametrize(
    ("system", "arch", "archive"),
    [
        ("Linux", "aarch64", "nym-aarch64-unknown-linux-musl.tar.gz"),
        ("Darwin", "arm64", "nym-aarch64-apple-darwin.tar.gz"),
        ("Darwin", "x86_64", "nym-x86_64-apple-darwin.tar.gz"),
    ],
)
def test_each_machine_gets_its_own_build(
    machine: Machine, system: str, arch: str, archive: str
) -> None:
    machine.system, machine.arch = system, arch
    machine.list_releases(("v1", [LINUX, archive]))
    machine.release("v1", archive, _tar(NEW))
    done = machine.install("--nym")
    assert done.returncode == 0, done.stderr
    assert machine.asked()[1] == f"{RELEASES}/v1/{archive}"


def _with_an_old_nym(machine: Machine) -> None:
    machine.nym.parent.mkdir(parents=True)
    machine.nym.write_text(OLD, encoding="utf-8")
    machine.nym.chmod(0o755)


@needs_sh
def test_an_update_replaces_the_old_one(machine: Machine) -> None:
    _with_an_old_nym(machine)
    machine.list_releases(("v1", [LINUX]))
    machine.release("v1", LINUX, _tar(NEW))
    assert machine.install("--nym").returncode == 0
    assert machine.nym.read_text(encoding="utf-8") == NEW


@needs_sh
@pytest.mark.parametrize("case", ["wrong digest", "empty digest", "broken tool", "no tool", "does not run"])
def test_a_download_that_cannot_be_trusted_changes_nothing(machine: Machine, case: str) -> None:
    _with_an_old_nym(machine)
    content = _tar("#!/bin/sh\nexit 1\n" if case == "does not run" else NEW)
    machine.list_releases(("v1", [LINUX]))
    machine.release("v1", LINUX, content, digest="0" * 64 if case == "wrong digest" else None)
    if case == "broken tool":  # it prints nothing, and neither does the server
        for tool in ("sha256sum", "shasum"):
            (machine.tools / tool).unlink(missing_ok=True)
        machine._script("sha256sum", "exit 1\n")
    if case in ("empty digest", "broken tool"):
        machine.serve(f"{RELEASES}/v1/{LINUX}.sha256", b"\n")
    if case == "no tool":
        for tool in ("sha256sum", "shasum"):
            (machine.tools / tool).unlink(missing_ok=True)

    done = machine.install("--nym")

    assert done.returncode != 0
    expected = {
        "wrong digest": "does not match its SHA-256",
        "empty digest": "the published checksum is empty",
        "broken tool": "the published checksum is empty",
        "no tool": "Cannot verify the download",
        "does not run": "does not run on this machine",
    }[case]
    assert expected in done.stderr
    assert machine.nym.read_text(encoding="utf-8") == OLD
    assert [p.name for p in machine.nym.parent.iterdir()] == ["nym"]


@needs_sh
def test_a_machine_or_a_release_without_a_build_says_where_to_look(machine: Machine) -> None:
    machine.list_releases(("v1", ["nymeriaos.whl"]))
    done = machine.install("--nym")
    assert done.returncode != 0 and f"no recent release has {LINUX}" in done.stderr
    assert "NymeriaOS/releases" in done.stderr

    machine.arch = "riscv64"
    done = machine.install("--nym")
    assert done.returncode != 0 and "no ready-made nym for this machine (Linux riscv64)" in done.stderr
    assert "nymeria-cli" in done.stderr
    assert not machine.nym.exists()


@needs_sh
def test_without_the_flag_the_client_is_only_mentioned(machine: Machine) -> None:
    done = machine.install("--slim", "--non-interactive")
    assert done.returncode == 0, done.stderr
    assert machine.asked() == [] and not machine.nym.exists()
    assert "uv" in machine.ran()
    assert "sh -s -- --nym" in done.stdout


# --- Windows -----------------------------------------------------------------

WINDOWS = "nym-x86_64-pc-windows-msvc.zip"

# Runs the script itself with two cmdlets shadowed, and with the one function
# that writes the user's PATH replaced.
_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$text = Get-Content -Raw -Path $env:INSTALLER
$ast = [Management.Automation.Language.Parser]::ParseInput($text, [ref]$null, [ref]$null)
$path = $ast.Find({ param($n) $n -is [Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Add-ToUserPath' }, $true)
$text = $text.Replace($path.Extent.Text, 'function Add-ToUserPath { param([string]$Directory) Write-Host "PATH+ $Directory" }')
function Invoke-RestMethod { param($Uri, [switch]$UseBasicParsing) Get-Content -Raw "$env:WEB\releases.json" | ConvertFrom-Json }
function Invoke-WebRequest { param($Uri, $OutFile, [switch]$UseBasicParsing)
    Add-Content "$env:WEB\asked" $Uri
    Copy-Item "$env:WEB\$(Split-Path $Uri -Leaf)" $OutFile }
function uv { Add-Content "$env:WEB\ran" 'uv' }
& ([scriptblock]::Create($text)) -Nym
"""


def _windows_install(shell: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    # Python upper-cases names on Windows. A PowerShell 7 module path makes
    # Windows PowerShell lose its own commands; a user's own window has neither.
    dropped = {"PSMODULEPATH", "PROCESSOR_ARCHITEW6432"}
    env = {
        **{name: value for name, value in os.environ.items() if name.upper() not in dropped},
        "INSTALLER": str(ROOT / "install.ps1"),
        "WEB": str(tmp_path / "web"),
        "USERPROFILE": str(tmp_path / "home"),
        "TEMP": str(tmp_path / "temp"),
        "TMP": str(tmp_path / "temp"),
        "PROCESSOR_ARCHITECTURE": "AMD64",
    }
    harness = tmp_path / "harness.ps1"
    harness.write_text(_HARNESS, encoding="utf-8")
    return subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(harness)],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )


@needs_windows
@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
@pytest.mark.parametrize("case", ["good", "wrong digest", "does not run", "nym is open"])
def test_the_windows_installer_checks_then_installs(shell: str, case: str, tmp_path: Path) -> None:
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    for name in ("web", "home", "temp"):
        (tmp_path / name).mkdir()
    # Stand-ins: tar answers `--version` and exits 0; hostname refuses it.
    system = Path(os.environ["SystemRoot"]) / "System32"
    program = (system / ("hostname.exe" if case == "does not run" else "tar.exe")).read_bytes()
    archive = tmp_path / "web" / WINDOWS
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("nym.exe", program)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest() if case != "wrong digest" else "0" * 64
    (tmp_path / "web" / f"{WINDOWS}.sha256").write_text(f"{digest} *{WINDOWS}\n", encoding="utf-8")
    (tmp_path / "web" / "releases.json").write_text(
        _releases(("v2", ["nymeriaos.whl"]), ("v1", [WINDOWS]), ("v0", [WINDOWS])), encoding="utf-8"
    )

    installed = tmp_path / "home" / ".local" / "bin" / "nym.exe"
    old = (system / "ping.exe").read_bytes()
    running = None
    if case != "good":
        installed.parent.mkdir(parents=True)
        installed.write_bytes(old)
    if case == "nym is open":
        running = subprocess.Popen(
            [str(installed), "-n", "100", "127.0.0.1"], stdout=subprocess.DEVNULL
        )
    try:
        done = _windows_install(shell, tmp_path)
    finally:
        if running:
            running.kill()
            running.wait()

    assert not (tmp_path / "web" / "ran").exists(), "nothing but the client"
    assert list((tmp_path / "temp").glob("nym-install-*")) == []
    assert [p.name for p in installed.parent.iterdir()] == ["nym.exe"]
    if case == "good":
        assert done.returncode == 0, done.stdout + done.stderr
        assert installed.read_bytes() == program
        assert f"PATH+ {installed.parent}" in done.stdout
        assert (tmp_path / "web" / "asked").read_text(encoding="utf-8").split() == [
            f"{RELEASES}/v1/{WINDOWS}",
            f"{RELEASES}/v1/{WINDOWS}.sha256",
        ]
    else:
        assert done.returncode != 0
        expected = {
            "wrong digest": "does not match its SHA-256",
            "does not run": "does not run on this machine",
            "nym is open": "Close every running nym",
        }[case]
        assert expected in done.stdout
        assert installed.read_bytes() == old
