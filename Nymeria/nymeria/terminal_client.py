"""Where users get ``nym``, the terminal client (repo-root ``nymeria-cli/``).

It is a program of its own, not part of this package: the install scripts
fetch it. Standard library only, because the retired Python client's startup
imports this.
"""

from __future__ import annotations

import shutil
import sys


def nym_install_command() -> str:
    """The one command that installs or updates ``nym`` on this platform.

    On Windows it is PowerShell's: say so beside it (``nym_install_shell``),
    because ``cmd.exe`` refuses it.
    """
    if sys.platform == "win32":
        return "& ([scriptblock]::Create((irm https://nymeriaos.com/install.ps1))) -Nym"
    return "curl -fsSL https://nymeriaos.com/install.sh | sh -s -- --nym"


def nym_install_shell() -> str:
    """Words for the shell that command needs, or nothing."""
    return " in PowerShell" if sys.platform == "win32" else ""


def nym_is_installed() -> bool:
    return shutil.which("nym") is not None
