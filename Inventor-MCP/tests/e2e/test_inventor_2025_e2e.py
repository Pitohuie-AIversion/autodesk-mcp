"""Real Autodesk Inventor 2025 End-to-End tests over real MCP stdio_client."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import mcp
import pytest
from mcp.client.stdio import StdioServerParameters, stdio_client
from PIL import Image

from inventor_mcp.config import probe_local_installation
from inventor_mcp.safety import compute_sha256
from tests.conftest import (
    EXPECTED_TOOL_NAMES,
    REPO_ROOT,
    assert_tool_error,
    assert_tool_ok,
    list_inventor_pids,
)


def _e2e_server_params(allowed_root: Path, lock_dir: Path) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["INVENTOR_MCP_MODE"] = "isolated"
    env["INVENTOR_MCP_ALLOWED_ROOTS"] = str(allowed_root)
    env["INVENTOR_MCP_LOCK_DIR"] = str(lock_dir)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return StdioServerParameters(
        command=sys.executable,
        args=["-u", "-m", "inventor_mcp"],
        env=env,
        cwd=str(REPO_ROOT),
    )


def _wait_for_pids_gone(pids_to_wait: set[int], timeout_s: float = 15.0) -> set[int]:
    """Poll briefly until none of ``pids_to_wait`` remain running."""
    deadline = time.monotonic() + timeout_s
    remaining = list_inventor_pids() & pids_to_wait
    while remaining and time.monotonic() < deadline:
        time.sleep(0.25)
        remaining = list_inventor_pids() & pids_to_wait
    return remaining


def _create_assembly_fixture_via_com(
    part_path: Path,
    assy_path: Path,
    part_template: str,
    assy_template: str,
) -> None:
    """One-time isolated COM setup to place a real part occurrence into ``assy_path``."""
    import pythoncom
    import win32com.client
    import win32process

    pre_pids = list_inventor_pids()
    pythoncom.CoInitialize()
    app = None
    owned_pid: int | None = None
    try:
        try:
            app = win32com.client.DispatchEx("Inventor.Application")
        except Exception:
            app = win32com.client.Dispatch("Inventor.Application")

        deadline = time.monotonic() + 90.0
        while time.monotonic() < deadline:
            pythoncom.PumpWaitingMessages()
            try:
                if bool(app.Ready):
                    break
            except Exception:
                pass
            time.sleep(0.2)
        else:
            raise TimeoutError("Timed out waiting for Inventor.Application.Ready in fixture setup")

        hwnd = int(getattr(app, "MainFrameHWND", 0) or 0)
        if hwnd:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid and pid not in pre_pids:
                owned_pid = int(pid)
        if owned_pid is None:
            new_pids = list_inventor_pids() - pre_pids
            if len(new_pids) == 1:
                owned_pid = next(iter(new_pids))

        if owned_pid is None:
            raise RuntimeError("Fixture COM setup bound to pre-existing Inventor.exe; aborting")

        app.Visible = False
        app.SilentOperation = True

        part_doc = app.Documents.Add(12290, part_template, False)
        part_doc.SaveAs(str(part_path), False)
        part_doc.Close(True)

        assy_doc = app.Documents.Add(12291, assy_template, False)
        matrix = app.TransientGeometry.CreateMatrix()
        assy_doc.ComponentDefinition.Occurrences.Add(str(part_path), matrix)
        assy_doc.SaveAs(str(assy_path), False)
        assy_doc.Close(True)
    finally:
        if app is not None and owned_pid is not None:
            try:
                app.Quit()
            except Exception:
                pass
        app = None
        pythoncom.CoUninitialize()
        if owned_pid is not None:
            leftover = _wait_for_pids_gone({owned_pid}, timeout_s=10.0)
            if leftover:
                subprocess.run(
                    ["taskkill", "/PID", str(owned_pid), "/F"],
                    capture_output=True,
                    check=False,
                    timeout=5,
                )
                _wait_for_pids_gone({owned_pid}, timeout_s=5.0)


async def _run_full_e2e_journey(work_dir: Path, pre_pids: set[int]) -> None:
    lock_dir = work_dir / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    params = _e2e_server_params(allowed_root=work_dir, lock_dir=lock_dir)

    probe = probe_local_installation(include_templates=True, include_translators=False)
    part_tpl = probe["templates"]["part"]
    assy_tpl = probe["templates"]["assembly"]

    fixture_part = work_dir / "fixture_component.ipt"
    test_assy = work_dir / "test_assy.iam"
    _create_assembly_fixture_via_com(fixture_part, test_assy, part_tpl, assy_tpl)
    assert fixture_part.is_file() and test_assy.is_file()

    async with stdio_client(params) as (read_stream, write_stream):
        async with mcp.ClientSession(
            read_stream, write_stream, read_timeout_seconds=180.0
        ) as session:
            # -----------------------------------------------------------------
            # Test 1: Handshake, tools/list, inspect_environment & manage_session
            # -----------------------------------------------------------------
            init_res = await session.initialize()
            assert init_res.server_info is not None

            tools_res = await session.list_tools()
            tool_names = {t.name for t in tools_res.tools}
            assert tool_names == EXPECTED_TOOL_NAMES

            env_pre = assert_tool_ok(await session.call_tool("inspect_environment", {}))
            assert env_pre["installed"] is True
            assert env_pre["version"]["major"] == 29
            assert str(env_pre["version"]["display"]).startswith("2025")
            assert env_pre["locale"] == "zh-CN"
            assert "part" in env_pre["templates"]

            connect_res = assert_tool_ok(
                await session.call_tool(
                    "manage_session",
                    {"action": "connect", "mode": "isolated", "visible": False, "silent": True},
                    read_timeout_seconds=180.0,
                )
            )
            ws = connect_res["worker_status"]
            assert ws["status"] == "ready"
            assert ws["mode"] == "isolated"
            assert ws["owned_process"] is True
            assert isinstance(ws["pid"], int) and ws["pid"] not in pre_pids

            env_post = assert_tool_ok(await session.call_tool("inspect_environment", {}))
            assert env_post["worker_status"]["status"] == "ready"
            translator_formats = {
                t.get("format") for t in env_post["translators"] if t.get("format")
            }
            assert {"step", "stl", "pdf"}.issubset(translator_formats)

            # -----------------------------------------------------------------
            # Test 2: Parametric 3D Part Lifecycle + CoW + iProperties + Exports + PNG
            # -----------------------------------------------------------------
            base_plate = work_dir / "base_plate.ipt"
            created_part = assert_tool_ok(
                await session.call_tool(
                    "create_document",
                    {"doc_type": "part", "output_path": str(base_plate)},
                )
            )
            assert created_part["saved_to_disk"] is True
            assert base_plate.is_file()

            extrude_res = assert_tool_ok(
                await session.call_tool(
                    "create_part_feature",
                    {
                        "operation": "sketch_rectangle_extrude",
                        "params": {
                            "plane": "XY",
                            "width": 100.0,
                            "height": 60.0,
                            "distance": 20.0,
                            "boolean": "new_body",
                            "direction": "positive",
                            "feature_name": "BasePlateExtrude",
                        },
                        "file_path": str(base_plate),
                        "in_place": True,
                    },
                )
            )
            assert extrude_res["saved_to_disk"] is True

            mass_before_fillet = assert_tool_ok(
                await session.call_tool("get_mass_properties", {"file_path": str(base_plate)})
            )
            assert mass_before_fillet["volume_cm3"] == pytest.approx(120.0, rel=1e-3)
            assert mass_before_fillet["volume_mm3"] == pytest.approx(120000.0, rel=1e-3)

            fillet_res = assert_tool_ok(
                await session.call_tool(
                    "create_part_feature",
                    {
                        "operation": "fillet_edges",
                        "params": {
                            "radius": 2.0,
                            "edge_selection": "all",
                            "feature_name": "PlateEdgeFillet",
                        },
                        "file_path": str(base_plate),
                        "in_place": True,
                    },
                )
            )
            assert fillet_res["saved_to_disk"] is True

            mass_after_fillet = assert_tool_ok(
                await session.call_tool("get_mass_properties", {"file_path": str(base_plate)})
            )
            assert 0.0 < mass_after_fillet["volume_mm3"] < mass_before_fillet["volume_mm3"]

            part_inspect = assert_tool_ok(
                await session.call_tool("inspect_model", {"file_path": str(base_plate)})
            )
            assert part_inspect["document_type"] == "part"
            assert part_inspect["solid_bodies_count"] >= 1
            assert len(part_inspect["part_features"]) >= 2
            assert len(part_inspect["sketches"]) >= 1
            assert part_inspect["unhealthy_features"] == []

            # Close all docs cleanly before CoW disk verification
            assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))
            base_sha256 = compute_sha256(base_plate)

            params_res = assert_tool_ok(
                await session.call_tool(
                    "get_parameters",
                    {"file_path": str(base_plate), "filter_type": "model"},
                )
            )
            dist_param = next(
                (
                    p
                    for p in params_res["parameters"]
                    if isinstance(p.get("value"), (int, float))
                    and abs(float(p["value"]) - 20.0) < 1e-3
                ),
                None,
            )
            assert dist_param is not None, (
                f"Could not locate 20mm extrusion parameter in {params_res['parameters']}"
            )
            target_param_name = dist_param["name"]

            modified_plate = work_dir / "modified_plate.ipt"
            cow_update = assert_tool_ok(
                await session.call_tool(
                    "update_parameters",
                    {
                        "updates": [{"name": target_param_name, "expression": "40 mm"}],
                        "file_path": str(base_plate),
                        "output_path": str(modified_plate),
                        "in_place": False,
                        "rebuild": True,
                    },
                )
            )
            assert cow_update["saved_to_disk"] is True
            assert modified_plate.is_file()
            assert compute_sha256(base_plate) == base_sha256
            assert compute_sha256(modified_plate) != base_sha256

            mod_params = assert_tool_ok(
                await session.call_tool("get_parameters", {"file_path": str(modified_plate)})
            )
            updated_entry = next(
                p for p in mod_params["parameters"] if p["name"] == target_param_name
            )
            assert float(updated_entry["value"]) == pytest.approx(40.0, abs=1e-3)

            mass_modified = assert_tool_ok(
                await session.call_tool("get_mass_properties", {"file_path": str(modified_plate)})
            )
            assert mass_modified["volume_mm3"] > mass_after_fillet["volume_mm3"] * 1.8

            # iProperties update & readback
            assert_tool_ok(
                await session.call_tool(
                    "update_iproperties",
                    {
                        "properties": {
                            "part_number": "INV-MCP-E2E-001",
                            "title": "Test Plate",
                            "author": "InventorMCP",
                        },
                        "custom_properties": {"Project": "InventorMCP"},
                        "file_path": str(modified_plate),
                        "in_place": True,
                    },
                )
            )
            iprops = assert_tool_ok(
                await session.call_tool("get_iproperties", {"file_path": str(modified_plate)})
            )
            assert iprops["design_tracking"]["part_number"] == "INV-MCP-E2E-001"
            assert iprops["summary"]["title"] == "Test Plate"
            assert iprops["summary"]["author"] == "InventorMCP"
            assert iprops["custom"]["Project"] == "InventorMCP"

            # STEP & STL exports from modified_plate.ipt
            step_out = work_dir / "modified_plate.stp"
            assert_tool_ok(
                await session.call_tool(
                    "export_cad",
                    {
                        "format": "step",
                        "file_path": str(modified_plate),
                        "output_path": str(step_out),
                    },
                    read_timeout_seconds=180.0,
                )
            )
            assert step_out.is_file() and step_out.stat().st_size > 1024
            assert "ISO-10303-21" in step_out.read_text(encoding="utf-8", errors="ignore")

            stl_out = work_dir / "modified_plate.stl"
            assert_tool_ok(
                await session.call_tool(
                    "export_cad",
                    {
                        "format": "stl",
                        "file_path": str(modified_plate),
                        "output_path": str(stl_out),
                    },
                    read_timeout_seconds=180.0,
                )
            )
            assert stl_out.is_file() and stl_out.stat().st_size > 1024

            # Drawing (.idw) creation, inspection, and PDF export
            drawing_doc = work_dir / "test_drawing.idw"
            assert_tool_ok(
                await session.call_tool(
                    "create_document",
                    {"doc_type": "drawing", "output_path": str(drawing_doc)},
                )
            )
            assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))
            drawing_inspect = assert_tool_ok(
                await session.call_tool("inspect_model", {"file_path": str(drawing_doc)})
            )
            assert drawing_inspect["document_type"] == "drawing"
            assert len(drawing_inspect["sheets"]) >= 1

            pdf_out = work_dir / "test_drawing.pdf"
            assert_tool_ok(
                await session.call_tool(
                    "export_cad",
                    {
                        "format": "pdf",
                        "file_path": str(drawing_doc),
                        "output_path": str(pdf_out),
                    },
                    read_timeout_seconds=180.0,
                )
            )
            assert pdf_out.is_file() and pdf_out.stat().st_size > 1024
            assert pdf_out.read_bytes().startswith(b"%PDF")

            # Viewport PNG render
            png_out = work_dir / "modified_plate.png"
            render_res = assert_tool_ok(
                await session.call_tool(
                    "render_viewport",
                    {
                        "file_path": str(modified_plate),
                        "output_path": str(png_out),
                        "orientation": "iso_top_right",
                        "width": 640,
                        "height": 480,
                    },
                )
            )
            assert render_res["width"] == 640 and render_res["height"] == 480
            assert png_out.is_file() and png_out.read_bytes().startswith(b"\x89PNG")
            with Image.open(png_out) as img:
                assert img.size == (640, 480)

            # -----------------------------------------------------------------
            # Test 3: Real Assembly Inspection & BOM + Negative Structured Errors
            # -----------------------------------------------------------------
            assy_inspect = assert_tool_ok(
                await session.call_tool("inspect_model", {"file_path": str(test_assy)})
            )
            assert assy_inspect["document_type"] == "assembly"
            assert len(assy_inspect["occurrences"]) == 1
            assert "fixture_component.ipt" in assy_inspect["occurrences"][0]["definition_file"]

            bom_res = assert_tool_ok(
                await session.call_tool(
                    "get_assembly_bom",
                    {"file_path": str(test_assy), "view_type": "structured"},
                )
            )
            assert bom_res["total_rows"] >= 1
            assert len(bom_res["rows"]) >= 1

            # Negative E2E cases
            missing_err = await session.call_tool(
                "open_document", {"file_path": str(work_dir / "nonexistent_part.ipt")}
            )
            assert_tool_error(missing_err, expected_code="MODEL_NOT_FOUND")

            cow_err = await session.call_tool(
                "update_parameters",
                {
                    "updates": [{"name": target_param_name, "expression": "30 mm"}],
                    "file_path": str(base_plate),
                    "output_path": str(base_plate),
                },
            )
            assert_tool_error(cow_err, expected_code="COW_VIOLATION")

            bad_expr_err = await session.call_tool(
                "update_parameters",
                {
                    "updates": [{"name": target_param_name, "expression": "???invalid"}],
                    "file_path": str(base_plate),
                    "output_path": str(work_dir / "bad_expr_out.ipt"),
                },
            )
            assert_tool_error(bad_expr_err, expected_code="INVALID_PARAMETER")

            outside_err = await session.call_tool(
                "open_document",
                {"file_path": r"C:\Windows\System32\drivers\etc\hosts"},
            )
            assert_tool_error(outside_err, expected_code="PATH_OUTSIDE_ALLOWED_ROOTS")

            # Clean worker shutdown before stdio teardown
            close_res = assert_tool_ok(
                await session.call_tool(
                    "manage_session", {"action": "close_worker"}, read_timeout_seconds=60.0
                )
            )
            assert close_res["worker_status"]["status"] == "not_started"


def test_inventor_2025_end_to_end_lifecycle_and_hygiene(tmp_path: Path) -> None:
    """Execute full real-Inventor 2025 MCP lifecycle and verify zero orphaned processes."""
    pre_pids = list_inventor_pids()
    work_dir = tmp_path / "e2e_ws"
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        anyio.run(_run_full_e2e_journey, work_dir, pre_pids)
    finally:
        new_pids = list_inventor_pids() - pre_pids
        if new_pids:
            leftover = _wait_for_pids_gone(new_pids, timeout_s=10.0)
            assert not leftover, (
                f"Orphaned Inventor.exe processes remained after E2E teardown: {leftover}"
            )
