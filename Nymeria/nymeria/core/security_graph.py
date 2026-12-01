"""App-only Microsoft Graph client for the security log bot and analyst tools.

Reads Entra sign-ins (interactive, non-interactive and service principal)
and directory audits, Defender alerts and incidents, Identity Protection risk
detections, the Microsoft 365 unified audit log, the Intune device inventory,
and the posture and identity lookups the analyst tools need, all with an
APPLICATION credential (client credentials grant, certificate or client
secret). It is deliberately unrelated to the delegated Outlook login
(``tools/outlook_graph.py``): different app, different consent, no shared
token or scope, so a lapsed mailbox login never blinds the monitor and the
monitor's broad read grants never ride a user's mail session.

Shape:

- :class:`GraphAppCredential` is the plain credential (resolved from the
  vault by ``tools/security_logs.py``; this module never touches the vault).
- :class:`GraphClient` mints and caches tokens (until 60 s before expiry,
  keyed by a digest of the credential) and issues every request (``get``,
  ``post``, ``pages``) through ``core.http_policy.httpx_request_with_policy``
  with redirects off. Hosts are module constants; a response-supplied
  ``@odata.nextLink`` is followed only when it stays on :data:`GRAPH_ROOT`,
  so a bearer token never leaves Graph. The only POSTs are read APIs that
  Graph exposes as actions (an audit log query, a hunting query).
- :func:`collect` runs one collector and NEVER raises: every failure becomes
  a :class:`CollectResult` status (``ok``, ``partial``, ``throttled``,
  ``unauthorized``, ``forbidden``, ``not_configured``, ``error``,
  ``unknown_source``) with a human detail. Events and cursor are usable
  whatever the status.
- The normalisers turn Graph records into :class:`SecurityEvent` with the
  priorities the triage contract asks for. Defender alerts and incidents
  carry ``source_id = id:severity:status`` so a severity rise or status
  change is a NEW event to the bot's dedupe and is delivered again.

Cursor contract (the window-paged sources; ``m365_audit`` differs, below).
The cursor is opaque to the caller. Graph returns sign-ins newest first and
supports no ``$orderby`` for them (directory audits, Defender alerts and
incidents are asked for newest first explicitly; see :data:`SOURCES`), so a
page cap cannot safely stop "early" the way an ascending feed could. Each
pass therefore queries a closed window
``[start, end]``; a pass that drains the window advances the cursor to
``min(end, now - OVERLAP)`` (the overlap re-reads the last minutes so records
Graph publishes late are still caught, and the bot's ``source_id`` dedupe
drops the repeats), while a pass cut short (page cap, ``max_events``,
throttling, time budget) has delivered the newest part of the window and
encodes the undelivered older part in the cursor (``start|gap_end|resume``)
so the next pass fills that gap before moving on. That gap is only trusted
when the records actually arrived newest first: a truncated pass whose
records arrived out of time order keeps the whole window as the gap, because
the delivered set is then not the newest suffix and ``gap_end = oldest``
would skip records. Delivery is therefore at-least-once, and it makes
progress whenever the source pages newest first.

Time budget. A :class:`GraphClient` built with ``deadline_seconds`` starts a
request only while at least :data:`MIN_REQUEST_SECONDS` of budget remain
(before the first page of a source too), caps every request's timeout at the
budget left, and skips the inline 429 wait when it would not leave room for
the retry. A source that never got a page returns ``partial`` with its cursor
unchanged, so the next pass resumes it. :meth:`GraphClient.start_slice`
gives each source of a multi-source pass a fair share of what is left, so one
backlogged source cannot starve the others of their first page.

``m365_audit`` (the unified audit log) is asynchronous ACROSS collects: the
Graph audit log query API runs a job that takes minutes (up to an hour seen
live), so one collect creates a query (cursor ``q:<id>|<start>|<end>|<created>``)
and later collects only check it until it succeeds, then page its records and
move the cursor to ``t:<end>``; a query still pending
:data:`AUDIT_PENDING_MAX_AGE` after its creation counts as failed. A new
query is created only when the next window would add
:data:`AUDIT_MIN_INTERVAL` of new time (the API allows about 200 queries a
day), for the window ``[last_end - AUDIT_OVERLAP, now - AUDIT_LAG]``: the
overlap re-reads records the log publishes hours late (a record survives a
publish latency up to ``AUDIT_LAG + AUDIT_OVERLAP``), the lag keeps the
window end behind the ingestion delay, and the bot's ``source_id`` dedupe
drops the repeats. A failed or vanished query moves the cursor to
``t:<end>|<not_before>``: the same window is asked for again once
:data:`AUDIT_RETRY_BACKOFF` has passed, never sooner and never wider.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from urllib.parse import quote, urlsplit

import httpx

from .security_events import (
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
    SecurityEvent,
    and_list,
    flatten,
    parse_time,
    utcnow,
)

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────

GRAPH_ROOT = "https://graph.microsoft.com"
GRAPH_V1 = GRAPH_ROOT + "/v1.0"
#: The beta endpoint is read ONLY for sign-ins: v1.0 ``signIns`` has no
#: ``signInEventTypes`` (so lists interactive sign-ins only) and no
#: authentication detail (checked live 2026-11-20 and 2026-12-01). The bot's
#: default interactive source stays on v1.0; the analyst lookup and the
#: non-interactive and service principal sources read beta.
GRAPH_BETA = GRAPH_ROOT + "/beta"
LOGIN_ROOT = "https://login.microsoftonline.com"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"

STATUS_OK = "ok"
STATUS_PARTIAL = "partial"
STATUS_THROTTLED = "throttled"
STATUS_UNAUTHORIZED = "unauthorized"
STATUS_FORBIDDEN = "forbidden"
STATUS_NOT_CONFIGURED = "not_configured"
STATUS_ERROR = "error"
STATUS_UNKNOWN_SOURCE = "unknown_source"

#: Re-read window behind "now" so records Graph publishes minutes late are
#: still collected (community figures put Entra log latency at 2 to 7 minutes).
OVERLAP = timedelta(minutes=10)
DEFAULT_LOOKBACK_MINUTES = 60
MAX_LOOKBACK_MINUTES = 30 * 24 * 60  # Entra P1 keeps 30 days
DEFAULT_MAX_EVENTS = 500
MAX_EVENTS_CAP = 5000
DEFAULT_PAGE_CAP = 10
TOKEN_REFRESH_MARGIN_SECONDS = 60
REQUEST_TIMEOUT_SECONDS = 30.0
#: Under a time budget, a request (or an inline 429 retry) is started only
#: while at least this much budget is left; each request's timeout is then
#: capped at what remains, so no request is given less than this.
MIN_REQUEST_SECONDS = 3.0
#: A 429 whose Retry-After is at most this long is waited out inline, once.
INLINE_RETRY_MAX_SECONDS = 5.0
#: How far a later record may be newer than the one before it and still count
#: as "newest first" (absorbs timestamp jitter between Graph partitions).
ORDER_TOLERANCE = timedelta(seconds=60)
#: Identity Protection throttles without a Retry-After header.
DEFAULT_RETRY_AFTER_SECONDS = 60
DETAIL_CAP = 300

# ``m365_audit``: the Graph audit log query API (module docstring). Figures
# checked live 2026-11-20: a query takes 2 to 3 minutes to reach
# ``succeeded``; records page 100 by default and honour ``$top`` up to 999.
M365_AUDIT_SOURCE = "m365_audit"
AUDIT_PERMISSION = "AuditLogsQuery.Read.All"
#: Re-read this far behind the last window end: the unified audit log
#: publishes Exchange, SharePoint and OneDrive records 60 to 90 minutes late,
#: sometimes later. A record is collected only if it is published before a
#: query whose window covers it is created, so ``AUDIT_LAG + AUDIT_OVERLAP``
#: is the publish latency the source tolerates (here 195 minutes). The
#: overlap only re-reads records the bot already deduped.
AUDIT_OVERLAP = timedelta(minutes=180)
#: The window end trails "now" by this much (ingestion lag).
AUDIT_LAG = timedelta(minutes=15)
#: No new query until the next window would add this much new time (query
#: quota: about 48 a day, of the tenant's roughly 200).
AUDIT_MIN_INTERVAL = timedelta(minutes=30)
#: After a failed or vanished query, wait this long before asking again for
#: the same window (a persistent failure must not burn the quota).
AUDIT_RETRY_BACKOFF = timedelta(minutes=30)
#: A query still ``notStarted``/``running`` this long after it was created is
#: treated as failed (same backoff and window retry): a job Graph never
#: finishes would otherwise stall the stream for good with a healthy status.
#: The longest job seen live took about 55 minutes (2026-11-27).
AUDIT_PENDING_MAX_AGE = timedelta(hours=2)
#: ``security_audit_search`` warns when a query's window ends within this
#: much of the query's creation: the audit log publishes Exchange and
#: SharePoint records 60 to 90 minutes late, so those records were likely
#: not ingested when the job ran (a job runs once; re-fetching its records
#: never adds any).
AUDIT_INGESTION_LAG = timedelta(minutes=90)
AUDIT_STATUS_PENDING = ("notStarted", "running")
AUDIT_STATUS_SUCCEEDED = "succeeded"
#: The unified audit log operations the bot collects: mailbox rules and
#: forwarding, delegate and transport-rule changes (the classic business
#: email compromise footprint) and external or anonymous sharing links.
AUDIT_OPERATIONS: tuple[str, ...] = (
    "New-InboxRule",
    "Set-InboxRule",
    "UpdateInboxRules",
    "Set-Mailbox",
    "Add-MailboxPermission",
    "Add-RecipientPermission",
    "New-TransportRule",
    "Set-TransportRule",
    "AnonymousLinkCreated",
    "SharingInvitationCreated",
)
#: Operations that are high priority whatever their parameters.
_AUDIT_ALWAYS_HIGH = frozenset(
    {"add-mailboxpermission", "add-recipientpermission", "new-transportrule", "set-transportrule"}
)
#: Operations high only when an ACTION parameter forwards, redirects, deletes
#: or hides mail (an inbox rule that merely files mail, or a Set-Mailbox that
#: renames, is routine). Matched by exact parameter NAME with a set value:
#: Outlook sends ``AlwaysDeleteOutlookRulesBlob=False`` with every rule and
#: ``SCLDeleteEnabled=False`` rides every Set-Mailbox, so the earlier
#: substring scan of the names marked every rule high (2026-11-23 reports).
_AUDIT_RULE_OPERATIONS = frozenset({"new-inboxrule", "set-inboxrule", "updateinboxrules", "set-mailbox"})
_RULE_FORWARD_PARAMS = frozenset(
    {"forwardto", "forwardasattachmentto", "forwardingsmtpaddress", "forwardingaddress", "delivertomailboxandforward"}
)
_RULE_REDIRECT_PARAMS = frozenset({"redirectto"})
_RULE_DELETE_PARAMS = frozenset({"deletemessage", "softdeletemessage", "permanentdelete"})
#: The remaining action parameters of a rule, rendered with the three sets
#: above in ``detail["actions"]`` so a line shows what the rule DOES even
#: when its long ``params`` value is cut at the render cap. ``RuleActions``
#: is the Outlook client shape (``UpdateInboxRules``): the actions as one
#: JSON value.
_RULE_ACTION_PARAMS = _RULE_FORWARD_PARAMS | _RULE_REDIRECT_PARAMS | _RULE_DELETE_PARAMS | frozenset(
    {
        "movetofolder",
        "copytofolder",
        "markasread",
        "markimportance",
        "flagmessage",
        "applycategory",
        "stopprocessingrules",
        "sendtextmessagenotificationto",
        "ruleactions",
    }
)
#: Folders a rule files mail into to hide it (the business email compromise
#: pattern: move it where nobody looks, often marked read too), matched
#: WHOLE on the last path segment of the folder value, case-insensitively,
#: so "Archived Projects" or "Release Notes" never count. Filing into
#: Deleted Items is a delete, not a hide (owner decision 2026-12-01).
_HIDING_FOLDERS = frozenset(
    {"rss feeds", "rss subscriptions", "archive", "conversation history", "junk email", "junk e-mail", "notes", "sync issues"}
)
_DELETING_FOLDERS = frozenset({"deleted items"})
#: Parameter values that mean "not set": a cleared forward, a false switch.
_UNSET_VALUES = frozenset({"", "false", "$false", "$null", "null", "{}", "()", "[]"})
#: A JSON string literal (the folder names and action types inside a
#: ``RuleActions`` value, read without trusting the value to be valid JSON).
_JSON_STRING_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_RULE_LABEL_ORDER = ("forwards", "redirects", "deletes", "hides")

INCIDENT_PERMISSION = "SecurityIncident.Read.All"
HUNTING_PERMISSION = "ThreatHunting.Read.All"
HUNTING_MAX_DAYS = 30
_SEVERITY_RANK = {"informational": 1, "low": 2, "medium": 3, "high": 4}

#: Privileged directory roles for the posture report, by role TEMPLATE id
#: (``roleAssignments.roleDefinitionId`` equals the template id for built-in
#: roles; ids and names checked against the tenant's roleDefinitions
#: 2026-11-20). Each can take over accounts, mail, policy or devices.
PRIVILEGED_ROLES: dict[str, str] = {
    "62e90394-69f5-4237-9190-012177145e10": "Global Administrator",
    "e8611ab8-c189-46e8-94e1-60213ab1f814": "Privileged Role Administrator",
    "7be44c8a-adaf-4e2a-84d6-ab2649e08a13": "Privileged Authentication Administrator",
    "194ae4cb-b126-40b2-bd5b-6091b380977d": "Security Administrator",
    "29232cdf-9323-42fd-ade2-1d097af3e4de": "Exchange Administrator",
    "f28a1f50-f6e7-4571-818b-6a12f2af6b6c": "SharePoint Administrator",
    "fe930be7-5e62-47db-91af-98c3a49a38b1": "User Administrator",
    "9b895d92-2cd3-44c7-9d02-a6ac2d5ea5c3": "Application Administrator",
    "158c047a-c907-4556-b7ef-446551a6b5f7": "Cloud Application Administrator",
    "c4e39bd9-1100-46d3-8c65-fb160da0071f": "Authentication Administrator",
    "b1be1c3e-b65d-4f19-8427-f6fa0d97feb9": "Conditional Access Administrator",
    "3a2c62db-5318-420d-8d74-23affee5d9d5": "Intune Administrator",
    "729827e3-9c14-49f7-bb1b-9608f156bbb8": "Helpdesk Administrator",
}
POLICY_PERMISSION = "Policy.Read.All"
ROLE_PERMISSION = "RoleManagement.Read.Directory"
DIRECTORY_PERMISSION = "Directory.Read.All"
AUTH_METHOD_PERMISSION = "UserAuthenticationMethod.Read.All"
RISK_PERMISSION = "IdentityRiskEvent.Read.All"

_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_ALERT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
_INCIDENT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_QUERY_ID_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")
#: A user key for ``/users/{key}``: an object id or a UPN (guests carry ``#EXT#``).
_USER_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._%+#@'-]{0,254}$")
_GUID_RE = re.compile(r"^[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$")
_PEM_KEY_RE = re.compile(
    r"-----BEGIN (?:RSA |ENCRYPTED )?PRIVATE KEY-----.+?-----END (?:RSA |ENCRYPTED )?PRIVATE KEY-----",
    re.S,
)

RequestFn = Callable[..., Any]


# ── Credential ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GraphAppCredential:
    """One Entra app registration's client credential.

    Exactly one of ``client_secret`` or ``certificate_pem`` (+ the matching
    ``private_key_pem``; a PEM holding both the certificate and the key also
    works) authenticates. The certificate path is preferred when both are set.
    """

    tenant_id: str
    client_id: str
    client_secret: str = ""
    certificate_pem: str = ""
    private_key_pem: str = ""

    def __repr__(self) -> str:  # never print secret material
        return f"GraphAppCredential(tenant_id={self.tenant_id!r}, client_id={self.client_id!r})"

    @property
    def uses_certificate(self) -> bool:
        return bool(self.certificate_pem.strip())

    def problem(self) -> str:
        """Why this credential cannot be used, or ``""``."""
        if not _TENANT_RE.match(self.tenant_id.strip()):
            return "tenant_id is missing or not a tenant GUID or domain"
        if not _CLIENT_ID_RE.match(self.client_id.strip()):
            return "client_id is missing or not an application (client) id"
        if not self.uses_certificate and not self.client_secret.strip():
            return "neither client_secret nor certificate_pem is saved"
        if self.uses_certificate and not self._private_key_text():
            return "certificate_pem is saved without private_key_pem"
        return ""

    def _private_key_text(self) -> str:
        if self.private_key_pem.strip():
            return self.private_key_pem.strip()
        match = _PEM_KEY_RE.search(self.certificate_pem)
        return match.group(0) if match else ""

    @property
    def cache_key(self) -> tuple[str, str, str]:
        material = "\x1f".join(
            [self.client_secret, self.certificate_pem, self.private_key_pem]
        ).encode("utf-8")
        return (
            self.tenant_id.strip().lower(),
            self.client_id.strip().lower(),
            hashlib.sha256(material).hexdigest(),
        )

    @property
    def token_url(self) -> str:
        return f"{LOGIN_ROOT}/{quote(self.tenant_id.strip(), safe='')}/oauth2/v2.0/token"


class GraphError(Exception):
    """A Graph or token failure already mapped to a collector status."""

    def __init__(
        self,
        status: str,
        detail: str,
        *,
        retry_after: Optional[int] = None,
        http_status: Optional[int] = None,
    ) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.retry_after = retry_after
        self.http_status = http_status


class GraphTransportError(GraphError):
    """A Graph request that got no answer (timeout, reset, refused connection).

    ``reached`` is False for a connect-phase failure (the request never left
    for Graph) and True otherwise, when Graph may still have ACTED on it:
    :func:`create_audit_query` then looks for the query it may have created
    rather than leaving it orphaned.
    """

    def __init__(self, status: str, detail: str, *, reached: bool = True, **kwargs: Any) -> None:
        super().__init__(status, detail, **kwargs)
        self.reached = reached


# ── Token mint ─────────────────────────────────────────────────────────────

_TOKEN_CACHE: dict[tuple[str, str, str], tuple[str, float]] = {}
_TOKEN_LOCK = threading.Lock()


def clear_token_cache() -> None:
    with _TOKEN_LOCK:
        _TOKEN_CACHE.clear()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def client_assertion(credential: GraphAppCredential, *, now: Optional[float] = None) -> str:
    """The RS256 client assertion JWT for the certificate flow.

    Header carries ``x5t#S256`` (base64url SHA-256 thumbprint of the DER
    certificate), which is how Entra finds the uploaded certificate. Raises
    :class:`GraphError` (``unauthorized``) for an unusable or expired
    certificate so the failure names the cause before any request is sent.
    """
    import jwt
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    issued = int(now if now is not None else time.time())
    try:
        cert = x509.load_pem_x509_certificate(credential.certificate_pem.strip().encode("utf-8"))
    except ValueError as exc:
        raise GraphError(STATUS_UNAUTHORIZED, f"certificate_pem is not a PEM certificate ({exc})") from exc
    not_after = cert.not_valid_after_utc
    if not_after.timestamp() <= issued:
        raise GraphError(
            STATUS_UNAUTHORIZED,
            f"the app certificate expired on {not_after:%Y-%m-%d}; upload a new one to the app "
            "registration and save it in the microsoft_security credential",
        )
    try:
        key = serialization.load_pem_private_key(
            credential._private_key_text().encode("utf-8"), password=None
        )
    except (ValueError, TypeError) as exc:
        raise GraphError(
            STATUS_UNAUTHORIZED,
            "private_key_pem is not an unencrypted PEM private key "
            f"({type(exc).__name__})",
        ) from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise GraphError(STATUS_UNAUTHORIZED, "the certificate private key must be RSA (Entra requires RS256)")
    thumbprint = _b64url(cert.fingerprint(hashes.SHA256()))
    claims = {
        "aud": credential.token_url,
        "iss": credential.client_id.strip(),
        "sub": credential.client_id.strip(),
        "jti": str(uuid.uuid4()),
        "nbf": issued,
        "iat": issued,
        "exp": issued + 600,
    }
    return jwt.encode(claims, key, algorithm="RS256", headers={"x5t#S256": thumbprint, "typ": "JWT"})


def _wall_clock() -> float:
    """Default clock (resolved per client, so tests can substitute it)."""
    return time.time()


def _policy_request(method: str, url: str, **kwargs: Any) -> Any:
    """Default transport: the repo's egress policy, redirects off."""
    from .http_policy import httpx_request_with_policy

    response, _chain, _decision = httpx_request_with_policy(
        method, url, follow_redirects=False, **kwargs
    )
    return response


def _json(response: Any) -> Any:
    try:
        return response.json()
    except Exception:
        return None


def _retry_after(response: Any) -> Optional[int]:
    raw = str(response.headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return max(1, int(raw))
    return None


def _graph_error_text(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = flatten(err.get("code"), 80)
            message = flatten(err.get("message"), 200)
            return f"{code}: {message}" if code else message
        if isinstance(err, str):  # token endpoint shape
            description = str(payload.get("error_description") or "").splitlines()
            return flatten(f"{err}: {description[0] if description else ''}", 240)
    return ""


# ── Client ─────────────────────────────────────────────────────────────────


class GraphClient:
    """Token-caching Graph reader. Not thread-safe per instance; cheap to build."""

    def __init__(
        self,
        credential: GraphAppCredential,
        *,
        request: Optional[RequestFn] = None,
        clock: Optional[Callable[[], float]] = None,
        sleep: Callable[[float], None] = time.sleep,
        deadline_seconds: Optional[float] = None,
    ) -> None:
        self.credential = credential
        self._request = request or _policy_request
        self._clock = clock or _wall_clock
        self._sleep = sleep
        self._deadline = self._clock() + deadline_seconds if deadline_seconds else None
        self._slice_end: Optional[float] = None

    # budget

    def start_slice(self, share: int) -> None:
        """Bound the next source to ``1/share`` of the budget left.

        Call before each source of a multi-source pass with the number of
        sources still to read (this one included), so time an early source
        leaves unused flows to the later ones and none is starved of its
        first page. A no-op without a deadline.
        """
        if self._deadline is None:
            return
        now = self._clock()
        self._slice_end = now + max(0.0, self._deadline - now) / max(1, share)

    def _left(self) -> Optional[float]:
        """Seconds until the nearer of the deadline and the slice end."""
        ends = [end for end in (self._deadline, self._slice_end) if end is not None]
        return min(ends) - self._clock() if ends else None

    def out_of_time(self) -> bool:
        """True when too little budget is left to start another request."""
        left = self._left()
        return left is not None and left < MIN_REQUEST_SECONDS

    def _request_timeout(self) -> float:
        """The per-request timeout: the usual cap, never past the deadline.

        Capped by the whole-pass deadline, not the slice, so a request a
        source has started may finish in time the later sources would
        otherwise share, but never past the deadline. Requests start only
        while :data:`MIN_REQUEST_SECONDS` remain, so this is at least that.
        """
        if self._deadline is None:
            return REQUEST_TIMEOUT_SECONDS
        left = self._deadline - self._clock()
        return max(MIN_REQUEST_SECONDS, min(REQUEST_TIMEOUT_SECONDS, left))

    def _budget_error(self) -> GraphError:
        return GraphError(
            STATUS_PARTIAL,
            "the time budget for this collect ran out before this source was fully read; "
            "the rest follows in the next collect",
        )

    # token

    def token(self, *, force: bool = False) -> str:
        problem = self.credential.problem()
        if problem:
            raise GraphError(STATUS_NOT_CONFIGURED, f"microsoft_security credential: {problem}")
        key = self.credential.cache_key
        now = self._clock()
        if not force:
            with _TOKEN_LOCK:
                cached = _TOKEN_CACHE.get(key)
            if cached and now < cached[1] - TOKEN_REFRESH_MARGIN_SECONDS:
                return cached[0]
        form = {
            "client_id": self.credential.client_id.strip(),
            "scope": GRAPH_SCOPE,
            "grant_type": "client_credentials",
        }
        if self.credential.uses_certificate:
            form["client_assertion_type"] = _ASSERTION_TYPE
            form["client_assertion"] = client_assertion(self.credential, now=now)
        else:
            form["client_secret"] = self.credential.client_secret.strip()
        try:
            response = self._request(
                "POST",
                self.credential.token_url,
                data=form,
                headers={"Accept": "application/json"},
                timeout=self._request_timeout(),
            )
        except Exception as exc:
            raise GraphError(STATUS_ERROR, f"token request failed: {type(exc).__name__}: {flatten(exc, 200)}") from exc
        payload = _json(response)
        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code == 429:
            raise GraphError(
                STATUS_THROTTLED,
                "the Entra token endpoint is throttling this app",
                retry_after=_retry_after(response) or DEFAULT_RETRY_AFTER_SECONDS,
                http_status=429,
            )
        if status_code != 200 or not isinstance(payload, dict) or not payload.get("access_token"):
            reason = _graph_error_text(payload) or f"HTTP {status_code}"
            status = STATUS_UNAUTHORIZED if status_code in (400, 401, 403) else STATUS_ERROR
            raise GraphError(
                status,
                f"Entra refused the app credential ({reason}). Check tenant_id, client_id and "
                "that the secret or certificate is current on the app registration",
                http_status=status_code,
            )
        token = str(payload["access_token"])
        try:
            expires_in = int(payload.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        with _TOKEN_LOCK:
            _TOKEN_CACHE[key] = (token, now + max(expires_in, TOKEN_REFRESH_MARGIN_SECONDS + 1))
        return token

    def _drop_token(self) -> None:
        with _TOKEN_LOCK:
            _TOKEN_CACHE.pop(self.credential.cache_key, None)

    # requests

    def get(
        self,
        path_or_url: str,
        params: Optional[dict[str, Any]] = None,
        *,
        permission: str = "",
    ) -> dict[str, Any]:
        """One GET. ``path_or_url`` is a ``/v1.0/...`` path or a Graph nextLink.

        Raises :class:`GraphError` with the mapped status; a 401 retries once
        with a freshly minted token, a short 429 is waited out once. Under a
        time budget, every request (the token mint and each retry included)
        starts only while :meth:`out_of_time` is False, else this raises
        ``partial``; a 429 wait that would leave no room for the retry is
        skipped and the 429 is returned as ``throttled``.
        """
        return self._send("GET", path_or_url, params=params, permission=permission)

    def post(self, path: str, body: dict[str, Any], *, permission: str = "") -> dict[str, Any]:
        """One POST of a JSON body to a ``/v1.0/...`` path (a Graph read
        exposed as an action, such as an audit log query or a hunting
        query); same retries and mapping as :meth:`get`. A 200 or 201 body
        is returned."""
        return self._send("POST", path, body=body, permission=permission)

    def _send(
        self,
        method: str,
        path_or_url: str,
        *,
        params: Optional[dict[str, Any]] = None,
        body: Optional[dict[str, Any]] = None,
        permission: str = "",
    ) -> dict[str, Any]:
        if path_or_url.startswith("/"):
            url = GRAPH_ROOT + path_or_url
        else:
            url = path_or_url
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.netloc.lower() != urlsplit(GRAPH_ROOT).netloc:
                # A nextLink is response-supplied: following it off-host would
                # hand the bearer token to whoever wrote the response.
                raise GraphError(STATUS_ERROR, "Graph returned a next-page link off graph.microsoft.com; refused")
            params = None
        refreshed = False
        waited = False
        while True:
            if self.out_of_time():
                raise self._budget_error()
            token = self.token(force=refreshed)
            if self.out_of_time():  # a slow token mint can spend the rest
                raise self._budget_error()
            kwargs: dict[str, Any] = {"params": params}
            if body is not None:
                kwargs["json"] = body
            try:
                response = self._request(
                    method,
                    url,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    timeout=self._request_timeout(),
                    **kwargs,
                )
            except GraphError:
                raise
            except Exception as exc:
                raise GraphTransportError(
                    STATUS_ERROR,
                    f"Graph request failed: {type(exc).__name__}: {flatten(exc, 200)}",
                    reached=not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)),
                ) from exc
            status_code = int(getattr(response, "status_code", 0) or 0)
            if status_code in (200, 201):
                payload = _json(response)
                if not isinstance(payload, dict):
                    raise GraphError(STATUS_ERROR, "Graph returned a non-JSON body", http_status=status_code)
                return payload
            reason = _graph_error_text(_json(response)) or f"HTTP {status_code}"
            if status_code == 401 and not refreshed:
                self._drop_token()
                refreshed = True
                continue
            if status_code == 429:
                retry_after = _retry_after(response)
                left = self._left()
                fits = left is None or (retry_after or 0) + MIN_REQUEST_SECONDS <= left
                if (
                    not waited
                    and retry_after is not None
                    and retry_after <= INLINE_RETRY_MAX_SECONDS
                    and fits
                ):
                    waited = True
                    self._sleep(float(retry_after))
                    continue
                raise GraphError(
                    STATUS_THROTTLED,
                    f"Graph is throttling this app ({reason})",
                    retry_after=retry_after or DEFAULT_RETRY_AFTER_SECONDS,
                    http_status=429,
                )
            if status_code == 401:
                raise GraphError(
                    STATUS_UNAUTHORIZED,
                    f"Graph rejected the app token ({reason}); check the app registration and admin consent",
                    http_status=401,
                )
            if status_code == 403:
                need = f" Needs application permission {permission} with admin consent." if permission else ""
                raise GraphError(
                    STATUS_FORBIDDEN,
                    f"Graph refused access, a missing permission or licence ({reason}).{need}",
                    http_status=403,
                )
            if status_code == 404:
                raise GraphError(STATUS_ERROR, f"not found ({reason})", http_status=404)
            raise GraphError(STATUS_ERROR, f"Graph error HTTP {status_code} ({reason})", http_status=status_code)

    def pages(
        self,
        path: str,
        params: dict[str, Any],
        *,
        permission: str = "",
        page_cap: int = DEFAULT_PAGE_CAP,
        item_cap: int = 0,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Every item across ``@odata.nextLink`` pages; returns (items, truncated).

        ``truncated`` is True when a page cap, item cap or the time budget
        stopped paging while more pages remained. A failure on a later page
        propagates as :class:`GraphError` with ``partial_items`` attached. A
        budget already spent before the FIRST page raises ``partial`` (with
        no items), so the caller keeps its cursor rather than reading the
        window as empty.
        """
        items: list[dict[str, Any]] = []
        next_ref: Optional[str] = path
        next_params: Optional[dict[str, Any]] = params
        pages_read = 0
        while next_ref:
            if pages_read >= max(1, page_cap) or (item_cap and len(items) >= item_cap):
                return items, True
            if self.out_of_time():
                if not pages_read:
                    error = self._budget_error()
                    error.partial_items = items  # type: ignore[attr-defined]
                    raise error
                return items, True
            try:
                payload = self.get(next_ref, next_params, permission=permission)
            except GraphError as exc:
                exc.partial_items = items  # type: ignore[attr-defined]
                raise
            pages_read += 1
            value = payload.get("value")
            if isinstance(value, list):
                items.extend(v for v in value if isinstance(v, dict))
            link = payload.get("@odata.nextLink")
            next_ref = link if isinstance(link, str) and link else None
            next_params = None
        return items, False


# ── Field helpers ──────────────────────────────────────────────────────────


def _s(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _bool_text(value: Any) -> str:
    return ("true" if value else "false") if isinstance(value, bool) else ""


def _graph_time(moment: datetime, *, ceil: bool = False) -> str:
    """Graph filter literal (whole seconds, UTC). ``ceil`` rounds up so a
    ``le`` bound never excludes a fractional-second record at the edge."""
    moment = moment.astimezone(timezone.utc)
    if ceil and moment.microsecond:
        moment = moment.replace(microsecond=0) + timedelta(seconds=1)
    return moment.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat()


def odata_quote(value: str) -> str:
    """An OData string literal (single quotes doubled)."""
    return "'" + str(value).replace("'", "''") + "'"


# ── Normalisers ────────────────────────────────────────────────────────────

_RISKY = {"medium", "high"}
#: The analyst-facing sign-in type names and the beta ``signInEventTypes``
#: value each selects, in the order a filter clause lists them.
SIGNIN_TYPES: dict[str, str] = {
    "interactive": "interactiveUser",
    "non_interactive": "nonInteractiveUser",
    "service_principal": "servicePrincipal",
    "managed_identity": "managedIdentity",
}
#: Precedence when reading a record's ``signInEventTypes`` (the first present
#: is the event's ``signin_type``): the workload kinds before the user kinds,
#: the reverse of the filter order. v1.0 records carry no types.
_SIGNIN_TYPES = tuple(reversed(SIGNIN_TYPES.values()))
_AUTH_REQUIREMENTS = {"multifactorauthentication": "mfa", "singlefactorauthentication": "single"}


def _auth_text(record: dict[str, Any]) -> str:
    """``mfa: Password + Passkey (device-bound)``: the requirement Entra
    applied and the methods whose step SUCCEEDED (deduped, in order), from a
    beta record's ``authenticationRequirement`` and ``authenticationDetails``
    (v1.0 records carry neither, checked live 2026-12-01)."""
    details = record.get("authenticationDetails")
    steps = [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []
    methods = list(
        dict.fromkeys(
            _s(step.get("authenticationMethod"))
            for step in steps
            if step.get("succeeded") is True and _s(step.get("authenticationMethod"))
        )
    )
    requirement = _s(record.get("authenticationRequirement")).lower()
    requirement = _AUTH_REQUIREMENTS.get(requirement, requirement)
    if requirement and methods:
        return f"{requirement}: " + " + ".join(methods)
    return requirement or " + ".join(methods)


def _device_text(device: dict[str, Any]) -> str:
    """``managed compliant``, ``unmanaged``, ...: the Entra device flags in
    one detail key (the bot's ``_tag_device`` reads these words)."""
    words = []
    if isinstance(device.get("isManaged"), bool):
        words.append("managed" if device["isManaged"] else "unmanaged")
    if isinstance(device.get("isCompliant"), bool):
        words.append("compliant" if device["isCompliant"] else "noncompliant")
    return " ".join(words)


def normalize_signin(record: dict[str, Any]) -> SecurityEvent:
    """A sign-in from v1.0 or beta ``signIns``.

    Detail contract with the bot: ``signin_type`` is present only for a beta
    record (``interactiveUser``, ``nonInteractiveUser``, ``servicePrincipal``
    or ``managedIdentity``), ``error_code`` is always present as a string
    (``"0"`` on success), ``country`` is the sign-in location and ``device``
    holds the managed/compliant words. The SecurityEvent detail keeps 12
    keys and this dict has exactly 12, so a new key must replace one.
    """
    status = record.get("status") if isinstance(record.get("status"), dict) else {}
    device = record.get("deviceDetail") if isinstance(record.get("deviceDetail"), dict) else {}
    location = record.get("location") if isinstance(record.get("location"), dict) else {}
    try:
        code = int(status.get("errorCode") or 0)
    except (TypeError, ValueError):
        code = -1
    success = code == 0
    types = record.get("signInEventTypes") if isinstance(record.get("signInEventTypes"), list) else []
    signin_type = next((t for t in _SIGNIN_TYPES if t in types), "")
    workload = signin_type in ("servicePrincipal", "managedIdentity")
    upn = _s(record.get("userPrincipalName")) or _s(record.get("userDisplayName"))
    app = _s(record.get("appDisplayName"))
    resource = _s(record.get("resourceDisplayName"))
    if workload:
        actor = _s(record.get("servicePrincipalName")) or app
        target = resource
    else:
        actor, target = upn, app
    risk = _s(record.get("riskLevelDuringSignIn")).lower()
    failure = _s(status.get("failureReason"))
    result = "success" if success else f"failure {code}" + (f" {failure}" if failure else "")
    detail = {
        "result": result,
        "error_code": str(code),
        "signin_type": signin_type,
        "country": _s(location.get("countryOrRegion")),
        "app": app,
        "resource": resource,
        "client_app": _s(record.get("clientAppUsed")),
        "device": _device_text(device),
        "os": _s(device.get("operatingSystem")),
        "risk": risk if risk and risk not in {"none", "hidden"} else "",
        "ca": _s(record.get("conditionalAccessStatus")),
        "auth": _auth_text(record),
    }
    verb = "succeeded" if success else "failed"
    if workload:
        noun = "Service principal" if signin_type == "servicePrincipal" else "Managed identity"
        summary = f"{noun} sign-in by {actor or 'unknown app'} to {target or 'a resource'} {verb}"
    else:
        prefix = "Non-interactive sign-in" if signin_type == "nonInteractiveUser" else "Sign-in"
        summary = f"{prefix} by {actor or 'unknown user'} to {app or 'an app'} {verb}"
    if not success and failure:
        summary += f": {failure}"
    return SecurityEvent(
        source="entra_signin",
        kind="signin_success" if success else "signin_failure",
        event_time=parse_time(record.get("createdDateTime")) or utcnow(),
        summary=summary,
        source_id=_s(record.get("id")),
        priority=PRIORITY_HIGH if risk in _RISKY else PRIORITY_NORMAL,
        actor=actor,
        host=_s(device.get("displayName")),
        ip=_s(record.get("ipAddress")),
        target=target,
        detail=detail,
    )


def _audit_is_high(activity: str) -> bool:
    """The directory-audit activities the triage contract escalates."""
    a = activity.lower()
    if "member to role" in a and (a.startswith("add") or "activation" in a):
        return True  # privileged role assignment (direct, eligible, PIM, scoped)
    if "deleted security info" in a or "authentication methods policy reset" in a:
        return True  # auth or MFA method removed or reset
    if "authentication method" in a and any(w in a for w in ("delete", "remove", "reset")):
        return True
    if a.startswith("reset password (by admin)") or "re-register mfa" in a:
        return True
    if "consent to application" in a or "add delegated permission grant" in a:
        return True
    if "add app role assignment to service principal" in a:
        return True
    if "certificates and secrets management" in a or "add service principal credentials" in a:
        return True  # app credential (certificate or secret) added
    if "conditional access policy" in a or "named location" in a or "security defaults" in a:
        return True
    return a in {"add user", "delete user", "hard delete user"}


#: Activities whose modified-property VALUES go on the event line
#: (``changes=``): what was consented to, which app role, which credential,
#: what a policy now says. Other activities keep the property names only
#: (``changed=``); the analyst tool's ``detail="full"`` prints every value.
_AUDIT_VALUE_ACTIVITIES = (
    "consent to application",
    "permission grant",
    "permissiongrant",
    "app role assignment",
    "update service principal",
    "update application",
    "service principal credentials",
    "certificates and secrets",
    "conditional access policy",
    "named location",
)
_CHANGE_VALUE_CAP = 80


def _audit_shows_values(activity: str) -> bool:
    a = activity.lower()
    return any(marker in a for marker in _AUDIT_VALUE_ACTIVITIES)


def _json_text(raw: Any) -> str:
    """A ``modifiedProperties`` value as plain text. Graph encodes each value
    as JSON inside a string (``"\\"Enabled\\""``, ``"[\\"a\\",\\"b\\"]"``): a
    string decodes to itself, a list to its items, anything else stays
    compact JSON; text that is not JSON is kept as is."""
    if raw is None:
        return ""
    text = str(raw)
    try:
        value = json.loads(text)
    except ValueError:
        return text
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ", ".join(v if isinstance(v, str) else json.dumps(v, separators=(",", ":")) for v in value)
    return json.dumps(value, separators=(",", ":"))


def directory_audit_changes(record: dict[str, Any]) -> list[tuple[str, str, str]]:
    """Every ``(property, old, new)`` across a directory audit's targets, in
    order, values decoded by :func:`_json_text` (uncapped: callers cap)."""
    changes: list[tuple[str, str, str]] = []
    for target in record.get("targetResources") or []:
        if not isinstance(target, dict):
            continue
        for prop in target.get("modifiedProperties") or []:
            if isinstance(prop, dict) and _s(prop.get("displayName")):
                changes.append((_s(prop.get("displayName")), _json_text(prop.get("oldValue")), _json_text(prop.get("newValue"))))
    return changes


def change_text(name: str, old: str, new: str, cap: int) -> str:
    """``Name: new`` (added), ``Name: old -> new`` (changed) or
    ``Name: old -> (removed)``, each value flattened to ``cap``."""
    old, new = flatten(old, cap), flatten(new, cap)
    if old and old != new:
        return f"{flatten(name, 80)}: {old} -> {new or '(removed)'}"
    return f"{flatten(name, 80)}: {new}"


def _target_name(target: dict[str, Any]) -> str:
    return _s(target.get("userPrincipalName")) or _s(target.get("displayName")) or _s(target.get("id"))


def normalize_directory_audit(record: dict[str, Any]) -> SecurityEvent:
    """A directory audit. ``target`` is the FIRST target (the summary's "on
    X"); when there are several, ``detail["targets"]`` names them all, since
    the second target is often the one that matters (the user an app role
    was granted to)."""
    initiated = record.get("initiatedBy") if isinstance(record.get("initiatedBy"), dict) else {}
    user = initiated.get("user") if isinstance(initiated.get("user"), dict) else {}
    app = initiated.get("app") if isinstance(initiated.get("app"), dict) else {}
    actor = _s(user.get("userPrincipalName")) or _s(user.get("displayName"))
    if not actor and app:
        actor = "app:" + (_s(app.get("displayName")) or _s(app.get("servicePrincipalName")) or _s(app.get("appId")))
    targets = [t for t in (record.get("targetResources") or []) if isinstance(t, dict)]
    first = targets[0] if targets else {}
    target = _target_name(first)
    if len(targets) > 1:
        target += f" (+{len(targets) - 1} more)"
    names = list(dict.fromkeys(name for name in map(_target_name, targets) if name))
    all_targets = ""
    if len(targets) > 1:
        all_targets = ", ".join(names[:8]) + (f" (+{len(names) - 8} more)" if len(names) > 8 else "")
    changes = directory_audit_changes(record)
    activity = _s(record.get("activityDisplayName"))
    category = _s(record.get("category"))
    result = _s(record.get("result"))
    detail = {
        "activity": activity,
        "category": category,
        "result": result,
        "reason": _s(record.get("resultReason")),
        "target_type": _s(first.get("type")),
        "targets": all_targets,
        "service": _s(record.get("loggedByService")),
        "changed": ", ".join(dict.fromkeys(name for name, _, _ in changes))[:300],
        "changes": (
            "; ".join(change_text(name, old, new, _CHANGE_VALUE_CAP) for name, old, new in changes)[:500]
            if _audit_shows_values(activity)
            else ""
        ),
        "actor_app": _s(app.get("displayName")) if user else "",
    }
    summary = f"{activity or 'Directory change'} by {actor or 'unknown'}"
    if target:
        summary += f" on {target}"
    if result and result.lower() != "success":
        summary += f" ({result})"
    kind_slug = re.sub(r"[^a-z0-9]+", "_", category.lower()).strip("_") or "other"
    return SecurityEvent(
        source="entra_audit",
        kind=f"audit_{kind_slug}"[:64],
        event_time=parse_time(record.get("activityDateTime")) or utcnow(),
        summary=summary,
        source_id=_s(record.get("id")),
        priority=PRIORITY_HIGH if _audit_is_high(activity) else PRIORITY_NORMAL,
        actor=actor,
        host="",
        ip=_s(user.get("ipAddress")),
        target=target,
        detail=detail,
    )


def _evidence_list(record: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in (record.get("evidence") or []) if isinstance(e, dict)]


def _evidence_type(item: dict[str, Any]) -> str:
    raw = _s(item.get("@odata.type"))
    return raw.rsplit(".", 1)[-1] if raw else "evidence"


def _evidence_identity(record: dict[str, Any]) -> tuple[str, str, str, str]:
    """(actor, host, ip, target) from an alert's evidence."""
    actor = host = ip = target = ""
    for item in _evidence_list(record):
        kind = _evidence_type(item).lower()
        account = item.get("userAccount") if isinstance(item.get("userAccount"), dict) else {}
        if not actor and account:
            actor = _s(account.get("userPrincipalName")) or _s(account.get("accountName"))
        if not host and kind.startswith("deviceevidence"):
            host = _s(item.get("deviceDnsName")) or _s(item.get("hostName"))
        if not ip and kind.startswith("ipevidence"):
            ip = _s(item.get("ipAddress"))
        if not target:
            file_details = item.get("fileDetails") if isinstance(item.get("fileDetails"), dict) else {}
            target = (
                _s(file_details.get("fileName"))
                or _s(item.get("url"))
                or _s(item.get("mailboxPrimaryAddress"))
            )
    return actor, host, ip, target


def _change_id(record: dict[str, Any]) -> str:
    """``id:severity:status``: a severity or status change is a new event."""
    return f"{_s(record.get('id'))}:{_s(record.get('severity')).lower()}:{_s(record.get('status')).lower()}"


def _date(value: Any) -> str:
    moment = parse_time(value)
    return f"{moment:%Y-%m-%d %H:%M}Z" if moment else ""


def normalize_alert(record: dict[str, Any]) -> SecurityEvent:
    """A Defender alert, timed by its LAST UPDATE (the collect window field):
    a redelivered alert whose severity rose or status changed carries the
    time of that change, and the plain id stays in ``detail["alert_id"]``
    for ``security_alert_detail``."""
    severity = _s(record.get("severity")).lower()
    actor, host, ip, target = _evidence_identity(record)
    mitre = record.get("mitreTechniques") or []
    detail = {
        "severity": severity,
        "status": _s(record.get("status")),
        "alert_id": _s(record.get("id")),
        "category": _s(record.get("category")),
        "service": _s(record.get("serviceSource")),
        "detection": _s(record.get("detectionSource")),
        "incident": _s(record.get("incidentId")),
        "classification": _s(record.get("classification")),
        "determination": _s(record.get("determination")),
        "created": _date(record.get("createdDateTime")),
        "mitre": ", ".join(_s(m) for m in mitre if _s(m))[:200] if isinstance(mitre, list) else "",
        "evidence": str(len(_evidence_list(record))) if _evidence_list(record) else "",
    }
    title = _s(record.get("title")) or "Defender alert"
    return SecurityEvent(
        source="defender",
        kind="alert",
        event_time=parse_time(record.get("lastUpdateDateTime") or record.get("createdDateTime")) or utcnow(),
        summary=f"Defender alert ({severity or 'unknown'}): {title}",
        source_id=_change_id(record),
        priority=PRIORITY_HIGH if severity in _RISKY else PRIORITY_NORMAL,
        actor=actor,
        host=host,
        ip=ip,
        target=target,
        detail=detail,
    )


def normalize_incident(record: dict[str, Any]) -> SecurityEvent:
    """A Defender incident (``$expand=alerts`` gives the alert count), timed
    by its last update and keyed ``id:severity:status`` like an alert."""
    severity = _s(record.get("severity")).lower()
    alerts = [a for a in (record.get("alerts") or []) if isinstance(a, dict)] if isinstance(record.get("alerts"), list) else []
    tags = [t for t in list(record.get("systemTags") or []) + list(record.get("customTags") or []) if _s(t)]
    detail = {
        "severity": severity,
        "status": _s(record.get("status")),
        "incident_id": _s(record.get("id")),
        "alerts": str(len(alerts)) if alerts else "",
        "alert_severities": ", ".join(sorted({_s(a.get("severity")).lower() for a in alerts if _s(a.get("severity"))})),
        "assigned": _s(record.get("assignedTo")),
        "classification": _s(record.get("classification")),
        "determination": _s(record.get("determination")),
        "created": _date(record.get("createdDateTime")),
        "tags": ", ".join(_s(t) for t in tags)[:200],
    }
    title = _s(record.get("displayName")) or "Defender incident"
    return SecurityEvent(
        source="incident",
        kind="incident",
        event_time=parse_time(record.get("lastUpdateDateTime") or record.get("createdDateTime")) or utcnow(),
        summary=f"Defender incident ({severity or 'unknown'}, {_s(record.get('status')) or 'unknown'}): {title}",
        source_id=_change_id(record),
        priority=PRIORITY_HIGH if severity in _RISKY else PRIORITY_NORMAL,
        detail=detail,
    )


def _audit_pairs(audit: dict[str, Any], key: str) -> list[tuple[str, str]]:
    """``[(Name, Value)]`` from an audit record's ``Parameters`` or
    ``OperationProperties`` list (the Exchange admin and inbox-rule shapes),
    values RAW: :func:`_rule_labels` classifies on the whole value (a display
    cut once hid a ForwardToRecipients behind a long folder id); the caller
    caps them for display."""
    pairs: list[tuple[str, str]] = []
    for item in audit.get(key) or []:
        if isinstance(item, dict):
            name = _s(item.get("Name"))
            if name:
                value = item.get("Value")
                pairs.append((name, "" if value is None else str(value)))
    return pairs


def _modified_property_pairs(audit: dict[str, Any]) -> list[tuple[str, str]]:
    """``[(Name, Value)]`` for an AzureActiveDirectory record, which keeps its
    data in ``ModifiedProperties`` (``Name``, ``NewValue``, ``OldValue``) and
    the ``additionalDetails`` JSON inside ``ExtendedProperties`` rather than
    in ``Parameters`` (checked live 2026-12-01)."""
    pairs: list[tuple[str, str]] = []
    for item in audit.get("ModifiedProperties") or []:
        if isinstance(item, dict) and _s(item.get("Name")):
            new, old = flatten(item.get("NewValue"), 200), flatten(item.get("OldValue"), 200)
            value = f"{new} (was {old})" if old.lower() not in _UNSET_VALUES and old != new else new
            pairs.append((_s(item.get("Name")), value))
    for item in audit.get("ExtendedProperties") or []:
        if isinstance(item, dict) and _s(item.get("Name")) == "additionalDetails":
            try:
                details = json.loads(str(item.get("Value") or ""))
            except ValueError:
                details = None
            if isinstance(details, dict):
                pairs.extend((str(k), flatten(v, 200)) for k, v in details.items() if _s(k))
    return pairs


def _aad_target(audit: dict[str, Any], named: dict[str, str]) -> str:
    """The user an AzureActiveDirectory record acted on: ``User.UPN`` from its
    modified properties, else a UPN-shaped ``Target[]`` id, else the first."""
    if named.get("user.upn"):
        return named["user.upn"]
    ids = [_s(t.get("ID")) for t in (audit.get("Target") or []) if isinstance(t, dict) and _s(t.get("ID"))]
    return next((i for i in ids if "@" in i), ids[0] if ids else "")


def _folder_leaf(value: str) -> str:
    """``rss feeds`` from ``user@x:\\Inbox\\RSS Feeds`` (a MoveToFolder value)."""
    return re.split(r"[\\/:]", value)[-1].strip().lower()


def _rule_labels(operation: str, pairs: list[tuple[str, str]]) -> list[str]:
    """What a mailbox-rule operation does to mail, from its ACTION parameters
    (RAW values): ``forwards``, ``redirects``, ``deletes`` (a delete action,
    or filing into Deleted Items) and ``hides`` (filing into a folder nobody
    reads, such as RSS Feeds or Archive; marking read is not required).
    Empty for a rule that merely files elsewhere, flags or categorises, and
    for every other operation."""
    if operation.lower() not in _AUDIT_RULE_OPERATIONS:
        return []
    named = {name.lower(): value for name, value in pairs}
    found: set[str] = set()
    for name, value in named.items():
        if value.strip().lower() in _UNSET_VALUES:
            continue
        if name in _RULE_FORWARD_PARAMS:
            found.add("forwards")
        elif name in _RULE_REDIRECT_PARAMS:
            found.add("redirects")
        elif name in _RULE_DELETE_PARAMS:
            found.add("deletes")
    # Folder names: the MoveToFolder value (PowerShell shape) and every string
    # literal of the RuleActions JSON (the Outlook client shape, which carries
    # the actions as that one value), each compared WHOLE on its last path
    # segment, so "Archived Projects" or "Release Notes" never match.
    actions = named.get("ruleactions", "")
    folders = {_folder_leaf(named.get("movetofolder", ""))} | {_folder_leaf(s) for s in _JSON_STRING_RE.findall(actions)}
    if folders & _HIDING_FOLDERS:
        found.add("hides")
    if folders & _DELETING_FOLDERS:
        found.add("deletes")
    lowered = actions.lower()
    for marker, label in (("forward", "forwards"), ("redirect", "redirects"), ("delete", "deletes")):
        if marker in lowered:
            found.add(label)
    return [label for label in _RULE_LABEL_ORDER if label in found]


def normalize_audit_record(record: dict[str, Any]) -> SecurityEvent:
    """A unified audit log record (Graph ``auditLogRecord``): the typed top
    level plus the service's own ``auditData`` (Management Activity schema,
    checked live 2026-11-20: Exchange carries ``ClientIPAddress`` and
    ``Parameters``, SharePoint ``ClientIP``, ``ObjectId`` and
    ``SourceFileName``; AzureActiveDirectory ``ModifiedProperties``). The
    detail dict has exactly the 12 keys SecurityEvent keeps."""
    audit = record.get("auditData") if isinstance(record.get("auditData"), dict) else {}
    operation = _s(record.get("operation")) or _s(audit.get("Operation"))
    actor = _s(record.get("userPrincipalName")) or _s(audit.get("UserId")) or _s(audit.get("MailboxOwnerUPN"))
    ip = (
        _s(record.get("clientIp"))
        or _s(audit.get("ClientIP"))
        or _s(audit.get("ClientIPAddress"))
        or _s(audit.get("ActorIpAddress"))
    )
    raw_pairs = _audit_pairs(audit, "Parameters") + _audit_pairs(audit, "OperationProperties")
    pairs = [(name, flatten(value, 200)) for name, value in raw_pairs]
    if not pairs:
        raw_pairs = pairs = _modified_property_pairs(audit)
    named = {name.lower(): value for name, value in pairs}
    obj = _s(record.get("objectId")) or _s(audit.get("ObjectId"))
    target = (
        _s(audit.get("TargetUserOrGroupName"))
        or named.get("name", "")
        or _s(audit.get("SourceFileName"))
        or _aad_target(audit, named)
        or obj
    )
    labels = _rule_labels(operation, raw_pairs)
    high = operation.lower() in _AUDIT_ALWAYS_HIGH or bool(labels)
    rule = operation.lower() in _AUDIT_RULE_OPERATIONS
    detail = {
        "operation": operation,
        "service": _s(record.get("service")) or _s(audit.get("Workload")),
        "record_type": _s(record.get("auditLogRecordType")),
        "result": _s(audit.get("ResultStatus")),
        "actions": "; ".join(f"{name}={value}" for name, value in pairs if name.lower() in _RULE_ACTION_PARAMS)[:300] if rule else "",
        "params": "; ".join(f"{name}={value}" for name, value in pairs)[:300],
        "target_type": _s(audit.get("TargetUserOrGroupType")),
        "object": obj,
        "user_type": _s(record.get("userType")),
        "client_app": _s(audit.get("ClientInfoString")) or _s(audit.get("ApplicationDisplayName")),
        "sharing_scope": _s(audit.get("SharingLinkScope")),
        "external": _bool_text(audit.get("ExternalAccess")),
    }
    summary = f"M365 audit {operation or 'event'} by {actor or 'unknown'}"
    if target:
        summary += f" on {target}"
    if labels:
        summary += f" ({and_list(labels)} mail)"
    kind = re.sub(r"[^a-z0-9]+", "_", operation.lower()).strip("_") or "audit"
    return SecurityEvent(
        source=M365_AUDIT_SOURCE,
        kind=f"audit_{kind}"[:64],
        event_time=parse_time(record.get("createdDateTime") or audit.get("CreationTime")) or utcnow(),
        summary=summary,
        source_id=_s(record.get("id")) or _s(audit.get("Id")),
        priority=PRIORITY_HIGH if high else PRIORITY_NORMAL,
        actor=actor,
        ip=ip,
        target=target,
        detail=detail,
    )


def normalize_risk_detection(record: dict[str, Any]) -> SecurityEvent:
    level = _s(record.get("riskLevel")).lower()
    location = record.get("location") if isinstance(record.get("location"), dict) else {}
    event_type = _s(record.get("riskEventType")) or "risk"
    upn = _s(record.get("userPrincipalName")) or _s(record.get("userDisplayName"))
    detail = {
        "risk": level,
        "state": _s(record.get("riskState")),
        "risk_detail": _s(record.get("riskDetail")),
        "timing": _s(record.get("detectionTimingType")),
        "activity": _s(record.get("activity")),
        "country": _s(location.get("countryOrRegion")),
        "detected_by": _s(record.get("source")),
    }
    return SecurityEvent(
        source="identity_risk",
        kind=re.sub(r"[^a-z0-9_]+", "_", event_type.lower())[:64] or "risk",
        event_time=parse_time(record.get("detectedDateTime") or record.get("activityDateTime")) or utcnow(),
        summary=f"Risk detection {event_type} ({level or 'unknown'}) for {upn or 'unknown user'}",
        source_id=_s(record.get("id")),
        priority=PRIORITY_HIGH if level in _RISKY else PRIORITY_NORMAL,
        actor=upn,
        host="",
        ip=_s(record.get("ipAddress")),
        target="",
        detail=detail,
    )


# ── Collectors ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SourceSpec:
    path: str
    time_field: str
    page_size: int
    permission: str
    normalise: Callable[[dict[str, Any]], SecurityEvent]
    opt_in: bool = False
    #: ``$orderby`` sent with the first page; empty where Graph does not
    #: support it for this list.
    order_by: str = ""
    #: Extra ``$filter`` clause joined with ``and`` to the time window.
    extra_filter: str = ""
    #: ``$expand`` sent with the first page.
    expand: str = ""
    #: Drop records whose ``appId`` is the credential's own client id (a
    #: service principal feed would otherwise be mostly this app's own
    #: token mints).
    exclude_own_app: bool = False


# The gap cursor (module docstring) needs each source paged NEWEST FIRST.
# Per the Graph list docs and a live check (2026-11-20):
# - signIns (v1.0 and beta): "by default, the most recent sign-ins are
#   returned first", "listed in descending order based on createdDateTime";
#   supports only $top, $skiptoken and $filter, so no $orderby is sent.
#   The signInEventTypes filter is beta-only (v1.0 lists interactive only).
# - alerts_v2: the docs promise newest first, but a filtered list came back
#   OLDEST first live; $orderby=lastUpdateDateTime desc is accepted and
#   honoured, so it is sent. The window is on lastUpdateDateTime so a
#   severity rise or status change is read again (and redelivered through
#   the id:severity:status source_id).
# - incidents: newest first by default, and $orderby, $filter on
#   lastUpdateDateTime and $expand=alerts all accepted together; ordered
#   explicitly anyway.
# - directoryAudits: documents no default order but supports $orderby, so it
#   is asked for activityDateTime desc explicitly.
# - riskDetections: documents no order and supports only $filter and
#   $select, so no $orderby can be sent; collect()'s out-of-order guard is
#   what keeps a truncated pass from skipping records there.
_SIGNIN_PERMISSION = "AuditLog.Read.All (and an Entra ID P1 licence)"
SOURCES: dict[str, SourceSpec] = {
    "entra_signins": SourceSpec(
        "/v1.0/auditLogs/signIns",
        "createdDateTime",
        500,
        _SIGNIN_PERMISSION,
        normalize_signin,
    ),
    "entra_audits": SourceSpec(
        "/v1.0/auditLogs/directoryAudits",
        "activityDateTime",
        500,
        "AuditLog.Read.All",
        normalize_directory_audit,
        order_by="activityDateTime desc",
    ),
    "defender_alerts": SourceSpec(
        "/v1.0/security/alerts_v2",
        "lastUpdateDateTime",
        200,
        "SecurityAlert.Read.All",
        normalize_alert,
        order_by="lastUpdateDateTime desc",
    ),
    "risk_detections": SourceSpec(
        "/v1.0/identityProtection/riskDetections",
        "detectedDateTime",
        200,
        "IdentityRiskEvent.Read.All (full data needs Entra ID P2)",
        normalize_risk_detection,
        opt_in=True,
    ),
    # Opt-in: about 2,000 non-interactive sign-ins an hour on a mid-sized
    # tenant, so the bot filters them after enrichment (its own rules).
    "signins_noninteractive": SourceSpec(
        "/beta/auditLogs/signIns",
        "createdDateTime",
        500,
        _SIGNIN_PERMISSION,
        normalize_signin,
        opt_in=True,
        extra_filter="signInEventTypes/any(t: t eq 'nonInteractiveUser')",
    ),
    "signins_service_principal": SourceSpec(
        "/beta/auditLogs/signIns",
        "createdDateTime",
        500,
        _SIGNIN_PERMISSION,
        normalize_signin,
        opt_in=True,
        extra_filter="signInEventTypes/any(t: t eq 'servicePrincipal')",
        exclude_own_app=True,
    ),
    "defender_incidents": SourceSpec(
        "/v1.0/security/incidents",
        "lastUpdateDateTime",
        50,
        INCIDENT_PERMISSION,
        normalize_incident,
        opt_in=True,
        order_by="lastUpdateDateTime desc",
        expand="alerts($select=id,severity,status)",
    ),
}

DEFAULT_SOURCES: tuple[str, ...] = tuple(name for name, spec in SOURCES.items() if not spec.opt_in)
#: Every collect source name, the window-paged ones plus ``m365_audit``
#: (``api/schemas/security_logs.py`` pins the same list as a Literal).
SOURCE_NAMES: tuple[str, ...] = tuple(SOURCES) + (M365_AUDIT_SOURCE,)


@dataclass
class CollectResult:
    source: str
    status: str
    detail: str = ""
    events: list[SecurityEvent] = field(default_factory=list)
    cursor: Optional[str] = None
    retry_after_seconds: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "detail": self.detail,
            "events": [e.to_dict() for e in self.events],
            "cursor": self.cursor,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass(frozen=True)
class _Cursor:
    start: datetime
    gap_end: Optional[datetime] = None
    resume: Optional[datetime] = None

    def encode(self) -> str:
        if self.gap_end is None:
            return _iso(self.start)
        return "|".join([_iso(self.start), _iso(self.gap_end), _iso(self.resume or self.gap_end)])


def _parse_cursor(raw: Optional[str], *, now: datetime, lookback: timedelta) -> tuple[_Cursor, str]:
    """The window to query, plus a note when the cursor was unusable."""
    fallback = _Cursor(start=now - lookback)
    if not raw:
        return fallback, ""
    parts = [p.strip() for p in str(raw).split("|")]
    times = [parse_time(p) for p in parts]
    if len(parts) == 1 and times[0] is not None:
        return _Cursor(start=times[0]), ""
    if len(parts) == 3 and all(times) and times[0] <= times[1]:  # type: ignore[operator]
        return _Cursor(start=times[0], gap_end=times[1], resume=times[2]), ""  # type: ignore[arg-type]
    return fallback, "the cursor was unreadable, so the default lookback was used; "


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def collect(
    client: Optional[GraphClient],
    source: str,
    *,
    cursor: Optional[str] = None,
    max_events: int = DEFAULT_MAX_EVENTS,
    initial_lookback_minutes: int = DEFAULT_LOOKBACK_MINUTES,
    page_cap: int = DEFAULT_PAGE_CAP,
    now: Optional[datetime] = None,
) -> CollectResult:
    """Run one collector. Never raises; see the module docstring for the cursor."""
    if source == M365_AUDIT_SOURCE:
        spec = None
    else:
        spec = SOURCES.get(source)
        if spec is None:
            return CollectResult(source, STATUS_UNKNOWN_SOURCE, f"unknown source {flatten(source, 40)!r}", cursor=cursor)
    if client is None:
        return CollectResult(
            source,
            STATUS_NOT_CONFIGURED,
            "no microsoft_security credential is saved for this account",
            cursor=cursor,
        )
    try:
        now = (now or utcnow()).astimezone(timezone.utc)
        lookback = timedelta(minutes=_clamp(initial_lookback_minutes, 1, MAX_LOOKBACK_MINUTES, DEFAULT_LOOKBACK_MINUTES))
        max_events = _clamp(max_events, 1, MAX_EVENTS_CAP, DEFAULT_MAX_EVENTS)
        if spec is None:
            return _collect_m365_audit(
                client, cursor=cursor, max_events=max_events, lookback=lookback, page_cap=page_cap, now=now
            )
        window, note = _parse_cursor(cursor, now=now, lookback=lookback)
        start = min(window.start, now)
        end = window.gap_end or now
        clauses = [
            f"{spec.time_field} ge {_graph_time(start)} and {spec.time_field} le {_graph_time(end, ceil=True)}"
        ]
        if spec.extra_filter:
            clauses.append(spec.extra_filter)
        params = {"$filter": " and ".join(clauses), "$top": str(min(spec.page_size, max_events))}
        if spec.order_by:
            params["$orderby"] = spec.order_by
        if spec.expand:
            params["$expand"] = spec.expand
        status, detail, retry_after = STATUS_OK, "", None
        try:
            records, truncated = client.pages(
                spec.path, params, permission=spec.permission, page_cap=page_cap, item_cap=max_events
            )
        except GraphError as exc:
            records = list(getattr(exc, "partial_items", []) or [])
            if not records:
                return CollectResult(
                    source, exc.status, note + exc.detail, cursor=cursor, retry_after_seconds=exc.retry_after
                )
            truncated = True
            status, detail, retry_after = exc.status, exc.detail, exc.retry_after
        if spec.exclude_own_app:
            own = client.credential.client_id.strip().lower()
            records = [r for r in records if _s(r.get("appId")).lower() != own]
        events: list[SecurityEvent] = []
        for record in records:
            try:
                events.append(spec.normalise(record))
            except Exception:  # one malformed record must not sink the batch
                logger.warning("security_graph: skipped an unreadable %s record", source, exc_info=True)
        # Did the records arrive newest first (as received, before sorting)?
        # Only then is the delivered set the newest suffix of the window and
        # "oldest delivered" a safe end for the gap. A quiet spell at the top
        # of the window is NOT evidence either way, so this checks the order
        # itself rather than how recent the newest record is.
        arrived = [e.event_time for e in events]
        newest_first = all(
            later <= earlier + ORDER_TOLERANCE for earlier, later in zip(arrived, arrived[1:])
        )
        events.sort(key=lambda e: e.event_time)
        if len(events) > max_events:
            # A last page can overshoot the cap. Keep the newest (Graph pages
            # newest first, so these are what was read in order) and let the
            # gap carry the older remainder.
            events = events[-max_events:]
            truncated = True
        if truncated:
            resume = window.resume if window.gap_end is not None else max(start, min(end, now - OVERLAP))
            if newest_first:
                oldest = min((e.event_time for e in events), default=end)
                gap_end = oldest if oldest < end else end - timedelta(seconds=1)
            else:
                # Not the newest suffix: undelivered records may sit anywhere
                # in the window, so the whole window stays the gap.
                gap_end = end
            if gap_end <= start:
                next_cursor = _Cursor(start=resume or start)
            else:
                next_cursor = _Cursor(start=start, gap_end=gap_end, resume=resume)
            if status == STATUS_OK:
                status = STATUS_PARTIAL
                detail = (
                    f"stopped at {len(events)} events; older events in the window follow in the "
                    "next collect"
                )
            if not newest_first:
                detail = (
                    "Graph returned this source out of time order, so the whole window is read "
                    "again next collect; " + detail
                )
        else:
            if window.gap_end is not None:
                next_cursor = _Cursor(start=window.resume or end)
            else:
                next_cursor = _Cursor(start=max(start, min(end, now - OVERLAP)))
        return CollectResult(
            source,
            status,
            (note + detail).strip(),
            events=events,
            cursor=next_cursor.encode(),
            retry_after_seconds=retry_after,
        )
    except GraphError as exc:
        return CollectResult(source, exc.status, exc.detail, cursor=cursor, retry_after_seconds=exc.retry_after)
    except Exception as exc:
        logger.exception("security_graph: %s collector failed", source)
        return CollectResult(source, STATUS_ERROR, f"{type(exc).__name__}: {flatten(exc, 200)}", cursor=cursor)


# ── Unified audit log (Graph audit log query API) ──────────────────────────


def _check_query_id(query_id: str) -> str:
    query_id = str(query_id or "").strip()
    if not _QUERY_ID_RE.match(query_id):
        raise GraphError(STATUS_ERROR, "query_id must be an audit log query id (letters, digits, -)")
    return query_id


_AUDIT_QUERIES_PATH = "/v1.0/security/auditLog/queries"
#: Pages of the queries list searched for a lost query's marker (the list
#: documents no order, filter or page size; the tenant holds some hundreds).
_AUDIT_RECOVERY_PAGE_CAP = 20
#: The creation stamp :func:`create_audit_query` writes into a query's
#: display name (Graph keeps no creation time on the object), read back by
#: ``security_audit_search`` for its ingestion-lag warning.
AUDIT_CREATED_RE = re.compile(r"created (\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)")


def create_audit_query(
    client: GraphClient,
    *,
    since: datetime,
    until: datetime,
    operations: tuple[str, ...] | list[str] = (),
    user: str = "",
    name: str = "nymeria security",
    created: Optional[datetime] = None,
    nonce: str = "",
) -> str:
    """Start an audit log query; returns its id. Raises :class:`GraphError`.

    Request body field names checked live 2026-11-20 (``filterStartDateTime``,
    ``filterEndDateTime``, ``operationFilters``, ``userPrincipalNameFilters``;
    the response echoes them with ``status`` ``notStarted``).

    The display name is ``<name> created <iso> nonce <hex>``: ``created``
    stamps the creation time (:data:`AUDIT_CREATED_RE`), ``nonce`` is a
    per-call marker. When the POST reached Graph but got no answer (a
    timeout), the queries list is searched for the nonce, so a query Graph
    did create is used rather than orphaned (it spends a unit of the daily
    quota either way); when none is found the error says the outcome is
    unknown, and whether the list was fully read. A connect-phase failure
    (the request never left) and a call without a nonce propagate as is.
    """
    display = flatten(name, 80)
    if created is not None:
        display += f" created {_graph_time(created)}"
    marker = f"nonce {nonce.strip()}" if nonce.strip() else ""
    if marker:
        display += f" {marker}"
    body: dict[str, Any] = {
        "@odata.type": "#microsoft.graph.security.auditLogQuery",
        "displayName": display,
        "filterStartDateTime": _graph_time(since),
        "filterEndDateTime": _graph_time(until, ceil=True),
    }
    ops = [str(o).strip() for o in operations if str(o).strip()]
    if ops:
        body["operationFilters"] = ops
    if user.strip():
        body["userPrincipalNameFilters"] = [user.strip()]
    try:
        payload = client.post(_AUDIT_QUERIES_PATH, body, permission=AUDIT_PERMISSION)
    except GraphTransportError as exc:
        if not marker or not exc.reached:
            raise
        try:
            recovered, cut = find_audit_query(client, marker)
        except GraphError as listing:
            recovered, cut = "", False
            looked = f"listing the queries to look for it failed too ({flatten(listing.detail, 120)})"
        else:
            if recovered:
                return recovered
            looked = (
                "the query list could only be partly read before the time budget or page cap ran out, and the part "
                "read carried no query with this call's marker"
                if cut
                else "no listed query carried this call's marker"
            )
        raise GraphError(
            STATUS_ERROR,
            f"the audit query request got no answer ({flatten(exc.detail, 120)}) and {looked}; whether Graph "
            "created it is unknown, so a retry may spend a second query of the daily quota",
        ) from exc
    query_id = _s(payload.get("id"))
    if not _QUERY_ID_RE.match(query_id):
        raise GraphError(STATUS_ERROR, "Graph created the audit query without a usable id")
    return query_id


def find_audit_query(
    client: GraphClient, marker: str, *, page_cap: int = _AUDIT_RECOVERY_PAGE_CAP
) -> tuple[str, bool]:
    """``(id, cut)``: the first listed query whose display name carries
    ``marker`` (``""`` when none), and whether the page cap or the time
    budget stopped the listing short. Raises :class:`GraphError` when the
    list cannot be read at all."""
    queries, cut = client.pages(_AUDIT_QUERIES_PATH, {}, permission=AUDIT_PERMISSION, page_cap=page_cap)
    for query in queries:
        query_id = _s(query.get("id"))
        if marker in _s(query.get("displayName")) and _QUERY_ID_RE.match(query_id):
            return query_id, cut
    return "", cut


def audit_query(client: GraphClient, query_id: str) -> dict[str, Any]:
    """The query object: ``status`` (``notStarted``, ``running``,
    ``succeeded``, ``failed`` or ``cancelled``), ``displayName``, the
    ``filterStartDateTime``/``filterEndDateTime`` window and, once run,
    ``approximateReturnedRecordCount`` and ``isRecordCountLimitExceeded``
    (keys checked live 2026-12-01; there is no creation time)."""
    query_id = _check_query_id(query_id)
    return client.get(f"{_AUDIT_QUERIES_PATH}/{quote(query_id, safe='')}", permission=AUDIT_PERMISSION)


def audit_query_status(client: GraphClient, query_id: str) -> str:
    """The query's ``status``, ``unknown`` when Graph sends none."""
    return _s(audit_query(client, query_id).get("status")) or "unknown"


def wait_audit_query(
    client: GraphClient, query_id: str, *, max_wait_seconds: float, poll_seconds: float = 5.0
) -> dict[str, Any]:
    """Poll the query until it leaves ``notStarted``/``running`` or
    ``max_wait_seconds`` pass; returns the last query object seen."""
    deadline = client._clock() + max_wait_seconds
    while True:
        query = audit_query(client, query_id)
        status = _s(query.get("status")) or "unknown"
        if status not in AUDIT_STATUS_PENDING or client._clock() + poll_seconds > deadline:
            return query
        client._sleep(poll_seconds)


def audit_query_records(
    client: GraphClient, query_id: str, *, item_cap: int, page_cap: int = DEFAULT_PAGE_CAP
) -> tuple[list[dict[str, Any]], bool]:
    """The records of a succeeded query; (records, truncated)."""
    query_id = _check_query_id(query_id)
    return client.pages(
        f"/v1.0/security/auditLog/queries/{quote(query_id, safe='')}/records",
        {"$top": str(max(100, min(999, item_cap)))},  # 100 is the floor Graph applies anyway
        permission=AUDIT_PERMISSION,
        page_cap=page_cap,
        item_cap=item_cap,
    )


@dataclass(frozen=True)
class _AuditCursor:
    """``t:<last_end>[|<not_before>]`` (nothing pending; ``not_before`` is a
    retry backoff after a failed query) or ``q:<id>|<start>|<end>|<created>``
    (``created`` is when the query was made, for the pending age limit; a
    cursor written before it existed is stamped at the next collect)."""

    last_end: Optional[datetime] = None
    query_id: str = ""
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    not_before: Optional[datetime] = None
    created: Optional[datetime] = None

    def encode(self) -> str:
        if self.query_id and self.start and self.end:
            created = f"|{_iso(self.created)}" if self.created else ""
            return f"q:{self.query_id}|{_iso(self.start)}|{_iso(self.end)}{created}"
        if not self.last_end:
            return ""
        backoff = f"|{_iso(self.not_before)}" if self.not_before else ""
        return f"t:{_iso(self.last_end)}{backoff}"


def _parse_audit_cursor(raw: Optional[str]) -> tuple[_AuditCursor, str]:
    """The pending query or last window end, plus a note when unreadable."""
    text = str(raw or "").strip()
    if not text:
        return _AuditCursor(), ""
    if text.startswith("t:"):
        parts = text[2:].split("|")
        end = parse_time(parts[0])
        not_before = parse_time(parts[1]) if len(parts) == 2 else None
        if end is not None and len(parts) <= 2 and (len(parts) == 1 or not_before is not None):
            return _AuditCursor(last_end=end, not_before=not_before), ""
    elif text.startswith("q:"):
        parts = text[2:].split("|")
        if len(parts) in (3, 4) and _QUERY_ID_RE.match(parts[0]):
            start, end = parse_time(parts[1]), parse_time(parts[2])
            created = parse_time(parts[3]) if len(parts) == 4 else None
            if start is not None and end is not None and start < end and (len(parts) == 3 or created is not None):
                return _AuditCursor(query_id=parts[0], start=start, end=end, created=created), ""
    return _AuditCursor(), "the cursor was unreadable, so the default lookback was used; "


def _collect_m365_audit(
    client: GraphClient,
    *,
    cursor: Optional[str],
    max_events: int,
    lookback: timedelta,
    page_cap: int,
    now: datetime,
) -> CollectResult:
    """One step of the asynchronous unified-audit-log collector (module
    docstring): check a pending query, or create the next one when due."""
    source = M365_AUDIT_SOURCE
    state, note = _parse_audit_cursor(cursor)
    if state.query_id and state.start and state.end:
        window_text = f"{_graph_time(state.start)} to {_graph_time(state.end)}"
        # Retry the SAME window (its start is last_end - overlap) after a backoff.
        retry_cursor = _AuditCursor(last_end=state.start + AUDIT_OVERLAP, not_before=now + AUDIT_RETRY_BACKOFF).encode()
        try:
            status = audit_query_status(client, state.query_id)
        except GraphError as exc:
            if exc.http_status == 404:
                return CollectResult(
                    source,
                    STATUS_ERROR,
                    f"audit query {state.query_id} no longer exists; its window ({window_text}) is queried again "
                    f"after {_graph_time(now + AUDIT_RETRY_BACKOFF)}",
                    cursor=retry_cursor,
                )
            return CollectResult(source, exc.status, exc.detail, cursor=cursor, retry_after_seconds=exc.retry_after)
        if status in AUDIT_STATUS_PENDING:
            created = state.created or now
            if now - created > AUDIT_PENDING_MAX_AGE:
                hours = int(AUDIT_PENDING_MAX_AGE.total_seconds() // 3600)
                return CollectResult(
                    source,
                    STATUS_ERROR,
                    f"audit query {state.query_id} has been {status} since {_graph_time(created)}, past the {hours} h "
                    f"limit; treated as failed, its window ({window_text}) is queried again after "
                    f"{_graph_time(now + AUDIT_RETRY_BACKOFF)}",
                    cursor=retry_cursor,
                )
            return CollectResult(
                source,
                STATUS_OK,
                f"audit query {state.query_id} is {status} ({window_text}); records follow when it succeeds",
                cursor=_AuditCursor(query_id=state.query_id, start=state.start, end=state.end, created=created).encode(),
            )
        if status != AUDIT_STATUS_SUCCEEDED:
            return CollectResult(
                source,
                STATUS_ERROR,
                f"audit query {state.query_id} ended {flatten(status, 40)}; its window ({window_text}) is queried again "
                f"after {_graph_time(now + AUDIT_RETRY_BACKOFF)}",
                cursor=retry_cursor,
            )
        status, detail, retry_after = STATUS_OK, "", None
        next_cursor = _AuditCursor(last_end=state.end).encode()
        try:
            records, truncated = audit_query_records(client, state.query_id, item_cap=max_events, page_cap=page_cap)
        except GraphError as exc:
            # The query stays pending in the cursor, so the next collect reads
            # its records again from the first page (the bot dedupes what this
            # partial read already delivered).
            records = list(getattr(exc, "partial_items", []) or [])
            if not records:
                return CollectResult(source, exc.status, exc.detail, cursor=cursor, retry_after_seconds=exc.retry_after)
            truncated = False
            next_cursor = cursor
            status, retry_after = exc.status, exc.retry_after
            detail = f"{exc.detail}; audit query {state.query_id} is read again next collect"
        events: list[SecurityEvent] = []
        seen: set[str] = set()
        for record in records:
            try:
                event = normalize_audit_record(record)
            except Exception:  # one malformed record must not sink the batch
                logger.warning("security_graph: skipped an unreadable audit record", exc_info=True)
                continue
            if event.source_id and event.source_id in seen:
                continue
            seen.add(event.source_id)
            events.append(event)
        events.sort(key=lambda e: e.event_time)
        if truncated and status == STATUS_OK:
            status = STATUS_PARTIAL
            detail = (
                f"audit query {state.query_id} returned more than {max_events} records; the rest of "
                f"its window ({window_text}) was not read"
            )
        return CollectResult(source, status, detail, events=events, cursor=next_cursor, retry_after_seconds=retry_after)
    last_end = state.last_end or (now - lookback)
    last_end = min(last_end, now)
    if state.not_before and now < state.not_before:
        return CollectResult(
            source,
            STATUS_OK,
            note + f"retrying the failed audit window after {_graph_time(state.not_before)}",
            cursor=_AuditCursor(last_end=last_end, not_before=state.not_before).encode(),
        )
    window_end = now - AUDIT_LAG
    # Due once the next window adds AUDIT_MIN_INTERVAL of new time; a retry
    # after a failure is due as soon as its backoff passes.
    if state.not_before is None and window_end - last_end < AUDIT_MIN_INTERVAL:
        due = last_end + AUDIT_MIN_INTERVAL + AUDIT_LAG
        return CollectResult(
            source, STATUS_OK, note + f"next audit query is due after {_graph_time(due)}", cursor=_AuditCursor(last_end=last_end).encode()
        )
    window_start = last_end - AUDIT_OVERLAP
    if window_start >= window_end:
        return CollectResult(source, STATUS_OK, note + "no new audit window yet", cursor=_AuditCursor(last_end=last_end).encode())
    query_id = create_audit_query(
        client,
        since=window_start,
        until=window_end,
        operations=AUDIT_OPERATIONS,
        name=f"nymeria security bot {_graph_time(window_start)} to {_graph_time(window_end)}",
        created=now,
        nonce=uuid.uuid4().hex[:12],
    )
    return CollectResult(
        source,
        STATUS_OK,
        note + f"audit query {query_id} created for {_graph_time(window_start)} to {_graph_time(window_end)}; "
        "records follow once it succeeds (usually minutes, up to an hour)",
        cursor=_AuditCursor(query_id=query_id, start=window_start, end=window_end, created=now).encode(),
    )


# ── Device inventory ───────────────────────────────────────────────────────

DEVICE_FIELDS = (
    "deviceName",
    "userPrincipalName",
    "complianceState",
    "isEncrypted",
    "lastSyncDateTime",
    "operatingSystem",
    "osVersion",
    "azureADDeviceId",
    "managedDeviceOwnerType",
)
DEVICE_PERMISSION = "DeviceManagementManagedDevices.Read.All"
_DEVICE_PAGE_CAP = 40


def _device_row(record: dict[str, Any]) -> dict[str, Any]:
    row: dict[str, Any] = {}
    for name in DEVICE_FIELDS:
        value = record.get(name)
        if isinstance(value, bool):
            row[name] = value
        else:
            row[name] = flatten(value, 160)
    return row


def fetch_devices(client: GraphClient) -> tuple[list[dict[str, Any]], bool]:
    """The Intune managed-device inventory (selected fields); (rows, truncated).

    Raises :class:`GraphError`.
    """
    records, truncated = client.pages(
        "/v1.0/deviceManagement/managedDevices",
        {"$select": ",".join(DEVICE_FIELDS), "$top": "500"},
        permission=DEVICE_PERMISSION,
        page_cap=_DEVICE_PAGE_CAP,
    )
    return [_device_row(r) for r in records], truncated


_DEVICE_CACHE: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_DEVICE_CACHE_SECONDS = 300


def cached_devices(client: GraphClient) -> list[dict[str, Any]]:
    """The inventory, cached per credential for five minutes (analyst lookups)."""
    key = client.credential.cache_key
    now = time.time()
    with _TOKEN_LOCK:
        hit = _DEVICE_CACHE.get(key)
    if hit and now - hit[0] < _DEVICE_CACHE_SECONDS:
        return hit[1]
    rows, _ = fetch_devices(client)
    with _TOKEN_LOCK:
        _DEVICE_CACHE[key] = (now, rows)
    return rows


def _short_host(name: str) -> str:
    return name.strip().lower().split(".", 1)[0]


def find_devices(rows: list[dict[str, Any]], *, name: str = "", user: str = "") -> list[dict[str, Any]]:
    """Inventory rows matching a device name (case-insensitive, domain suffix
    ignored, substring) and/or a user (UPN substring)."""
    name_l = _short_host(name) if name.strip() else ""
    user_l = user.strip().lower()
    out = []
    for row in rows:
        device = _short_host(str(row.get("deviceName") or ""))
        upn = str(row.get("userPrincipalName") or "").lower()
        if name_l and name_l not in device:
            continue
        if user_l and user_l not in upn:
            continue
        out.append(row)
    return out


# ── Analyst lookups ────────────────────────────────────────────────────────


def _window_filter(time_field: str, since: datetime, until: datetime) -> str:
    return f"{time_field} ge {_graph_time(since)} and {time_field} le {_graph_time(until, ceil=True)}"


def parse_signin_types(text: str, *, include_non_interactive: bool = False) -> list[str]:
    """The :data:`SIGNIN_TYPES` keys a comma list names, in filter order;
    ``interactive`` alone when it names none. ``include_non_interactive`` adds
    ``non_interactive`` (the older boolean argument). Raises ``ValueError``
    for an unknown name, before any request."""
    names = {n.strip().lower().replace("-", "_").replace(" ", "_") for n in text.split(",") if n.strip()}
    unknown = sorted(names - set(SIGNIN_TYPES))
    if unknown:
        raise ValueError(
            f"signin_types must be a comma list of {', '.join(SIGNIN_TYPES)}; unknown: {', '.join(unknown)}"
        )
    if not names:
        names = {"interactive"}
    if include_non_interactive:
        names.add("non_interactive")
    return [name for name in SIGNIN_TYPES if name in names]


def normalize_ip(ip: str) -> str:
    """The address in canonical form (an IPv6 address compressed, as Graph
    stores it; a hand-expanded one would match nothing). Raises
    ``ValueError`` for text that is not an address."""
    try:
        return str(ipaddress.ip_address(ip.strip()))
    except ValueError:
        raise ValueError("ip must be an IPv4 or IPv6 address (Graph matches it exactly)") from None


def lookup_signins(
    client: GraphClient,
    *,
    since: datetime,
    until: datetime,
    user: str = "",
    ip: str = "",
    app: str = "",
    auth_method: str = "",
    failures_only: bool = False,
    signin_types: Iterable[str] = (),
    limit: int = 50,
) -> tuple[list[SecurityEvent], bool]:
    """Sign-ins in a time range, newest first, from the beta endpoint (v1.0
    carries neither ``signInEventTypes`` nor the authentication detail).

    ``signin_types`` are :data:`SIGNIN_TYPES` keys (see
    :func:`parse_signin_types`), interactive only when empty; ``user``
    (UPN, lower-cased: sign-ins store it that way, checked live 2026-11-30),
    ``ip``, ``app`` (display name, or app id for a GUID) and
    ``failures_only`` filter server-side; ``auth_method`` is a case-insensitive
    substring of the ``auth`` detail, matched client-side (Graph cannot
    filter on authenticationDetails), so it reads up to five full pages.
    Raises ``ValueError`` for an unusable ``ip``."""
    types = [name for name in SIGNIN_TYPES if name in set(signin_types)] or ["interactive"]
    clauses = [
        _window_filter("createdDateTime", since, until),
        "signInEventTypes/any(t: " + " or ".join(f"t eq '{SIGNIN_TYPES[name]}'" for name in types) + ")",
    ]
    if user.strip():
        clauses.append(f"userPrincipalName eq {odata_quote(user.strip().lower())}")
    if ip.strip():
        clauses.append(f"ipAddress eq {odata_quote(normalize_ip(ip))}")
    if app.strip():
        field_name = "appId" if _GUID_RE.match(app.strip()) else "appDisplayName"
        clauses.append(f"{field_name} eq {odata_quote(app.strip())}")
    if failures_only:
        clauses.append("status/errorCode ne 0")
    client_side = bool(auth_method.strip())
    records, truncated = client.pages(
        "/beta/auditLogs/signIns",
        {"$filter": " and ".join(clauses), "$top": "500" if client_side else str(min(500, max(limit, 1)))},
        permission=SOURCES["entra_signins"].permission,
        page_cap=5,
        item_cap=0 if client_side else limit,
    )
    events = [normalize_signin(r) for r in records]
    if client_side:
        wanted = auth_method.strip().lower()
        events = [e for e in events if wanted in e.detail.get("auth", "").lower()]
    events.sort(key=lambda e: e.event_time, reverse=True)
    return events[:limit], truncated or len(events) > limit


def resolve_user_id(client: GraphClient, user: str) -> tuple[str, str]:
    """``(object id, "")`` for a UPN or id the directory knows, else ``("",
    why)``: the key is malformed, the directory has no such user (404) or
    the app may not read users (403, ``Directory.Read.All``). Any other
    failure raises, since the caller's next request would hit it too."""
    key = str(user or "").strip()
    if not _USER_KEY_RE.match(key):
        return "", "is not a user principal name or object id"
    try:
        payload = client.get(f"/v1.0/users/{quote(key, safe='')}", {"$select": "id"}, permission=DIRECTORY_PERMISSION)
    except GraphError as exc:
        if exc.http_status == 404:
            return "", "was not found in the directory (deleted, a guest under another name, or mistyped)"
        if exc.http_status == 403:
            return "", f"could not be looked up ({flatten(exc.detail, 160)})"
        raise
    user_id = _s(payload.get("id"))
    return (user_id, "") if _CLIENT_ID_RE.match(user_id) else ("", "was returned by the directory without an object id")


@dataclass
class DirectoryAuditLookup:
    events: list[SecurityEvent]
    #: The Graph records behind ``events``, same order (``detail="full"``
    #: reads their modified properties in full).
    records: list[dict[str, Any]]
    truncated: bool
    #: How a given ``actor`` was matched when NOT by object id (the header
    #: says so, since a case-sensitive UPN match can miss).
    actor_note: str = ""


def lookup_directory_audits(
    client: GraphClient,
    *,
    since: datetime,
    until: datetime,
    actor: str = "",
    target: str = "",
    activity: str = "",
    limit: int = 50,
) -> DirectoryAuditLookup:
    """Directory audits in a time range, newest first. ``actor`` filters
    server-side on the initiating user's OBJECT ID (resolved through
    ``/users/{upn}``, which is case-insensitive: ``initiatedBy/user/
    userPrincipalName eq`` is case-sensitive and audits keep the directory's
    casing, so ``global-admin@x`` missed ``Global-Admin@x`` live,
    2026-11-30); an actor the directory cannot resolve falls back to the UPN
    as typed OR lower-cased, and ``actor_note`` says so. ``target`` and
    ``activity`` (case-insensitive substrings; ``target`` also searches every
    target of a multi-target record) filter client-side."""
    clauses = [_window_filter("activityDateTime", since, until)]
    actor_note = ""
    if actor.strip():
        typed = actor.strip()
        user_id, problem = resolve_user_id(client, typed)
        if user_id:
            clauses.append(f"initiatedBy/user/id eq {odata_quote(user_id)}")
        else:
            casings = list(dict.fromkeys([typed, typed.lower()]))
            upn_clauses = [f"initiatedBy/user/userPrincipalName eq {odata_quote(c)}" for c in casings]
            clauses.append(f"({' or '.join(upn_clauses)})" if len(upn_clauses) > 1 else upn_clauses[0])
            actor_note = (
                f"actor {problem}, so records were matched on the UPN text ({' or '.join(casings)}), which "
                "Graph compares case-sensitively"
            )
    client_side = bool(target.strip() or activity.strip())
    records, truncated = client.pages(
        "/v1.0/auditLogs/directoryAudits",
        {
            "$filter": " and ".join(clauses),
            "$orderby": SOURCES["entra_audits"].order_by,  # newest first, so a capped read keeps the newest
            "$top": "500" if client_side else str(min(500, max(limit, 1))),
        },
        permission=SOURCES["entra_audits"].permission,
        page_cap=5,
        item_cap=0 if client_side else limit,
    )
    rows = [(normalize_directory_audit(r), r) for r in records]
    target_l, activity_l = target.strip().lower(), activity.strip().lower()
    if target_l:
        rows = [(e, r) for e, r in rows if target_l in e.target.lower() or target_l in e.detail.get("targets", "").lower()]
    if activity_l:
        rows = [(e, r) for e, r in rows if activity_l in e.detail.get("activity", "").lower()]
    rows.sort(key=lambda row: row[0].event_time, reverse=True)
    return DirectoryAuditLookup(
        events=[e for e, _ in rows[:limit]],
        records=[r for _, r in rows[:limit]],
        truncated=truncated or len(rows) > limit,
        actor_note=actor_note,
    )


_EVIDENCE_KEYS = (
    "verdict",
    "remediationStatus",
    "deviceDnsName",
    "osPlatform",
    "riskScore",
    "ipAddress",
    "countryLetterCode",
    "url",
    "mailboxPrimaryAddress",
    "processCommandLine",
    "registryKey",
    "registryValueName",
)


def _evidence_summary(item: dict[str, Any]) -> dict[str, str]:
    row: dict[str, str] = {"type": _evidence_type(item)}
    for key in _EVIDENCE_KEYS:
        value = item.get(key)
        if value not in (None, "", [], {}):
            row[key] = flatten(value, 200)
    account = item.get("userAccount")
    if isinstance(account, dict):
        row["user"] = flatten(account.get("userPrincipalName") or account.get("accountName"), 160)
    file_details = item.get("fileDetails") or (
        item.get("imageFile") if isinstance(item.get("imageFile"), dict) else None
    )
    if isinstance(file_details, dict):
        for key in ("fileName", "filePath", "sha256"):
            if file_details.get(key):
                row[key] = flatten(file_details.get(key), 200)
    return row


def alert_detail(client: GraphClient, alert_id: str) -> dict[str, Any]:
    """One Defender alert in full: core fields, description, actions, evidence.

    Raises :class:`GraphError` (``error`` for a malformed id, before any call).
    """
    alert_id = str(alert_id or "").strip()
    if not _ALERT_ID_RE.match(alert_id):
        raise GraphError(STATUS_ERROR, "alert_id must be a Defender alert id (letters, digits, - _ . :)")
    record = client.get(
        f"/v1.0/security/alerts_v2/{quote(alert_id, safe='')}",
        permission=SOURCES["defender_alerts"].permission,
    )
    out: dict[str, Any] = {}
    for key in (
        "id",
        "title",
        "severity",
        "status",
        "category",
        "classification",
        "determination",
        "serviceSource",
        "detectionSource",
        "productName",
        "incidentId",
        "createdDateTime",
        "lastUpdateDateTime",
        "firstActivityDateTime",
        "lastActivityDateTime",
        "assignedTo",
        "alertWebUrl",
        "incidentWebUrl",
    ):
        if record.get(key) not in (None, ""):
            out[key] = flatten(record.get(key), 300)
    for key in ("description", "recommendedActions"):
        if record.get(key):
            out[key] = flatten(record.get(key), 2000)
    mitre = record.get("mitreTechniques")
    if isinstance(mitre, list) and mitre:
        out["mitreTechniques"] = ", ".join(flatten(m, 40) for m in mitre[:20])
    evidence = _evidence_list(record)
    out["evidence_count"] = len(evidence)
    out["evidence"] = [_evidence_summary(item) for item in evidence[:25]]
    return out


# ── Incidents ──────────────────────────────────────────────────────────────

_INCIDENT_STATUSES = {"active": "active", "resolved": "resolved", "inprogress": "inProgress", "redirected": "redirected"}


def list_incidents(
    client: GraphClient,
    *,
    since: datetime,
    until: datetime,
    min_severity: str = "",
    status: str = "",
    limit: int = 25,
) -> tuple[list[SecurityEvent], bool]:
    """Incidents updated in a time range, newest update first, with their
    alert count. ``min_severity`` keeps that severity and above; ``status``
    is one incident status. Both filter server-side."""
    clauses = [_window_filter("lastUpdateDateTime", since, until)]
    if min_severity.strip():
        rank = _SEVERITY_RANK.get(min_severity.strip().lower())
        if rank is None:
            raise GraphError(STATUS_ERROR, "min_severity must be informational, low, medium or high")
        names = [name for name, value in _SEVERITY_RANK.items() if value >= rank]
        clauses.append("(" + " or ".join(f"severity eq '{name}'" for name in names) + ")")
    if status.strip():
        canonical = _INCIDENT_STATUSES.get(status.strip().lower())
        if canonical is None:
            raise GraphError(STATUS_ERROR, "status must be active, inProgress, resolved or redirected")
        clauses.append(f"status eq '{canonical}'")
    records, truncated = client.pages(
        "/v1.0/security/incidents",
        {
            "$filter": " and ".join(clauses),
            "$orderby": "lastUpdateDateTime desc",
            "$expand": "alerts($select=id,severity,status)",
            "$top": str(min(50, max(limit, 1))),
        },
        permission=INCIDENT_PERMISSION,
        page_cap=5,
        item_cap=limit,
    )
    events = sorted((normalize_incident(r) for r in records), key=lambda e: e.event_time, reverse=True)
    return events[:limit], truncated or len(events) > limit


_INCIDENT_FIELDS = (
    "id",
    "displayName",
    "severity",
    "status",
    "classification",
    "determination",
    "assignedTo",
    "createdDateTime",
    "lastUpdateDateTime",
    "lastModifiedBy",
    "resolvingComment",
    "incidentWebUrl",
)
_INCIDENT_ALERT_FIELDS = (
    "id",
    "title",
    "severity",
    "status",
    "category",
    "serviceSource",
    "detectionSource",
    "createdDateTime",
    "lastUpdateDateTime",
    "classification",
    "determination",
)


def incident_detail(client: GraphClient, incident_id: str) -> dict[str, Any]:
    """One incident with its alerts (each with up to five evidence items).

    Raises :class:`GraphError` (``error`` for a malformed id, before any call).
    """
    incident_id = str(incident_id or "").strip()
    if not _INCIDENT_ID_RE.match(incident_id):
        raise GraphError(STATUS_ERROR, "incident_id must be a Defender incident id (digits, letters, - _ .)")
    record = client.get(
        f"/v1.0/security/incidents/{quote(incident_id, safe='')}",
        {"$expand": "alerts"},
        permission=INCIDENT_PERMISSION,
    )
    out: dict[str, Any] = {}
    for key in _INCIDENT_FIELDS:
        if record.get(key) not in (None, ""):
            out[key] = flatten(record.get(key), 300)
    for key in ("description", "summary"):
        if record.get(key):
            out[key] = flatten(record.get(key), 2000)
    tags = [flatten(t, 60) for t in list(record.get("systemTags") or []) + list(record.get("customTags") or []) if _s(t)]
    if tags:
        out["tags"] = ", ".join(tags[:20])
    alerts = [a for a in (record.get("alerts") or []) if isinstance(a, dict)]
    out["alert_count"] = len(alerts)
    rows: list[dict[str, Any]] = []
    for alert in alerts[:20]:
        row: dict[str, Any] = {k: flatten(alert.get(k), 200) for k in _INCIDENT_ALERT_FIELDS if alert.get(k) not in (None, "")}
        mitre = alert.get("mitreTechniques")
        if isinstance(mitre, list) and mitre:
            row["mitreTechniques"] = ", ".join(flatten(m, 40) for m in mitre[:10])
        evidence = _evidence_list(alert)
        row["evidence_count"] = len(evidence)
        row["evidence"] = [_evidence_summary(item) for item in evidence[:5]]
        rows.append(row)
    out["alerts"] = rows
    return out


# ── User profile ───────────────────────────────────────────────────────────

_USER_FIELDS = (
    "id",
    "displayName",
    "userPrincipalName",
    "mail",
    "accountEnabled",
    "userType",
    "createdDateTime",
    "department",
    "jobTitle",
    "lastPasswordChangeDateTime",
    "onPremisesSyncEnabled",
)
_SIGNIN_ACTIVITY_FIELDS = ("lastSignInDateTime", "lastNonInteractiveSignInDateTime", "lastSuccessfulSignInDateTime")
_REGISTRATION_FIELDS = (
    "isMfaRegistered",
    "isMfaCapable",
    "isPasswordlessCapable",
    "isSsprRegistered",
    "isAdmin",
    "defaultMfaMethod",
    "methodsRegistered",
    "lastUpdatedDateTime",
)


def _odata_kind(item: dict[str, Any]) -> str:
    return _s(item.get("@odata.type")).rsplit(".", 1)[-1].lower()


def _principal_label(item: dict[str, Any]) -> str:
    kind = _odata_kind(item)
    name = _s(item.get("userPrincipalName")) or _s(item.get("displayName")) or _s(item.get("id"))
    if kind == "group":
        return f"{name} (group)"
    if kind == "serviceprincipal":
        return f"{name} (app)"
    return name


def user_profile(client: GraphClient, user: str) -> dict[str, Any]:
    """Account, sign-in activity, groups and roles, MFA registration and
    recent risk detections for one user (UPN or object id).

    The account read is required (an unknown user raises ``error`` "not
    found"); every other section fails soft into ``notes`` so one missing
    permission or licence does not hide the rest. ``signInActivity`` is read
    by object id (Graph refuses it by UPN).
    """
    key = str(user or "").strip()
    if not _USER_KEY_RE.match(key):
        raise GraphError(STATUS_ERROR, "user must be a user principal name or an object id")
    core = client.get(
        f"/v1.0/users/{quote(key, safe='')}", {"$select": ",".join(_USER_FIELDS)}, permission=DIRECTORY_PERMISSION
    )
    user_id = _s(core.get("id"))
    if not _CLIENT_ID_RE.match(user_id):
        raise GraphError(STATUS_ERROR, "Graph returned the user without an object id")
    out: dict[str, Any] = {
        "account": {k: flatten(core.get(k), 200) for k in _USER_FIELDS if core.get(k) not in (None, "")},
        "signin_activity": {},
        "groups": [],
        "roles": [],
        "mfa": {},
        "risk": [],
        "notes": [],
    }
    user_path = f"/v1.0/users/{quote(user_id, safe='')}"
    try:
        activity = client.get(user_path, {"$select": "signInActivity"}, permission="AuditLog.Read.All")
        detail = activity.get("signInActivity") if isinstance(activity.get("signInActivity"), dict) else {}
        out["signin_activity"] = {k: flatten(detail.get(k), 60) for k in _SIGNIN_ACTIVITY_FIELDS if detail.get(k)}
    except GraphError as exc:
        out["notes"].append(f"sign-in activity: {exc.status}: {exc.detail}")
    try:
        members, truncated = client.pages(
            f"{user_path}/transitiveMemberOf",
            {"$select": "id,displayName,roleTemplateId", "$top": "999"},
            permission=DIRECTORY_PERMISSION,
            page_cap=5,
        )
        for item in members:
            kind = _odata_kind(item)
            name = flatten(item.get("displayName") or item.get("id"), 120)
            if kind == "directoryrole":
                privileged = _s(item.get("roleTemplateId")).lower() in PRIVILEGED_ROLES
                out["roles"].append(name + (" (privileged)" if privileged else ""))
            elif kind == "group":
                out["groups"].append(name)
        if truncated:
            out["notes"].append("memberships: more groups exist than were read")
    except GraphError as exc:
        out["notes"].append(f"memberships: {exc.status}: {exc.detail}")
    try:
        registration = client.get(
            f"/v1.0/reports/authenticationMethods/userRegistrationDetails/{quote(user_id, safe='')}",
            permission=AUTH_METHOD_PERMISSION,
        )
        for k in _REGISTRATION_FIELDS:
            value = registration.get(k)
            if isinstance(value, list):
                out["mfa"][k] = ", ".join(flatten(v, 60) for v in value[:20])
            elif value not in (None, ""):
                out["mfa"][k] = flatten(value, 80)
    except GraphError as exc:
        out["notes"].append(f"MFA registration: {exc.status}: {exc.detail}")
    try:
        detections, _ = client.pages(
            "/v1.0/identityProtection/riskDetections",
            {"$filter": f"userId eq {odata_quote(user_id)}", "$top": "50"},
            permission=RISK_PERMISSION,
            page_cap=2,
            item_cap=50,
        )
        risk = sorted((normalize_risk_detection(r) for r in detections), key=lambda e: e.event_time, reverse=True)
        out["risk"] = risk[:10]
    except GraphError as exc:
        out["notes"].append(f"risk detections: {exc.status}: {exc.detail}")
    return out


# ── Tenant posture ─────────────────────────────────────────────────────────


def _count(value: Any) -> int:
    return len(value) if isinstance(value, list) else 0


def _scope_text(source: dict[str, Any], keys: tuple[tuple[str, str], ...]) -> str:
    """``all``, ``3 users, 1 groups``, or ``none`` for a Conditional Access
    include or exclude block (the first key may hold the ``All`` marker)."""
    first = source.get(keys[0][0])
    if isinstance(first, list) and "All" in first:
        return "all"
    parts = [f"{_count(source.get(key))} {label}" for key, label in keys if _count(source.get(key))]
    return ", ".join(parts) or "none"


def _ca_policy_row(policy: dict[str, Any]) -> dict[str, str]:
    conditions = policy.get("conditions") if isinstance(policy.get("conditions"), dict) else {}
    users = conditions.get("users") if isinstance(conditions.get("users"), dict) else {}
    apps = conditions.get("applications") if isinstance(conditions.get("applications"), dict) else {}
    grant = policy.get("grantControls") if isinstance(policy.get("grantControls"), dict) else {}
    session = policy.get("sessionControls") if isinstance(policy.get("sessionControls"), dict) else {}
    user_scope = _scope_text(users, (("includeUsers", "users"), ("includeGroups", "groups"), ("includeRoles", "roles")))
    if users.get("includeGuestsOrExternalUsers"):
        user_scope += ", guests"
    excluded = _scope_text(users, (("excludeUsers", "users"), ("excludeGroups", "groups"), ("excludeRoles", "roles")))
    app_scope = _scope_text(apps, (("includeApplications", "apps"),))
    if _count(apps.get("includeUserActions")):
        app_scope += f", {_count(apps.get('includeUserActions'))} user actions"
    if _count(apps.get("excludeApplications")):
        app_scope += f" (excluding {_count(apps.get('excludeApplications'))})"
    present: list[str] = []
    client_types = conditions.get("clientAppTypes")
    if isinstance(client_types, list) and client_types and client_types != ["all"]:
        present.append("client apps " + "/".join(flatten(c, 30) for c in client_types[:6]))
    for key, label in (
        ("platforms", "platforms"),
        ("locations", "locations"),
        ("devices", "device filter"),
        ("clientApplications", "service principals"),
        ("authenticationFlows", "auth flows"),
    ):
        if conditions.get(key):
            present.append(label)
    for key, label in (("signInRiskLevels", "sign-in risk"), ("userRiskLevels", "user risk")):
        if _count(conditions.get(key)):
            present.append(f"{label} " + "/".join(flatten(v, 20) for v in conditions[key][:4]))
    controls = [flatten(c, 40) for c in (grant.get("builtInControls") or []) if _s(c)] if isinstance(grant.get("builtInControls"), list) else []
    strength = grant.get("authenticationStrength") if isinstance(grant.get("authenticationStrength"), dict) else {}
    if strength.get("displayName"):
        controls.append(f"auth strength {flatten(strength.get('displayName'), 60)}")
    grant_text = (f"{_s(grant.get('operator')) or 'AND'}: " if len(controls) > 1 else "") + ", ".join(controls)
    session_text = ", ".join(k for k, v in session.items() if v)
    return {
        "name": flatten(policy.get("displayName"), 120),
        "state": flatten(policy.get("state"), 40),
        "users": user_scope + (f" (excluding {excluded})" if excluded != "none" else ""),
        "apps": app_scope,
        "conditions": ", ".join(present) or "none",
        "grant": grant_text or "none",
        "session": session_text,
        "modified": _date(policy.get("modifiedDateTime") or policy.get("createdDateTime")),
    }


def _named_location_row(location: dict[str, Any]) -> dict[str, str]:
    kind = _odata_kind(location)
    row = {
        "name": flatten(location.get("displayName"), 120),
        "type": "ip" if kind == "ipnamedlocation" else "country" if kind == "countrynamedlocation" else kind,
        "trusted": _bool_text(location.get("isTrusted")),
    }
    ranges = location.get("ipRanges")
    if isinstance(ranges, list) and ranges:
        row["ranges"] = ", ".join(flatten(r.get("cidrAddress"), 48) for r in ranges[:10] if isinstance(r, dict))
        if len(ranges) > 10:
            row["ranges"] += f" (+{len(ranges) - 10} more)"
    countries = location.get("countriesAndRegions")
    if isinstance(countries, list) and countries:
        row["countries"] = ", ".join(flatten(c, 8) for c in countries[:30])
    return row


def tenant_posture(client: GraphClient) -> dict[str, Any]:
    """Conditional Access policies, named locations, security defaults,
    privileged role holders and MFA registration coverage. Every section
    fails soft into ``notes`` (a missing permission names itself there)."""
    out: dict[str, Any] = {
        "policies": [],
        "named_locations": [],
        "security_defaults": "",
        "role_holders": {},
        "mfa": {},
        "notes": [],
    }
    try:
        policies, truncated = client.pages(
            "/v1.0/identity/conditionalAccess/policies", {}, permission=POLICY_PERMISSION, page_cap=5
        )
        out["policies"] = [_ca_policy_row(p) for p in policies]
        if truncated:
            out["notes"].append("Conditional Access: more policies exist than were read")
    except GraphError as exc:
        out["notes"].append(f"Conditional Access policies: {exc.status}: {exc.detail}")
    try:
        locations, _ = client.pages(
            "/v1.0/identity/conditionalAccess/namedLocations", {}, permission=POLICY_PERMISSION, page_cap=5
        )
        out["named_locations"] = [_named_location_row(x) for x in locations]
    except GraphError as exc:
        out["notes"].append(f"named locations: {exc.status}: {exc.detail}")
    try:
        defaults = client.get("/v1.0/policies/identitySecurityDefaultsEnforcementPolicy", permission=POLICY_PERMISSION)
        out["security_defaults"] = "enabled" if defaults.get("isEnabled") is True else "disabled"
    except GraphError as exc:
        out["notes"].append(f"security defaults: {exc.status}: {exc.detail}")
    try:
        assignments, truncated = client.pages(
            "/v1.0/roleManagement/directory/roleAssignments",
            {"$expand": "principal($select=id,displayName,userPrincipalName)", "$top": "100"},
            permission=ROLE_PERMISSION,
            page_cap=20,
        )
        holders: dict[str, list[str]] = {}
        for assignment in assignments:
            role = PRIVILEGED_ROLES.get(_s(assignment.get("roleDefinitionId")).lower())
            if not role:
                continue
            principal = assignment.get("principal") if isinstance(assignment.get("principal"), dict) else {}
            label = _principal_label(principal) or "unknown principal"
            scope_id = _s(assignment.get("directoryScopeId"))
            if scope_id and scope_id != "/":
                label += f" (scope {flatten(scope_id, 60)})"
            holders.setdefault(role, []).append(label)
        out["role_holders"] = {role: holders.get(role, []) for role in PRIVILEGED_ROLES.values() if role in holders}
        if truncated:
            out["notes"].append("role assignments: more exist than were read")
    except GraphError as exc:
        out["notes"].append(f"privileged roles: {exc.status}: {exc.detail}")
    try:
        rows, truncated = client.pages(
            "/v1.0/reports/authenticationMethods/userRegistrationDetails",
            {"$select": "id,userPrincipalName,isMfaRegistered,isAdmin,userType", "$top": "999"},
            permission=AUTH_METHOD_PERMISSION,
            page_cap=10,
        )
        members = [r for r in rows if _s(r.get("userType")).lower() == "member"]
        unregistered = [flatten(r.get("userPrincipalName"), 120) for r in members if r.get("isMfaRegistered") is not True]
        admins_without = [
            flatten(r.get("userPrincipalName"), 120) for r in rows if r.get("isAdmin") is True and r.get("isMfaRegistered") is not True
        ]
        out["mfa"] = {
            "members": len(members),
            "members_registered": len(members) - len(unregistered),
            "guests": len(rows) - len(members),
            "admins": sum(1 for r in rows if r.get("isAdmin") is True),
            "members_without_mfa": unregistered,
            "admins_without_mfa": admins_without,
        }
        if truncated:
            out["notes"].append("MFA registration: more users exist than were read")
    except GraphError as exc:
        out["notes"].append(f"MFA registration: {exc.status}: {exc.detail}")
    return out


# ── Advanced hunting ───────────────────────────────────────────────────────


def run_hunting_query(client: GraphClient, query: str, *, timespan_days: int = 7) -> tuple[list[str], list[dict[str, Any]]]:
    """``runHuntingQuery``: (column names, rows). Raises :class:`GraphError`;
    a table the tenant's licences do not provide is a 400 whose detail says
    "Failed to resolve table"."""
    query = str(query or "").strip()
    if not query:
        raise GraphError(STATUS_ERROR, "query is empty")
    days = _clamp(timespan_days, 1, HUNTING_MAX_DAYS, 7)
    payload = client.post(
        "/v1.0/security/runHuntingQuery", {"Query": query, "Timespan": f"P{days}D"}, permission=HUNTING_PERMISSION
    )
    schema = [_s(c.get("name")) for c in (payload.get("schema") or []) if isinstance(c, dict) and _s(c.get("name"))]
    rows = [r for r in (payload.get("results") or []) if isinstance(r, dict)]
    return schema, rows
