"""Sign the thin CLI in to this machine's own backend without a pasted token.

A native install keeps its accounts in ``<data_dir>/accounts.db``, and the OS
user who can run the CLI against that data dir can already mint tokens there
(``nymeria users issue-token`` writes the same table). So when the CLI's
settings put the API on this machine and no token is configured, it issues
itself one, the same durable kind ``/login`` saves, instead of making the
user find and paste one.

That reasoning covers who may MINT. Who RECEIVES the token is checked too:
the caller keeps a token only after the backend accepted it AND this store
shows it was checked here (``verify_token`` stamps ``last_used_at``), so a
process that merely answers on the port (a squatter, a proxy, another
install) never ends up holding a live token; the caller revokes it instead.

Deliberately NOT the bootstrap token: its first use deletes
``BOOTSTRAP_TOKEN.txt``, which would take the web UI's sign-in handoff away.
A Docker install keeps its accounts in a named volume, so the host has no
store here and the CLI falls back to ``/login``.
"""

from __future__ import annotations

import hashlib
import os
import socket
from dataclasses import dataclass
from pathlib import Path

ACCOUNTS_DB_FILENAME = "accounts.db"
LOCAL_TOKEN_LABEL_PREFIX = "nymeria-cli local"


def _hash(raw: str) -> str:
    # The accounts store's token hash (``accounts._hash_token``); a full hash
    # is also a valid ``revoke_token`` prefix.
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def local_token_label(cli_config_path: Path | None = None) -> str:
    """The label of the token one CLI profile file signs in with.

    Scoped to the host AND the cli.json path, so replacing an earlier token
    never touches one that a second profile file (``NYMERIA_CLI_CONFIG``,
    another OS account's home) still holds.
    """

    if cli_config_path is None:
        from ..credentials import default_cli_config_path

        cli_config_path = default_cli_config_path()
    try:
        scope = str(Path(cli_config_path).expanduser().resolve())
    except OSError:
        scope = str(cli_config_path)
    return f"{LOCAL_TOKEN_LABEL_PREFIX} {socket.gethostname()} {_hash(scope)[:6]}"


@dataclass(frozen=True, slots=True)
class LocalAccountStore:
    """This install's account store, opened only to mint, check, or revoke
    CLI tokens. Every call is synchronous SQLite work; async callers run it in
    a thread."""

    db_path: Path

    def _repo(self):  # noqa: ANN202 - AccountsRepo stays a lazy import.
        # Lazy: the thin CLI's launch path must stay light, and only a
        # tokenless loopback launch ever reaches here.
        from ....config import get_settings
        from ....core.accounts import AccountsRepo

        return AccountsRepo.from_settings(get_settings(), self.db_path)

    def issue_token(self, user_id: str) -> str:
        """Mint a token for ``user_id`` (raises on any failure)."""

        return self._repo().issue_token(user_id, label=local_token_label())

    def checked_here(self, raw: str) -> bool:
        """Whether a backend verified ``raw`` against THIS store (read-only)."""

        from ....core.accounts import peek_bootstrap_token

        peek = peek_bootstrap_token(self.db_path, raw)
        return peek is not None and peek.used and not peek.revoked

    def keep_only(self, raw: str, user_id: str) -> None:
        """Revoke this profile file's earlier local tokens, keeping ``raw``.

        Runs after ``raw`` is accepted, so repeat sign-ins (a deleted cli.json,
        a re-init) never pile up against the per-user token cap.
        """

        repo = self._repo()
        label = local_token_label()
        keep = _hash(raw)
        for record in repo.list_tokens_for_user(user_id):
            if record.label == label and record.revoked_at is None and record.token_hash != keep:
                repo.revoke_token(user_id, record.token_hash)

    def revoke_token(self, raw: str, user_id: str) -> None:
        """Revoke a token this module minted (it is not being kept)."""

        self._repo().revoke_token(user_id, _hash(raw))


@dataclass(frozen=True, slots=True)
class LocalInstall:
    """Where this machine's account store would be.

    ``accounts`` looks again on every read: a store the backend creates on its
    first boot is found by the sign-in retried once it comes up. It is None
    when this process sees no store there (a Docker install, a data dir owned
    by another OS user, nothing installed): signing in then needs ``/login``.
    """

    db_path: Path

    @property
    def accounts(self) -> LocalAccountStore | None:
        return LocalAccountStore(self.db_path) if self.db_path.is_file() else None


def find_local_install() -> LocalInstall | None:
    """This install's store location, or None when local sign-in is off.

    ``NYMERIA_CLI_LOCAL_LOGIN=0`` opts out (the test suite sets it). The store
    is never created here, only looked for.
    """

    if os.environ.get("NYMERIA_CLI_LOCAL_LOGIN", "").strip().lower() in {"0", "false", "no", "off"}:
        return None
    try:
        from ....config import get_settings

        data_dir = Path(get_settings().data_dir)
    except Exception:  # noqa: BLE001 - an unreadable config just means no local store.
        return None
    return LocalInstall(db_path=data_dir / ACCOUNTS_DB_FILENAME)


__all__ = [
    "LOCAL_TOKEN_LABEL_PREFIX",
    "LocalAccountStore",
    "LocalInstall",
    "find_local_install",
    "local_token_label",
]
