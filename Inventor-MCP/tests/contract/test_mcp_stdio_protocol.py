"""Protocol and schema contract tests over real MCP stdio_client with mocked BridgeClient."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import mcp
import mcp.types as mcp_types
import pytest
from mcp.client.stdio import StdioServerParameters, stdio_client

from tests.conftest import (
    BASELINE_18_TOOL_NAMES,
    EXPECTED_TOOL_NAMES,
    EXPANSION_18_TOOL_NAMES,
    REPO_ROOT,
    assert_tool_error,
    assert_tool_ok,
)

# Backward-compatibility contract for all 18 R1 baseline tools:
# (required_params, expected_property_names)
BASELINE_18_SCHEMA_CONTRACT: dict[str, tuple[set[str], set[str]]] = {
    "inspect_environment": (
        set(),
        {"include_translators", "include_templates", "launch_if_needed"},
    ),
    "manage_session": (
        {"action"},
        {"action", "mode", "visible", "silent"},
    ),
    "list_open_documents": (set(), set()),
    "create_document": (
        {"doc_type"},
        {"doc_type", "template", "output_path", "visible"},
    ),
    "open_document": (
        {"file_path"},
        {"file_path", "visible", "read_only"},
    ),
    "save_document": (
        set(),
        {"file_path", "doc_name", "output_path", "save_copy_as"},
    ),
    "close_document": (
        set(),
        {"doc_name", "close_all", "save_changes"},
    ),
    "inspect_model": (
        set(),
        {
            "file_path",
            "doc_name",
            "max_depth",
            "max_items",
            "include_sketches",
            "include_work_features",
            "include_constraints",
        },
    ),
    "get_parameters": (
        set(),
        {"file_path", "doc_name", "filter_type", "name_pattern"},
    ),
    "get_iproperties": (set(), {"file_path", "doc_name"}),
    "get_mass_properties": (set(), {"file_path", "doc_name"}),
    "get_assembly_bom": (
        set(),
        {"file_path", "doc_name", "view_type", "max_rows"},
    ),
    "update_parameters": (
        {"updates"},
        {
            "updates",
            "file_path",
            "doc_name",
            "output_path",
            "in_place",
            "create_if_missing",
            "rebuild",
        },
    ),
    "update_iproperties": (
        set(),
        {
            "properties",
            "custom_properties",
            "material",
            "file_path",
            "doc_name",
            "output_path",
            "in_place",
        },
    ),
    "create_part_feature": (
        {"operation"},
        {"operation", "params", "file_path", "doc_name", "output_path", "in_place"},
    ),
    "run_ilogic_rule": (
        {"action"},
        {"action", "rule_name", "file_path", "doc_name", "output_path", "in_place"},
    ),
    "export_cad": (
        {"format", "output_path"},
        {"format", "output_path", "file_path", "doc_name", "options"},
    ),
    "render_viewport": (
        {"output_path"},
        {
            "output_path",
            "file_path",
            "doc_name",
            "orientation",
            "width",
            "height",
            "shaded_with_edges",
            "inline_base64",
        },
    ),
}

# Inline Python harness executed as a subprocess over real stdio.
# Patches BridgeClient.call/close BEFORE importing inventor_mcp.cli/server so no COM
# worker or Inventor.exe is ever launched during fast protocol contract tests.
_CONTRACT_HARNESS_CODE = r"""
import asyncio
import sys
from pathlib import Path

from inventor_mcp.bridge.client import BridgeClient, BridgeError
from inventor_mcp.config import probe_local_installation
from inventor_mcp.schemas import (
    CreateDocumentResult,
    ErrorCode,
    InspectEnvironmentResult,
    InspectModelResult,
    ListOpenDocumentsResult,
    ManageSessionResult,
    VersionInfo,
    WorkerStatus,
)

async def _fake_call(self, action, params=None, *, timeout_s=None, heavy=False):
    act = action.value if hasattr(action, "value") else str(action)
    p = dict(params or {})

    if p.get("doc_name") == "__trigger_bridge_error__":
        raise BridgeError(
            code=ErrorCode.DOCUMENT_NOT_OPEN,
            message="Simulated BridgeError for contract verification",
            details={"doc_name": p.get("doc_name")},
            recovery_hint="Open the document or pass file_path",
        )

    if act == "inspect_environment":
        probe = probe_local_installation(
            include_templates=bool(p.get("include_templates", True)),
            include_translators=bool(p.get("include_translators", True)),
        )
        return InspectEnvironmentResult(
            installed=bool(probe["installed"]),
            bin_dir=str(probe["bin_dir"]),
            inventor_exe_exists=bool(probe["inventor_exe_exists"]),
            product_name=str(probe["product_name"]),
            version=VersionInfo(**probe["version"]),
            locale=probe["locale"],
            templates_path=probe["templates_path"],
            templates=probe["templates"],
            active_project=probe["active_project"],
            worker_status=WorkerStatus(
                status="not_started",
                mode=self.settings.mode,
                owned_process=False,
                pid=None,
            ),
            translators=probe["translators"],
        ).model_dump(mode="json")

    if act == "manage_session":
        sub_act = p.get("action", "status")
        mode = p.get("mode", self.settings.mode)
        return ManageSessionResult(
            action=sub_act,
            worker_status=WorkerStatus(
                status="ready" if sub_act == "connect" else "not_started",
                mode=mode,
                owned_process=(sub_act == "connect"),
                pid=99999 if sub_act == "connect" else None,
            ),
            open_document_count=0,
            message=f"mocked:{sub_act}",
        ).model_dump(mode="json")

    if act == "list_open_documents":
        return ListOpenDocumentsResult(documents=[], count=0).model_dump(mode="json")

    if act == "create_document":
        out = p.get("output_path")
        return CreateDocumentResult(
            display_name=Path(out).name if out else "Part1.ipt",
            full_file_name=out or "",
            file_path=out,
            document_type=p.get("doc_type", "part"),
            units="mm",
            template_used="Metric\\Standard (mm).ipt",
            sha256="0" * 64 if out else None,
            saved_to_disk=bool(out),
        ).model_dump(mode="json")

    if act == "inspect_model":
        return InspectModelResult(
            display_name=p.get("doc_name") or "Part1.ipt",
            full_file_name=p.get("file_path") or "",
            document_type="part",
            units="mm",
        ).model_dump(mode="json")

    return {"ok": True, "action": act}

async def _fake_close(self):
    return None

BridgeClient.call = _fake_call
BridgeClient.close = _fake_close

sys.argv = ["inventor-mcp"]
try:
    from inventor_mcp.cli import main
except ImportError:
    from inventor_mcp.server import main

main()
"""


def _server_params(allowed_root: Path) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["INVENTOR_MCP_MODE"] = "isolated"
    env["INVENTOR_MCP_ALLOWED_ROOTS"] = str(allowed_root)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    return StdioServerParameters(
        command=sys.executable,
        args=["-u", "-c", _CONTRACT_HARNESS_CODE],
        env=env,
        cwd=str(REPO_ROOT),
    )


async def _run_stdio_contract_checks(tmp_path: Path) -> None:
    params = _server_params(tmp_path)
    async with stdio_client(params) as (read_stream, write_stream):
        async with mcp.ClientSession(read_stream, write_stream, read_timeout_seconds=15.0) as session:
            init_res = await session.initialize()
            assert init_res.server_info is not None
            assert init_res.server_info.name

            tools_res = await session.list_tools()
            tools_by_name = {tool.name: tool for tool in tools_res.tools}
            actual_names = set(tools_by_name.keys())
            assert BASELINE_18_TOOL_NAMES <= actual_names
            assert EXPANSION_18_TOOL_NAMES <= actual_names
            assert actual_names == EXPECTED_TOOL_NAMES
            assert len(tools_by_name) == 36

            for name, tool in tools_by_name.items():
                assert tool.description and tool.description.strip(), (
                    f"Tool {name!r} has empty description"
                )
                assert isinstance(tool.input_schema, dict), (
                    f"Tool {name!r} missing dict input_schema"
                )
                assert tool.input_schema.get("type") == "object", (
                    f"Tool {name!r} input_schema.type != 'object'"
                )

            # Backward-compatibility verification for all 18 baseline tool schemas
            for base_name, (expected_req, expected_props) in BASELINE_18_SCHEMA_CONTRACT.items():
                schema = tools_by_name[base_name].input_schema
                actual_req = set(schema.get("required") or [])
                actual_props = set((schema.get("properties") or {}).keys())
                assert actual_req == expected_req, (
                    f"Baseline tool {base_name!r} changed required params: {actual_req} != {expected_req}"
                )
                assert expected_props <= actual_props, (
                    f"Baseline tool {base_name!r} missing baseline properties: {expected_props - actual_props}"
                )

            # Valid tool calls succeed (including additive 'presentation' doc_type)
            env_res = await session.call_tool("inspect_environment", {})
            env_payload = assert_tool_ok(env_res)
            assert env_payload["version"]["major"] == 29

            pres_res = await session.call_tool(
                "create_document", {"doc_type": "presentation"}
            )
            pres_payload = assert_tool_ok(pres_res)
            assert pres_payload["document_type"] == "presentation"

            # Offline RxInventor.tlb query works over stdio without launching Inventor
            tlb_res = await session.call_tool(
                "com_probe", {"action": "search_typelib", "query": "ExtrudeFeature"}
            )
            tlb_payload = assert_tool_ok(tlb_res)
            assert len(tlb_payload["typelib_matches"]) >= 1

            # Invalid argument types / enum / extra params return isError=True (R1 + R2-R5)
            bad_doc_type = await session.call_tool(
                "create_document", {"doc_type": "invalid_type"}
            )
            assert bad_doc_type.is_error is True

            bad_width = await session.call_tool(
                "render_viewport",
                {"output_path": str(tmp_path / "x.png"), "width": "not_an_int"},
            )
            assert bad_width.is_error is True

            bad_empty_updates = await session.call_tool(
                "update_parameters", {"updates": []}
            )
            assert bad_empty_updates.is_error is True

            bad_topo = await session.call_tool(
                "query_topology", {"target": "nonexistent_kind"}
            )
            assert bad_topo.is_error is True

            bad_kfactor = await session.call_tool(
                "manage_sheet_metal", {"action": "set_rule", "k_factor": 1.5}
            )
            assert bad_kfactor.is_error is True

            bad_probe = await session.call_tool(
                "com_probe",
                {
                    "action": "invoke_com",
                    "operation": "set_property",
                    "member_name": "Name",
                    "args": ["x"],
                    "allow_write": False,
                },
            )
            assert bad_probe.is_error is True

            # Simulated BridgeError maps to structured error payload with code + recovery_hint
            err_res = await session.call_tool(
                "inspect_model", {"doc_name": "__trigger_bridge_error__"}
            )
            err_payload = assert_tool_error(err_res, expected_code="DOCUMENT_NOT_OPEN")
            assert "recovery_hint" in err_payload and err_payload["recovery_hint"]


def test_mcp_stdio_handshake_tools_and_error_contracts(tmp_path: Path) -> None:
    """Verify initialize, all 36 tool schemas (18 baseline compatible), errors, and BridgeError."""
    anyio.run(_run_stdio_contract_checks, tmp_path)


def test_mcp_stdout_contains_only_valid_json_rpc_frames(tmp_path: Path) -> None:
    """Verify raw stdout emits strictly valid JSON-RPC 2.0 lines with zero log pollution."""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["INVENTOR_MCP_MODE"] = "isolated"
    env["INVENTOR_MCP_ALLOWED_ROOTS"] = str(tmp_path)
    env["PYTHONPATH"] = str(REPO_ROOT / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )

    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": mcp_types.LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "contract-probe", "version": "1.0.0"},
        },
    }
    followup_reqs = [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "inspect_environment", "arguments": {}},
        },
    ]

    proc = subprocess.Popen(
        [sys.executable, "-u", "-c", _CONTRACT_HARNESS_CODE],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=str(REPO_ROOT),
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

    responses_by_id: dict[int, dict[str, Any]] = {}
    raw_lines: list[str] = []
    try:
        proc.stdin.write(json.dumps(init_req) + "\n")
        proc.stdin.flush()

        # Wait for initialize response before sending initialized notification + calls
        while 1 not in responses_by_id:
            line = proc.stdout.readline()
            if not line:
                break
            if not line.strip():
                continue
            raw_lines.append(line)
            obj = json.loads(line)
            assert isinstance(obj, dict), f"Non-object stdout JSON: {obj!r}"
            assert obj.get("jsonrpc") == "2.0", f"Stdout line is not JSON-RPC 2.0: {obj!r}"
            if "id" in obj:
                responses_by_id[int(obj["id"])] = obj

        for req in followup_reqs:
            proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()

        while not {1, 2, 3}.issubset(responses_by_id.keys()):
            line = proc.stdout.readline()
            if not line:
                break
            if not line.strip():
                continue
            raw_lines.append(line)
            obj = json.loads(line)
            assert isinstance(obj, dict), f"Non-object stdout JSON: {obj!r}"
            assert obj.get("jsonrpc") == "2.0", f"Stdout line is not JSON-RPC 2.0: {obj!r}"
            if "id" in obj:
                responses_by_id[int(obj["id"])] = obj

        proc.stdin.close()
        for remaining_line in proc.stdout:
            if not remaining_line.strip():
                continue
            raw_lines.append(remaining_line)
            obj = json.loads(remaining_line)
            assert isinstance(obj, dict)
            assert obj.get("jsonrpc") == "2.0"

        rc = proc.wait(timeout=10)
        stderr_text = proc.stderr.read()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)

    assert rc == 0, f"Server exited with {rc}: stderr={stderr_text}"
    assert len(raw_lines) >= 3, f"Expected >= 3 JSON-RPC response lines, got {raw_lines}"
    assert 1 in responses_by_id and "result" in responses_by_id[1]
    assert 2 in responses_by_id and len(responses_by_id[2]["result"]["tools"]) == 36
    listed_names = {t["name"] for t in responses_by_id[2]["result"]["tools"]}
    assert BASELINE_18_TOOL_NAMES <= listed_names
    assert listed_names == EXPECTED_TOOL_NAMES
    assert 3 in responses_by_id and not responses_by_id[3]["result"].get("isError")
