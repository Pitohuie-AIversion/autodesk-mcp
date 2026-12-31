# Autodesk-MCP

Production Model Context Protocol (MCP) servers for Autodesk CAD/CAE desktop software on Windows.

## Repository Layout

- [`Inventor-MCP/`](Inventor-MCP/) — **Autodesk Inventor Professional 2025 MCP Server (`inventor-mcp` v0.2.0)** with **36 typed MCP tools** spanning R1–R5 engineering domains.

## Inventor-MCP Highlights (`v0.2.0`)

- **36 Typed MCP Tools** across 5 modules (100% backward-compatible with the 18 baseline tools):
  - **R1 (18 tools)**: Session/environment probing, document lifecycle (`.ipt`/`.iam`/`.idw`/`.dwg`/`.ipn`), read-only inspection (model tree, parameters, iProperties, mass properties, BOM), parametric/metadata/core part mutations, legacy iLogic, 11-format CAD export (incl. multi-sheet `.idw` -> `.dwg` fallback), and viewport rendering.
  - **R2 (5 tools)**: Geometry topology querying, 2D/3D sketch creation/constraints/dimensions, work planes/axes/points, advanced 3D features (extrude, revolve, sweep, loft, shell, rib, draft, thread, patterns, mirror, combine), feature edit/delete, appearances, and Model States.
  - **R3 (4 tools)**: Assembly component editing, Mate/Flush/Angle/Tangent/Insert constraints, Joints, occurrence patterns & mirror, interference & DOF analysis, CoW assembly-level BOM editing, Design Views / Positional Reps / Model States, and external CAD import.
  - **R4 (4 tools)**: Drawing sheets/borders/title blocks, 5 view types (base/projected/section/detail/break), dimensions/centerlines/surface texture/GD&T/parts lists/auto balloons, and sheet metal modeling + Flat Pattern DXF/DWG export (`zh-CN` & `en-US` rule aliases).
  - **R5 (5 tools)**: Full iLogic CRUD + event triggers, worker-scoped `TransactionManager` LIFO undo/redo & checkpoints, Content Center browsing/placement, Presentation (`.ipn`) exploded views, and policy-gated `com_probe` (offline `RxInventor.tlb` + blocklisted/CoW-enforced live COM).
- **Safety & Reliability**: Persistent COM STA worker subprocess, Base64-framed IPC, Copy-on-Write (CoW) with atomic rollback and SHA-256 source immutability checks, cross-process `FileLock`, and structured 12-code MCP error payloads.

## Quick Start

```powershell
cd Inventor-MCP

# Editable install (pre-populated Python environment)
& "D:\Program Files\Anaconda\python.exe" -m pip install -e . --no-build-isolation --no-deps

# Start MCP stdio server
& "D:\Program Files\Anaconda\python.exe" -m inventor_mcp --transport stdio
# Or via PowerShell 5.1 launcher
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\start_server.ps1" --transport stdio
```

## Verification

```powershell
cd Inventor-MCP

# Unit & MCP stdio contract tests (187 / 187 PASSED, no Inventor launch required)
& "D:\Program Files\Anaconda\python.exe" -m pytest tests/unit tests/contract -v

# Real Autodesk Inventor 2025 E2E suites (5 / 5 PASSED across R1-R5, 0 orphaned Inventor.exe processes)
& "D:\Program Files\Anaconda\python.exe" -m pytest tests/e2e -v -s
```

See [`Inventor-MCP/README.md`](Inventor-MCP/README.md) for full tool documentation, environment variables, client configurations, and current verification status.
