# Autodesk Inventor 2025 MCP Server (`inventor-mcp` v0.2.0)

Production-grade Model Context Protocol (MCP) server for **Autodesk Inventor Professional 2025** on Windows.

It exposes **36 typed MCP tools** across five engineering domains (**R1–R5**) over `stdio` (default), `streamable-http`, or `sse`, backed by a persistent single-threaded COM STA worker subprocess (`python -m inventor_mcp.bridge.worker`) with Base64-framed IPC, Copy-on-Write (CoW) mutation safety, cross-process `FileLock` protection, locale-independent GUID lookups (verified on `zh-CN` & `en-US`), and structured MCP error payloads.

All **18 baseline tools** from `v0.1.0` preserve backward-compatible names and parameter contracts.

---

## Architecture Highlights

- **Persistent COM STA Worker**: Cold-starting `Inventor.Application` takes ~30–45 seconds while COM pumps Windows messages until `app.Ready == True`. The MCP server isolates `pywin32` COM inside a dedicated STA child worker (`inventor_mcp.bridge.worker`), keeping `sys.stdout` strictly reserved for MCP JSON-RPC and reusing the warm Inventor instance across calls (<1 s/call).
- **Safe Session Modes (`attach_or_launch` vs `isolated`)**:
  - `attach_or_launch` (default): Attaches to an already-running GUI `Inventor.Application` without altering its visibility or quitting it on exit, or launches a hidden worker-owned headless instance if none is running.
  - `isolated`: Snapshots existing `Inventor.exe` PIDs, launches a dedicated hidden worker-owned instance via `DispatchEx`, and refuses to hide or terminate any pre-existing user GUI session.
- **Locale-Independent Inventor 2025 Automation**: Uses verified `ClientId` GUIDs for `TranslatorAddIn` exports, `InternalName` GUIDs + `PropId` integers for iProperties, origin work plane indices (`YZ=1`, `XZ=2`, `XY=3`), cross-locale `zh-CN` / `en-US` sheet metal rule and unfold aliases, `GB.idw` / `GB.dwg` drawing templates, and `UnitsOfMeasure` conversions (handling internal database units `cm` / `rad` / `kg` cleanly).
- **Copy-on-Write (CoW) & Path Guardrails**: Disk mutations never overwrite source `.ipt` / `.iam` / `.idw` / `.dwg` / `.ipn` files unless `in_place=True` is explicitly provided. Read-only inspection, BOM extraction, rendering, and CAD exports leave source files byte-identical (verified via SHA-256). Atomic rollback restores/cleans targets on failure.
- **Policy-Gated Long-Tail COM Access (`com_probe`)**: Supports offline `RxInventor.tlb` inspection (no Inventor launch required) plus strictly parsed, blocklisted, CoW-enforced live COM inspection and invocation for uncovered long-tail APIs.

---

## Prerequisites & Local Installation

- **OS**: Windows 10/11 (PowerShell 5.1+)
- **CAD**: Autodesk Inventor Professional 2025 (`C:\Program Files\Autodesk\Inventor 2025\Bin\Inventor.exe`, `RegistryVersion29.0`)
- **Python**: Python `>=3.12` (verified on Python `3.14.7` at `D:\Program Files\Anaconda\python.exe`) with `mcp>=2.3.0`, `pywin32>=308`, `pydantic>=2.10`, `filelock>=3.16`.

### Editable Install (Pre-populated Environment)

From `Inventor-MCP` (`d:\📁 01_Workspaces (代码与工程区)\Autodesk-MCP\Inventor-MCP`):

```powershell
& "D:\Program Files\Anaconda\python.exe" -m pip install -e . --no-build-isolation --no-deps
```

### Optional `uv` Invocation

When running via `uv`, pass `--no-project` with the host Python so `uv` uses the preinstalled `pywin32` / `mcp` environment directly without creating an empty `.venv` inside the repository:

```powershell
uv run --no-project --python "D:\Program Files\Anaconda\python.exe" python -m inventor_mcp --help
```

---

## Running the Server

### Direct Python / Console Script

Prefer `D:\Program Files\Anaconda\python.exe -m inventor_mcp` or `.\scripts\start_server.ps1` as the primary zero-`PATH`-assumption entrypoints. Note that `pip install -e . --no-build-isolation --no-deps` places `inventor-mcp.exe` in the user `Scripts` directory (e.g., `%APPDATA%\Python\Python314\Scripts`), which may not be on your default `PATH`.

```powershell
# Default stdio transport (primary zero-PATH entrypoint)
& "D:\Program Files\Anaconda\python.exe" -m inventor_mcp --transport stdio

# Installed console entrypoint (requires user Scripts dir on PATH)
inventor-mcp --transport stdio --mode attach_or_launch

# Isolated mode (launches dedicated hidden Inventor instance for automation/CI)
& "D:\Program Files\Anaconda\python.exe" -m inventor_mcp --transport stdio --mode isolated

# Optional Streamable HTTP or SSE transport
& "D:\Program Files\Anaconda\python.exe" -m inventor_mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

### PowerShell 5.1 Launcher Script

`scripts/start_server.ps1` dynamically resolves the repository root via `$PSScriptRoot` (avoiding non-ASCII path encoding issues in PowerShell 5.1) and enforces UTF-8 Python I/O:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File ".\scripts\start_server.ps1" --transport stdio
```

---

## Cold-Start Timeout & Session Guidance

1. **Client Timeout (`>= 180s`)**: Because launching Inventor 2025 via COM takes ~30–45 seconds on a cold machine, configure your MCP client's tool-call timeout to **at least `180` seconds (`180000` ms)**.
2. **Warm Up First with `manage_session(action="connect")`**: Agents should call `manage_session(action="connect")` at the start of a workflow (or check `inspect_environment(launch_if_needed=False)` first without starting Inventor). Tools emit MCP `notifications/progress` updates during cold startup and heavy operations when the client provides a progress token.
3. **Graceful Shutdown**: Closing the MCP transport triggers the server's lifespan shutdown hook, which closes worker-opened documents (`SkipSave=True`) and calls `app.Quit()` **only** on worker-owned `Inventor.exe` processes.

---

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `INVENTOR_MCP_MODE` | `attach_or_launch` | Session mode (`attach_or_launch` or `isolated`). Overridden by `--mode`. |
| `INVENTOR_MCP_ALLOWED_ROOTS` | *(unset)* | Optional semicolon-separated directory allowlist (`PATH_OUTSIDE_ALLOWED_ROOTS` enforced on all user file arguments; built-in Inventor `Templates` / `Catalog` roots remain read-only exempt where appropriate). |
| `INVENTOR_MCP_LOCK_DIR` | `%TEMP%\inventor_mcp_locks` | Directory for cross-process `FileLock` files (per-target-file write locks + `attach_session.lock`). |
| `INVENTOR_MCP_STARTUP_TIMEOUT_S` | `90.0` | COM `app.Ready` wait timeout in seconds. |
| `INVENTOR_MCP_OP_TIMEOUT_S` | `60.0` | Warm operation watchdog timeout in seconds. |
| `INVENTOR_MCP_HEAVY_TIMEOUT_S` | `180.0` | Heavy operation timeout in seconds (document creation, modeling, assembly edits/analysis, drawing/sheet metal, export/render, iLogic/Content Center/presentation/write `com_probe`). |
| `INVENTOR_MCP_BIN_DIR` | `C:\Program Files\Autodesk\Inventor 2025\Bin` | Path to Inventor 2025 `Bin` directory. |
| `PYTHONUTF8` / `PYTHONIOENCODING` | `1` / `utf-8` | Recommended in client configs to keep UTF-8 paths and Chinese locale strings intact. |

---

## Copy-on-Write (CoW) Safety Contract

All mutating tools follow a strict 5-case Copy-on-Write contract:

1. **`file_path` + distinct `output_path`**: Copies `file_path` to `output_path` on disk, opens `output_path`, mutates, rebuilds, saves `output_path` (via `Save2(False)` where supported to avoid overwriting unowned dependents), and verifies `file_path` SHA-256 is unchanged. On failure, pre-existing `output_path` bytes are restored or newly created targets are unlinked.
2. **`file_path` + same `output_path`**: Rejected with `COW_VIOLATION`.
3. **`file_path` + `output_path=None` + `in_place=False`**: Rejected with `COW_VIOLATION`.
4. **`file_path` + `output_path=None` + `in_place=True`**: Explicit opt-in to mutate and save `file_path` in place.
5. **Open document (`file_path=None`)**: Mutates in memory only unless `output_path` (CoW) or `in_place=True` (save active doc) is specified.

---

## Production MCP Tools (36 Tools)

### R1 — Session & Environment (2 Tools)
| Tool | Purpose |
| :--- | :--- |
| `inspect_environment` | Probe Inventor 2025 installation, version (`Major=29`), locale, templates, translators, and worker status (`launch_if_needed=False` avoids launching COM). |
| `manage_session` | `status` (no launch), `connect` (`attach_or_launch` / `isolated`), or `close_worker` (clean COM + worker teardown). |

### R1 — Document Lifecycle (5 Tools)
| Tool | Purpose |
| :--- | :--- |
| `list_open_documents` | List open documents (`full_file_name`, `display_name`, `document_type`, `dirty`, `is_active`). |
| `create_document` | Create `part`, `assembly`, `drawing`, `sheet_metal`, or `presentation` (`.ipn`) from metric/locale templates and optionally save to `output_path`. |
| `open_document` | Open `.ipt`, `.iam`, `.idw`, `.dwg`, or `.ipn` with optional `visible` and `read_only` tracking. |
| `save_document` | Save active/named document (`doc.Save()`) or save via `SaveAs(output_path, save_copy_as)`. |
| `close_document` | Close named/active document or `close_all=True` (`SkipSave = not save_changes`). |

### R1 — Inspection & Introspection (5 Tools, Strictly Read-Only)
| Tool | Purpose |
| :--- | :--- |
| `inspect_model` | Inspect Part features/sketches/work features/bounding box (incl. sheet metal flags), Assembly occurrence hierarchy (`max_depth`, `max_items`), Drawing sheets/views/annotation counts, or Presentation publications. |
| `get_parameters` | Read `all` / `model` / `user` / `reference` parameters converted to display units (not raw internal `cm`). |
| `get_iproperties` | Read Summary, Document Summary, Design Tracking, and User-Defined iProperties by locale-independent PropertySet GUIDs. |
| `get_mass_properties` | Compute mass (`kg`), volume (`cm³`/`mm³`), area, density, center of mass (`mm`), principal moments, and material. |
| `get_assembly_bom` | Read `structured`, `parts_only`, or `model_data` BOM rows from `.iam` without leaving dirty state on disk. |

### R1 — Parametric, Metadata & Core Part Features (3 Tools, CoW-Protected)
| Tool | Purpose |
| :--- | :--- |
| `update_parameters` | Validate expressions via `UnitsOfMeasure`, update/create parameters, rebuild (`doc.Update2(True)`), check feature health, and save via CoW. |
| `update_iproperties` | Update standard iProperties, custom iProperties, or active Part `Material` (copying from `AssetLibraries` if needed) via CoW. |
| `create_part_feature` | Execute validated 3D operations on `.ipt`: `sketch_rectangle_extrude`, `sketch_circle_extrude`, `fillet_edges`, `chamfer_edges`, `create_hole`, `suppress_feature`, `unsuppress_feature`. |

### R1 — Legacy iLogic, Export & Rendering (3 Tools)
| Tool | Purpose |
| :--- | :--- |
| `run_ilogic_rule` | `list` or `run` existing iLogic rules via iLogic AddIn `{3BDD8D79-2179-4B11-8A5A-257B1C0263AC}` (CoW-protected on `run`). |
| `export_cad` | Export via `TranslatorAddIn` `ClientId` GUIDs to `step`, `iges`, `sat`, `stl`, `obj`, `pdf`, `dwg` (including multi-sheet `.idw` -> `.dwg` `SaveAsInventorDWG` fallback and split-sheet cleanup), `dxf`, `dwf`, `gltf`, or `x_t`. |
| `render_viewport` | Render 3D Part/Assembly/Presentation camera view (`iso_top_right`, `front`, `top`, etc.) to PNG/JPEG on disk (up to `1920x1080`). |

### R2 — Sketch, Topology, Work Geometry & Advanced 3D Modeling (5 Tools)
| Tool | Purpose |
| :--- | :--- |
| `query_topology` | Query Part or Assembly occurrence `faces`, `edges`, or `bodies` by geometry type, surface normal (with `IsParamReversed` handling), proximity, bounding box, area, length, convexity, or face adjacency (read-only). |
| `manage_sketch` | Create, edit, add geometry, constraints, and dimensions, solve/inspect (`constraint_status`, profiles), or delete 2D and 3D sketches (with transitive point-merge tracking and profile refresh). |
| `manage_work_geometry` | `list`, `create_plane`, `create_axis`, `create_point`, or `delete` WorkPlanes, WorkAxes, and WorkPoints. |
| `create_advanced_part_feature` | Create `extrude_profile`, `revolve`, `sweep`, `loft`, `shell`, `rib`, `draft`, `thread`, `rectangular_pattern`, `circular_pattern`, `mirror`, and `combine_bodies` features (CoW-protected). |
| `manage_part_features_and_states` | `edit_feature`, `delete_feature`, `set_appearance` (`document`/`body`/`faces`), and Model States (`list`, `create`, `activate`, `delete`, `copy`). |

### R3 — Assembly Editing, Relationships, Analysis & CAD Import (4 Tools)
| Tool | Purpose |
| :--- | :--- |
| `manage_assembly_components` | `place`, `replace`, `delete`, `transform` (position/rotation), and `set_state` (`grounded`, `suppressed`, `visible`, `bom_structure`) on `.iam` occurrences. |
| `manage_assembly_relationships` | Create/edit/delete Mate, Flush, Angle, Tangent, and Insert constraints; create/delete Joints (`rigid`, `rotational`, `slider`, `cylindrical`, `planar`, `ball`); rectangular/circular occurrence patterns; and `mirror_components` (`reuse_transformed` / `create_mirrored_parts`). |
| `analyze_assembly` | Run read-only `interference` analysis and `dof` (degrees of freedom) analysis, or CoW-protected assembly-level `edit_bom` (`item_number`, `bom_structure`, `quantity_override`). |
| `manage_assembly_views_and_import` | List/create/activate/delete Design Views, Positional Representations, and Model States; import external CAD (e.g., STEP/IGES) via `anycad_reference` or `convert_and_place`. |

### R4 — Drawing Automation & Sheet Metal (4 Tools)
| Tool | Purpose |
| :--- | :--- |
| `manage_drawing_sheets` | `list`, `add`, `activate`, `delete`, `populate_title_block` (prompt texts / iProperties), and `configure_border` on `.idw` / `.dwg` sheets. |
| `create_drawing_views` | Place `base`, `projected`, `section`, `detail`, and `break` views on drawing sheets with scale, orientation, view style, and label configuration. |
| `annotate_drawing` | `retrieve_dimensions`, `add_dimension` (`linear`/`diameter`/`radius`/`angular`), `add_centerlines` (`automated`/`centermark_circles`/`bisector`), `add_surface_texture`, `add_gdt`, `insert_parts_list`, and `auto_balloon`. |
| `manage_sheet_metal` | `convert_to_sheet_metal`, `list_rules`, `set_rule` (incl. K-factor, thickness, bend radius, `zh-CN`/`en-US` aliases), `face`, `flange`, `contour_flange`, `bend`, `hem`, `cut`, `punch`, `generate_flat_pattern`, and `export_flat_pattern` (DXF/DWG). |

### R5 — iLogic CRUD, Transactions, Content Center, Presentations & COM Probe (5 Tools)
| Tool | Purpose |
| :--- | :--- |
| `manage_ilogic` | Full iLogic rule CRUD (`list`, `get`, `create`, `update`, `delete`), `run` with arguments (`NameValueMap`), and event trigger management (`get_triggers`, `set_triggers`). |
| `manage_transactions` | Worker-scoped `TransactionManager` control: `status`, `start`, `commit`, `abort`, `set_checkpoint`, `goto_checkpoint`, and LIFO multi-step `undo` / `redo`. |
| `manage_content_center` | Probe local `.idcl` libraries & live COM availability (`status`), `browse` categories/families, `list_members`, and `place_member` into assemblies. |
| `manage_presentation` | `create`, `inspect`, and `add_tweak` (translation/rotation with trails and Rodrigues rotation matrices) for exploded Presentation (`.ipn`) documents. |
| `com_probe` | Offline `RxInventor.tlb` `search_typelib` / `inspect_type` (no Inventor launch), plus policy-gated live `inspect_object` / `invoke_com` with strict path parsing, hard blocklist, `__com_ref__` validation, and CoW write gating. |

---

## Verification & Automated Tests

Run the unit and MCP stdio protocol contract tests (fast, no Inventor launch required):

```powershell
& "D:\Program Files\Anaconda\python.exe" -m pytest tests/unit tests/contract -v
```

Test modules:
- `tests/unit/test_safety_and_schemas.py` — CoW truth table, path/lock guardrails, IPC framing, 12 `ErrorCode` schemas, local Inventor 2025 probe, and baseline regressions.
- `tests/unit/test_expansion_schemas_and_policies.py` — R2–R5 schemas, entity selectors, unit/matrix helpers, cross-locale sheet metal aliases, `com_probe` policies, and offline `RxInventor.tlb` checks.
- `tests/unit/test_challenger_regressions.py` — Adversarial boundary, security, policy, LIFO transaction, multi-sheet `.dwg`, and non-finite float regression tests.
- `tests/contract/test_mcp_stdio_protocol.py` — Live MCP `stdio` handshake, all 36 tool schemas (incl. 18 baseline backward-compat contracts), stdout JSON-RPC purity, and structured error contracts.

Run the real-machine Autodesk Inventor 2025 End-to-End suites (`INVENTOR_MCP_MODE=isolated`, cleans up temp files and worker-owned Inventor processes automatically):

```powershell
& "D:\Program Files\Anaconda\python.exe" -m pytest tests/e2e -v -s
```

Real Inventor 2025 E2E modules:
- `tests/e2e/test_inventor_2025_e2e.py` (R1 baseline full lifecycle)
- `tests/e2e/test_r2_modeling_e2e.py` (R2 sketch, topology, work geometry, 3D modeling, appearances, Model States)
- `tests/e2e/test_r3_assembly_e2e.py` (R3 assembly editing, constraints, joints, interference, DOF, patterns, mirror, BOM, views, STEP import)
- `tests/e2e/test_r4_drawing_sheetmetal_e2e.py` (R4 drawing sheets/views/annotations/PDF+DWG export and sheet metal modeling/Flat Pattern DXF/DWG)
- `tests/e2e/test_r5_automation_e2e.py` (R5 iLogic CRUD/triggers, LIFO transactions, `.ipn` exploded view, `com_probe`, live Content Center placement)

### Current Verification Status (`v0.2.0`)
- **Unit & Contract Suite**: **183 / 183 PASSED** (`tests/unit` + `tests/contract`).
- **Gate 2 Review & Adversarial Probes**: All 3 review shards `APPROVED` (`0 BLOCKER, 0 MAJOR, 0 MINOR`); empirical challenger probes **117 / 117 PASSED**.
- **Real Inventor 2025 E2E**: R1, R3, and R5 suites passed end-to-end on Autodesk Inventor Professional 2025 (`RegistryVersion29.0`, `zh-CN`). R2 (through Section 2 `inner_wall_face`; `RibSketch` updated to `Edge` projections) and R4 (drawing suite & sheet metal through `cut`; `bend` split to `sm_bend_ipt`) are ready for final full 5/5 re-run after resetting the host Windows `WinSta0` `UserAtomTable` (logoff/reboot).

---

## MCP Client Configuration

Ready-to-paste client snippets for **Claude Desktop**, **Cursor**, **VS Code**, **Antigravity / generic stdio**, **`uv --no-project`**, and **PowerShell 5.1** are provided in [`examples/mcp_client_configs.json`](examples/mcp_client_configs.json).
