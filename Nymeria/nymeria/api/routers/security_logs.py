"""Security log collection routes: the security bot's Microsoft half polls here.

The bot is a thin client with no Microsoft credential (repo rule: thin clients
hold no vendor secrets). These routes read Graph app-only with the effective
user's ``microsoft_security`` vault record (consumer
``native_tool:security_collect``) and return normalised events, so the
credential never leaves the API process.

Admin callers only: the bot sends the admin service token plus
``X-Nymeria-Act-As: <owner>``, and the effective user (the act-as target) is
whose vault record is read. A non-admin token is refused with or without
act-as, because the collector reads tenant-wide security logs.
"""

from collections.abc import Callable
from typing import Any, cast

from fastapi import APIRouter, Depends

from ...core.accounts import AuthenticatedUser
from ..schemas.security_logs import (
    SecurityCollectRequest,
    SecurityCollectResponse,
    SecurityCollectStatus,
    SecurityDevicesResponse,
    SecurityDevicesStatus,
    SecuritySourceResult,
)

#: Wall-clock budget for one collect pass across every source. The Graph
#: client starts a request only while budget is left (first page of each
#: source included), caps each request's timeout at the budget left, and
#: shares what is left fairly between the sources still to read
#: (``GraphClient.start_slice``). The real bound is therefore about this
#: budget; the one exception is the request in flight at the deadline, whose
#: timeout httpx applies per phase (connect, write, read), so in the
#: pathological case it can overrun by up to two more of its timeouts (at
#: most ``2 * REQUEST_TIMEOUT_SECONDS``): 75 + 60 = 135 s worst case. The
#: bot's client read timeout (``NymeriaAPIClient.security_collect``, 180 s)
#: sits above that, so a slow Graph returns partial results rather than a
#: client timeout.
COLLECT_BUDGET_SECONDS = 75


def _graph_client(user_id: str) -> tuple[Any, str]:
    """(GraphClient or None, why not)."""
    from ...core.security_graph import GraphClient
    from ...tools.security_logs import (
        COLLECTOR_CONSUMER,
        CredentialNotConfigured,
        resolve_security_credential,
    )

    try:
        credential = resolve_security_credential(user_id, COLLECTOR_CONSUMER)
    except CredentialNotConfigured as exc:
        return None, str(exc)
    return GraphClient(credential, deadline_seconds=COLLECT_BUDGET_SECONDS), ""


def create_security_logs_router(require_admin_caller: Callable[..., Any]) -> APIRouter:
    """Create the security log collection router with the admin-caller gate injected."""
    router = APIRouter(tags=["Security"])

    # Plain defs: Graph calls block (token mint, paging), so FastAPI runs
    # these on the threadpool rather than the event loop.
    @router.post("/security/collect", response_model=SecurityCollectResponse)
    def collect_security_events(
        body: SecurityCollectRequest,
        user: AuthenticatedUser = Depends(require_admin_caller),
    ):
        """Collect new Entra / Defender events for the effective user's tenant credential."""
        from ...core import security_graph

        sources = list(dict.fromkeys(body.sources or security_graph.DEFAULT_SOURCES))
        client, why = _graph_client(user.id)
        results: dict[str, SecuritySourceResult] = {}
        for index, source in enumerate(sources):
            cursor = body.cursors.get(source)  # type: ignore[call-overload]
            if client is None:
                outcome = security_graph.CollectResult(
                    source, security_graph.STATUS_NOT_CONFIGURED, why, cursor=cursor
                )
            else:
                # A fair share of what is left, so a backlogged early source
                # cannot starve the later ones of their first page.
                client.start_slice(len(sources) - index)
                outcome = security_graph.collect(
                    client,
                    source,
                    cursor=cursor,
                    max_events=body.max_events,
                    initial_lookback_minutes=body.initial_lookback_minutes,
                )
            data = outcome.to_dict()
            results[source] = SecuritySourceResult(
                status=cast(SecurityCollectStatus, data["status"]),
                detail=data["detail"],
                events=data["events"],
                cursor=data["cursor"],
                retry_after_seconds=data["retry_after_seconds"],
            )
        return SecurityCollectResponse(results=results)

    @router.get("/security/devices", response_model=SecurityDevicesResponse)
    def security_devices(user: AuthenticatedUser = Depends(require_admin_caller)):
        """The Intune managed-device inventory for the effective user's tenant credential."""
        from ...core import security_graph
        from ...core.security_events import utcnow

        fetched_at = utcnow().isoformat()
        client, why = _graph_client(user.id)
        if client is None:
            return SecurityDevicesResponse(status="not_configured", detail=why, fetched_at=fetched_at)
        try:
            devices, truncated = security_graph.fetch_devices(client)
        except security_graph.GraphError as exc:
            return SecurityDevicesResponse(
                status=cast(SecurityDevicesStatus, exc.status if exc.status != "unknown_source" else "error"),
                detail=exc.detail,
                fetched_at=fetched_at,
            )
        except Exception as exc:  # never a 500 for a vendor failure
            return SecurityDevicesResponse(
                status="error", detail=f"{type(exc).__name__}", fetched_at=fetched_at
            )
        return SecurityDevicesResponse(
            status="partial" if truncated else "ok",
            detail="inventory larger than the page cap; some devices are missing" if truncated else "",
            fetched_at=fetched_at,
            devices=devices,
        )

    return router
