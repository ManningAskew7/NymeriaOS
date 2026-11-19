"""App-only Microsoft Graph client for the security log bot and analyst tools.

Reads Entra sign-ins and directory audits, Defender alerts, Identity
Protection risk detections and the Intune device inventory with an
APPLICATION credential (client credentials grant, certificate or client
secret). It is deliberately unrelated to the delegated Outlook login
(``tools/outlook_graph.py``): different app, different consent, no shared
token or scope, so a lapsed mailbox login never blinds the monitor and the
monitor's broad read grants never ride a user's mail session.

Shape:

- :class:`GraphAppCredential` is the plain credential (resolved from the
  vault by ``tools/security_logs.py``; this module never touches the vault).
- :class:`GraphClient` mints and caches tokens (until 60 s before expiry,
  keyed by a digest of the credential) and issues every request through
  ``core.http_policy.httpx_request_with_policy`` with redirects off. Hosts are
  module constants; a response-supplied ``@odata.nextLink`` is followed only
  when it stays on :data:`GRAPH_ROOT`, so a bearer token never leaves Graph.
- :func:`collect` runs one collector and NEVER raises: every failure becomes
  a :class:`CollectResult` status (``ok``, ``partial``, ``throttled``,
  ``unauthorized``, ``forbidden``, ``not_configured``, ``error``,
  ``unknown_source``) with a human detail. Events and cursor are usable
  whatever the status.
- The normalisers turn Graph records into :class:`SecurityEvent` with the
  priorities the triage contract asks for.

Cursor contract. The cursor is opaque to the caller. Graph returns sign-ins
and Defender alerts newest first and supports no ``$orderby`` for them
(directory audits are asked for newest first explicitly; see
:data:`SOURCES`), so a page cap cannot safely stop "early" the way an
ascending feed could. Each pass therefore queries a closed window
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
"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

from .security_events import (
    PRIORITY_HIGH,
    PRIORITY_NORMAL,
    SecurityEvent,
    flatten,
    parse_time,
    utcnow,
)

logger = logging.getLogger(__name__)

# ── Constants ──────────────────────────────────────────────────────────────

GRAPH_ROOT = "https://graph.microsoft.com"
GRAPH_V1 = GRAPH_ROOT + "/v1.0"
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

_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,252}$")
_CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,63}$")
_ALERT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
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
            try:
                response = self._request(
                    "GET",
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                    timeout=self._request_timeout(),
                )
            except GraphError:
                raise
            except Exception as exc:
                raise GraphError(STATUS_ERROR, f"Graph request failed: {type(exc).__name__}: {flatten(exc, 200)}") from exc
            status_code = int(getattr(response, "status_code", 0) or 0)
            if status_code == 200:
                payload = _json(response)
                if not isinstance(payload, dict):
                    raise GraphError(STATUS_ERROR, "Graph returned a non-JSON body", http_status=200)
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


def normalize_signin(record: dict[str, Any]) -> SecurityEvent:
    status = record.get("status") if isinstance(record.get("status"), dict) else {}
    device = record.get("deviceDetail") if isinstance(record.get("deviceDetail"), dict) else {}
    location = record.get("location") if isinstance(record.get("location"), dict) else {}
    try:
        code = int(status.get("errorCode") or 0)
    except (TypeError, ValueError):
        code = -1
    success = code == 0
    upn = _s(record.get("userPrincipalName")) or _s(record.get("userDisplayName"))
    app = _s(record.get("appDisplayName"))
    risk = _s(record.get("riskLevelDuringSignIn")).lower()
    failure = _s(status.get("failureReason"))
    result = "success" if success else f"failure {code}" + (f" {failure}" if failure else "")
    detail = {
        "result": result,
        "country": _s(location.get("countryOrRegion")),
        "city": _s(location.get("city")),
        "app": app,
        "resource": _s(record.get("resourceDisplayName")),
        "client_app": _s(record.get("clientAppUsed")),
        "device_managed": _bool_text(device.get("isManaged")),
        "device_compliant": _bool_text(device.get("isCompliant")),
        "os": _s(device.get("operatingSystem")),
        "risk": risk if risk and risk not in {"none", "hidden"} else "",
        "ca": _s(record.get("conditionalAccessStatus")),
        "device_id": _s(device.get("deviceId")),
    }
    verb = "succeeded" if success else "failed"
    summary = f"Sign-in by {upn or 'unknown user'} to {app or 'an app'} {verb}"
    if not success and failure:
        summary += f": {failure}"
    return SecurityEvent(
        source="entra_signin",
        kind="signin_success" if success else "signin_failure",
        event_time=parse_time(record.get("createdDateTime")) or utcnow(),
        summary=summary,
        source_id=_s(record.get("id")),
        priority=PRIORITY_HIGH if risk in _RISKY else PRIORITY_NORMAL,
        actor=upn,
        host=_s(device.get("displayName")),
        ip=_s(record.get("ipAddress")),
        target=app,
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


def normalize_directory_audit(record: dict[str, Any]) -> SecurityEvent:
    initiated = record.get("initiatedBy") if isinstance(record.get("initiatedBy"), dict) else {}
    user = initiated.get("user") if isinstance(initiated.get("user"), dict) else {}
    app = initiated.get("app") if isinstance(initiated.get("app"), dict) else {}
    actor = _s(user.get("userPrincipalName")) or _s(user.get("displayName"))
    if not actor and app:
        actor = "app:" + (_s(app.get("displayName")) or _s(app.get("servicePrincipalName")) or _s(app.get("appId")))
    targets = [t for t in (record.get("targetResources") or []) if isinstance(t, dict)]
    first = targets[0] if targets else {}
    target = _s(first.get("userPrincipalName")) or _s(first.get("displayName")) or _s(first.get("id"))
    if len(targets) > 1:
        target += f" (+{len(targets) - 1} more)"
    changed: list[str] = []
    for t in targets:
        for prop in t.get("modifiedProperties") or []:
            if isinstance(prop, dict) and _s(prop.get("displayName")):
                changed.append(_s(prop.get("displayName")))
    activity = _s(record.get("activityDisplayName"))
    category = _s(record.get("category"))
    result = _s(record.get("result"))
    detail = {
        "activity": activity,
        "category": category,
        "result": result,
        "reason": _s(record.get("resultReason")),
        "target_type": _s(first.get("type")),
        "service": _s(record.get("loggedByService")),
        "changed": ", ".join(dict.fromkeys(changed))[:300],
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


def normalize_alert(record: dict[str, Any]) -> SecurityEvent:
    severity = _s(record.get("severity")).lower()
    actor, host, ip, target = _evidence_identity(record)
    mitre = record.get("mitreTechniques") or []
    detail = {
        "severity": severity,
        "status": _s(record.get("status")),
        "category": _s(record.get("category")),
        "service": _s(record.get("serviceSource")),
        "detection": _s(record.get("detectionSource")),
        "incident": _s(record.get("incidentId")),
        "mitre": ", ".join(_s(m) for m in mitre if _s(m))[:200] if isinstance(mitre, list) else "",
        "evidence": str(len(_evidence_list(record))) if _evidence_list(record) else "",
    }
    title = _s(record.get("title")) or "Defender alert"
    return SecurityEvent(
        source="defender",
        kind="alert",
        event_time=parse_time(record.get("createdDateTime")) or utcnow(),
        summary=f"Defender alert ({severity or 'unknown'}): {title}",
        source_id=_s(record.get("id")),
        priority=PRIORITY_HIGH if severity in _RISKY else PRIORITY_NORMAL,
        actor=actor,
        host=host,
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


# The gap cursor (module docstring) needs each source paged NEWEST FIRST.
# Per the Graph v1.0 list docs (checked 2026-11-20):
# - signIns: "by default, the most recent sign-ins are returned first" and
#   "listed in descending order based on createdDateTime"; supports only
#   $top, $skiptoken and $filter, so no $orderby is sent.
# - alerts_v2: "The most recent alerts are displayed at the top of the list";
#   supports $count, $filter, $skip, $top, so no $orderby is sent.
# - directoryAudits: documents no default order but supports $orderby, so it
#   is asked for activityDateTime desc explicitly.
# - riskDetections: documents no order and supports only $filter and
#   $select, so no $orderby can be sent; collect()'s out-of-order guard is
#   what keeps a truncated pass from skipping records there.
SOURCES: dict[str, SourceSpec] = {
    "entra_signins": SourceSpec(
        "/v1.0/auditLogs/signIns",
        "createdDateTime",
        500,
        "AuditLog.Read.All (and an Entra ID P1 licence)",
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
        "createdDateTime",
        200,
        "SecurityAlert.Read.All",
        normalize_alert,
    ),
    "risk_detections": SourceSpec(
        "/v1.0/identityProtection/riskDetections",
        "detectedDateTime",
        200,
        "IdentityRiskEvent.Read.All (full data needs Entra ID P2)",
        normalize_risk_detection,
        opt_in=True,
    ),
}

DEFAULT_SOURCES: tuple[str, ...] = tuple(name for name, spec in SOURCES.items() if not spec.opt_in)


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
        window, note = _parse_cursor(cursor, now=now, lookback=lookback)
        start = min(window.start, now)
        end = window.gap_end or now
        params = {
            "$filter": (
                f"{spec.time_field} ge {_graph_time(start)} and "
                f"{spec.time_field} le {_graph_time(end, ceil=True)}"
            ),
            "$top": str(min(spec.page_size, max_events)),
        }
        if spec.order_by:
            params["$orderby"] = spec.order_by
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


def lookup_signins(
    client: GraphClient,
    *,
    since: datetime,
    until: datetime,
    user: str = "",
    ip: str = "",
    failures_only: bool = False,
    limit: int = 50,
) -> tuple[list[SecurityEvent], bool]:
    """Sign-ins in a time range, optionally by UPN and/or IP; newest first."""
    clauses = [_window_filter("createdDateTime", since, until)]
    if user.strip():
        clauses.append(f"userPrincipalName eq {odata_quote(user.strip().lower())}")
    if ip.strip():
        clauses.append(f"ipAddress eq {odata_quote(ip.strip())}")
    if failures_only:
        clauses.append("status/errorCode ne 0")
    records, truncated = client.pages(
        "/v1.0/auditLogs/signIns",
        {"$filter": " and ".join(clauses), "$top": str(min(500, max(limit, 1)))},
        permission=SOURCES["entra_signins"].permission,
        page_cap=5,
        item_cap=limit,
    )
    events = sorted((normalize_signin(r) for r in records), key=lambda e: e.event_time, reverse=True)
    return events[:limit], truncated or len(events) > limit


def lookup_directory_audits(
    client: GraphClient,
    *,
    since: datetime,
    until: datetime,
    actor: str = "",
    target: str = "",
    activity: str = "",
    limit: int = 50,
) -> tuple[list[SecurityEvent], bool]:
    """Directory audits in a time range; ``actor`` (initiating UPN) filters
    server-side, ``target`` and ``activity`` (case-insensitive substrings)
    client-side. Newest first."""
    clauses = [_window_filter("activityDateTime", since, until)]
    if actor.strip():
        clauses.append(f"initiatedBy/user/userPrincipalName eq {odata_quote(actor.strip().lower())}")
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
    events = [normalize_directory_audit(r) for r in records]
    target_l, activity_l = target.strip().lower(), activity.strip().lower()
    if target_l:
        events = [e for e in events if target_l in e.target.lower()]
    if activity_l:
        events = [e for e in events if activity_l in e.detail.get("activity", "").lower()]
    events.sort(key=lambda e: e.event_time, reverse=True)
    return events[:limit], truncated or len(events) > limit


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
