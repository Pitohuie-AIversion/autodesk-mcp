"""Adversarial Gate 2 challenger probes and regression tests (no Inventor.exe launch)."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import anyio
import mcp
import mcp.types as mcp_types
import pytest
from mcp.client.stdio import StdioServerParameters, stdio_client
from pydantic import ValidationError

from inventor_mcp.bridge.client import BridgeClient
from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    create_matrix_mm_deg,
    execute_cow_mutation,
    parse_angle_rad,
)
from inventor_mcp.bridge.handlers.automation import (
    handle_manage_transactions,
    parse_com_path,
    validate_com_probe_policy,
)
from inventor_mcp.bridge.handlers.sketch import _add_dimensions_3d
from inventor_mcp.config import DEFAULT_TEMPLATES_ROOT, Settings
from inventor_mcp.safety import SafetyError
from inventor_mcp.schemas import (
    AnnotateDrawingInput,
    ComProbeInput,
    CreateDrawingViewsInput,
    CreatePartFeatureInput,
    EntitySelector,
    ErrorCode,
    ExportCadInput,
    ManageAssemblyComponentsInput,
    ManageDrawingSheetsInput,
    ManageILogicInput,
    ManagePresentationInput,
    ManageSheetMetalInput,
    QueryTopologyInput,
    SketchEntitySpec,
    UpdateIPropertiesInput,
)
from inventor_mcp.server import create_server
from inventor_mcp.tools.common import validate_template_arg

REPO_ROOT = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------------------
# 1. Path Traversal, Template Write-Exemption & CoW Bypass Regressions
# ---------------------------------------------------------------------------


class TestChallengerPathAndCowRegressions:
    """Probes verifying allowed_roots and CoW cannot be bypassed via templates or root='app'."""

    @pytest.mark.parametrize(
        "bad_template",
        [
            r"\Windows\System32\evil.ipt",
            "C:evil.ipt",
            "",
            "   ",
            r"..\outside\evil.ipt",
            "bad\x00tpl.ipt",
        ],
    )
    def test_validate_template_arg_rejects_drive_relative_root_relative_and_empty(
        self, tmp_path: Path, bad_template: str
    ) -> None:
        settings = Settings(mode="isolated", allowed_roots=[tmp_path], lock_dir=tmp_path / "locks")
        with pytest.raises(SafetyError):
            validate_template_arg(bad_template, settings, [DEFAULT_TEMPLATES_ROOT])

    def test_modeling_tools_cannot_write_output_to_read_only_templates_dir(
        self, tmp_path: Path
    ) -> None:
        """Template directories are read-only exempt roots; mutating tools must not write into them."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        src = workspace / "part.ipt"
        src.write_bytes(b"dummy")
        tpl_target = (
            DEFAULT_TEMPLATES_ROOT / "zh-CN" / "Metric" / "__nonexistent_challenger_probe__.ipt"
        )

        settings = Settings(
            mode="isolated",
            allowed_roots=[workspace],
            lock_dir=tmp_path / "locks",
        )
        fake_client = MagicMock(spec=BridgeClient)
        fake_client.is_worker_running = False
        fake_client.inventor_ready = False
        fake_client.call = AsyncMock(
            side_effect=AssertionError("BridgeClient.call must not be reached for template output_path")
        )
        server = create_server(bridge_client=fake_client, settings=settings)

        async def _run() -> None:
            res = await server.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "shell",
                    "params": {"thickness_mm": 2.0},
                    "file_path": str(src),
                    "output_path": str(tpl_target),
                },
            )
            assert res.is_error is True
            assert res.structured_content is not None
            assert res.structured_content["code"] == ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS.value

        anyio.run(_run)

    def test_execute_cow_mutation_cannot_overwrite_read_only_templates_dir(
        self, tmp_path: Path
    ) -> None:
        """execute_cow_mutation must reject writing output_path into Templates outside allowed_roots."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        src = workspace / "part.ipt"
        src.write_bytes(b"dummy")
        tpl_target = (
            DEFAULT_TEMPLATES_ROOT / "zh-CN" / "Metric" / "__nonexistent_challenger_probe__.ipt"
        )

        ctx = WorkerContext(
            settings=Settings(
                mode="isolated",
                allowed_roots=[workspace],
                lock_dir=tmp_path / "locks",
            )
        )
        ctx.ensure_app_fn = MagicMock(return_value=SimpleNamespace(Documents=SimpleNamespace(Count=0)))

        with pytest.raises(InventorHandlerError) as exc_info:
            execute_cow_mutation(
                ctx,
                file_path=str(src),
                doc_name=None,
                output_path=str(tpl_target),
                in_place=False,
                mutator=lambda _app, _doc: {},
            )
        assert exc_info.value.code == ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS


# ---------------------------------------------------------------------------
# 2. com_probe Security, Blocklist & CoW Bypass Regressions
# ---------------------------------------------------------------------------


class TestChallengerComProbeRegressions:
    """Adversarial probes against com_probe path parser, blocklist, and CoW gating."""

    @pytest.mark.parametrize(
        "blocked_member",
        [
            "SaveCopyAs",
            "savecopyas",
            "CopyFile",
            "MoveFile",
            "qUiT",
            "sAvEaS",
            "SaveAs2",
            "SaveAsInventorDWG",
        ],
    )
    def test_com_probe_blocklist_rejects_file_copy_move_and_save_copy_as(
        self, blocked_member: str
    ) -> None:
        with pytest.raises(InventorHandlerError) as exc_info:
            validate_com_probe_policy(
                action="invoke_com",
                path="ActiveDocument",
                operation="call_method",
                member_name=blocked_member,
                args=[],
                allow_write=True,
            )
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    def test_com_probe_allow_write_cannot_target_templates_outside_allowed_roots(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        tpl_target = (
            DEFAULT_TEMPLATES_ROOT / "zh-CN" / "Metric" / "__nonexistent_challenger_probe__.ipt"
        )

        settings = Settings(
            mode="isolated",
            allowed_roots=[workspace],
            lock_dir=tmp_path / "locks",
        )
        fake_client = MagicMock(spec=BridgeClient)
        fake_client.is_worker_running = False
        fake_client.inventor_ready = False
        fake_client.call = AsyncMock(
            side_effect=AssertionError("BridgeClient.call must not be reached for Templates path arg")
        )
        server = create_server(bridge_client=fake_client, settings=settings)

        async def _run() -> None:
            res = await server.call_tool(
                "com_probe",
                {
                    "action": "invoke_com",
                    "root": "app",
                    "path": "TransientObjects",
                    "operation": "call_method",
                    "member_name": "WriteCustomFile",
                    "args": [str(tpl_target)],
                    "allow_write": True,
                },
            )
            assert res.is_error is True
            assert res.structured_content is not None
            assert res.structured_content["code"] == ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS.value

        anyio.run(_run)

    def test_com_probe_root_app_with_file_path_still_enforces_cow(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        src = workspace / "part.ipt"
        src.write_bytes(b"dummy")

        settings = Settings(
            mode="isolated",
            allowed_roots=[workspace],
            lock_dir=tmp_path / "locks",
        )
        fake_client = MagicMock(spec=BridgeClient)
        fake_client.is_worker_running = False
        fake_client.inventor_ready = False
        fake_client.call = AsyncMock(
            side_effect=AssertionError("BridgeClient.call must not be reached without CoW output_path/in_place")
        )
        server = create_server(bridge_client=fake_client, settings=settings)

        async def _run() -> None:
            res = await server.call_tool(
                "com_probe",
                {
                    "action": "invoke_com",
                    "root": "app",
                    "path": "ActiveDocument.ComponentDefinition.Parameters.Item(1)",
                    "operation": "set_property",
                    "member_name": "Expression",
                    "args": ["50 mm"],
                    "allow_write": True,
                    "file_path": str(src),
                },
            )
            assert res.is_error is True
            assert res.structured_content is not None
            assert res.structured_content["code"] == ErrorCode.COW_VIOLATION.value

        anyio.run(_run)

    @pytest.mark.parametrize(
        ("path", "member_name"),
        [
            ("Documents.Item(1).ComponentDefinition.Parameters.Item(1)", "Expression"),
            ("ActiveEditDocument.ComponentDefinition.Parameters.Item(1)", "Expression"),
            ("ActiveView.Document.ComponentDefinition.Parameters.Item(1)", "Expression"),
        ],
    )
    def test_com_probe_root_app_doc_traversal_write_enforces_cow_violation(
        self, tmp_path: Path, path: str, member_name: str
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        settings = Settings(
            mode="isolated",
            allowed_roots=[workspace],
            lock_dir=tmp_path / "locks",
        )
        fake_client = MagicMock(spec=BridgeClient)
        fake_client.is_worker_running = False
        fake_client.inventor_ready = False
        fake_client.call = AsyncMock(
            side_effect=AssertionError("BridgeClient.call must not be reached on root='app' doc write")
        )
        server = create_server(bridge_client=fake_client, settings=settings)

        async def _run() -> None:
            res = await server.call_tool(
                "com_probe",
                {
                    "action": "invoke_com",
                    "root": "app",
                    "path": path,
                    "operation": "set_property",
                    "member_name": member_name,
                    "args": ["50 mm"],
                    "allow_write": True,
                },
            )
            assert res.is_error is True
            assert res.structured_content is not None
            assert res.structured_content["code"] == ErrorCode.COW_VIOLATION.value

        anyio.run(_run)

    @pytest.mark.parametrize(
        ("args", "expected_code"),
        [
            (
                [{"__com_ref__": {"root": "bad_root", "path": "ComponentDefinition"}}],
                ErrorCode.INVALID_PARAMETER,
            ),
            (
                [
                    {
                        "__com_ref__": {
                            "root": "doc",
                            "file_path": r"C:\Windows\System32\evil.ipt",
                            "path": "ComponentDefinition",
                        }
                    }
                ],
                ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS,
            ),
            (
                [{"nested": {"__com_ref__": {"root": "doc", "path": "ActiveDocument.__class__"}}}],
                ErrorCode.INVALID_PARAMETER,
            ),
            (
                [{"__com_ref__": {"root": "doc", "path": "Documents.Open('evil.ipt')"}}],
                ErrorCode.INVALID_PARAMETER,
            ),
            (
                [{"__com_ref__": {"root": "doc", "path": "ComponentDefinition.SaveAs"}}],
                ErrorCode.INVALID_PARAMETER,
            ),
        ],
    )
    def test_validate_com_probe_policy_rejects_invalid_and_nested_com_refs(
        self, tmp_path: Path, args: list, expected_code: ErrorCode
    ) -> None:
        with pytest.raises(InventorHandlerError) as exc_info:
            validate_com_probe_policy(
                action="invoke_com",
                path="ComponentDefinition",
                operation="call_method",
                member_name="CustomCall",
                args=args,
                allow_write=True,
                allowed_roots=[tmp_path],
                exempt_roots=[DEFAULT_TEMPLATES_ROOT],
            )
        assert exc_info.value.code == expected_code

    @pytest.mark.parametrize("frame_attr", ["gi_frame", "cr_frame", "f_globals"])
    def test_validate_com_probe_policy_rejects_frame_introspection_attrs(
        self, frame_attr: str
    ) -> None:
        with pytest.raises(InventorHandlerError) as exc_info:
            validate_com_probe_policy(action="inspect_object", path=f"ComponentDefinition.{frame_attr}")
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

        with pytest.raises(InventorHandlerError) as exc_info_member:
            validate_com_probe_policy(
                action="invoke_com",
                path="ComponentDefinition",
                operation="get_property",
                member_name=frame_attr,
            )
        assert exc_info_member.value.code == ErrorCode.INVALID_PARAMETER

    @pytest.mark.parametrize(
        "edge_path",
        [
            'Sheets.Item("A(1)")',
            'Sheets.Item("A.B")',
            'Sheets.Item("")',
        ],
    )
    def test_parse_com_path_handles_quoted_dots_and_parens(self, edge_path: str) -> None:
        segs = parse_com_path(edge_path)
        assert len(segs) == 2

    @pytest.mark.parametrize(
        "malicious",
        [
            'Sheets.Item("A\\"B")',
            "__class__",
            "ActiveDocument.__dict__",
            "ActiveDocument.__globals__",
            "Documents.Open('a.ipt')",
            "Application.Documents.Open",
        ],
    )
    def test_parse_com_path_and_policy_reject_dunder_escapes_and_open(
        self, malicious: str
    ) -> None:
        with pytest.raises(InventorHandlerError) as exc_info:
            validate_com_probe_policy(action="inspect_object", path=malicious)
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER


# ---------------------------------------------------------------------------
# 3. Schema NaN/Inf, EntitySelector & Unit/Matrix Boundary Regressions
# ---------------------------------------------------------------------------


class TestChallengerSchemaAndUnitRegressions:
    """Probe NaN/Inf rejection across R2-R5 schemas and verify unit/matrix math."""

    @pytest.mark.parametrize(
        ("schema_cls", "kwargs"),
        [
            (QueryTopologyInput, {"normal": [float("nan"), 0.0, 1.0]}),
            (QueryTopologyInput, {"near_point_mm": [float("inf"), 0.0, 0.0]}),
            (QueryTopologyInput, {"max_distance_mm": float("inf")}),
            (EntitySelector, {"kind": "face", "normal": [float("nan"), 0.0, 1.0]}),
            (EntitySelector, {"kind": "face", "max_distance_mm": float("inf")}),
            (ManageAssemblyComponentsInput, {"action": "place", "position_mm": [float("nan"), 0.0, 0.0]}),
            (ManageAssemblyComponentsInput, {"action": "place", "rotation_deg": [0.0, float("inf"), 0.0]}),
            (ManageDrawingSheetsInput, {"action": "add", "size": "Custom", "width_mm": float("inf"), "height_mm": 100.0}),
            (CreateDrawingViewsInput, {"action": "base", "scale": float("inf")}),
            (CreateDrawingViewsInput, {"action": "base", "position_mm": [float("nan"), 10.0]}),
            (AnnotateDrawingInput, {"action": "auto_balloon", "balloon_offset_mm": float("nan")}),
            (ManageSheetMetalInput, {"action": "punch", "punch_angle_deg": float("inf")}),
            (ManagePresentationInput, {"action": "inspect", "end_time_s": float("inf")}),
            (SketchEntitySpec, {"type": "helical_curve", "revolution_count": float("inf")}),
            (UpdateIPropertiesInput, {"properties": {"val": float("nan")}}),
            (UpdateIPropertiesInput, {"custom_properties": {"val": float("inf")}}),
            (CreatePartFeatureInput, {"operation": "fillet_edges", "params": {"radius": float("-inf")}}),
            (
                ExportCadInput,
                {"format": "step", "output_path": "out.stp", "options": {"scale": float("nan")}},
            ),
            (
                ManageDrawingSheetsInput,
                {"action": "populate_title_block", "iproperties": {"x": float("inf")}},
            ),
            (
                AnnotateDrawingInput,
                {"action": "add_dimension", "curve_query": {"radius": float("-inf")}},
            ),
            (
                ManageILogicInput,
                {"action": "run", "rule_name": "R1", "arguments": {"k": float("nan")}},
            ),
            (
                ComProbeInput,
                {"action": "invoke_com", "member_name": "Foo", "args": [float("inf")]},
            ),
        ],
    )
    def test_schemas_reject_non_finite_nan_and_inf(
        self, schema_cls: type, kwargs: dict
    ) -> None:
        with pytest.raises(ValidationError):
            schema_cls(**kwargs)

    def test_parse_angle_rad_edge_expressions(self) -> None:
        fake_uom = MagicMock()
        fake_uom.ConvertUnits.side_effect = lambda val, src, _dst: (
            math.radians(val) if src == "deg" else val
        )

        def _fake_eval(expr: str, _default: str) -> float:
            parts = expr.strip().split()
            if len(parts) == 2 and parts[1] == "deg":
                return math.radians(float(parts[0]))
            if len(parts) == 2 and parts[1] == "rad":
                return float(parts[0])
            raise ValueError(f"Cannot parse {expr!r}")

        fake_uom.GetValueFromExpression.side_effect = _fake_eval

        assert parse_angle_rad(fake_uom, "45 deg") == pytest.approx(math.pi / 4.0)
        assert parse_angle_rad(fake_uom, "0.5 rad") == pytest.approx(0.5)
        for bad in ("abc", "", "   ", None, True, False):
            with pytest.raises(InventorHandlerError) as exc_info:
                parse_angle_rad(fake_uom, bad)
            assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    def test_create_matrix_mm_deg_orthogonality_and_det_plus_one(self) -> None:
        class _FakeTG:
            def CreateMatrix(self):  # noqa: N802
                mat = MagicMock()

                def _set_cs(origin, x_ax, y_ax, z_ax):
                    mat._cs = (origin, x_ax, y_ax, z_ax)

                mat.SetCoordinateSystem.side_effect = _set_cs
                return mat

            def CreatePoint(self, x, y, z):  # noqa: N802
                return (x, y, z)

            def CreateVector(self, x, y, z):  # noqa: N802
                return (x, y, z)

        tg = _FakeTG()
        for rot in (
            [0.0, 0.0, 0.0],
            [90.0, 0.0, 0.0],
            [0.0, 90.0, 0.0],
            [0.0, -90.0, 0.0],
            [0.0, 0.0, 90.0],
            [45.0, 90.0, -135.0],
            [-180.0, 90.0, 180.0],
            [37.5, -123.4, 271.9],
        ):
            mat = create_matrix_mm_deg(tg, [12.5, -34.0, 56.0], rot)
            origin, x, y, z = mat._cs
            assert origin == pytest.approx((1.25, -3.4, 5.6))
            assert sum(a * a for a in x) == pytest.approx(1.0, abs=1e-12)
            assert sum(a * a for a in y) == pytest.approx(1.0, abs=1e-12)
            assert sum(a * a for a in z) == pytest.approx(1.0, abs=1e-12)
            assert sum(a * b for a, b in zip(x, y)) == pytest.approx(0.0, abs=1e-12)
            assert sum(a * b for a, b in zip(y, z)) == pytest.approx(0.0, abs=1e-12)
            assert sum(a * b for a, b in zip(z, x)) == pytest.approx(0.0, abs=1e-12)
            det = (
                x[0] * (y[1] * z[2] - y[2] * z[1])
                - y[0] * (x[1] * z[2] - x[2] * z[1])
                + z[0] * (x[1] * y[2] - x[2] * y[1])
            )
            assert det == pytest.approx(1.0, abs=1e-12)

    def test_add_dimensions_3d_rejects_three_point_angle(self) -> None:
        fake_pt = SimpleNamespace(StartSketchPoint="s", EndSketchPoint="e", Geometry="g")
        fake_coll = SimpleNamespace(Count=2, Item=lambda idx: fake_pt)
        fake_sketch3d = SimpleNamespace(
            Name="Sk3D",
            SketchEntities3D=fake_coll,
            DimensionConstraints3D=MagicMock(),
            Solve=MagicMock(),
        )
        fake_tg = SimpleNamespace(CreatePoint=lambda x, y, z: (x, y, z))
        fake_app = SimpleNamespace(TransientGeometry=fake_tg)
        fake_uom = MagicMock()
        fake_uom.ConvertUnits.side_effect = lambda val, _s, _d: val
        fake_doc = SimpleNamespace(UnitsOfMeasure=fake_uom)

        with pytest.raises(InventorHandlerError) as exc_info:
            _add_dimensions_3d(
                fake_app,
                fake_doc,
                fake_sketch3d,
                [
                    {
                        "type": "three_point_angle",
                        "entity_one": {"index": 1},
                        "entity_two": {"index": 2},
                    }
                ],
            )
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    def test_manage_transactions_lifo_multistep_undo_redo(self, tmp_path: Path) -> None:
        class _FakeColl:
            def __init__(self, items: list) -> None:
                self._items = items

            @property
            def Count(self) -> int:  # noqa: N802
                return len(self._items)

            def Item(self, idx: int):  # noqa: N802
                return self._items[idx - 1]

        class _FakeTM:
            def __init__(self) -> None:
                self._committed: list = []
                self._undone: list = []
                self._next_id = 100
                self.CurrentTransaction = None
                self.CommittedTransactions = _FakeColl(self._committed)
                self.UndoneTransactions = _FakeColl(self._undone)

            def StartTransaction(self, _doc, name: str):  # noqa: N802
                self._next_id += 1
                txn = SimpleNamespace(Id=self._next_id, DisplayName=name)
                self.CurrentTransaction = txn
                return txn

            def EndTransaction(self) -> None:  # noqa: N802
                assert self.CurrentTransaction is not None
                self._committed.append(self.CurrentTransaction)
                self._undone.clear()
                self.CurrentTransaction = None

            def UndoTransaction(self) -> None:  # noqa: N802
                txn = self._committed.pop()
                self._undone.append(txn)

            def RedoTransaction(self) -> None:  # noqa: N802
                txn = self._undone.pop()
                self._committed.append(txn)

        tm = _FakeTM()
        fake_doc = SimpleNamespace(
            InternalName="{DOC-1}",
            DisplayName="Part1.ipt",
            FullFileName="",
            Update2=lambda _force: True,
        )
        fake_app = SimpleNamespace(
            Documents=_FakeColl([fake_doc]),
            ActiveDocument=fake_doc,
            TransactionManager=tm,
        )
        ctx = WorkerContext(
            settings=Settings(
                mode="isolated",
                allowed_roots=[tmp_path],
                lock_dir=tmp_path / "locks",
            )
        )
        ctx.ensure_app_fn = MagicMock(return_value=fake_app)

        # Start & commit T1 and T2
        handle_manage_transactions(ctx, {"action": "start", "display_name": "T1"})
        t1_id = ctx.tracked_transactions[-1]["id"]
        handle_manage_transactions(ctx, {"action": "commit"})

        handle_manage_transactions(ctx, {"action": "start", "display_name": "T2"})
        t2_id = ctx.tracked_transactions[-1]["id"]
        res_c2 = handle_manage_transactions(ctx, {"action": "commit"})
        assert res_c2["committed_count"] == 2
        assert res_c2["undone_count"] == 0

        # Undo 2 steps -> LIFO pops T2 then T1
        res_u2 = handle_manage_transactions(ctx, {"action": "undo", "steps": 2})
        assert res_u2["committed_count"] == 0
        assert res_u2["undone_count"] == 2
        assert [t.Id for t in tm._undone] == [t2_id, t1_id]
        state_by_id = {r["id"]: r["state"] for r in ctx.tracked_transactions}
        assert state_by_id == {t1_id: "undone", t2_id: "undone"}

        # Redo 1 step -> LIFO restores T1 first (most recently undone)
        res_r1 = handle_manage_transactions(ctx, {"action": "redo", "steps": 1})
        assert res_r1["committed_count"] == 1
        assert res_r1["undone_count"] == 1
        assert [t.Id for t in tm._committed] == [t1_id]
        state_by_id = {r["id"]: r["state"] for r in ctx.tracked_transactions}
        assert state_by_id == {t1_id: "committed", t2_id: "undone"}


# ---------------------------------------------------------------------------
# 4. Offline RxInventor.tlb & Real Stdio Protocol Probes
# ---------------------------------------------------------------------------


class TestChallengerOfflineStdioAndTypeLib:
    """Verify real CLI stdio emits strictly JSON-RPC 2.0 and offline RxInventor.tlb works."""

    def test_real_cli_stdio_offline_typelib_and_zero_stdout_pollution(
        self, tmp_path: Path
    ) -> None:
        settings = Settings()
        if not (settings.bin_dir / "RxInventor.tlb").is_file():
            pytest.skip("RxInventor.tlb not present")

        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["INVENTOR_MCP_MODE"] = "isolated"
        env["INVENTOR_MCP_ALLOWED_ROOTS"] = str(tmp_path)
        env["PYTHONPATH"] = str(REPO_ROOT / "src") + (
            os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
        )

        # 1. Raw stdout JSON-RPC framing check on real inventor_mcp CLI
        reqs = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": mcp_types.LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "challenger", "version": "1.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "com_probe",
                    "arguments": {"action": "search_typelib", "query": "ExtrudeFeature"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "com_probe",
                    "arguments": {"action": "inspect_type", "query": "ExtrudeFeature"},
                },
            },
        ]
        proc = subprocess.Popen(
            [sys.executable, "-u", "-m", "inventor_mcp", "--mode", "isolated"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=env,
            cwd=str(REPO_ROOT),
        )
        assert proc.stdin and proc.stdout and proc.stderr
        responses: dict[int, dict] = {}
        try:
            proc.stdin.write(json.dumps(reqs[0]) + "\n")
            proc.stdin.flush()
            while 1 not in responses:
                line = proc.stdout.readline()
                if not line:
                    break
                if line.strip():
                    obj = json.loads(line)
                    assert obj.get("jsonrpc") == "2.0"
                    if "id" in obj:
                        responses[int(obj["id"])] = obj
            for r in reqs[1:]:
                proc.stdin.write(json.dumps(r) + "\n")
            proc.stdin.flush()
            while not {1, 2, 3}.issubset(responses):
                line = proc.stdout.readline()
                if not line:
                    break
                if line.strip():
                    obj = json.loads(line)
                    assert obj.get("jsonrpc") == "2.0"
                    if "id" in obj:
                        responses[int(obj["id"])] = obj
            proc.stdin.close()
            for rem in proc.stdout:
                if rem.strip():
                    assert json.loads(rem).get("jsonrpc") == "2.0"
            rc = proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        assert rc == 0
        assert responses[2]["result"]["structuredContent"]["worker_status"]["status"] == "not_started"
        assert responses[3]["result"]["structuredContent"]["type_info"]["name"] == "ExtrudeFeature"

        # 2. High-level mcp.client.stdio check
        async def _client_check() -> None:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-u", "-m", "inventor_mcp", "--mode", "isolated"],
                env=env,
                cwd=str(REPO_ROOT),
            )
            async with stdio_client(params) as (r, w):
                async with mcp.ClientSession(r, w, read_timeout_seconds=15.0) as sess:
                    await sess.initialize()
                    res = await sess.call_tool(
                        "com_probe",
                        {"action": "inspect_type", "query": "SheetMetalComponentDefinition"},
                    )
                    assert res.is_error is False
                    assert res.structured_content is not None
                    assert res.structured_content["worker_status"]["status"] == "not_started"
                    assert res.structured_content["type_info"]["name"] == "SheetMetalComponentDefinition"

        anyio.run(_client_check)
