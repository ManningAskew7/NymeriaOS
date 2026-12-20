"""Trigger authoring command bodies for the central command service.

House style (see ``command_executor_context.py``): new backend handler
families live in their own domain mixin module. ``_CommandExecutor`` inherits
:class:`TriggerCommandsMixin`, which owns ``/triggers create``, ``/triggers
edit`` and ``/triggers test``: the three verbs the terminal client used to run
itself against ``POST /triggers``, ``PATCH /triggers/{id}`` and ``POST
/triggers/{id}/test``. The listing, toggle, resume, delete and history verbs
predate this module and stay on ``command_service.py``.

Every write goes through the client doors (``self.api``), which hold the same
gates as the REST routes in both runtime shapes: the caller owns the trigger,
and a thread the trigger is bound or re-pointed to must be one the caller can
write (the check that keeps a webhook trigger off a guessed shared channel).

Runtime leaf: imports ``command_forms``/``command_params`` and ``httpx``
only, never ``command_service`` at module scope.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import httpx

from .command_forms import CommandOutput, command_error, command_success
from .command_params import BoundArgs

TRIGGER_ACTIONS: tuple[str, ...] = ("agent_prompt", "notify", "create_todo", "run_workflow")

# The action-config key `--text` fills, per action type (run_workflow takes a
# workflow id and params, which only --action-config can say).
_TEXT_KEYS = {
    "agent_prompt": "prompt_template",
    "notify": "message_template",
    "create_todo": "task_template",
}

_EDITABLE = ("action_config", "action_type", "cooldown", "enabled", "name", "source_config", "thread")

_TRUE = {"true", "yes", "on", "1"}
_FALSE = {"false", "no", "off", "0"}


def _json_object(raw: Any, label: str) -> tuple[dict[str, Any], str | None]:
    """A JSON object argument, or the reason it is not one. An empty value
    is not one: on edit it would replace the stored config with ``{}``."""
    if raw is None or not str(raw).strip():
        return {}, f"{label} needs a JSON object; send {label}='{{}}' to empty it."
    try:
        value = json.loads(str(raw))
    except json.JSONDecodeError as exc:
        return {}, f"{label} is not valid JSON ({exc.msg}). Quote it whole: {label}='{{...}}'."
    if not isinstance(value, dict):
        return {}, f"{label} must be a JSON object."
    return value, None


def _cooldown(raw: Any) -> tuple[int, str | None]:
    try:
        value = int(str(raw).strip())
    except ValueError:
        return 0, "Cooldown must be a whole number of seconds."
    if value < 0:
        return 0, "Cooldown cannot be negative."
    return value, None


def _http_detail(exc: httpx.HTTPStatusError) -> str:
    try:
        body = exc.response.json()
    except ValueError:
        return ""
    return str(body.get("detail") or "") if isinstance(body, dict) else ""


_THREAD_REFUSED = "Thread '{thread_id}' not found, or not one you can bind a trigger to."

# The /auth refusal's decision and shape (command_executor_auth), worded for
# a secret the user chose: there is no provider to rotate it with.
_SHARED_CHAT_REFUSAL = (
    "This chat is shared, so nothing was saved. The secret or source config "
    "you typed after the command has been seen by everyone here: treat it as "
    "exposed and choose a new one. Then send the command in a private chat "
    "with Nymeria."
)


def _refusal(exc: httpx.HTTPStatusError, trigger_id: str, thread_id: str | None) -> CommandOutput:
    """The one reading of a 404 from the update door: the trigger is not the
    caller's (the door says "Trigger not found"), or the thread it was
    re-pointed to is not one the caller can bind (a bare "Not found")."""
    if _http_detail(exc).startswith("Trigger") or not thread_id:
        return command_error(f"Trigger '{trigger_id}' not found.")
    return command_error(_THREAD_REFUSED.format(thread_id=thread_id))


def _render_dry_run(trigger_id: str, result: dict[str, Any]) -> str:
    conditions = (
        "pass" if result.get("conditions_pass") else "would BLOCK this sample event"
    )
    lines = [
        f"Dry run of trigger `{trigger_id}` against a sample event; nothing fired.",
        f"Action: {result.get('action_type') or '?'}",
        f"Fires into thread: {result.get('target_thread') or '?'}",
        f"Conditions: {conditions}",
        "Rendered:",
        str(result.get("rendered_output") or "(empty)"),
    ]
    return "\n".join(lines)


class TriggerCommandsMixin:
    """Trigger authoring bodies mixed into ``_CommandExecutor``.

    The host provides ``api``, ``actor``, ``thread_id``, ``user_id``,
    ``_resolve_thread_token`` and ``_typed_in_shared_chat``; the annotations
    let the static checker see them on the mixin in isolation.
    """

    api: Any
    actor: str
    thread_id: str
    user_id: str

    if TYPE_CHECKING:
        def _resolve_thread_token(
            self, raw: Any, *, default_current: bool = False, bind: bool = False
        ) -> tuple[str | None, CommandOutput | None]: ...

        def _typed_in_shared_chat(self) -> bool: ...

    async def _cmd_triggers_test(self, bound: BoundArgs) -> str | CommandOutput:
        trigger_id = str(bound.get("trigger_id") or "")
        try:
            result = await self.api.test_trigger(self.user_id, trigger_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return command_error(f"Trigger '{trigger_id}' not found.")
            raise
        return _render_dry_run(trigger_id, result if isinstance(result, dict) else {})

    async def _cmd_triggers_create(self, bound: BoundArgs) -> str | CommandOutput:
        name = " ".join(bound.get("name") or []).strip()
        source_type = str(bound.get("source") or "webhook")
        action = str(bound.get("action") or "agent_prompt")
        secret = bound.get("secret")
        raw_source_config = bound.get("source_config")
        if (secret or raw_source_config) and self._typed_in_shared_chat():
            return command_error(_SHARED_CHAT_REFUSAL)
        if secret and source_type != "webhook":
            # Only the webhook source treats `secret` as one (masked on every
            # read); any other would store it in clear and show it back.
            return command_error(
                f"--secret is for webhook triggers; give a {source_type} "
                "source's settings in --source-config."
            )
        source_config: dict[str, Any] = {}
        if raw_source_config is not None:
            source_config, error = _json_object(raw_source_config, "--source-config")
            if error:
                return command_error(error)
        action_config: dict[str, Any] = {}
        if bound.get("action_config") is not None:
            action_config, error = _json_object(bound.get("action_config"), "--action-config")
            if error:
                return command_error(error)
        text = bound.get("text")
        if text is not None:
            key = _TEXT_KEYS.get(action)
            if key is None:
                return command_error(
                    f"--text does not apply to {action}; give its workflow_id and "
                    "params in --action-config."
                )
            action_config[key] = text
        if secret:
            source_config["secret"] = secret
        cooldown, error = _cooldown(bound.get("cooldown", 0))
        if error:
            return command_error(error)
        thread_id, thread_error = self._resolve_thread_token(bound.get("thread"), bind=True)
        if thread_error is not None:
            return thread_error
        request = {
            "name": name,
            "source_type": source_type,
            "source_config": source_config,
            "action_type": action,
            "action_config": action_config,
            "cooldown_seconds": cooldown,
            "enabled": not bound.get("disabled"),
            "thread_id": thread_id,
        }
        try:
            created = await self.api.create_trigger(
                self.user_id,
                request,
                created_by="agent" if self.actor == "agent" else "user",
            )
        except httpx.HTTPStatusError as exc:
            # The one 404 a create can meet is the bound thread's access check.
            if exc.response.status_code == 404 and thread_id:
                return command_error(_THREAD_REFUSED.format(thread_id=thread_id))
            raise
        trigger_id = str(created.get("id") or "?")
        source_type = str(created.get("source_type") or source_type)
        lines = [
            f"Created trigger `{trigger_id}` ({created.get('name') or name}): "
            f"{source_type} to {action}, fires into thread "
            f"`{created.get('thread_id') or '?'}`."
        ]
        if source_type == "webhook":
            # The secret is never echoed: the reply may be relayed to a chat.
            lines.append(
                f"Fire it with POST /triggers/fire/{trigger_id}?secret=<the secret you set>."
            )
        if not created.get("enabled", True):
            lines.append(f"Created disabled; `/triggers enable {trigger_id}` turns it on.")
        return command_success("\n".join(lines))

    async def _cmd_triggers_edit(self, bound: BoundArgs) -> str | CommandOutput:
        trigger_id = str(bound.get("trigger_id") or "")
        patch: dict[str, Any] = {}
        # Field text is never quoted back: a source_config value can carry the
        # webhook secret, and a misplaced secret is a token with no key.
        for token in bound.get("fields") or []:
            key, sep, value = str(token).partition("=")
            key = key.strip().lower()
            if not sep:
                return command_error(
                    "Each field is key=value; one of them has no `=`. "
                    "Quote a value with spaces: name=\"Deploy alert\"."
                )
            if key == "name":
                patch["name"] = value
            elif key == "enabled":
                folded = value.strip().lower()
                if folded not in _TRUE | _FALSE:
                    return command_error("enabled takes true or false.")
                patch["enabled"] = folded in _TRUE
            elif key in ("cooldown", "cooldown_seconds"):
                patch["cooldown_seconds"], error = _cooldown(value)
                if error:
                    return command_error(error)
            elif key in ("source_config", "action_config"):
                if key == "source_config" and self._typed_in_shared_chat():
                    return command_error(_SHARED_CHAT_REFUSAL)
                patch[key], error = _json_object(value, key)
                if error:
                    return command_error(error)
            elif key == "action_type":
                if value not in TRIGGER_ACTIONS:
                    return command_error(
                        f"action_type must be one of {', '.join(TRIGGER_ACTIONS)}."
                    )
                patch["action_type"] = value
            elif key in ("thread", "thread_id"):
                resolved, thread_error = self._resolve_thread_token(value, bind=True)
                if thread_error is not None:
                    return thread_error
                if not resolved:
                    return command_error(
                        "thread takes a thread id or `current`; to leave the binding "
                        "as it is, leave thread out."
                    )
                patch["thread_id"] = resolved
            else:
                return command_error(
                    f"A field is not editable here. Editable: {', '.join(_EDITABLE)}."
                )
        try:
            updated = await self.api.update_trigger(self.user_id, trigger_id, patch)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return _refusal(exc, trigger_id, patch.get("thread_id"))
            raise
        changed = ", ".join(
            "thread" if key == "thread_id" else key.removesuffix("_seconds")
            for key in patch
        )
        thread = updated.get("thread_id") if isinstance(updated, dict) else None
        suffix = f" It fires into thread `{thread}`." if "thread_id" in patch and thread else ""
        return command_success(f"Updated trigger `{trigger_id}`: {changed}.{suffix}")
