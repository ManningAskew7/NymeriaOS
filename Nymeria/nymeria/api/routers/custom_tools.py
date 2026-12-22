"""Custom tool CRUD, import/export, and test routes."""

from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from ...core.accounts import AuthenticatedUser
from ...core.custom_tools import (
    CustomToolTestError,
    get_custom_tool_loader,
    run_custom_tool_test,
)
from ...core.custom_tool_retirements import (
    clear_retirement,
    get_custom_tool_retirements_repo,
    record_retirement,
)
from ...tools.definitions.custom_tool_schema import CustomToolDefinition
from ..schemas.custom_tools import (
    CustomToolCreateRequest,
    CustomToolListResponse,
    CustomToolResponse,
    CustomToolTestRequest,
    CustomToolUpdateRequest,
    apply_custom_tool_update,
    build_custom_tool_definition,
    custom_tool_definition_to_response,
)


def create_custom_tools_router(
    require_admin_user: Callable[..., Any],
    get_agent_fn: Callable[[], Any],
) -> APIRouter:
    """Create the custom tools router with app dependencies injected."""
    router = APIRouter(tags=["Custom Tools"])

    @router.get("/tools/custom", response_model=CustomToolListResponse)
    async def list_custom_tools(
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """List all custom tools."""
        loader = get_custom_tool_loader()
        definitions = loader.get_all_definitions()

        return CustomToolListResponse(
            tools=[custom_tool_definition_to_response(d) for d in definitions],
            total=len(definitions),
        )

    @router.post("/tools/custom", response_model=CustomToolResponse)
    async def create_custom_tool(
        request: CustomToolCreateRequest,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Create a new custom tool."""
        loader = get_custom_tool_loader()

        existing = loader.get_definition(request.id)
        if existing:
            raise HTTPException(
                status_code=400,
                detail=f"Tool with ID '{request.id}' already exists",
            )

        try:
            definition = build_custom_tool_definition(request, actor_user_id=user.id)
            loader.save_definition(definition)
            if definition.implementation_type == "workflow" and definition.workflow_config:
                from ...core.workflows.authoring import retain_source_revision

                retain_source_revision(
                    definition.id,
                    definition.workflow_config.revision_hash,
                    definition.workflow_config.source_code,
                )
            # Admin create is the human override for a retired id (#391).
            clear_retirement(definition.id)
            get_agent_fn().reload_custom_tools()

            return custom_tool_definition_to_response(definition)

        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @router.get("/tools/custom/export")
    async def export_custom_tools(
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Export all custom tools as JSON."""
        loader = get_custom_tool_loader()
        definitions = loader.get_all_definitions()

        return {
            "tools": [d.model_dump() for d in definitions],
            "total": len(definitions),
            "exported_at": datetime.now(timezone.utc).isoformat(),
        }

    @router.post("/tools/custom/import")
    async def import_custom_tools(
        request: Request,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Import custom tools from JSON."""
        loader = get_custom_tool_loader()
        body = await request.json()

        tools_data = body.get("tools", [])
        imported = 0
        errors = []

        for tool_data in tools_data:
            try:
                definition = CustomToolDefinition(**tool_data)
                if (
                    definition.implementation_type == "python"
                    and definition.python_config is not None
                ):
                    from ...core.python_custom_tools import (
                        approve_python_revision,
                        python_execution_gate,
                    )

                    # Import is an admin action (require_admin_user), so a python
                    # tool the admin installs is self-approved -- unless the
                    # imported config already carries a valid approval (a clean
                    # round-trip), whose original provenance is preserved. Without
                    # this, an imported python tool would report success but fail
                    # the execution gate until re-published.
                    if python_execution_gate(definition.python_config, definition.parameters):
                        definition.python_config = approve_python_revision(
                            definition.python_config,
                            definition.parameters,
                            approved_by=user.id,
                        )
                elif definition.implementation_type in ("http", "mcp"):
                    from ...core.custom_tool_gate import stamp_custom_tool_approval

                    # Same reasoning as the python branch, one difference: the
                    # stamp is applied unconditionally rather than only when the
                    # payload's own approval fails to verify. The payload is
                    # client JSON, so `approved_by` in it is a claim, not a
                    # fact; the admin performing the import is the real
                    # approver and the hash is recomputed from content anyway.
                    stamp_custom_tool_approval(definition, approved_by=user.id)
                loader.save_definition(definition)
                clear_retirement(definition.id)  # admin create path (#391)
                imported += 1
            except Exception as e:
                errors.append(f"{tool_data.get('id', 'unknown')}: {str(e)}")

        if imported > 0:
            get_agent_fn().reload_custom_tools()

        return {
            "status": "ok",
            "imported": imported,
            "errors": errors,
        }

    @router.get("/tools/custom/{tool_id}", response_model=CustomToolResponse)
    async def get_custom_tool(
        tool_id: str,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Get a custom tool by ID."""
        loader = get_custom_tool_loader()
        definition = loader.get_definition(tool_id)

        if not definition:
            raise HTTPException(
                status_code=404,
                detail=f"Tool '{tool_id}' not found",
            )

        return custom_tool_definition_to_response(definition)

    @router.put("/tools/custom/{tool_id}", response_model=CustomToolResponse)
    async def update_custom_tool(
        tool_id: str,
        request: CustomToolUpdateRequest,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Update an existing custom tool."""
        loader = get_custom_tool_loader()
        definition = loader.get_definition(tool_id)

        if not definition:
            raise HTTPException(
                status_code=404,
                detail=f"Tool '{tool_id}' not found",
            )

        apply_custom_tool_update(definition, request, actor_user_id=user.id)

        loader.save_definition(definition)
        if definition.implementation_type == "workflow" and definition.workflow_config:
            from ...core.workflows.authoring import retain_source_revision

            retain_source_revision(
                definition.id,
                definition.workflow_config.revision_hash,
                definition.workflow_config.source_code,
            )
        get_agent_fn().reload_custom_tools()

        return custom_tool_definition_to_response(definition)

    @router.delete("/tools/custom/{tool_id}")
    async def delete_custom_tool(
        tool_id: str,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Delete a custom tool."""
        loader = get_custom_tool_loader()

        # The record keys on the definition's OWN id, read from the file the
        # delete will unlink: the path parameter is a filename, and the two
        # can differ (a hand-named file, or a case-insensitive filesystem).
        definition = loader.definition_on_disk(tool_id)
        if definition is None or not loader.delete_definition(tool_id):
            raise HTTPException(
                status_code=404,
                detail=f"Tool '{tool_id}' not found",
            )

        # Same tombstone the agent retire writes (#391): the id is reserved
        # for this admin; a foreign agent publish under it is refused.
        record_retirement(definition.id, retired_by=user.id)
        get_agent_fn().reload_custom_tools()

        return {"status": "ok", "deleted_id": tool_id}

    @router.delete("/tools/custom/{tool_id}/retirement")
    async def release_custom_tool_retirement(
        tool_id: str,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Release a retired id so anyone may publish under it again (#391).

        The admin override the refusal sentence names. Without it a
        reservation is permanent: the dashboard create clears the row but
        makes the admin the owner, which never gets the id to the person
        who asked.
        """
        if not get_custom_tool_retirements_repo().clear(tool_id):
            raise HTTPException(
                status_code=404,
                detail=f"No retirement recorded for '{tool_id}'",
            )
        return {"status": "ok", "released_id": tool_id}

    @router.post("/tools/custom/{tool_id}/test")
    async def test_custom_tool(
        tool_id: str,
        request: CustomToolTestRequest,
        user: AuthenticatedUser = Depends(require_admin_user),
    ):
        """Test a custom tool with sample parameters."""
        try:
            return await run_custom_tool_test(
                get_custom_tool_loader(), tool_id, request.params, user_id=user.id
            )
        except CustomToolTestError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    return router
