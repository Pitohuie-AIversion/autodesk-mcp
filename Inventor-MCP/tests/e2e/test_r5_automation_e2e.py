"""Real Autodesk Inventor 2025 E2E tests for R5: iLogic, Transactions, IPN, COM Probe & Content Center."""

from __future__ import annotations

from pathlib import Path

import anyio
import pytest
from PIL import Image

from inventor_mcp.safety import compute_sha256
from tests.conftest import (
    assert_tool_error,
    assert_tool_ok,
    isolated_e2e_session,
    list_inventor_pids,
    wait_for_pids_gone,
)


async def _run_r5_automation_e2e(work_dir: Path, pre_pids: set[int]) -> None:
    async with isolated_e2e_session(work_dir, pre_pids) as session:
        # -----------------------------------------------------------------
        # 1. Create parametric Part for iLogic, Transactions & COM Probe
        # -----------------------------------------------------------------
        part_ipt = work_dir / "r5_param_part.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(part_ipt)}
            )
        )
        # Create a 50x40x10 box via create_part_feature, then create user param BoxWidth=50 mm
        # driving the extrusion width so iLogic, Transactions, and COM Probe can mutate it.
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_rectangle_extrude",
                    "params": {
                        "plane": "XY",
                        "width": 50.0,
                        "height": 40.0,
                        "distance": 10.0,
                        "feature_name": "ParamBox",
                    },
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        p_res = assert_tool_ok(
            await session.call_tool(
                "get_parameters", {"file_path": str(part_ipt), "filter_type": "model"}
            )
        )
        dist_param = next(
            p
            for p in p_res["parameters"]
            if isinstance(p.get("value"), (int, float)) and abs(float(p["value"]) - 10.0) < 1e-3
        )
        dist_param_name = dist_param["name"]
        assert_tool_ok(
            await session.call_tool(
                "update_parameters",
                {
                    "updates": [
                        {"name": "BoxHeight", "expression": "10 mm", "units": "mm"},
                        {"name": dist_param_name, "expression": "BoxHeight"},
                    ],
                    "create_if_missing": True,
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        ext_res = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"file_path": str(part_ipt)})
        )
        assert ext_res["volume_mm3"] == pytest.approx(20000.0, rel=1e-3)

        # -----------------------------------------------------------------
        # 2. iLogic CRUD, Run & Event Triggers (manage_ilogic)
        # -----------------------------------------------------------------
        rule_v1 = 'Parameter("BoxHeight") = 12\nInventorVb.DocumentUpdate()'
        rule_v2 = 'Parameter("BoxHeight") = 16\nInventorVb.DocumentUpdate()'

        cr_rule = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {
                    "action": "create",
                    "rule_name": "ScaleWidthRule",
                    "rule_text": rule_v1,
                    "automatic_on_param_change": False,
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        assert "ScaleWidthRule" in cr_rule["rules"]

        get_rule = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {
                    "action": "get",
                    "rule_name": "ScaleWidthRule",
                    "file_path": str(part_ipt),
                },
            )
        )
        assert 'Parameter("BoxHeight") = 12' in get_rule["rule_detail"]["text"]

        upd_rule = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {
                    "action": "update",
                    "rule_name": "ScaleWidthRule",
                    "rule_text": rule_v2,
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        assert 'Parameter("BoxHeight") = 16' in upd_rule["rule_detail"]["text"]

        run_res = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {
                    "action": "run",
                    "rule_name": "ScaleWidthRule",
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        assert run_res["executed_rule"] == "ScaleWidthRule"

        mass_after_ilogic = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"file_path": str(part_ipt)})
        )
        assert mass_after_ilogic["volume_mm3"] == pytest.approx(32000.0, rel=1e-3)

        # Event Triggers set & get
        set_trig = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {
                    "action": "set_triggers",
                    "triggers": {"BeforeDocSave": ["ScaleWidthRule"]},
                    "event_triggers_filter": "all",
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        assert set_trig["event_triggers"].get("BeforeDocSave") == ["ScaleWidthRule"]

        get_trig = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {"action": "get_triggers", "file_path": str(part_ipt)},
            )
        )
        assert get_trig["event_triggers"].get("BeforeDocSave") == ["ScaleWidthRule"]

        del_rule = assert_tool_ok(
            await session.call_tool(
                "manage_ilogic",
                {
                    "action": "delete",
                    "rule_name": "ScaleWidthRule",
                    "file_path": str(part_ipt),
                    "in_place": True,
                },
            )
        )
        assert "ScaleWidthRule" not in del_rule["rules"]

        # -----------------------------------------------------------------
        # 3. TransactionManager: Start -> Mutate -> Abort & Commit/Undo/Redo
        # -----------------------------------------------------------------
        assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))
        open_res = assert_tool_ok(
            await session.call_tool("open_document", {"file_path": str(part_ipt)})
        )
        doc_name = open_res["display_name"]

        v_base = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"]
        assert v_base == pytest.approx(32000.0, rel=1e-3)

        # Start -> mutate to 20 mm -> Abort -> rolls back to 32000 mm3
        assert_tool_ok(
            await session.call_tool(
                "manage_transactions",
                {"action": "start", "display_name": "AbortableWidthChange", "doc_name": doc_name},
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "update_parameters",
                {
                    "updates": [{"name": "BoxHeight", "expression": "20 mm"}],
                    "doc_name": doc_name,
                    "in_place": False,
                },
            )
        )
        v_in_txn = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"]
        assert v_in_txn == pytest.approx(40000.0, rel=1e-3)

        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "abort", "doc_name": doc_name}
            )
        )
        v_aborted = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"]
        assert v_aborted == pytest.approx(32000.0, rel=1e-3)

        # Start -> mutate to 24 mm -> Commit -> Undo -> Redo
        assert_tool_ok(
            await session.call_tool(
                "manage_transactions",
                {"action": "start", "display_name": "CommitWidthChange", "doc_name": doc_name},
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "update_parameters",
                {
                    "updates": [{"name": "BoxHeight", "expression": "24 mm"}],
                    "doc_name": doc_name,
                    "in_place": False,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "commit", "doc_name": doc_name}
            )
        )
        v_committed = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"]
        assert v_committed == pytest.approx(48000.0, rel=1e-3)

        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "undo", "steps": 1, "doc_name": doc_name}
            )
        )
        v_undone = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"]
        assert v_undone == pytest.approx(32000.0, rel=1e-3)

        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "redo", "steps": 1, "doc_name": doc_name}
            )
        )
        v_redone = assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"]
        assert v_redone == pytest.approx(48000.0, rel=1e-3)

        # Multi-step LIFO: start/commit x2 -> undo(steps=2) -> redo(steps=1)
        assert_tool_ok(
            await session.call_tool(
                "manage_transactions",
                {"action": "start", "display_name": "MultiTxn1", "doc_name": doc_name},
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "update_parameters",
                {
                    "updates": [{"name": "BoxHeight", "expression": "15 mm"}],
                    "doc_name": doc_name,
                    "in_place": False,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "commit", "doc_name": doc_name}
            )
        )
        assert assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"] == pytest.approx(30000.0, rel=1e-3)

        assert_tool_ok(
            await session.call_tool(
                "manage_transactions",
                {"action": "start", "display_name": "MultiTxn2", "doc_name": doc_name},
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "update_parameters",
                {
                    "updates": [{"name": "BoxHeight", "expression": "30 mm"}],
                    "doc_name": doc_name,
                    "in_place": False,
                },
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "commit", "doc_name": doc_name}
            )
        )
        assert assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"] == pytest.approx(60000.0, rel=1e-3)

        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "undo", "steps": 2, "doc_name": doc_name}
            )
        )
        assert assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"] == pytest.approx(48000.0, rel=1e-3)

        assert_tool_ok(
            await session.call_tool(
                "manage_transactions", {"action": "redo", "steps": 1, "doc_name": doc_name}
            )
        )
        assert assert_tool_ok(
            await session.call_tool("get_mass_properties", {"doc_name": doc_name})
        )["volume_mm3"] == pytest.approx(30000.0, rel=1e-3)

        assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))

        # -----------------------------------------------------------------
        # 4. Presentation (.ipn): Create + Add Tweak + Render Viewport PNG
        # -----------------------------------------------------------------
        cap_ipt = work_dir / "r5_cap.ipt"
        assert_tool_ok(
            await session.call_tool(
                "create_document", {"doc_type": "part", "output_path": str(cap_ipt)}
            )
        )
        assert_tool_ok(
            await session.call_tool(
                "create_part_feature",
                {
                    "operation": "sketch_circle_extrude",
                    "params": {"plane": "XY", "diameter": 20.0, "distance": 15.0},
                    "file_path": str(cap_ipt),
                    "in_place": True,
                },
            )
        )

        assy_iam = work_dir / "r5_explode_assy.iam"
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
                    "component_path": str(part_ipt),
                    "position_mm": [0.0, 0.0, 0.0],
                    "grounded": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        cap_place = assert_tool_ok(
            await session.call_tool(
                "manage_assembly_components",
                {
                    "action": "place",
                    "component_path": str(cap_ipt),
                    "position_mm": [40.0, 20.0, 10.0],
                    "grounded": True,
                    "file_path": str(assy_iam),
                    "in_place": True,
                },
            )
        )
        cap_occ_name = cap_place["occurrence_name"]
        assert_tool_ok(await session.call_tool("close_document", {"close_all": True}))

        ipn_path = work_dir / "r5_exploded.ipn"
        ipn_create = assert_tool_ok(
            await session.call_tool(
                "manage_presentation",
                {
                    "action": "create",
                    "assembly_file_path": str(assy_iam),
                    "publication_name": "ExplodedPub",
                    "output_path": str(ipn_path),
                },
            )
        )
        assert ipn_path.is_file()
        assert len(ipn_create["publications"]) >= 1
        assert any(cap_occ_name in c for c in ipn_create["components"])

        tweak_res = assert_tool_ok(
            await session.call_tool(
                "manage_presentation",
                {
                    "action": "add_tweak",
                    "publication_name": "ExplodedPub",
                    "component_names": [cap_occ_name],
                    "translation_mm": [0.0, 0.0, 50.0],
                    "display_trails": True,
                    "file_path": str(ipn_path),
                    "in_place": True,
                },
            )
        )
        assert len(tweak_res["tweaks"]) >= 1
        assert tweak_res["tweaks"][0]["distance_mm"] == pytest.approx(50.0, abs=1e-3)

        ipn_png = work_dir / "r5_exploded.png"
        render_res = assert_tool_ok(
            await session.call_tool(
                "render_viewport",
                {
                    "file_path": str(ipn_path),
                    "output_path": str(ipn_png),
                    "width": 640,
                    "height": 480,
                },
            )
        )
        assert ipn_png.is_file() and ipn_png.read_bytes().startswith(b"\x89PNG")
        with Image.open(ipn_png) as img:
            assert img.size == (render_res["width"], render_res["height"])

        # -----------------------------------------------------------------
        # 5. Controlled COM Probe: TypeLib, Inspect, Read-Only & Write CoW
        # -----------------------------------------------------------------
        tlb_search = assert_tool_ok(
            await session.call_tool(
                "com_probe", {"action": "search_typelib", "query": "MassProperties"}
            )
        )
        assert any(m["name"] == "MassProperties" for m in tlb_search["typelib_matches"])

        tlb_type = assert_tool_ok(
            await session.call_tool(
                "com_probe", {"action": "inspect_type", "query": "MassProperties"}
            )
        )
        assert any(p["name"] == "Volume" for p in tlb_type["properties"])

        obj_insp = assert_tool_ok(
            await session.call_tool(
                "com_probe",
                {
                    "action": "inspect_object",
                    "root": "doc",
                    "path": "ComponentDefinition.MassProperties",
                    "file_path": str(part_ipt),
                },
            )
        )
        assert obj_insp["object_type"] == "MassProperties"

        ro_get = assert_tool_ok(
            await session.call_tool(
                "com_probe",
                {
                    "action": "invoke_com",
                    "root": "doc",
                    "path": "ComponentDefinition.MassProperties",
                    "operation": "get_property",
                    "member_name": "Volume",
                    "allow_write": False,
                    "file_path": str(part_ipt),
                },
            )
        )
        assert float(ro_get["value"]) == pytest.approx(32.0, rel=1e-3)

        # Write blocked when allow_write=False
        blocked_write = await session.call_tool(
            "com_probe",
            {
                "action": "invoke_com",
                "root": "doc",
                "path": 'ComponentDefinition.Parameters.Item("BoxHeight")',
                "operation": "set_property",
                "member_name": "Expression",
                "args": ["35 mm"],
                "allow_write": False,
                "file_path": str(part_ipt),
            },
        )
        assert_tool_error(blocked_write, expected_code="INVALID_PARAMETER")

        # Controlled write with allow_write=True + CoW output_path
        src_sha = compute_sha256(part_ipt)
        cow_probe_ipt = work_dir / "r5_probe_cow.ipt"
        write_res = assert_tool_ok(
            await session.call_tool(
                "com_probe",
                {
                    "action": "invoke_com",
                    "root": "doc",
                    "path": 'ComponentDefinition.Parameters.Item("BoxHeight")',
                    "operation": "set_property",
                    "member_name": "Expression",
                    "args": ["35 mm"],
                    "allow_write": True,
                    "file_path": str(part_ipt),
                    "output_path": str(cow_probe_ipt),
                },
            )
        )
        assert write_res["saved_to_disk"] is True
        assert cow_probe_ipt.is_file()
        assert compute_sha256(part_ipt) == src_sha

        cow_params = assert_tool_ok(
            await session.call_tool("get_parameters", {"file_path": str(cow_probe_ipt)})
        )
        bw = next(p for p in cow_params["parameters"] if p["name"] == "BoxHeight")
        assert float(bw["value"]) == pytest.approx(35.0, abs=1e-3)

        # -----------------------------------------------------------------
        # 6. Content Center: Capability Detection + Live Placement if Available
        # -----------------------------------------------------------------
        cc_status = assert_tool_ok(
            await session.call_tool("manage_content_center", {"action": "status"})
        )
        assert isinstance(cc_status["installed_libraries"], list)

        if cc_status["available"]:
            cc_browse = assert_tool_ok(
                await session.call_tool("manage_content_center", {"action": "browse", "max_items": 20})
            )
            assert cc_browse["available"] is True
            assert len(cc_browse["categories"]) + len(cc_browse["families"]) >= 1

            # Locate any available Content Center family via BFS across categories
            target_family: str | None = None
            queue = [c["display_name"] for c in cc_browse["categories"]]
            if cc_browse["families"]:
                target_family = cc_browse["families"][0]["display_name"]
            visited = 0
            while target_family is None and queue and visited < 15:
                cat_path = queue.pop(0)
                visited += 1
                sub = assert_tool_ok(
                    await session.call_tool(
                        "manage_content_center",
                        {"action": "browse", "category_path": cat_path, "max_items": 20},
                    )
                )
                if sub["families"]:
                    target_family = sub["families"][0]["display_name"]
                    break
                for sc in sub["categories"]:
                    queue.append(f"{cat_path}/{sc['display_name']}")

            if target_family is not None:
                members = assert_tool_ok(
                    await session.call_tool(
                        "manage_content_center",
                        {"action": "list_members", "family_name": target_family, "max_items": 5},
                    )
                )
                assert len(members["rows"]) >= 1
                cc_member_ipt = work_dir / "r5_cc_member.ipt"
                placed_cc = assert_tool_ok(
                    await session.call_tool(
                        "manage_content_center",
                        {
                            "action": "place_member",
                            "family_name": target_family,
                            "row_index": 1,
                            "member_output_path": str(cc_member_ipt),
                            "target_assembly_file_path": str(assy_iam),
                            "output_path": str(work_dir / "r5_assy_with_cc.iam"),
                            "position_mm": [100.0, 0.0, 0.0],
                        },
                        read_timeout_seconds=180.0,
                    )
                )
                assert Path(placed_cc["placed_member_path"]).is_file()
                assert placed_cc["placed_occurrence_name"]
        else:
            # Verify clean capability boundary reporting when unmounted/restricted
            assert cc_status["reason"]
            cc_browse_unavail = assert_tool_ok(
                await session.call_tool("manage_content_center", {"action": "browse"})
            )
            assert cc_browse_unavail["available"] is False
            assert cc_browse_unavail["reason"]


def test_r5_automation_e2e(tmp_path: Path) -> None:
    """Full R5 real Autodesk Inventor 2025 E2E verification."""
    pre_pids = list_inventor_pids()
    work_dir = tmp_path / "r5_ws"
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        anyio.run(_run_r5_automation_e2e, work_dir, pre_pids)
    finally:
        new_pids = list_inventor_pids() - pre_pids
        if new_pids:
            leftover = wait_for_pids_gone(new_pids, timeout_s=10.0)
            assert not leftover, f"Orphaned Inventor.exe PIDs: {leftover}"
