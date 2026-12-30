"""R3 MCP tool registrations for assembly editing, relationships, analysis, and CAD import."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from pydantic import ValidationError

from inventor_mcp.bridge.client import BridgeClient
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import Settings
from inventor_mcp.safety import SafetyError
from inventor_mcp.schemas import (
    AnalyzeAssemblyInput,
    AnalyzeAssemblyResult,
    AssemblyViewAndImportResult,
    BomUpdateItem,
    EntitySelector,
    JointOriginSpec,
    ManageAssemblyComponentResult,
    ManageAssemblyComponentsInput,
    ManageAssemblyRelationshipResult,
    ManageAssemblyRelationshipsInput,
    ManageAssemblyViewsAndImportInput,
)
from inventor_mcp.tools.common import (
    dispatch_bridge,
    precheck_cow,
    safe_report_progress,
    validate_optional_path,
    validation_error_result,
)


def register_assembly_tools(
    server: MCPServer,
    client: BridgeClient,
    settings: Settings,
    template_exempt_roots: list[Path],
) -> None:
    """Register R3 assembly tools (Tools 24-27) on ``server``."""
    del template_exempt_roots

    # ------------------------------------------------------------------
    # Tool 24: manage_assembly_components
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_assembly_components(
        action: Literal["place", "replace", "delete", "transform", "set_state"],
        component_path: str | None = None,
        occurrence_name: str | None = None,
        position_mm: list[float] | None = None,
        rotation_deg: list[float] | None = None,
        relative: bool = False,
        replace_all: bool = False,
        grounded: bool | None = None,
        suppressed: bool | None = None,
        visible: bool | None = None,
        bom_structure: Literal[
            "default", "normal", "phantom", "reference", "purchased", "inseparable"
        ] | None = None,
        skip_document_save: bool = True,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManageAssemblyComponentResult:
        """Place, replace, delete, move/rotate, or set state on occurrences in an Assembly (.iam)."""
        try:
            validated_comp = validate_optional_path(component_path, settings)
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, settings
            )
            req = ManageAssemblyComponentsInput(
                action=action,
                component_path=validated_comp,
                occurrence_name=occurrence_name,
                position_mm=position_mm,
                rotation_deg=rotation_deg,
                relative=relative,
                replace_all=replace_all,
                grounded=grounded,
                suppressed=suppressed,
                visible=visible,
                bom_structure=bom_structure,
                skip_document_save=skip_document_save,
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
            ctx, 0.2, 1.0, f"Executing assembly component action '{req.action}'..."
        )
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_ASSEMBLY_COMPONENTS,
            req,
            ManageAssemblyComponentResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Assembly component operation complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 25: manage_assembly_relationships
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_assembly_relationships(
        action: Literal[
            "add_constraint",
            "edit_constraint",
            "delete_constraint",
            "add_joint",
            "delete_joint",
            "add_pattern",
            "mirror_components",
        ],
        constraint_type: Literal["mate", "flush", "angle", "tangent", "insert"] | None = None,
        entity_one: EntitySelector | None = None,
        entity_two: EntitySelector | None = None,
        offset_mm: float | str | None = None,
        angle_deg: float | str | None = None,
        axes_opposed: bool = True,
        inside_tangency: bool = True,
        angle_solution: Literal["directed", "undirected", "explicit_reference"] = "directed",
        reference_vector_entity: EntitySelector | str | None = None,
        constraint_name: str | None = None,
        suppressed: bool | None = None,
        joint_type: Literal[
            "rigid", "rotational", "slider", "cylindrical", "planar", "ball"
        ] | None = None,
        origin_one: JointOriginSpec | dict[str, Any] | None = None,
        origin_two: JointOriginSpec | dict[str, Any] | None = None,
        joint_name: str | None = None,
        flip_origin_direction: bool | None = None,
        flip_alignment_direction: bool | None = None,
        pattern_type: Literal["rectangular", "circular"] | None = None,
        parent_occurrences: list[str] | None = None,
        axis_or_dir1: EntitySelector | str | None = None,
        count1: int = 2,
        spacing1_mm_or_deg: float | str = 10.0,
        dir1_natural: bool = True,
        dir2: EntitySelector | str | None = None,
        count2: int = 1,
        spacing2_mm: float | str = 0.0,
        dir2_natural: bool = True,
        pattern_name: str | None = None,
        mirror_plane: EntitySelector | str | None = None,
        mirror_occurrences: list[str] | None = None,
        mirror_mode: Literal["reuse_transformed", "create_mirrored_parts"] = "reuse_transformed",
        mirrored_output_dir: str | None = None,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> ManageAssemblyRelationshipResult:
        """Create/edit/delete assembly constraints, joints, occurrence patterns, or mirror components."""
        try:
            validated_mirror_dir = validate_optional_path(mirrored_output_dir, settings)
            validated_file, validated_output = precheck_cow(
                file_path, doc_name, output_path, in_place, settings
            )
            req = ManageAssemblyRelationshipsInput(
                action=action,
                constraint_type=constraint_type,
                entity_one=entity_one,
                entity_two=entity_two,
                offset_mm=offset_mm,
                angle_deg=angle_deg,
                axes_opposed=axes_opposed,
                inside_tangency=inside_tangency,
                angle_solution=angle_solution,
                reference_vector_entity=reference_vector_entity,
                constraint_name=constraint_name,
                suppressed=suppressed,
                joint_type=joint_type,
                origin_one=origin_one,
                origin_two=origin_two,
                joint_name=joint_name,
                flip_origin_direction=flip_origin_direction,
                flip_alignment_direction=flip_alignment_direction,
                pattern_type=pattern_type,
                parent_occurrences=parent_occurrences,
                axis_or_dir1=axis_or_dir1,
                count1=count1,
                spacing1_mm_or_deg=spacing1_mm_or_deg,
                dir1_natural=dir1_natural,
                dir2=dir2,
                count2=count2,
                spacing2_mm=spacing2_mm,
                dir2_natural=dir2_natural,
                pattern_name=pattern_name,
                mirror_plane=mirror_plane,
                mirror_occurrences=mirror_occurrences,
                mirror_mode=mirror_mode,
                mirrored_output_dir=validated_mirror_dir,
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
            ctx, 0.2, 1.0, f"Executing assembly relationship '{req.action}'..."
        )
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_ASSEMBLY_RELATIONSHIPS,
            req,
            ManageAssemblyRelationshipResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Assembly relationship operation complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 26: analyze_assembly
    # ------------------------------------------------------------------

    @server.tool()
    async def analyze_assembly(
        action: Literal["interference", "dof", "edit_bom"],
        occurrences_one: list[str] | None = None,
        occurrences_two: list[str] | None = None,
        include_subassemblies_as_single: bool = True,
        bom_updates: list[BomUpdateItem] | None = None,
        bom_view_type: Literal["structured", "parts_only"] = "structured",
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> AnalyzeAssemblyResult:
        """Analyze assembly interference or degrees of freedom (read-only), or edit assembly-level BOM properties (CoW)."""
        try:
            if action == "edit_bom":
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )
            else:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)

            req = AnalyzeAssemblyInput(
                action=action,
                occurrences_one=occurrences_one,
                occurrences_two=occurrences_two,
                include_subassemblies_as_single=include_subassemblies_as_single,
                bom_updates=bom_updates,
                bom_view_type=bom_view_type,
                file_path=validated_file,
                doc_name=doc_name,
                output_path=validated_output,
                in_place=in_place,
            )
        except SafetyError as exc:
            return exc.to_error_result()  # type: ignore[return-value]
        except ValidationError as exc:
            return validation_error_result(exc)  # type: ignore[return-value]

        await safe_report_progress(ctx, 0.2, 1.0, f"Running assembly '{req.action}'...")
        res = await dispatch_bridge(
            client,
            BridgeAction.ANALYZE_ASSEMBLY,
            req,
            AnalyzeAssemblyResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Assembly analysis complete.")
        return res  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # Tool 27: manage_assembly_views_and_import
    # ------------------------------------------------------------------

    @server.tool()
    async def manage_assembly_views_and_import(
        action: Literal["design_view", "positional_rep", "model_state", "import_cad"],
        sub_action: Literal["list", "create", "activate", "delete"] = "list",
        name: str | None = None,
        import_file_path: str | None = None,
        import_mode: Literal["anycad_reference", "convert_and_place"] = "convert_and_place",
        converted_output_dir: str | None = None,
        position_mm: list[float] | None = None,
        rotation_deg: list[float] | None = None,
        grounded: bool = False,
        file_path: str | None = None,
        doc_name: str | None = None,
        output_path: str | None = None,
        in_place: bool = False,
        ctx: Context | None = None,
    ) -> AssemblyViewAndImportResult:
        """Manage assembly Design Views, Positional Reps, Model States, or import external CAD into an Assembly (.iam)."""
        try:
            validated_import = validate_optional_path(import_file_path, settings)
            validated_conv_dir = validate_optional_path(converted_output_dir, settings)
            is_read_only = action != "import_cad" and sub_action == "list"
            if is_read_only:
                validated_file = validate_optional_path(file_path, settings)
                validated_output = validate_optional_path(output_path, settings)
            else:
                validated_file, validated_output = precheck_cow(
                    file_path, doc_name, output_path, in_place, settings
                )

            req = ManageAssemblyViewsAndImportInput(
                action=action,
                sub_action=sub_action,
                name=name,
                import_file_path=validated_import,
                import_mode=import_mode,
                converted_output_dir=validated_conv_dir,
                position_mm=position_mm,
                rotation_deg=rotation_deg,
                grounded=grounded,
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
            ctx, 0.2, 1.0, f"Executing assembly views/import '{req.action}'..."
        )
        res = await dispatch_bridge(
            client,
            BridgeAction.MANAGE_ASSEMBLY_VIEWS_AND_IMPORT,
            req,
            AssemblyViewAndImportResult,
            heavy=True,
        )
        await safe_report_progress(ctx, 1.0, 1.0, "Assembly views/import complete.")
        return res  # type: ignore[no-any-return]
