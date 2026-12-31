"""Real Autodesk Inventor 2025 E2E tests for R2: 2D/3D Sketch, Topology, Work Geometry & 3D Modeling."""

from __future__ import annotations

import math
from pathlib import Path

import anyio
import pytest

from tests.conftest import (
    assert_tool_ok,
    isolated_e2e_session,
    list_inventor_pids,
    wait_for_pids_gone,
)


async def _run_r2_modeling_e2e(work_dir: Path, pre_pids: set[int]) -> None:
    async with isolated_e2e_session(work_dir, pre_pids) as session:
        # -----------------------------------------------------------------
        # 1. 2D Sketch Constraints & Dimensions -> fully_constrained + Extrude
        #    + query_topology + Work Geometry + Rectangular Pattern + Draft
        # -----------------------------------------------------------------
        part_a = work_dir / "r2_block_features.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(part_a)}
            )
        )

        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "BaseRectSketch",
                    "plane_or_face": "XY",
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )

        # Add 4 explicit lines and constrain them with coincident, horizontal,
        # parallel, perpendicular, ground, and two_point_distance dimensions.
        geom_res = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "BaseRectSketch",
                    "entities": [
                        {"type": "line", "start_mm": [0.0, 0.0], "end_mm": [80.0, 0.0]},
                        {"type": "line", "start_mm": [80.0, 0.0], "end_mm": [80.0, 60.0]},
                        {"type": "line", "start_mm": [80.0, 60.0], "end_mm": [0.0, 60.0]},
                        {"type": "line", "start_mm": [0.0, 60.0], "end_mm": [0.0, 0.0]},
                    ],
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert all(len(grp) >= 1 for grp in geom_res["created_entity_indices"]), (
            f"Empty created_entity_indices group in geom_res: {geom_res}"
        )
        line_indices = [e["index"] for e in geom_res["entities"] if e["type"] == "line"]
        assert len(line_indices) == 4, f"Expected 4 lines in geom_res: {geom_res}"
        l1, l2, l3, l4 = line_indices

        c_res = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_constraints",
                    "sketch_name": "BaseRectSketch",
                    "constraints": [
                        {
                            "type": "coincident",
                            "entity_one": {"index": l1, "sub_point": "end"},
                            "entity_two": {"index": l2, "sub_point": "start"},
                        },
                        {
                            "type": "coincident",
                            "entity_one": {"index": l2, "sub_point": "end"},
                            "entity_two": {"index": l3, "sub_point": "start"},
                        },
                        {
                            "type": "coincident",
                            "entity_one": {"index": l3, "sub_point": "end"},
                            "entity_two": {"index": l4, "sub_point": "start"},
                        },
                        {
                            "type": "coincident",
                            "entity_one": {"index": l4, "sub_point": "end"},
                            "entity_two": {"index": l1, "sub_point": "start"},
                        },
                        {"type": "ground", "entity_one": {"index": l1, "sub_point": "start"}},
                        {"type": "horizontal", "entity_one": {"index": l1}},
                        {"type": "parallel", "entity_one": {"index": l1}, "entity_two": {"index": l3}},
                        {"type": "perpendicular", "entity_one": {"index": l1}, "entity_two": {"index": l2}},
                        {"type": "parallel", "entity_one": {"index": l2}, "entity_two": {"index": l4}},
                    ],
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        line_indices = [e["index"] for e in c_res["entities"] if e["type"] == "line"]
        assert len(line_indices) == 4, f"Expected 4 lines after add_constraints: {c_res}"
        l1, l2, l3, l4 = line_indices

        dim_res = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_dimensions",
                    "sketch_name": "BaseRectSketch",
                    "dimensions": [
                        {
                            "type": "two_point_distance",
                            "entity_one": {"index": l1},
                            "orientation": "horizontal",
                            "parameter_name": "BaseWidth",
                            "value_or_expression": 80.0,
                            "text_pos_mm": [40.0, -10.0],
                        },
                        {
                            "type": "two_point_distance",
                            "entity_one": {"index": l2},
                            "orientation": "vertical",
                            "parameter_name": "BaseHeight",
                            "value_or_expression": 60.0,
                            "text_pos_mm": [90.0, 30.0],
                        },
                    ],
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert dim_res["constraint_status"] == "fully_constrained"
        assert dim_res["profile_count"] >= 1

        solve_res = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "solve_and_inspect",
                    "sketch_name": "BaseRectSketch",
                    "file_path": str(part_a),
                },
            )
        )
        assert solve_res["constraint_status"] == "fully_constrained"

        # 3D Sketch (line_3d + helical_curve)
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_3d",
                    "sketch_name": "HelixSketch3D",
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        s3d_res = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "HelixSketch3D",
                    "entities": [
                        {"type": "line_3d", "start_mm": [0.0, 0.0, 0.0], "end_mm": [0.0, 0.0, 20.0]},
                        {
                            "type": "helical_curve",
                            "shape_type": "pitch_and_revolution",
                            "axis_start_mm": [0.0, 0.0, 0.0],
                            "axis_end_mm": [0.0, 0.0, 10.0],
                            "start_point_mm": [5.0, 0.0, 0.0],
                            "diameter_mm": 10.0,
                            "pitch_mm": 5.0,
                            "revolution_count": 2.0,
                        },
                    ],
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert s3d_res["is_3d"] is True
        assert s3d_res["entity_count"] >= 2
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "delete_sketch",
                    "sketch_name": "HelixSketch3D",
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )

        # Extrude base block: 80 * 60 * 20 = 96000 mm3
        ext_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "BaseBlock",
                    "params": {
                        "sketch_name": "BaseRectSketch",
                        "distance_mm": 20.0,
                        "direction": "positive",
                        "boolean": "new_body",
                    },
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert ext_res["mass_properties"]["volume_mm3"] == pytest.approx(96000.0, rel=1e-3)

        # query_topology: select top face by normal & area, and edges by length
        top_faces = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, 1.0],
                    "min_area_mm2": 4000.0,
                    "file_path": str(part_a),
                },
            )
        )
        assert top_faces["matched_count"] == 1
        top_face_sel = top_faces["items"][0]["selector"]
        assert top_faces["items"][0]["area_mm2"] == pytest.approx(4800.0, rel=1e-3)

        long_edges = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "geometry_type": "line",
                    "min_length_mm": 75.0,
                    "file_path": str(part_a),
                },
            )
        )
        assert long_edges["matched_count"] == 4

        # Work geometry: create plane, axis, point, list, delete
        assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "create_plane",
                    "method": "offset",
                    "name": "TopOffsetPlane",
                    "params": {"plane": top_face_sel, "offset_mm": 15.0},
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "create_axis",
                    "method": "two_points",
                    "name": "CustomZAxis",
                    "params": {"p1": [0.0, 0.0, 0.0], "p2": [0.0, 0.0, 50.0]},
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        wg_pt = assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "create_point",
                    "method": "coordinates",
                    "name": "TempWorkPt",
                    "params": {"xyz_mm": [40.0, 30.0, 20.0]},
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert any(p["name"] == "TempWorkPt" for p in wg_pt["work_points"])
        wg_del = assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "delete",
                    "name": "TempWorkPt",
                    "kind": "work_point",
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert not any(p["name"] == "TempWorkPt" for p in wg_del["work_points"])

        # Add boss on top face + rectangular_pattern (2x2)
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "BossSketch",
                    "plane_or_face": top_face_sel,
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "BossSketch",
                    "entities": [{"type": "rectangle", "p1_mm": [10.0, 10.0], "p2_mm": [20.0, 20.0]}],
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        boss_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "Boss1",
                    "params": {
                        "sketch_name": "BossSketch",
                        "distance_mm": 10.0,
                        "direction": "positive",
                        "boolean": "join",
                    },
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert boss_res["mass_properties"]["volume_mm3"] == pytest.approx(97000.0, rel=1e-3)

        rpat_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "rectangular_pattern",
                    "feature_name": "BossRectPattern",
                    "params": {
                        "features": ["Boss1"],
                        "x_direction": "X",
                        "x_count": 2,
                        "x_spacing_mm": 30.0,
                        "y_direction": "Y",
                        "y_count": 2,
                        "y_spacing_mm": 25.0,
                    },
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert rpat_res["mass_properties"]["volume_mm3"] == pytest.approx(100000.0, rel=1e-3)

        # Draft on +X outer face
        right_faces = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [1.0, 0.0, 0.0],
                    "min_area_mm2": 1000.0,
                    "file_path": str(part_a),
                },
            )
        )
        assert right_faces["matched_count"] >= 1
        draft_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "draft",
                    "feature_name": "SideDraft",
                    "params": {
                        "faces": [right_faces["items"][0]["selector"]],
                        "fixed_plane": "XY",
                        "angle_deg": 3.0,
                    },
                    "file_path": str(part_a),
                    "in_place": True,
                },
            )
        )
        assert draft_res["mass_properties"]["volume_mm3"] != pytest.approx(100000.0, abs=10.0)

        # -----------------------------------------------------------------
        # 2. Shell, Rib, Mirror, and Multi-Body Combine
        # -----------------------------------------------------------------
        part_b = work_dir / "r2_shell_rib_mirror_combine.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(part_b)}
            )
        )
        # L-bracket base 60x40x8
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {
                        "plane": "XY",
                        "width": 60.0,
                        "height": 40.0,
                        "distance": 8.0,
                        "center_x": 30.0,
                        "center_y": 20.0,
                        "feature_name": "LBase",
                    },
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        # Add vertical wall at x=[0..8], y=[0..40], z=[8..38]
        top_b = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, 1.0],
                    "min_area_mm2": 2000.0,
                    "file_path": str(part_b),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "create_plane",
                    "method": "offset",
                    "name": "TopBasePlane",
                    "params": {"plane": "XY", "offset_mm": 8.0},
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "WallSketch",
                    "plane_or_face": "TopBasePlane",
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "WallSketch",
                    "entities": [{"type": "rectangle", "p1_mm": [0.0, 0.0], "p2_mm": [8.0, 40.0]}],
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        wall_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "LWall",
                    "params": {"sketch_name": "WallSketch", "distance_mm": 30.0, "boolean": "join"},
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        vol_before_rib = wall_res["mass_properties"]["volume_mm3"]

        # Create midplane between front/back faces of L-bracket (y=0 and y=40 -> y=20)
        ym_face = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, -1.0, 0.0],
                    "file_path": str(part_b),
                },
            )
        )
        yp_face = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, 1.0, 0.0],
                    "file_path": str(part_b),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "create_plane",
                    "method": "midplane",
                    "name": "CenterYPlane",
                    "params": {
                        "plane_one": ym_face["items"][0]["selector"],
                        "plane_two": yp_face["items"][0]["selector"],
                    },
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        # Inspect CenterYPlane normal via manage_sketch(create_2d) + add diagonal rib line
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "RibSketch",
                    "plane_or_face": "CenterYPlane",
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        # Project the two inner faces or draw explicit coordinates: verify via Rib on XZ-aligned plane
        # Wait: let's add a small boss on top of LBase (at x=[30..40], y=[5..15]) and mirror it across CenterYPlane!
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "BossToMirrorSketch",
                    "plane_or_face": "TopBasePlane",
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "BossToMirrorSketch",
                    "entities": [{"type": "rectangle", "p1_mm": [30.0, 5.0], "p2_mm": [40.0, 15.0]}],
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "SideLug",
                    "params": {"sketch_name": "BossToMirrorSketch", "distance_mm": 8.0, "boolean": "join"},
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        mir_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "mirror",
                    "feature_name": "MirroredLug",
                    "params": {"features": ["SideLug"], "mirror_plane": "CenterYPlane"},
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert mir_res["mass_properties"]["volume_mm3"] == pytest.approx(
            vol_before_rib + 2.0 * (10.0 * 10.0 * 8.0), rel=1e-3
        )

        # Create Rib in the L-bracket corner using projected inner corner edges on RibSketch
        inner_wall_face = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [1.0, 0.0, 0.0],
                    "near_point_mm": [8.0, 20.0, 23.0],
                    "max_distance_mm": 5.0,
                    "file_path": str(part_b),
                },
            )
        )
        assert inner_wall_face["matched_count"] >= 1

        edge_h = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "geometry_type": "line",
                    "near_point_mm": [34.0, 0.0, 8.0],
                    "max_distance_mm": 2.0,
                    "min_length_mm": 40.0,
                    "file_path": str(part_b),
                },
            )
        )
        assert edge_h["matched_count"] >= 1

        edge_v = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "geometry_type": "line",
                    "near_point_mm": [8.0, 0.0, 23.0],
                    "max_distance_mm": 2.0,
                    "min_length_mm": 20.0,
                    "file_path": str(part_b),
                },
            )
        )
        assert edge_v["matched_count"] >= 1

        # Project the two corner edges onto RibSketch (CenterYPlane)
        proj_res = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "RibSketch",
                    "entities": [
                        {"type": "project_entity", "target": edge_h["items"][0]["selector"], "construction": True},
                        {"type": "project_entity", "target": edge_v["items"][0]["selector"], "construction": True},
                    ],
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        # Projected lines give exact sketch coordinates of the inner corner!
        p_ents = proj_res["entities"]
        proj_lines = [pe for pe in p_ents if pe.get("type") == "line"]
        assert len(proj_lines) >= 2, f"Expected 2 projected lines in RibSketch: {proj_res}"
        l_h = proj_lines[0]
        l_v = proj_lines[1]
        hx1, hy1 = l_h["start_mm"]
        hx2, hy2 = l_h["end_mm"]
        vx1, vy1 = l_v["start_mm"]
        vx2, vy2 = l_v["end_mm"]
        # Pick point 12mm along l_h away from intersection and 12mm along l_v away from intersection
        # Line-line intersection:
        denom = (hx1 - hx2) * (vy1 - vy2) - (hy1 - hy2) * (vx1 - vx2)
        assert abs(denom) > 1e-6
        ix = ((hx1 * hy2 - hy1 * hx2) * (vx1 - vx2) - (hx1 - hx2) * (vx1 * vy2 - vy1 * vx2)) / denom
        iy = ((hx1 * hy2 - hy1 * hx2) * (vy1 - vy2) - (hy1 - hy2) * (vx1 * vy2 - vy1 * vx2)) / denom
        # Pick farthest endpoint on l_h and l_v from (ix, iy) and step 15mm toward it
        hd1 = math.hypot(hx1 - ix, hy1 - iy)
        hd2 = math.hypot(hx2 - ix, hy2 - iy)
        h_far = (hx1, hy1) if hd1 >= hd2 else (hx2, hy2)
        h_len = max(hd1, hd2)
        p_rib1 = [ix + 15.0 * (h_far[0] - ix) / h_len, iy + 15.0 * (h_far[1] - iy) / h_len]

        vd1 = math.hypot(vx1 - ix, vy1 - iy)
        vd2 = math.hypot(vx2 - ix, vy2 - iy)
        v_far = (vx1, vy1) if vd1 >= vd2 else (vx2, vy2)
        v_len = max(vd1, vd2)
        p_rib2 = [ix + 15.0 * (v_far[0] - ix) / v_len, iy + 15.0 * (v_far[1] - iy) / v_len]

        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "RibSketch",
                    "entities": [{"type": "line", "start_mm": p_rib1, "end_mm": p_rib2}],
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        vol_pre_rib = mir_res["mass_properties"]["volume_mm3"]
        rib_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "rib",
                    "feature_name": "CornerRib",
                    "params": {
                        "sketch_name": "RibSketch",
                        "thickness_mm": 4.0,
                        "is_rib": True,
                        "extent": "to_next",
                    },
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert rib_res["mass_properties"]["volume_mm3"] > vol_pre_rib

        # Multi-body + combine_bodies
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "SecondBodySketch",
                    "plane_or_face": "XY",
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SecondBodySketch",
                    "entities": [{"type": "rectangle", "p1_mm": [45.0, 15.0], "p2_mm": [65.0, 25.0]}],
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        b2_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "ToolBodyExtrude",
                    "params": {"sketch_name": "SecondBodySketch", "distance_mm": 12.0, "boolean": "new_body"},
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert b2_res["solid_bodies_count"] == 2
        comb_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "combine_bodies",
                    "feature_name": "CombinedBody",
                    "params": {"base_body_index": 1, "tool_body_indices": [2], "operation": "join"},
                    "file_path": str(part_b),
                    "in_place": True,
                },
            )
        )
        assert comb_res["solid_bodies_count"] == 1

        # Clean hollow shell on a dedicated box part_shell
        part_shell = work_dir / "r2_shell_only.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(part_shell)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {"plane": "XY", "width": 50.0, "height": 50.0, "distance": 30.0},
                    "file_path": str(part_shell),
                    "in_place": True,
                },
            )
        )
        sh_top = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {"target": "faces", "normal": [0.0, 0.0, 1.0], "file_path": str(part_shell)},
            )
        )
        sh_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "shell",
                    "feature_name": "BoxShell",
                    "params": {
                        "remove_faces": [sh_top["items"][0]["selector"]],
                        "thickness_mm": 3.0,
                        "direction": "inside",
                    },
                    "file_path": str(part_shell),
                    "in_place": True,
                },
            )
        )
        assert sh_res["mass_properties"]["volume_mm3"] == pytest.approx(
            50.0 * 50.0 * 30.0 - 44.0 * 44.0 * 27.0, rel=1e-2
        )

        # -----------------------------------------------------------------
        # 3. Revolve, Circular Pattern, Thread, Sweep, Loft, Edit/Delete,
        #    Appearance & Model States
        # -----------------------------------------------------------------
        part_c = work_dir / "r2_revolve_sweep_loft_thread_states.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(part_c)}
            )
        )
        # Revolve annular ring: r_in=10, r_out=20, h=30 -> vol = pi*(400-100)*30 = 9000*pi
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "RevolveSketch",
                    "plane_or_face": "XZ",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        rev_geom = assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "RevolveSketch",
                    "entities": [
                        {"type": "line", "start_mm": [0.0, 0.0], "end_mm": [0.0, 30.0], "construction": True},
                        {"type": "rectangle", "p1_mm": [10.0, 0.0], "p2_mm": [20.0, 30.0]},
                    ],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        axis_line_idx = next(
            e["index"] for e in rev_geom["entities"] if e["type"] == "line" and e["construction"]
        )
        rev_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "revolve",
                    "feature_name": "AnnularRevolve",
                    "params": {
                        "sketch_name": "RevolveSketch",
                        "sketch_line_index": axis_line_idx,
                        "full": True,
                        "boolean": "new_body",
                    },
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        expected_rev_vol = math.pi * (20.0**2 - 10.0**2) * 30.0
        assert rev_res["mass_properties"]["volume_mm3"] == pytest.approx(expected_rev_vol, rel=1e-2)

        # Circular pattern of a hole on the revolved ring flange
        ring_top = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, 1.0],
                    "min_area_mm2": 800.0,
                    "file_path": str(part_c),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "PinSketch",
                    "plane_or_face": ring_top["items"][0]["selector"],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "PinSketch",
                    "entities": [{"type": "circle", "center_mm": [15.0, 0.0], "diameter_mm": 4.0}],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        pin_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "extrude_profile",
                    "feature_name": "BoltPin",
                    "params": {"sketch_name": "PinSketch", "distance_mm": 6.0, "boolean": "join"},
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        cpat_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "circular_pattern",
                    "feature_name": "PinCircPattern",
                    "params": {
                        "features": ["BoltPin"],
                        "axis": "Z",
                        "count": 4,
                        "angle_deg": 360.0,
                    },
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert cpat_res["mass_properties"]["volume_mm3"] > pin_res["mass_properties"]["volume_mm3"]

        # Sweep (new_body)
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "SweepProf",
                    "plane_or_face": "XY",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SweepProf",
                    "entities": [{"type": "circle", "center_mm": [35.0, 0.0], "diameter_mm": 6.0}],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_3d",
                    "sketch_name": "SweepPath",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "SweepPath",
                    "entities": [
                        {
                            "type": "spline_3d",
                            "points_mm": [[35.0, 0.0, 0.0], [35.0, 0.0, 20.0], [45.0, 0.0, 40.0]],
                        }
                    ],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        sweep_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "sweep",
                    "feature_name": "SweepTube",
                    "params": {
                        "profile_sketch": "SweepProf",
                        "path_sketch": "SweepPath",
                        "boolean": "new_body",
                    },
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert sweep_res["solid_bodies_count"] == 2

        # Loft (new_body)
        assert_tool_ok(
            await session.call_tool(
                "manage_work_geometry",
                {
                    "action": "create_plane",
                    "method": "offset",
                    "name": "LoftTopPlane",
                    "params": {"plane": "XY", "offset_mm": 25.0},
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "LoftSec1",
                    "plane_or_face": "XY",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "LoftSec1",
                    "entities": [{"type": "circle", "center_mm": [-35.0, 0.0], "diameter_mm": 14.0}],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "create_2d",
                    "sketch_name": "LoftSec2",
                    "plane_or_face": "LoftTopPlane",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_sketch",
                {
                    "action": "add_geometry",
                    "sketch_name": "LoftSec2",
                    "entities": [{"type": "circle", "center_mm": [-35.0, 0.0], "diameter_mm": 6.0}],
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        loft_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "loft",
                    "feature_name": "LoftCone",
                    "params": {
                        "sections": [{"sketch_name": "LoftSec1"}, {"sketch_name": "LoftSec2"}],
                        "boolean": "new_body",
                    },
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert loft_res["solid_bodies_count"] == 3

        # Thread on a 10mm cylinder part
        part_thread = work_dir / "r2_thread_shaft.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(part_thread)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_circle_extrude",
                    "params": {"plane": "XY", "diameter": 10.0, "distance": 25.0, "feature_name": "Shaft"},
                    "file_path": str(part_thread),
                    "in_place": True,
                },
            )
        )
        cyl_faces = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {"target": "faces", "geometry_type": "cylindrical", "file_path": str(part_thread)},
            )
        )
        assert cyl_faces["matched_count"] == 1
        thr_res = assert_tool_ok(
            await session.call_tool(
                "create_advanced_part_feature",
                {
                    "operation": "thread",
                    "feature_name": "M10Thread",
                    "params": {
                        "face": cyl_faces["items"][0]["selector"],
                        "designation": "M10x1.5",
                        "internal": False,
                        "full_length": True,
                    },
                    "file_path": str(part_thread),
                    "in_place": True,
                },
            )
        )
        assert thr_res["unhealthy_features"] == []

        # Edit feature, delete feature, set_appearance, and Model States on part_c
        vol_before_edit = loft_res["mass_properties"]["volume_mm3"]
        edit_res = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "edit_feature",
                    "feature_name": "BoltPin",
                    "feature_updates": {"distance_mm": 12.0},
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert edit_res["mass_properties"]["volume_mm3"] > vol_before_edit

        del_res = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "delete_feature",
                    "feature_name": "LoftCone",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert del_res["mass_properties"]["volume_mm3"] < edit_res["mass_properties"]["volume_mm3"]

        # Discover a valid appearance asset name via com_probe
        asset_probe = assert_tool_ok(
            await session.call_tool(
                "com_probe",
                {
                    "action": "inspect_object",
                    "root": "app",
                    "path": "AssetLibraries.Item(1).AppearanceAssets.Item(1)",
                },
            )
        )
        asset_name = asset_probe["value"].get("DisplayName") or asset_probe["value"].get("Name")
        assert asset_name
        app_res = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "set_appearance",
                    "appearance_name": asset_name,
                    "appearance_target": "document",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert app_res["appearance_applied"]

        # Model states lifecycle
        ms_list = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {"action": "list_model_states", "file_path": str(part_c)},
            )
        )
        default_ms = ms_list["active_model_state"] or ms_list["model_states"][0]

        ms_create = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "create_model_state",
                    "model_state_name": "NoPins",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert "NoPins" in ms_create["model_states"]
        assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "activate_model_state",
                    "model_state_name": "NoPins",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        ms_copy = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "copy_model_state",
                    "model_state_name": "NoPins",
                    "new_model_state_name": "NoPinsCopy",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert "NoPinsCopy" in ms_copy["model_states"]
        ms_act_back = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "activate_model_state",
                    "model_state_name": default_ms,
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert ms_act_back["active_model_state"] == default_ms
        ms_del = assert_tool_ok(
            await session.call_tool(
                "manage_part_features_and_states",
                {
                    "action": "delete_model_state",
                    "model_state_name": "NoPinsCopy",
                    "file_path": str(part_c),
                    "in_place": True,
                },
            )
        )
        assert "NoPinsCopy" not in ms_del["model_states"]


def test_r2_modeling_e2e(tmp_path: Path) -> None:
    """Full R2 real Autodesk Inventor 2025 E2E verification."""
    pre_pids = list_inventor_pids()
    work_dir = tmp_path / "r2_ws"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        anyio.run(_run_r2_modeling_e2e, work_dir, pre_pids)
    finally:
        new_pids = list_inventor_pids() - pre_pids
        if new_pids:
            leftover = wait_for_pids_gone(new_pids, timeout_s=10.0)
            assert not leftover, f"Orphaned Inventor.exe PIDs: {leftover}"
