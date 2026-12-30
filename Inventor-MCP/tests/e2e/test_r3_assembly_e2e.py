"""Real Autodesk Inventor 2025 E2E tests for R3: Assembly Editing, Constraints, Joints, Analysis & Import."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest

from tests.conftest import (
    assert_tool_ok,
    isolated_e2e_session,
    list_inventor_pids,
    wait_for_pids_gone,
)


async def _run_r3_assembly_e2e(work_dir: Path, pre_pids: set[int]) -> None:
    async with isolated_e2e_session(work_dir, pre_pids) as session:
        # -----------------------------------------------------------------
        # Create test parts: BaseBlock (40x40x20), RiderBlock (20x20x20),
        # and CylinderPin (dia 12 x 20)
        # -----------------------------------------------------------------
        base_ipt = work_dir / "base_block.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(base_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {"plane": "XY", "width": 40.0, "height": 40.0, "distance": 20.0},
                    "file_path": str(base_ipt),
                    "in_place": True,
                },
            )
        )

        rider_ipt = work_dir / "rider_block.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(rider_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {"plane": "XY", "width": 20.0, "height": 20.0, "distance": 20.0},
                    "file_path": str(rider_ipt),
                    "in_place": True,
                },
            )
        )

        pin_ipt = work_dir / "cyl_pin.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(pin_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_circle_extrude",
                    "params": {"plane": "XY", "diameter": 12.0, "distance": 20.0},
                    "file_path": str(pin_ipt),
                    "in_place": True,
                },
            )
        )

        # Export rider_block to STEP for later import_cad roundtrip
        step_file = work_dir / "exported_rider.stp"
        assert_tool_ok(
            await session.call_tool(
                "export_cad",
                {"format": "step", "file_path": str(rider_ipt), "output_path": str(step_file)},
                read_timeout_seconds=180.0,
            )
        )
        assert step_file.is_file() and step_file.stat().st_size > 1024
        assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))

        # -----------------------------------------------------------------
        # Create Assembly & Place, Ground, Transform, DOF Analysis
        # -----------------------------------------------------------------
        assy_iam = work_dir / "r3_test_assy.iam"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "assembly", "output_path": str(assy_iam)}
            )
        )

        p1 = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(base_ipt),
                    "position_mm": [0.0, 0.0, 0.0],
                    "grounded": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        occ_base = p1["occurrence_name"]
        assert p1["grounded"] is True

        p2 = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(rider_ipt),
                    "position_mm": [60.0, 0.0, 0.0],
                    "grounded": False,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        occ_rider = p2["occurrence_name"]
        assert p2["occurrence_count"] == 2

        # Transform (move + rotate) RiderBlock
        tr_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "transform",
                    "occurrence_name": occ_rider,
                    "position_mm": [80.0, 10.0, 25.0],
                    "rotation_deg": [0.0, 0.0, 15.0],
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert tr_res["position_mm"][0] == pytest.approx(80.0, abs=1e-3)

        # DOF before constraints: Base is grounded (0 DOF), Rider is free (6 DOF)
        dof_pre = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {"action": "dof", "file_path": str(assy_iam)},
            )
        )
        dof_by_occ = {d["occurrence_name"]: d for d in dof_pre["dof_summary"]}
        assert dof_by_occ[occ_base]["total_dof"] == 0
        assert dof_by_occ[occ_base]["is_fully_constrained"] is True
        assert dof_by_occ[occ_rider]["total_dof"] == 6
        assert dof_by_occ[occ_rider]["is_fully_constrained"] is False

        # -----------------------------------------------------------------
        # Constraints: Mate + Flush + Angle + Edit Constraint + Interference
        # -----------------------------------------------------------------
        # Mate top face of Base (+Z) to bottom face of Rider (-Z)
        base_top = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_base,
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, 1.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        rider_bot = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_rider,
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, -1.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        mate_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_constraint",
                    "constraint_type": "mate",
                    "constraint_name": "MateTopBot",
                    "entity_one": base_top["items"][0]["selector"],
                    "entity_two": rider_bot["items"][0]["selector"],
                    "offset_mm": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert mate_res["relationship_name"] == "MateTopBot"

        # DOF after Mate: Rider DOF reduced from 6 to 3 (2 translations + 1 rotation)
        dof_mid = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {"action": "dof", "occurrences_one": [occ_rider], "file_path": str(assy_iam)},
            )
        )
        assert dof_mid["dof_summary"][0]["total_dof"] == 3

        # Flush front faces (+Y or -Y normal) & Angle/Flush X faces so Rider sits centered over Base
        base_front = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_base,
                    "geometry_type": "planar",
                    "normal": [0.0, -1.0, 0.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        rider_front = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_rider,
                    "geometry_type": "planar",
                    "normal": [0.0, -1.0, 0.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_constraint",
                    "constraint_type": "flush",
                    "constraint_name": "FlushFront",
                    "entity_one": base_front["items"][0]["selector"],
                    "entity_two": rider_front["items"][0]["selector"],
                    "offset_mm": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )

        base_right = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_base,
                    "geometry_type": "planar",
                    "normal": [1.0, 0.0, 0.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        rider_right = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_rider,
                    "geometry_type": "planar",
                    "normal": [1.0, 0.0, 0.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_constraint",
                    "constraint_type": "flush",
                    "constraint_name": "FlushRight",
                    "entity_one": base_right["items"][0]["selector"],
                    "entity_two": rider_right["items"][0]["selector"],
                    "offset_mm": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )

        # DOF after Mate + 2 Flush: Rider is fully constrained (0 DOF)
        dof_full = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {"action": "dof", "occurrences_one": [occ_rider], "file_path": str(assy_iam)},
            )
        )
        assert dof_full["dof_summary"][0]["total_dof"] == 0
        assert dof_full["dof_summary"][0]["is_fully_constrained"] is True

        # No interference at offset_mm=0.0
        interf_zero = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {"action": "interference", "file_path": str(assy_iam)},
            )
        )
        assert interf_zero["interference_count"] == 0

        # Intentionally edit MateTopBot offset_mm=-5.0 -> creates 20x20x5 = 2000 mm3 overlap!
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "edit_constraint",
                    "constraint_name": "MateTopBot",
                    "offset_mm": -5.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        interf_hit = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {"action": "interference", "file_path": str(assy_iam)},
            )
        )
        assert interf_hit["interference_count"] >= 1
        assert interf_hit["interferences"][0]["volume_mm3"] == pytest.approx(2000.0, rel=1e-2)

        # Restore offset_mm=0.0 -> interference eliminated
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "edit_constraint",
                    "constraint_name": "MateTopBot",
                    "offset_mm": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        interf_clean = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {"action": "interference", "file_path": str(assy_iam)},
            )
        )
        assert interf_clean["interference_count"] == 0

        # Test Angle, Tangent, Insert, and Joint + Pattern + Mirror
        # Place Pin 1 for Tangent + Insert + Joint + Pattern
        p3 = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(pin_ipt),
                    "position_mm": [50.0, 0.0, 0.0],
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        occ_pin1 = p3["occurrence_name"]

        pin_cyl = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_pin1,
                    "geometry_type": "cylindrical",
                    "file_path": str(assy_iam),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_constraint",
                    "constraint_type": "tangent",
                    "constraint_name": "TangentPinBase",
                    "entity_one": pin_cyl["items"][0]["selector"],
                    "entity_two": base_right["items"][0]["selector"],
                    "inside_tangency": False,
                    "offset_mm": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )

        # Place Pin 2 and test Insert constraint + Angle constraint
        p4 = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(pin_ipt),
                    "position_mm": [80.0, 0.0, 20.0],
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        occ_pin2 = p4["occurrence_name"]
        pin1_circ = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "occurrence_name": occ_pin1,
                    "geometry_type": "circle",
                    "file_path": str(assy_iam),
                },
            )
        )
        pin2_circ = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "edges",
                    "occurrence_name": occ_pin2,
                    "geometry_type": "circle",
                    "file_path": str(assy_iam),
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_constraint",
                    "constraint_type": "insert",
                    "constraint_name": "InsertPins",
                    "entity_one": pin1_circ["items"][0]["selector"],
                    "entity_two": pin2_circ["items"][0]["selector"],
                    "axes_opposed": True,
                    "offset_mm": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )

        # Angle constraint (between Rider front and Base front) + Delete it
        ang_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_constraint",
                    "constraint_type": "angle",
                    "constraint_name": "TempAngle",
                    "entity_one": base_front["items"][0]["selector"],
                    "entity_two": rider_front["items"][0]["selector"],
                    "angle_deg": 0.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert ang_res["relationship_name"] == "TempAngle"
        assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "delete_constraint",
                    "constraint_name": "TempAngle",
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )

        # Joint (rigid) between a new Rider2 and Base
        p5 = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(rider_ipt),
                    "position_mm": [-40.0, 0.0, 0.0],
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        occ_rider2 = p5["occurrence_name"]
        r2_bot = assert_tool_ok(
            await session.call_tool(
                "query_topology",
                {
                    "target": "faces",
                    "occurrence_name": occ_rider2,
                    "geometry_type": "planar",
                    "normal": [0.0, 0.0, -1.0],
                    "file_path": str(assy_iam),
                },
            )
        )
        j_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_joint",
                    "joint_type": "rigid",
                    "joint_name": "RigidRider2",
                    "origin_one": {"occurrence_name": occ_rider2, "geometry": r2_bot["items"][0]["selector"]},
                    "origin_two": {"occurrence_name": occ_base, "geometry": base_top["items"][0]["selector"]},
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert j_res["joint_count"] >= 1

        # Rectangular pattern on occ_pin1
        pat_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_pattern",
                    "pattern_type": "rectangular",
                    "parent_occurrences": [occ_pin1],
                    "axis_or_dir1": "Y",
                    "count1": 2,
                    "spacing1_mm_or_deg": 20.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert len(pat_res["created_occurrences"]) >= 1

        # Circular pattern on occ_pin2
        cpat_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "add_pattern",
                    "pattern_type": "circular",
                    "parent_occurrences": [occ_pin2],
                    "axis_or_dir1": "Z",
                    "count1": 3,
                    "spacing1_mm_or_deg": 90.0,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert len(cpat_res["created_occurrences"]) >= 2

        # Mirror components (create_mirrored_parts across YZ plane)
        mir_dir = work_dir / "mirrored_parts"
        mir_derived_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "mirror_components",
                    "mirror_plane": "YZ",
                    "mirror_occurrences": [occ_rider],
                    "mirror_mode": "create_mirrored_parts",
                    "mirrored_output_dir": str(mir_dir),
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert len(mir_derived_res["created_occurrences"]) == 1
        assert list(mir_dir.glob("*.ipt"))

        # Mirror components (reuse_transformed across YZ plane)
        mir_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_relationships",
                {
                    "action": "mirror_components",
                    "mirror_plane": "YZ",
                    "mirror_occurrences": [occ_rider],
                    "mirror_mode": "reuse_transformed",
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert len(mir_res["created_occurrences"]) == 1
        mirrored_occ = mir_res["created_occurrences"][0]

        # -----------------------------------------------------------------
        # Suppress/Unsuppress, Replace, Delete, BOM Edit
        # -----------------------------------------------------------------
        sup_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "set_state",
                    "occurrence_name": mirrored_occ,
                    "suppressed": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert sup_res["suppressed"] is True

        unsup_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "set_state",
                    "occurrence_name": mirrored_occ,
                    "suppressed": False,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert unsup_res["suppressed"] is False

        rep_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "replace",
                    "occurrence_name": mirrored_occ,
                    "component_path": str(pin_ipt),
                    "replace_all": False,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert any(
            o["name"] == rep_res["occurrence_name"] and "cyl_pin.ipt" in o["definition_file"]
            for o in rep_res["occurrences"]
        )

        count_before_del = rep_res["occurrence_count"]
        del_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "delete",
                    "occurrence_name": rep_res["occurrence_name"],
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert del_res["occurrence_count"] == count_before_del - 1

        # Edit BOM item_number, bom_structure & quantity_override
        bom_edit = assert_tool_ok(
            await session.call_tool(
                "analyze_assembly",
                {
                    "action": "edit_bom",
                    "bom_view_type": "structured",
                    "bom_updates": [
                        {
                            "occurrence_name_or_file": "base_block.ipt",
                            "item_number": "901",
                            "bom_structure": "purchased",
                            "quantity_override": "5",
                        }
                    ],
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        assert bom_edit["bom_updated_count"] == 1
        bom_read = assert_tool_ok(
            await session.call_tool(
                "get_assembly_bom",
                {"file_path": str(assy_iam), "view_type": "structured"},
            )
        )
        assert any(
            r["item_number"] == "901"
            and r["bom_structure"] == "purchased"
            and r["quantity"] == 5
            for r in bom_read["rows"]
        )

        # -----------------------------------------------------------------
        # Design View, Positional Rep, Model State switching + STEP Import
        # -----------------------------------------------------------------
        for rep_action, rep_name in (
            ("design_view", "CustomDV"),
            ("positional_rep", "AltPos"),
            ("model_state", "SimplifiedMS"),
        ):
            cr = assert_tool_ok(
                await session.call_tool(
                    "manage_assembly_views_and_import",
                    {
                        "action": rep_action,
                        "sub_action": "create",
                        "name": rep_name,
                        "file_path": str(assy_iam),
                        "in_place": True,
                    },
                )
            )
            assert rep_name in cr["items"]
            assert cr["active_item"] == rep_name

            ls = assert_tool_ok(
                await session.call_tool(
                    "manage_assembly_views_and_import",
                    {"action": rep_action, "sub_action": "list", "file_path": str(assy_iam)},
                )
            )
            assert rep_name in ls["items"]

        # Import external STEP file into assembly
        imp_res = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_views_and_import",
                {
                    "action": "import_cad",
                    "import_file_path": str(step_file),
                    "import_mode": "convert_and_place",
                    "position_mm": [-80.0, 0.0, 0.0],
                    "grounded": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
                read_timeout_seconds=180.0,
            )
        )
        assert imp_res["imported_occurrence_name"]
        assert Path(imp_res["imported_file"]).is_file()


def test_r3_assembly_e2e(tmp_path: Path) -> None:
    """Full R3 real Autodesk Inventor 2025 E2E verification."""
    pre_pids = list_inventor_pids()
    work_dir = tmp_path / "r3_ws"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        anyio.run(_run_r3_assembly_e2e, work_dir, pre_pids)
    finally:
        new_pids = list_inventor_pids() - pre_pids
        if new_pids:
            leftover = wait_for_pids_gone(new_pids, timeout_s=10.0)
            assert not leftover, f"Orphaned Inventor.exe PIDs: {leftover}"
