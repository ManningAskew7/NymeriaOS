"""Encrypted credential vault for Nymeria-native and MCP tool auth.

The vault intentionally separates secret material from public connection
metadata. Callers can list, bind, test, and audit credentials without ever
receiving plaintext. Runtime executors resolve explicit credential references
only at the point where a tool needs to inject a header, env var, token cache,
or similar secret.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets as py_secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Union

from cryptography.fernet import InvalidToken

from . import secrets as nymeria_secrets

logger = logging.getLogger(__name__)


class _SystemActor:
    """Sentinel: a credential read with no user principal behind it.

    Exists so that "nobody is asking for this, the platform is" has to be
    written down. The vault's read path takes an actor with no default, so the
    alternative to naming a user is naming this, which `rg SYSTEM_ACTOR` finds
    in one command. That is the entire design goal: the previous shape made an
    unauthorized read the consequence of forgetting a keyword argument, which
    is invisible in review and in diffs.

    Passing this skips the owner check, so every use is a deliberate assertion
    that the caller has already established authority some other way.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "SYSTEM_ACTOR"


SYSTEM_ACTOR = _SystemActor()


class _UnattributedActor:
    """Sentinel: a caller that could not name a principal at all.

    Distinct from :data:`SYSTEM_ACTOR`, which asserts "the platform is asking
    and has established authority elsewhere". This one asserts the opposite:
    the code path expected a user and did not find one. It is DENIED for
    user-owned records.

    A sentinel rather than a reserved string like ``"__unattributed__"``,
    because user ids are chosen by the caller of
    ``AccountsRepo.create_user(user_id, ...)``. A reserved string is one
    ``create_user("__unattributed__", ...)`` away from being a real principal
    that compares equal to the marker, which would turn "we do not know who
    this is" into "this is the owner" for anything that account owns.
    """

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNATTRIBUTED_ACTOR"


UNATTRIBUTED_ACTOR = _UnattributedActor()

# How the sentinels are written in the audit trail. Distinct markers rather
# than NULL: "the platform read this" and "nobody recorded who read this" were
# previously the same row, and only one of them is acceptable.
#
# Known limitation: a user account created with one of these exact ids would
# produce audit rows indistinguishable from a sentinel read. Fixing that
# properly needs a separate actor_kind column rather than a reserved value,
# which is a schema migration; it is tracked rather than bodged here. The
# AUTHORIZATION collision is closed above, which is the half that grants access.
SYSTEM_ACTOR_AUDIT_ID = "__system__"
UNATTRIBUTED_ACTOR_AUDIT_ID = "__unattributed__"

# The actor for a plaintext read: a user id, or an explicit "no principal".
# Deliberately NOT Optional[str] -- `None` must not be spellable, or the old
# fail-open returns as a one-character diff.
Actor = Union[str, _SystemActor, _UnattributedActor]


def _audit_actor_id(actor: Actor) -> str:
    """Render an actor for the audit trail."""
    if isinstance(actor, _SystemActor):
        return SYSTEM_ACTOR_AUDIT_ID
    if isinstance(actor, _UnattributedActor):
        return UNATTRIBUTED_ACTOR_AUDIT_ID
    return actor


OwnerType = str
CredentialStatus = str


SCHEMA = """
CREATE TABLE IF NOT EXISTS credentials (
    id                   TEXT PRIMARY KEY,
    owner_type           TEXT NOT NULL,
    owner_user_id        TEXT REFERENCES users(id) ON DELETE CASCADE,
    name                 TEXT NOT NULL,
    provider             TEXT NOT NULL,
    kind                 TEXT NOT NULL,
    account_label        TEXT,
    status               TEXT NOT NULL DEFAULT 'active',
    metadata_json        TEXT NOT NULL DEFAULT '{}',
    scopes_json          TEXT NOT NULL DEFAULT '[]',
    allowed_targets_json TEXT NOT NULL DEFAULT '[]',
    expires_at           TEXT,
    last_used_at         TEXT,
    last_tested_at       TEXT,
    disabled_at          TEXT,
    created_by_user_id   TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credentials_owner ON credentials(owner_type, owner_user_id);
CREATE INDEX IF NOT EXISTS idx_credentials_provider ON credentials(provider, kind);
CREATE INDEX IF NOT EXISTS idx_credentials_status ON credentials(status);

CREATE TABLE IF NOT EXISTS credential_secret_fields (
    credential_id TEXT NOT NULL REFERENCES credentials(id) ON DELETE CASCADE,
    field_name    TEXT NOT NULL,
    ciphertext    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (credential_id, field_name)
);

CREATE TABLE IF NOT EXISTS credential_bindings (
    id                 TEXT PRIMARY KEY,
    credential_id      TEXT NOT NULL REFERENCES credentials(id) ON DELETE CASCADE,
    target_type        TEXT NOT NULL,
    target_id          TEXT NOT NULL,
    binding_name       TEXT,
    created_by_user_id TEXT,
    created_at         TEXT NOT NULL,
    UNIQUE(credential_id, target_type, target_id, binding_name)
);
CREATE INDEX IF NOT EXISTS idx_credential_bindings_target
ON credential_bindings(target_type, target_id);

CREATE TABLE IF NOT EXISTS credential_audit_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    credential_id TEXT REFERENCES credentials(id) ON DELETE SET NULL,
    actor_user_id TEXT,
    event_type    TEXT NOT NULL,
    target_type   TEXT,
    target_id     TEXT,
    details_json  TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_credential_audit_credential
ON credential_audit_events(credential_id, created_at);

-- Migration watermarks, keyed by component. Declared here as well as in
-- AccountsRepo because this file is SHARED by several repos (accounts, chat
-- bindings, notification destinations, this vault) and any of them may open it
-- first; ``IF NOT EXISTS`` makes that a no-op for whoever loses the race.
-- Deliberately not PRAGMA user_version: that is one counter for the whole FILE,
-- so whichever component stamped it first would silently suppress every other
-- component's migrations forever.
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


CREDENTIAL_REF_PATTERN = re.compile(
    r"\$\{credential:([A-Za-z][A-Za-z0-9_-]{2,127})\.([A-Za-z][A-Za-z0-9_-]{0,63})\}"
)

# The two halves of the ref above, on their own, for callers that BUILD a ref
# out of caller-supplied parts rather than matching one. They live here so the
# grammar cannot drift from the pattern that has to parse the result: a builder
# that accepts something this pattern rejects emits a string which either fails
# to resolve or, worse, parses as more than one reference.
CREDENTIAL_ID_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,127}")
CREDENTIAL_FIELD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


class CredentialNotFound(LookupError):
    pass


class CredentialAccessDenied(PermissionError):
    pass


class CredentialSecretUnavailable(RuntimeError):
    pass


@dataclass(frozen=True)
class CredentialRecord:
    id: str
    owner_type: OwnerType
    owner_user_id: Optional[str]
    name: str
    provider: str
    kind: str
    account_label: Optional[str]
    status: CredentialStatus
    metadata: dict[str, Any]
    scopes: list[str]
    allowed_targets: list[str]
    expires_at: Optional[str]
    last_used_at: Optional[str]
    last_tested_at: Optional[str]
    disabled_at: Optional[str]
    created_by_user_id: Optional[str]
    created_at: str
    updated_at: str
    secret_fields: list[str]

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "owner_type": self.owner_type,
            "owner_user_id": self.owner_user_id,
            "name": self.name,
            "provider": self.provider,
            "kind": self.kind,
            "account_label": self.account_label,
            "status": self.status,
            "metadata": self.metadata,
            "scopes": self.scopes,
            "allowed_targets": self.allowed_targets,
            "expires_at": self.expires_at,
            "last_used_at": self.last_used_at,
            "last_tested_at": self.last_tested_at,
            "disabled_at": self.disabled_at,
            "created_by_user_id": self.created_by_user_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "secret_fields": self.secret_fields,
            "has_secret": bool(self.secret_fields),
        }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _json_loads(value: str, fallback: Any) -> Any:
    try:
        return json.loads(value) if value else fallback
    except Exception:
        return fallback


def _safe_segment(value: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in value)
    return safe.strip("._") or "default"


def _stable_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:28]
    return f"{prefix}_{digest}"


def _new_id() -> str:
    return f"cred_{py_secrets.token_urlsafe(18).replace('-', '_')}"


def _provider_from_cache_filename(cache_filename: str) -> str:
    stem = cache_filename.rsplit(".", 1)[0].lower()
    return {
        "microsoft": "microsoft",
        "google_calendar": "google_calendar",
        "google_docs": "google_docs",
        "google_gmail": "google_gmail",
    }.get(stem, stem)


def _cache_display_name(cache_filename: str) -> str:
    provider = _provider_from_cache_filename(cache_filename)
    return {
        "microsoft": "Microsoft / Outlook",
        "google_calendar": "Google Calendar",
        "google_docs": "Google Docs / Drive / Sheets",
        "google_gmail": "Google Gmail",
    }.get(provider, provider.replace("_", " ").title())


def _summarize_cache(cache: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str], Optional[str]]:
    accounts = cache.get("accounts") if isinstance(cache, dict) else None
    summaries: list[dict[str, Any]] = []
    scopes: set[str] = set()
    expires: list[str] = []

    if isinstance(accounts, dict):
        for account_id, account in accounts.items():
            if not isinstance(account, dict):
                continue
            saved_scopes = account.get("scopes")
            if isinstance(saved_scopes, list):
                scopes.update(str(s) for s in saved_scopes)
            expires_at = account.get("expires_at")
            if expires_at is not None:
                expires.append(str(expires_at))
            summaries.append(
                {
                    "account_id": str(account_id),
                    "email": account.get("email") or account.get("mail"),
                    "name": account.get("name") or account.get("displayName"),
                    "expires_at": expires_at,
                    "scopes": saved_scopes if isinstance(saved_scopes, list) else [],
                    "has_refresh_token": bool(account.get("refresh_token")),
                    "has_access_token": bool(account.get("access_token")),
                }
            )

    if "moodle" in cache and isinstance(cache.get("moodle"), dict):
        moodle = cache["moodle"]
        summaries.append(
            {
                "account_id": "moodle",
                "email": None,
                "name": moodle.get("sitename") or moodle.get("site_name") or "Moodle",
                "expires_at": None,
                "scopes": [],
                "has_refresh_token": False,
                "has_access_token": bool(moodle.get("wstoken")),
            }
        )
    if cache.get("calendar_url"):
        summaries.append(
            {
                "account_id": "calendar",
                "name": "Calendar export",
                "has_access_token": True,
            }
        )
    if cache.get("rss_feeds"):
        summaries.append(
            {
                "account_id": "rss",
                "name": "RSS feeds",
                "count": len(cache.get("rss_feeds") or []),
                "has_access_token": True,
            }
        )

    return summaries, sorted(scopes), min(expires) if expires else None


def _row_to_record(row: sqlite3.Row, secret_fields: Iterable[str]) -> CredentialRecord:
    return CredentialRecord(
        id=row["id"],
        owner_type=row["owner_type"],
        owner_user_id=row["owner_user_id"],
        name=row["name"],
        provider=row["provider"],
        kind=row["kind"],
        account_label=row["account_label"],
        status=row["status"],
        metadata=_json_loads(row["metadata_json"], {}),
        scopes=list(_json_loads(row["scopes_json"], [])),
        allowed_targets=list(_json_loads(row["allowed_targets_json"], [])),
        expires_at=row["expires_at"],
        last_used_at=row["last_used_at"],
        last_tested_at=row["last_tested_at"],
        disabled_at=row["disabled_at"],
        created_by_user_id=row["created_by_user_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        secret_fields=sorted(secret_fields),
    )


class CredentialVaultRepo:
    """Thread-safe SQLite repository for encrypted credentials."""

    # SQLITE_MAX_VARIABLE_NUMBER is 999 on older builds; 500 stays well under it.
    _SECRET_FIELDS_BATCH = 500

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()
        logger.info("CredentialVaultRepo initialized at %s", self.db_path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(SCHEMA)
            self._migrate_locked(conn)
            conn.commit()

    # Component key for :data:`SCHEMA_MIGRATIONS`. This database file is SHARED:
    # AccountsRepo, ChatBindingsRepo and NotificationDestinationsRepo all open
    # the same ``accounts.db`` (see ``core/agent.py``). That is why the version
    # is a row keyed by component and NOT ``PRAGMA user_version``, which is one
    # counter for the whole file. With the PRAGMA, whichever component migrated
    # first would stamp the counter and every other component's migration would
    # be skipped forever, silently. Here that failure mode is "unreachable"
    # rather than "we happened to go first".
    # Key in the shared ``schema_meta`` watermark table. Namespaced because that
    # table belongs to the file, not to this repo.
    _MIGRATION_KEY = "credential_vault.schema_version"
    _SCHEMA_VERSION = 1

    def _read_version_locked(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = ?", (self._MIGRATION_KEY,)
        ).fetchone()
        if row is None:
            return 0
        try:
            return int(row["value"])
        except (TypeError, ValueError):
            return 0

    def _migrate_locked(self, conn: sqlite3.Connection) -> None:
        """Run data migrations that the bare ``CREATE TABLE`` cannot express.

        Versioned on a stored watermark rather than on the shape of the data.
        That distinction is the whole point: the v1 backfill below rewrites rows
        whose ``allowed_targets`` is empty, and once empty means DENY, a
        condition-gated version of it would re-widen, on every startup, any row
        an operator had deliberately narrowed to nothing.

        Double-checked: the watermark is read WITHOUT a lock first, so the
        already-migrated path (every start after the first) takes no write lock
        at all. Only a process that sees work to do escalates to
        ``BEGIN IMMEDIATE`` and re-reads inside the transaction. Both halves
        matter. Without the re-read, a cold Docker start runs api, worker and
        mcp through the same backfill and each writes its own audit row, in the
        subsystem whose entire job is an honest audit trail. Without the
        lock-free pre-check, every process takes a write lock on every boot to
        discover it has nothing to do, and they serialise on it: with four repos
        sharing this file, that is a 30-second stall (the ``_connect`` busy
        timeout) and then an unhandled ``OperationalError`` out of startup.
        """
        if self._read_version_locked(conn) >= self._SCHEMA_VERSION:
            return
        conn.execute("BEGIN IMMEDIATE")
        version = self._read_version_locked(conn)
        if version >= self._SCHEMA_VERSION:
            conn.commit()
            return
        if version < 1:
            self._backfill_empty_allowed_targets_locked(conn)
        conn.execute(
            """
            INSERT INTO schema_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = ?
            """,
            (
                self._MIGRATION_KEY,
                str(self._SCHEMA_VERSION),
                str(self._SCHEMA_VERSION),
            ),
        )

    # Which targets each credential KIND is legitimately read with. Values are
    # the union of every reader for that kind, not a guess at the single right
    # one: the backfill's job is not to scope these perfectly, it is to stop a
    # secret that was never an MCP credential from being reachable through the
    # MCP path. That path is the only reader that resolves as SYSTEM_ACTOR, so
    # it is the only one where `allowed_targets` is the sole gate; every other
    # reader re-checks ownership. Granting the union cannot break a working
    # deployment, and still drops `mcp_server:*`.
    #
    # Sources, so this is auditable rather than inferred:
    #   native_auth_cache:*  load_legacy_cache, the only reader of cache_json
    #   native_tool:*        native_credentials, auth_cache_utils; also what
    #                        auth_cache_utils/oauth_callback_handler already
    #                        self-heal an empty oauth_token row to
    #   llm_provider:*/thread:*  llm_credentials._target_candidates
    #   custom_tool:*        custom_tools' HTTP executor
    #   mcp_server:*         mcp_manager, for the MCP-only kinds
    _LLM_READERS = ["llm_provider:*", "thread:*"]
    _GENERIC_READERS = ["native_tool:*", "llm_provider:*", "thread:*", "custom_tool:*"]
    _EMPTY_TARGET_BACKFILL: dict[str, list[str]] = {
        "legacy_token_cache": ["native_auth_cache:*"],
        "oauth_cache": ["native_auth_cache:*"],
        "oauth_token": ["native_tool:*"],
        # google_sheets.py reads this with native_tool:google_sheets.
        "service_account": ["native_tool:*"],
        # `env_var` is what `migrate_mcp_encrypted_env_vars` writes, and it is
        # only ever read back through the MCP path.
        "env_var": ["mcp_server:*"],
        "api_key": _GENERIC_READERS,
        "pat": _GENERIC_READERS,
        "secret": _GENERIC_READERS,
        "form": _GENERIC_READERS,
        # The rest of `llm_credentials.LLM_CREDENTIAL_KINDS`. Listed explicitly
        # rather than left to the wildcard fallback: these are real kinds this
        # codebase writes, and "unclassified" should mean "we do not know the
        # readers", not "nobody enumerated them".
        "llm_provider": _LLM_READERS,
        "llm_connection": _LLM_READERS,
        "provider_connection": _LLM_READERS,
        "openai_compatible": _LLM_READERS,
        "connection": _LLM_READERS,
    }

    # What an unrecognised kind gets: the wildcard, i.e. exactly the reach it
    # has today. Deliberately NOT a narrowing. A kind this table does not know
    # is a kind whose readers were not enumerated, and a wrong guess there is a
    # silent failure (`load_token_cache` swallows a denial at debug level and
    # its on-disk fallback was deleted after the vault save, so the user is
    # simply signed out). Loud logging over silent breakage.
    _EMPTY_TARGET_FALLBACK: list[str] = ["*"]

    @classmethod
    def default_targets_for_kind(
        cls, kind: str, provider: Optional[str] = None
    ) -> list[str]:
        """What a caller that did not name a target gets, by credential kind.

        Shared with the v1 migration on purpose: "which call sites legitimately
        read this kind" is one fact, and a default that drifted from the
        backfill would mean a freshly saved credential behaved differently from
        an identical migrated one.

        This is why an agent can still save a credential the lazy way. The
        agent writes secrets but never reads them back, so the useful default
        is not "deny" (which would make a saved credential inert and push
        people back to pasting keys into config) but "the readers this kind is
        for, and not the one that skips the owner check".
        """
        targets, _known = cls._default_targets(kind, provider)
        return targets

    @classmethod
    def _default_targets(
        cls, kind: str, provider: Optional[str]
    ) -> tuple[list[str], bool]:
        """Resolve (targets, was_classified) for a kind/provider pair.

        The single source for BOTH the create path and the v1 migration, which
        is why provider is a parameter rather than a branch in the migration
        loop: a freshly saved credential and an identical migrated one have to
        land on the same targets, or the two answers drift apart exactly where
        nobody looks.
        """
        if str(provider or "") == "mcp":
            # An MCP credential is the one family whose reader IS the MCP path,
            # so the kind table would point it at the wrong place: it shares
            # kinds ("secret", "env_var") with ordinary rows that must NOT be
            # MCP-readable.
            return ["mcp_server:*"], True
        targets = cls._EMPTY_TARGET_BACKFILL.get(kind)
        if targets is None:
            return list(cls._EMPTY_TARGET_FALLBACK), False
        return list(targets), True

    def _backfill_empty_allowed_targets_locked(self, conn: sqlite3.Connection) -> None:
        """Make every implicit "any target may read" grant explicit.

        Empty currently MEANS unrestricted, so this changes no behaviour on its
        own; it writes down what the row already permits so that empty can then
        be redefined as deny. Rows that already carry targets are untouched.
        """
        rows = conn.execute(
            """
            SELECT id, kind, provider FROM credentials
            WHERE allowed_targets_json IN ('[]', '')
            """
        ).fetchall()
        if not rows:
            return
        unclassified: list[str] = []
        for row in rows:
            kind = str(row["kind"] or "")
            targets, known = self._default_targets(kind, row["provider"])
            if not known:
                unclassified.append(f"{row['id']} (kind={kind or '?'})")
            # ``updated_at`` is deliberately NOT touched. This migration writes
            # down what a row already permitted, so it changes no user-visible
            # behaviour, and the timestamp is read as one: the stale-OAuth sweep
            # in ``tools/auth_manager.py`` picks the survivor among duplicate
            # rows with ``max(key=updated_at)``. Stamping every row with one
            # value collapses that ordering into a tie, and the tie resolves to
            # whichever row came back first, so the sweep can nominate the
            # NEWER token for deletion.
            conn.execute(
                "UPDATE credentials SET allowed_targets_json = ? WHERE id = ?",
                (_json_dumps(targets), row["id"]),
            )
            self._audit_locked(
                conn,
                credential_id=str(row["id"]),
                actor_user_id=SYSTEM_ACTOR_AUDIT_ID,
                event_type="allowed_targets_backfilled",
                details={"kind": kind, "targets": list(targets)},
            )
        logger.info(
            "Credential vault: recorded explicit allowed_targets on %d row(s) "
            "that previously relied on the empty-means-any default",
            len(rows),
        )
        if unclassified:
            logger.warning(
                "Credential vault: %d credential row(s) kept an UNRESTRICTED "
                "allowed_targets because their kind has no known reader set. "
                "They are no less permissive than before, but they are the ones "
                "worth narrowing by hand: %s",
                len(unclassified),
                ", ".join(unclassified),
            )

    def _secret_field_names(self, conn: sqlite3.Connection, credential_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT field_name FROM credential_secret_fields WHERE credential_id = ?",
            (credential_id,),
        ).fetchall()
        return [r["field_name"] for r in rows]

    def _secret_field_names_for(
        self, conn: sqlite3.Connection, credential_ids: list[str]
    ) -> dict[str, list[str]]:
        """Group secret field names for many credentials in one query per batch.

        Avoids the N+1 the per-row ``_secret_field_names`` would issue when
        building records for a whole list. Field order within each list is left
        as returned; callers sort via ``_row_to_record``.
        """
        grouped: dict[str, list[str]] = {}
        if not credential_ids:
            return grouped
        for start in range(0, len(credential_ids), self._SECRET_FIELDS_BATCH):
            batch = credential_ids[start : start + self._SECRET_FIELDS_BATCH]
            placeholders = ",".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT credential_id, field_name FROM credential_secret_fields "
                f"WHERE credential_id IN ({placeholders})",
                tuple(batch),
            ).fetchall()
            for row in rows:
                grouped.setdefault(row["credential_id"], []).append(row["field_name"])
        return grouped

    def create_credential(
        self,
        *,
        owner_type: OwnerType,
        owner_user_id: Optional[str],
        name: str,
        provider: str,
        kind: str,
        secret_fields: Optional[dict[str, str]] = None,
        metadata: Optional[dict[str, Any]] = None,
        scopes: Optional[list[str]] = None,
        allowed_targets: Optional[list[str]] = None,
        account_label: Optional[str] = None,
        expires_at: Optional[str] = None,
        status: CredentialStatus = "active",
        created_by_user_id: Optional[str] = None,
        credential_id: Optional[str] = None,
    ) -> CredentialRecord:
        if owner_type not in {"user", "system"}:
            raise ValueError("owner_type must be 'user' or 'system'")
        if owner_type == "user" and not owner_user_id:
            raise ValueError("owner_user_id is required for user-owned credentials")
        cid = credential_id or _new_id()
        now = _now()
        metadata = metadata or {}
        scopes = scopes or []
        # ``None`` means "the caller did not say", and gets the kind's reader
        # set. An explicit ``[]`` means "nothing may read this" and is
        # respected: once empty denies, that is a legitimate thing to ask for,
        # and silently widening it would make the lockout unspellable.
        allowed_targets = (
            self.default_targets_for_kind(kind, provider)
            if allowed_targets is None
            else list(allowed_targets)
        )
        secret_fields = secret_fields or {}

        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO credentials (
                    id, owner_type, owner_user_id, name, provider, kind,
                    account_label, status, metadata_json, scopes_json,
                    allowed_targets_json, expires_at, created_by_user_id,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    owner_type,
                    owner_user_id,
                    name,
                    provider,
                    kind,
                    account_label,
                    status,
                    _json_dumps(metadata),
                    _json_dumps(scopes),
                    _json_dumps(allowed_targets),
                    expires_at,
                    created_by_user_id,
                    now,
                    now,
                ),
            )
            for field_name, plaintext in secret_fields.items():
                conn.execute(
                    """
                    INSERT INTO credential_secret_fields
                    (credential_id, field_name, ciphertext, updated_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (cid, field_name, nymeria_secrets.encrypt(plaintext), now),
                )
            conn.commit()
            self._audit_locked(
                conn,
                credential_id=cid,
                actor_user_id=created_by_user_id,
                event_type="created",
                details={"provider": provider, "kind": kind, "secret_fields": sorted(secret_fields)},
            )
            conn.commit()
            # Read back the fresh record on the same (post-commit) connection
            # rather than re-acquiring the lock + opening a second connection via
            # get_credential(); _record_locked is the in-transaction reader the
            # other write methods already use and does not re-acquire self._lock.
            # The row is committed above, so this is byte-identical to the prior
            # post-block re-read.
            record = self._record_locked(conn, cid)
        return record  # type: ignore[return-value]

    def upsert_credential(
        self,
        *,
        credential_id: str,
        owner_type: OwnerType,
        owner_user_id: Optional[str],
        name: str,
        provider: str,
        kind: str,
        secret_fields: Optional[dict[str, str]] = None,
        metadata: Optional[dict[str, Any]] = None,
        scopes: Optional[list[str]] = None,
        allowed_targets: Optional[list[str]] = None,
        account_label: Optional[str] = None,
        expires_at: Optional[str] = None,
        status: CredentialStatus = "active",
        actor_user_id: Optional[str] = None,
    ) -> CredentialRecord:
        if owner_type not in {"user", "system"}:
            raise ValueError("owner_type must be 'user' or 'system'")
        if owner_type == "user" and not owner_user_id:
            raise ValueError("owner_user_id is required for user-owned credentials")
        now = _now()
        metadata = metadata or {}
        scopes = scopes or []
        secret_fields = secret_fields or {}

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, allowed_targets_json FROM credentials WHERE id = ?",
                (credential_id,),
            ).fetchone()
            # Resolving the target list needs to know insert from update, so it
            # happens here rather than up top with the other normalisation.
            #
            #   supplied      -> honoured verbatim, including an explicit []
            #                    ("nothing may read this"), which has to stay
            #                    spellable now that empty denies.
            #   omitted, new  -> the kind's reader set, so a caller that never
            #                    thought about targets still gets a usable row.
            #   omitted, existing -> KEEP what the row already has. "The caller
            #                    did not say" must not silently rewrite scope
            #                    the user set: this UPDATE assigns every column
            #                    unconditionally, so anything else here is data
            #                    loss on every partial update.
            if allowed_targets is not None:
                resolved_targets = list(allowed_targets)
            elif existing is not None:
                resolved_targets = list(
                    _json_loads(existing["allowed_targets_json"], [])
                )
            else:
                resolved_targets = self.default_targets_for_kind(kind, provider)
            allowed_targets = resolved_targets
            if existing:
                conn.execute(
                    """
                    UPDATE credentials
                    SET owner_type = ?, owner_user_id = ?, name = ?, provider = ?,
                        kind = ?, account_label = ?, status = ?, metadata_json = ?,
                        scopes_json = ?, allowed_targets_json = ?, expires_at = ?,
                        updated_at = ?, disabled_at = NULL
                    WHERE id = ?
                    """,
                    (
                        owner_type,
                        owner_user_id,
                        name,
                        provider,
                        kind,
                        account_label,
                        status,
                        _json_dumps(metadata),
                        _json_dumps(scopes),
                        _json_dumps(allowed_targets),
                        expires_at,
                        now,
                        credential_id,
                    ),
                )
                event_type = "updated"
            else:
                conn.execute(
                    """
                    INSERT INTO credentials (
                        id, owner_type, owner_user_id, name, provider, kind,
                        account_label, status, metadata_json, scopes_json,
                        allowed_targets_json, expires_at, created_by_user_id,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        credential_id,
                        owner_type,
                        owner_user_id,
                        name,
                        provider,
                        kind,
                        account_label,
                        status,
                        _json_dumps(metadata),
                        _json_dumps(scopes),
                        _json_dumps(allowed_targets),
                        expires_at,
                        actor_user_id,
                        now,
                        now,
                    ),
                )
                event_type = "created"

            for field_name, plaintext in secret_fields.items():
                conn.execute(
                    """
                    INSERT INTO credential_secret_fields
                    (credential_id, field_name, ciphertext, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(credential_id, field_name) DO UPDATE SET
                        ciphertext = excluded.ciphertext,
                        updated_at = excluded.updated_at
                    """,
                    (
                        credential_id,
                        field_name,
                        nymeria_secrets.encrypt(plaintext),
                        now,
                    ),
                )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=actor_user_id,
                event_type=event_type,
                details={"provider": provider, "kind": kind, "secret_fields": sorted(secret_fields)},
            )
            conn.commit()
            # See create_credential: read back via _record_locked on the same
            # committed connection instead of a second get_credential().
            record = self._record_locked(conn, credential_id)
        return record  # type: ignore[return-value]

    def get_credential(self, credential_id: str) -> Optional[CredentialRecord]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM credentials WHERE id = ?", (credential_id,)
            ).fetchone()
            if row is None:
                return None
            return _row_to_record(row, self._secret_field_names(conn, credential_id))

    def list_credentials(
        self,
        *,
        owner_user_id: Optional[str] = None,
        include_system: bool = False,
        include_disabled: bool = False,
        owner_type: Optional[OwnerType] = None,
    ) -> list[CredentialRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if owner_type:
            clauses.append("owner_type = ?")
            params.append(owner_type)
        elif owner_user_id is not None and include_system:
            clauses.append("(owner_user_id = ? OR owner_type = 'system')")
            params.append(owner_user_id)
        elif owner_user_id is not None:
            clauses.append("owner_user_id = ?")
            params.append(owner_user_id)
        elif not include_system:
            clauses.append("owner_type != 'system'")
        if not include_disabled:
            clauses.append("status != 'disabled'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM credentials {where} ORDER BY provider ASC, name ASC",
                tuple(params),
            ).fetchall()
            field_names = self._secret_field_names_for(conn, [row["id"] for row in rows])
            return [
                _row_to_record(row, field_names.get(row["id"], []))
                for row in rows
            ]

    def delete_credential(
        self,
        credential_id: str,
        *,
        actor_user_id: Optional[str] = None,
        actor_is_admin: bool = False,
    ) -> bool:
        with self._lock, self._connect() as conn:
            record = self._record_locked(conn, credential_id)
            if record is None:
                return False
            self._require_actor_can_access(
                record,
                actor_user_id=actor_user_id,
                actor_is_admin=actor_is_admin,
            )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=actor_user_id,
                event_type="deleted",
            )
            cur = conn.execute("DELETE FROM credentials WHERE id = ?", (credential_id,))
            conn.commit()
            return cur.rowcount > 0

    def disable_credential(
        self,
        credential_id: str,
        *,
        actor_user_id: Optional[str] = None,
        actor_is_admin: bool = False,
    ) -> bool:
        now = _now()
        with self._lock, self._connect() as conn:
            record = self._record_locked(conn, credential_id)
            if record is None or record.status == "disabled":
                return False
            self._require_actor_can_access(
                record,
                actor_user_id=actor_user_id,
                actor_is_admin=actor_is_admin,
            )
            cur = conn.execute(
                """
                UPDATE credentials
                SET status = 'disabled', disabled_at = ?, updated_at = ?
                WHERE id = ? AND status != 'disabled'
                """,
                (now, now, credential_id),
            )
            if cur.rowcount:
                self._audit_locked(
                    conn,
                    credential_id=credential_id,
                    actor_user_id=actor_user_id,
                    event_type="disabled",
                )
            conn.commit()
            return cur.rowcount > 0

    def add_allowed_target(
        self,
        credential_id: str,
        *,
        target: str,
        actor_user_id: Optional[str] = None,
        actor_is_admin: bool = False,
    ) -> bool:
        """Add ``target`` (``"type:id"`` form) to a credential's
        ``allowed_targets_json``.

        Idempotent: returns False if the target was already present, True if it
        was actually added. Raises CredentialNotFound if the credential does not
        exist. Use this when an in-flight prompt resolves and binding to a
        specific MCP server or native tool needs to be recorded on the
        credential row itself, not just in the bookkeeping ``credential_bindings``
        table (which ``_target_allowed`` does not consult).

        Owner-checked, like :meth:`remove_allowed_target`. It was not, and the
        asymmetry was backwards: this is the WIDENING primitive, so it is the
        one that grants a new call site the right to read the plaintext. It
        matters more once an empty ``allowed_targets`` denies rather than
        allows, because then this becomes the remediation path.
        """
        target = target.strip()
        if not target:
            raise ValueError("target must be a non-empty 'type:id' string")
        now = _now()
        with self._lock, self._connect() as conn:
            # Read inside the lock, like the remove twin. The previous
            # unlocked read let a concurrent retarget be silently clobbered by
            # the blind UPDATE below.
            record = self._record_locked(conn, credential_id)
            if record is None:
                raise CredentialNotFound(credential_id)
            self._require_actor_can_access(
                record,
                actor_user_id=actor_user_id,
                actor_is_admin=actor_is_admin,
            )
            existing = list(record.allowed_targets or [])
            if target in existing:
                return False
            existing.append(target)
            conn.execute(
                """
                UPDATE credentials
                SET allowed_targets_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (_json_dumps(existing), now, credential_id),
            )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=actor_user_id,
                event_type="allowed_target_added",
                target_type=target.split(":", 1)[0] if ":" in target else None,
                target_id=target.split(":", 1)[1] if ":" in target else None,
                details={"target": target},
            )
            conn.commit()
        return True

    def remove_allowed_target(
        self,
        credential_id: str,
        *,
        target: str,
        actor_user_id: Optional[str] = None,
        actor_is_admin: bool = False,
    ) -> bool:
        """Remove ``target`` from a credential's runtime allowed targets.

        Idempotent: returns False if the target was not present, True if it was
        removed. Raises CredentialNotFound if the credential does not exist.
        """
        target = target.strip()
        if not target:
            raise ValueError("target must be a non-empty 'type:id' string")
        now = _now()
        with self._lock, self._connect() as conn:
            record = self._record_locked(conn, credential_id)
            if record is None:
                raise CredentialNotFound(credential_id)
            self._require_actor_can_access(
                record,
                actor_user_id=actor_user_id,
                actor_is_admin=actor_is_admin,
            )
            existing = list(record.allowed_targets or [])
            if target not in existing:
                return False
            updated = [item for item in existing if item != target]
            conn.execute(
                """
                UPDATE credentials
                SET allowed_targets_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (_json_dumps(updated), now, credential_id),
            )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=actor_user_id,
                event_type="allowed_target_removed",
                target_type=target.split(":", 1)[0] if ":" in target else None,
                target_id=target.split(":", 1)[1] if ":" in target else None,
                details={"target": target},
            )
            conn.commit()
        return True

    def bind_credential(
        self,
        credential_id: str,
        *,
        target_type: str,
        target_id: str,
        binding_name: Optional[str] = None,
        actor_user_id: Optional[str] = None,
    ) -> str:
        if not self.get_credential(credential_id):
            raise CredentialNotFound(credential_id)
        binding_id = _stable_id("cbind", credential_id, target_type, target_id, binding_name or "")
        now = _now()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO credential_bindings
                (id, credential_id, target_type, target_id, binding_name, created_by_user_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    binding_id,
                    credential_id,
                    target_type,
                    target_id,
                    binding_name,
                    actor_user_id,
                    now,
                ),
            )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=actor_user_id,
                event_type="bound",
                target_type=target_type,
                target_id=target_id,
                details={"binding_name": binding_name},
            )
            conn.commit()
        return binding_id

    def list_bindings(self, credential_id: Optional[str] = None) -> list[dict[str, Any]]:
        where = ""
        params: tuple[Any, ...] = ()
        if credential_id:
            where = "WHERE credential_id = ?"
            params = (credential_id,)
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM credential_bindings {where} ORDER BY created_at DESC",
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def get_binding(self, binding_id: str) -> Optional[dict[str, Any]]:
        """Return a single binding row by id, or None if it does not exist.

        Indexed lookup on the ``credential_bindings`` primary key, mirroring the
        row shape of ``list_bindings`` so callers can build a
        ``CredentialBindingResponse`` directly.
        """
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM credential_bindings WHERE id = ?", (binding_id,)
            ).fetchone()
            return dict(row) if row else None

    def delete_binding(self, binding_id: str, *, actor_user_id: Optional[str] = None) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM credential_bindings WHERE id = ?", (binding_id,)
            ).fetchone()
            cur = conn.execute("DELETE FROM credential_bindings WHERE id = ?", (binding_id,))
            if row:
                self._audit_locked(
                    conn,
                    credential_id=row["credential_id"],
                    actor_user_id=actor_user_id,
                    event_type="unbound",
                    target_type=row["target_type"],
                    target_id=row["target_id"],
                    details={"binding_name": row["binding_name"]},
                )
            conn.commit()
            return cur.rowcount > 0

    def _target_allowed(self, record: CredentialRecord, target_type: Optional[str], target_id: Optional[str]) -> bool:
        """Which call sites may resolve this credential to plaintext.

        An EMPTY list denies. It used to allow everything, which made the gate
        vacuous on exactly the rows that most needed it: every agent-facing
        creation path produced an empty list, and MCP resolution skips the
        owner check by design (it resolves as SYSTEM_ACTOR), so for that reader
        this is the only gate there is. ``"*"`` still allows any target, so an
        intentionally unrestricted credential says so out loud.

        The flip is safe only because the v1 migration wrote an explicit grant
        onto every row that was relying on the old default; do not reorder
        those two, and do not "simplify" this back to a truthy check.
        """
        allowed = record.allowed_targets or []
        if not allowed:
            return False
        if "*" in allowed:
            return True
        if not target_type:
            return False
        candidates = {f"{target_type}:*", f"{target_type}:{target_id or ''}"}
        return bool(candidates.intersection(set(allowed)))

    def _record_locked(
        self,
        conn: sqlite3.Connection,
        credential_id: str,
    ) -> Optional[CredentialRecord]:
        row = conn.execute("SELECT * FROM credentials WHERE id = ?", (credential_id,)).fetchone()
        if row is None:
            return None
        return _row_to_record(row, self._secret_field_names(conn, credential_id))

    def _require_actor_can_access(
        self,
        record: CredentialRecord,
        *,
        actor_user_id: Optional[str],
        actor_is_admin: bool = False,
    ) -> None:
        """Owner check for credential MUTATIONS (delete/disable/retarget).

        ``actor_user_id=None`` still means "skip", which is safe here only
        because every production mutation path performs an equivalent or
        stricter check before calling. Reads do NOT use this: they go through
        ``_require_actor_can_read``, where an absent actor denies. Keeping the
        two apart is deliberate; see that method for why.
        """
        if actor_user_id is None or actor_is_admin or record.owner_type != "user":
            return
        if record.owner_user_id == actor_user_id:
            return
        raise CredentialAccessDenied(
            f"Credential {record.id} is not owned by actor {actor_user_id}"
        )

    def _require_actor_can_read(
        self,
        record: CredentialRecord,
        *,
        actor: Actor,
        actor_is_admin: bool = False,
    ) -> None:
        """Owner check for reading credential PLAINTEXT. Fails closed.

        The difference from the mutation twin is the whole point: there is no
        "no actor supplied, so allow" branch. Every caller that decrypts a
        secret must say on whose behalf, and the only way to opt out is to pass
        ``SYSTEM_ACTOR`` explicitly, which is greppable and reviewable in a way
        that an omitted keyword argument is not.

        What it does NOT do: narrow a ``system``-owned record. That is the
        deployment-wide pool (the operator's global LLM key and friends),
        admin-only to create and deliberately readable by every identified
        principal, because resolving it is what makes an ordinary user's turn
        work. The router agrees (``credentials.py::_can_read``). So this gate
        answers "may this principal read a record owned by someone else", not
        "should this credential be reachable from here": scoping a shared
        credential to particular call sites is ``allowed_targets``' job, and
        keeping a caller-supplied string from naming one at all belongs at the
        surface that accepts the string.
        """
        if actor is UNATTRIBUTED_ACTOR:
            # Explicit, ahead of the admin and system escapes. Falling through
            # would also deny (a sentinel never equals an owner id), but only
            # by accident of comparison, and "we could not identify the caller"
            # must be a stated refusal rather than a near miss.
            raise CredentialAccessDenied(
                f"Credential {record.id} read with no identifiable principal"
            )
        if actor is SYSTEM_ACTOR or actor_is_admin or record.owner_type != "user":
            return
        if record.owner_user_id == actor:
            return
        raise CredentialAccessDenied(
            f"Credential {record.id} is not owned by actor {actor!r}"
        )

    def get_secret_field(
        self,
        credential_id: str,
        field_name: str,
        *,
        actor: Actor,
        actor_is_admin: bool = False,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
    ) -> str:
        with self._lock, self._connect() as conn:
            record = self._record_locked(conn, credential_id)
            if record is None:
                raise CredentialNotFound(credential_id)
            self._require_actor_can_read(
                record,
                actor=actor,
                actor_is_admin=actor_is_admin,
            )
            if record.status == "disabled":
                raise CredentialAccessDenied(f"Credential {credential_id} is disabled")
            if not self._target_allowed(record, target_type, target_id):
                raise CredentialAccessDenied(
                    f"Credential {credential_id} is not allowed for {target_type}:{target_id}"
                )
            secret_row = conn.execute(
                """
                SELECT ciphertext FROM credential_secret_fields
                WHERE credential_id = ? AND field_name = ?
                """,
                (credential_id, field_name),
            ).fetchone()
            if secret_row is None:
                raise CredentialSecretUnavailable(
                    f"Credential {credential_id} has no secret field {field_name}"
                )
            try:
                plaintext = nymeria_secrets.decrypt(secret_row["ciphertext"])
            except (nymeria_secrets.SecretsKeyMissing, nymeria_secrets.SecretsKeyInvalid, InvalidToken) as exc:
                self._audit_locked(
                    conn,
                    credential_id=credential_id,
                    actor_user_id=_audit_actor_id(actor),
                    event_type="decrypt_failed",
                    target_type=target_type,
                    target_id=target_id,
                    details={"field_name": field_name, "error": exc.__class__.__name__},
                )
                conn.commit()
                raise CredentialSecretUnavailable(str(exc)) from exc
            now = _now()
            conn.execute(
                "UPDATE credentials SET last_used_at = ?, updated_at = ? WHERE id = ?",
                (now, now, credential_id),
            )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=_audit_actor_id(actor),
                event_type="used",
                target_type=target_type,
                target_id=target_id,
                details={"field_name": field_name},
            )
            conn.commit()
            return plaintext

    def has_secret_values(
        self,
        credential_id: str,
        field_names: Iterable[str],
        *,
        actor: Actor,
        actor_is_admin: bool = False,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
    ) -> frozenset[str]:
        """Which of ``field_names`` this record holds with a NON-EMPTY value.

        A POSSESSION PROBE, not a read. It answers "could this record serve this
        secret", which is a question the destination-join control has to ask
        about records it is about to REJECT, so it must not be recorded as use.

        This exists because ``get_secret_field`` is the accounting path: it bumps
        ``last_used_at`` and writes a ``used`` audit row per call. Answering a
        possession question through it turned one address lookup into five
        ``used`` rows on a two-record, three-anchor setup, four of them pure
        probes, and marked a record used that was never used. That is worse than
        the wasted work: the audit log is itself a security artifact, and once
        probes are indistinguishable from reads it can no longer answer "was this
        credential actually read?".

        The access checks are deliberately IDENTICAL to ``get_secret_field``'s
        (owner, disabled, allowed_targets). A caller who may not read the secret
        must not be able to learn whether it exists either, and more directly: a
        record this actor cannot read must not be able to win the destination
        right, so "denied" and "holds nothing" have to be the same answer at the
        call site.

        Differences from a read, all deliberate:
        - A field that is absent is simply omitted rather than raising, because
          "no such field" IS the answer to a possession question.
        - A field whose ciphertext will not decrypt counts as NOT held and is not
          audited. A probe is not the right place to report key trouble; the real
          read will fail loudly, and auditing here would fire on every lookup for
          as long as the key stayed wrong.
        """
        wanted = list(dict.fromkeys(field_names))
        if not wanted:
            return frozenset()
        with self._lock, self._connect() as conn:
            record = self._record_locked(conn, credential_id)
            if record is None:
                raise CredentialNotFound(credential_id)
            self._require_actor_can_read(
                record,
                actor=actor,
                actor_is_admin=actor_is_admin,
            )
            if record.status == "disabled":
                raise CredentialAccessDenied(f"Credential {credential_id} is disabled")
            if not self._target_allowed(record, target_type, target_id):
                raise CredentialAccessDenied(
                    f"Credential {credential_id} is not allowed for {target_type}:{target_id}"
                )
            placeholders = ",".join("?" for _ in wanted)
            rows = conn.execute(
                f"""
                SELECT field_name, ciphertext FROM credential_secret_fields
                WHERE credential_id = ? AND field_name IN ({placeholders})
                """,
                (credential_id, *wanted),
            ).fetchall()
        held = set()
        for row in rows:
            try:
                if nymeria_secrets.decrypt(row["ciphertext"]):
                    held.add(row["field_name"])
            except (
                nymeria_secrets.SecretsKeyMissing,
                nymeria_secrets.SecretsKeyInvalid,
                InvalidToken,
            ):
                continue
        return frozenset(held)

    def get_secret_fields_for_test(
        self,
        credential_id: str,
        *,
        actor: Actor,
        actor_is_admin: bool = False,
    ) -> dict[str, str]:
        """Return all secret fields for a credential owner/admin test probe.

        Credential tests validate the credential itself, not a runtime target,
        so this performs owner/admin checks without applying allowed_targets.
        Because the target check is deliberately skipped here, the owner check
        is the ONLY thing standing between a caller and every secret field on
        the record, which is why the actor is required.
        """
        with self._lock, self._connect() as conn:
            record = self._record_locked(conn, credential_id)
            if record is None:
                raise CredentialNotFound(credential_id)
            self._require_actor_can_read(
                record,
                actor=actor,
                actor_is_admin=actor_is_admin,
            )
            if record.status == "disabled":
                raise CredentialAccessDenied(f"Credential {credential_id} is disabled")
            rows = conn.execute(
                """
                SELECT field_name, ciphertext FROM credential_secret_fields
                WHERE credential_id = ?
                """,
                (credential_id,),
            ).fetchall()
            out: dict[str, str] = {}
            for row in rows:
                try:
                    out[str(row["field_name"])] = nymeria_secrets.decrypt(row["ciphertext"])
                except (
                    nymeria_secrets.SecretsKeyMissing,
                    nymeria_secrets.SecretsKeyInvalid,
                    InvalidToken,
                ) as exc:
                    self._audit_locked(
                        conn,
                        credential_id=credential_id,
                        actor_user_id=_audit_actor_id(actor),
                        event_type="decrypt_failed",
                        target_type="credential_test",
                        target_id=credential_id,
                        details={
                            "field_name": row["field_name"],
                            "error": exc.__class__.__name__,
                        },
                    )
                    conn.commit()
                    raise CredentialSecretUnavailable(str(exc)) from exc
            return out

    def resolve_references(
        self,
        value: str,
        *,
        actor: Actor,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        used_credentials: Optional[set[str]] = None,
        redact_values: Optional[set[str]] = None,
    ) -> str:
        def repl(match: re.Match[str]) -> str:
            credential_id = match.group(1)
            field_name = match.group(2)
            plaintext = self.get_secret_field(
                credential_id,
                field_name,
                actor=actor,
                target_type=target_type,
                target_id=target_id,
            )
            if used_credentials is not None:
                used_credentials.add(credential_id)
            if redact_values is not None:
                redact_values.add(plaintext)
            return plaintext

        return CREDENTIAL_REF_PATTERN.sub(repl, value)

    def upsert_legacy_cache(
        self,
        user_id: str,
        cache_filename: str,
        cache: dict[str, Any],
        *,
        actor_user_id: Optional[str] = None,
    ) -> CredentialRecord:
        accounts, scopes, expires_at = _summarize_cache(cache)
        provider = _provider_from_cache_filename(cache_filename)
        name = _cache_display_name(cache_filename)
        account_label = None
        if accounts:
            labels = [
                str(a.get("email") or a.get("name") or a.get("account_id"))
                for a in accounts
                if a.get("email") or a.get("name") or a.get("account_id")
            ]
            if labels:
                account_label = ", ".join(labels[:3])
                if len(labels) > 3:
                    account_label += f" +{len(labels) - 3}"
        metadata = {
            "cache_filename": cache_filename,
            "source": "auth_cache_utils",
            "accounts": accounts,
            "account_count": len(accounts),
        }
        credential_id = _stable_id("cred_lcache", _safe_segment(user_id), cache_filename)
        return self.upsert_credential(
            credential_id=credential_id,
            owner_type="user",
            owner_user_id=user_id,
            name=name,
            provider=provider,
            kind="legacy_token_cache",
            account_label=account_label,
            metadata=metadata,
            scopes=scopes,
            expires_at=expires_at,
            secret_fields={"cache_json": json.dumps(cache, default=str)},
            # Must match what load_legacy_cache reads with, below. It was
            # unset, so these rows resolved only because empty meant "any
            # target": the writer and its single reader never agreed on a
            # target string, and nothing noticed because the gate was vacuous.
            allowed_targets=[f"native_auth_cache:{cache_filename}"],
            actor_user_id=actor_user_id or user_id,
        )

    def load_legacy_cache(self, user_id: str, cache_filename: str) -> Optional[dict[str, Any]]:
        credential_id = _stable_id("cred_lcache", _safe_segment(user_id), cache_filename)
        record = self.get_credential(credential_id)
        if not record or record.status == "disabled":
            return None
        raw = self.get_secret_field(
            credential_id,
            "cache_json",
            actor=user_id,
            target_type="native_auth_cache",
            target_id=cache_filename,
        )
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}

    def delete_legacy_cache(self, user_id: str, cache_filename: str) -> bool:
        credential_id = _stable_id("cred_lcache", _safe_segment(user_id), cache_filename)
        return self.delete_credential(credential_id, actor_user_id=user_id)

    def mark_tested(
        self,
        credential_id: str,
        *,
        status: Optional[str],
        actor_user_id: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        """Record a test: its time, an audit row, and the status it earned.

        ``status=None`` records the test and leaves the status (and
        ``updated_at``) alone, for a probe that failed without saying
        anything about the credential
        (``credential_tests.status_after_test``).
        """
        now = _now()
        with self._lock, self._connect() as conn:
            if status is None:
                conn.execute(
                    "UPDATE credentials SET last_tested_at = ? WHERE id = ?",
                    (now, credential_id),
                )
            else:
                conn.execute(
                    "UPDATE credentials SET status = ?, last_tested_at = ?, updated_at = ? WHERE id = ?",
                    (status, now, now, credential_id),
                )
            self._audit_locked(
                conn,
                credential_id=credential_id,
                actor_user_id=actor_user_id,
                event_type="tested",
                details=details or {"status": status},
            )
            conn.commit()

    def _audit_locked(
        self,
        conn: sqlite3.Connection,
        *,
        credential_id: Optional[str],
        actor_user_id: Optional[str],
        event_type: str,
        target_type: Optional[str] = None,
        target_id: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO credential_audit_events
            (credential_id, actor_user_id, event_type, target_type, target_id, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                credential_id,
                actor_user_id,
                event_type,
                target_type,
                target_id,
                _json_dumps(details or {}),
                _now(),
            ),
        )


_vault_repo: Optional[CredentialVaultRepo] = None
_vault_repo_lock = threading.Lock()


def get_credential_vault_repo(db_path: Optional[Path] = None) -> CredentialVaultRepo:
    global _vault_repo
    if db_path is None:
        from ..config import get_settings

        db_path = get_settings().data_dir / "accounts.db"
    db_path = Path(db_path)
    # Fast path: already initialized for this db. Guard the lazy construction
    # with a lock so concurrent first-access from request handlers cannot race
    # two CredentialVaultRepo builds onto the global.
    repo = _vault_repo
    if repo is not None and repo.db_path == db_path:
        return repo
    with _vault_repo_lock:
        if _vault_repo is None or _vault_repo.db_path != db_path:
            _vault_repo = CredentialVaultRepo(db_path)
        return _vault_repo


def migrate_auth_token_files(data_dir: Path, repo: CredentialVaultRepo) -> list[str]:
    """Import first-level per-user auth token JSON files into the vault.

    Only files like ``data/auth_tokens/<user_id>/microsoft.json`` are moved.
    Export files under ``mcp/`` are intentionally left alone because external
    MCP servers still need those provider-specific files at runtime.
    """
    logs: list[str] = []
    auth_root = Path(data_dir) / "auth_tokens"
    if not auth_root.exists():
        return logs
    for user_dir in sorted(p for p in auth_root.iterdir() if p.is_dir()):
        user_id = user_dir.name
        for path in sorted(user_dir.glob("*.json")):
            try:
                text = path.read_text(encoding="utf-8")
                if not text.strip() or text.strip() == "{}":
                    continue
                data = json.loads(text)
                if not isinstance(data, dict):
                    continue
                repo.upsert_legacy_cache(user_id, path.name, data, actor_user_id=user_id)
                path.unlink()
                logs.append(f"Migrated auth cache {path.name} for user {user_id} into credential vault.")
            except Exception as exc:
                logs.append(f"Skipped auth cache migration for {path}: {exc}")
                logger.warning("Auth cache migration failed for %s: %s", path, exc)
    return logs


def migrate_mcp_encrypted_env_vars(mcp_servers_dir: Path, repo: CredentialVaultRepo) -> list[str]:
    """Move legacy MCP encrypted env vars into reusable system credentials."""
    logs: list[str] = []
    servers_dir = Path(mcp_servers_dir)
    if not servers_dir.exists():
        return logs
    for path in sorted(servers_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            logs.append(f"Skipped MCP credential migration for {path.name}: {exc}")
            continue
        encrypted = data.get("encrypted_env_vars") or {}
        if not isinstance(encrypted, dict) or not encrypted:
            continue
        server_id = str(data.get("id") or path.stem)
        server_name = str(data.get("name") or server_id)
        env_vars = dict(data.get("env_vars") or {})
        migrated_any = False
        for env_name, ciphertext in list(encrypted.items()):
            try:
                plaintext = nymeria_secrets.decrypt(str(ciphertext))
            except Exception as exc:
                logs.append(f"Could not decrypt MCP secret {server_id}.{env_name}: {exc.__class__.__name__}")
                continue
            credential_id = _stable_id("cred_mcp", server_id, str(env_name))
            repo.upsert_credential(
                credential_id=credential_id,
                owner_type="system",
                owner_user_id=None,
                name=f"{server_name} {env_name}",
                provider="mcp",
                kind="env_var",
                account_label=str(env_name),
                metadata={"server_id": server_id, "env_name": str(env_name), "source": "mcp_encrypted_env_vars"},
                allowed_targets=[f"mcp_server:{server_id}"],
                secret_fields={"value": plaintext},
            )
            env_vars[str(env_name)] = f"${{credential:{credential_id}.value}}"
            encrypted.pop(env_name, None)
            migrated_any = True
        if migrated_any:
            data["env_vars"] = env_vars
            data["encrypted_env_vars"] = encrypted
            path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
            logs.append(f"Migrated encrypted MCP env vars for {server_id} into credential vault.")
    return logs


__all__ = [
    "CREDENTIAL_REF_PATTERN",
    "CredentialAccessDenied",
    "CredentialNotFound",
    "CredentialRecord",
    "CredentialSecretUnavailable",
    "CredentialVaultRepo",
    "get_credential_vault_repo",
    "migrate_auth_token_files",
    "migrate_mcp_encrypted_env_vars",
]
