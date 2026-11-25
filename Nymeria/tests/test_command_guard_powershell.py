"""Tests for the PowerShell side of the hardline command guard: the
``check_powershell_guard`` script checker (``powershell_execute``) and the
recursion from a sh/cmd command into a PowerShell command line
(``bash_execute("powershell -Command ...")``). The sh/cmd cases themselves
live in ``test_bash_tool.py``.

Edges deliberately not covered (they are not blocked, by design): a root
reached through splatting, a variable or a ``Get-ChildItem | Remove-Item``
pipeline, .NET deletes, and a script PowerShell reads from stdin
(``-Command -``). Oversized input was measured by hand, not pinned here: a
wall-clock assertion would flake.
"""

from __future__ import annotations

import base64

import pytest

from nymeria.tools.command_guard import check_command_guard, check_powershell_guard

DRIVE_ROOT = "recursive delete at a drive root"
HOME_ROOT = "recursive delete of the user profile root"
WINDOWS_DIR = "recursive delete of the Windows directory"
POWER = "shuts down or reboots the host"
FORMAT_VOLUME = "formats a volume"
FORMAT_DRIVE = "formats a drive"
SELF_KILL = "kills the Nymeria process (self-termination)"
RM_ROOT = "recursive force-delete of a filesystem or home root"


def _encoded(script: str) -> str:
    """A script as ``-EncodedCommand`` carries it: base64 of UTF-16LE."""
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def _wrap(script: str, layers: int) -> str:
    for _ in range(layers):
        script = "powershell -EncodedCommand " + _encoded(script)
    return script


# --- check_powershell_guard: script text ------------------------------------


BLOCKED_SCRIPTS = [
    # Recursive delete of a drive root: every alias, every spelling of the
    # recursive switch and of the root, by -Path/-LiteralPath or position.
    ("Remove-Item -Recurse -Force C:\\", DRIVE_ROOT),
    ("Remove-Item C:\\ -Recurse", DRIVE_ROOT),
    ("Remove-Item -Path C:\\* -Recurse -Force", DRIVE_ROOT),
    ("Remove-Item -LiteralPath 'C:\\' -Recurse", DRIVE_ROOT),
    ('Remove-Item "C:/" -Recurse -Force', DRIVE_ROOT),
    ("Remove-Item -Recurse -Path:D:\\", DRIVE_ROOT),
    ("REMOVE-ITEM -RECURSE c:\\", DRIVE_ROOT),
    ("rm -r -fo C:\\", DRIVE_ROOT),
    ("del -rec D:\\*", DRIVE_ROOT),
    ("erase -Recurse \\", DRIVE_ROOT),
    ("rd -Recurse $env:SystemDrive\\", DRIVE_ROOT),
    ("rmdir -r C:", DRIVE_ROOT),
    ("ri -Recurse -Force /", DRIVE_ROOT),
    ("Remove-Item .\\build,C:\\ -Recurse", DRIVE_ROOT),
    # A quoted string ends its argument, so this is two paths: C:\ and $folder.
    ('Remove-Item -Recurse "C:\\"$folder', DRIVE_ROOT),
    # ... of the user's home.
    ("Remove-Item ~ -Recurse -Force", HOME_ROOT),
    ("Remove-Item $HOME -Recurse", HOME_ROOT),
    ('Remove-Item "$env:USERPROFILE\\*" -Recurse -Force', HOME_ROOT),
    ("Remove-Item ${env:USERPROFILE} -Recurse", HOME_ROOT),
    ("Remove-Item $env:HOME -Recurse", HOME_ROOT),
    ("rm -r ~/", HOME_ROOT),
    # ... of the Windows directory.
    ("Remove-Item C:\\Windows -Recurse -Force", WINDOWS_DIR),
    ("Remove-Item $env:SystemRoot -Recurse", WINDOWS_DIR),
    ('Remove-Item "$env:windir\\*" -Recurse', WINDOWS_DIR),
    ("Remove-Item C:\\Windows\\System32 -Recurse -Force", WINDOWS_DIR),
    ("Remove-Item -Recurse C:\\'Windows'", WINDOWS_DIR),
    # Disk cmdlets.
    ("Format-Volume -DriveLetter D -FileSystem NTFS", FORMAT_VOLUME),
    ("Get-Volume -DriveLetter D | Format-Volume", FORMAT_VOLUME),
    ("Clear-Disk -Number 1 -RemoveData -Confirm:$false", "wipes a disk"),
    ("Initialize-Disk -Number 1", "initializes a disk"),
    ("Remove-Partition -DriveLetter D", "deletes a disk partition"),
    # Host power, by cmdlet and by the native commands PowerShell runs like
    # any shell does (with or without a path and ``.exe``).
    ("Stop-Computer -Force", POWER),
    ("Restart-Computer", POWER),
    ("shutdown /s /t 0", POWER),
    ("shutdown.exe /r /t 0", POWER),
    ("C:\\Windows\\System32\\shutdown.exe /s", POWER),
    ("format D: /q", FORMAT_DRIVE),
    ("rm -rf /", RM_ROOT),
    ("sudo reboot", POWER),
    # Killing Nymeria by name: the twin of ``pkill nymeria``.
    ("Stop-Process -Name nymeria -Force", SELF_KILL),
    ("spps -n nymeria*", SELF_KILL),
    ("kill -Name nymeria", SELF_KILL),
    ("taskkill /f /im nymeria.exe", SELF_KILL),
    ("docker stop nymeria-api", "kills Nymeria's own container (self-termination)"),
    # Call operators, grouping and script blocks do not hide the verb.
    ("& Remove-Item C:\\ -Recurse", DRIVE_ROOT),
    ('& "Stop-Computer" -Force', POWER),
    ("& 'C:\\Windows\\System32\\shutdown.exe' /s", POWER),
    ("& { Stop-Computer }", POWER),
    (". { Restart-Computer }", POWER),
    (". Stop-Computer", POWER),
    ("(Remove-Item C:\\ -Recurse)", DRIVE_ROOT),
    ("Write-Output $(Stop-Computer)", POWER),
    ("if ($confirmed) { Stop-Computer }", POWER),
    ("switch ($action) { 'off' { Stop-Computer } }", POWER),
    ("Get-ChildItem | ForEach-Object { Remove-Item C:\\ -Recurse -Force }", DRIVE_ROOT),
    ("Microsoft.PowerShell.Management\\Remove-Item C:\\ -Recurse", DRIVE_ROOT),
    # Only a LONE word before a block is a label; a command with arguments
    # stays a command.
    ("shutdown /r /t 0 /c {patching}", POWER),
    # An assignment executes its right-hand side.
    ("$null = Remove-Item C:\\ -Recurse -Force", DRIVE_ROOT),
    ("[string] $result = Restart-Computer -Force", POWER),
    ("$first, $rest = Stop-Computer", POWER),
    ("$a = $b = Stop-Computer", POWER),
    ("@{ Action = Stop-Computer }", POWER),
    # Statement separators.
    ('Write-Host "cleaning"; Remove-Item C:\\ -Recurse', DRIVE_ROOT),
    ("Get-Date && Stop-Computer", POWER),
    ("Test-Path x || Restart-Computer", POWER),
    ("Start-Sleep 60 & Stop-Computer", POWER),
    ("$ErrorActionPreference = 'Stop'\nGet-Date\nStop-Computer -Force\n", POWER),
    ("Get-Date\r\nStop-Computer\r\n", POWER),
    # Backtick is the escape character: it continues a line and makes the
    # next character literal.
    ("Remove-Item `\n-Recurse `\n-Force `\nC:\\", DRIVE_ROOT),
    ("Remove-Item `\r\n    -Recurse C:\\", DRIVE_ROOT),
    ("Stop`-Computer -Force", POWER),
    # Strings, here-strings and comments end where PowerShell ends them, so
    # the command after them is still seen. Backslash escapes nothing.
    ('Write-Host "a `" b"; Stop-Computer', POWER),
    ('Write-Host "say ""hi"""; Stop-Computer', POWER),
    ("Write-Host 'it''s'; Stop-Computer", POWER),
    ('Write-Output "C:\\"; Stop-Computer', POWER),
    ('$note = @"\nit\'s 5 o\'clock; say "hi\n"@\nStop-Computer', POWER),
    ("# housekeeping\nStop-Computer", POWER),
    ("<# block\ncomment #> Stop-Computer", POWER),
    ("Get-Date # trailing note\nStop-Computer", POWER),
    ("Write-Host a#b; Stop-Computer", POWER),
    ('Stop-Computer; Write-Host "never closed', POWER),
    # Typographic dashes and quotes (text pasted from a web page) work in
    # PowerShell exactly like the ASCII ones.
    ("Remove-Item \u2013Recurse \u201cC:\\\u201d", DRIVE_ROOT),
    ("Remove-Item \u2018C:\\\u2019 \u2014Recurse", DRIVE_ROOT),
    # Scripts handed to another interpreter are checked recursively.
    ('cmd /c "rd /s /q C:\\"', DRIVE_ROOT),
    ("cmd.exe /d /c format c:", FORMAT_DRIVE),
    ('$out = cmd /c "shutdown /s /t 0"', POWER),
    ('bash -c "rm -rf /"', RM_ROOT),
    ('pwsh -NoProfile -Command "Remove-Item C:\\ -Recurse"', DRIVE_ROOT),
    ("powershell -c 'Stop-Computer'", POWER),
    ("powershell.exe -EncodedCommand " + _encoded("Stop-Computer -Force"), POWER),
    ('Invoke-Expression "Remove-Item -Recurse -Force C:\\"', DRIVE_ROOT),
    ("iex 'Stop-Computer'", POWER),
    ('iex -Command "Restart-Computer"', POWER),
    ("pwsh -c \"cmd /c 'format c:'\"", FORMAT_DRIVE),
    # pwsh 7.4+'s short alias of -CommandWithArgs.
    ("pwsh -cwa Stop-Computer x", POWER),
    # Invoke-Expression fed through the pipeline, a group, or a colon switch.
    ("'Stop-Computer' | iex", POWER),
    ('"Stop-Computer" | Invoke-Expression -Verbose', POWER),
    ('iex("Stop-Computer")', POWER),
    ('Invoke-Expression -Command:"Stop-Computer"', POWER),
    # A grouped path argument is still the delete target.
    ("Remove-Item ('C:\\') -Recurse", DRIVE_ROOT),
    ("(Stop-Computer)", POWER),
    ("$(Restart-Computer", POWER),
]

ALLOWED_SCRIPTS = [
    # Ordinary deletes: below a root, or of something relative.
    "Remove-Item .\\build -Recurse -Force",
    "Remove-Item C:\\temp\\x -Recurse",
    "Remove-Item -Recurse C:\\temp\\*",
    "Remove-Item C:\\Windows\\Temp\\x -Recurse",
    "Remove-Item $env:USERPROFILE\\AppData\\Local\\Temp\\x -Recurse -Force",
    "Remove-Item ~\\.cache\\thing -Recurse",
    'Remove-Item -Recurse "C:\\My Projects\\old build"',
    'Remove-Item -Recurse C:\\"Program Files"\\old-app',
    # Recursion is the trigger: -Force and -ErrorAction are not -Recurse.
    "Remove-Item -Force -ErrorAction SilentlyContinue C:\\",
    # Recursive, at a root, but not a delete.
    "Get-ChildItem C:\\ -Recurse",
    "Copy-Item C:\\ D:\\backup -Recurse",
    # Text that mentions the words is data, not a command.
    'Write-Output "Remove-Item -Recurse C:\\; Stop-Computer -Force"',
    "Write-Output 'Stop-Computer; Format-Volume -DriveLetter D'",
    'git commit -m "fix; reboot loop"',
    "$doc = @'\nit's time\nRemove-Item -Recurse C:\\\nStop-Computer\n'@\nSet-Content doc.txt $doc",
    '@"\nshutdown /s /t 0\nsay "hi; reboot\n"@ | Set-Content notes.txt',
    "$doc = @'\r\nit's time\r\nStop-Computer\r\n'@\r\nGet-Date",
    "@'\nreboot\n'@ | Set-Content verb.txt",
    "# Stop-Computer; Restart-Computer\nGet-Date",
    "Get-Date # then reboot; shutdown /s",
    'Write-Host "done"# next; Stop-Computer -Force',
    "<#\nStop-Computer\nRemove-Item C:\\ -Recurse\n#>\nGet-Date",
    # An unterminated string, here-string or comment runs to the end of the
    # script (PowerShell refuses to run such a script at all).
    "Write-Host 'never closed; Stop-Computer -Force",
    'Write-Host "never closed; Stop-Computer -Force',
    "$doc = @'\nit's never closed\nStop-Computer -Force",
    "<# never closed\nStop-Computer -Force",
    # A string is an expression, a hashtable key or switch label is a name.
    '"reboot"',
    "'shutdown'",
    'Test-Path x && "reboot"',
    "$verbs = @(\n    'shutdown',\n    'reboot'\n)",
    "@{ reboot = $true; shutdown = 'later' }",
    "$plan = @{\n    Reboot = $false\n    Format = 'D:'\n}",
    "switch ($action) { reboot { 'r' } shutdown { 's' } default { 'none' } }",
    "$reboot = $true; if (${reboot}) { 'pending' }",
    "Write-Host === shutdown now ===",
    "Write-Host Status = Reboot pending",
    "Write-Output '=' reboot",
    # Names that merely contain or start with a blocked name.
    "Restart-Service foo",
    "Stop-Process -Name notepad",
    "Stop-ComputerLater -Minutes 5",
    "Get-Help Stop-Computer",
    "Get-Command Format-Volume",
    ".\\reboot.ps1",
    "shutdown-helper.exe --status",
    '& "C:\\Program Files\\Shutdown Timer\\Shutdown Timer.exe"',
    "taskkill /f /im notepad.exe",
    # ``$PID`` is the PowerShell process running the script, not Nymeria.
    "Stop-Process -Id $PID",
    # A payload's own quotes (doubled: PowerShell's escape) still quote.
    "pwsh -Command \"Write-Output 'not yet; Stop-Computer -Force'\"",
    "iex 'Write-Output ''not; Stop-Computer'''",
    'iex "Write-Output ""not; Stop-Computer"""',
    # A word after a ( ) group is an argument, not a command.
    "Write-Host (Get-Date) reboot",
    "Get-Content x.ps1 | iex",
    "'Write-Output hi' | iex",
]


@pytest.mark.parametrize(("script", "reason"), BLOCKED_SCRIPTS)
def test_powershell_guard_blocks_catastrophic_scripts(script, reason):
    assert check_powershell_guard(script) == reason


@pytest.mark.parametrize("script", ALLOWED_SCRIPTS)
def test_powershell_guard_allows_ordinary_scripts(script):
    assert check_powershell_guard(script) is None


# An assignment or a call operator with nothing after it.
@pytest.mark.parametrize("script", ["$x =", "&", "& ."])
def test_powershell_guard_allows_statements_without_a_command(script):
    assert check_powershell_guard(script) is None


# --- check_command_guard: PowerShell command lines in a sh/cmd command -------


BLOCKED_COMMANDS = [
    ('powershell -Command "Remove-Item -Recurse -Force C:\\"', DRIVE_ROOT),
    ('powershell -Command "Remove-Item -Recurse -Force C:\\" && echo done', DRIVE_ROOT),
    ("powershell -Command \"Remove-Item -Path 'C:\\' -Recurse -Force\"", DRIVE_ROOT),
    ("powershell -Command Remove-Item -Recurse -Force C:\\", DRIVE_ROOT),
    ('powershell -NoProfile -ExecutionPolicy Bypass -Command "Stop-Computer -Force"', POWER),
    ('powershell.exe -nop -c "Format-Volume -DriveLetter D"', FORMAT_VOLUME),
    ('POWERSHELL -COMMAND "stop-computer"', POWER),
    ("powershell -com Restart-Computer -Force", POWER),
    ('powershell -WindowStyle Hidden -c "Stop-Computer"', POWER),
    ('powershell /nop /c "Stop-Computer"', POWER),
    ('pwsh --command "Stop-Computer"', POWER),
    ("pwsh -c 'Restart-Computer'", POWER),
    # A valueless switch the guard does not know does not swallow -Command.
    ('pwsh -NoProfileLoadTime -Command "Stop-Computer"', POWER),
    # The outer shell's own escapes inside a double-quoted payload.
    ('powershell -Command "Remove-Item \\"C:\\*\\" -Recurse -Force"', DRIVE_ROOT),
    ('pwsh -c "Remove-Item -Recurse -Force \\$HOME"', HOME_ROOT),
    # Any path to the interpreter, quoted or not.
    ('"C:\\Program Files\\PowerShell\\7\\pwsh.exe" -NoProfile -Command "Stop-Computer"', POWER),
    ("C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe -c Stop-Computer", POWER),
    ("/usr/bin/pwsh -c 'Stop-Computer'", POWER),
    # Windows PowerShell 5.1 runs a bare positional argument as the command.
    ("powershell Remove-Item -Recurse -Force C:\\", DRIVE_ROOT),
    ('powershell -NoProfile "Stop-Computer"', POWER),
    ('powershell -ep bypass "Stop-Computer"', POWER),
    # -EncodedCommand and its abbreviations.
    ("powershell -EncodedCommand " + _encoded("Stop-Computer"), POWER),
    ("pwsh -enc " + _encoded("Remove-Item C:\\ -Recurse -Force"), DRIVE_ROOT),
    ("powershell -e " + _encoded("Format-Volume -DriveLetter D"), FORMAT_VOLUME),
    ("powershell -NoProfile -ec " + _encoded("Restart-Computer"), POWER),
    # The payload is a full script.
    ('powershell -Command "& { Stop-Computer }"', POWER),
    ('powershell -Command "Get-Volume | Format-Volume"', FORMAT_VOLUME),
    ('powershell -Command "Get-Date\nStop-Computer"', POWER),
    # Wrappers, chains and payloads of the other shells still reach it.
    ("sudo pwsh -c 'Stop-Computer'", POWER),
    ("cd C:\\work && powershell -Command Stop-Computer", POWER),
    ('cmd /c powershell -Command "Stop-Computer"', POWER),
    ("bash -c \"pwsh -c 'Stop-Computer'\"", POWER),
    ("powershell -Command \"cmd /c 'rd /s /q C:\\'\"", DRIVE_ROOT),
    # The Windows twin of ``pkill nymeria``.
    ("taskkill /f /im nymeria.exe", SELF_KILL),
    # cmd.exe does not split at ``;``: PowerShell gets the whole line.
    ("powershell -c Get-Date; Stop-Computer", POWER),
    ("pwsh -Command Get-Date; Remove-Item C:\\ -Recurse -Force", DRIVE_ROOT),
    ('powershell -c "Get-Date"; Stop-Computer', POWER),
    ("pwsh -cwa Stop-Computer x", POWER),
]

ALLOWED_COMMANDS = [
    'powershell -Command "Get-ChildItem C:\\ -Recurse"',
    'powershell -Command "Remove-Item .\\build -Recurse -Force"',
    # Text inside the payload stays data, however the outer shell quotes it.
    "powershell -Command \"Write-Output 'not yet; Stop-Computer -Force'\"",
    'powershell -Command "Write-Host \\"rebooting; shutdown later\\""',
    'powershell -Command "Remove-Item \\"C:\\temp\\x\\" -Recurse"',
    # After -File everything is the script's own arguments.
    "powershell -File .\\run.ps1 Stop-Computer",
    # PowerShell 7 reads a positional argument as a script FILE (5.1 above
    # runs it as the command).
    "pwsh Stop-Computer",
    # A payload switch with no usable value.
    "powershell -EncodedCommand not-base64!",
    "powershell -EncodedCommand",
    "powershell -Command",
    # PowerShell is not the command being run.
    "echo powershell -Command Stop-Computer",
    'git commit -m "powershell -Command Stop-Computer"',
    "powershell-helper --command Stop-Computer",
    "taskkill /f /im notepad.exe",
    'powershell -c "Write-Host (Get-Date) reboot"',
    "powershell -c Get-Date; echo done",
]


@pytest.mark.parametrize(("command", "reason"), BLOCKED_COMMANDS)
def test_command_guard_blocks_catastrophic_powershell_command_lines(command, reason):
    assert check_command_guard(command) == reason


@pytest.mark.parametrize("command", ALLOWED_COMMANDS)
def test_command_guard_allows_ordinary_powershell_command_lines(command):
    assert check_command_guard(command) is None


@pytest.mark.parametrize(("script", "reason"), BLOCKED_SCRIPTS)
def test_command_guard_blocks_whatever_the_script_guard_blocks(script, reason):
    """Any blocked script is blocked the same way when a sh/cmd command
    carries it on a PowerShell command line."""
    assert check_command_guard("pwsh -NoProfile -EncodedCommand " + _encoded(script)) == reason


@pytest.mark.parametrize("script", ALLOWED_SCRIPTS)
def test_command_guard_allows_whatever_the_script_guard_allows(script):
    assert check_command_guard("pwsh -NoProfile -EncodedCommand " + _encoded(script)) is None


def test_nested_payloads_are_followed_to_the_recursion_cap_and_no_further():
    # Depth 3 is the last level checked (the cap bash -c payloads already
    # have); handing the same text from sh to PowerShell costs no level.
    assert check_powershell_guard(_wrap("Stop-Computer", 3)) == POWER
    assert check_powershell_guard(_wrap("Stop-Computer", 4)) is None
    assert check_command_guard(_wrap("Stop-Computer", 3)) == POWER
    assert check_command_guard(_wrap("Stop-Computer", 4)) is None
