"""R5 Pydantic v2 schemas for iLogic, transactions, Content Center, IPN presentations, and COM probe."""

from __future__ import annotations

import math
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from inventor_mcp.schemas.core import WorkerStatus

__all__ = [
    "ComProbeInput",
    "ComProbeResult",
    "ManageContentCenterInput",
    "ManageContentCenterResult",
    "ManageILogicInput",
    "ManageILogicResult",
    "ManagePresentationInput",
    "ManagePresentationResult",
    "ManageTransactionsInput",
    "ManageTransactionsResult",
]


def _reject_non_finite_floats(value: Any, field_name: str) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(
            f"{field_name} must not contain non-finite floats (NaN/Inf), got {value!r}."
        )
    if isinstance(value, dict):
        return {k: _reject_non_finite_floats(v, field_name) for k, v in value.items()}
    if isinstance(value, list):
        return [_reject_non_finite_floats(item, field_name) for item in value]
    if isinstance(value, tuple):
        return tuple(_reject_non_finite_floats(item, field_name) for item in value)
    return value


def _validate_finite_vec3(value: list[float] | None, field_name: str) -> list[float] | None:
    if value is None:
        return None
    if len(value) != 3:
        raise ValueError(f"{field_name} must contain exactly 3 numeric elements, got {len(value)}.")
    out: list[float] = []
    for item in value:
        fval = float(item)
        if not math.isfinite(fval):
            raise ValueError(f"{field_name} elements must be finite numbers, got {item!r}.")
        out.append(fval)
    return out


# ---------------------------------------------------------------------------
# Tool 32: manage_ilogic
# ---------------------------------------------------------------------------


class ManageILogicInput(BaseModel):
    """Input schema for ``manage_ilogic`` (CRUD, run with arguments, and event triggers)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "list",
        "get",
        "create",
        "update",
        "delete",
        "run",
        "get_triggers",
        "set_triggers",
    ] = Field(description="iLogic lifecycle or event trigger action to perform.")
    rule_name: str | None = Field(
        default=None,
        description="Target iLogic rule name (required for get, create, update, delete, run).",
    )
    rule_text: str | None = Field(
        default=None,
        description="VB.NET / iLogic rule source code (required for create; optional for update).",
    )
    is_active: bool | None = Field(
        default=None,
        description="Whether the rule is active/enabled (create/update).",
    )
    automatic_on_param_change: bool | None = Field(
        default=None,
        description="Whether the rule triggers automatically on referenced parameter changes.",
    )
    silent_operation: bool | None = Field(
        default=None,
        description="Suppress interactive dialogs when this rule executes.",
    )
    arguments: dict[str, Any] | None = Field(
        default=None,
        description="RuleArguments NameValueMap entries passed to RunRuleWithArguments when action='run'.",
    )
    triggers: dict[str, list[str]] | None = Field(
        default=None,
        description="Event trigger mapping {event_name: [rule_name, ...]} stored on the document.",
    )
    event_triggers_filter: Literal["all", "except_open_close", "none"] | None = Field(
        default=None,
        description="Application-level iLogicOptions.EventTriggersFilter setting.",
    )
    file_path: str | None = Field(default=None, description="Optional target document path on disk.")
    doc_name: str | None = Field(default=None, description="Optional open document name.")
    output_path: str | None = Field(
        default=None,
        description="Copy-on-Write output path for mutating actions.",
    )
    in_place: bool = Field(
        default=False,
        description="Explicit opt-in to mutate and save file_path / open doc in place.",
    )

    @field_validator("arguments")
    @classmethod
    def _check_arguments_finite(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return None
        return _reject_non_finite_floats(v, "arguments")

    @model_validator(mode="after")
    def _validate_action_requirements(self) -> ManageILogicInput:
        if self.action in ("get", "create", "update", "delete", "run"):
            if not self.rule_name or not self.rule_name.strip():
                raise ValueError(f"rule_name is required when action={self.action!r}.")
        if self.action == "create" and self.rule_text is None:
            raise ValueError("rule_text is required when action='create'.")
        if self.action == "set_triggers":
            if self.triggers is None and self.event_triggers_filter is None:
                raise ValueError(
                    "set_triggers requires triggers and/or event_triggers_filter."
                )
            if self.triggers is not None:
                for event_name, rule_list in self.triggers.items():
                    if not str(event_name).strip():
                        raise ValueError("Event trigger name must be non-empty.")
                    for rname in rule_list:
                        if not str(rname).strip():
                            raise ValueError(
                                f"Rule name inside trigger '{event_name}' must be non-empty."
                            )
        return self


class ManageILogicResult(BaseModel):
    """Output schema for ``manage_ilogic``."""

    action: str
    display_name: str
    rules: list[str] = Field(default_factory=list)
    rule_detail: dict[str, Any] | None = None
    event_triggers: dict[str, list[str]] = Field(default_factory=dict)
    event_triggers_filter: str | None = None
    executed_rule: str | None = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 33: manage_transactions
# ---------------------------------------------------------------------------


class ManageTransactionsInput(BaseModel):
    """Input schema for ``manage_transactions`` (TransactionManager start/commit/abort/undo/redo)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal[
        "status",
        "start",
        "commit",
        "abort",
        "set_checkpoint",
        "goto_checkpoint",
        "undo",
        "redo",
    ] = Field(description="TransactionManager operation to perform.")
    display_name: str = Field(
        default="InventorMCP Transaction",
        min_length=1,
        description="Display name for newly started transactions.",
    )
    steps: int = Field(
        default=1,
        ge=1,
        le=100,
        description="Number of worker-tracked transactions to undo or redo.",
    )
    checkpoint_id: int | None = Field(
        default=None,
        ge=1,
        description="Worker-tracked checkpoint ID for goto_checkpoint.",
    )
    doc_name: str | None = Field(
        default=None,
        description="Optional open document display name or path (defaults to ActiveDocument).",
    )

    @model_validator(mode="after")
    def _validate_checkpoint(self) -> ManageTransactionsInput:
        if self.action == "goto_checkpoint" and self.checkpoint_id is None:
            raise ValueError("checkpoint_id is required when action='goto_checkpoint'.")
        return self


class ManageTransactionsResult(BaseModel):
    """Output schema for ``manage_transactions``."""

    action: str
    display_name: str = ""
    committed_count: int = 0
    undone_count: int = 0
    current_transaction_name: str | None = None
    tracked_transaction_count: int = 0
    checkpoint_ids: list[int] = Field(default_factory=list)
    active_checkpoint_id: int | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 34: manage_content_center
# ---------------------------------------------------------------------------


class ManageContentCenterInput(BaseModel):
    """Input schema for ``manage_content_center`` (probe, browse, list members, place standard parts)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["status", "browse", "list_members", "place_member"] = Field(
        description="Content Center operation to execute."
    )
    category_path: str | None = Field(
        default=None,
        description="Slash-separated Content Center category path (DisplayName or InternalName).",
    )
    family_name: str | None = Field(
        default=None,
        description="ContentFamily DisplayName or InternalName (required for list_members and place_member).",
    )
    row_index: int = Field(
        default=1,
        ge=1,
        description="1-based ContentTableRow index for place_member.",
    )
    row_filter: dict[str, str] | None = Field(
        default=None,
        description="Column-value filter criteria (e.g. {'Designation': 'M10x30'}).",
    )
    member_output_path: str | None = Field(
        default=None,
        description="Destination .ipt path for the generated Content Center member.",
    )
    target_assembly_file_path: str | None = Field(
        default=None,
        description="Optional .iam file path to place the instantiated member into (CoW-protected).",
    )
    target_assembly_doc_name: str | None = Field(
        default=None,
        description="Optional open .iam document name to place the instantiated member into.",
    )
    output_path: str | None = Field(
        default=None,
        description="Copy-on-Write output path when placing into target_assembly_file_path / open assembly.",
    )
    in_place: bool = Field(
        default=False,
        description="Explicit opt-in to mutate and save target assembly in place.",
    )
    position_mm: list[float] | None = Field(
        default=None,
        description="Optional [x, y, z] placement coordinates in millimeters.",
    )
    max_items: int = Field(
        default=50,
        ge=1,
        le=500,
        description="Maximum categories, families, or table rows returned.",
    )

    @field_validator("position_mm")
    @classmethod
    def _check_position_mm(cls, v: list[float] | None) -> list[float] | None:
        return _validate_finite_vec3(v, "position_mm")

    @model_validator(mode="after")
    def _validate_family_required(self) -> ManageContentCenterInput:
        if self.action in ("list_members", "place_member"):
            if not self.family_name or not self.family_name.strip():
                raise ValueError(f"family_name is required when action={self.action!r}.")
        return self


class ManageContentCenterResult(BaseModel):
    """Output schema for ``manage_content_center``."""

    action: str
    available: bool = False
    reason: str | None = None
    installed_libraries: list[str] = Field(default_factory=list)
    categories: list[dict[str, Any]] = Field(default_factory=list)
    families: list[dict[str, Any]] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    placed_member_path: str | None = None
    placed_occurrence_name: str | None = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 35: manage_presentation
# ---------------------------------------------------------------------------


class ManagePresentationInput(BaseModel):
    """Input schema for ``manage_presentation`` (.ipn exploded view creation, inspection, tweaks)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["create", "inspect", "add_tweak"] = Field(
        description="Presentation (.ipn) operation to execute."
    )
    assembly_file_path: str | None = Field(
        default=None,
        description="Source assembly (.iam) path to insert into a new presentation (required for create).",
    )
    publication_name: str | None = Field(
        default=None,
        description="Target Publication display name (defaults to 'Publication1' or ActivePublication).",
    )
    storyboard_id: int | None = Field(
        default=None,
        ge=1,
        description="Optional Storyboard ID or 1-based index.",
    )
    component_names: list[str] | None = Field(
        default=None,
        description="PublicationComponent names to tweak (e.g. ['Part1:1']).",
    )
    translation_mm: list[float] | None = Field(
        default=None,
        description="Translation vector [dx, dy, dz] in millimeters for add_tweak.",
    )
    rotation_axis: list[float] | None = Field(
        default=None,
        description="Optional rotation axis vector [ax, ay, az] for rotational tweaks.",
    )
    rotation_deg: float = Field(
        default=0.0,
        description="Rotation angle in degrees around rotation_axis.",
    )
    display_trails: bool = Field(
        default=True,
        description="Display explode trail lines for the tweak.",
    )
    start_time_s: float = Field(
        default=0.0,
        ge=0.0,
        description="Storyboard tweak start time in seconds.",
    )
    end_time_s: float = Field(
        default=2.0,
        gt=0.0,
        description="Storyboard tweak end time in seconds.",
    )
    template: str | None = Field(
        default=None,
        description="Optional .ipn template path or relative filename.",
    )
    file_path: str | None = Field(
        default=None,
        description="Optional target .ipn document path on disk.",
    )
    doc_name: str | None = Field(
        default=None,
        description="Optional open .ipn document name.",
    )
    output_path: str | None = Field(
        default=None,
        description="Target output .ipn path (or CoW path for add_tweak).",
    )
    in_place: bool = Field(
        default=False,
        description="Explicit opt-in to mutate and save an existing .ipn in place.",
    )

    @field_validator("translation_mm")
    @classmethod
    def _check_translation(cls, v: list[float] | None) -> list[float] | None:
        return _validate_finite_vec3(v, "translation_mm")

    @field_validator("rotation_axis")
    @classmethod
    def _check_rotation_axis(cls, v: list[float] | None) -> list[float] | None:
        return _validate_finite_vec3(v, "rotation_axis")

    @field_validator("rotation_deg")
    @classmethod
    def _check_rotation_deg(cls, v: float) -> float:
        fval = float(v)
        if not math.isfinite(fval):
            raise ValueError(f"rotation_deg must be finite, got {v!r}.")
        return fval

    @model_validator(mode="after")
    def _validate_presentation_params(self) -> ManagePresentationInput:
        if self.end_time_s <= self.start_time_s:
            raise ValueError("end_time_s must be strictly greater than start_time_s.")
        if self.action == "create":
            if not self.assembly_file_path or not self.assembly_file_path.strip():
                raise ValueError("assembly_file_path is required when action='create'.")
        if self.action == "add_tweak":
            has_trans = self.translation_mm is not None and any(
                abs(x) > 1e-12 for x in self.translation_mm
            )
            has_rot = abs(self.rotation_deg) > 1e-12
            if not has_trans and not has_rot:
                raise ValueError(
                    "add_tweak requires a non-zero translation_mm or non-zero rotation_deg."
                )
        return self


class ManagePresentationResult(BaseModel):
    """Output schema for ``manage_presentation``."""

    action: str
    display_name: str = ""
    publications: list[dict[str, Any]] = Field(default_factory=list)
    components: list[str] = Field(default_factory=list)
    tweaks: list[dict[str, Any]] = Field(default_factory=list)
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None


# ---------------------------------------------------------------------------
# Tool 36: com_probe
# ---------------------------------------------------------------------------


class ComProbeInput(BaseModel):
    """Input schema for ``com_probe`` (TypeLib lookup, object inspection, policy-gated COM invocation)."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    action: Literal["search_typelib", "inspect_type", "inspect_object", "invoke_com"] = Field(
        description="TypeLib or live COM probe operation."
    )
    query: str | None = Field(
        default=None,
        description="Search substring for search_typelib or exact type name for inspect_type.",
    )
    root: Literal["app", "active_doc", "doc"] = Field(
        default="active_doc",
        description="Root COM object for inspect_object / invoke_com.",
    )
    file_path: str | None = Field(
        default=None,
        description="Target document path when root='doc'.",
    )
    doc_name: str | None = Field(
        default=None,
        description="Open document display name when root='doc' or 'active_doc'.",
    )
    path: str = Field(
        default="",
        description="Dotted traversal path (e.g. 'ComponentDefinition.MassProperties' or 'Sheets.Item(1).TitleBlock').",
    )
    operation: Literal["get_property", "set_property", "call_method"] = Field(
        default="get_property",
        description="Operation to perform on the target COM object when action='invoke_com'.",
    )
    member_name: str | None = Field(
        default=None,
        description="Property or method name for invoke_com.",
    )
    args: list[Any] = Field(
        default_factory=list,
        description="Positional arguments for call_method or single value [val] for set_property.",
    )
    allow_write: bool = Field(
        default=False,
        description="Must be explicitly True to allow set_property or non-read-only call_method.",
    )
    output_path: str | None = Field(
        default=None,
        description="Copy-on-Write output path when allow_write=True targets a document.",
    )
    in_place: bool = Field(
        default=False,
        description="Explicit opt-in to mutate and save a document in place when allow_write=True.",
    )

    @field_validator("args")
    @classmethod
    def _check_args_finite(cls, v: list[Any]) -> list[Any]:
        return _reject_non_finite_floats(v, "args")

    @model_validator(mode="after")
    def _validate_probe_params(self) -> ComProbeInput:
        if self.action == "inspect_type" and (not self.query or not self.query.strip()):
            raise ValueError("query is required when action='inspect_type'.")
        if self.action == "invoke_com" and (not self.member_name or not self.member_name.strip()):
            raise ValueError("member_name is required when action='invoke_com'.")
        return self


class ComProbeResult(BaseModel):
    """Output schema for ``com_probe``."""

    action: str
    typelib_matches: list[dict[str, Any]] = Field(default_factory=list)
    type_info: dict[str, Any] | None = None
    object_type: str | None = None
    properties: list[dict[str, Any]] = Field(default_factory=list)
    methods: list[dict[str, Any]] = Field(default_factory=list)
    value: Any = None
    target_path: str | None = None
    saved_to_disk: bool = False
    sha256: str | None = None
    worker_status: WorkerStatus | None = None
