"""Provider descriptor registry for OAuth-based credentials.

Mirrors the shape of ``config/llm_providers.py``. Each entry describes one
OAuth provider that the unified ``request_credential(kind="oauth", ...)``
flow can authenticate against. Constants here used to be spread across the
legacy ``tools/*_auth.py`` files; they now live in one place so:

- ``credential_prompt`` can look up auth endpoints and scopes by provider id,
- the OAuth callback handler can resolve client config and post-save hooks,
- the descriptor flag set (``supported_flows``) decides whether the agent
  may auto-degrade from auth-code to device-code when no ``NYMERIA_PUBLIC_URL``
  is configured.

Two flows are supported per descriptor: ``auth_code`` (browser redirect to
the hosted-form callback URL) and ``device_code`` (RFC 8628 — user opens a
verification URL on any device and enters a short code; backend polls the
token endpoint). Providers may advertise one or both. ``auth_code`` requires
either ``NYMERIA_PUBLIC_URL`` or the agent passing ``use_localhost=True``;
``device_code`` works without either.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from typing import Callable, Literal, Optional

logger = logging.getLogger(__name__)


OAuthFlow = Literal["auth_code", "device_code"]


_GOOGLE_USERINFO_URI = "https://www.googleapis.com/oauth2/v2/userinfo"
_GOOGLE_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
# Public, unlike its `_GOOGLE_*` siblings: see the note beside `__all__`.
GOOGLE_TOKEN_URI = "https://oauth2.googleapis.com/token"

_MICROSOFT_LOGIN_HOST = "https://login.microsoftonline.com"
# The seed authority. A tenant-specific one (``MICROSOFT_TENANT_ID``) is
# substituted at lookup time by ``get_oauth_provider`` / ``list_oauth_providers``;
# the seed descriptors and this constant always carry ``/common``.
_MICROSOFT_AUTHORITY = f"{_MICROSOFT_LOGIN_HOST}/common"
_MICROSOFT_AUTH_URI = f"{_MICROSOFT_AUTHORITY}/oauth2/v2.0/authorize"
MICROSOFT_TOKEN_URI = f"{_MICROSOFT_AUTHORITY}/oauth2/v2.0/token"
_MICROSOFT_DEVICE_CODE_URI = f"{_MICROSOFT_AUTHORITY}/oauth2/v2.0/devicecode"
_MICROSOFT_USERINFO_URI = "https://graph.microsoft.com/v1.0/me"


@dataclass(frozen=True)
class OAuthProviderDescriptor:
    """Runtime metadata for one OAuth provider."""

    provider_id: str
    display_name: str
    auth_uri: str
    token_uri: str
    userinfo_uri: str
    scopes: tuple[str, ...]
    supported_flows: frozenset[OAuthFlow]
    default_flow: OAuthFlow
    # Where to find the OAuth *client* config (client_id / client_secret).
    # Either both env vars are set, or ``client_config_file_env`` points to
    # a JSON file (Google's "installed app" / "web" credential file).
    client_id_env: Optional[str] = None
    client_secret_env: Optional[str] = None
    client_config_file_env: Optional[str] = None
    # Hardcoded fallback for ``client_id`` when ``client_id_env`` is unset or
    # empty. Use only for *public* client IDs (e.g. Microsoft's `8ad36cab...`
    # Graph sample app) where the same value ships with the codebase. Never
    # provide a fallback for a client secret.
    client_id_fallback: Optional[str] = None
    # Device-code endpoint (RFC 8628 §3.1). Required when "device_code" is in
    # supported_flows, otherwise ignored.
    device_authorization_uri: Optional[str] = None
    uses_pkce: bool = False
    # Extra query parameters to merge into the authorize URL (e.g. Google's
    # ``access_type=offline`` and ``prompt=consent`` to force a refresh token).
    extra_authorize_params: dict[str, str] = field(default_factory=dict)
    # "token_claims": no userinfo endpoint (MCP servers); the account comes from
    # the token response's ``id_token`` / JWT claims (``core/mcp_oauth.py``).
    account_id_strategy: Literal["email", "userinfo_sub", "token_claims"] = "email"
    # Extra form fields on the code exchange and refresh grants (RFC 8707
    # ``resource`` for MCP servers).
    extra_token_params: dict[str, str] = field(default_factory=dict)
    # Client config from a callable instead of env vars: returns
    # ``{client_id, client_secret, auth_uri}``. Used by runtime descriptors
    # (``mcp:<server id>``) whose client was registered at install.
    client_config_resolver: Optional[Callable[[], dict[str, str]]] = None
    # The endpoints came from a remote server's metadata (pinned at an admin's
    # approval), so every request to them goes through the egress policy.
    egress_policy: bool = False
    # When non-empty, the only redirect URIs the client was registered with:
    # a sign-in whose redirect is not one of them is refused before the
    # provider rejects it with a less helpful page.
    allowed_redirect_uris: tuple[str, ...] = ()
    # Optional callback fired *after* the token is written to the vault
    # (e.g. gmail's MCP credential export). Receives (user_id, account_id)
    # and may return a user-facing message to append to the success result.
    post_save_hook: Optional[Callable[[str, str], Optional[str]]] = None
    # Optional callback fired when a user disconnects this provider's account
    # (mirror of post_save_hook for cleanup).
    post_clear_hook: Optional[Callable[[str, Optional[str]], Optional[str]]] = None
    # Fired after ``post_save_hook`` with ``(user_id, account_id, thread_id,
    # provider_id)``: the requesting thread is known here, which a per-thread
    # follow-up (binding an MCP server's tools) needs. May return a message.
    post_connect_hook: Optional[
        Callable[[str, str, Optional[str], str], Optional[str]]
    ] = None
    # Human-readable label for documentation and the modal's scope list.
    notes: str = ""


# ---------------------------------------------------------------------------
# Scope sets (kept here so the legacy *_auth.py files can be deleted)
# ---------------------------------------------------------------------------

GOOGLE_CALENDAR_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

GOOGLE_GMAIL_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.settings.basic",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

GOOGLE_DOCS_CORE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

GOOGLE_WORKSPACE_EXTRA_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/tasks",
    "https://www.googleapis.com/auth/contacts",
    "https://www.googleapis.com/auth/presentations",
    "https://www.googleapis.com/auth/chat.spaces",
    "https://www.googleapis.com/auth/chat.messages",
    "https://www.googleapis.com/auth/chat.memberships",
)

GOOGLE_DOCS_SCOPES: tuple[str, ...] = GOOGLE_DOCS_CORE_SCOPES + GOOGLE_WORKSPACE_EXTRA_SCOPES

GOOGLE_ANALYTICS_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/analytics.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

GOOGLE_BUSINESS_PROFILE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/business.manage",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

# YouTube Live chat (the Twitch bot's YouTube half, ``core/youtube_live.py``).
# Two grants by design: the BOT channel's full ``youtube`` scope (read chat,
# post, delete, ban; ``youtube.force-ssl`` would also do), and the
# BROADCASTER's read-only grant, used only to find the live broadcast (the
# creator grant below can stand in for it, for that lookup alone). Both
# are Google "sensitive" scopes: a consent screen left in Testing status
# issues refresh tokens that die after 7 days, so the operator's project
# must be In production.
GOOGLE_YOUTUBE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

GOOGLE_YOUTUBE_READONLY_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

# YouTube SEO and Studio tools (``core/youtube_studio.py``): the CREATOR's
# own channel. ``youtube.force-ssl`` covers reading private and scheduled
# uploads, caption download (which needs edit permission on the video), and
# the one metadata write the tools make; ``yt-analytics.readonly`` covers the
# search-terms and traffic reports. Each tool call checks only the scope it
# needs, so a grant where the creator unticked one scope on Google's consent
# screen still serves the other half. Both are "sensitive": the consent screen
# must be In production, as for the grants above.
GOOGLE_YOUTUBE_CREATOR_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
)

OUTLOOK_SCOPES: tuple[str, ...] = (
    "offline_access",
    "User.Read",
    "Mail.ReadWrite",
    "Mail.Send",
    # Shared-mailbox access for the ``mailbox`` argument on every outlook_* tool
    # (Graph ``/users/{upn}/...`` needs the .Shared pair plus Full Access).
    "Mail.ReadWrite.Shared",
    "Mail.Send.Shared",
    # Master categories, inbox message rules, automatic replies, Focused
    # overrides (outlook_organize tools). Accounts connected before this scope
    # was added keep working for mail read/write and get a reconnect
    # instruction from those tools (``outlook_graph.require_scopes``).
    "MailboxSettings.ReadWrite",
    "Calendars.ReadWrite",
    "Contacts.Read",
    "ChannelMessage.Send",
)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_GOOGLE_AUTH_CODE_EXTRA = {
    "access_type": "offline",  # Force refresh token issuance.
    "prompt": "consent",       # Re-prompt so consent matches scope changes.
}

_AUTH_CODE_ONLY: frozenset[OAuthFlow] = frozenset({"auth_code"})
_BOTH_FLOWS: frozenset[OAuthFlow] = frozenset({"auth_code", "device_code"})


# ---------------------------------------------------------------------------
# Per-provider hooks
# ---------------------------------------------------------------------------

def _export_gmail_mcp_credentials(user_id: str, account_id: str) -> Optional[str]:
    """Post-save hook for ``google_gmail``: export to the Gmail MCP server's
    google-auth credentials.json so the upstream MCP can read the token."""
    from ..core.mcp_auth_bridge import export_google_account_for_gmail_mcp

    export_path = export_google_account_for_gmail_mcp(user_id, account_id=account_id)
    if export_path is None:
        return (
            "Gmail auth was saved, but no MCP credential file was exported. "
            "Re-run the Gmail connection and check token scope status."
        )
    return f"Gmail MCP credentials exported to `{export_path}`."


def _clear_gmail_mcp_credentials(user_id: str, _account_id: Optional[str] = None) -> Optional[str]:
    """Post-clear hook for ``google_gmail``: remove the exported MCP credentials file."""
    from ..core.mcp_auth_bridge import gmail_mcp_credentials_path

    path = gmail_mcp_credentials_path(user_id)
    if not path.exists():
        return None
    path.unlink()
    return f"Removed exported Gmail MCP credentials at `{path}`."


OAUTH_PROVIDERS: dict[str, OAuthProviderDescriptor] = {
    "google_calendar": OAuthProviderDescriptor(
        provider_id="google_calendar",
        display_name="Google Calendar",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_CALENDAR_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes="Calendar read/write only. Other Google services (Gmail, Docs, Analytics, GBP) are separate descriptors.",
    ),
    "google_gmail": OAuthProviderDescriptor(
        provider_id="google_gmail",
        display_name="Google Gmail",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_GMAIL_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        post_save_hook=_export_gmail_mcp_credentials,
        post_clear_hook=_clear_gmail_mcp_credentials,
        notes="Gmail bridge used by the gmail MCP server. Tokens are also exported to the MCP credential file via post_save_hook.",
    ),
    "google_docs": OAuthProviderDescriptor(
        provider_id="google_docs",
        display_name="Google Workspace",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_DOCS_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes="Single OAuth covers Docs, Drive, Sheets, Tasks, Contacts, Slides, and Chat. One consent grants the union.",
    ),
    "google_analytics": OAuthProviderDescriptor(
        provider_id="google_analytics",
        display_name="Google Analytics",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_ANALYTICS_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes="Analytics read-only.",
    ),
    "google_business_profile": OAuthProviderDescriptor(
        provider_id="google_business_profile",
        display_name="Google Business Profile",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_BUSINESS_PROFILE_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes="Business Profile management scope.",
    ),
    "google_youtube": OAuthProviderDescriptor(
        provider_id="google_youtube",
        display_name="YouTube (bot channel)",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_YOUTUBE_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes=(
            "The channel the youtube_chat_* tools post and moderate as. Sign in "
            "with the bot's Google account and pick the bot channel (a brand "
            "account) on Google's channel picker; the streamer makes it a "
            "moderator of their live chat."
        ),
    ),
    "google_youtube_readonly": OAuthProviderDescriptor(
        provider_id="google_youtube_readonly",
        display_name="YouTube (read-only, streamer)",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_YOUTUBE_READONLY_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes=(
            "The streamer's read-only grant: lets the YouTube chat reader find "
            "their live broadcast. Grants no write access. Send the link to "
            "the streamer, who signs in with the channel they stream on. Not "
            "needed when the streamer already signed google_youtube_creator: "
            "the reader finds the broadcast on that grant."
        ),
    ),
    "google_youtube_creator": OAuthProviderDescriptor(
        provider_id="google_youtube_creator",
        display_name="YouTube (creator: SEO and Studio)",
        auth_uri=_GOOGLE_AUTH_URI,
        token_uri=GOOGLE_TOKEN_URI,
        userinfo_uri=_GOOGLE_USERINFO_URI,
        scopes=GOOGLE_YOUTUBE_CREATOR_SCOPES,
        supported_flows=_AUTH_CODE_ONLY,
        default_flow="auth_code",
        client_config_file_env="GOOGLE_OAUTH_CREDENTIALS",
        uses_pkce=True,
        extra_authorize_params=_GOOGLE_AUTH_CODE_EXTRA,
        notes=(
            "The creator's own channel, for the youtube_studio_* tools: private "
            "and scheduled uploads, caption transcripts, YouTube Analytics "
            "search terms, and title/description/tag edits (previewed, "
            "snapshotted, revertible; nothing else is ever written). Send the "
            "link to the creator, who signs in and picks their channel on "
            "Google's channel picker. The YouTube chat reader also uses it, "
            "for one thing only: finding the creator's live broadcast."
        ),
    ),
    "outlook": OAuthProviderDescriptor(
        provider_id="outlook",
        display_name="Microsoft Outlook",
        auth_uri=_MICROSOFT_AUTH_URI,
        token_uri=MICROSOFT_TOKEN_URI,
        userinfo_uri=_MICROSOFT_USERINFO_URI,
        scopes=OUTLOOK_SCOPES,
        supported_flows=_BOTH_FLOWS,
        default_flow="auth_code",
        client_id_env="MICROSOFT_MCP_CLIENT_ID",
        # Public Microsoft Graph sample app id, mirrored from the legacy
        # outlook_auth.get_client_id() fallback. Lets the device-code flow
        # work out-of-the-box without a registered Azure app.
        client_id_fallback="8ad36cab-9646-40ee-97f5-0ddd7cd6e5c8",
        device_authorization_uri=_MICROSOFT_DEVICE_CODE_URI,
        uses_pkce=False,
        notes="Microsoft Graph. Supports both flows. Auto-degrades to device_code when NYMERIA_PUBLIC_URL is unset and use_localhost is not requested.",
    ),
}


# A tenant id (GUID), a verified domain, or one of Entra's aliases
# (``organizations``, ``consumers``). It becomes ONE path segment of the login
# host, so anything outside this charset is refused rather than URL-encoded.
_MICROSOFT_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,127}$")
_warned_tenants: set[str] = set()


def microsoft_tenant() -> str:
    """The Entra authority segment: ``MICROSOFT_TENANT_ID`` or ``common``.

    Read from the process environment at call time (not import), like
    ``MICROSOFT_MCP_CLIENT_ID``: an env-file edit followed by
    ``POST /settings/reload`` applies without a restart (neither is a Settings
    field, so ``/env set`` does not cover them). A single-tenant Azure app registration rejects the ``/common`` authority
    (AADSTS50194), which is what this setting exists for. A malformed value is
    ignored with one warning per value: the host never changes, and Entra would
    only 400 a bad segment anyway.
    """
    raw = (os.environ.get("MICROSOFT_TENANT_ID") or "").strip()
    if not raw:
        return "common"
    if not _MICROSOFT_TENANT_RE.match(raw):
        if raw not in _warned_tenants:
            _warned_tenants.add(raw)
            logger.warning(
                "MICROSOFT_TENANT_ID %r is not a tenant id, domain or Entra alias; "
                "using the /common authority",
                raw,
            )
        return "common"
    return raw


def _with_microsoft_tenant(descriptor: OAuthProviderDescriptor) -> OAuthProviderDescriptor:
    """Rebase a Microsoft descriptor's three login endpoints onto the configured tenant."""
    if not descriptor.token_uri.startswith(f"{_MICROSOFT_AUTHORITY}/"):
        return descriptor
    tenant = microsoft_tenant()
    if tenant == "common":
        return descriptor
    authority = f"{_MICROSOFT_LOGIN_HOST}/{tenant}"
    return replace(
        descriptor,
        auth_uri=f"{authority}/oauth2/v2.0/authorize",
        token_uri=f"{authority}/oauth2/v2.0/token",
        device_authorization_uri=f"{authority}/oauth2/v2.0/devicecode",
    )


def get_oauth_provider(provider_id: str | None) -> Optional[OAuthProviderDescriptor]:
    """Return the descriptor for ``provider_id`` (case-insensitive), or ``None``.

    Microsoft descriptors come back on the ``MICROSOFT_TENANT_ID`` authority
    when one is set; ``OAUTH_PROVIDERS`` itself always holds the ``/common`` seed.
    """
    if not provider_id:
        return None
    normalized = provider_id.strip().lower()
    if normalized.startswith("mcp:"):
        # Runtime descriptor for a remote MCP server's per-user OAuth, built
        # from its APPROVED, pinned definition (None when missing, unapproved
        # or edited on disk), so every OAuth path fails closed alike.
        from ..core.mcp_oauth import descriptor_for_provider

        return descriptor_for_provider(normalized)
    descriptor = OAUTH_PROVIDERS.get(normalized)
    return _with_microsoft_tenant(descriptor) if descriptor is not None else None


def list_oauth_providers() -> list[OAuthProviderDescriptor]:
    """Return all registered OAuth providers in registration order (tenant applied)."""
    return [_with_microsoft_tenant(d) for d in OAUTH_PROVIDERS.values()]


def is_known_oauth_provider(provider_id: str | None) -> bool:
    return get_oauth_provider(provider_id) is not None


def provider_supports_flow(provider_id: str | None, flow: OAuthFlow) -> bool:
    descriptor = get_oauth_provider(provider_id)
    return descriptor is not None and flow in descriptor.supported_flows


__all__ = [
    "OAUTH_PROVIDERS",
    "OAuthFlow",
    "OAuthProviderDescriptor",
    "GOOGLE_CALENDAR_SCOPES",
    "GOOGLE_GMAIL_SCOPES",
    "GOOGLE_DOCS_CORE_SCOPES",
    "GOOGLE_WORKSPACE_EXTRA_SCOPES",
    "GOOGLE_DOCS_SCOPES",
    "GOOGLE_ANALYTICS_SCOPES",
    "GOOGLE_BUSINESS_PROFILE_SCOPES",
    "GOOGLE_YOUTUBE_SCOPES",
    "GOOGLE_YOUTUBE_READONLY_SCOPES",
    "GOOGLE_YOUTUBE_CREATOR_SCOPES",
    "OUTLOOK_SCOPES",
    # The token endpoints are exported because they are a SECURITY boundary,
    # not a convenience: a token endpoint receives whatever proves the grant,
    # which is the operator's `client_secret` for Google and the user's refresh
    # token for Microsoft (a public client here, with no `client_secret_env`).
    # So every consumer must take the registry's value rather than one carried
    # alongside an account. Copies of these literals are how that goes wrong.
    "GOOGLE_TOKEN_URI",
    "MICROSOFT_TOKEN_URI",
    "get_oauth_provider",
    "list_oauth_providers",
    "is_known_oauth_provider",
    "provider_supports_flow",
]
