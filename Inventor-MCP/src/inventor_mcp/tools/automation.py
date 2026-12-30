"""R5 MCP tool registrations for iLogic, transactions, Content Center, IPN, and COM probe."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field, ValidationError

from inventor_mcp.bridge.client import BridgeClient
from inventor_mcp.bridge.handlers import InventorHandlerError, WorkerContext
from inventor_mcp.bridge.handlers.automation import (
    handle_com_probe,
    validate_com_probe_policy,
)
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import Settings
from inventor_mcp.safety import SafetyError
from inventor_mcp.schemas import (
    ComProbeInput,
    ComProbeResult,
    ManageContentCenterInput,
    ManageContentCenterResult,
    ManageILogicInput,
    ManageILogicResult,
    ManagePresentationInput,
    ManagePresentationResult,
    ManageTransactionsInput,
    ManageTransactionsResult,
    make_error_result,
)
from inventor_mcp.tools.common import (
    dispatch_bridge,
    precheck_cow,
    safe_report_progress,
    validate_optional_path,
    validate_template_arg,
    validation_error_result,
)


def register_automation_tools(
    server: MCPServer,
    client: BridgeClient,
    settings: Settings,
    template_exempt_roots: list[Path],
) -> None:
    """Register Tools 32-36 (R5 automation, transactions, Content Center, IPN, COM probe)."""

    # ------------------------------------------------------------------
    # Tool 32: manage_ilogic
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_ilogic(
        action: Literal[
            "list",
            "get",
            "create",
            "update",
            "delete",
            "run",
            "get_triggers",
            "set_triggers",
        ],
        rule_name: str | None = None,
        rule_text: str | None = None,
        is_active: bool | None = None,
        automatic_on_param_change: bool | None = None,
        silent_operation: bool | None = None,
        arguments: dict[str, Any] | None = None,
        triggers: dict[str, list[str]] | None = None,
        event_triggers_filter: Literal["all", "except_open_close", "none"] | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManageILogicResult:
        """Create, read, update, delete, run (with arguments), and configure event triggers for iLogic rules."""
        readonly = action in ("list", "get", "get_triggers")
        try:
            if readonly:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            else:
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )
            req = ManageILogicInput(
                action=action,
                rule_name=rule_name,
                rule_text=rule_text,
                is_active=is_active,
                automatic_on_param_change=automatic_on_param_change,
                silent_operation=silent_operation,
                arguments=arguments,
                triggers=triggers,
                event_triggers_filter=event_triggers_filter,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        if not readonly:
            await safe_report_progress(ctx, 0.2, 1.0, f"Executing iLogic '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_ILOGIC,
            req,
            ManageILogicResult,
            heavy=(not readonly),
        )
        if not readonly:
            await safe_report_progress(ctx, 1.0, 1.0, "iLogic operation complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 33: manage_transactions
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_transactions(
        action: Literal[
            "status",
            "start",
            "commit",
            "abort",
            "set_checkpoint",
            "goto_checkpoint",
            "undo",
            "redo",
        ],
        display_name: Annotated[str, Field(min_length=1)] = "InventorMCP Transaction",
        steps: Annotated[int, Field(ge=1, le=100)] = 1,
        checkpoint_id: Annotated[int, Field(ge=1)] | None = None,
        doc_name: str | None = None,
        ctx: Context | None = None,
    ) -> ManageTransactionsResult:
        """Control Inventor TransactionManager (start, commit, abort, checkpoints, undo, redo)."""
        del ctx
        try:
            req = ManageTransactionsInput(
                action=action,
                display_name=display_name,
                steps=steps,
                checkpoint_id=checkpoint_id,
                doc_name=doc_name,
            )
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        return await dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.MANAGE_TRANSACTIONS,
            req,
            ManageTransactionsResult,
        )

    # ------------------------------------------------------------------
    # Tool 34: manage_content_center
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_content_center(
        action: Literal["status", "browse", "list_members", "place_member"],
        category_path: str | None = None,
        family_name: str | None = None,
        row_index: Annotated[int, Field(ge=1)] = 1,
        row_filter: dict[str, str] | None = None,
        member_output_path: str | None = None,
        target_assembly_file_path: str | None = None,
        target_assembly_doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        position_mm: list[float] | None = None,
        max_items: Annotated[int, Field(ge=1, le=500)] = 50,
        ctx: Context | None = None,
    ) -> ManageContentCenterResult:
        """Probe Content Center libraries, browse categories/families, list members, and place standard parts."""
        try:
            validated_member_out = validate_optional_path(member_output_path, settings)
            if action == "place_member" and target_assembly_file_path is not None:
                validated_asm_file, validated_output = precheck_cow(
                    target_assembly_file_path,
                    target_assembly_doc_name,
                    output_path,
                    in_place,
                    settings,
                )
            else:
                validated_asm_file = validate_optional_path(
                    target_assembly_file_path, settings
                )
                validated_output = validate_optional_path(output_path, settings)

            req = ManageContentCenterInput(
                action=action,
                category_path=category_path,
                family_name=family_name,
                row_index=row_index,
                row_filter=row_filter,
                member_output_path=validated_member_out,
                target_assembly_file_path=validated_asm_file,
                target_assembly_doc_name=target_assembly_doc_name,
                output_path=validated_output,
                in_place=in_place,
                position_mm=position_mm,
                max_items=max_items,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        is_heavy = req.action in ("place_member", "list_members")
        if req.action == "place_member":
            await safe_report_progress(ctx, 0.2, 1.0, "Generating Content Center member...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_CONTENT_CENTER,
            req,
            ManageContentCenterResult,
            heavy=is_heavy,
        )
        if req.action == "place_member":
            await safe_report_progress(ctx, 1.0, 1.0, "Content Center member complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 35: manage_presentation
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_presentation(
        action: Literal["create", "inspect", "add_tweak"],
        assembly_file_path: str | None = None,
        publication_name: str | None = None,
        storyboard_id: Annotated[int, Field(ge=1)] | None = None,
        component_names: list[str] | None = None,
        translation_mm: list[float] | None = None,
        rotation_axis: list[float] | None = None,
        rotation_deg: float = 0.0,
        display_trails: bool = True,
        start_time_s: Annotated[float, Field(ge=0.0)] = 0.0,
        end_time_s: Annotated[float, Field(gt=0.0)] = 2.0,
        template: str | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManagePresentationResult:
        """Create, inspect, and add exploded view tweaks to Presentation (.ipn) documents."""
        try:
            validated_asm = validate_optional_path(assembly_file_path, settings)
            validated_template = validate_template_arg(
                template, settings, template_exempt_roots
            )
            if action == "add_tweak":
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )
            else:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)

            req = ManagePresentationInput(
                action=action,
                assembly_file_path=validated_asm,
                publication_name=publication_name,
                storyboard_id=storyboard_id,
                component_names=component_names,
                translation_mm=translation_mm,
                rotation_axis=rotation_axis,
                rotation_deg=rotation_deg,
                display_trails=display_trails,
                start_time_s=start_time_s,
                end_time_s=end_time_s,
                template=validated_template,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        is_heavy = req.action in ("create", "add_tweak")
        if is_heavy:
            await safe_report_progress(ctx, 0.2, 1.0, f"Executing presentation '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_PRESENTATION,
            req,
            ManagePresentationResult,
            heavy=is_heavy,
        )
        if is_heavy:
            await safe_report_progress(ctx, 1.0, 1.0, "Presentation operation complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 36: com_probe
    # ------------------------------------------------------------------

    @server.tool()
    async def com_probe(
        action: Literal["search_typelib", "inspect_type", "inspect_object", "invoke_com"],
        query: str | None = None,
        root: Literal["app", "active_doc", "doc"] = "active_doc",
        file_path: str | None = None,
        doc_name: str | None = None,
        path: str = "",
        operation: Literal["get_property", "set_property", "call_method"] = "get_property",
        member_name: str | None = None,
        args: list[Any] | None = None,
        allow_write: bool = False,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ComProbeResult:
        """Probe RxInventor.tlb or live COM objects with strict path parsing, blocklist, and CoW write gating."""
        del ctx
        resolved_args = args if args is not None else []
        try:
            should_precheck_cow = (
                action == "invoke_com"
                and allow_write
                and (
                    root in ("doc", "active_doc")
                    or file_path is not None
                    or doc_name is not None
                    or output_path is not None
                    or in_place
                    or "activedocument" in path.lower()
                    or "documents" in path.lower()
                )
            )
            if should_precheck_cow:
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )
            else:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)

            req = ComProbeInput(
                action=action,
                query=query,
                root=root,
                file_path=validated_file,
                doc_name=doc_name,
                path=path,
                operation=operation,
                member_name=member_name,
                args=resolved_args,
                allow_write=allow_write,
                output_path=validated_output,
                in_place=in_place,
            )

            if req.action in ("inspect_object", "invoke_com"):
                validate_com_probe_policy(
                    action=req.action,
                    path=req.path,
                    operation=req.operation,
                    member_name=req.member_name,
                    args=req.args,
                    allow_write=req.allow_write,
                    root=req.root,
                    allowed_roots=settings.allowed_roots or None,
                    exempt_roots=None if req.allow_write else template_exempt_roots,
                )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except InventorHandlerError as exc:
            return make_error_result(  # type: ignore[return-value]
                code=exc.code,
                message=exc.message,
                details=exc.details,
                recovery_hint=exc.recovery_hint,
            )
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        # TypeLib queries only read RxInventor.tlb and work without launching Inventor
        if req.action in ("search_typelib", "inspect_type") and not client.is_worker_running:
            try:
                local_ctx = WorkerContext(settings=settings)
                data = handle_com_probe(local_ctx, req.model_dump(mode="json"))
                return ComProbeResult.model_validate(data)
            except InventorHandlerError as exc:
                return make_error_result(  # type: ignore[return-value]
                    code=exc.code,
                    message=exc.message,
                    details=exc.details,
                    recovery_hint=exc.recovery_hint,
                )

        return await dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.COM_PROBE,
            req,
            ComProbeResult,
            heavy=(req.action == "invoke_com" and req.allow_write),
        )
