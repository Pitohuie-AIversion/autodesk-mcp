"""R4 MCP tool registrations for drawing automation and sheet metal modeling (Tools 28-31)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import Field, ValidationError

from inventor_mcp.bridge.client import BridgeClient
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import DEFAULT_CATALOG_ROOT, Settings
from inventor_mcp.safety import SafetyError
from inventor_mcp.schemas import (
    AnnotateDrawingInput,
    AnnotateDrawingResult,
    CreateDrawingViewResult,
    CreateDrawingViewsInput,
    EntitySelector,
    ErrorCode,
    ManageDrawingSheetResult,
    ManageDrawingSheetsInput,
    ManageSheetMetalInput,
    ManageSheetMetalResult,
    make_error_result,
)
from inventor_mcp.tools.common import (
    dispatch_bridge,
    precheck_cow,
    safe_report_progress,
    validate_optional_path,
    validation_error_result,
)


def register_drawing_sheetmetal_tools(
    server: MCPServer,
    client: BridgeClient,
    settings: Settings,
    template_exempt_roots: list[Path],
) -> None:
    """Register R4 drawing and sheet metal tools (Tools 28-31) on ``server``."""

    # ------------------------------------------------------------------
    # Tool 28: manage_drawing_sheets
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_drawing_sheets(
        action: Literal[
            "list",
            "add",
            "activate",
            "delete",
            "populate_title_block",
            "configure_border",
        ],
        sheet_name: str | None = None,
        sheet_index: Annotated[int, Field(ge=1)] | None = None,
        size: Literal[
            "A0", "A1", "A2", "A3", "A4", "A", "B", "C", "D", "E", "F", "Custom"
        ] = "A3",
        orientation: Literal["landscape", "portrait"] = "landscape",
        width_mm: Annotated[float, Field(gt=0.0)] | None = None,
        height_mm: Annotated[float, Field(gt=0.0)] | None = None,
        border_name: str | None = None,
        title_block_name: str | None = None,
        prompt_texts: dict[str, str] | None = None,
        iproperties: dict[str, Any] | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManageDrawingSheetResult:
        """Manage drawing sheets, borders, and title blocks on .idw/.dwg documents (CoW-protected on mutations)."""
        try:
            if action == "list":
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            else:
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )
            req = ManageDrawingSheetsInput(
                action=action,
                sheet_name=sheet_name,
                sheet_index=sheet_index,
                size=size,
                orientation=orientation,
                width_mm=width_mm,
                height_mm=height_mm,
                border_name=border_name,
                title_block_name=title_block_name,
                prompt_texts=prompt_texts,
                iproperties=iproperties,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        await safe_report_progress(ctx, 0.2, 1.0, f"Executing drawing sheet action '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_DRAWING_SHEETS,
            req,
            ManageDrawingSheetResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Drawing sheet action complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 29: create_drawing_views
    # ------------------------------------------------------------------

    @server.tool()
    async def create_drawing_views(
        action: Literal["base", "projected", "section", "detail", "break"],
        sheet_name: str | None = None,
        model_file_path: str | None = None,
        parent_view_name: str | None = None,
        position_mm: list[float] | None = None,
        direction: Literal[
            "top", "bottom", "left", "right", "iso_top_right", "iso_top_left"
        ] | None = None,
        scale: Annotated[float, Field(gt=0.0)] | None = None,
        orientation: Literal[
            "front",
            "back",
            "top",
            "bottom",
            "left",
            "right",
            "iso_top_right",
            "iso_top_left",
        ] = "front",
        view_style: Literal["hidden_line", "hidden_line_removed", "shaded"] = "hidden_line",
        model_state: str | None = None,
        design_view: str | None = None,
        section_line_points_mm: list[list[float]] | None = None,
        section_full_depth: bool = True,
        section_depth_mm: Annotated[float, Field(gt=0.0)] | None = None,
        detail_circular: bool = True,
        detail_center_mm: list[float] | None = None,
        detail_radius_mm: Annotated[float, Field(gt=0.0)] = 15.0,
        detail_corner2_mm: list[float] | None = None,
        break_orientation: Literal["horizontal", "vertical"] = "horizontal",
        break_start_mm: float | None = None,
        break_end_mm: float | None = None,
        break_gap_mm: Annotated[float, Field(gt=0.0)] = 6.0,
        view_label: str | None = None,
        show_label: bool = True,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> CreateDrawingViewResult:
        """Create base, projected, section, detail, or break views on a drawing sheet (CoW-protected)."""
        try:
            validated_model = validate_optional_path(model_file_path, settings)
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, settings
            )
            req = CreateDrawingViewsInput(
                action=action,
                sheet_name=sheet_name,
                model_file_path=validated_model,
                parent_view_name=parent_view_name,
                position_mm=position_mm,
                direction=direction,
                scale=scale,
                orientation=orientation,
                view_style=view_style,
                model_state=model_state,
                design_view=design_view,
                section_line_points_mm=section_line_points_mm,
                section_full_depth=section_full_depth,
                section_depth_mm=section_depth_mm,
                detail_circular=detail_circular,
                detail_center_mm=detail_center_mm,
                detail_radius_mm=detail_radius_mm,
                detail_corner2_mm=detail_corner2_mm,
                break_orientation=break_orientation,
                break_start_mm=break_start_mm,
                break_end_mm=break_end_mm,
                break_gap_mm=break_gap_mm,
                view_label=view_label,
                show_label=show_label,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        await safe_report_progress(ctx, 0.2, 1.0, f"Creating '{req.action}' drawing view...")
        res = await dispatch_bridge(
            client,
            BridgeAction.CREATE_DRAWING_VIEWS,
            req,
            CreateDrawingViewResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Drawing view created.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 30: annotate_drawing
    # ------------------------------------------------------------------

    @server.tool()
    async def annotate_drawing(
        action: Literal[
            "retrieve_dimensions",
            "add_dimension",
            "add_centerlines",
            "add_surface_texture",
            "add_gdt",
            "insert_parts_list",
            "auto_balloon",
        ],
        sheet_name: str | None = None,
        view_name: str | None = None,
        dimension_type: Literal["linear", "diameter", "radius", "angular"] = "linear",
        curve_indices: list[int] | None = None,
        curve_query: dict[str, Any] | None = None,
        text_origin_mm: list[float] | None = None,
        centerline_mode: Literal["automated", "centermark_circles", "bisector"] = "automated",
        roughness_ra: str = "1.6",
        surface_type: Literal[
            "basic", "material_removal_required", "material_removal_prohibited"
        ] = "material_removal_required",
        point_mm: list[float] | None = None,
        gdt_symbol: Literal[
            "flatness",
            "straightness",
            "circularity",
            "cylindricity",
            "perpendicularity",
            "parallelism",
            "angularity",
            "position",
            "concentricity",
            "symmetry",
            "circular_runout",
            "total_runout",
            "profile_surface",
            "profile_line",
        ] = "perpendicularity",
        gdt_tolerance: str = "0.05",
        gdt_diameter_zone: bool = False,
        datum_a: str | None = "A",
        datum_b: str | None = None,
        datum_c: str | None = None,
        leader_points_mm: list[list[float]] | None = None,
        parts_list_level: Literal["structured", "parts_only"] = "structured",
        position_mm: list[float] | None = None,
        balloon_curve_indices: list[int] | None = None,
        balloon_offset_mm: float = 15.0,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> AnnotateDrawingResult:
        """Annotate drawings with dimensions, centerlines, surface texture, GD&T, parts lists, and balloons (CoW-protected)."""
        try:
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, settings
            )
            req = AnnotateDrawingInput(
                action=action,
                sheet_name=sheet_name,
                view_name=view_name,
                dimension_type=dimension_type,
                curve_indices=curve_indices,
                curve_query=curve_query,
                text_origin_mm=text_origin_mm,
                centerline_mode=centerline_mode,
                roughness_ra=roughness_ra,
                surface_type=surface_type,
                point_mm=point_mm,
                gdt_symbol=gdt_symbol,
                gdt_tolerance=gdt_tolerance,
                gdt_diameter_zone=gdt_diameter_zone,
                datum_a=datum_a,
                datum_b=datum_b,
                datum_c=datum_c,
                leader_points_mm=leader_points_mm,
                parts_list_level=parts_list_level,
                position_mm=position_mm,
                balloon_curve_indices=balloon_curve_indices,
                balloon_offset_mm=balloon_offset_mm,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        await safe_report_progress(ctx, 0.2, 1.0, f"Annotating drawing ({req.action})...")
        res = await dispatch_bridge(
            client,
            BridgeAction.ANNOTATE_DRAWING,
            req,
            AnnotateDrawingResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Drawing annotation complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 31: manage_sheet_metal
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_sheet_metal(
        action: Literal[
            "convert_to_sheet_metal",
            "list_rules",
            "set_rule",
            "face",
            "flange",
            "contour_flange",
            "bend",
            "hem",
            "cut",
            "punch",
            "generate_flat_pattern",
            "export_flat_pattern",
        ],
        rule_name: str | None = None,
        unfold_method_name: str | None = None,
        k_factor: Annotated[float, Field(gt=0.0, lt=1.0)] | None = None,
        thickness_mm: float | str | None = None,
        bend_radius_mm: float | str | None = None,
        sketch_name: str | None = None,
        profile_index: Annotated[int, Field(ge=1)] = 1,
        edges: list[EntitySelector] | None = None,
        height_mm: float | str | None = None,
        angle_deg: float | str = 90.0,
        flange_direction: Literal["positive", "negative"] = "positive",
        hem_type: Literal["single", "teardrop", "rolled", "double"] = "single",
        gap_mm: float | str = 1.0,
        hem_length_mm: float | str = 6.0,
        bend_line_sketch: str | None = None,
        bend_edges: list[EntitySelector] | None = None,
        cut_across_bend: bool = False,
        through_all: bool = True,
        cut_depth_mm: float | str | None = None,
        punch_ide_path: str | None = None,
        punch_angle_deg: float = 0.0,
        points_mm: list[list[float]] | None = None,
        export_format: Literal["dxf", "dwg"] = "dxf",
        export_output_path: str | None = None,
        acad_version: str = "2018",
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManageSheetMetalResult:
        """Manage sheet metal rules, modeling features (face/flange/bend/hem/cut/punch), and flat pattern DXF/DWG export."""
        try:
            punch_exempt_roots = list(template_exempt_roots)
            if DEFAULT_CATALOG_ROOT not in punch_exempt_roots:
                punch_exempt_roots.append(DEFAULT_CATALOG_ROOT)
            validated_punch = validate_optional_path(
                punch_ide_path, settings, exempt_roots=punch_exempt_roots
            )
            validated_export_out = validate_optional_path(export_output_path, settings)

            if action == "export_flat_pattern" and not validated_export_out:
                return make_error_result(  # type: ignore[return-value]
                    code=ErrorCode.INVALID_PARAMETER,
                    message="export_output_path is required when action='export_flat_pattern'.",
                )
            if action == "punch" and not validated_punch:
                return make_error_result(  # type: ignore[return-value]
                    code=ErrorCode.INVALID_PARAMETER,
                    message="punch_ide_path is required when action='punch'.",
                )

            if action == "list_rules":
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            elif action == "export_flat_pattern":
                if output_path is not None or in_place:
                    validated_file, validated_output = precheck_cow(
                        file_path, doc_name, output_path, in_place, settings
                    )
                else:
                    validated_file = validate_optional_path(file_path, settings)
                    validated_output = None
            else:
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )

            req = ManageSheetMetalInput(
                action=action,
                rule_name=rule_name,
                unfold_method_name=unfold_method_name,
                k_factor=k_factor,
                thickness_mm=thickness_mm,
                bend_radius_mm=bend_radius_mm,
                sketch_name=sketch_name,
                profile_index=profile_index,
                edges=edges,
                height_mm=height_mm,
                angle_deg=angle_deg,
                flange_direction=flange_direction,
                hem_type=hem_type,
                gap_mm=gap_mm,
                hem_length_mm=hem_length_mm,
                bend_line_sketch=bend_line_sketch,
                bend_edges=bend_edges,
                cut_across_bend=cut_across_bend,
                through_all=through_all,
                cut_depth_mm=cut_depth_mm,
                punch_ide_path=validated_punch,
                punch_angle_deg=punch_angle_deg,
                points_mm=points_mm,
                export_format=export_format,
                export_output_path=validated_export_out,
                acad_version=acad_version,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        await safe_report_progress(ctx, 0.2, 1.0, f"Executing sheet metal action '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_SHEET_METAL,
            req,
            ManageSheetMetalResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Sheet metal action complete.")
        return res  # type: ignore[no-any-return]
