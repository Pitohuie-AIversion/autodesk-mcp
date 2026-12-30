"""Unit tests for R2-R5 Pydantic schemas, unit/matrix helpers, EntitySelector, sheet metal aliases, and com_probe policy."""

from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    create_matrix_mm_deg,
    parse_angle_rad,
)
from inventor_mcp.bridge.handlers.automation import (
    COM_PROBE_HARD_BLOCKLIST,
    COM_PROBE_READONLY_METHODS,
    handle_com_probe,
    parse_com_path,
    validate_com_probe_policy,
)
from inventor_mcp.bridge.handlers.sheetmetal import (
    _build_alias_candidates,
    _find_sheet_metal_style,
    _find_unfold_method,
)
from inventor_mcp.config import SHEET_METAL_RULE_ALIASES, SHEET_METAL_UNFOLD_ALIASES, Settings
from inventor_mcp.schemas import (
    AnalyzeAssemblyInput,
    AnnotateDrawingInput,
    BomUpdateItem,
    ComProbeInput,
    CreateAdvancedPartFeatureInput,
    CreateDrawingViewsInput,
    EntitySelector,
    ErrorCode,
    JointOriginSpec,
    ManageAssemblyComponentsInput,
    ManageAssemblyRelationshipsInput,
    ManageAssemblyViewsAndImportInput,
    ManageContentCenterInput,
    ManageDrawingSheetsInput,
    ManageILogicInput,
    ManagePartFeaturesAndStatesInput,
    ManagePresentationInput,
    ManageSheetMetalInput,
    ManageSketchInput,
    ManageTransactionsInput,
    ManageWorkGeometryInput,
    QueryTopologyInput,
    SketchConstraintSpec,
    SketchDimensionSpec,
    SketchEntityRef,
    SketchEntitySpec,
)

# ---------------------------------------------------------------------------
# 1. R2-R5 Schema Validation (Valid Inputs, extra="forbid", Enums, Bounds)
# ---------------------------------------------------------------------------


VALID_NEW_TOOL_CASES: list[tuple[type, dict]] = [
    (QueryTopologyInput, {"target": "faces", "normal": [0.0, 0.0, 1.0], "min_area_mm2": 10.0}),
    (
        ManageSketchInput,
        {
            "action": "add_geometry",
            "sketch_name": "Sketch1",
            "entities": [{"type": "rectangle", "p1_mm": [0.0, 0.0], "p2_mm": [50.0, 30.0]}],
        },
    ),
    (ManageWorkGeometryInput, {"action": "create_plane", "method": "offset", "params": {"plane": "XY", "offset_mm": 15.0}}),
    (CreateAdvancedPartFeatureInput, {"operation": "revolve", "params": {"sketch_name": "Sketch1", "axis": "X"}}),
    (ManagePartFeaturesAndStatesInput, {"action": "create_model_state", "model_state_name": "VariantA"}),
    (ManageAssemblyComponentsInput, {"action": "place", "component_path": "part.ipt", "position_mm": [10.0, 20.0, 0.0]}),
    (
        ManageAssemblyRelationshipsInput,
        {
            "action": "add_constraint",
            "constraint_type": "mate",
            "entity_one": {"kind": "face", "occurrence_name": "Part1:1", "index": 1},
            "entity_two": {"kind": "face", "occurrence_name": "Part2:1", "index": 2},
            "offset_mm": 0.0,
        },
    ),
    (AnalyzeAssemblyInput, {"action": "interference"}),
    (ManageAssemblyViewsAndImportInput, {"action": "design_view", "sub_action": "list"}),
    (ManageDrawingSheetsInput, {"action": "add", "size": "A3", "orientation": "landscape"}),
    (CreateDrawingViewsInput, {"action": "base", "model_file_path": "part.ipt", "scale": 1.0}),
    (AnnotateDrawingInput, {"action": "insert_parts_list", "parts_list_level": "structured"}),
    (ManageSheetMetalInput, {"action": "set_rule", "rule_name": "默认_mm", "k_factor": 0.42}),
    (ManageILogicInput, {"action": "create", "rule_name": "SetWidth", "rule_text": "d0 = 50 mm"}),
    (ManageTransactionsInput, {"action": "start", "display_name": "Test Txn"}),
    (ManageContentCenterInput, {"action": "status"}),
    (ManagePresentationInput, {"action": "create", "assembly_file_path": "assy.iam"}),
    (ComProbeInput, {"action": "search_typelib", "query": "ExtrudeFeature"}),
]


class TestExpansionSchemas:
    """Validate all 18 new tool schemas enforce extra='forbid', enums, bounds, and cross-field rules."""

    @pytest.mark.parametrize(("schema_cls", "valid_kwargs"), VALID_NEW_TOOL_CASES)
    def test_valid_inputs_accepted_and_extra_forbidden(
        self, schema_cls: type, valid_kwargs: dict
    ) -> None:
        obj = schema_cls(**valid_kwargs)
        assert obj is not None

        with pytest.raises(ValidationError):
            schema_cls(**{**valid_kwargs, "unexpected_extra_field": "nope"})

    def test_r2_modeling_schema_bounds_and_enums(self) -> None:
        # Invalid QueryTopology target, normal length, max_results bounds
        with pytest.raises(ValidationError):
            QueryTopologyInput(target="vertices")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            QueryTopologyInput(normal=[0.0, 1.0])
        with pytest.raises(ValidationError):
            QueryTopologyInput(max_results=0)
        with pytest.raises(ValidationError):
            QueryTopologyInput(max_results=2001)

        # Sketch sub-models forbid extras and validate bounds
        ref = SketchEntityRef(index=1, sub_point="start")
        assert ref.index == 1
        with pytest.raises(ValidationError):
            SketchEntityRef(index=0)
        with pytest.raises(ValidationError):
            SketchEntitySpec(type="polygon", sides=2)
        with pytest.raises(ValidationError):
            SketchConstraintSpec(type="invalid_constraint", entity_one=ref)  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            SketchDimensionSpec(type="unknown_dim", entity_one=ref)  # type: ignore[arg-type]

        with pytest.raises(ValidationError):
            CreateAdvancedPartFeatureInput(operation="magic_feature")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ManagePartFeaturesAndStatesInput(action="unknown_action", body_index=0)  # type: ignore[arg-type]

    def test_r3_assembly_schema_bounds_and_enums(self) -> None:
        with pytest.raises(ValidationError):
            ManageAssemblyComponentsInput(action="explode")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ManageAssemblyComponentsInput(action="place", position_mm=[1.0, 2.0])
        with pytest.raises(ValidationError):
            ManageAssemblyComponentsInput(action="place", rotation_deg=[1.0, 2.0, 3.0, 4.0])

        jo = JointOriginSpec(
            occurrence_name="Part1:1",
            geometry=EntitySelector(kind="face", index=1),
            intent="center",
        )
        assert jo.origin_type == "infer"
        with pytest.raises(ValidationError):
            JointOriginSpec(geometry=EntitySelector(kind="face", index=1), extra_key=1)  # type: ignore[call-arg]

        with pytest.raises(ValidationError):
            ManageAssemblyRelationshipsInput(action="add_pattern", count1=0)
        with pytest.raises(ValidationError):
            BomUpdateItem(occurrence_name_or_file="")
        with pytest.raises(ValidationError):
            AnalyzeAssemblyInput(action="edit_bom", bom_view_type="model_data")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ManageAssemblyViewsAndImportInput(action="import_cad", import_mode="magic")  # type: ignore[arg-type]

    def test_r4_drawing_and_sheetmetal_schema_bounds_and_enums(self) -> None:
        with pytest.raises(ValidationError):
            ManageDrawingSheetsInput(action="add", size="A5")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            ManageDrawingSheetsInput(action="add", sheet_index=0)
        with pytest.raises(ValidationError):
            ManageDrawingSheetsInput(action="add", width_mm=-10.0)

        with pytest.raises(ValidationError):
            CreateDrawingViewsInput(action="base", position_mm=[10.0])
        with pytest.raises(ValidationError):
            CreateDrawingViewsInput(action="base", scale=0.0)
        with pytest.raises(ValidationError):
            CreateDrawingViewsInput(action="detail", detail_radius_mm=-5.0)

        with pytest.raises(ValidationError):
            AnnotateDrawingInput(action="add_gdt", gdt_symbol="magic")  # type: ignore[arg-type]
        with pytest.raises(ValidationError):
            AnnotateDrawingInput(action="add_surface_texture", point_mm=[1.0, 2.0, 3.0])

        with pytest.raises(ValidationError):
            ManageSheetMetalInput(action="set_rule", k_factor=0.0)
        with pytest.raises(ValidationError):
            ManageSheetMetalInput(action="set_rule", k_factor=1.0)
        with pytest.raises(ValidationError):
            ManageSheetMetalInput(action="hem", hem_type="triple")  # type: ignore[arg-type]

    def test_r5_automation_schema_validators(self) -> None:
        # manage_ilogic cross-field rules
        with pytest.raises(ValidationError):
            ManageILogicInput(action="get")
        with pytest.raises(ValidationError):
            ManageILogicInput(action="create", rule_name="R1")
        with pytest.raises(ValidationError):
            ManageILogicInput(action="set_triggers")
        with pytest.raises(ValidationError):
            ManageILogicInput(action="set_triggers", triggers={"BeforeDocSave": [""]})

        # manage_transactions cross-field & bounds
        with pytest.raises(ValidationError):
            ManageTransactionsInput(action="goto_checkpoint")
        with pytest.raises(ValidationError):
            ManageTransactionsInput(action="undo", steps=0)
        with pytest.raises(ValidationError):
            ManageTransactionsInput(action="redo", steps=101)

        # manage_content_center cross-field & finite vector
        with pytest.raises(ValidationError):
            ManageContentCenterInput(action="list_members")
        with pytest.raises(ValidationError):
            ManageContentCenterInput(action="place_member")
        with pytest.raises(ValidationError):
            ManageContentCenterInput(action="status", position_mm=[1.0, float("nan"), 3.0])

        # manage_presentation cross-field & finite vector
        with pytest.raises(ValidationError):
            ManagePresentationInput(action="create")
        with pytest.raises(ValidationError):
            ManagePresentationInput(action="add_tweak", translation_mm=[0.0, 0.0, 0.0], rotation_deg=0.0)
        with pytest.raises(ValidationError):
            ManagePresentationInput(
                action="add_tweak",
                translation_mm=[10.0, 0.0, 0.0],
                start_time_s=2.0,
                end_time_s=1.0,
            )
        with pytest.raises(ValidationError):
            ManagePresentationInput(action="add_tweak", translation_mm=[1.0, float("inf"), 0.0])

        # com_probe cross-field
        with pytest.raises(ValidationError):
            ComProbeInput(action="inspect_type")
        with pytest.raises(ValidationError):
            ComProbeInput(action="invoke_com")


# ---------------------------------------------------------------------------
# 2. EntitySelector & Unit / Matrix Helpers
# ---------------------------------------------------------------------------


class TestEntitySelectorAndUnitHelpers:
    """Test EntitySelector contract, parse_angle_rad, and create_matrix_mm_deg."""

    @pytest.mark.parametrize(
        "kind",
        [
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
        ],
    )
    def test_entity_selector_accepts_all_kinds_and_forbids_extras(self, kind: str) -> None:
        sel = EntitySelector(kind=kind, index=1, body_index=2, occurrence_name="Part1:1")  # type: ignore[arg-type]
        assert sel.kind == kind
        with pytest.raises(ValidationError):
            EntitySelector(kind=kind, unknown_attr=123)  # type: ignore[arg-type,call-arg]

    def test_entity_selector_rejects_invalid_kind(self) -> None:
        with pytest.raises(ValidationError):
            EntitySelector(kind="solid_body")  # type: ignore[arg-type]

    def test_parse_angle_rad_numeric_and_expressions(self) -> None:
        fake_uom = MagicMock()
        fake_uom.ConvertUnits.side_effect = lambda val, src, _dst: (
            math.radians(val) if src == "deg" else val
        )
        fake_uom.GetValueFromExpression.side_effect = lambda expr, _default: (
            math.radians(float(expr.split()[0])) if "deg" in expr else float(expr.split()[0])
        )

        assert parse_angle_rad(fake_uom, 90.0) == pytest.approx(math.pi / 2.0)
        assert parse_angle_rad(fake_uom, "180 deg") == pytest.approx(math.pi)
        assert parse_angle_rad(fake_uom, "1.5 rad") == pytest.approx(1.5)

        for bad in (None, "", "   ", float("nan"), float("inf"), "nan", "-inf"):
            with pytest.raises(InventorHandlerError) as exc_info:
                parse_angle_rad(fake_uom, bad)
            assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

        with pytest.raises(InventorHandlerError) as pos_err:
            parse_angle_rad(fake_uom, 0.0, positive=True)
        assert pos_err.value.code == ErrorCode.INVALID_PARAMETER

    def test_create_matrix_mm_deg_converts_mm_to_cm_and_euler_xyz(self) -> None:
        captured: dict[str, tuple[float, float, float]] = {}

        class _FakeTG:
            def CreateMatrix(self):  # noqa: N802
                mat = MagicMock()

                def _set_cs(origin, x_ax, y_ax, z_ax):
                    captured["origin"] = origin
                    captured["x"] = x_ax
                    captured["y"] = y_ax
                    captured["z"] = z_ax

                mat.SetCoordinateSystem.side_effect = _set_cs
                return mat

            def CreatePoint(self, x, y, z):  # noqa: N802
                return (x, y, z)

            def CreateVector(self, x, y, z):  # noqa: N802
                return (x, y, z)

        tg = _FakeTG()
        create_matrix_mm_deg(tg, position_mm=[100.0, -50.0, 25.0], rotation_deg=[0.0, 0.0, 90.0])

        assert captured["origin"] == pytest.approx((10.0, -5.0, 2.5))
        assert captured["x"] == pytest.approx((0.0, 1.0, 0.0), abs=1e-9)
        assert captured["y"] == pytest.approx((-1.0, 0.0, 0.0), abs=1e-9)
        assert captured["z"] == pytest.approx((0.0, 0.0, 1.0), abs=1e-9)

        with pytest.raises(InventorHandlerError):
            create_matrix_mm_deg(tg, position_mm=[10.0, 20.0])
        with pytest.raises(InventorHandlerError):
            create_matrix_mm_deg(tg, rotation_deg=[0.0, float("nan"), 0.0])


# ---------------------------------------------------------------------------
# 3. Sheet Metal zh-CN <-> en-US Alias Matching
# ---------------------------------------------------------------------------


class TestSheetMetalAliasMatching:
    """Verify zh-CN <-> en-US Sheet Metal rule and unfold method alias resolution."""

    def test_alias_candidates_cover_zh_cn_and_en_us(self) -> None:
        assert "默认_mm" in _build_alias_candidates("Default_mm", SHEET_METAL_RULE_ALIASES)
        assert "default_mm" in _build_alias_candidates("默认_mm", SHEET_METAL_RULE_ALIASES)
        assert "默认 k 系数" in _build_alias_candidates("Default_KFactor", SHEET_METAL_UNFOLD_ALIASES)
        assert "default_kfactor" in _build_alias_candidates("默认 K 系数", SHEET_METAL_UNFOLD_ALIASES)
        assert "折弯补偿" in _build_alias_candidates("BendCompensation", SHEET_METAL_UNFOLD_ALIASES)

    def test_find_style_and_unfold_method_cross_locale(self) -> None:
        zh_style_default = SimpleNamespace(Name="默认", InternalName="1:Default\n")
        zh_style_mm = SimpleNamespace(Name="默认_mm", InternalName="1:Default_mm\n")
        zh_unfold_kf = SimpleNamespace(Name="默认 K 系数", InternalName="1:Default_KFactor\n")
        zh_unfold_bc = SimpleNamespace(Name="折弯补偿", InternalName="1:BendCompensation\n")

        def _make_coll(items):
            return SimpleNamespace(Count=len(items), Item=lambda idx: items[idx - 1])

        fake_comp = SimpleNamespace(
            SheetMetalStyles=_make_coll([zh_style_default, zh_style_mm]),
            UnfoldMethods=_make_coll([zh_unfold_kf, zh_unfold_bc]),
        )

        # English callers match zh-CN Inventor style names
        assert _find_sheet_metal_style(fake_comp, "Default_mm") is zh_style_mm
        assert _find_sheet_metal_style(fake_comp, "default") is zh_style_default
        assert _find_unfold_method(fake_comp, "Default_KFactor") is zh_unfold_kf
        assert _find_unfold_method(fake_comp, "BendCompensation") is zh_unfold_bc

        # Chinese callers also match cleanly
        assert _find_sheet_metal_style(fake_comp, "默认_mm") is zh_style_mm
        assert _find_unfold_method(fake_comp, "默认 K 系数") is zh_unfold_kf

        with pytest.raises(InventorHandlerError) as err_style:
            _find_sheet_metal_style(fake_comp, "NonExistentRule")
        assert err_style.value.code == ErrorCode.NODE_NOT_FOUND

        with pytest.raises(InventorHandlerError) as err_unfold:
            _find_unfold_method(fake_comp, "NonExistentUnfold")
        assert err_unfold.value.code == ErrorCode.NODE_NOT_FOUND


# ---------------------------------------------------------------------------
# 4. com_probe Security Policy & Offline RxInventor.tlb Tests
# ---------------------------------------------------------------------------


class TestComProbePolicyAndTypeLib:
    """Validate com_probe AST/regex path parser, blocklist, write gate, and offline TypeLib."""

    def test_parse_com_path_accepts_safe_paths(self) -> None:
        assert parse_com_path("") == []
        segs = parse_com_path("ComponentDefinition.MassProperties")
        assert [(s.name, s.is_call, s.arg) for s in segs] == [
            ("ComponentDefinition", False, None),
            ("MassProperties", False, None),
        ]

        segs2 = parse_com_path('Sheets.Item(1).DrawingViews.ItemByName("VIEW1")')
        assert [(s.name, s.is_call, s.arg) for s in segs2] == [
            ("Sheets", False, None),
            ("Item", True, 1),
            ("DrawingViews", False, None),
            ("ItemByName", True, "VIEW1"),
        ]

    @pytest.mark.parametrize(
        "malicious_path",
        [
            "__import__('os').system('calc')",
            "eval('1+1')",
            "ComponentDefinition.__class__",
            "Documents.Item(1).__dict__",
            "ComponentDefinition.Features.Add()",
            "Sheets.Item(1, 2)",
            "ComponentDefinition..MassProperties",
            "ComponentDefinition.",
            "Sheets.Item(1",
            "bad\x00path",
        ],
    )
    def test_parse_com_path_rejects_injection_and_arbitrary_calls(
        self, malicious_path: str
    ) -> None:
        with pytest.raises(InventorHandlerError) as exc_info:
            parse_com_path(malicious_path)
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    @pytest.mark.parametrize(
        "blocked_member",
        [
            "Quit",
            "Shell",
            "VBAProject",
            "Save",
            "Save2",
            "SaveAs",
            "SaveAsWithOptions",
            "SaveAsInventorDWG",
            "Close",
            "DeleteFile",
            "Kill",
            "Execute",
            "RunCommand",
            "PostPrivateEvent",
            "WriteDataToFile",
        ],
    )
    def test_blocklist_rejects_dangerous_members(self, blocked_member: str) -> None:
        assert blocked_member.lower() in COM_PROBE_HARD_BLOCKLIST or blocked_member.lower().startswith("saveas")

        with pytest.raises(InventorHandlerError) as path_err:
            validate_com_probe_policy(action="inspect_object", path=blocked_member)
        assert path_err.value.code == ErrorCode.INVALID_PARAMETER

        with pytest.raises(InventorHandlerError) as call_err:
            validate_com_probe_policy(
                action="invoke_com",
                operation="call_method",
                member_name=blocked_member,
                allow_write=True,
            )
        assert call_err.value.code == ErrorCode.INVALID_PARAMETER

    @pytest.mark.parametrize(
        "qualified_path",
        ["Documents.Open", "Documents.OpenWithOptions", "Documents.Add"],
    )
    def test_blocklist_rejects_documents_open_and_add(self, qualified_path: str) -> None:
        with pytest.raises(InventorHandlerError) as exc_info:
            validate_com_probe_policy(action="inspect_object", path=qualified_path)
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

        parent, method = qualified_path.split(".")
        with pytest.raises(InventorHandlerError) as invoke_err:
            validate_com_probe_policy(
                action="invoke_com",
                path=parent,
                operation="call_method",
                member_name=method,
                allow_write=True,
            )
        assert invoke_err.value.code == ErrorCode.INVALID_PARAMETER

    def test_write_gate_blocks_mutations_unless_allow_write_true(self, tmp_path: Path) -> None:
        # set_property blocked when allow_write=False
        with pytest.raises(InventorHandlerError) as prop_err:
            validate_com_probe_policy(
                action="invoke_com",
                operation="set_property",
                member_name="Expression",
                args=["50 mm"],
                allow_write=False,
            )
        assert prop_err.value.code == ErrorCode.INVALID_PARAMETER

        # non-read-only call_method blocked when allow_write=False
        with pytest.raises(InventorHandlerError) as meth_err:
            validate_com_probe_policy(
                action="invoke_com",
                operation="call_method",
                member_name="Add",
                args=[],
                allow_write=False,
            )
        assert meth_err.value.code == ErrorCode.INVALID_PARAMETER

        # Read-only allowlisted methods succeed with allow_write=False
        for ro_method in ("Count", "Item", "GetReferenceKey", "GetDegreesOfFreedom"):
            assert ro_method in COM_PROBE_READONLY_METHODS
            validate_com_probe_policy(
                action="invoke_com",
                operation="call_method",
                member_name=ro_method,
                args=[1],
                allow_write=False,
            )

        # allow_write=True allows set_property and enforces allowed_roots on path-like args
        validate_com_probe_policy(
            action="invoke_com",
            operation="set_property",
            member_name="Expression",
            args=["50 mm"],
            allow_write=True,
            allowed_roots=[tmp_path],
        )
        with pytest.raises(InventorHandlerError) as root_err:
            validate_com_probe_policy(
                action="invoke_com",
                operation="call_method",
                member_name="ImportSomething",
                args=[r"C:\Windows\System32\evil.ipt"],
                allow_write=True,
                allowed_roots=[tmp_path],
            )
        assert root_err.value.code == ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS

    def test_offline_rxinventor_tlb_search_and_inspect_without_launching_inventor(self) -> None:
        settings = Settings()
        tlb_path = settings.bin_dir / "RxInventor.tlb"
        if not tlb_path.is_file():
            pytest.skip(f"RxInventor.tlb not present at {tlb_path}")

        ctx = WorkerContext(settings=settings)
        ctx.ensure_app_fn = MagicMock(side_effect=AssertionError("Must not launch Inventor"))

        search_res = handle_com_probe(
            ctx, {"action": "search_typelib", "query": "ExtrudeFeature"}
        )
        assert search_res["action"] == "search_typelib"
        assert search_res["worker_status"]["status"] == "not_started"
        names = [m["name"] for m in search_res["typelib_matches"]]
        assert "ExtrudeFeature" in names

        inspect_res = handle_com_probe(
            ctx, {"action": "inspect_type", "query": "ExtrudeFeature"}
        )
        assert inspect_res["action"] == "inspect_type"
        assert inspect_res["type_info"]["name"] == "ExtrudeFeature"
        assert len(inspect_res["properties"]) > 0
        assert len(inspect_res["methods"]) > 0
        ctx.ensure_app_fn.assert_not_called()
