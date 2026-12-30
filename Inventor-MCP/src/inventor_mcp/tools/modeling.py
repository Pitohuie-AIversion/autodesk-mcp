"""R2 MCP tool registrations for sketch, topology, work geometry, and 3D part modeling (M1)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field, ValidationError

from inventor_mcp.bridge.client import BridgeClient
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import Settings
from inventor_mcp.safety import SafetyError
from inventor_mcp.schemas import (
    AdvancedPartFeatureResult,
    CreateAdvancedPartFeatureInput,
    EntitySelector,
    ManagePartFeaturesAndStatesInput,
    ManagePartStateResult,
    ManageSketchInput,
    ManageSketchResult,
    ManageWorkGeometryInput,
    ManageWorkGeometryResult,
    QueryTopologyInput,
    QueryTopologyResult,
    SketchConstraintSpec,
    SketchDimensionSpec,
    SketchEntitySpec,
)
from inventor_mcp.tools.common import (
    dispatch_bridge,
    precheck_cow,
    safe_report_progress,
    validate_optional_path,
    validation_error_result,
)


def register_modeling_tools(
    server: MCPServer,
    client: BridgeClient,
    settings: Settings,
    template_exempt_roots: list[Path],
) -> None:
    """Register R2 modeling tools (Tools 19–23) on ``server``."""
    del template_exempt_roots

    # ------------------------------------------------------------------
    # Tool 19: query_topology (Read-Only)
    # ------------------------------------------------------------------

    @server.tool()
    async def query_topology(
        target: Literal["faces", "edges", "bodies"] = "faces",
        occurrence_name: str | None = None,
        body_index: Annotated[int, Field(ge=1)] | None = None,
        geometry_type: str | None = None,
        normal: list[float] | None = None,
        normal_tolerance_deg: Annotated[float, Field(ge=0.0, le=180.0)] = 5.0,
        match_antiparallel: bool = False,
        near_point_mm: list[float] | None = None,
        max_distance_mm: Annotated[float, Field(ge=0.0)] | None = None,
        bbox_min_mm: list[float] | None = None,
        bbox_max_mm: list[float] | None = None,
        min_area_mm2: Annotated[float, Field(ge=0.0)] | None = None,
        max_area_mm2: Annotated[float, Field(ge=0.0)] | None = None,
        min_length_mm: Annotated[float, Field(ge=0.0)] | None = None,
        max_length_mm: Annotated[float, Field(ge=0.0)] | None = None,
        convexity: Literal["all", "convex", "concave"] = "all",
        adjacent_to_face_index: Annotated[int, Field(ge=1)] | None = None,
        max_results: Annotated[int, Field(ge=1, le=2000)] = 100,
        file_path: str | None = None,
        doc_name: str | None = None,
    ) -> QueryTopologyResult:
        """Query faces, edges, or solid bodies of a Part or Assembly occurrence by geometric criteria (read-only)."""
        try:
            validated_file = validate_optional_path(file_path, settings)
            req = QueryTopologyInput(
                target=target,
                occurrence_name=occurrence_name,
                body_index=body_index,
                geometry_type=geometry_type,
                normal=normal,
                normal_tolerance_deg=normal_tolerance_deg,
                match_antiparallel=match_antiparallel,
                near_point_mm=near_point_mm,
                max_distance_mm=max_distance_mm,
                bbox_min_mm=bbox_min_mm,
                bbox_max_mm=bbox_max_mm,
                min_area_mm2=min_area_mm2,
                max_area_mm2=max_area_mm2,
                min_length_mm=min_length_mm,
                max_length_mm=max_length_mm,
                convexity=convexity,
                adjacent_to_face_index=adjacent_to_face_index,
                max_results=max_results,
                file_path=validated_file,
                doc_name=doc_name,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        return await dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.QUERY_TOPOLOGY,
            req,
            QueryTopologyResult,
        )

    # ------------------------------------------------------------------
    # Tool 20: manage_sketch (Read-Only on solve_and_inspect; CoW on mutations)
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_sketch(
        action: Literal[
            "create_2d",
            "create_3d",
            "add_geometry",
            "add_constraints",
            "add_dimensions",
            "solve_and_inspect",
            "delete_sketch",
        ],
        sketch_name: str | None = None,
        plane_or_face: EntitySelector | str | None = None,
        entities: list[SketchEntitySpec] | None = None,
        constraints: list[SketchConstraintSpec] | None = None,
        dimensions: list[SketchDimensionSpec] | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManageSketchResult:
        """Create, edit, constrain, dimension, solve, inspect, or delete 2D and 3D sketches on a Part (.ipt)."""
        is_read_only = action == "solve_and_inspect"
        try:
            if is_read_only:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            else:
                validated_file, validated_output = precheck_cow(
                    file_path,
                    doc_name,
                    output_path,
                    in_place,
                    settings,
                )
            req = ManageSketchInput(
                action=action,
                sketch_name=sketch_name,
                plane_or_face=plane_or_face,
                entities=entities or [],
                constraints=constraints or [],
                dimensions=dimensions or [],
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        if not is_read_only:
            await safe_report_progress(ctx, 0.2, 1.0, f"Executing sketch '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_SKETCH,
            req,
            ManageSketchResult,
            heavy=(not is_read_only),
        )
        if not is_read_only:
            await safe_report_progress(ctx, 1.0, 1.0, "Sketch operation complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 21: manage_work_geometry (Read-Only on list; CoW on create/delete)
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_work_geometry(
        action: Literal["list", "create_plane", "create_axis", "create_point", "delete"],
        method: str | None = None,
        name: str | None = None,
        kind: Literal["work_plane", "work_axis", "work_point"] | None = None,
        construction: bool = False,
        retain_dependents: bool = False,
        params: dict[str, Any] | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
    ) -> ManageWorkGeometryResult:
        """Create, list, or delete WorkPlanes, WorkAxes, and WorkPoints."""
        is_read_only = action == "list"
        try:
            if is_read_only:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            else:
                validated_file, validated_output = precheck_cow(
                    file_path,
                    doc_name,
                    output_path,
                    in_place,
                    settings,
                )
            req = ManageWorkGeometryInput(
                action=action,
                method=method,
                name=name,
                kind=kind,
                construction=construction,
                retain_dependents=retain_dependents,
                params=params or {},
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        return await dispatch_bridge(  # type: ignore[no-any-return]
            client,
            BridgeAction.MANAGE_WORK_GEOMETRY,
            req,
            ManageWorkGeometryResult,
        )

    # ------------------------------------------------------------------
    # Tool 22: create_advanced_part_feature (CoW-Protected, heavy=True)
    # ------------------------------------------------------------------

    @server.tool()
    async def create_advanced_part_feature(
        operation: Literal[
            "extrude_profile",
            "revolve",
            "sweep",
            "loft",
            "shell",
            "rib",
            "draft",
            "thread",
            "rectangular_pattern",
            "circular_pattern",
            "mirror",
            "combine_bodies",
        ],
        params: dict[str, Any] | None = None,
        feature_name: str | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> AdvancedPartFeatureResult:
        """Create advanced 3D Part features (revolve, sweep, loft, shell, rib, draft, thread, patterns, mirror, combine)."""
        try:
            validated_file, validated_output = precheck_cow(
                file_path,
                doc_name,
                output_path,
                in_place,
                settings,
            )
            req = CreateAdvancedPartFeatureInput(
                operation=operation,
                params=params or {},
                feature_name=feature_name,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        await safe_report_progress(
            ctx, 0.2, 1.0, f"Creating advanced part feature '{req.operation}'..."
        )
        res = await dispatch_bridge(
            client,
            BridgeAction.CREATE_ADVANCED_PART_FEATURE,
            req,
            AdvancedPartFeatureResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Advanced part feature complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 23: manage_part_features_and_states (list_model_states read-only; CoW on mutations)
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_part_features_and_states(
        action: Literal[
            "edit_feature",
            "delete_feature",
            "set_appearance",
            "list_model_states",
            "create_model_state",
            "activate_model_state",
            "delete_model_state",
            "copy_model_state",
        ],
        feature_name: str | None = None,
        feature_updates: dict[str, Any] | None = None,
        retain_consumed_sketches: bool = False,
        retain_dependent_features: bool = False,
        appearance_name: str | None = None,
        appearance_target: Literal["document", "body", "faces"] = "document",
        body_index: Annotated[int, Field(ge=1)] = 1,
        faces: list[EntitySelector] | None = None,
        model_state_name: str | None = None,
        new_model_state_name: str | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManagePartStateResult:
        """Edit or delete Part features, assign appearances, and manage Part Model States."""
        is_read_only = action == "list_model_states"
        try:
            if is_read_only:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            else:
                validated_file, validated_output = precheck_cow(
                    file_path,
                    doc_name,
                    output_path,
                    in_place,
                    settings,
                )
            req = ManagePartFeaturesAndStatesInput(
                action=action,
                feature_name=feature_name,
                feature_updates=feature_updates,
                retain_consumed_sketches=retain_consumed_sketches,
                retain_dependent_features=retain_dependent_features,
                appearance_name=appearance_name,
                appearance_target=appearance_target,
                body_index=body_index,
                faces=faces,
                model_state_name=model_state_name,
                new_model_state_name=new_model_state_name,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        if not is_read_only:
            await safe_report_progress(ctx, 0.2, 1.0, f"Executing '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_PART_FEATURES_AND_STATES,
            req,
            ManagePartStateResult,
            heavy=(not is_read_only),
        )
        if not is_read_only:
            await safe_report_progress(ctx, 1.0, 1.0, "Part feature/state update complete.")
        return res  # type: ignore[no-any-return]
