"""R3 Pydantic v2 schemas for assembly editing, relationships, analysis, and CAD import."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from inventor_mcp.schemas.core import EntitySelector, OccurrenceInfo, WorkerStatus

__all__ = [
    "AnalyzeAssemblyInput",
    "AnalyzeAssemblyResult",
    "AssemblyViewAndImportResult",
    "BomUpdateItem",
    "InterferenceInfo",
    "JointOriginSpec",
    "ManageAssemblyComponentResult",
    "ManageAssemblyComponentsInput",
    "ManageAssemblyRelationshipResult",
    "ManageAssemblyRelationshipsInput",
    "ManageAssemblyViewsAndImportInput",
    "OccurrenceDofInfo",
]


# ---------------------------------------------------------------------------
# Tool 24: manage_assembly_components
# ---------------------------------------------------------------------------

class ManageAssemblyComponentsInput(BaseModel):
    """Input schema for ``manage_assembly_components``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["place", "replace", "delete", "transform", "set_state"] = Field(
        description="Assembly component operation to perform."
    )
    component_path: str | None = Field(
        default=None,
        description="Path to .ipt/.iam component file for 'place' or 'replace'.",
    )
    occurrence_name: str | None = Field(
        default=None,
        description="Target occurrence name or nested path (e.g. 'SubAssy:1/Part1:1').",
    )
    position_mm: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Translation [x, y, z] in millimeters.",
    )
    rotation_deg: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Intrinsic XYZ Euler angles [rx, ry, rz] in degrees.",
    )
    relative: bool = Field(
        default=False,
        description="When True in 'transform', applies delta transform relative to current pose.",
    )
    replace_all: bool = Field(
        default=False,
        description="When True in 'replace', replaces all occurrences referencing the same component.",
    )
    grounded: bool | None = Field(
        default=None,
        description="Ground or unground the occurrence.",
    )
    suppressed: bool | None = Field(
        default=None,
        description="Suppress or unsuppress the occurrence.",
    )
    visible: bool | None = Field(
        default=None,
        description="Show or hide the occurrence.",
    )
    bom_structure: Literal[
        "default", "normal", "phantom", "reference", "purchased", "inseparable"
    ] | None = Field(
        default=None,
        description="Occurrence-level BOM structure override.",
    )
    skip_document_save: bool = Field(
        default=True,
        description="Skip saving referenced sub-documents when deleting or suppressing.",
    )
    file_path: str | None = Field(default=None, description="Optional target .iam path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .iam document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")


class ManageAssemblyComponentResult(BaseModel):
    """Result schema for ``manage_assembly_components``."""

    action: str
    occurrence_name: str | None = None
    occurrence_count: int = 0
    grounded: bool | None = None
    suppressed: bool | None = None
    visible: bool | None = None
    bom_structure: str | None = None
    position_mm: list[float] | None = None
    occurrences: list[OccurrenceInfo] = Field(default_factory=list)
    display_name: str = ""
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 25: manage_assembly_relationships
# ---------------------------------------------------------------------------

class JointOriginSpec(BaseModel):
    """Origin specification for an Assembly Joint."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    occurrence_name: str | None = Field(
        default=None,
        description="Occurrence name or nested path (overrides geometry.occurrence_name if set).",
    )
    geometry: EntitySelector = Field(
        description="EntitySelector identifying the face, edge, vertex, or work feature."
    )
    intent: Literal["center", "midpoint", "start", "end", "planar_center"] | None = Field(
        default=None,
        description="Optional PointIntentEnum hint for CreateGeometryIntent.",
    )
    origin_type: Literal["infer", "offset"] = Field(
        default="infer",
        description="Origin definition mode ('infer' or 'offset').",
    )
    x_offset_mm: float | str = Field(default=0.0, description="Optional X offset in mm.")
    y_offset_mm: float | str = Field(default=0.0, description="Optional Y offset in mm.")


class ManageAssemblyRelationshipsInput(BaseModel):
    """Input schema for ``manage_assembly_relationships``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "add_constraint",
        "edit_constraint",
        "delete_constraint",
        "add_joint",
        "delete_joint",
        "add_pattern",
        "mirror_components",
    ] = Field(description="Assembly relationship operation to perform.")
    constraint_type: Literal["mate", "flush", "angle", "tangent", "insert"] | None = Field(
        default=None,
        description="Constraint type for 'add_constraint'.",
    )
    entity_one: EntitySelector | None = Field(
        default=None,
        description="First geometry selector (with occurrence_name or assembly work feature).",
    )
    entity_two: EntitySelector | None = Field(
        default=None,
        description="Second geometry selector (with occurrence_name or assembly work feature).",
    )
    offset_mm: float | str | None = Field(
        default=None,
        description="Offset/distance for mate, flush, tangent, or insert constraints (mm or expression; defaults to 0.0 when adding).",
    )
    angle_deg: float | str | None = Field(
        default=None,
        description="Angle for angle constraints (deg or expression; defaults to 0.0 when adding).",
    )
    axes_opposed: bool = Field(
        default=True,
        description="For insert constraint: whether circular axes oppose.",
    )
    inside_tangency: bool = Field(
        default=True,
        description="For tangent constraint: inside vs outside tangency.",
    )
    angle_solution: Literal["directed", "undirected", "explicit_reference"] = Field(
        default="directed",
        description="Solution type for angle constraints.",
    )
    reference_vector_entity: EntitySelector | str | None = Field(
        default=None,
        description="Optional reference vector entity for explicit_reference angle constraint.",
    )
    constraint_name: str | None = Field(
        default=None,
        description="Constraint name for edit/delete or optional name when adding.",
    )
    suppressed: bool | None = Field(
        default=None,
        description="Optional suppression state for 'edit_constraint'.",
    )
    joint_type: Literal[
        "rigid", "rotational", "slider", "cylindrical", "planar", "ball"
    ] | None = Field(
        default=None,
        description="Joint type for 'add_joint'.",
    )
    origin_one: JointOriginSpec | dict[str, Any] | None = Field(
        default=None,
        description="First origin specification for 'add_joint'.",
    )
    origin_two: JointOriginSpec | dict[str, Any] | None = Field(
        default=None,
        description="Second origin specification for 'add_joint'.",
    )
    joint_name: str | None = Field(
        default=None,
        description="Joint name for 'delete_joint' or optional name when adding.",
    )
    flip_origin_direction: bool | None = Field(
        default=None,
        description="Optional origin direction flip for 'add_joint'.",
    )
    flip_alignment_direction: bool | None = Field(
        default=None,
        description="Optional alignment direction flip for 'add_joint'.",
    )
    pattern_type: Literal["rectangular", "circular"] | None = Field(
        default=None,
        description="Occurrence pattern type for 'add_pattern'.",
    )
    parent_occurrences: list[str] | None = Field(
        default=None,
        description="Occurrence names to pattern or mirror.",
    )
    axis_or_dir1: EntitySelector | str | None = Field(
        default=None,
        description="Column direction or circular axis (origin axis/plane name or EntitySelector).",
    )
    count1: int = Field(default=2, ge=1, description="Count along direction 1 or around axis.")
    spacing1_mm_or_deg: float | str = Field(
        default=10.0,
        description="Spacing in mm (rectangular) or angle step in deg (circular).",
    )
    dir1_natural: bool = Field(default=True, description="Use natural direction for dir1/axis.")
    dir2: EntitySelector | str | None = Field(
        default=None,
        description="Optional second direction for rectangular pattern.",
    )
    count2: int = Field(default=1, ge=1, description="Row count for rectangular pattern.")
    spacing2_mm: float | str = Field(default=0.0, description="Row spacing in mm.")
    dir2_natural: bool = Field(default=True, description="Use natural direction for dir2.")
    pattern_name: str | None = Field(default=None, description="Optional name for created pattern.")
    mirror_plane: EntitySelector | str | None = Field(
        default=None,
        description="Mirror plane ('XY', 'XZ', 'YZ', WorkPlane name, or planar EntitySelector).",
    )
    mirror_occurrences: list[str] | None = Field(
        default=None,
        description="Occurrences to mirror (falls back to parent_occurrences if omitted).",
    )
    mirror_mode: Literal["reuse_transformed", "create_mirrored_parts"] = Field(
        default="reuse_transformed",
        description="Mirror mode: place transformed reuse or generate derived mirrored .ipt parts.",
    )
    mirrored_output_dir: str | None = Field(
        default=None,
        description="Output directory for derived mirrored .ipt parts (defaults to assembly directory).",
    )
    file_path: str | None = Field(default=None, description="Optional target .iam path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .iam document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")

    @field_validator("origin_one", "origin_two", mode="before")
    @classmethod
    def _reject_non_finite_origin_values(cls, value: Any) -> Any:
        def _check(item: Any) -> None:
            if isinstance(item, float) and not math.isfinite(item):
                raise ValueError("Input should be a finite number")
            if isinstance(item, dict):
                for v in item.values():
                    _check(v)
            elif isinstance(item, (list, tuple)):
                for v in item:
                    _check(v)

        _check(value)
        return value


class ManageAssemblyRelationshipResult(BaseModel):
    """Result schema for ``manage_assembly_relationships``."""

    action: str
    relationship_name: str = ""
    health_status: str = "up_to_date"
    created_occurrences: list[str] = Field(default_factory=list)
    constraint_count: int = 0
    joint_count: int = 0
    display_name: str = ""
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 26: analyze_assembly
# ---------------------------------------------------------------------------

class BomUpdateItem(BaseModel):
    """Assembly-level BOM row/occurrence property update."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    occurrence_name_or_file: str = Field(
        ...,
        min_length=1,
        description="Occurrence name, part number, or referenced file path/filename to match.",
    )
    item_number: str | None = Field(default=None, description="New BOM ItemNumber.")
    bom_structure: Literal[
        "default", "normal", "phantom", "reference", "purchased", "inseparable"
    ] | None = Field(default=None, description="New assembly BOMStructure.")
    quantity_override: str | None = Field(
        default=None,
        description="Optional BOM quantity override string (sets TotalQuantityOverridden).",
    )


class AnalyzeAssemblyInput(BaseModel):
    """Input schema for ``analyze_assembly``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["interference", "dof", "edit_bom"] = Field(
        description="Assembly analysis or BOM editing action."
    )
    occurrences_one: list[str] | None = Field(
        default=None,
        description="First occurrence set (defaults to all active unsuppressed top-level occurrences).",
    )
    occurrences_two: list[str] | None = Field(
        default=None,
        description="Optional second occurrence set for interference comparison.",
    )
    include_subassemblies_as_single: bool = Field(
        default=True,
        description="Treat subassemblies as single units during interference/DOF analysis.",
    )
    bom_updates: list[BomUpdateItem] | None = Field(
        default=None,
        description="Assembly-level BOM row updates for action='edit_bom'.",
    )
    bom_view_type: Literal["structured", "parts_only"] = Field(
        default="structured",
        description="Target BOMView for action='edit_bom'.",
    )
    file_path: str | None = Field(default=None, description="Optional target .iam path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .iam document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")


class InterferenceInfo(BaseModel):
    """Single interference pair reported by ``AnalyzeInterference``."""

    index: int
    occurrence_one: str
    occurrence_two: str
    volume_mm3: float
    centroid_mm: list[float]


class OccurrenceDofInfo(BaseModel):
    """Degrees of freedom summary for a single assembly occurrence."""

    occurrence_name: str
    suppressed: bool = False
    grounded: bool = False
    translation_dof: int = 0
    rotation_dof: int = 0
    total_dof: int = 0
    translation_vectors: list[list[float]] = Field(default_factory=list)
    rotation_vectors: list[list[float]] = Field(default_factory=list)
    is_fully_constrained: bool = False


class AnalyzeAssemblyResult(BaseModel):
    """Result schema for ``analyze_assembly``."""

    action: str
    display_name: str
    interference_count: int = 0
    interferences: list[InterferenceInfo] = Field(default_factory=list)
    dof_summary: list[OccurrenceDofInfo] = Field(default_factory=list)
    fully_constrained_count: int = 0
    under_constrained_count: int = 0
    bom_updated_count: int = 0
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 27: manage_assembly_views_and_import
# ---------------------------------------------------------------------------

class ManageAssemblyViewsAndImportInput(BaseModel):
    """Input schema for ``manage_assembly_views_and_import``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["design_view", "positional_rep", "model_state", "import_cad"] = Field(
        description="Representation management or external CAD import action."
    )
    sub_action: Literal["list", "create", "activate", "delete"] = Field(
        default="list",
        description="Sub-action for design_view, positional_rep, or model_state.",
    )
    name: str | None = Field(
        default=None,
        description="Representation or model state name for create/activate/delete.",
    )
    import_file_path: str | None = Field(
        default=None,
        description="External CAD file path (.stp/.step, .igs/.iges, .sat, .x_t, .x_b) for 'import_cad'.",
    )
    import_mode: Literal["anycad_reference", "convert_and_place"] = Field(
        default="convert_and_place",
        description="Import mode: AnyCAD reference or convert to .ipt/.iam and place.",
    )
    converted_output_dir: str | None = Field(
        default=None,
        description="Directory for converted .ipt/.iam files (defaults to target assembly directory).",
    )
    position_mm: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Placement translation [x, y, z] in mm for 'import_cad'.",
    )
    rotation_deg: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Placement XYZ Euler rotation [rx, ry, rz] in degrees for 'import_cad'.",
    )
    grounded: bool = Field(
        default=False,
        description="Ground the imported occurrence after placement.",
    )
    file_path: str | None = Field(default=None, description="Optional target .iam path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .iam document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")


class AssemblyViewAndImportResult(BaseModel):
    """Result schema for ``manage_assembly_views_and_import``."""

    action: str
    sub_action: str = "list"
    items: list[str] = Field(default_factory=list)
    active_item: str | None = None
    imported_occurrence_name: str | None = None
    imported_file: str | None = None
    display_name: str = ""
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None
