"""Shared pytest fixtures and black-box MCP test helpers."""

from __future__ import annotations

from contextlib import asynccontextmanager
from collections.abc import AsyncIterator
import csv
import getpass
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import mcp
import mcp.types as mcp_types
import pytest
from mcp.client.stdio import StdioServerParameters, stdio_client

_FALLBACK_BASETEMP: Path | None = None


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    """Fallback ``basetemp`` if ``%TEMP%\\pytest-of-<user>`` is ACL-blocked on Windows."""
    global _FALLBACK_BASETEMP
    if config.option.basetemp is not None:
        return
    try:
        user = getpass.getuser()
    except Exception:
        user = "unknown"
    default_root = Path(tempfile.gettempdir()) / f"pytest-of-{user}"
    if default_root.exists():
        try:
            with os.scandir(default_root):
                pass
        except PermissionError:
            fallback = Path(tempfile.gettempdir()) / f"inventor_mcp_pytest_{os.getpid()}"
            if fallback.exists():
                shutil.rmtree(fallback, ignore_errors=True)
            config.option.basetemp = str(fallback)
            _FALLBACK_BASETEMP = fallback


def pytest_unconfigure(config: pytest.Config) -> None:
    """Clean up fallback basetemp directory after test run."""
    global _FALLBACK_BASETEMP
    if _FALLBACK_BASETEMP is not None and _FALLBACK_BASETEMP.exists():
        shutil.rmtree(_FALLBACK_BASETEMP, ignore_errors=True)
        _FALLBACK_BASETEMP = None

REPO_ROOT = Path(__file__).resolve().parent.parent

BASELINE_18_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "inspect_environment",
        "manage_session",
        "list_open_documents",
        "create_document",
        "open_document",
        "save_document",
        "close_document",
        "inspect_model",
        "get_parameters",
        "get_iproperties",
        "get_mass_properties",
        "get_assembly_bom",
        "update_parameters",
        "update_iproperties",
        "create_part_feature",
        "export_cad",
        "render_viewport",
        "run_ilogic_rule",
    }
)

EXPANSION_18_TOOL_NAMES: frozenset[str] = frozenset(
    {
        # R2: Sketch, Topology & 3D Part Modeling
        "query_topology",
        "manage_sketch",
        "manage_work_geometry",
        "create_advanced_part_feature",
        "manage_part_features_and_states",
        # R3: Assembly Editing, Relationships, Analysis & Import
        "manage_assembly_components",
        "manage_assembly_relationships",
        "analyze_assembly",
        "manage_assembly_views_and_import",
        # R4: Drawings & Sheet Metal
        "manage_drawing_sheets",
        "create_drawing_views",
        "annotate_drawing",
        "manage_sheet_metal",
        # R5: iLogic, Transactions, Content Center, Presentation & COM Probe
        "manage_ilogic",
        "manage_transactions",
        "manage_content_center",
        "manage_presentation",
        "com_probe",
    }
)

EXPECTED_TOOL_NAMES: frozenset[str] = BASELINE_18_TOOL_NAMES | EXPANSION_18_TOOL_NAMES


def parse_call_tool_result(result: mcp_types.CallToolResult) -> dict[str, Any]:
    """Extract JSON/structured payload from an MCP ``CallToolResult``."""
    if isinstance(result.structured_content, dict):
        return result.structured_content

    for item in result.content:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                return parsed
    raise AssertionError(f"CallToolResult has no parseable JSON/structured payload: {result!r}")


def assert_tool_ok(result: mcp_types.CallToolResult) -> dict[str, Any]:
    """Assert an MCP ``CallToolResult`` succeeded and return its parsed dict payload."""
    payload = parse_call_tool_result(result)
    assert not result.is_error, f"Expected tool success, got error: {payload}"
    return payload


def assert_tool_error(
    result: mcp_types.CallToolResult,
    expected_code: str | None = None,
) -> dict[str, Any]:
    """Assert an MCP ``CallToolResult`` failed with structured error metadata."""
    assert result.is_error, f"Expected isError=True, got success: {result!r}"
    payload = parse_call_tool_result(result)
    if expected_code is not None:
        assert payload.get("status") == "ERROR", f"Unexpected error status: {payload}"
        assert payload.get("code") == expected_code, (
            f"Expected error code {expected_code!r}, got {payload.get('code')!r}: {payload}"
        )
        assert payload.get("recovery_hint"), f"Missing recovery_hint in error: {payload}"
    return payload


def list_inventor_pids() -> set[int]:
    """Return currently running ``Inventor.exe`` PIDs via Windows ``tasklist``."""
    out = subprocess.check_output(
        ["tasklist", "/FI", "IMAGENAME eq Inventor.exe", "/FO", "CSV", "/NH"],
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pids: set[int] = set()
    for row in csv.reader(io.StringIO(out)):
        if len(row) >= 2 and row[0].strip().lower() == "inventor.exe" and row[1].strip().isdigit():
            pids.add(int(row[1].strip()))
    return pids


def e2e_server_params(allowed_root: Path, lock_dir: Path) -> StdioServerParameters:
    """Create ``StdioServerParameters`` for isolated real-Inventor 2025 E2E sessions."""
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


def wait_for_pids_gone(pids_to_wait: set[int], timeout_s: float = 15.0) -> set[int]:
    """Poll until none of ``pids_to_wait`` remain running or timeout expires."""
    deadline = time.monotonic() + timeout_s
    remaining = list_inventor_pids() & pids_to_wait
    while remaining and time.monotonic() < deadline:
        time.sleep(0.25)
        remaining = list_inventor_pids() & pids_to_wait
    return remaining


@asynccontextmanager
async def isolated_e2e_session(
    work_dir: Path, pre_pids: set[int]
) -> AsyncIterator[mcp.ClientSession]:
    """Open an isolated real-Inventor 2025 MCP stdio session and tear down cleanly."""
    lock_dir = work_dir / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    params = e2e_server_params(allowed_root=work_dir, lock_dir=lock_dir)
    async with stdio_client(params) as (read_stream, write_stream):
        async with mcp.ClientSession(
            read_stream, write_stream, read_timeout_seconds=180.0
        ) as session:
            await session.initialize()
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
            try:
                yield session
            finally:
                try:
                    await session.call_tool("close_document", {"close_all": True})
                except Exception:
                    pass
                close_res = assert_tool_ok(
                    await session.call_tool(
                        "manage_session",
                        {"action": "close_worker"},
                        read_timeout_seconds=60.0,
                    )
                )
                assert close_res["worker_status"]["status"] == "not_started"
