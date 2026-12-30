"""R4 Pydantic v2 schemas for drawing automation and sheet metal modeling/flat-pattern export."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from inventor_mcp.schemas.core import DrawingSheetInfo, EntitySelector

__all__ = [
    "AnnotateDrawingInput",
    "AnnotateDrawingResult",
    "CreateDrawingViewResult",
    "CreateDrawingViewsInput",
    "ManageDrawingSheetResult",
    "ManageDrawingSheetsInput",
    "ManageSheetMetalInput",
    "ManageSheetMetalResult",
]


def _reject_non_finite_floats(value: Any, field_name: str = "value") -> Any:
    """Recursively reject NaN / Inf / -Inf floats inside ``dict[str, Any]`` payloads."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} cannot contain NaN or Inf float values.")
        return value
    if isinstance(value, dict):
        for key, item in value.items():
            _reject_non_finite_floats(key, field_name=field_name)
            _reject_non_finite_floats(item, field_name=field_name)
        return value
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _reject_non_finite_floats(item, field_name=field_name)
        return value
    return value


# ---------------------------------------------------------------------------
# Tool 28: manage_drawing_sheets
# ---------------------------------------------------------------------------

class ManageDrawingSheetsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "list",
        "add",
        "activate",
        "delete",
        "populate_title_block",
        "configure_border",
    ]
    sheet_name: str | None = None
    sheet_index: int | None = Field(default=None, ge=1)
    size: Literal[
        "A0", "A1", "A2", "A3", "A4", "A", "B", "C", "D", "E", "F", "Custom"
    ] = "A3"
    orientation: Literal["landscape", "portrait"] = "landscape"
    width_mm: float | None = Field(default=None, gt=0.0)
    height_mm: float | None = Field(default=None, gt=0.0)
    border_name: str | None = None
    title_block_name: str | None = None
    prompt_texts: dict[str, str] | None = None
    iproperties: dict[str, Any] | None = None
    file_path: str | None = None
    doc_name: str | None = None
    output_path: str | None = None
    in_place: bool = False

    @field_validator("iproperties")
    @classmethod
    def _validate_iproperties_finite(
        cls, v: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return _reject_non_finite_floats(v, field_name="iproperties")


class ManageDrawingSheetResult(BaseModel):
    action: str
    active_sheet_name: str
    sheet_count: int
    sheets: list[DrawingSheetInfo] = Field(default_factory=list)
    updated_prompt_fields: list[str] = Field(default_factory=list)
    title_block_texts: list[str] = Field(default_factory=list)
    display_name: str = ""
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Tool 29: create_drawing_views
# ---------------------------------------------------------------------------

class CreateDrawingViewsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["base", "projected", "section", "detail", "break"]
    sheet_name: str | None = None
    model_file_path: str | None = None
    parent_view_name: str | None = None
    position_mm: list[float] | None = Field(default=None, min_length=2, max_length=2)
    direction: Literal[
        "top", "bottom", "left", "right", "iso_top_right", "iso_top_left"
    ] | None = None
    scale: float | None = Field(default=None, gt=0.0)
    orientation: Literal[
        "front",
        "back",
        "top",
        "bottom",
        "left",
        "right",
        "iso_top_right",
        "iso_top_left",
    ] = "front"
    view_style: Literal["hidden_line", "hidden_line_removed", "shaded"] = "hidden_line"
    model_state: str | None = None
    design_view: str | None = None
    section_line_points_mm: list[list[float]] | None = None
    section_full_depth: bool = True
    section_depth_mm: float | None = Field(default=None, gt=0.0)
    detail_circular: bool = True
    detail_center_mm: list[float] | None = Field(default=None, min_length=2, max_length=2)
    detail_radius_mm: float = Field(default=15.0, gt=0.0)
    detail_corner2_mm: list[float] | None = Field(default=None, min_length=2, max_length=2)
    break_orientation: Literal["horizontal", "vertical"] = "horizontal"
    break_start_mm: float | None = None
    break_end_mm: float | None = None
    break_gap_mm: float = Field(default=6.0, gt=0.0)
    view_label: str | None = None
    show_label: bool = True
    file_path: str | None = None
    doc_name: str | None = None
    output_path: str | None = None
    in_place: bool = False


class CreateDrawingViewResult(BaseModel):
    action: str
    sheet_name: str
    view_name: str
    view_type: str
    scale: float
    center_mm: list[float] = Field(default_factory=list)
    width_mm: float = 0.0
    height_mm: float = 0.0
    curve_count: int = 0
    display_name: str = ""
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Tool 30: annotate_drawing
# ---------------------------------------------------------------------------

class AnnotateDrawingInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "retrieve_dimensions",
        "add_dimension",
        "add_centerlines",
        "add_surface_texture",
        "add_gdt",
        "insert_parts_list",
        "auto_balloon",
    ]
    sheet_name: str | None = None
    view_name: str | None = None
    dimension_type: Literal["linear", "diameter", "radius", "angular"] = "linear"
    curve_indices: list[int] | None = None
    curve_query: dict[str, Any] | None = None
    text_origin_mm: list[float] | None = Field(default=None, min_length=2, max_length=2)
    centerline_mode: Literal["automated", "centermark_circles", "bisector"] = "automated"
    roughness_ra: str = "1.6"
    surface_type: Literal[
        "basic", "material_removal_required", "material_removal_prohibited"
    ] = "material_removal_required"
    point_mm: list[float] | None = Field(default=None, min_length=2, max_length=2)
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
    ] = "perpendicularity"
    gdt_tolerance: str = "0.05"
    gdt_diameter_zone: bool = False
    datum_a: str | None = "A"
    datum_b: str | None = None
    datum_c: str | None = None
    leader_points_mm: list[list[float]] | None = None
    parts_list_level: Literal["structured", "parts_only"] = "structured"
    position_mm: list[float] | None = Field(default=None, min_length=2, max_length=2)
    balloon_curve_indices: list[int] | None = None
    balloon_offset_mm: float = 15.0
    file_path: str | None = None
    doc_name: str | None = None
    output_path: str | None = None
    in_place: bool = False

    @field_validator("curve_query")
    @classmethod
    def _validate_curve_query_finite(
        cls, v: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        return _reject_non_finite_floats(v, field_name="curve_query")


class AnnotateDrawingResult(BaseModel):
    action: str
    sheet_name: str
    created_count: int = 0
    dimension_count: int = 0
    parts_list_rows_count: int = 0
    balloon_count: int = 0
    details: dict[str, Any] = Field(default_factory=dict)
    display_name: str = ""
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None


# ---------------------------------------------------------------------------
# Tool 31: manage_sheet_metal
# ---------------------------------------------------------------------------

class ManageSheetMetalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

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
    ]
    rule_name: str | None = None
    unfold_method_name: str | None = None
    k_factor: float | None = Field(default=None, gt=0.0, lt=1.0)
    thickness_mm: float | str | None = None
    bend_radius_mm: float | str | None = None
    sketch_name: str | None = None
    profile_index: int = Field(default=1, ge=1)
    edges: list[EntitySelector] | None = None
    height_mm: float | str | None = None
    angle_deg: float | str = 90.0
    flange_direction: Literal["positive", "negative"] = "positive"
    hem_type: Literal["single", "teardrop", "rolled", "double"] = "single"
    gap_mm: float | str = 1.0
    hem_length_mm: float | str = 6.0
    bend_line_sketch: str | None = None
    bend_edges: list[EntitySelector] | None = None
    cut_across_bend: bool = False
    through_all: bool = True
    cut_depth_mm: float | str | None = None
    punch_ide_path: str | None = None
    punch_angle_deg: float = 0.0
    points_mm: list[list[float]] | None = None
    export_format: Literal["dxf", "dwg"] = "dxf"
    export_output_path: str | None = None
    acad_version: str = "2018"
    file_path: str | None = None
    doc_name: str | None = None
    output_path: str | None = None
    in_place: bool = False


class ManageSheetMetalResult(BaseModel):
    action: str
    display_name: str
    is_sheet_metal: bool
    active_rule: str | None = None
    active_unfold_method: str | None = None
    k_factor: float | None = None
    thickness_mm: float | None = None
    available_rules: list[str] = Field(default_factory=list)
    available_unfold_methods: list[str] = Field(default_factory=list)
    has_flat_pattern: bool = False
    flat_pattern_extents_mm: dict[str, float] | None = None
    exported_path: str | None = None
    exported_sha256: str | None = None
    exported_size_bytes: int | None = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
