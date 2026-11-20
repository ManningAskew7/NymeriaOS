"""Security log collection API schemas (the security bot polls; see core/security_graph.py)."""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

#: Kept equal to ``core.security_graph.SOURCE_NAMES`` (a test pins it).
SecuritySource = Literal[
    "entra_signins",
    "entra_audits",
    "defender_alerts",
    "risk_detections",
    "signins_noninteractive",
    "signins_service_principal",
    "defender_incidents",
    "m365_audit",
]

SecurityCollectStatus = Literal[
    "ok",
    "partial",
    "throttled",
    "unauthorized",
    "forbidden",
    "not_configured",
    "error",
    "unknown_source",
]


class SecurityCollectRequest(BaseModel):
    """One collection pass. Omitted ``sources`` means the three default
    collectors; the rest are opt-in (``risk_detections`` needs Entra ID P2,
    the others extra application permissions)."""

    sources: Optional[List[SecuritySource]] = Field(default=None, max_length=16)
    cursors: Dict[SecuritySource, Optional[str]] = Field(
        default_factory=dict,
        description="Per-source opaque cursor from the previous response; null or absent starts fresh",
    )
    max_events: int = Field(default=500, ge=1, le=5000, description="Per source")
    initial_lookback_minutes: int = Field(
        default=60, ge=1, le=43200, description="Window used when a source has no cursor"
    )


class SecuritySourceResult(BaseModel):
    status: SecurityCollectStatus
    detail: str = ""
    events: List[Dict[str, Any]] = Field(
        default_factory=list, description="SecurityEvent.to_dict() rows, oldest first"
    )
    cursor: Optional[str] = Field(default=None, description="Send back as this source's cursor next time")
    retry_after_seconds: Optional[int] = None


class SecurityCollectResponse(BaseModel):
    results: Dict[str, SecuritySourceResult]


SecurityDevicesStatus = Literal[
    "ok", "partial", "throttled", "unauthorized", "forbidden", "not_configured", "error"
]


class SecurityDevicesResponse(BaseModel):
    status: SecurityDevicesStatus
    detail: str = ""
    fetched_at: str
    devices: List[Dict[str, Any]] = Field(default_factory=list)
