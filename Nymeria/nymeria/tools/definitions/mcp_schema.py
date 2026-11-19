"""Pydantic schemas for MCP server and runtime definitions."""

from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from ...core.time_utils import utc_now

MCPTransport = Literal["stdio", "http"]
MCPInstallStatus = Literal[
    "previewed",
    "approved",
    "preparing",
    "discovering",
    "ready",
    "failed",
    "needs_config",
    # Remote server that requires a per-user OAuth sign-in: its authorization
    # endpoints are pinned and a client is registered, but no user has signed
    # in yet, so no tool list exists (core/mcp_oauth.py).
    "needs_auth",
    "disabled",
    # Backwards-compatible value used by older managed-installer drafts.
    "draft",
]


class MCPDiscoveredTool(BaseModel):
    """A tool discovered from an MCP server via tools/list."""

    name: str
    description: str = ""
    input_schema: Dict[str, Any] = {}


MCPCredentialScope = Literal["per_user", "shared"]


class MCPOAuthConfig(BaseModel):
    """Pinned OAuth settings of a remote MCP server (``core/mcp_oauth.py``).

    Discovered once, when an admin's install or retry follows the server's 401
    (RFC 9728 protected-resource metadata, then RFC 8414 / OIDC metadata), and
    written only through ``save_server``. Every endpoint here is part of the
    execution approval hash (``core/mcp_execution_gate.py``): a token endpoint
    decides where a grant proof is sent, so it must come from an approved
    record and never from data a caller can write (root ``SECURITY.md`` 2.5).
    Tokens themselves are per user, in the credential vault, under provider id
    ``mcp:<server id>``.
    """

    resource: str
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str = ""
    scopes: List[str] = []
    # "dcr": registered by RFC 7591 dynamic client registration at install.
    # "preregistered": an admin supplied the client id (and maybe a secret).
    registration: Literal["dcr", "preregistered"] = "dcr"
    client_id: str
    # Vault reference (``${credential:<id>.value}``) to a confidential client's
    # secret. Empty for public clients (PKCE, ``token_endpoint_auth_method``
    # ``none``), which is what dynamic registration requests.
    client_secret_ref: str = ""
    redirect_uris: List[str] = []


class MCPServerDefinition(BaseModel):
    """Definition of an MCP server and its discovered tools.

    Two transports supported:
    - stdio: local subprocess (server_command + server_args are required)
    - http:  remote or Docker-MCP-Gateway HTTP endpoint (url is required)
    """

    id: str
    name: str
    description: str = ""
    transport: MCPTransport = "stdio"
    # stdio-transport fields
    server_command: str = ""
    server_args: List[str] = []
    # http-transport fields
    url: str = ""
    headers: Dict[str, str] = {}
    # shared
    env_vars: Dict[str, str] = {}
    encrypted_env_vars: Dict[str, str] = {}
    working_directory: Optional[str] = None
    idle_timeout_seconds: int = 300
    startup_timeout_seconds: int = 30
    # Per-call ceiling for a single tools/call, clamped to the global
    # tool_timeout at dispatch. Bounds a hung/slow MCP call independently of the
    # idle window.
    call_timeout_seconds: int = 60
    enabled: bool = True
    discovered_tools: List[MCPDiscoveredTool] = []
    install_status: MCPInstallStatus = "ready"
    source_type: str = ""
    runtime_type: str = ""
    original_source: str = ""
    parsed_summary: str = ""
    install_plan: Dict[str, Any] = {}
    install_logs: List[str] = []
    last_error: Optional[str] = None
    missing_config: List[Dict[str, Any]] = []
    credential_requirements: List[Dict[str, Any]] = []
    risk_signals: List[Dict[str, Any]] = []
    registered_tool_names: List[str] = []
    risk_level: str = "low"
    confirmation_required: bool = False
    # Per-user OAuth (remote servers only). None for header/env-credential and
    # unauthenticated servers.
    auth: Optional[MCPOAuthConfig] = None
    # Who may call a server whose headers or env reference vault credentials:
    # "per_user" (default) lets only the owner of every referenced credential
    # call it; "shared" (an admin's explicit choice) lets every user call it
    # with those credentials. OAuth servers are always per user.
    credential_scope: MCPCredentialScope = "per_user"
    # Execution-trust gate (core/mcp_execution_gate.py): content hash over the
    # launch surface, stamped on every save_server persist. A raw on-disk edit
    # that never calls save_server leaves this stale and the server inert.
    approved_revision: str = ""
    approved_by: str = ""
    approved_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> "MCPServerDefinition":
        if self.transport == "stdio" and not self.server_command and self.install_status == "ready":
            raise ValueError("server_command is required when transport is 'stdio'")
        if self.transport == "http" and not self.url:
            raise ValueError("url is required when transport is 'http'")
        return self

    @model_validator(mode="after")
    def _clamp_timeouts(self) -> "MCPServerDefinition":
        """Normalize timeout fields into the bounds MCPToolConfig enforces.

        The definition is the persisted, raw-editable surface (resource
        filesystem hot-load); MCPToolConfig applies Field bounds. Without this,
        an out-of-range raw edit parses here but raises at MCPToolConfig
        construction in ``mcp_servers``, which swallows the error per tool and
        makes every tool on the server silently vanish. Clamping degrades
        gracefully (server keeps working with a sane value) instead. Bounds must
        mirror the MCPToolConfig Field constraints exactly.
        """

        def _clamp(value: int, lo: int, hi: int) -> int:
            return max(lo, min(hi, value))

        self.idle_timeout_seconds = _clamp(self.idle_timeout_seconds, 30, 3600)
        self.startup_timeout_seconds = _clamp(self.startup_timeout_seconds, 5, 120)
        self.call_timeout_seconds = _clamp(self.call_timeout_seconds, 5, 900)
        return self


class MCPToolConfig(BaseModel):
    """Configuration for MCP (Model Context Protocol) server tools.

    MCP servers communicate via JSON-RPC. Two transports supported:
    - stdio: local subprocess (server_command + server_args)
    - http:  remote or Docker-MCP-Gateway HTTP endpoint (url + headers)

    Best practices (MCP SDK 2025-2026):
    - Never write to stdout in STDIO servers (use stderr for logging)
    - Use SDK version 1.2.0+ for stability
    - Set idle timeout for resource management

    Example (stdio):
        server_command: "npx"
        server_args: ["-y", "@anthropic/mcp-server-filesystem", "/allowed/path"]
        tool_name: "read_file"

    Example (http):
        transport: "http"
        url: "http://localhost:8811/mcp"
        tool_name: "read_file"
    """

    transport: MCPTransport = Field(
        default="stdio",
        description="Transport type: 'stdio' for local subprocess, 'http' for remote",
    )
    server_command: str = Field(
        default="",
        description="Command to start the MCP server (stdio transport only)",
    )
    server_args: List[str] = Field(
        default_factory=list,
        description="Command line arguments for the server (stdio transport only)",
    )
    url: str = Field(
        default="",
        description="HTTP/SSE endpoint URL (http transport only)",
    )
    headers: Dict[str, str] = Field(
        default_factory=dict,
        description="HTTP headers (http transport only; supports ${env:VAR} for secrets)",
    )
    tool_name: str = Field(
        ...,
        description="Name of the tool exposed by the MCP server",
    )
    oauth: bool = Field(
        default=False,
        description=(
            "Per-user OAuth server: each call carries the calling user's own "
            "access token (core/mcp_oauth.py); headers hold no credential."
        ),
    )
    server_id: str = Field(
        default="",
        description="Nymeria MCP server id, used for credential-vault target checks",
    )
    env_vars: Dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables for the server process (supports ${env:VAR})",
    )
    encrypted_env_vars: Dict[str, str] = Field(
        default_factory=dict,
        description="Encrypted environment variable values for the server process",
    )
    working_directory: Optional[str] = Field(
        default=None,
        description="Working directory for the server process",
    )

    idle_timeout_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="Seconds of idle time before shutting down server",
    )
    startup_timeout_seconds: int = Field(
        default=30,
        ge=5,
        le=120,
        description="Seconds to wait for server initialization",
    )
    call_timeout_seconds: int = Field(
        default=60,
        ge=5,
        le=900,
        description="Seconds a single tools/call may run before being aborted (clamped to tool_timeout at dispatch)",
    )

    @model_validator(mode="after")
    def _validate_transport_fields(self) -> "MCPToolConfig":
        if self.transport == "stdio" and not self.server_command:
            raise ValueError("server_command is required when transport is 'stdio'")
        if self.transport == "http" and not self.url:
            raise ValueError("url is required when transport is 'http'")
        return self


__all__ = [
    "MCPCredentialScope",
    "MCPDiscoveredTool",
    "MCPOAuthConfig",
    "MCPInstallStatus",
    "MCPServerDefinition",
    "MCPToolConfig",
    "MCPTransport",
]
