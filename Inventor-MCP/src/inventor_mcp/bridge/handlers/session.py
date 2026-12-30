"""Session, environment, and document lifecycle handlers for Inventor 2025."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import pywintypes

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    file_write_lock,
    find_open_document,
    get_doc_type_name,
    get_doc_units_str,
    iter_com_collection,
    normalize_path_key,
    open_document_with_options,
    session_lock_if_attached,
    validate_user_path,
)
from inventor_mcp.config import (
    TRANSLATOR_ADDINS,
    TRANSLATOR_BY_GUID,
    DocumentTypeEnum,
    probe_local_installation,
)
from inventor_mcp.safety import compute_sha256
from inventor_mcp.schemas import ErrorCode

_TRANSLATOR_ADDIN_TYPE = 1795  # ApplicationAddInTypeEnum.kTranslationApplicationAddIn


def _collect_live_translators(app: Any) -> list[dict[str, Any]]:
    """Collect TranslatorAddIn entries from a live ``Inventor.Application``."""
    items: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for addin in iter_com_collection(app.ApplicationAddIns):
        try:
            addin_type = int(getattr(addin, "AddInType", 0))
            client_id = str(getattr(addin, "ClientId", "") or "").strip()
            norm_id = client_id.upper()
            if addin_type != _TRANSLATOR_ADDIN_TYPE and norm_id not in TRANSLATOR_BY_GUID:
                continue
            fmt = TRANSLATOR_BY_GUID.get(norm_id)
            extensions: list[str] = []
            if fmt and fmt in TRANSLATOR_ADDINS:
                extensions = list(TRANSLATOR_ADDINS[fmt]["extensions"])
            else:
                raw_exts = getattr(addin, "FileExtensions", None)
                if raw_exts:
                    extensions = [str(e) for e in raw_exts]
            seen_ids.add(norm_id)
            items.append(
                {
                    "name": str(getattr(addin, "DisplayName", "") or fmt or client_id),
                    "format": fmt,
                    "client_id": client_id,
                    "extensions": extensions,
                    "activated": bool(getattr(addin, "Activated", False)),
                }
            )
        except Exception:
            continue
    return items


def handle_inspect_environment(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.INSPECT_ENVIRONMENT``."""
    include_translators = bool(params.get("include_translators", True))
    include_templates = bool(params.get("include_templates", True))
    launch_if_needed = bool(params.get("launch_if_needed", False))

    info = probe_local_installation(
        bin_dir=ctx.settings.bin_dir,
        include_templates=include_templates,
        include_translators=include_translators,
    )

    if launch_if_needed and not ctx.is_app_alive():
        ctx.ensure_app()

    if ctx.is_app_alive():
        app = ctx.app
        assert app is not None
        try:
            sv = app.SoftwareVersion
            major = int(sv.Major)
            minor = int(sv.Minor)
            build = int(sv.BuildIdentifier)
            display = str(sv.DisplayVersion)
            info["version"] = {
                "display": display,
                "product_version": f"{major}.{minor}.{build}",
                "major": major,
                "minor": minor,
                "build": build,
                "registry_version": info["version"].get("registry_version"),
            }
            info["product_name"] = str(getattr(sv, "ProductName", info["product_name"]))
        except Exception:
            pass

        try:
            proj = app.DesignProjectManager.ActiveDesignProject
            info["active_project"] = str(getattr(proj, "FullFileName", "") or getattr(proj, "Name", "")) or None
            if include_templates:
                live_tpath = str(getattr(proj, "TemplatesPath", "") or "")
                if live_tpath:
                    info["templates_path"] = live_tpath
        except Exception:
            pass

        if include_translators:
            live_translators = _collect_live_translators(app)
            if live_translators:
                info["translators"] = live_translators

    info["worker_status"] = ctx.worker_status_dict()
    return info


def handle_manage_session(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_SESSION``."""
    action = str(params.get("action", "status"))
    mode = str(params.get("mode", ctx.mode))
    visible = bool(params.get("visible", False))
    silent = bool(params.get("silent", True))

    if mode not in ("attach_or_launch", "isolated"):
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported session mode '{mode}'.",
        )

    if action == "status":
        open_count = 0
        if ctx.is_app_alive():
            try:
                open_count = int(ctx.app.Documents.Count)  # type: ignore[union-attr]
            except Exception:
                open_count = 0
        return {
            "action": "status",
            "worker_status": ctx.worker_status_dict(),
            "open_document_count": open_count,
            "message": "Worker ready." if ctx.is_app_alive() else "Worker not started.",
        }

    if action == "close_worker":
        status = ctx.close_worker()
        return {
            "action": "close_worker",
            "worker_status": status,
            "open_document_count": 0,
            "message": "Worker closed cleanly.",
        }

    if action == "connect":
        if ctx.is_app_alive() and mode != ctx.mode:
            ctx.close_worker()

        app = ctx.ensure_app(mode=mode, visible=visible, silent=silent)  # type: ignore[arg-type]
        if ctx.owned_process:
            try:
                app.Visible = visible
                app.SilentOperation = silent
            except Exception:
                pass
        open_count = 0
        try:
            open_count = int(app.Documents.Count)
        except Exception:
            open_count = 0
        return {
            "action": "connect",
            "worker_status": ctx.worker_status_dict(),
            "open_document_count": open_count,
            "message": f"Connected in '{ctx.mode}' mode (owned_process={ctx.owned_process}).",
        }

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported manage_session action '{action}'.",
    )


def handle_list_open_documents(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.LIST_OPEN_DOCUMENTS``."""
    del params
    app = ctx.ensure_app()
    active_doc = getattr(app, "ActiveDocument", None)
    active_internal = str(getattr(active_doc, "InternalName", "") or "") if active_doc else ""
    active_disp = str(getattr(active_doc, "DisplayName", "") or "") if active_doc else ""

    docs: list[dict[str, Any]] = []
    for doc in iter_com_collection(app.Documents):
        internal = str(getattr(doc, "InternalName", "") or "")
        disp = str(getattr(doc, "DisplayName", "") or "")
        is_active = bool(
            active_doc is not None
            and ((active_internal and internal == active_internal) or (not active_internal and disp == active_disp))
        )
        docs.append(
            {
                "full_file_name": str(getattr(doc, "FullFileName", "") or ""),
                "display_name": disp,
                "document_type": get_doc_type_name(doc),
                "dirty": bool(getattr(doc, "Dirty", False)),
                "is_active": is_active,
            }
        )

    return {
        "documents": docs,
        "count": len(docs),
        "worker_status": ctx.worker_status_dict(),
    }


def _resolve_template_path(
    ctx: WorkerContext,
    app: Any,
    doc_type: str,
    template: str | None,
) -> str:
    """Resolve an Inventor template path, honoring ``TemplatesPath`` exemption."""
    probe = probe_local_installation(
        bin_dir=ctx.settings.bin_dir,
        include_templates=True,
        include_translators=False,
    )
    templates_map: dict[str, str] = probe.get("templates") or {}
    templates_root_str: str | None = probe.get("templates_path")

    try:
        live_tpath = str(app.DesignProjectManager.ActiveDesignProject.TemplatesPath or "")
        if live_tpath and Path(live_tpath).is_dir():
            templates_root_str = live_tpath
    except Exception:
        pass

    if template:
        cand = Path(template)
        if cand.is_absolute():
            validated = validate_user_path(str(cand), ctx, allow_templates=True)
            if not validated.is_file():
                raise InventorHandlerError(
                    ErrorCode.MODEL_NOT_FOUND,
                    f"Template file does not exist: '{validated}'.",
                    details={"template": template},
                )
            return str(validated)

        # Relative to TemplatesPath
        if templates_root_str:
            rel_candidate = Path(templates_root_str) / template
            if rel_candidate.is_file():
                validated = validate_user_path(str(rel_candidate), ctx, allow_templates=True)
                return str(validated)
            # Also try under Metric subfolder
            metric_candidate = Path(templates_root_str) / "Metric" / template
            if metric_candidate.is_file():
                validated = validate_user_path(str(metric_candidate), ctx, allow_templates=True)
                return str(validated)

        raise InventorHandlerError(
            ErrorCode.MODEL_NOT_FOUND,
            f"Relative template '{template}' was not found under TemplatesPath '{templates_root_str}'.",
            details={"template": template, "templates_path": templates_root_str},
        )

    # Default template per doc_type
    if doc_type in templates_map and Path(templates_map[doc_type]).is_file():
        return templates_map[doc_type]

    # Fallback via Inventor FileManager.GetTemplateFile
    type_enum_map = {
        "part": int(DocumentTypeEnum.kPartDocumentObject),
        "assembly": int(DocumentTypeEnum.kAssemblyDocumentObject),
        "drawing": int(DocumentTypeEnum.kDrawingDocumentObject),
        "sheet_metal": int(DocumentTypeEnum.kPartDocumentObject),
        "presentation": int(DocumentTypeEnum.kPresentationDocumentObject),
    }
    try:
        fallback = str(app.FileManager.GetTemplateFile(type_enum_map[doc_type]))
        if fallback and Path(fallback).is_file():
            return fallback
    except Exception:
        pass

    raise InventorHandlerError(
        ErrorCode.MODEL_NOT_FOUND,
        f"No default Inventor template found for document type '{doc_type}'.",
        details={"doc_type": doc_type, "templates_path": templates_root_str},
    )


def handle_create_document(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.CREATE_DOCUMENT``."""
    doc_type = str(params["doc_type"])
    template = params.get("template")
    output_path_raw = params.get("output_path")
    visible = bool(params.get("visible", False))

    type_enum_map = {
        "part": int(DocumentTypeEnum.kPartDocumentObject),
        "assembly": int(DocumentTypeEnum.kAssemblyDocumentObject),
        "drawing": int(DocumentTypeEnum.kDrawingDocumentObject),
        "sheet_metal": int(DocumentTypeEnum.kPartDocumentObject),
        "presentation": int(DocumentTypeEnum.kPresentationDocumentObject),
    }
    if doc_type not in type_enum_map:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported doc_type '{doc_type}'.",
        )

    out_path: Path | None = (
        validate_user_path(output_path_raw, ctx) if output_path_raw is not None else None
    )

    app = ctx.ensure_app()
    template_used = _resolve_template_path(ctx, app, doc_type, template)

    with session_lock_if_attached(ctx):
        doc = app.Documents.Add(type_enum_map[doc_type], template_used, visible)
        ctx.mark_worker_opened(doc)

        sha256: str | None = None
        saved_to_disk = False
        file_path_str: str | None = None

        if out_path is not None:
            with file_write_lock(out_path, ctx):
                out_path.parent.mkdir(parents=True, exist_ok=True)
                doc.SaveAs(str(out_path), False)
                ctx.mark_worker_opened(doc)
                sha256 = compute_sha256(out_path)
                saved_to_disk = True
                file_path_str = str(out_path)

        return {
            "display_name": str(doc.DisplayName),
            "full_file_name": str(getattr(doc, "FullFileName", "") or ""),
            "file_path": file_path_str,
            "document_type": get_doc_type_name(doc),
            "units": get_doc_units_str(doc),
            "template_used": template_used,
            "sha256": sha256,
            "saved_to_disk": saved_to_disk,
            "worker_status": ctx.worker_status_dict(),
        }


def handle_open_document(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.OPEN_DOCUMENT``."""
    file_path_raw = str(params["file_path"])
    visible = bool(params.get("visible", False))
    read_only = bool(params.get("read_only", False))

    resolved = validate_user_path(file_path_raw, ctx)
    if not resolved.is_file():
        raise InventorHandlerError(
            ErrorCode.MODEL_NOT_FOUND,
            f"Document file does not exist on disk: '{resolved}'.",
            details={"file_path": str(resolved)},
        )

    app = ctx.ensure_app()
    with session_lock_if_attached(ctx):
        doc = find_open_document(app, file_path=resolved)
        if doc is None:
            doc = open_document_with_options(
                app,
                resolved,
                visible=visible,
                skip_unresolved=read_only,
            )
            ctx.mark_worker_opened(doc)

        if read_only:
            ctx.mark_read_only(doc)
        else:
            ctx.clear_read_only(doc)

        sha256 = compute_sha256(resolved)
        return {
            "display_name": str(doc.DisplayName),
            "full_file_name": str(getattr(doc, "FullFileName", "") or str(resolved)),
            "document_type": get_doc_type_name(doc),
            "units": get_doc_units_str(doc),
            "sha256": sha256,
            "read_only": read_only,
            "worker_status": ctx.worker_status_dict(),
        }


def handle_save_document(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.SAVE_DOCUMENT``."""
    file_path_raw = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path_raw = params.get("output_path")
    save_copy_as = bool(params.get("save_copy_as", False))

    app = ctx.ensure_app()
    doc: Any | None = None
    if file_path_raw is not None:
        resolved_src = validate_user_path(str(file_path_raw), ctx)
        doc = find_open_document(app, file_path=resolved_src)
        if doc is None:
            raise InventorHandlerError(
                ErrorCode.DOCUMENT_NOT_OPEN,
                f"Document '{resolved_src}' is not currently open in Inventor.",
                details={"file_path": str(resolved_src)},
            )
    elif doc_name is not None:
        doc = find_open_document(app, doc_name=str(doc_name))
        if doc is None:
            raise InventorHandlerError(
                ErrorCode.DOCUMENT_NOT_OPEN,
                f"Document '{doc_name}' is not open.",
                details={"doc_name": doc_name},
            )
    else:
        doc = app.ActiveDocument
        if doc is None:
            raise InventorHandlerError(
                ErrorCode.DOCUMENT_NOT_OPEN,
                "No active document is open to save.",
            )

    full_name = str(getattr(doc, "FullFileName", "") or "")

    with session_lock_if_attached(ctx):
        if output_path_raw is not None:
            out_path = validate_user_path(str(output_path_raw), ctx)
            same_as_open = bool(full_name) and normalize_path_key(full_name) == normalize_path_key(out_path)
            if same_as_open and ctx.is_read_only_doc(doc):
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"Document '{doc.DisplayName}' was opened with read_only=True; specify a distinct output_path instead of overwriting '{out_path}'.",
                    details={"output_path": str(out_path)},
                )
            existing_target = find_open_document(app, file_path=out_path)
            if existing_target is not None and ctx.is_read_only_doc(existing_target):
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"Target output_path '{out_path}' is open read-only in Inventor; cannot overwrite it.",
                    details={"output_path": str(out_path)},
                )
            if save_copy_as and same_as_open:
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"save_copy_as=True cannot overwrite the same open source file '{out_path}'.",
                    details={"output_path": str(out_path)},
                )
            with file_write_lock(out_path, ctx):
                out_path.parent.mkdir(parents=True, exist_ok=True)
                doc.SaveAs(str(out_path), save_copy_as)
                if not save_copy_as:
                    ctx.clear_read_only(doc)
                    ctx.mark_worker_opened(doc)
                saved_path = out_path
        else:
            if ctx.is_read_only_doc(doc):
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"Document '{doc.DisplayName}' was opened with read_only=True; provide output_path to save.",
                )
            if not full_name:
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    "Unsaved document has no file path; provide output_path to save.",
                )
            saved_path = Path(full_name).resolve(strict=False)
            with file_write_lock(saved_path, ctx):
                doc.Save()

        sha256 = compute_sha256(saved_path)
        size_bytes = saved_path.stat().st_size
        return {
            "saved_path": str(saved_path),
            "display_name": str(doc.DisplayName),
            "sha256": sha256,
            "size_bytes": size_bytes,
            "save_copy_as": save_copy_as,
            "worker_status": ctx.worker_status_dict(),
        }


def handle_close_document(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.CLOSE_DOCUMENT``."""
    doc_name = params.get("doc_name")
    close_all = bool(params.get("close_all", False))
    save_changes = bool(params.get("save_changes", False))
    skip_save = not save_changes

    app = ctx.ensure_app()
    closed_names: list[str] = []

    with session_lock_if_attached(ctx):
        if close_all:
            initial_count = int(app.Documents.Count)
            max_passes = max(initial_count, 1) + 10
            for _ in range(max_passes):
                before_count = int(app.Documents.Count)
                if before_count <= 0:
                    break
                for idx in range(before_count, 0, -1):
                    try:
                        if idx > int(app.Documents.Count):
                            continue
                        doc = app.Documents.Item(idx)
                        disp = str(getattr(doc, "DisplayName", ""))
                        ctx.unmark_worker_opened(doc)
                        ctx.clear_read_only(doc)
                        doc.Close(skip_save)
                        if disp:
                            closed_names.append(disp)
                    except pywintypes.com_error:
                        # Closing a parent assembly/drawing may automatically close and
                        # disconnect child documents already in app.Documents.
                        continue
                after_count = int(app.Documents.Count)
                if after_count <= 0 or after_count >= before_count:
                    break
            ctx.worker_opened_internal_names.clear()
            ctx.worker_opened_paths.clear()
            ctx.read_only_keys.clear()
            ctx.clear_tracked_transactions()
        else:
            doc = (
                find_open_document(app, doc_name=str(doc_name))
                if doc_name is not None
                else app.ActiveDocument
            )
            if doc is None:
                raise InventorHandlerError(
                    ErrorCode.DOCUMENT_NOT_OPEN,
                    f"Open document '{doc_name}' was not found."
                    if doc_name is not None
                    else "No active document is open to close.",
                )
            disp = str(getattr(doc, "DisplayName", ""))
            ctx.unmark_worker_opened(doc)
            ctx.clear_read_only(doc)
            doc.Close(skip_save)
            closed_names.append(disp)

    return {
        "closed_documents": closed_names,
        "closed_count": len(closed_names),
        "worker_status": ctx.worker_status_dict(),
    }
