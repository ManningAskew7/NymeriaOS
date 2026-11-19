"""Security log collection API schemas (the security bot polls; see core/security_graph.py)."""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

SecuritySource = Literal["entra_signins", "entra_audits", "defender_alerts", "risk_detections"]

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
    collectors (``risk_detections`` is opt-in: it needs Entra ID P2)."""

    sources: Optional[List[SecuritySource]] = Field(default=None, max_length=8)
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
