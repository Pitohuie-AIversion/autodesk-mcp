"""R2 schemas for 2D/3D sketching, topology querying, work geometry, and 3D part modeling (M1)."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from inventor_mcp.schemas.core import BoundingBoxMm, EntitySelector, MassPropertiesSummary


def _reject_non_finite_floats(value: Any, field_name: str) -> Any:
    """Recursively reject NaN / Inf / -Inf floats inside arbitrary dict/list payloads."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must not contain non-finite float value {value!r}.")
        return value
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(k, float) and not math.isfinite(k):
                raise ValueError(f"{field_name} keys must be finite, got {k!r}.")
            _reject_non_finite_floats(v, f"{field_name}[{k!r}]")
        return value
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_non_finite_floats(item, f"{field_name}[{idx}]")
        return value
    return value

# ---------------------------------------------------------------------------
# Tool 19: query_topology
# ---------------------------------------------------------------------------


class QueryTopologyInput(BaseModel):
    """Input schema for ``query_topology``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    target: Literal["faces", "edges", "bodies"] = Field(
        default="faces",
        description="Topology collection to query.",
    )
    occurrence_name: str | None = Field(
        default=None,
        description="Optional assembly occurrence path (e.g. 'Part1:1' or 'SubAssy:1/Part1:1').",
    )
    body_index: int | None = Field(
        default=None,
        ge=1,
        description="Optional 1-based SurfaceBody index filter.",
    )
    geometry_type: str | None = Field(
        default=None,
        description="Geometry type filter (e.g. 'planar', 'cylindrical', 'line', 'circle', 'arc').",
    )
    normal: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Target unit normal or axis direction [nx, ny, nz].",
    )
    normal_tolerance_deg: float = Field(
        default=5.0,
        ge=0.0,
        le=180.0,
        description="Angular tolerance in degrees when matching normal/axis.",
    )
    match_antiparallel: bool = Field(
        default=False,
        description="When True, match vectors opposite to 'normal' as well.",
    )
    near_point_mm: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Reference point [x, y, z] in mm for proximity filtering and sorting.",
    )
    max_distance_mm: float | None = Field(
        default=None,
        ge=0.0,
        description="Maximum distance in mm from near_point_mm.",
    )
    bbox_min_mm: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Minimum [x, y, z] mm bounds filter.",
    )
    bbox_max_mm: list[float] | None = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Maximum [x, y, z] mm bounds filter.",
    )
    min_area_mm2: float | None = Field(default=None, ge=0.0, description="Minimum face area in mm^2.")
    max_area_mm2: float | None = Field(default=None, ge=0.0, description="Maximum face area in mm^2.")
    min_length_mm: float | None = Field(default=None, ge=0.0, description="Minimum edge length in mm.")
    max_length_mm: float | None = Field(default=None, ge=0.0, description="Maximum edge length in mm.")
    convexity: Literal["all", "convex", "concave"] = Field(
        default="all",
        description="Filter edges by convexity.",
    )
    adjacent_to_face_index: int | None = Field(
        default=None,
        ge=1,
        description="Filter edges belonging to the specified 1-based face index.",
    )
    max_results: int = Field(
        default=100,
        ge=1,
        le=2000,
        description="Maximum matched entities to return.",
    )
    file_path: str | None = Field(default=None, description="Optional target .ipt/.iam path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")


class TopologyEntityInfo(BaseModel):
    """Normalized metadata and selector for a queried face, edge, or body."""

    index: int
    body_index: int = 1
    transient_key: int | None = None
    reference_key: str | None = None
    geometry_type: str = "unknown"
    area_mm2: float | None = None
    length_mm: float | None = None
    volume_mm3: float | None = None
    normal: list[float] | None = None
    axis: list[float] | None = None
    centroid_mm: list[float] | None = None
    midpoint_mm: list[float] | None = None
    start_mm: list[float] | None = None
    end_mm: list[float] | None = None
    radius_mm: float | None = None
    convexity: str | None = None
    face_count: int | None = None
    edge_count: int | None = None
    bounding_box_mm: BoundingBoxMm | None = None
    occurrence_name: str | None = None
    selector: EntitySelector


class QueryTopologyResult(BaseModel):
    """Result schema for ``query_topology``."""

    display_name: str
    target: str
    total_scanned: int = 0
    matched_count: int = 0
    truncated: bool = False
    items: list[TopologyEntityInfo] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Tool 20: manage_sketch
# ---------------------------------------------------------------------------


class SketchEntityRef(BaseModel):
    """Reference to a 1-based SketchEntity/SketchEntity3D or one of its key points."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    index: int = Field(..., ge=1, description="1-based index in SketchEntities / SketchEntities3D.")
    sub_point: Literal["start", "end", "center", "mid"] | None = Field(
        default=None,
        description="Optional sub-point on the entity (e.g. StartSketchPoint, EndSketchPoint, CenterSketchPoint, or midpoint).",
    )


class SketchEntitySpec(BaseModel):
    """Specification for adding a 2D or 3D sketch entity."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    type: Literal[
        "line",
        "rectangle",
        "circle",
        "arc_center",
        "arc_three_point",
        "spline",
        "polygon",
        "slot",
        "point",
        "project_entity",
        "line_3d",
        "spline_3d",
        "point_3d",
        "helical_curve",
        "include_entity",
    ]
    construction: bool = False

    # Common 2D / 3D coordinate inputs (mm)
    start_mm: list[float] | None = None
    end_mm: list[float] | None = None
    mid_mm: list[float] | None = None
    p1_mm: list[float] | None = None
    p2_mm: list[float] | None = None
    center_mm: list[float] | None = None
    point_mm: list[float] | None = None
    points_mm: list[list[float]] | None = None

    # Circle / Arc / Polygon / Slot parameters
    diameter_mm: float | str | None = None
    radius_mm: float | str | None = None
    circumradius_mm: float | str | None = None
    sweep_deg: float | str | None = None
    counter_clockwise: bool = True
    sides: int | None = Field(default=None, ge=3, le=100)
    inscribed: bool = True
    width_mm: float | str | None = None

    # Helical curve parameters
    shape_type: Literal[
        "pitch_and_revolution",
        "pitch_and_height",
        "revolution_and_height",
        "spiral",
    ] = "pitch_and_revolution"
    axis_start_mm: list[float] | None = None
    axis_end_mm: list[float] | None = None
    start_point_mm: list[float] | None = None
    pitch_mm: float | str | None = None
    revolution_count: float | None = Field(default=None, gt=0.0)
    height_mm: float | str | None = None
    clockwise: bool = True

    # Projection / Include target
    target: EntitySelector | None = None


class SketchConstraintSpec(BaseModel):
    """Specification for adding a 2D or 3D geometric constraint."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    type: Literal[
        "coincident",
        "collinear",
        "concentric",
        "equal_length",
        "equal_radius",
        "equal",
        "ground",
        "horizontal",
        "midpoint",
        "parallel",
        "perpendicular",
        "smooth",
        "symmetry",
        "tangent",
        "vertical",
    ]
    entity_one: SketchEntityRef
    entity_two: SketchEntityRef | None = None
    symmetry_axis: SketchEntityRef | None = None
    proximity_point_mm: list[float] | None = None


class SketchDimensionSpec(BaseModel):
    """Specification for adding a 2D or 3D parametric dimension constraint."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    type: Literal[
        "two_point_distance",
        "diameter",
        "radius",
        "two_line_angle",
        "three_point_angle",
        "arc_length",
        "offset",
        "point_distance",
        "line_length",
    ]
    entity_one: SketchEntityRef
    entity_two: SketchEntityRef | None = None
    entity_three: SketchEntityRef | None = None
    orientation: Literal["aligned", "horizontal", "vertical"] = "aligned"
    text_pos_mm: list[float] | None = None
    driven: bool = False
    linear_diameter: bool = False
    parameter_name: str | None = None
    value_or_expression: float | str | None = None


class SketchEntityInfo(BaseModel):
    """Summary of an entity inside a 2D or 3D sketch (1-based index)."""

    index: int
    type: str
    construction: bool = False
    start_mm: list[float] | None = None
    end_mm: list[float] | None = None
    center_mm: list[float] | None = None
    point_mm: list[float] | None = None
    radius_mm: float | None = None
    length_mm: float | None = None


class SketchDimensionInfo(BaseModel):
    """Summary of a created dimension constraint."""

    type: str
    parameter_name: str
    expression: str
    value: float | str | bool | None = None
    units: str = ""
    driven: bool = False


class ManageSketchInput(BaseModel):
    """Input schema for ``manage_sketch``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "create_2d",
        "create_3d",
        "add_geometry",
        "add_constraints",
        "add_dimensions",
        "solve_and_inspect",
        "delete_sketch",
    ]
    sketch_name: str | None = Field(default=None, description="Target or new sketch name.")
    plane_or_face: EntitySelector | str | None = Field(
        default=None,
        description="For create_2d: 'XY', 'XZ', 'YZ', WorkPlane name, or planar EntitySelector.",
    )
    entities: list[SketchEntitySpec] = Field(
        default_factory=list,
        description="Entities to create when action='add_geometry'.",
    )
    constraints: list[SketchConstraintSpec] = Field(
        default_factory=list,
        description="Geometric constraints to add when action='add_constraints'.",
    )
    dimensions: list[SketchDimensionSpec] = Field(
        default_factory=list,
        description="Dimension constraints to add when action='add_dimensions'.",
    )
    file_path: str | None = Field(default=None, description="Optional target .ipt path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .ipt document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")


class ManageSketchResult(BaseModel):
    """Result schema for ``manage_sketch``."""

    action: str
    sketch_name: str
    is_3d: bool = False
    constraint_status: str = "unknown"
    profile_count: int = 0
    entity_count: int = 0
    entities: list[SketchEntityInfo] = Field(default_factory=list)
    created_entity_indices: list[list[int]] = Field(default_factory=list)
    created_constraints: list[str] = Field(default_factory=list)
    created_dimensions: list[SketchDimensionInfo] = Field(default_factory=list)
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Tool 21: manage_work_geometry
# ---------------------------------------------------------------------------


class WorkGeometryItem(BaseModel):
    """Metadata summary for a WorkPlane, WorkAxis, or WorkPoint."""

    name: str
    kind: Literal["work_plane", "work_axis", "work_point"]
    index: int
    construction: bool = False
    is_origin: bool = False
    point_mm: list[float] | None = None
    normal: list[float] | None = None
    axis: list[float] | None = None


class ManageWorkGeometryInput(BaseModel):
    """Input schema for ``manage_work_geometry``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["list", "create_plane", "create_axis", "create_point", "delete"]
    method: str | None = Field(
        default=None,
        description="Creation method (e.g. 'offset', 'angle', 'three_points', 'midplane', 'two_points', 'coordinates', 'midpoint', 'centroid').",
    )
    name: str | None = Field(default=None, description="Target or new work feature name.")
    kind: Literal["work_plane", "work_axis", "work_point"] | None = Field(
        default=None,
        description="Optional kind disambiguator when deleting by name.",
    )
    construction: bool = Field(default=False, description="Create as construction work feature.")
    retain_dependents: bool = Field(
        default=False,
        description="For delete: retain dependent features/sketches.",
    )
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Method-specific parameters accepting EntitySelector, origin names, or mm/deg values.",
    )
    file_path: str | None = Field(default=None, description="Optional target .ipt/.iam path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")

    @field_validator("params")
    @classmethod
    def _validate_params_finite(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _reject_non_finite_floats(value, "params")


class ManageWorkGeometryResult(BaseModel):
    """Result schema for ``manage_work_geometry``."""

    action: str
    kind: str | None = None
    name: str | None = None
    work_planes: list[WorkGeometryItem] = Field(default_factory=list)
    work_axes: list[WorkGeometryItem] = Field(default_factory=list)
    work_points: list[WorkGeometryItem] = Field(default_factory=list)
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Tool 22: create_advanced_part_feature
# ---------------------------------------------------------------------------


class CreateAdvancedPartFeatureInput(BaseModel):
    """Input schema for ``create_advanced_part_feature``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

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
    ]
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Operation-specific parameters (lengths in mm, angles in deg, EntitySelectors).",
    )
    feature_name: str | None = Field(default=None, description="Optional name to assign to the created feature.")
    file_path: str | None = Field(default=None, description="Optional target .ipt path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .ipt document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")

    @field_validator("params")
    @classmethod
    def _validate_params_finite(cls, value: dict[str, Any]) -> dict[str, Any]:
        return _reject_non_finite_floats(value, "params")


class AdvancedPartFeatureResult(BaseModel):
    """Result schema for ``create_advanced_part_feature``."""

    operation: str
    feature_name: str
    health_status: str
    solid_bodies_count: int = 0
    unhealthy_features: list[str] = Field(default_factory=list)
    mass_properties: MassPropertiesSummary | None = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Tool 23: manage_part_features_and_states
# ---------------------------------------------------------------------------


class ManagePartFeaturesAndStatesInput(BaseModel):
    """Input schema for ``manage_part_features_and_states``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "edit_feature",
        "delete_feature",
        "set_appearance",
        "list_model_states",
        "create_model_state",
        "activate_model_state",
        "delete_model_state",
        "copy_model_state",
    ]
    feature_name: str | None = Field(default=None, description="Target feature name for edit/delete.")
    feature_updates: dict[str, Any] | None = Field(
        default=None,
        description="Edits for edit_feature (new_name, suppressed, distance_mm, angle_deg, thickness_mm, radius_mm, parameter_updates).",
    )
    retain_consumed_sketches: bool = Field(
        default=False,
        description="For delete_feature: retain consumed sketches.",
    )
    retain_dependent_features: bool = Field(
        default=False,
        description="For delete_feature: retain dependent features and sketches.",
    )
    appearance_name: str | None = Field(
        default=None,
        description="Appearance asset name/display name for set_appearance.",
    )
    appearance_target: Literal["document", "body", "faces"] = Field(
        default="document",
        description="Target scope for set_appearance.",
    )
    body_index: int = Field(default=1, ge=1, description="1-based SurfaceBody index for body appearance.")
    faces: list[EntitySelector] | None = Field(
        default=None,
        description="Face selectors when appearance_target='faces'.",
    )
    model_state_name: str | None = Field(default=None, description="Model state name.")
    new_model_state_name: str | None = Field(
        default=None,
        description="New name for copy_model_state.",
    )
    file_path: str | None = Field(default=None, description="Optional target .ipt path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .ipt document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")

    @field_validator("feature_updates")
    @classmethod
    def _validate_feature_updates_finite(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        return _reject_non_finite_floats(value, "feature_updates")


class ManagePartStateResult(BaseModel):
    """Result schema for ``manage_part_features_and_states``."""

    action: str
    display_name: str
    feature_name: str | None = None
    model_states: list[str] = Field(default_factory=list)
    active_model_state: str | None = None
    appearance_applied: str | None = None
    unhealthy_features: list[str] = Field(default_factory=list)
    mass_properties: MassPropertiesSummary | None = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


__all__ = [
    "AdvancedPartFeatureResult",
    "CreateAdvancedPartFeatureInput",
    "ManagePartFeaturesAndStatesInput",
    "ManagePartStateResult",
    "ManageSketchInput",
    "ManageSketchResult",
    "ManageWorkGeometryInput",
    "ManageWorkGeometryResult",
    "QueryTopologyInput",
    "QueryTopologyResult",
    "SketchConstraintSpec",
    "SketchDimensionInfo",
    "SketchDimensionSpec",
    "SketchEntityInfo",
    "SketchEntityRef",
    "SketchEntitySpec",
    "TopologyEntityInfo",
    "WorkGeometryItem",
]
