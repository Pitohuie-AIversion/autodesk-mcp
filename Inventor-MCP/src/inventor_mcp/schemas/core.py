"""Pydantic v2 schemas and structured MCP error taxonomy for Autodesk Inventor 2025."""

from __future__ import annotations

import json
import math
from enum import StrEnum
from typing import Any, Literal

import mcp.types as mcp_types
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator


def reject_non_finite_floats(value: Any, field_name: str = "value") -> Any:
    """Recursively reject ``NaN``, ``Inf``, and ``-Inf`` floats inside nested values."""
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{field_name} must not contain non-finite float ({value!r}).")
        return value
    if isinstance(value, dict):
        for k, v in value.items():
            reject_non_finite_floats(k, f"{field_name}.key")
            reject_non_finite_floats(v, f"{field_name}[{k!r}]")
        return value
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            reject_non_finite_floats(item, f"{field_name}[{idx}]")
        return value
    return value


# ---------------------------------------------------------------------------
# Error Taxonomy & Wire Contract
# ---------------------------------------------------------------------------

class ErrorCode(StrEnum):
    """Canonical MCP error codes returned in ``CallToolResult.structuredContent``."""

    INVENTOR_UNAVAILABLE = "INVENTOR_UNAVAILABLE"
    MODEL_NOT_FOUND = "MODEL_NOT_FOUND"
    DOCUMENT_NOT_OPEN = "DOCUMENT_NOT_OPEN"
    UNSUPPORTED_DOCUMENT_TYPE = "UNSUPPORTED_DOCUMENT_TYPE"
    COW_VIOLATION = "COW_VIOLATION"
    PATH_OUTSIDE_ALLOWED_ROOTS = "PATH_OUTSIDE_ALLOWED_ROOTS"
    NODE_NOT_FOUND = "NODE_NOT_FOUND"
    INVALID_PARAMETER = "INVALID_PARAMETER"
    REBUILD_FAILED = "REBUILD_FAILED"
    EXPORT_FAILED = "EXPORT_FAILED"
    TIMEOUT_EXCEEDED = "TIMEOUT_EXCEEDED"
    COM_ERROR = "COM_ERROR"


DEFAULT_RECOVERY_HINTS: dict[ErrorCode, str] = {
    ErrorCode.INVENTOR_UNAVAILABLE: (
        r"Check C:\Program Files\Autodesk\Inventor 2025\Bin\Inventor.exe and license status via inspect_environment"
    ),
    ErrorCode.MODEL_NOT_FOUND: (
        "Verify absolute file path or create a document with create_document"
    ),
    ErrorCode.DOCUMENT_NOT_OPEN: (
        "Call list_open_documents or pass file_path"
    ),
    ErrorCode.UNSUPPORTED_DOCUMENT_TYPE: (
        "Check document_type via inspect_model"
    ),
    ErrorCode.COW_VIOLATION: (
        "Specify a distinct output_path or explicitly set in_place=True on a working copy"
    ),
    ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS: (
        "Move target path inside allowed workspace roots configured in INVENTOR_MCP_ALLOWED_ROOTS"
    ),
    ErrorCode.NODE_NOT_FOUND: (
        "Run inspect_model / get_parameters / get_iproperties first"
    ),
    ErrorCode.INVALID_PARAMETER: (
        "Check units and expression syntax (e.g., '25 mm', '45 deg')"
    ),
    ErrorCode.REBUILD_FAILED: (
        "Inspect unhealthy_features in details and revert/adjust dimensions"
    ),
    ErrorCode.EXPORT_FAILED: (
        "Verify target format compatibility with document type via inspect_environment"
    ),
    ErrorCode.TIMEOUT_EXCEEDED: (
        "Retry with simpler geometry or larger timeout_s, or reconnect via manage_session"
    ),
    ErrorCode.COM_ERROR: (
        "Inspect details.hresult and details.com_message"
    ),
}


class ToolErrorPayload(BaseModel):
    """Structured error object serialized to MCP ``TextContent`` and ``structuredContent``."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    status: Literal["ERROR"] = "ERROR"
    code: ErrorCode
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    recovery_hint: str | None = None


def make_error_result(
    code: ErrorCode | str,
    message: str,
    details: dict[str, Any] | None = None,
    recovery_hint: str | None = None,
) -> mcp_types.CallToolResult:
    """Build an MCP ``CallToolResult(isError=True)`` with UTF-8 JSON and structuredContent."""
    err_code = code if isinstance(code, ErrorCode) else ErrorCode(str(code))
    hint = recovery_hint if recovery_hint is not None else DEFAULT_RECOVERY_HINTS.get(err_code)
    payload = ToolErrorPayload(
        code=err_code,
        message=message,
        details=details or {},
        recovery_hint=hint,
    )
    payload_dict = payload.model_dump(mode="json")
    return mcp_types.CallToolResult(
        is_error=True,
        content=[
            mcp_types.TextContent(
                type="text",
                text=json.dumps(payload_dict, ensure_ascii=False),
            )
        ],
        structured_content=payload_dict,
    )


# ---------------------------------------------------------------------------
# Unified Topology & Entity Selector Contract (R2-R5)
# ---------------------------------------------------------------------------

class EntitySelector(BaseModel):
    """Unified selector for Part/Assembly/Drawing entities across modeling, constraints, and annotations."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    kind: Literal[
        "face",
        "edge",
        "vertex",
        "work_plane",
        "work_axis",
        "work_point",
        "sketch_entity",
        "sketch_profile",
        "occurrence_entity",
        "drawing_curve",
    ]
    # Direct selection mechanisms (evaluated in priority order):
    reference_key: str | None = None
    transient_key: int | None = None
    index: int | None = None
    body_index: int = 1
    name: str | None = None
    # Geometric fallback criteria:
    geometry_type: str | None = None
    normal: list[float] | None = None
    normal_tolerance_deg: float = 5.0
    near_point_mm: list[float] | None = None
    max_distance_mm: float = 10.0
    min_area_mm2: float | None = None
    max_area_mm2: float | None = None
    min_length_mm: float | None = None
    max_length_mm: float | None = None
    # Assembly proxy context:
    occurrence_name: str | None = None
    # Drawing view context:
    view_name: str | None = None
    # Sketch entity context:
    sketch_name: str | None = None


# ---------------------------------------------------------------------------
# Shared Submodels
# ---------------------------------------------------------------------------

class WorkerStatus(BaseModel):
    """Status of the persistent COM STA worker and attached/owned Inventor instance."""

    status: Literal["not_started", "ready"] = Field(
        description="Whether the COM STA worker currently has a ready Inventor instance."
    )
    mode: Literal["attach_or_launch", "isolated"] = Field(
        description="Session attachment/launch mode."
    )
    owned_process: bool = Field(
        default=False,
        description="True only if this worker launched and owns the Inventor.exe PID.",
    )
    pid: int | None = Field(
        default=None,
        description="OS process ID of the connected Inventor.exe instance, if connected.",
    )


class VersionInfo(BaseModel):
    display: str = Field(description="Human-readable release year, e.g. '2025'.")
    product_version: str | None = Field(default=None, description="Full version string.")
    major: int = Field(description="Major Inventor version number (29 for Inventor 2025).")
    minor: int = Field(default=0, description="Minor version number.")
    build: int = Field(default=0, description="Build identifier.")
    registry_version: str | None = Field(
        default=None, description="Inventor registry version key name."
    )


class TranslatorInfo(BaseModel):
    name: str = Field(description="Add-in display name.")
    format: str | None = Field(default=None, description="Canonical export format key.")
    client_id: str = Field(description="Locale-independent TranslatorAddIn ClientId GUID.")
    extensions: list[str] = Field(default_factory=list, description="Supported file extensions.")
    activated: bool = Field(default=False, description="Whether the add-in is activated in COM.")


class OpenDocumentInfo(BaseModel):
    full_file_name: str = Field(description="Full path on disk, or empty string if unsaved.")
    display_name: str = Field(description="Inventor display name of the open document.")
    document_type: str = Field(description="Normalized document type (part, assembly, drawing, etc.).")
    dirty: bool = Field(description="True if the document has unsaved in-memory changes.")
    is_active: bool = Field(description="True if this document is currently ActiveDocument.")


class BoundingBoxMm(BaseModel):
    min_xyz: list[float] = Field(description="[min_x, min_y, min_z] in millimeters.")
    max_xyz: list[float] = Field(description="[max_x, max_y, max_z] in millimeters.")
    size_xyz: list[float] = Field(description="[dx, dy, dz] extents in millimeters.")


class PartFeatureInfo(BaseModel):
    name: str
    type: str
    suppressed: bool = False
    health_status: str = "up_to_date"


class SketchInfo(BaseModel):
    name: str
    profile_count: int = 0
    constraint_status: str = "unknown"
    entity_count: int = 0


class OccurrenceInfo(BaseModel):
    name: str
    definition_file: str = ""
    document_type: str = "unknown"
    suppressed: bool = False
    grounded: bool = False
    bom_structure: str = "normal"
    children: list[OccurrenceInfo] = Field(default_factory=list)


class DrawingViewInfo(BaseModel):
    name: str
    view_type: str
    scale: float | None = None
    referenced_file: str = ""


class DrawingSheetInfo(BaseModel):
    name: str
    size: str
    width_mm: float
    height_mm: float
    views: list[DrawingViewInfo] = Field(default_factory=list)
    parts_lists_count: int = 0
    balloons_count: int = 0
    dimensions_count: int = 0


class ParameterInfo(BaseModel):
    name: str
    expression: str
    value: float | str | bool | None = None
    units: str = ""
    parameter_type: str = "model"
    comment: str = ""
    is_driven: bool = False
    health_status: str = "up_to_date"


class ParameterUpdate(BaseModel):
    """Single parametric update specification."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    name: str = Field(..., min_length=1, description="Target parameter name (e.g. 'd0', 'width').")
    expression: str = Field(
        ...,
        min_length=1,
        description="Inventor expression or value with units (e.g. '50 mm', 'd0 * 2', '45 deg').",
    )
    units: str | None = Field(
        default=None,
        description="Explicit units when creating a new parameter (defaults to expression units or document length units).",
    )
    comment: str | None = Field(
        default=None,
        description="Optional parameter comment to set or update.",
    )


class UpdatedParameterInfo(BaseModel):
    name: str
    old_expression: str | None = None
    new_expression: str
    old_value: float | str | bool | None = None
    new_value: float | str | bool | None = None
    units: str = ""
    created: bool = False


class MassPropertiesSummary(BaseModel):
    mass_kg: float
    volume_cm3: float
    volume_mm3: float
    surface_area_cm2: float
    surface_area_mm2: float
    density_g_cm3: float
    center_of_mass_mm: list[float]
    principal_moments_kg_mm2: list[float]
    material_name: str = ""


class BomRow(BaseModel):
    item_number: str = ""
    part_number: str = ""
    description: str = ""
    material: str = ""
    quantity: float | int = 0
    bom_structure: str = "normal"
    file_path: str = ""
    children: list[BomRow] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# 5.1 Session & Environment Tool Schemas
# ---------------------------------------------------------------------------

class InspectEnvironmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    include_translators: bool = Field(
        default=True,
        description="Include discovered TranslatorAddIn metadata.",
    )
    include_templates: bool = Field(
        default=True,
        description="Include discovered Inventor template file mappings.",
    )
    launch_if_needed: bool = Field(
        default=False,
        description="If True, connect/launch Inventor COM before inspecting; otherwise probe registry/filesystem without starting COM if not yet running.",
    )


class InspectEnvironmentResult(BaseModel):
    installed: bool
    bin_dir: str
    inventor_exe_exists: bool
    product_name: str = "Autodesk Inventor Professional 2025"
    version: VersionInfo
    locale: str | None = None
    templates_path: str | None = None
    templates: dict[str, str] = Field(default_factory=dict)
    active_project: str | None = None
    worker_status: WorkerStatus
    translators: list[TranslatorInfo] = Field(default_factory=list)


class ManageSessionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["status", "connect", "close_worker"] = Field(
        description="Session action: 'status' (no launch), 'connect' (attach or launch), or 'close_worker' (clean teardown)."
    )
    mode: Literal["attach_or_launch", "isolated"] = Field(
        default="attach_or_launch",
        description="Connection mode when action='connect'. 'isolated' launches an owned hidden instance without touching any user GUI session.",
    )
    visible: bool = Field(
        default=False,
        description="Window visibility for worker-owned Inventor instances (ignored on unowned attached GUI sessions).",
    )
    silent: bool = Field(
        default=True,
        description="Sets SilentOperation on worker-owned Inventor instances to suppress interactive dialogs.",
    )


class ManageSessionResult(BaseModel):
    action: str
    worker_status: WorkerStatus
    open_document_count: int = 0
    message: str = ""


# ---------------------------------------------------------------------------
# 5.2 Document Lifecycle Tool Schemas
# ---------------------------------------------------------------------------

class ListOpenDocumentsInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ListOpenDocumentsResult(BaseModel):
    documents: list[OpenDocumentInfo] = Field(default_factory=list)
    count: int = 0


class CreateDocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    doc_type: Literal["part", "assembly", "drawing", "sheet_metal", "presentation"] = Field(
        description="Type of Inventor document to create."
    )
    template: str | None = Field(
        default=None,
        description="Optional template path or filename relative to Inventor TemplatesPath (defaults to locale metric template).",
    )
    output_path: str | None = Field(
        default=None,
        description="Optional target path to immediately save the newly created document.",
    )
    visible: bool = Field(
        default=False,
        description="Open document visibly in Inventor UI.",
    )


class CreateDocumentResult(BaseModel):
    display_name: str
    full_file_name: str = ""
    file_path: str | None = None
    document_type: str
    units: str = "mm"
    template_used: str
    sha256: str | None = None
    saved_to_disk: bool = False


class OpenDocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str = Field(
        ...,
        min_length=1,
        description="Path to an existing .ipt, .iam, .idw, .dwg, or .ipn file on disk.",
    )
    visible: bool = Field(default=False, description="Open document visibly.")
    read_only: bool = Field(
        default=False,
        description="Track document as read-only so in-place saves are refused unless output_path is given.",
    )


class OpenDocumentResult(BaseModel):
    display_name: str
    full_file_name: str
    document_type: str
    units: str = ""
    sha256: str
    read_only: bool = False


class SaveDocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str | None = Field(
        default=None,
        description="Optional path of an open document to locate by full path.",
    )
    doc_name: str | None = Field(
        default=None,
        description="Optional display name or full path of an open document (defaults to ActiveDocument).",
    )
    output_path: str | None = Field(
        default=None,
        description="Optional target path for SaveAs / SaveCopyAs.",
    )
    save_copy_as: bool = Field(
        default=False,
        description="When True with output_path, saves a copy on disk without renaming the open document in memory.",
    )


class SaveDocumentResult(BaseModel):
    saved_path: str
    display_name: str
    sha256: str
    size_bytes: int
    save_copy_as: bool = False


class CloseDocumentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    doc_name: str | None = Field(
        default=None,
        description="Display name or full path of open document to close (defaults to ActiveDocument unless close_all=True).",
    )
    close_all: bool = Field(
        default=False,
        description="Close all open documents in the session.",
    )
    save_changes: bool = Field(
        default=False,
        description="If False (default), closes with SkipSave=True.",
    )


class CloseDocumentResult(BaseModel):
    closed_documents: list[str] = Field(default_factory=list)
    closed_count: int = 0


# ---------------------------------------------------------------------------
# 5.3 Inspection & Introspection Tool Schemas (Strictly Read-Only)
# ---------------------------------------------------------------------------

class InspectModelInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str | None = Field(
        default=None,
        description="Path to .ipt/.iam/.idw/.dwg/.ipn on disk (temporarily opened read-only and closed after inspection if not already open).",
    )
    doc_name: str | None = Field(
        default=None,
        description="Open document display name or full path (defaults to ActiveDocument when both file_path and doc_name are omitted).",
    )
    max_depth: int = Field(
        default=3,
        ge=1,
        le=20,
        description="Maximum assembly occurrence hierarchy depth to traverse.",
    )
    max_items: int = Field(
        default=200,
        ge=1,
        le=5000,
        description="Maximum total items returned before truncation.",
    )
    include_sketches: bool = Field(default=True, description="Include 2D sketches for part documents.")
    include_work_features: bool = Field(
        default=True, description="Include work planes, work axes, and work points."
    )
    include_constraints: bool = Field(
        default=False, description="Include assembly constraints when inspecting an .iam."
    )


class InspectModelResult(BaseModel):
    display_name: str
    full_file_name: str = ""
    document_type: str
    units: str = ""
    bounding_box_mm: BoundingBoxMm | None = None
    solid_bodies_count: int = 0
    is_sheet_metal: bool = False
    has_flat_pattern: bool = False
    part_features: list[PartFeatureInfo] = Field(default_factory=list)
    unhealthy_features: list[str] = Field(default_factory=list)
    sketches: list[SketchInfo] = Field(default_factory=list)
    work_planes: list[str] = Field(default_factory=list)
    work_axes: list[str] = Field(default_factory=list)
    work_points: list[str] = Field(default_factory=list)
    occurrences: list[OccurrenceInfo] = Field(default_factory=list)
    constraints: list[dict[str, Any]] = Field(default_factory=list)
    sheets: list[DrawingSheetInfo] = Field(default_factory=list)
    publications: list[dict[str, Any]] = Field(default_factory=list)
    total_count: int = 0
    truncated: bool = False


class GetParametersInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str | None = Field(default=None, description="Optional document path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    filter_type: Literal["all", "model", "user", "reference"] = Field(
        default="all",
        description="Filter parameters by category.",
    )
    name_pattern: str | None = Field(
        default=None,
        description="Optional case-insensitive substring or glob pattern to filter parameter names.",
    )


class GetParametersResult(BaseModel):
    display_name: str
    document_type: str
    units: str = ""
    parameters: list[ParameterInfo] = Field(default_factory=list)
    count: int = 0


class GetIPropertiesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str | None = Field(default=None, description="Optional document path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")


class GetIPropertiesResult(BaseModel):
    display_name: str
    document_type: str
    summary: dict[str, Any] = Field(default_factory=dict)
    document_summary: dict[str, Any] = Field(default_factory=dict)
    design_tracking: dict[str, Any] = Field(default_factory=dict)
    custom: dict[str, Any] = Field(default_factory=dict)


class GetMassPropertiesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str | None = Field(default=None, description="Optional part/assembly path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")


class GetMassPropertiesResult(BaseModel):
    display_name: str
    document_type: str
    mass_kg: float
    volume_cm3: float
    volume_mm3: float
    surface_area_cm2: float
    surface_area_mm2: float
    density_g_cm3: float
    center_of_mass_mm: list[float]
    principal_moments_kg_mm2: list[float]
    material_name: str = ""


class GetAssemblyBomInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    file_path: str | None = Field(default=None, description="Optional assembly (.iam) path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open assembly document name.")
    view_type: Literal["structured", "parts_only", "model_data"] = Field(
        default="structured",
        description="BOM view type to read.",
    )
    max_rows: int = Field(
        default=200,
        ge=1,
        le=5000,
        description="Maximum BOM rows to return before truncation.",
    )


class GetAssemblyBomResult(BaseModel):
    display_name: str
    view_type: str
    rows: list[BomRow] = Field(default_factory=list)
    total_rows: int = 0
    truncated: bool = False


# ---------------------------------------------------------------------------
# 5.4 Parametric, Metadata & 3D Modeling Mutation Tool Schemas (CoW)
# ---------------------------------------------------------------------------

class UpdateParametersInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    updates: list[ParameterUpdate] = Field(
        ...,
        min_length=1,
        description="Non-empty list of parameter updates to apply.",
    )
    file_path: str | None = Field(default=None, description="Optional target file path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    output_path: str | None = Field(
        default=None,
        description="Copy-on-Write output path. Required when mutating a file_path unless in_place=True.",
    )
    in_place: bool = Field(
        default=False,
        description="Explicit opt-in to mutate and overwrite file_path (or save active open doc) in place.",
    )
    create_if_missing: bool = Field(
        default=False,
        description="Create missing parameters as UserParameters via AddByExpression.",
    )
    rebuild: bool = Field(
        default=True,
        description="Execute doc.Update2(True) after applying parameter updates.",
    )


class UpdateParametersResult(BaseModel):
    display_name: str
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    updated: list[UpdatedParameterInfo] = Field(default_factory=list)
    unhealthy_features: list[str] = Field(default_factory=list)
    mass_properties: MassPropertiesSummary | None = None


class UpdateIPropertiesInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    properties: dict[str, Any] = Field(
        default_factory=dict,
        description="Standard iProperties keyed by canonical name (e.g. part_number, title, author, description, revision, stock_number, company, comments).",
    )
    custom_properties: dict[str, Any] | None = Field(
        default=None,
        description="User-defined custom iProperties to set or update.",
    )
    material: str | None = Field(
        default=None,
        description="Optional active material name (part documents only).",
    )
    file_path: str | None = Field(default=None, description="Optional target file path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    output_path: str | None = Field(
        default=None,
        description="Copy-on-Write output path.",
    )
    in_place: bool = Field(
        default=False,
        description="Explicit opt-in to save changes in place.",
    )

    @field_validator("properties", "custom_properties")
    @classmethod
    def _validate_finite_iproperties(
        cls, v: dict[str, Any] | None, info: ValidationInfo
    ) -> dict[str, Any] | None:
        if v is not None:
            reject_non_finite_floats(v, info.field_name or "properties")
        return v


class UpdateIPropertiesResult(BaseModel):
    display_name: str
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    updated_standard: list[str] = Field(default_factory=list)
    updated_custom: list[str] = Field(default_factory=list)
    material_applied: str | None = None
    iproperties: GetIPropertiesResult


class CreatePartFeatureInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    operation: Literal[
        "sketch_rectangle_extrude",
        "sketch_circle_extrude",
        "fillet_edges",
        "chamfer_edges",
        "create_hole",
        "suppress_feature",
        "unsuppress_feature",
    ] = Field(description="Parametric 3D modeling operation to perform on a Part (.ipt) document.")
    params: dict[str, Any] = Field(
        default_factory=dict,
        description="Operation-specific parameters (dimensions default to document units / mm).",
    )
    file_path: str | None = Field(default=None, description="Optional target .ipt path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open .ipt document name.")
    output_path: str | None = Field(default=None, description="Copy-on-Write output path.")
    in_place: bool = Field(default=False, description="Explicit opt-in to save changes in place.")

    @field_validator("params")
    @classmethod
    def _validate_finite_params(cls, v: dict[str, Any]) -> dict[str, Any]:
        return reject_non_finite_floats(v, "params")


class CreatePartFeatureResult(BaseModel):
    operation: str
    feature_name: str
    health_status: str
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    unhealthy_features: list[str] = Field(default_factory=list)
    mass_properties: MassPropertiesSummary | None = None


# ---------------------------------------------------------------------------
# 5.5 Export, Rendering & iLogic Tool Schemas
# ---------------------------------------------------------------------------

class ExportCadInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    format: Literal[
        "step", "iges", "sat", "stl", "obj", "pdf", "dwg", "dxf", "dwf", "gltf", "x_t"
    ] = Field(description="Target CAD or document export format.")
    output_path: str = Field(..., min_length=1, description="Destination file path for exported output.")
    file_path: str | None = Field(default=None, description="Optional source document path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    options: dict[str, Any] | None = Field(
        default=None,
        description="Optional TranslatorAddIn NameValueMap options (e.g. STEP ApplicationProtocolType, STL Resolution, PDF All_Color_AS_Black).",
    )

    @field_validator("options")
    @classmethod
    def _validate_finite_options(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is not None:
            reject_non_finite_floats(v, "options")
        return v


class ExportCadResult(BaseModel):
    output_path: str
    format: str
    translator_client_id: str
    size_bytes: int
    sha256: str
    source_document: str


class RenderViewportInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    output_path: str = Field(..., min_length=1, description="Destination PNG/JPEG image path.")
    file_path: str | None = Field(default=None, description="Optional source document path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    orientation: Literal[
        "iso_top_right",
        "iso_top_left",
        "front",
        "back",
        "top",
        "bottom",
        "left",
        "right",
    ] = Field(default="iso_top_right", description="Camera view orientation.")
    width: int = Field(default=1280, ge=64, le=1920, description="Image width in pixels (<=1920).")
    height: int = Field(default=720, ge=64, le=1080, description="Image height in pixels (<=1080).")
    shaded_with_edges: bool = Field(
        default=True,
        description="Use shaded-with-edges rendering when a View object is available.",
    )
    inline_base64: bool = Field(
        default=False,
        description="Optionally include base64 image string if size <= 256 KB.",
    )


class RenderViewportResult(BaseModel):
    output_path: str
    width: int
    height: int
    size_bytes: int
    sha256: str
    orientation: str
    inline_base64_data: str | None = None


class RunILogicRuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["list", "run"] = Field(description="'list' document iLogic rules or 'run' a named rule.")
    rule_name: str | None = Field(default=None, description="Rule name required when action='run'.")
    file_path: str | None = Field(default=None, description="Optional target document path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    output_path: str | None = Field(
        default=None, description="Copy-on-Write output path when action='run'."
    )
    in_place: bool = Field(
        default=False, description="Explicit opt-in to save changes in place when action='run'."
    )


class RunILogicRuleResult(BaseModel):
    action: str
    display_name: str
    rules: list[str] = Field(default_factory=list)
    executed_rule: str | None = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
