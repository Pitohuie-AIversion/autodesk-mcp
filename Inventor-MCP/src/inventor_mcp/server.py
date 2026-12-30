"""MCP server definition and 18 production tools for Autodesk Inventor 2025."""

from __future__ import annotations

import logging
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field, ValidationError

from inventor_mcp import __version__
from inventor_mcp.bridge.client import BridgeClient
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    DEFAULT_CATALOG_ROOT,
    DEFAULT_TEMPLATES_ROOT,
    Settings,
    load_settings,
    probe_local_installation,
)
from inventor_mcp.safety import (
    SafetyError,
    resolve_cow_plan,
)
from inventor_mcp.schemas import (
    CloseDocumentInput,
    CloseDocumentResult,
    CreateDocumentInput,
    CreateDocumentResult,
    CreatePartFeatureInput,
    CreatePartFeatureResult,
    ErrorCode,
    ExportCadInput,
    ExportCadResult,
    GetAssemblyBomInput,
    GetAssemblyBomResult,
    GetIPropertiesInput,
    GetIPropertiesResult,
    GetMassPropertiesInput,
    GetMassPropertiesResult,
    GetParametersInput,
    GetParametersResult,
    InspectEnvironmentInput,
    InspectEnvironmentResult,
    InspectModelInput,
    InspectModelResult,
    ListOpenDocumentsInput,
    ListOpenDocumentsResult,
    ManageSessionInput,
    ManageSessionResult,
    OpenDocumentInput,
    OpenDocumentResult,
    ParameterUpdate,
    RenderViewportInput,
    RenderViewportResult,
    RunILogicRuleInput,
    RunILogicRuleResult,
    SaveDocumentInput,
    SaveDocumentResult,
    UpdateIPropertiesInput,
    UpdateIPropertiesResult,
    UpdateParametersInput,
    UpdateParametersResult,
    WorkerStatus,
    make_error_result,
)
from inventor_mcp.tools.assembly import register_assembly_tools
from inventor_mcp.tools.automation import register_automation_tools
from inventor_mcp.tools.common import (
    dispatch_bridge,
    precheck_cow,
    safe_report_progress,
    validate_optional_path,
    validate_template_arg,
    validation_error_result,
)
from inventor_mcp.tools.drawing_sheetmetal import register_drawing_sheetmetal_tools
from inventor_mcp.tools.modeling import register_modeling_tools

logger = logging.getLogger("inventor_mcp.server")

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


def configure_stderr_logging(level: LogLevel = "INFO") -> None:
    """Configure root Python logging strictly to ``sys.stderr`` (never ``sys.stdout``)."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    handler = logging.StreamHandler(stream=sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    )
    logging.basicConfig(
        level=numeric_level,
        handlers=[handler],
        force=True,
    )


def _resolve_template_exempt_roots(settings: Settings) -> list[Path]:
    """Return read-only Inventor template/catalog directories exempted from ``INVENTOR_MCP_ALLOWED_ROOTS``."""
    roots: list[Path] = [DEFAULT_TEMPLATES_ROOT]
    if DEFAULT_CATALOG_ROOT.is_dir():
        roots.append(DEFAULT_CATALOG_ROOT)
    try:
        probed = probe_local_installation(
            bin_dir=settings.bin_dir,
            include_templates=True,
            include_translators=False,
        )
        tpath = probed.get("templates_path")
        if tpath:
            p = Path(str(tpath))
            if p not in roots:
                roots.append(p)
            if p.parent not in roots:
                roots.append(p.parent)
    except Exception:
        pass
    return roots


_safe_report_progress = safe_report_progress
_validate_optional_path = validate_optional_path
_validate_template_arg = validate_template_arg
_validate_validation_error = validation_error_result
_dispatch_bridge = dispatch_bridge


def create_server(
    bridge_client: BridgeClient | None = None,
    settings: Settings | None = None,
    log_level: LogLevel = "INFO",
) -> MCPServer:
    """Create and configure the Autodesk Inventor 2025 ``MCPServer`` with all 18 tools."""
    resolved_settings = settings or load_settings()
    client = bridge_client or BridgeClient(settings=resolved_settings)
    template_exempt_roots = _resolve_template_exempt_roots(resolved_settings)

    @asynccontextmanager
    async def server_lifespan(_server: MCPServer) -> AsyncIterator[dict[str, Any]]:
        try:
            yield {"bridge": client, "settings": resolved_settings}
        finally:
            await client.close()

    server = MCPServer(
        name="inventor-mcp",
        title="Autodesk Inventor 2025 MCP Server",
        description=(
            "Production Model Context Protocol (MCP) server for Autodesk Inventor 2025 "
            "with persistent COM STA worker isolation, Copy-on-Write (CoW) safety, "
            "parametric 3D modeling, iProperties/BOM inspection, and CAD/image export."
        ),
        instructions=(
            "For cold starts, call manage_session(action='connect') first or ensure client "
            "timeouts are >= 180s. Disk mutations require either a distinct output_path "
            "(Copy-on-Write) or explicit in_place=True."
        ),
        version=__version__,
        log_level=log_level,
        lifespan=server_lifespan,
    )

    # ------------------------------------------------------------------
    # 5.1 Session & Environment Tools
    # ------------------------------------------------------------------

    @server.tool()
    async def inspect_environment(
        include_translators: bool = True,
        include_templates: bool = True,
        launch_if_needed: bool = False,
        ctx: Context | None = None,
    ) -> InspectEnvironmentResult:
        """Inspect local Autodesk Inventor 2025 installation, templates, translators, and worker status.

        When ``launch_if_needed`` is False and the COM worker is not running, probes
        Windows registry and filesystem manifests without launching Inventor.exe.
        """
        try:
            req = InspectEnvironmentInput(
                include_translators=include_translators,
                include_templates=include_templates,
                launch_if_needed=launch_if_needed,
            )
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        if not req.launch_if_needed and not client.is_worker_running:
            probed = probe_local_installation(
                bin_dir=resolved_settings.bin_dir,
                include_templates=req.include_templates,
                include_translators=req.include_translators,
            )
            probed["worker_status"] = WorkerStatus(
                status="not_started",
                mode=resolved_settings.mode,
                owned_process=False,
                pid=None,
            ).model_dump(mode="python")
            return InspectEnvironmentResult.model_validate(probed)

        if req.launch_if_needed and not client.inventor_ready:
            await _safe_report_progress(
                ctx, 0.1, 1.0, "Launching/attaching Autodesk Inventor 2025 COM..."
            )
        res = await _dispatch_bridge(
            client,
            BridgeAction.INSPECT_ENVIRONMENT,
            req,
            InspectEnvironmentResult,
        )
        if req.launch_if_needed:
            await _safe_report_progress(ctx, 1.0, 1.0, "Environment inspection complete.")
        return res  # type: ignore[no-any-return]

    @server.tool()
    async def manage_session(
        action: Literal["status", "connect", "close_worker"],
        mode: Literal["attach_or_launch", "isolated"] = "attach_or_launch",
        visible: bool = False,
        silent: bool = True,
        ctx: Context | None = None,
    ) -> ManageSessionResult:
        """Check status, attach/launch Inventor COM, or cleanly shut down the COM STA worker."""
        try:
            req = ManageSessionInput(
                action=action,
                mode=mode,
                visible=visible,
                silent=silent,
            )
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        if req.action == "status" and not client.is_worker_running:
            return ManageSessionResult(
                action="status",
                worker_status=WorkerStatus(
                    status="not_started",
                    mode=resolved_settings.mode,
                    owned_process=False,
                    pid=None,
                ),
                open_document_count=0,
                message="COM STA worker has not been started yet.",
            )

        if req.action == "close_worker":
            if not client.is_worker_running:
                return ManageSessionResult(
                    action="close_worker",
                    worker_status=WorkerStatus(
                        status="not_started",
                        mode=resolved_settings.mode,
                        owned_process=False,
                        pid=None,
                    ),
                    open_document_count=0,
                    message="COM STA worker is already stopped.",
                )
            res = await _dispatch_bridge(
                client,
                BridgeAction.MANAGE_SESSION,
                req,
                ManageSessionResult,
            )
            await client.close()
            return res  # type: ignore[no-any-return]

        if req.action == "connect":
            await _safe_report_progress(
                ctx, 0.1, 1.0, f"Connecting Inventor 2025 session in '{req.mode}' mode..."
            )
        res = await _dispatch_bridge(
            client,
            BridgeAction.MANAGE_SESSION,
            req,
            ManageSessionResult,
        )
        if req.action == "connect":
            await _safe_report_progress(ctx, 1.0, 1.0, "Inventor COM session ready.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # 5.2 Document Lifecycle Tools
    # ------------------------------------------------------------------

    @server.tool()
    async def list_open_documents() -> ListOpenDocumentsResult:
        """List all currently open documents in the connected Inventor 2025 session."""
        req = ListOpenDocumentsInput()
        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.LIST_OPEN_DOCUMENTS,
            req,
            ListOpenDocumentsResult,
        )

    @server.tool()
    async def create_document(
        doc_type: Literal["part", "assembly", "drawing", "sheet_metal", "presentation"],
        template: str | None = None,
        output_path: str | None = None,
        visible: bool = False,
        ctx: Context | None = None,
    ) -> CreateDocumentResult:
        """Create a new Part, Assembly, Drawing, Sheet Metal, or Presentation (.ipn) document from metric/locale templates."""
        try:
            validated_template = _validate_template_arg(
                template, resolved_settings, template_exempt_roots
            )
            validated_output = _validate_optional_path(output_path, resolved_settings)
            req = CreateDocumentInput(
                doc_type=doc_type,
                template=validated_template,
                output_path=validated_output,
                visible=visible,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        await _safe_report_progress(ctx, 0.2, 1.0, f"Creating Inventor {req.doc_type} document...")
        res = await _dispatch_bridge(
            client,
            BridgeAction.CREATE_DOCUMENT,
            req,
            CreateDocumentResult,
            heavy=True,
        )
        await _safe_report_progress(ctx, 1.0, 1.0, "Document created.")
        return res  # type: ignore[no-any-return]

    @server.tool()
    async def open_document(
        file_path: Annotated[str, Field(min_length=1)],
        visible: bool = False,
        read_only: bool = False,
    ) -> OpenDocumentResult:
        """Open an existing Inventor document (.ipt, .iam, .idw, .dwg) from disk."""
        try:
            validated_path = _validate_optional_path(file_path, resolved_settings)
            assert validated_path is not None
            req = OpenDocumentInput(
                file_path=validated_path,
                visible=visible,
                read_only=read_only,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.OPEN_DOCUMENT,
            req,
            OpenDocumentResult,
        )

    @server.tool()
    async def save_document(
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        save_copy_as: bool = False,
    ) -> SaveDocumentResult:
        """Save an open document in place or save to a target path via SaveAs / SaveCopyAs."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            validated_output = _validate_optional_path(output_path, resolved_settings)
            if validated_file and validated_output and save_copy_as:
                resolve_cow_plan(
                    validated_file,
                    doc_name,
                    validated_output,
                    in_place=False,
                    allowed_roots=resolved_settings.allowed_roots or None,
                )
            req = SaveDocumentInput(
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                save_copy_as=save_copy_as,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.SAVE_DOCUMENT,
            req,
            SaveDocumentResult,
        )

    @server.tool()
    async def close_document(
        doc_name: str | None = None,
        close_all: bool = False,
        save_changes: bool = False,
    ) -> CloseDocumentResult:
        """Close a specific open document (or all documents) in the Inventor session."""
        try:
            req = CloseDocumentInput(
                doc_name=doc_name,
                close_all=close_all,
                save_changes=save_changes,
            )
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.CLOSE_DOCUMENT,
            req,
            CloseDocumentResult,
        )

    # ------------------------------------------------------------------
    # 5.3 Inspection & Introspection Tools (Strictly Read-Only)
    # ------------------------------------------------------------------

    @server.tool()
    async def inspect_model(
        file_path: str | None = None,
        doc_name: str | None = None,
        max_depth: Annotated[int, Field(ge=1, le=20)] = 3,
        max_items: Annotated[int, Field(ge=1, le=5000)] = 200,
        include_sketches: bool = True,
        include_work_features: bool = True,
        include_constraints: bool = False,
    ) -> InspectModelResult:
        """Inspect Part features/sketches, Assembly occurrence trees, or Drawing sheets/views (read-only)."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            req = InspectModelInput(
                file_path=validated_file,
                doc_name=doc_name,
                max_depth=max_depth,
                max_items=max_items,
                include_sketches=include_sketches,
                include_work_features=include_work_features,
                include_constraints=include_constraints,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.INSPECT_MODEL,
            req,
            InspectModelResult,
        )

    @server.tool()
    async def get_parameters(
        file_path: str | None = None,
        doc_name: str | None = None,
        filter_type: Literal["all", "model", "user", "reference"] = "all",
        name_pattern: str | None = None,
    ) -> GetParametersResult:
        """Retrieve model/user/reference parameters converted to each parameter's display units."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            req = GetParametersInput(
                file_path=validated_file,
                doc_name=doc_name,
                filter_type=filter_type,
                name_pattern=name_pattern,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.GET_PARAMETERS,
            req,
            GetParametersResult,
        )

    @server.tool()
    async def get_iproperties(
        file_path: str | None = None,
        doc_name: str | None = None,
    ) -> GetIPropertiesResult:
        """Read standard and user-defined iProperties via locale-independent PropertySet GUIDs."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            req = GetIPropertiesInput(
                file_path=validated_file,
                doc_name=doc_name,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.GET_IPROPERTIES,
            req,
            GetIPropertiesResult,
        )

    @server.tool()
    async def get_mass_properties(
        file_path: str | None = None,
        doc_name: str | None = None,
    ) -> GetMassPropertiesResult:
        """Compute mass, volume, surface area, density, center of mass, and moments of inertia."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            req = GetMassPropertiesInput(
                file_path=validated_file,
                doc_name=doc_name,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.GET_MASS_PROPERTIES,
            req,
            GetMassPropertiesResult,
        )

    @server.tool()
    async def get_assembly_bom(
        file_path: str | None = None,
        doc_name: str | None = None,
        view_type: Literal["structured", "parts_only", "model_data"] = "structured",
        max_rows: Annotated[int, Field(ge=1, le=5000)] = 200,
    ) -> GetAssemblyBomResult:
        """Extract Bill of Materials (BOM) rows from an Assembly (.iam) without modifying disk state."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            req = GetAssemblyBomInput(
                file_path=validated_file,
                doc_name=doc_name,
                view_type=view_type,
                max_rows=max_rows,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.GET_ASSEMBLY_BOM,
            req,
            GetAssemblyBomResult,
        )

    # ------------------------------------------------------------------
    # 5.4 Parametric, Metadata & 3D Modeling Mutations (CoW-Protected)
    # ------------------------------------------------------------------

    @server.tool()
    async def update_parameters(
        updates: Annotated[list[ParameterUpdate], Field(min_length=1)],
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        create_if_missing: bool = False,
        rebuild: bool = True,
        ctx: Context | None = None,
    ) -> UpdateParametersResult:
        """Update or create parametric expressions with unit validation, rebuild, and CoW safety."""
        try:
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, resolved_settings
            )
            req = UpdateParametersInput(
                updates=updates,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
                create_if_missing=create_if_missing,
                rebuild=rebuild,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        await _safe_report_progress(ctx, 0.2, 1.0, "Updating parameters and rebuilding model...")
        res = await _dispatch_bridge(
            client,
            BridgeAction.UPDATE_PARAMETERS,
            req,
            UpdateParametersResult,
            heavy=True,
        )
        await _safe_report_progress(ctx, 1.0, 1.0, "Parameter update complete.")
        return res  # type: ignore[no-any-return]

    @server.tool()
    async def update_iproperties(
        properties: dict[str, Any] | None = None,
        custom_properties: dict[str, Any] | None = None,
        material: str | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
    ) -> UpdateIPropertiesResult:
        """Update standard iProperties, custom iProperties, or active part Material with CoW safety."""
        try:
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, resolved_settings
            )
            req = UpdateIPropertiesInput(
                properties=properties or {},
                custom_properties=custom_properties,
                material=material,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.UPDATE_IPROPERTIES,
            req,
            UpdateIPropertiesResult,
        )

    @server.tool()
    async def create_part_feature(
        operation: Literal[
            "sketch_rectangle_extrude",
            "sketch_circle_extrude",
            "fillet_edges",
            "chamfer_edges",
            "create_hole",
            "suppress_feature",
            "unsuppress_feature",
        ],
        params: dict[str, Any] | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> CreatePartFeatureResult:
        """Execute a validated parametric 3D feature operation on a Part (.ipt) with CoW safety."""
        try:
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, resolved_settings
            )
            req = CreatePartFeatureInput(
                operation=operation,
                params=params or {},
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        await _safe_report_progress(ctx, 0.2, 1.0, f"Applying part feature '{req.operation}'...")
        res = await _dispatch_bridge(
            client,
            BridgeAction.CREATE_PART_FEATURE,
            req,
            CreatePartFeatureResult,
            heavy=True,
        )
        await _safe_report_progress(ctx, 1.0, 1.0, "Part feature complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # 5.5 Export, Rendering & iLogic Tools
    # ------------------------------------------------------------------

    @server.tool()
    async def run_ilogic_rule(
        action: Literal["list", "run"],
        rule_name: str | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
    ) -> RunILogicRuleResult:
        """List or execute iLogic rules in an Inventor document (CoW-protected when action='run')."""
        try:
            if action == "run" and (not rule_name or not rule_name.strip()):
                return make_error_result(  # type: ignore[return-value]
                    code=ErrorCode.INVALID_PARAMETER,
                    message="rule_name is required when action='run'.",
                )
            validated_file = _validate_optional_path(file_path, resolved_settings)
            validated_output = _validate_optional_path(output_path, resolved_settings)
            if action == "run" and validated_file is not None:
                resolve_cow_plan(
                    validated_file,
                    doc_name,
                    validated_output,
                    in_place,
                    allowed_roots=resolved_settings.allowed_roots or None,
                )
            req = RunILogicRuleInput(
                action=action,
                rule_name=rule_name,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        return await _dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.RUN_ILOGIC_RULE,
            req,
            RunILogicRuleResult,
            heavy=(req.action == "run"),
        )

    @server.tool()
    async def export_cad(
        format: Literal[
            "step", "iges", "sat", "stl", "obj", "pdf", "dwg", "dxf", "dwf", "gltf", "x_t"
        ],
        output_path: Annotated[str, Field(min_length=1)],
        file_path: str | None = None,
        doc_name: str | None = None,
        options: dict[str, Any] | None = None,
        ctx: Context | None = None,
    ) -> ExportCadResult:
        """Export an Inventor document to STEP, IGES, SAT, STL, OBJ, PDF, DWG, DXF, DWF, glTF, or Parasolid."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            validated_output = _validate_optional_path(output_path, resolved_settings)
            assert validated_output is not None
            req = ExportCadInput(
                format=format,
                output_path=validated_output,
                file_path=validated_file,
                doc_name=doc_name,
                options=options,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        await _safe_report_progress(ctx, 0.2, 1.0, f"Exporting CAD to {req.format.upper()}...")
        res = await _dispatch_bridge(
            client,
            BridgeAction.EXPORT_CAD,
            req,
            ExportCadResult,
            heavy=True,
        )
        await _safe_report_progress(ctx, 1.0, 1.0, "CAD export complete.")
        return res  # type: ignore[no-any-return]

    @server.tool()
    async def render_viewport(
        output_path: Annotated[str, Field(min_length=1)],
        file_path: str | None = None,
        doc_name: str | None = None,
        orientation: Literal[
            "iso_top_right",
            "iso_top_left",
            "front",
            "back",
            "top",
            "bottom",
            "left",
            "right",
        ] = "iso_top_right",
        width: Annotated[int, Field(ge=64, le=1920)] = 1280,
        height: Annotated[int, Field(ge=64, le=1080)] = 720,
        shaded_with_edges: bool = True,
        inline_base64: bool = False,
        ctx: Context | None = None,
    ) -> RenderViewportResult:
        """Render a 3D Part or Assembly viewport to a PNG/JPEG image file on disk."""
        try:
            validated_file = _validate_optional_path(file_path, resolved_settings)
            validated_output = _validate_optional_path(output_path, resolved_settings)
            assert validated_output is not None
            req = RenderViewportInput(
                output_path=validated_output,
                file_path=validated_file,
                doc_name=doc_name,
                orientation=orientation,
                width=width,
                height=height,
                shaded_with_edges=shaded_with_edges,
                inline_base64=inline_base64,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return _validate_validation_error(exc)  # type: ignore[return-value]

        await _safe_report_progress(ctx, 0.2, 1.0, "Rendering Inventor viewport...")
        res = await _dispatch_bridge(
            client,
            BridgeAction.RENDER_VIEWPORT,
            req,
            RenderViewportResult,
            heavy=True,
        )
        await _safe_report_progress(ctx, 1.0, 1.0, "Viewport render complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # R2-R5 Domain Tool Registrars
    # ------------------------------------------------------------------
    register_modeling_tools(server, client, resolved_settings, template_exempt_roots)
    register_assembly_tools(server, client, resolved_settings, template_exempt_roots)
    register_drawing_sheetmetal_tools(server, client, resolved_settings, template_exempt_roots)
    register_automation_tools(server, client, resolved_settings, template_exempt_roots)

    return server


mcp: MCPServer = create_server()

__all__ = ["configure_stderr_logging", "create_server", "mcp"]
