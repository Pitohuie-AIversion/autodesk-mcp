"""Real Autodesk Inventor 2025 E2E tests for R4: Drawings (.idw/.dwg) & Sheet Metal."""

from __future__ import annotations

import shutil
from pathlib import Path

import anyio
import pytest

from tests.conftest import (
    assert_tool_ok,
    isolated_e2e_session,
    list_inventor_pids,
    wait_for_pids_gone,
)


async def _run_r4_drawing_sheetmetal_e2e(work_dir: Path, pre_pids: set[int]) -> None:
    async with isolated_e2e_session(work_dir, pre_pids) as session:
        # -----------------------------------------------------------------
        # 1. Build real 3D Part & Assembly models for Drawing views/BOM
        # -----------------------------------------------------------------
        plate_ipt = work_dir / "r4_plate.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(plate_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {"plane": "XY", "width": 100.0, "height": 60.0, "distance": 20.0},
                    "file_path": str(plate_ipt),
                    "in_place": True,
                },
            )
        )
        top_face = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {"target": "faces", "normal": [0.0, 0.0, 1.0], "file_path": str(plate_ipt)},
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "HoleSketch",
                    "plane_or_face": top_face["items"][0]["selector"],
                    "file_path": str(plate_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "HoleSketch",
                    "entities": [{"type": "circle", "center_mm": [0.0, 0.0], "diameter_mm": 16.0}],
                    "file_path": str(plate_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "CenterHole",
                    "params": {
                        "sketch_name": "HoleSketch",
                        "extent_type": "through_all",
                        "direction": "negative",
                        "boolean": "cut",
                    },
                    "file_path": str(plate_ipt),
                    "in_place": True,
                },
            )
        )

        bushing_ipt = work_dir / "r4_bushing.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(bushing_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_circle_extrude",
                    "params": {"plane": "XY", "diameter": 16.0, "distance": 30.0},
                    "file_path": str(bushing_ipt),
                    "in_place": True,
                },
            )
        )

        # Long bar for Break View on Sheet 2
        long_bar_ipt = work_dir / "r4_long_bar.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(long_bar_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {"plane": "XY", "width": 200.0, "height": 25.0, "distance": 15.0},
                    "file_path": str(long_bar_ipt),
                    "in_place": True,
                },
            )
        )

        assy_iam = work_dir / "r4_assy.iam"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "assembly", "output_path": str(assy_iam)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(plate_ipt),
                    "position_mm": [0.0, 0.0, 0.0],
                    "grounded": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(bushing_ipt),
                    "position_mm": [0.0, 0.0, 0.0],
                    "grounded": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))

        # -----------------------------------------------------------------
        # 2. Multi-sheet .idw Drawing: Views, Annotations, Parts List, Balloons,
        #    Title Block, PDF & DWG Export
        # -----------------------------------------------------------------
        drawing_idw = work_dir / "r4_assy_drawing.idw"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "drawing", "output_path": str(drawing_idw)}
            )
        )

        # Add Sheet 2, then activate Sheet 1
        sh_add = assert_tool_ok(
            await session.call_tool(
                "manage_drawing_sheets",
                {
                    "action": "add",
                    "sheet_name": "BarBreakSheet",
                    "size": "A3",
                    "orientation": "landscape",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert sh_add["sheet_count"] == 2
        sheet2_name = sh_add["active_sheet_name"]
        assert sheet2_name.startswith("BarBreakSheet")

        # Add & delete a temporary Sheet 3
        sh_tmp = assert_tool_ok(
            await session.call_tool(
                "manage_drawing_sheets",
                {
                    "action": "add",
                    "sheet_name": "TempDeleteSheet",
                    "size": "A4",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert sh_tmp["sheet_count"] == 3
        tmp_sheet_name = sh_tmp["active_sheet_name"]
        sh_del = assert_tool_ok(
            await session.call_tool(
                "manage_drawing_sheets",
                {
                    "action": "delete",
                    "sheet_name": tmp_sheet_name,
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert sh_del["sheet_count"] == 2
        assert tmp_sheet_name not in [s["name"] for s in sh_del["sheets"]]

        assert_tool_ok(
            await session.call_tool(
                "manage_drawing_sheets",
                {
                    "action": "configure_border",
                    "sheet_name": sheet2_name,
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )

        sh1_act = assert_tool_ok(
            await session.call_tool(
                "manage_drawing_sheets",
                {
                    "action": "activate",
                    "sheet_index": 1,
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        sheet1_name = sh1_act["active_sheet_name"]

        # Populate Title Block iProperties on Sheet 1
        tb_res = assert_tool_ok(
            await session.call_tool(
                "manage_drawing_sheets",
                {
                    "action": "populate_title_block",
                    "sheet_name": sheet1_name,
                    "iproperties": {
                        "title": "R4 Assembly Drawing",
                        "part_number": "DWG-R4-001",
                        "author": "InventorMCP",
                    },
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert tb_res["sheet_count"] == 2

        # Base View (front) on Sheet 1
        base_view = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "base",
                    "sheet_name": sheet1_name,
                    "model_file_path": str(assy_iam),
                    "position_mm": [110.0, 180.0],
                    "scale": 1.0,
                    "orientation": "front",
                    "view_style": "hidden_line",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        base_vname = base_view["view_name"]
        assert base_view["curve_count"] > 0

        # Projected Views (top & right)
        proj_top = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "projected",
                    "sheet_name": sheet1_name,
                    "parent_view_name": base_vname,
                    "direction": "top",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert proj_top["curve_count"] > 0

        proj_right = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "projected",
                    "sheet_name": sheet1_name,
                    "parent_view_name": base_vname,
                    "direction": "right",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert proj_right["curve_count"] > 0

        # Section View cutting vertically through Base View center
        bx, by = base_view["center_mm"]
        sec_view = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "section",
                    "sheet_name": sheet1_name,
                    "parent_view_name": base_vname,
                    "section_line_points_mm": [[bx, by + 40.0], [bx, by - 40.0]],
                    "position_mm": [320.0, 180.0],
                    "view_label": "A",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert sec_view["curve_count"] > 0

        # Detail View around Base View center
        det_view = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "detail",
                    "sheet_name": sheet1_name,
                    "parent_view_name": base_vname,
                    "detail_circular": True,
                    "detail_center_mm": [bx, by],
                    "detail_radius_mm": 12.0,
                    "position_mm": [320.0, 90.0],
                    "scale": 2.0,
                    "view_label": "B",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert det_view["curve_count"] > 0

        # Break View on Sheet 2
        bar_base = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "base",
                    "sheet_name": sheet2_name,
                    "model_file_path": str(long_bar_ipt),
                    "position_mm": [200.0, 150.0],
                    "scale": 1.0,
                    "orientation": "front",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        bar_break = assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "break",
                    "sheet_name": sheet2_name,
                    "parent_view_name": bar_base["view_name"],
                    "break_orientation": "horizontal",
                    "break_gap_mm": 8.0,
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert bar_break["width_mm"] < bar_base["width_mm"]

        # Annotations on Sheet 1: Dimensions, Centerlines, Surface Texture, GD&T, Parts List, Balloons
        assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "retrieve_dimensions",
                    "sheet_name": sheet1_name,
                    "view_name": base_vname,
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        dim_add = assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "add_dimension",
                    "sheet_name": sheet1_name,
                    "view_name": base_vname,
                    "dimension_type": "linear",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert dim_add["dimension_count"] >= 1

        cl_res = assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "add_centerlines",
                    "sheet_name": sheet1_name,
                    "view_name": proj_top["view_name"],
                    "centerline_mode": "automated",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert cl_res["created_count"] >= 1
        st_res = assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "add_surface_texture",
                    "sheet_name": sheet1_name,
                    "view_name": base_vname,
                    "roughness_ra": "1.6",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert st_res["created_count"] >= 1
        gdt_res = assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "add_gdt",
                    "sheet_name": sheet1_name,
                    "view_name": base_vname,
                    "gdt_symbol": "perpendicularity",
                    "gdt_tolerance": "0.05",
                    "datum_a": "A",
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert gdt_res["created_count"] >= 1
        pl_res = assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "insert_parts_list",
                    "sheet_name": sheet1_name,
                    "view_name": base_vname,
                    "parts_list_level": "structured",
                    "position_mm": [390.0, 260.0],
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert pl_res["parts_list_rows_count"] >= 2

        bl_res = assert_tool_ok(
            await session.call_tool(
                "annotate_drawing",
                {
                    "action": "auto_balloon",
                    "sheet_name": sheet1_name,
                    "view_name": base_vname,
                    "file_path": str(drawing_idw),
                    "in_place": True,
                },
            )
        )
        assert bl_res["balloon_count"] >= 1

        # Verify inspect_model reports sheets, views, parts lists, balloons, dimensions
        dwg_inspect = assert_tool_ok(
            await session.call_tool("inspect_model", {"file_path": str(drawing_idw)})
        )
        assert dwg_inspect["document_type"] == "drawing"
        assert len(dwg_inspect["sheets"]) == 2
        s1_info = dwg_inspect["sheets"][0]
        assert len(s1_info["views"]) >= 5
        assert s1_info["parts_lists_count"] >= 1
        assert s1_info["balloons_count"] >= 1
        assert s1_info["dimensions_count"] >= 1

        # Export PDF & DWG
        pdf_out = work_dir / "r4_assy_drawing.pdf"
        assert_tool_ok(
            await session.call_tool(
                "export_cad",
                {"format": "pdf", "file_path": str(drawing_idw), "output_path": str(pdf_out)},
                read_timeout_seconds=180.0,
            )
        )
        assert pdf_out.is_file() and pdf_out.stat().st_size > 2048
        assert pdf_out.read_bytes().startswith(b"%PDF")

        dwg_out = work_dir / "r4_assy_drawing_export.dwg"
        assert_tool_ok(
            await session.call_tool(
                "export_cad",
                {"format": "dwg", "file_path": str(drawing_idw), "output_path": str(dwg_out)},
                read_timeout_seconds=180.0,
            )
        )
        assert dwg_out.is_file() and dwg_out.stat().st_size > 2048

        # Also verify native .dwg drawing creation with GB.dwg template
        native_dwg = work_dir / "r4_native.dwg"
        assert_tool_ok(
            await session.call_tool(
                "create_document",
                {
                    "doc_type": "drawing",
                    "template": r"Metric\GB.dwg",
                    "output_path": str(native_dwg),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_drawing_views",
                {
                    "action": "base",
                    "model_file_path": str(plate_ipt),
                    "position_mm": [150.0, 150.0],
                    "scale": 1.0,
                    "file_path": str(native_dwg),
                    "in_place": True,
                },
            )
        )
        native_inspect = assert_tool_ok(
            await session.call_tool("inspect_model", {"file_path": str(native_dwg)})
        )
        assert len(native_inspect["sheets"][0]["views"]) >= 1

        # -----------------------------------------------------------------
        # 3. Sheet Metal: convert_to_sheet_metal, Rules/K-Factor, Face,
        #    Flange, ContourFlange, Bend, Hem, Cut, Punch, Flat Pattern & DXF/DWG Export
        # -----------------------------------------------------------------
        sm_conv_ipt = work_dir / "r4_convert_to_sm.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(sm_conv_ipt)}
            )
        )
        conv_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "convert_to_sheet_metal",
                    "rule_name": "Default_mm",
                    "thickness_mm": 1.5,
                    "file_path": str(sm_conv_ipt),
                    "in_place": True,
                },
            )
        )
        assert conv_res["is_sheet_metal"] is True
        assert conv_res["thickness_mm"] == pytest.approx(1.5, abs=1e-4)

        sm_ipt = work_dir / "r4_sheet_metal.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "sheet_metal", "output_path": str(sm_ipt)}
            )
        )

        rules_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal", {"action": "list_rules", "file_path": str(sm_ipt)}
            )
        )
        assert rules_res["is_sheet_metal"] is True
        assert len(rules_res["available_rules"]) >= 1

        # Switch rule (using English alias against zh-CN Inventor) & custom K-factor
        set_rule_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "set_rule",
                    "rule_name": "Default_mm",
                    "unfold_method_name": "Default_KFactor",
                    "k_factor": 0.38,
                    "thickness_mm": 2.0,
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )
        assert set_rule_res["k_factor"] == pytest.approx(0.38, abs=1e-4)
        assert set_rule_res["thickness_mm"] == pytest.approx(2.0, abs=1e-4)

        # Base Face 120 x 80 mm
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "SMBaseSketch",
                    "plane_or_face": "XY",
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SMBaseSketch",
                    "entities": [{"type": "rectangle", "p1_mm": [0.0, 0.0], "p2_mm": [120.0, 80.0]}],
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "face",
                    "sketch_name": "SMBaseSketch",
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )

        # Flange along y=0 edge (length 120 mm, at z=2.0 mm)
        flange_edge = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "geometry_type": "line",
                    "min_length_mm": 115.0,
                    "near_point_mm": [60.0, 0.0, 2.0],
                    "max_distance_mm": 5.0,
                    "file_path": str(sm_ipt),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "flange",
                    "edges": [flange_edge["items"][0]["selector"]],
                    "height_mm": 25.0,
                    "angle_deg": 90.0,
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )

        # Hem along opposite y=80 edge (length 120 mm, z=2.0 mm)
        hem_edge = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "geometry_type": "line",
                    "min_length_mm": 115.0,
                    "near_point_mm": [60.0, 80.0, 2.0],
                    "max_distance_mm": 5.0,
                    "file_path": str(sm_ipt),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "hem",
                    "edges": [hem_edge["items"][0]["selector"]],
                    "hem_type": "single",
                    "gap_mm": 1.0,
                    "hem_length_mm": 8.0,
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )

        # Cutout (20x20 rectangle) on top face of base plate
        sm_top_face = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, 1.0],
                    "min_area_mm2": 5000.0,
                    "file_path": str(sm_ipt),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "SMCutSketch",
                    "plane_or_face": "XY",
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SMCutSketch",
                    "entities": [{"type": "rectangle", "p1_mm": [20.0, 25.0], "p2_mm": [40.0, 45.0]}],
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "cut",
                    "sketch_name": "SMCutSketch",
                    "through_all": True,
                    "flange_direction": "positive",
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )

        # Bend (fold) on a clean planar sheet face before full-edge perpendicular flanges/hems
        sm_bend_ipt = work_dir / "r4_fold_bend.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "sheet_metal", "output_path": str(sm_bend_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "SMBendBaseSk",
                    "plane_or_face": "XY",
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SMBendBaseSk",
                    "entities": [{"type": "rectangle", "p1_mm": [0.0, 0.0], "p2_mm": [120.0, 80.0]}],
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "face",
                    "sketch_name": "SMBendBaseSk",
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        sm_bend_top = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, 1.0],
                    "min_area_mm2": 5000.0,
                    "file_path": str(sm_bend_ipt),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "SMBendLineSketch",
                    "plane_or_face": sm_bend_top["items"][0]["selector"],
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SMBendLineSketch",
                    "entities": [{"type": "line", "start_mm": [95.0, 0.0], "end_mm": [95.0, 80.0]}],
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "bend",
                    "bend_line_sketch": "SMBendLineSketch",
                    "angle_deg": 45.0,
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        bend_fp = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "generate_flat_pattern",
                    "file_path": str(sm_bend_ipt),
                    "in_place": True,
                },
            )
        )
        assert bend_fp["has_flat_pattern"] is True
        assert bend_fp["flat_pattern_extents_mm"]["bend_count"] >= 1.0

        # Punch tool if Catalog Punch .ide exists
        catalog_punch = Path(
            r"C:\Users\Public\Documents\Autodesk\Inventor 2025\Catalog\Punches\Round Emboss.ide"
        )
        if catalog_punch.is_file():
            local_punch = work_dir / "Round Emboss.ide"
            shutil.copy2(catalog_punch, local_punch)
            assert_tool_ok(
                await session.call_tool(
                    "manage_sheet_metal",
                    {
                        "action": "punch",
                        "punch_ide_path": str(local_punch),
                        "points_mm": [[65.0, 40.0]],
                        "file_path": str(sm_ipt),
                        "in_place": True,
                    },
                )
            )

        # Contour flange on a clean second sheet metal part
        sm_cf_ipt = work_dir / "r4_contour_flange.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "sheet_metal", "output_path": str(sm_cf_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "ContourSk",
                    "plane_or_face": "XY",
                    "file_path": str(sm_cf_ipt),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "ContourSk",
                    "entities": [
                        {"type": "line", "start_mm": [0.0, 0.0], "end_mm": [40.0, 0.0]},
                        {"type": "line", "start_mm": [40.0, 0.0], "end_mm": [40.0, 25.0]},
                    ],
                    "file_path": str(sm_cf_ipt),
                    "in_place": True,
                },
            )
        )
        cf_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "contour_flange",
                    "sketch_name": "ContourSk",
                    "height_mm": 50.0,
                    "file_path": str(sm_cf_ipt),
                    "in_place": True,
                },
            )
        )
        assert cf_res["is_sheet_metal"] is True

        # Generate Flat Pattern + Export DXF & DWG on sm_ipt
        fp_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "generate_flat_pattern",
                    "file_path": str(sm_ipt),
                    "in_place": True,
                },
            )
        )
        assert fp_res["has_flat_pattern"] is True
        assert fp_res["flat_pattern_extents_mm"]["length_mm"] > 100.0
        assert fp_res["flat_pattern_extents_mm"]["width_mm"] > 70.0
        assert fp_res["flat_pattern_extents_mm"]["bend_count"] >= 2.0

        sm_dxf = work_dir / "r4_flat_pattern.dxf"
        dxf_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "export_flat_pattern",
                    "export_format": "dxf",
                    "export_output_path": str(sm_dxf),
                    "file_path": str(sm_ipt),
                },
                read_timeout_seconds=180.0,
            )
        )
        assert sm_dxf.is_file() and dxf_res["exported_size_bytes"] > 512
        assert "SECTION" in sm_dxf.read_text(encoding="utf-8", errors="ignore")

        sm_dwg = work_dir / "r4_flat_pattern.dwg"
        dwg_res = assert_tool_ok(
            await session.call_tool(
                "manage_sheet_metal",
                {
                    "action": "export_flat_pattern",
                    "export_format": "dwg",
                    "export_output_path": str(sm_dwg),
                    "file_path": str(sm_ipt),
                },
                read_timeout_seconds=180.0,
            )
        )
        assert sm_dwg.is_file() and dwg_res["exported_size_bytes"] > 512


def test_r4_drawing_sheetmetal_e2e(tmp_path: Path) -> None:
    """Full R4 real Autodesk Inventor 2025 E2E verification."""
    pre_pids = list_inventor_pids()
    work_dir = tmp_path / "r4_ws"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        anyio.run(_run_r4_drawing_sheetmetal_e2e, work_dir, pre_pids)
    finally:
        new_pids = list_inventor_pids() - pre_pids
        if new_pids:
            leftover = wait_for_pids_gone(new_pids, timeout_s=10.0)
            assert not leftover, f"Orphaned Inventor.exe PIDs: {leftover}"
