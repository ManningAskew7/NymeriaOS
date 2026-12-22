"""Naming-canon validation for the built-in command catalog (backlog #131).

The human rules live in the command style guide (a maintainer doc, not
published with the mirror); this module is their machine-checkable half, called from
``CommandService.validate_registry()`` at construction. Scope is the
BUILT-IN catalog only: runtime registrations (tests, plugins, agent-authored
commands) are exempt by design, because agents are users too and the canon
governs what the project ships, not what a user builds.

Three constant families, each shrink-or-justify:

- ``SANCTIONED_LEAF_TOKENS``: every non-canon leaf token in service, each
  with the reason it is the right word. Adding a new command with a new
  leaf means either using a canon verb or recording the domain word HERE
  (and in the style guide's human copy, kept in sync by hand).
- ``_GRANDFATHERED_*``: catalog entries that predate the canon and are
  scheduled for migration in the #131 rename waves. SHRINK ONLY: the
  validator fails on a stale entry, so a rename forcibly retires its row,
  and nothing may be added without a recorded decision.
- ``AGENT_BLOCKED_UNREGISTERED``: names the agent gate pre-blocks that are
  deliberately NOT registry commands today (bot-local chat entries); the
  validator accepts these and fails on anything else unregistered.
"""

from __future__ import annotations

from typing import Any, Mapping

# The generic verb set, one meaning each (style guide "Verbs" table).
CANON_VERBS: frozenset[str] = frozenset(
    {
        "list",
        "show",
        "status",
        "create",
        "add",
        "delete",
        "remove",
        "clear",
        "enable",
        "disable",
        "set",
    }
)

# Non-canon leaf tokens in service, token -> reason. Underscore-normalized
# spellings (the registry's storage form).
SANCTIONED_LEAF_TOKENS: dict[str, str] = {
    # Consent and lifecycle flows
    "approve": "consent flow verb (hooks, fallback)",
    "deny": "consent flow verb",
    "approvals": "noun sub-list: pending consent queue",
    "revert": "consent-flow undo of an applied fallback swap",
    "edit": "in-place mutation of hooks, todos and triggers",
    "complete": "todos are completed, not deleted",
    "schedule": "todos fire-time verb: set or clear when a TODO fires",
    "repeat": "todos recurrence verb: set or clear the recurrence interval",
    # Domain verbs where the generic word would lie
    "switch": "threads and providers are switched, not set",
    "default": (
        "the account-wide default browser (browser family): show, set, and "
        "clear in one leaf, beside 'switch' which is the per-thread routing"
    ),
    "save": "memories are saved (memory family)",
    "search": "semantic search (memory, skills, tools)",
    "limit": "memory char-limit setting",
    "read": "notepad value-container trio read/write/clear",
    "write": "notepad value-container trio",
    "get": "settings/env key access, the universal config pairing",
    "reload": (
        "settings family: re-read the config files and apply what moved. Not "
        "'set' (the caller names no value) and not 'restart' (the process "
        "survives, in-flight turns and streams with it)"
    ),
    "resume": (
        "triggers family: clear an auto-pause and the failure history "
        "behind it. Not 'enable' (that is the user's own toggle and a "
        "separate axis: an auto-paused trigger is still enabled) and not "
        "'clear' (which would read as clearing the trigger itself, beside "
        "'delete')"
    ),
    "release": (
        "scheduler family: run the missed work the ask policy holds. Not "
        "'clear' (nothing is erased: the held TODOs run) and not 'enable' "
        "(no toggle flips)"
    ),
    "reset": (
        "default tools family: write back the list a new account starts with. "
        "Not 'clear' (which would read as emptying the list) and not 'set' "
        "(the caller names no tools)"
    ),
    "issue": "tokens are issued",
    "revoke": "tokens are revoked",
    "branch": "thread branching",
    "compact": "context compaction",
    "rename": "thread rename",
    "pin": "thread pin toggle",
    "install": "skills, hooks: fetched then installed",
    "discover": "mcp tool discovery",
    "retry": "mcp reconnect",
    "test": (
        "connectivity probes and dry runs (mcp, hook, provider, trigger), and "
        "the one live trial run (a custom tool)"
    ),
    "logs": "raw log OUTPUT (mcp); distinct from history",
    "history": "past executions (hook, triggers) and a thread's past messages",
    "setup": "the chained provider setup flow",
    "set_url": "URL variant of set (renders set-url)",
    "login": "the human sign-in handoff (browser family): a login is performed, not created",
    # Noun leaves: sub-family collections and named views
    "platforms": "noun sub-list: linked platforms",
    "tokens": "noun sub-family: account tokens",
    "defaults": "noun sub-family: the account's default tools",
    "notifications": "noun sub-list: notification routes",
    "templates": "noun sub-list: hook templates",
    "auth": "doctor section name",
    "model": "doctor section name",
    "api": "restart target name",
    "session": "usage view name",
    "cliproxy": "provider sub-family: CLIProxy OAuth chain",
    "reasoning_passback": "provider setting name (renders reasoning-passback)",
    "display": (
        "think setting name: how Claude's thinking is requested and shown "
        "(summarized or updates), beside the bare /think effort levels"
    ),
    "config": "thread config view (distinct from thread show)",
}

# Catalog ids whose LEAF predates the canon; each is renamed by a #131
# wave. The validator fails on a stale id, so the rename retires the row.
# EMPTY since wave A landed every leaf rename in the table; an entry here
# again means a new command shipped with a pre-canon leaf.
_GRANDFATHERED_LEAVES: frozenset[str] = frozenset()

# Families allowed to have subcommands but no bare root.
ROOTLESS_FAMILY_EXCEPTIONS: dict[str, str] = {
    "restart": "a bare /restart must never have a default action",
}
# EMPTY since wave A: env, memory, notepad, todos and tools gained overview
# roots and the config family folded into /settings.
_ROOTLESS_GRANDFATHERED: frozenset[str] = frozenset()

# Scope grammar: the canon is a trailing global|thread token declared as
# the `scope` param kind. EMPTY since wave B migrated skills.enable,
# skills.disable and hook.list off the --global flag; an entry here again
# means a new command shipped with the retired grammar.
_SCOPE_FLAG_GRANDFATHERED: frozenset[str] = frozenset()
# Recorded permanent exceptions: a rest-primary command cannot declare the
# scope kind (parser rule), and skills.install's scope is a different axis.
SCOPE_OPTION_EXCEPTIONS: dict[str, str] = {
    "hook.create": "rest primary; scope kind structurally unavailable",
    "hook.install": "rest primary; scope kind structurally unavailable",
    "skills.install": "user|global install-target axis, not write scope",
}

# Agent-gate entries that are deliberately NOT registry commands: bot-local
# chat entries pre-blocked so that registering them someday cannot quietly
# hand them to the agent.
AGENT_BLOCKED_UNREGISTERED: frozenset[str] = frozenset({"ask", "start"})


# Spellings whose MEANING changed (not merely an alias that moved): sending
# one BARE gets this line appended to the result, so the old habit is
# answered with what replaced it and never with a silently different action.
# Key = the typed root token, underscore-normalized. Keep a row until the
# old meaning has plausibly left muscle memory, then delete it.
RENAMED_SPELLINGS: dict[str, str] = {
    "resume": (
        "`/resume` opens another thread now. To continue a turn that stopped "
        "at its iteration limit, send `/continue`."
    ),
}


def validate_command_naming(
    commands: Mapping[str, Any],
    agent_blocked: frozenset[str] | set[str],
    *,
    grandfathered: frozenset[str] = _GRANDFATHERED_LEAVES,
    rootless_grandfathered: frozenset[str] = _ROOTLESS_GRANDFATHERED,
    scope_flag_grandfathered: frozenset[str] = _SCOPE_FLAG_GRANDFATHERED,
) -> None:
    """Raise ``ValueError`` on the first canon violation in ``commands``.

    ``commands`` maps command id -> CommandDefinition (duck-typed: needs
    ``path`` and ``params``). Runs at ``CommandService`` construction, so
    every test that builds a service exercises it. The keyword sets exist
    so unit tests can exercise one rule against a synthetic catalog;
    production callers never pass them.
    """
    ids = set(commands)
    stale = grandfathered - ids
    if stale:
        raise ValueError(
            "Grandfathered naming entries no longer registered (remove the "
            f"rows): {sorted(stale)}"
        )

    roots_with_subs: set[str] = set()
    roots_with_command: set[str] = set()
    still_flagged: set[str] = set()
    for command_id, cmd in commands.items():
        path: tuple[str, ...] = cmd.path
        if len(path) == 1:
            roots_with_command.add(path[0])
        else:
            roots_with_subs.add(path[0])
            leaf = path[-1]
            if (
                leaf not in CANON_VERBS
                and leaf not in SANCTIONED_LEAF_TOKENS
                and command_id not in grandfathered
            ):
                raise ValueError(
                    f"Command {command_id}: leaf token {leaf!r} is neither a "
                    "canon verb nor a sanctioned domain word. Use a canon "
                    "verb, or record the word in "
                    "command_naming.SANCTIONED_LEAF_TOKENS with a reason."
                )
        for param in cmd.params or ():
            kind = getattr(param, "kind", "")
            name = getattr(param, "name", "")
            if kind == "flag" and name == "global":
                if command_id not in scope_flag_grandfathered:
                    raise ValueError(
                        f"Command {command_id}: --global flags are retired; "
                        "declare a trailing scope param (kind=\"scope\")."
                    )
                still_flagged.add(command_id)
            if kind == "option" and name == "scope":
                if command_id not in SCOPE_OPTION_EXCEPTIONS:
                    raise ValueError(
                        f"Command {command_id}: --scope options are retired "
                        "outside the recorded exceptions; declare a trailing "
                        "scope param (kind=\"scope\")."
                    )

    # Same shrink ratchet the leaf set has: a migrated command must retire its
    # row, so the set can never outlive the flags it excuses.
    stale_flags = scope_flag_grandfathered - still_flagged
    if stale_flags:
        raise ValueError(
            "Grandfathered --global flags no longer declared (remove the "
            f"rows): {sorted(stale_flags)}"
        )

    rootless = roots_with_subs - roots_with_command
    unaccounted = (
        rootless - set(ROOTLESS_FAMILY_EXCEPTIONS) - rootless_grandfathered
    )
    if unaccounted:
        raise ValueError(
            "Families with subcommands but no overview root (rule 2 of the "
            f"style guide): {sorted(unaccounted)}"
        )

    unregistered = set(agent_blocked) - roots_with_command - roots_with_subs
    unexplained = unregistered - AGENT_BLOCKED_UNREGISTERED
    if unexplained:
        raise ValueError(
            "AGENT_BLOCKED entries matching no registered root and not "
            f"recorded in AGENT_BLOCKED_UNREGISTERED: {sorted(unexplained)}"
        )
