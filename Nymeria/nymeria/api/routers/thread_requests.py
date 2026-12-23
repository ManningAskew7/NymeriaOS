"""Thread Requests routes: callable threads for callers OUTSIDE this instance.

Thread-to-thread requests are made in process by the callable-thread tools
(``agents/tool_factory.py``). These routes are the same contract for a
caller that is not a thread here: another Nymeria instance or any agent
harness, usually through the MCP server's ``prompt_callable_thread`` and
``wait_for_reply`` tools. The ledger and every text live in
``core/thread_requests.py`` (the ``CALLER_EXTERNAL`` kind); this module only
authenticates, resolves the target among the caller's own callable threads,
waits, and lists the caller's own requests.

The wait is an async poll of the ledger record, not a registered waiter: a
waiter parks an executor thread for the whole wait (up to the 600 s cap), and
a handful of polling clients would exhaust the pool that agent turns share.

Every route takes the rate-limited auth dependency the other turn-starting
routes use (``triggers/api.py``): a request starts an agent turn, and a wait
that finds the request still open reads the target's checkpoint (the listing
is cheap and simply shares the router's one dependency). The ledger's
own cap on open requests per account (``EXTERNAL_OPEN_REQUESTS_MAX``) is the
bound that also holds for an admin token, which the rate limit exempts.
"""

import asyncio
from collections.abc import Callable
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException
from starlette.concurrency import run_in_threadpool

from ...core import thread_requests as tr
from ...core.accounts import AuthenticatedUser
from ...core.thread_agent_executor import ERROR_MARKER_PREFIX, request_external
from ..schemas.thread_requests import (
    ThreadRequestCreate,
    ThreadRequestList,
    ThreadRequestResponse,
    ThreadRequestStatus,
    ThreadRequestSummary,
    ThreadRequestWait,
)

# How often a waiting call re-reads the record. The reply reaches the caller
# at most this long after the callee sends it.
_POLL_SECONDS = 0.25


def _resolve_target(agent: Any, user_id: str, target: str):
    """The caller's own callable thread named by ``target`` (a thread id or a
    callable name), or a 404. Another user's thread, a thread that is not
    callable and a name nobody has all read the same."""
    owned = set(agent.accounts_repo.list_threads_for_user(user_id))
    callables = agent.thread_config_manager.list_callable_threads(owned_thread_ids=owned)
    wanted = target.strip()
    for tc in callables:
        if tc.thread_id == wanted:
            return tc
    for tc in callables:
        if tc.callable_name == wanted:
            return tc
    folded = [tc for tc in callables if (tc.callable_name or "").lower() == wanted.lower()]
    if len(folded) == 1:
        return folded[0]
    raise HTTPException(
        status_code=404,
        detail=(
            f"No callable thread {wanted!r} on this account. Give a thread id "
            "or a callable name from GET /agents/threads (over MCP: "
            "list_callable_threads)."
        ),
    )


def _response(req: tr.ThreadRequest, state: str, text: str) -> ThreadRequestResponse:
    """``state`` is the snapshot ``text`` was built from, never a fresh read
    of ``req.state``: a reply landing in between would otherwise answer
    "replied" over a ``[Waiting]`` text."""
    return ThreadRequestResponse(
        # A ledger state this schema does not know fails validation loudly
        # instead of passing through.
        status=cast(ThreadRequestStatus, state),
        text=text,
        request_id=req.id,
        target_thread_id=req.target_thread_id,
        callable_name=req.callable_name,
    )


async def _outcome_or_status(
    req: tr.ThreadRequest, agent: Any, *, seconds: float, steps: int
) -> tuple[str, str]:
    """Wait up to ``seconds`` for ``req`` to close. Returns ``(state, text)``:
    the closed state and its text when it does, else ``open`` and a
    ``[Waiting]`` status.

    Everything that touches disk runs in the threadpool: the first collect
    writes the record, and the status reads the target's checkpoint."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, seconds)
    while True:
        # A bare attribute read is the cheap poll; the snapshot that is
        # reported is taken under the ledger lock, off the loop.
        if req.state != tr.STATE_OPEN:
            state, closed = await run_in_threadpool(tr.external_result, req)
            if closed is not None:
                return state, closed
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(_POLL_SECONDS, remaining))
    status = await run_in_threadpool(
        tr.status_text, req, agent, steps=steps, waited=seconds if seconds > 0 else None
    )
    # The reply may have landed while the status was being read: a closed
    # request must never answer "no final reply yet".
    state, closed = await run_in_threadpool(tr.external_result, req)
    if closed is not None:
        return state, closed
    return tr.STATE_OPEN, status


def create_thread_requests_router(
    verify_api_key: Callable[..., Any],
    get_agent_fn: Callable[[], Any],
) -> APIRouter:
    """Create the Thread Requests router with app dependencies injected.

    ``verify_api_key`` is the app's rate-limited auth dependency (module
    docstring)."""
    router = APIRouter(tags=["Thread Requests"])

    @router.post("/thread-requests", response_model=ThreadRequestResponse)
    async def open_thread_request(
        request: ThreadRequestCreate,
        user: AuthenticatedUser = Depends(verify_api_key),
    ) -> ThreadRequestResponse:
        """Send a task to one of the caller's callable threads as a request."""
        agent = get_agent_fn()
        target = await run_in_threadpool(_resolve_target, agent, user.id, request.target)
        # A callable thread always has a name in practice; the id stands in
        # so a nameless one never reads as "None" to the callee.
        name = target.callable_name or target.thread_id
        receipt, req = await run_in_threadpool(
            request_external,
            target.thread_id,
            request.task,
            user.id,
            name,
            caller_name=tr.clean_external_caller_name(request.from_name),
            if_busy=request.if_busy,
            client=request.client,
            agent=agent,
        )
        if req is None:
            # Nothing was recorded: the target was busy, the account is at
            # its open-request limit, or the dispatch failed. An executor
            # error carries a machine marker line.
            if receipt.startswith(ERROR_MARKER_PREFIX):
                receipt = receipt.partition("\n")[2] or "[Error]: the request was not dispatched."
            return ThreadRequestResponse(
                status="busy" if receipt.startswith("[Busy]") else "error",
                text=receipt,
                target_thread_id=target.thread_id,
                callable_name=name,
            )
        seconds = tr.clamp_wait(request.wait_seconds)
        if seconds <= 0:
            return _response(req, tr.STATE_OPEN, receipt)
        state, outcome = await _outcome_or_status(req, agent, seconds=seconds, steps=5)
        # Still open: the receipt's instructions apply, so both parts go back.
        # Closed: only the outcome (the receipt would invite a redundant wait).
        text = outcome if state != tr.STATE_OPEN else f"{receipt}\n\n{outcome}"
        return _response(req, state, text)

    @router.get("/thread-requests", response_model=ThreadRequestList)
    async def list_thread_requests(
        user: AuthenticatedUser = Depends(verify_api_key),
    ) -> ThreadRequestList:
        """The caller's own requests from outside that are still on record.

        A ``request_id`` reaches a caller only in the response that opened
        the request, so a caller whose client dropped that response (or whose
        context lost the id) recovers it here instead of sending the task a
        second time."""
        # The first read after a restart loads the ledger from disk.
        rows, total, open_count = await run_in_threadpool(
            tr.external_request_rows, user.id
        )
        return ThreadRequestList(
            requests=[ThreadRequestSummary(**row) for row in rows],
            total=total,
            open=open_count,
            open_limit=tr.EXTERNAL_OPEN_REQUESTS_MAX,
        )

    @router.post(
        "/thread-requests/{request_id}/wait", response_model=ThreadRequestResponse
    )
    async def wait_thread_request(
        request_id: str,
        request: ThreadRequestWait,
        user: AuthenticatedUser = Depends(verify_api_key),
    ) -> ThreadRequestResponse:
        """Wait for, or check on, the reply to a request the caller made."""
        # The first lookup after a restart loads the ledger from disk.
        req = await run_in_threadpool(tr.get_external_request, request_id, user.id)
        if req is None:
            raise HTTPException(
                status_code=404, detail=tr.unknown_external_request_text(request_id)
            )
        state, text = await _outcome_or_status(
            req,
            get_agent_fn(),
            seconds=tr.clamp_wait(request.timeout_seconds),
            steps=request.steps,
        )
        return _response(req, state, text)

    return router
