"""Single-dispatch tool that lets the agent invoke backend slash commands."""

from __future__ import annotations

import asyncio
import threading
from typing import Annotated, Any, Callable, Coroutine

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import InjectedToolArg, StructuredTool

from ..core.command_service import CommandContext, CommandResult, get_command_service
from .utils import get_thread_id, get_user_id, is_admin


def _family_listing(level: str) -> str:
    """Every command at one agent level, grouped by family.

    Read from the registry, never hand-written: this description is the only
    syntax reference the model has before it calls /help, and a hand list
    here has drifted from the gates before (it once omitted a blocked root).
    """
    families: dict[str, list[str]] = {}
    whole: set[str] = set()
    for cmd in get_command_service().list_commands(actor="user", include_hidden=True):
        if cmd.agent_access != level:
            continue
        root = cmd.path[0].replace("_", "-")
        if len(cmd.path) == 1:
            whole.add(root)
            families.setdefault(root, [])
        else:
            families.setdefault(root, []).append(" ".join(cmd.path[1:]).replace("_", "-"))
    parts = []
    for root in sorted(families):
        subs = sorted(families[root])
        if not subs:
            parts.append(f"/{root}")
        elif root in whole:
            parts.append(f"/{root} (all of it)")
        else:
            parts.append(f"/{root} {'|'.join(subs)}")
    return ", ".join(parts)


_DESCRIPTION = f"""Run a Nymeria slash command on your own thread: the same
commands the user types in the app, the terminal, or a chat bot.

Use this to inspect or change your own backend state: model, reasoning
effort, tool set, memories, TODOs, triggers, hooks, settings, notepad,
threads, context usage and general status.

Prefer a dedicated tool when one covers the need (memories, TODOs,
tools, hooks and the notepad all have native tools); use this
when none does, when the native tool failed or is not bound, or when only
the command catalog exposes the operation.

What you may run depends on your command access:
- Most commands are open to every agent.
- Full access commands: {_family_listing("full")}, plus every admin-only
  command (instance settings and env, providers, MCP servers, skill
  installs and the like; `/help <command>` says "admin only"). You have
  full access when the account is an admin, the instance allows it (the
  AGENT_COMMAND_ACCESS setting), and this thread is one its owner started
  and only its owner writes in: not a group chat, a guild channel or a
  stream chat, and not a thread that another thread spawned or calls, a
  trigger's thread or a dream run, unless an admin opted the thread in.
  Without it these are refused, with the reason.
- Never available to any agent: {_family_listing("never")}. These are the
  user's consent commands (approving a request you made), commands that act
  on your own running turn, or commands a tool of yours already covers (the
  Skill tool for /skill, /kit and /orchestrate). Each refusal says which;
  do not look for another route to a consent command, ask the user.

Compacting your own context (full access): `/context` reports how full the
context window is. `/compact --resume <what you are doing next>` summarizes
the conversation when the current batch of tool calls finishes, and your
turn then continues from that summary; the words after the flag steer what
the summary keeps. Use it at a task boundary, before starting a large next
task on a nearly full context. Everything before the compaction is replaced
by the summary, this call's own result included, so first save anything you
need word for word (notepad, memory or a file) and put the next step in the
focus words. `/compact` without `--resume` compacts at the end of the turn
instead, so the next turn starts from the summary. A turn compacts
mid-turn at most three times.

The result's first line is the outcome: `[ok]`, `[error]` (the command
failed or was misused: read the message, and correct the call unless the
message says the action is not allowed for an agent) or `[refused]` (you
are not allowed to run it here: do not retry, tell the user what you
needed). The command's own markdown output follows.

Start with `/help all`: on this surface it lists the command categories
with counts; `/help all <category>` gives that category's exact syntax
table, and `/help <command>` one command's card, including why a command
is refused. `/help` lists only what you can run. Pass command strings with
or without the leading slash. Most commands declare an argument schema and
are validated before they run, so a missing, unknown, or mistyped argument
comes back as a usage error naming the problem instead of doing something
unintended. Quote values that contain spaces. Destructive commands run at
once for you (no confirmation step), so be sure before you send one.

Scope defaults differ: a bare `/model <id>` changes the server default for
everyone, while `/think` and `/tools enable` change this thread. The
`slash-command-guide` skill lists them, with when a change applies and which
command answers which question: Skill(name="slash-command-guide", ttl="1h").

Examples:
    /help all
    /status
    /context
    /compact --resume next: migrate the billing tests
    /model claude-opus-4-8 thread
    /memory save color "deep blue"
    /tools enable browser
    /todos add Check logs | 2h | daily
    /notepad write replace:new notepad contents
    /thread create Release notes

Args:
    command: The slash command string.

Returns:
    An outcome line (`[ok]`, `[error]` or `[refused]`), then the command's
    markdown output, which varies per command.
"""


def _outcome(result: CommandResult) -> str:
    """The one-word outcome the tool result leads with.

    A refusal is told apart from an error because the right reaction
    differs: an error is corrected and retried, a refusal is reported to
    the user. Both used to arrive as the same ``**Error:**`` markdown.
    """
    if (result.data or {}).get("refused"):
        return "refused"
    return "ok" if result.success else "error"


async def _dispatch_command(command: str, config: RunnableConfig) -> str:
    """Shared slash-command execution logic for sync and async tool paths."""
    thread_id = get_thread_id(config)
    user_id = get_user_id(config)
    # The account's stored role, resolved HERE because nothing else on this
    # path knows it. Sending no role made the dispatcher skip its admin gate,
    # and a regular user's agent ran admin-only commands such as /mcp delete.
    # ``is_admin`` fails closed (unknown account or unreadable store: False).
    #
    # thread_admitted: this is the turn's own thread (the agent cannot name
    # another), which the runtime admitted before the turn started; without
    # it a non-admin user's agent is refused in its own shared-channel turn.
    result = await get_command_service().execute(
        CommandContext(
            user_id=user_id,
            thread_id=thread_id,
            source="agent",
            is_admin=is_admin(user_id),
            thread_admitted=True,
        ),
        command,
    )
    return f"[{_outcome(result)}]\n{result.markdown}"


def _run_async_from_sync(coro_factory: Callable[[], Coroutine[Any, Any, str]]) -> str:
    """Run async slash-command dispatch from sync tool contexts.

    Some tool callers still need a synchronous return value. Provide a sync
    wrapper here so slash_command works in both interactive and autonomous
    execution modes.

    Both branches run under a SHORT-LIVED ``asyncio.run`` loop, which cancels
    pending tasks the moment the coroutine returns. Command-submit hooks'
    observe plane is scheduled as loop tasks (``schedule_observe``), so the
    dispatch must drain them before the loop dies or a ``notify``/``webhook``
    hook silently never fires (and never logs). The long-lived-loop path
    (async tool call on the API loop) keeps normal fire-and-forget semantics
    and must NOT drain: that would block the tool call on unrelated observers.
    """

    async def _drained() -> str:
        try:
            return await coro_factory()
        finally:
            from ..core.hooks.dispatch import adrain_observe

            await adrain_observe()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(_drained())

    result: dict[str, str] = {}
    error: dict[str, BaseException] = {}

    def _runner() -> None:
        try:
            result["value"] = asyncio.run(_drained())
        except BaseException as exc:  # pragma: no cover - defensive bridge
            error["value"] = exc

    thread = threading.Thread(
        target=_runner,
        name="slash-command-sync-bridge",
        daemon=True,
    )
    thread.start()
    thread.join()

    if "value" in error:
        raise error["value"]
    return result["value"]


def _slash_command_sync(
    command: str,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Sync slash-command tool path; the tool description is ``_DESCRIPTION``."""
    return _run_async_from_sync(lambda: _dispatch_command(command, config))


async def _slash_command_async(
    command: str,
    *,
    config: Annotated[RunnableConfig, InjectedToolArg],
) -> str:
    """Async slash-command tool path for API/SSE chat execution."""
    return await _dispatch_command(command, config)


slash_command = StructuredTool.from_function(
    func=_slash_command_sync,
    coroutine=_slash_command_async,
    name="slash_command",
    description=_DESCRIPTION,
)


SLASH_COMMAND_TOOLS = [slash_command]
