"""The setup summary card (`nymeria init`'s closing output) and `nymeria info`.

Derived from the expected behaviors in the plan (B1-B15): one organized card,
copyable values never broken by an inserted newline, prose wrapped behind a
hanging indent, the token shown or pointed at per the credentials choice, and
a reprint command that rebuilds the same card from disk.
"""

from __future__ import annotations

import argparse
import logging
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Sequence

import pytest

from nymeria.onboarding import DockerStack, HostingOption
from nymeria.setup import finalize as finalize_mod
from nymeria.setup import summary as summary_mod
from nymeria.setup.state import WizardState
from nymeria.setup.summary import (
    Check,
    Field,
    Item,
    Note,
    Section,
    SetupSummary,
    TokenState,
    render_summary,
)

from _setup_wizard_helpers import (  # type: ignore[import-not-found]
    _capture_console,
    _first_run,
    _stub_llm,
    setup_main,
)

TOKEN = re.compile(r"nym_[A-Za-z0-9_-]+")


def _flat(text: str) -> str:
    return " ".join(text.split())


def _token_in(root: Path) -> str:
    match = TOKEN.search((root / "data" / "BOOTSTRAP_TOKEN.txt").read_text(encoding="utf-8"))
    assert match is not None
    return match.group(0)


def _select_root(monkeypatch, root: Path) -> None:
    """What run.py does for a global `--root` before any command runs."""
    from nymeria import _runtime_paths

    monkeypatch.setattr(_runtime_paths, "_SELECTED_PROJECT_ROOT", root.resolve())
    monkeypatch.setenv("NYMERIA_PROJECT_ROOT", str(root.resolve()))


def _info(root: Path, *, show_token=None, tty=False, monkeypatch, width=100) -> tuple[int, str]:
    _select_root(monkeypatch, root)
    monkeypatch.setattr(summary_mod.sys.stdout, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(summary_mod, "backend_status", lambda base_url, **_k: "not running")
    console, buf = _capture_console()
    console.width = width
    args = argparse.Namespace(show_token=show_token)
    return summary_mod.run_info(args, console=console), buf.getvalue()


def _item_text(item: Item) -> Sequence[str]:
    if isinstance(item, Field):
        return [f"{item.label}: {item.value}"]
    if isinstance(item, Note):
        return [item.text]
    assert isinstance(item, Check)
    return [f"{'ok' if item.ok else '--'} {item.name} {item.hint} {item.command}".strip()]


def _text(summary: SetupSummary) -> str:
    """Every value and note of a card as plain text."""
    lines = [summary.title]
    for section in summary.sections:
        lines.append(section.title)
        for item in section.items:
            lines.extend(_item_text(item))
    return "\n".join(lines)


# --- B1 / B2: the closing card of a fresh local install ------------------------


def test_a_fresh_install_ends_on_one_card_with_everything_once(monkeypatch, tmp_path, capsys):
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--print-creds", "--no-server-browser")
    out = capsys.readouterr().out
    token = _token_in(root)
    token_file = str(root / "data" / "BOOTSTRAP_TOKEN.txt")

    card = out[out.index("Nymeria is set up"):]
    for heading in ("Install", "Sign in", "Start", "Capabilities", "Chat apps", "More"):
        assert re.search(rf"^{heading}\b", card, re.M), heading
    # The token and its file each print exactly once in the whole run.
    assert out.count(token) == 1
    assert out.count(token_file) == 1
    flat = _flat(card)
    assert "Web UI http://localhost:8000" in flat
    for label, command in (
        ("Backend", "slim"), ("Show again", "info"),
        ("Re-run setup", "init"), ("Health check", "doctor"),
    ):
        assert f"{label} {finalize_mod._nymeria_command(command, root=root)}" in flat, label
    assert "ok Primary LLM" in flat
    # Nothing of the card precedes it: the old scattered blocks are gone.
    head = out[: out.index("Nymeria is set up")]
    assert "ok Primary LLM" not in head and "Chat apps" not in head
    assert "Bootstrap token:" not in out


def test_without_print_creds_the_card_points_at_the_token_file(monkeypatch, tmp_path, capsys):
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")  # headless: no credentials
    out = capsys.readouterr().out
    assert _token_in(root) not in out
    flat = _flat(out)
    assert f"Token file {root / 'data' / 'BOOTSTRAP_TOKEN.txt'}" in flat
    command = finalize_mod.bootstrap_token_copy_command(root / "data" / "BOOTSTRAP_TOKEN.txt")
    assert re.search(r"^  (Copy it|Print it)( |$)", out, re.M)
    assert command.command in out  # one unbroken line


def test_a_reconfigure_never_prints_the_token_even_with_print_creds(monkeypatch, tmp_path, capsys):
    # The review screen says "already issued (see data/BOOTSTRAP_TOKEN.txt)" on
    # a reconfigure and refuses the toggle; the card must keep that promise.
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    capsys.readouterr()
    token = _token_in(root)
    assert setup_main(
        ["--model", "claude-new-model", "--root", str(root), "--non-interactive",
         "--skip-llm-test", "--print-creds", "--no-server-browser"]
    ) == 0
    out = capsys.readouterr().out
    assert token not in out
    assert "Token file" in out and "Nymeria setup updated" in out


def test_a_failed_doctor_still_ends_on_the_card(monkeypatch, tmp_path, capsys):
    # The config is written and the admin minted before the doctor runs; a
    # failing check must not leave the user without the sign-in token.
    root = tmp_path / "init"
    _stub_llm(monkeypatch)
    monkeypatch.delenv("NYMERIA_SECRETS_KEY", raising=False)
    monkeypatch.setattr(finalize_mod, "_maybe_run_doctor", lambda *a, **k: 1)
    rc = setup_main(
        ["--provider", "anthropic", "--model", "claude-test-model", "--api-key",
         "sk-ant-x", "--root", str(root), "--non-interactive", "--skip-llm-test",
         "--no-server-browser"]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "Nymeria is set up" in out
    assert str(root / "data" / "BOOTSTRAP_TOKEN.txt") in out


def test_init_mints_the_admin_without_the_stderr_banner(monkeypatch, tmp_path, capsys, caplog):
    with caplog.at_level(logging.WARNING, logger="nymeria.core.accounts"):
        _first_run(monkeypatch, tmp_path / "init", "--no-server-browser")
    assert "BOOTSTRAP" not in caplog.text
    # The backend's own first start still announces it (agent.py).
    from nymeria.core.accounts import AccountsRepo

    with caplog.at_level(logging.WARNING, logger="nymeria.core.accounts"):
        assert AccountsRepo(tmp_path / "loud" / "accounts.db").ensure_bootstrap_admin(
            tmp_path / "loud"
        )
    assert "BOOTSTRAP" in caplog.text


# --- B3 / B4: layout ------------------------------------------------------------


def _long_summary(tmp_path: Path) -> SetupSummary:
    long_root = tmp_path / ("a-rather-long-directory-name-" * 3) / "nymeria install"
    return SetupSummary(
        "Nymeria is set up",
        [
            Section("Install", [Field("Root", str(long_root)), Field("Config", str(long_root / "config.env"))]),
            Section(
                "Sign in",
                [
                    Field("Token", "nym_" + "x" * 43, style="bold"),
                    Note(
                        "One-time sign-in token: paste it into the web UI or the desktop "
                        "or mobile app to sign in as the admin. It is not your provider "
                        "API key, and the first sign-in uses it up.",
                    ),
                    Field("New token", f'nymeria --root "{long_root}" users issue-token default --label new-device'),
                ],
            ),
        ],
    )


def test_copyable_values_are_never_broken_by_an_inserted_newline(tmp_path):
    summary = _long_summary(tmp_path)
    console, buf = _capture_console()
    console.width = 60
    render_summary(summary, console)
    lines = buf.getvalue().splitlines()
    for section in summary.sections:
        for item in section.items:
            if isinstance(item, Field):
                assert any(item.value in line for line in lines), item.value


def test_prose_wraps_behind_a_hanging_indent_without_trailing_padding(tmp_path):
    summary = _long_summary(tmp_path)
    console, buf = _capture_console()
    console.width = 60
    render_summary(summary, console)
    lines = buf.getvalue().splitlines()
    headings = {"Install", "Sign in"}
    note_lines = [line for line in lines if "sign-in" in line or "API key" in line or "admin" in line]
    assert len(note_lines) >= 2  # it really wrapped at this width
    # A real-size token does not fit beside its label at 60 columns, so it
    # moved under it; its note lines up with the value wherever it went.
    token_line = next(line for line in lines if "nym_" in line)
    value_column = len(token_line) - len(token_line.lstrip())
    for line in note_lines:
        assert line.startswith(" " * value_column) and not line[value_column].isspace()
    # Prose and the title rule never reach the last column (a copyable value
    # may run past it: the terminal's soft wrap keeps it whole).
    for line in note_lines + [line for line in lines if "Nymeria is set up" in line]:
        assert len(line) < 60, repr(line)
    for line in lines:
        assert line == line.rstrip(), repr(line)
        if line and not line.startswith(" "):
            assert line in headings or "Nymeria is set up" in line, line


def test_a_note_follows_its_value_when_the_value_moved_under_the_label(tmp_path):
    console, buf = _capture_console()
    console.width = 60
    render_summary(
        SetupSummary("t", [Section("S", [Field("Token file", "/x" * 40), Note("About it.")])]),
        console,
    )
    lines = buf.getvalue().splitlines()
    value_line = next(line for line in lines if "/x/x" in line)
    note_line = next(line for line in lines if "About it." in line)
    column = len(value_line) - len(value_line.lstrip())
    assert note_line.startswith(" " * column + "About it.")


# --- B5 / B6 / B7 / B15: shapes ------------------------------------------------------


def _summary_text(state: WizardState, tmp_path: Path, **kwargs) -> str:
    summary = finalize_mod.build_setup_summary(
        state,
        config_path=tmp_path / "config.env",
        token=kwargs.pop("token", TokenState("unknown")),
        show_token=kwargs.pop("show_token", False),
        **kwargs,
    )
    return _text(summary)


def test_every_command_names_the_root_a_bare_command_would_miss(tmp_path, monkeypatch):
    from nymeria import _runtime_paths

    monkeypatch.setattr(_runtime_paths, "_LAUNCH_PROJECT_ROOT_ENV", None)
    root = tmp_path / "elsewhere"
    text = _summary_text(WizardState(hosting=HostingOption.LOCAL, root=root), tmp_path)
    quoted = finalize_mod._shell_arg(str(root))
    for command in ("slim", "info", "init", "doctor", "telegram-bot"):
        assert f"nymeria --root {quoted} {command}" in text, command


@pytest.mark.parametrize("installed", [True, False])
def test_the_card_offers_nym_for_terminal_chat(monkeypatch, tmp_path, installed):
    monkeypatch.setattr(finalize_mod, "nym_is_installed", lambda: installed)
    text = _summary_text(WizardState(hosting=HostingOption.LOCAL, root=tmp_path), tmp_path)
    lines = [line.strip() for line in text.splitlines()]
    # It reaches THIS install: the port and the token are that root's.
    quoted = finalize_mod._shell_arg(str(tmp_path))
    assert f"Terminal chat: nym --root {quoted}" in lines
    install = f"Install nym: {finalize_mod.nym_install_command()}"
    assert (install in lines) is not installed
    assert "nymeria cli" not in text


def test_a_reconfigure_says_setup_was_updated(tmp_path):
    state = WizardState(hosting=HostingOption.LOCAL, root=tmp_path, reconfigure=True)
    assert _summary_text(state, tmp_path).startswith("Nymeria setup updated")


def test_a_service_card_names_install_status_and_remove(tmp_path, monkeypatch):
    monkeypatch.setattr(finalize_mod, "_installed_service_root", lambda: (None, None))
    state = WizardState(hosting=HostingOption.SERVICE, root=tmp_path)
    text = _summary_text(state, tmp_path)
    assert "Install: nymeria service install --root" in text
    assert "service status" in text and "service uninstall" in text
    started = _summary_text(state, tmp_path, started="service")
    assert "service install" not in started and "service status" in started


def test_a_service_owned_by_another_install_is_never_offered_for_removal(tmp_path, monkeypatch):
    # `service uninstall` is root-agnostic: printed here it would take the
    # other install's service down (#101 entry 41). The card says so instead,
    # on init and on `nymeria info` alike (the guard lives in the builder).
    other = tmp_path / "other"
    monkeypatch.setattr(
        finalize_mod, "_installed_service_root", lambda: (tmp_path / "unit", other.resolve())
    )
    state = WizardState(hosting=HostingOption.SERVICE, root=tmp_path / "this")
    for for_info in (False, True):
        text = _summary_text(state, tmp_path, for_info=for_info)
        assert "service uninstall" not in text
        assert "service install" in text and f"another install now, at {other.resolve()}" in text
    # This install's own unit: nothing to install, removal is safe.
    monkeypatch.setattr(
        finalize_mod, "_installed_service_root",
        lambda: (tmp_path / "unit", (tmp_path / "this").resolve()),
    )
    text = _summary_text(state, tmp_path, for_info=True)
    assert "service install" not in text and "service uninstall" in text


def test_a_docker_card_reads_the_token_in_the_container_and_has_no_native_commands(tmp_path):
    state = WizardState(hosting=HostingOption.DOCKER, docker_stack=DockerStack.SLIM, root=tmp_path)
    token = finalize_mod.token_state_for(state)
    text = _summary_text(state, tmp_path, token=token)
    assert "exec nymeria-single cat /data/BOOTSTRAP_TOKEN.txt" in text
    assert "Stack: docker compose -f docker-compose.single.yml up -d" in text
    assert "Terminal chat" not in text and "cli -m" not in text
    assert "/chat/sync" in text and "SLIM_SERVICE_TOKEN.txt" in text
    # A read-back value shows only where token values may show at all.
    read_back = finalize_mod.token_state_for(state, docker_token="nym_readback")
    assert "Token: nym_readback" in _summary_text(state, tmp_path, token=read_back, show_token=True)
    hidden = _summary_text(state, tmp_path, token=read_back, show_token=False)
    assert "nym_readback" not in hidden and "cat /data/BOOTSTRAP_TOKEN.txt" in hidden


def test_a_native_card_tests_a_chat_through_the_cli(tmp_path):
    text = _summary_text(WizardState(hosting=HostingOption.LOCAL, root=tmp_path), tmp_path)
    assert 'cli -m "Reply with exactly: INIT SMOKE OK"' in text
    assert "/chat/sync" not in text


def test_the_reprint_never_asks_docker_about_its_images(tmp_path, monkeypatch):
    def refuse(*_a, **_k):
        raise AssertionError("nymeria info must not run docker")

    monkeypatch.setattr(finalize_mod, "_full_image_has_local_rag", refuse)
    monkeypatch.setattr(finalize_mod, "_single_image_has_bots", refuse)
    for stack in (DockerStack.SLIM, DockerStack.FULL):
        state = WizardState(hosting=HostingOption.DOCKER, docker_stack=stack, root=tmp_path)
        _summary_text(state, tmp_path, token=finalize_mod.token_state_for(state), for_info=True)


# --- B10-B14: nymeria info -----------------------------------------------------------


def test_info_reprints_the_card_and_shows_the_token_only_on_a_terminal(monkeypatch, tmp_path, capsys):
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    init_out = capsys.readouterr().out
    token = _token_in(root)

    rc, piped = _info(root, monkeypatch=monkeypatch)
    assert rc == 0 and token not in piped
    flat = _flat(piped)
    assert "Token file" in flat and "info --show-token" in flat
    assert "Start backend not running" in flat
    # Same inputs as the card init ended on: the capability rows match.
    rows = re.compile(
        r"(ok|--) (Primary LLM|Semantic memory / RAG|Web search backends|"
        r"Image generation|Gemini media tools)"
    )
    assert len(rows.findall(piped)) == 5
    assert rows.findall(piped) == rows.findall(init_out[init_out.index("Nymeria is set up"):])

    rc, terminal = _info(root, tty=True, monkeypatch=monkeypatch)
    assert rc == 0 and token in terminal
    rc, forced = _info(root, show_token=True, monkeypatch=monkeypatch)
    assert token in forced
    rc, hidden = _info(root, show_token=False, tty=True, monkeypatch=monkeypatch)
    assert token not in hidden


def test_info_parses_through_the_launcher_with_a_global_root(tmp_path):
    import run

    args = run.build_parser().parse_args(["--root", str(tmp_path), "info", "--show-token"])
    assert args.command == "info" and args.show_token is True
    assert run.build_parser().parse_args(["info"]).show_token is None


def test_info_after_the_first_sign_in_says_the_token_was_used(monkeypatch, tmp_path, capsys):
    from nymeria.core.accounts import AccountsRepo

    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    capsys.readouterr()
    token = _token_in(root)
    # A real sign-in: stamps last_used_at and deletes the file.
    assert AccountsRepo(root / "data" / "accounts.db").verify_token(token) is not None
    assert not (root / "data" / "BOOTSTRAP_TOKEN.txt").exists()
    rc, out = _info(root, show_token=True, monkeypatch=monkeypatch)
    flat = _flat(out)
    assert rc == 0 and "already used" in flat
    assert "users issue-token default --label new-device" in flat


def test_info_tells_a_deleted_unused_token_file_from_a_used_token(monkeypatch, tmp_path, capsys):
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    capsys.readouterr()
    (root / "data" / "BOOTSTRAP_TOKEN.txt").unlink()
    rc, out = _info(root, show_token=True, monkeypatch=monkeypatch)
    flat = _flat(out)
    assert rc == 0 and "already used" not in flat
    assert "its file is gone" in flat and "users issue-token default" in flat


def test_info_says_an_expired_token_expired_and_writes_nothing(monkeypatch, tmp_path, capsys):
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    capsys.readouterr()
    token = _token_in(root)
    db = root / "data" / "accounts.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE user_tokens SET expires_at = '2001-01-01T00:00:00+00:00' WHERE label = 'bootstrap'"
        )
    rc, out = _info(root, show_token=True, monkeypatch=monkeypatch)
    assert rc == 0 and token not in out
    assert "expired before anyone signed in" in _flat(out)
    # A status read never lazily revokes (AccountsRepo would have).
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT revoked_at FROM user_tokens WHERE label = 'bootstrap'"
        ).fetchone() == (None,)


def test_info_without_an_install_says_so_and_fails(monkeypatch, tmp_path):
    rc, out = _info(tmp_path / "nothing-here", monkeypatch=monkeypatch)
    assert rc == 1
    assert "No Nymeria install found" in out
    assert finalize_mod._nymeria_command("init", root=tmp_path / "nothing-here") in out


def test_the_backend_probe_never_raises_on_what_answers(tmp_path):
    import http.server

    class _Ok(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        assert summary_mod.backend_status(f"http://127.0.0.1:{port}") == "running"
    finally:
        server.shutdown()
        server.server_close()
    started = time.monotonic()
    assert summary_mod.backend_status(f"http://127.0.0.1:{port}", timeout=0.5) == "not running"
    assert time.monotonic() - started < 5

    # A listener that does not speak HTTP (an SSH banner) is "not running",
    # never a traceback (http.client.BadStatusLine).
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def banner():
        conn, _ = listener.accept()
        conn.sendall(b"SSH-2.0-OpenSSH_9.6\r\n")
        conn.close()

    threading.Thread(target=banner, daemon=True).start()
    try:
        assert summary_mod.backend_status(f"http://127.0.0.1:{listener.getsockname()[1]}") == "not running"
    finally:
        listener.close()


def test_read_token_state_never_consumes_the_token(tmp_path):
    from nymeria.core.accounts import AccountsRepo

    data = tmp_path / "data"
    raw = AccountsRepo(data / "accounts.db").ensure_bootstrap_admin(data, announce=False)
    first = summary_mod.read_token_state(data)
    second = summary_mod.read_token_state(data)
    assert first.status == second.status == "ready"
    assert first.token == raw and first.expires_at is not None
    assert (data / "BOOTSTRAP_TOKEN.txt").exists()


def test_a_browser_sign_in_before_the_card_reads_as_used(tmp_path):
    # Start-now's browser handoff can spend the token (deleting its file)
    # before the card renders; the token minted this run identifies the
    # record, so the card never names a deleted file or asks for a paste.
    from nymeria.core.accounts import AccountsRepo

    data = tmp_path / "data"
    repo = AccountsRepo(data / "accounts.db")
    raw = repo.ensure_bootstrap_admin(data, announce=False)
    assert raw and repo.verify_token(raw) is not None
    assert summary_mod.read_token_state(data, known_token=raw).status == "used"


@pytest.mark.parametrize("width", [60, 100])
def test_a_real_card_keeps_every_command_on_one_line(monkeypatch, tmp_path, capsys, width):
    root = tmp_path / "a root with spaces" / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    capsys.readouterr()
    _rc, out = _info(root, monkeypatch=monkeypatch, width=width)
    lines = out.splitlines()
    for command in ("slim", "info", "init", "doctor", "telegram-bot"):
        expected = finalize_mod._nymeria_command(command, root=root)
        assert any(expected in line for line in lines), command


def test_a_real_card_uses_only_its_two_columns(monkeypatch, tmp_path, capsys):
    # Labels at the margin, values and notes in the value column; the only
    # other starts are a value moved under its label (4) and a capability
    # row's hint or command under its name (5). Prose at the margin, or a
    # command at its own indent, is what read as random indentation.
    root = tmp_path / "init"
    _first_run(monkeypatch, root, "--no-server-browser")
    capsys.readouterr()
    _rc, out = _info(root, monkeypatch=monkeypatch, width=100)
    value_column = summary_mod.INDENT + summary_mod.LABEL_WIDTH
    for line in out.splitlines():
        if not line.strip() or not line.startswith(" "):
            continue  # blank, heading, or the title rule
        indent = len(line) - len(line.lstrip())
        if indent == summary_mod.INDENT and len(line) < value_column:
            continue  # a label whose value moved to the next line
        if indent == summary_mod.INDENT:
            # A label (then its value in the value column) or a capability row.
            assert re.match(r"  (ok|--) ", line) or line[value_column - 1] == " ", repr(line)
        else:
            assert indent in (value_column, summary_mod.INDENT + 2, summary_mod.INDENT + 3), repr(line)
