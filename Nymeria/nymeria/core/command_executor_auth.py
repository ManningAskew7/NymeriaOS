"""The ``/auth`` command family: finish a credential request from any surface.

House style: backend handler families live in their own domain mixin module
(see ``command_executor_aliases.py``). ``_CommandExecutor`` inherits
:class:`AuthCommandsMixin`.

``request_credential`` opens a durable request (``core/credential_requests``).
The desktop app answers it in a panel and a chat app can answer it through a
one-time link, but a human on a surface with neither (a chat on a deployment
with no public URL, the CLI, mobile, an MCP client) needs a way in that every
surface already has: a slash command. A command line is peeled off by the
surface and handled by the command dispatcher; no model turn runs, so a value
typed after ``/auth set`` reaches the vault without the assistant or its
provider ever seeing it.

Two properties the handlers rely on rather than re-check:

- AUTHORIZATION is the caller's account. Requests are looked up among the
  caller's own (``find_by_code(self.user_id, ...)``), so the short code is a
  handle, not a capability: another account typing it finds nothing.
- The family is ``agent_allowed=False`` at the registry. The assistant asked
  for the credential; it must never be the one to supply, test, mint a link
  for, or dismiss it.

What IS checked here is the chat. ``show``, ``set`` and ``test`` refuse in a
shared space: a link shown there can be opened by anyone, and a value typed
there has already been read by everyone.

Runtime leaf: heavy modules import function-locally at execution time.
"""

from __future__ import annotations

import re

import time
from typing import Any, Optional

from .command_forms import CommandOutput, command_error, command_info, command_success
from .command_params import BoundArgs

_MAX_INSTRUCTIONS_CHARS = 600


def _age(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    if minutes < 1:
        return "just now"
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    return f"{hours} h ago" if hours < 48 else f"{hours // 24} d ago"



_SAFE_CODE = re.compile(r"^[A-Za-z0-9_.\- ]{1,40}$")


def _rejection_code(result: Any) -> str:
    """A short machine code for a failed provider check (`` (http_401)``), or
    nothing. The provider's own message is never repeated into a chat: it is
    third-party text, it can echo a masked piece of the value, and unlike the
    user's message the reply is not scrubbed afterwards."""
    code = str(getattr(result, "code", "") or "").strip()
    return f" ({code})" if _SAFE_CODE.match(code) else ""


class AuthCommandsMixin:
    """/auth command bodies mixed into ``_CommandExecutor``.

    The host provides ``user_id``, ``thread_id`` and ``surface``; the
    annotations let the static checker see them on the mixin in isolation.
    """

    user_id: str
    thread_id: str
    surface: str | None
    chat_private: bool | None

    def _auth_prefix(self) -> str:
        # Slack's client swallows a leading slash; its bot accepts "!".
        return "!" if self.surface == "slack" else "/"

    def _auth_request(self, bound: BoundArgs) -> tuple[Any, Optional[CommandOutput]]:
        """The caller's open request for the given code, or the refusal."""
        from .auth_prompt_coordinator import get_auth_prompt_coordinator

        code = str(bound.get("code") or "").strip()
        prompt = get_auth_prompt_coordinator().find_by_code(self.user_id, code)
        if prompt is None:
            return None, command_error(
                "No open credential request has that code. Send "
                f"`{self._auth_prefix()}auth` to list yours."
            )
        return prompt, None

    def _auth_in_shared_chat(self) -> bool:
        """Was this command typed where other people read it? Decided from
        the calling surface (and the bot's own verdict on its chat), not from
        whichever thread happens to be active."""
        from .credential_requests import command_typed_in_shared_chat

        return command_typed_in_shared_chat(
            surface=self.surface,
            thread_id=self.thread_id,
            chat_private=getattr(self, "chat_private", None),
        )

    def _auth_shared_refusal(self, *, exposed: bool) -> Optional[CommandOutput]:
        if not self._auth_in_shared_chat():
            return None
        if exposed:
            return command_error(
                "This chat is shared, so nothing was saved. Whatever you typed "
                "after the command has been seen by everyone here: treat it as "
                "exposed and replace it with the provider. Then message Nymeria "
                "privately to finish the request."
            )
        return command_error(
            "This chat is shared, so setup links and sign-in steps are not shown "
            f"here. Message Nymeria privately and send `{self._auth_prefix()}auth`."
        )

    def _auth_rows(self) -> tuple[str, dict[str, Any]]:
        from .auth_prompt_coordinator import get_auth_prompt_coordinator
        from .credential_requests import command_line, display_name, is_oauth, show_line

        prefix = self._auth_prefix()
        prompts = get_auth_prompt_coordinator().list_for_user(self.user_id)
        if not prompts:
            return "No open credential requests.", {"requests": []}
        now = time.time()
        # In a shared chat the listing names what is waiting and nothing
        # else: showing the `auth set <code> <value>` template there would
        # invite exactly the exposure the command then refuses.
        shared = self._auth_in_shared_chat()
        lines = ["Open credential requests:"]
        rows: list[dict[str, Any]] = []
        for prompt in prompts:
            kind = "sign-in" if is_oauth(prompt) else "value"
            how = (
                f"`{show_line(prompt, prefix)}` for the sign-in step"
                if is_oauth(prompt)
                else f"`{command_line(prompt, prefix)}`, or `{show_line(prompt, prefix)}` for a link"
            )
            lines.append(
                f"- **{prompt.request_code}** {display_name(prompt)} ({kind}), asked "
                f"{_age(now - prompt.created_at)}, open until {prompt.expires_at_iso}"
                + ("" if shared else f": {how}")
            )
            rows.append(
                {
                    "request_code": prompt.request_code,
                    "prompt_id": prompt.prompt_id,
                    "provider": prompt.provider,
                    "display_name": display_name(prompt),
                    "mode": str((prompt.metadata or {}).get("mode") or ""),
                    "thread_id": prompt.thread_id,
                    "expires_at": prompt.expires_at_iso,
                }
            )
        if shared:
            lines.append(
                "This chat is shared, so finish them somewhere private: message "
                f"Nymeria directly and send `{prefix}auth`."
            )
        else:
            lines.append(
                f"Decline one with `{prefix}auth deny <code>`. Values sent with "
                f"`{prefix}auth set` go to the credential vault, never to the assistant."
            )
        return "\n".join(lines), {"requests": rows}

    async def _cmd_auth(self, bound: BoundArgs) -> str | CommandOutput:
        # Bare family root = overview (structure rule 1).
        text, data = self._auth_rows()
        return command_info(text, data=data)

    async def _cmd_auth_list(self, bound: BoundArgs) -> str | CommandOutput:
        text, data = self._auth_rows()
        return command_info(text, data=data)

    async def _cmd_auth_show(self, bound: BoundArgs) -> str | CommandOutput:
        refusal = self._auth_shared_refusal(exposed=False)
        if refusal is not None:
            return refusal
        prompt, error = self._auth_request(bound)
        if error is not None:
            return error

        from ..config import get_settings
        from .auth_prompt_coordinator import LINK_TTL_SECONDS
        from .credential_requests import (
            CredentialRequestError,
            command_line,
            display_name,
            is_oauth,
            mint_link,
            restart_oauth_leg,
        )

        prefix = self._auth_prefix()
        name = display_name(prompt)
        metadata = prompt.metadata or {}
        lines = [f"Credential request **{prompt.request_code}** for {name}."]
        description = str(metadata.get("description") or "").strip()
        if description:
            lines.append(description)
        minutes = LINK_TTL_SECONDS // 60

        if is_oauth(prompt):
            try:
                step = await restart_oauth_leg(prompt, get_settings())
            except CredentialRequestError as exc:
                return command_error(exc.message)
            if step.get("mode") == "oauth_device":
                where = step.get("verification_uri_complete") or step.get("verification_uri")
                lines.append(
                    f"Open {where} on any device and enter this code: "
                    f"**{step.get('user_code')}**"
                )
            else:
                lines.append(f"Sign in here (valid {minutes} minutes): {step.get('auth_url')}")
                if step.get("paste_back"):
                    lines.append(
                        "After you approve, your browser goes to a localhost address. "
                        "If that page does not load, copy its full address and send: "
                        f"`{command_line(prompt, prefix)}`"
                    )
            lines.append("Any earlier link or code for this request no longer works.")
        else:
            link = mint_link(prompt, getattr(get_settings(), "nymeria_public_url", None))
            if link:
                lines.append(
                    f"Secure form (valid {minutes} minutes, replaces any earlier link): {link}"
                )
            lines.append(
                f"{'Or send' if link else 'Send'} it as one message: "
                f"`{command_line(prompt, prefix)}`"
            )
            fields = [f for f in (metadata.get("fields") or []) if isinstance(f, dict)]
            if len(fields) > 1:
                lines.append(
                    "Fields: " + ", ".join(f"`{f.get('name')}` ({f.get('label')})" for f in fields)
                )
            lines.append(
                f"Check a value without saving it: `{prefix}auth test {prompt.request_code} ...`"
            )
        instructions = str(metadata.get("instructions") or "").strip()
        if instructions:
            if len(instructions) > _MAX_INSTRUCTIONS_CHARS:
                instructions = instructions[:_MAX_INSTRUCTIONS_CHARS].rstrip() + " ..."
            lines.append("Steps:\n" + instructions)
        lines.append(f"Open until {prompt.expires_at_iso}.")
        return command_info(
            "\n\n".join(lines),
            data={"request_code": prompt.request_code, "prompt_id": prompt.prompt_id},
        )

    async def _cmd_auth_set(self, bound: BoundArgs) -> str | CommandOutput:
        refusal = self._auth_shared_refusal(exposed=True)
        if refusal is not None:
            return refusal
        prompt, error = self._auth_request(bound)
        if error is not None:
            return error

        from ..config import get_settings
        from .credential_requests import (
            CredentialRequestError,
            display_name,
            is_oauth,
            parse_command_values,
            submit_request_fields,
        )
        from .credential_vault import get_credential_vault_repo

        raw = str(bound.get("values") or "")
        name = display_name(prompt)
        resume = bool((prompt.metadata or {}).get("_resume"))
        carry_on = " The assistant is being told and will carry on." if resume else ""
        if is_oauth(prompt):
            return await self._auth_paste_back(prompt, raw, carry_on=carry_on)
        try:
            values = parse_command_values(prompt, raw)
            outcome = await submit_request_fields(
                prompt,
                secret_fields=values,
                account_label=None,
                user_message=None,
                actor_user_id=self.user_id,
                repo=get_credential_vault_repo(),
                settings=get_settings(),
                via="command",
                resolved_in_thread=self.thread_id,
            )
        except CredentialRequestError as exc:
            return command_error(exc.message)
        if not outcome.ok:
            return command_error(
                f"{name} rejected that value{_rejection_code(outcome.test)}. The "
                "request is still open and the assistant was not told. Send the "
                "command again with a corrected value."
            )
        checked = (
            "connected and verified."
            if outcome.test.verified
            else "connected. This provider has no live check, so the first real use is the test."
        )
        return command_success(
            f"{name} {checked}{carry_on}",
            data={"credential_id": outcome.credential.id, "verified": bool(outcome.test.verified)},
        )

    async def _auth_paste_back(
        self, prompt: Any, raw: str, *, carry_on: str
    ) -> CommandOutput:
        """Finish a sign-in whose redirect page could not load in the user's
        browser: the pasted address carries the one-time code and the state."""
        from .credential_requests import display_name, paste_back_params, show_line
        from .oauth_callback_handler import handle_auth_code_callback
        from .oauth_start import unpack_state

        prefix = self._auth_prefix()
        params = paste_back_params(raw)
        if params is None:
            return command_error(
                f"{display_name(prompt)} is a sign-in, not a typed value. Send "
                f"`{show_line(prompt, prefix)}` for the sign-in step. If you already "
                "approved and landed on a page that did not load, send that page's "
                "full address after this command."
            )
        code, state = params
        unpacked = unpack_state(state)
        if unpacked is None or unpacked[0] != prompt.prompt_id:
            return command_error(
                "That address belongs to a different or older sign-in. Send "
                f"`{show_line(prompt, prefix)}` and use the fresh link."
            )
        result = await handle_auth_code_callback(code=code, state=state)
        if not result.ok:
            return command_error(result.message)
        return command_success(f"{display_name(prompt)} connected.{carry_on}")

    async def _cmd_auth_test(self, bound: BoundArgs) -> str | CommandOutput:
        refusal = self._auth_shared_refusal(exposed=True)
        if refusal is not None:
            return refusal
        prompt, error = self._auth_request(bound)
        if error is not None:
            return error

        from ..config import get_settings
        from .auth_prompt_coordinator import get_auth_prompt_coordinator
        from .credential_requests import (
            CredentialRequestError,
            display_name,
            is_oauth,
            parse_command_values,
            run_request_test,
        )

        name = display_name(prompt)
        if is_oauth(prompt):
            return command_error(f"{name} is a sign-in; there is no value to test.")
        try:
            values = parse_command_values(prompt, str(bound.get("values") or ""))
        except CredentialRequestError as exc:
            return command_error(exc.message)
        result = await run_request_test(
            prompt, secret_fields=values, account_label=None, settings=get_settings()
        )
        prefix = self._auth_prefix()
        if not result.ok:
            get_auth_prompt_coordinator().record_attempt(prompt.prompt_id, error=result.message)
            return command_error(
                f"{name} rejected that value{_rejection_code(result)}. Nothing was "
                "saved and the assistant was not told."
            )
        verdict = (
            f"{name} accepted that value."
            if result.verified
            else f"{name} has no live check, so the value could not be verified."
        )
        return command_info(
            f"{verdict} Nothing was saved. Send `{prefix}auth set {prompt.request_code} ...` "
            "with the same value to save it.",
            data={"verified": bool(result.verified)},
        )

    async def _cmd_auth_deny(self, bound: BoundArgs) -> str | CommandOutput:
        prompt, error = self._auth_request(bound)
        if error is not None:
            return error

        from .credential_requests import close_request, display_name

        resume = bool((prompt.metadata or {}).get("_resume"))
        closed = close_request(
            prompt, status="denied", via="command", resolved_in_thread=self.thread_id
        )
        if not closed:
            return command_info(f"The request for {display_name(prompt)} was already closed.")
        return command_success(
            f"Declined the credential request for {display_name(prompt)}; nothing was saved."
            + (" The assistant is being told." if resume else "")
        )


__all__ = ["AuthCommandsMixin"]
