"""CAD export and offscreen viewport rendering handlers for Inventor 2025."""

from __future__ import annotations

import base64
import contextlib
import glob
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    file_write_lock,
    format_com_error,
    open_target_document,
    session_lock_if_attached,
    validate_user_path,
)
from inventor_mcp.config import (
    DEFAULT_DESIGN_DATA_ROOT,
    TRANSLATOR_ADDINS,
    VIEW_ORIENTATION_MAP,
    DisplayModeEnum,
    DocumentTypeEnum,
    IOMechanismEnum,
)
from inventor_mcp.safety import compute_sha256
from inventor_mcp.schemas import ErrorCode

_MAX_INLINE_BASE64_BYTES = 256 * 1024
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def _set_nvm_option(nvm: Any, key: str, value: Any) -> None:
    """Set or add a key/value pair in an Inventor ``NameValueMap``."""
    with contextlib.suppress(Exception):
        nvm.Remove(key)
    try:
        nvm.Add(key, value)
        return
    except Exception:
        pass
    nvm.SetValue(key, value)


def _prepare_acad_ini_if_needed(
    app: Any,
    fmt: str,
    nvm: Any,
    user_options: dict[str, Any],
) -> Path | None:
    """Ensure ``Export_Acad_IniFile`` points to a valid non-transmittal INI when exporting DWG/DXF."""
    if fmt not in ("dwg", "dxf") or "Export_Acad_IniFile" in user_options:
        return None

    existing_ini: str = ""
    with contextlib.suppress(Exception):
        existing_ini = str(nvm.Value("Export_Acad_IniFile") or "").strip()

    source_ini: Path | None = None
    existing_text: str | None = None
    if existing_ini and Path(existing_ini).is_file():
        existing_path = Path(existing_ini)
        existing_text = existing_path.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"(?im)^\s*USE\s+TRANSMITTAL\s*=\s*Yes\s*$", existing_text):
            return None
        source_ini = existing_path
    else:
        ini_name = f"export{fmt}.ini"
        candidates: list[Path] = []
        with contextlib.suppress(Exception):
            dd_path = str(getattr(app.FileLocations, "DesignDataPath", "") or "").strip()
            if dd_path:
                candidates.append(Path(dd_path) / "DWG-DXF" / ini_name)
        candidates.append(DEFAULT_DESIGN_DATA_ROOT / "DWG-DXF" / ini_name)

        source_ini = next((p for p in candidates if p.is_file()), None)
        if source_ini is None:
            return None

    text = (
        existing_text
        if existing_text is not None
        else source_ini.read_text(encoding="utf-8", errors="replace")
    )
    patched = re.sub(
        r"(?im)^\s*USE\s+TRANSMITTAL\s*=\s*Yes\s*$",
        "USE TRANSMITTAL=No",
        text,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f"inventor_mcp_{fmt}_", suffix=".ini")
    os_close_and_write = Path(tmp_name)
    try:
        os.close(fd)
        os_close_and_write.write_text(patched, encoding="utf-8")
    except Exception:
        with contextlib.suppress(Exception):
            os_close_and_write.unlink()
        return None

    _set_nvm_option(nvm, "Export_Acad_IniFile", str(os_close_and_write))
    return os_close_and_write


def handle_export_cad(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.EXPORT_CAD`` (strictly read-only on source document)."""
    fmt = str(params["format"]).strip().lower()
    output_path_raw = str(params["output_path"])
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    options = dict(params.get("options") or {})

    if fmt not in TRANSLATOR_ADDINS:
        raise InventorHandlerError(
            ErrorCode.EXPORT_FAILED,
            f"Unsupported export format '{fmt}'. Supported: {sorted(TRANSLATOR_ADDINS.keys())}.",
            details={"format": fmt},
        )

    meta = TRANSLATOR_ADDINS[fmt]
    client_id = str(meta["client_id"])
    out_path = validate_user_path(output_path_raw, ctx)

    with session_lock_if_attached(ctx), file_write_lock(out_path, ctx):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            app = ctx.app
            assert app is not None

            try:
                addin = app.ApplicationAddIns.ItemById(client_id)
            except Exception as exc:
                raise InventorHandlerError(
                    ErrorCode.EXPORT_FAILED,
                    f"TranslatorAddIn for '{fmt}' ({client_id}) could not be retrieved: {exc}",
                    details={"format": fmt, "client_id": client_id},
                ) from exc

            if addin is None:
                raise InventorHandlerError(
                    ErrorCode.EXPORT_FAILED,
                    f"TranslatorAddIn for '{fmt}' ({client_id}) is not available in this Inventor session.",
                    details={"format": fmt, "client_id": client_id},
                )

            if not bool(getattr(addin, "Activated", False)):
                addin.Activate()

            trans_ctx = app.TransientObjects.CreateTranslationContext()
            trans_ctx.Type = int(IOMechanismEnum.kFileBrowseIOMechanism)
            nvm = app.TransientObjects.CreateNameValueMap()

            with contextlib.suppress(Exception):
                addin.HasSaveCopyAsOptions(doc, trans_ctx, nvm)

            temp_ini_path = _prepare_acad_ini_if_needed(app, fmt, nvm, options)
            is_drawing_dwg = (
                fmt == "dwg"
                and int(getattr(doc, "DocumentType", 0))
                == int(DocumentTypeEnum.kDrawingDocumentObject)
            )
            use_inventor_dwg = bool(options.pop("inventor_dwg", False))
            keep_split_sheets = bool(options.pop("keep_split_sheets", False))
            split_pattern = f"{glob.escape(out_path.stem)}_*{glob.escape(out_path.suffix)}"
            pre_existing_splits = (
                set(out_path.parent.glob(split_pattern)) if is_drawing_dwg else set()
            )
            try:
                if is_drawing_dwg and use_inventor_dwg:
                    try:
                        doc.SaveAsInventorDWG(str(out_path), True)
                    except Exception as exc:
                        hr, msg = format_com_error(exc)
                        raise InventorHandlerError(
                            ErrorCode.EXPORT_FAILED,
                            f"SaveAsInventorDWG failed to export '{doc.DisplayName}' to '{out_path}': {msg}",
                            details={
                                "format": fmt,
                                "client_id": client_id,
                                "hresult": hr,
                                "com_message": msg,
                            },
                        ) from exc
                else:
                    for opt_k, opt_v in options.items():
                        _set_nvm_option(nvm, str(opt_k), opt_v)

                    data_medium = app.TransientObjects.CreateDataMedium()
                    data_medium.FileName = str(out_path)

                    try:
                        addin.SaveCopyAs(doc, trans_ctx, nvm, data_medium)
                    except Exception as exc:
                        hr, msg = format_com_error(exc)
                        raise InventorHandlerError(
                            ErrorCode.EXPORT_FAILED,
                            f"TranslatorAddIn '{fmt}' failed to export '{doc.DisplayName}' to '{out_path}': {msg}",
                            details={
                                "format": fmt,
                                "client_id": client_id,
                                "hresult": hr,
                                "com_message": msg,
                            },
                        ) from exc

                    if is_drawing_dwg and (
                        not out_path.is_file() or out_path.stat().st_size <= 0
                    ):
                        new_splits = [
                            p
                            for p in out_path.parent.glob(split_pattern)
                            if p not in pre_existing_splits
                        ]
                        if new_splits:
                            if not keep_split_sheets:
                                for sp in new_splits:
                                    with contextlib.suppress(Exception):
                                        sp.unlink()
                            try:
                                doc.SaveAsInventorDWG(str(out_path), True)
                            except Exception as exc:
                                hr, msg = format_com_error(exc)
                                raise InventorHandlerError(
                                    ErrorCode.EXPORT_FAILED,
                                    f"SaveAsInventorDWG fallback failed to export '{doc.DisplayName}' to '{out_path}': {msg}",
                                    details={
                                        "format": fmt,
                                        "client_id": client_id,
                                        "hresult": hr,
                                        "com_message": msg,
                                    },
                                ) from exc
            finally:
                if temp_ini_path is not None:
                    with contextlib.suppress(Exception):
                        temp_ini_path.unlink()

            if not out_path.is_file() or out_path.stat().st_size <= 0:
                raise InventorHandlerError(
                    ErrorCode.EXPORT_FAILED,
                    f"Export to '{out_path}' produced no output or an empty file.",
                    details={"format": fmt, "output_path": str(out_path)},
                )

            size_bytes = out_path.stat().st_size
            sha256 = compute_sha256(out_path)
            return {
                "output_path": str(out_path),
                "format": fmt,
                "translator_client_id": client_id,
                "size_bytes": size_bytes,
                "sha256": sha256,
                "source_document": str(doc.DisplayName),
                "worker_status": ctx.worker_status_dict(),
            }


def _ensure_image_format(out_path: Path) -> None:
    """Ensure PNG/JPEG file on disk matches its requested image format."""
    ext = out_path.suffix.lower()
    if ext == ".png":
        header = out_path.read_bytes()[:8]
        if header == _PNG_SIGNATURE:
            return
        try:
            from PIL import Image

            with Image.open(out_path) as img:
                img.save(out_path, format="PNG")
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.EXPORT_FAILED,
                f"Rendered output '{out_path}' is not a valid PNG and conversion failed: {exc}",
            ) from exc
    elif ext in (".jpg", ".jpeg"):
        header = out_path.read_bytes()[:3]
        if header == b"\xff\xd8\xff":
            return
        try:
            from PIL import Image

            with Image.open(out_path) as img:
                img.convert("RGB").save(out_path, format="JPEG")
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.EXPORT_FAILED,
                f"Rendered output '{out_path}' is not a valid JPEG and conversion failed: {exc}",
            ) from exc


def handle_render_viewport(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.RENDER_VIEWPORT`` (strictly read-only on source document)."""
    output_path_raw = str(params["output_path"])
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    orientation = str(params.get("orientation", "iso_top_right")).strip().lower()
    width = int(params.get("width", 1280))
    height = int(params.get("height", 720))
    shaded_with_edges = bool(params.get("shaded_with_edges", True))
    inline_base64 = bool(params.get("inline_base64", False))

    if orientation not in VIEW_ORIENTATION_MAP:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported orientation '{orientation}'. Valid: {sorted(VIEW_ORIENTATION_MAP.keys())}.",
        )

    out_path = validate_user_path(output_path_raw, ctx)

    with session_lock_if_attached(ctx), file_write_lock(out_path, ctx):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            app = ctx.app
            assert app is not None
            doc_type = int(doc.DocumentType)

            if doc_type in (
                int(DocumentTypeEnum.kPartDocumentObject),
                int(DocumentTypeEnum.kAssemblyDocumentObject),
            ):
                prior_display_mode = None
                active_view = None
                if shaded_with_edges:
                    with contextlib.suppress(Exception):
                        if int(doc.Views.Count) > 0:
                            active_view = doc.Views.Item(1)
                            prior_display_mode = int(active_view.DisplayMode)
                            active_view.DisplayMode = int(DisplayModeEnum.kShadedWithEdgesRendering)

                try:
                    cam = app.TransientObjects.CreateCamera()
                    cam.SceneObject = doc.ComponentDefinition
                    cam.ViewOrientationType = int(VIEW_ORIENTATION_MAP[orientation])
                    cam.Fit()
                    cam.ApplyWithoutTransition()
                    cam.SaveAsBitmap(str(out_path), width, height)
                except Exception as exc:
                    hr, msg = format_com_error(exc)
                    raise InventorHandlerError(
                        ErrorCode.EXPORT_FAILED,
                        f"Failed to render viewport for '{doc.DisplayName}': {msg}",
                        details={"hresult": hr, "com_message": msg},
                    ) from exc
                finally:
                    if active_view is not None and prior_display_mode is not None:
                        with contextlib.suppress(Exception):
                            active_view.DisplayMode = prior_display_mode

            elif doc_type == int(DocumentTypeEnum.kDrawingDocumentObject):
                views_count = 0
                with contextlib.suppress(Exception):
                    views_count = int(doc.Views.Count)
                if views_count <= 0:
                    raise InventorHandlerError(
                        ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
                        "Offscreen DrawingDocument has no active View for bitmap rendering.",
                        recovery_hint="Use export_cad(format='pdf'|'dwg') for drawings or open drawing visibly",
                    )
                try:
                    doc.Views.Item(1).SaveAsBitmap(str(out_path), width, height)
                except Exception as exc:
                    hr, msg = format_com_error(exc)
                    raise InventorHandlerError(
                        ErrorCode.EXPORT_FAILED,
                        f"Failed to render drawing view for '{doc.DisplayName}': {msg}",
                        details={"hresult": hr, "com_message": msg},
                    ) from exc
            elif doc_type == int(DocumentTypeEnum.kPresentationDocumentObject):
                was_dirty = bool(getattr(doc, "Dirty", False))
                added_view = False
                view = None
                try:
                    if int(doc.Views.Count) > 0:
                        view = doc.Views.Item(1)
                    else:
                        view = doc.Views.Add()
                        added_view = True
                    cam = view.Camera
                    cam.ViewOrientationType = int(VIEW_ORIENTATION_MAP[orientation])
                    cam.Fit()
                    cam.ApplyWithoutTransition()
                    cam.SaveAsBitmap(str(out_path), width, height)
                except Exception as exc:
                    hr, msg = format_com_error(exc)
                    raise InventorHandlerError(
                        ErrorCode.EXPORT_FAILED,
                        f"Failed to render presentation viewport for '{doc.DisplayName}': {msg}",
                        details={"hresult": hr, "com_message": msg},
                    ) from exc
                finally:
                    if added_view and view is not None and not _opened_temp:
                        with contextlib.suppress(Exception):
                            view.Close()
                        if not was_dirty:
                            with contextlib.suppress(Exception):
                                doc.Dirty = False
            else:
                raise InventorHandlerError(
                    ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
                    f"Viewport rendering is not supported for document type '{doc_type}'.",
                )

            if not out_path.is_file() or out_path.stat().st_size <= 0:
                raise InventorHandlerError(
                    ErrorCode.EXPORT_FAILED,
                    f"Viewport render produced no output or an empty file at '{out_path}'.",
                )

            _ensure_image_format(out_path)
            size_bytes = out_path.stat().st_size
            sha256 = compute_sha256(out_path)

            inline_data: str | None = None
            if inline_base64 and size_bytes <= _MAX_INLINE_BASE64_BYTES:
                inline_data = base64.b64encode(out_path.read_bytes()).decode("ascii")

            return {
                "output_path": str(out_path),
                "width": width,
                "height": height,
                "size_bytes": size_bytes,
                "sha256": sha256,
                "orientation": orientation,
                "inline_base64_data": inline_data,
                "worker_status": ctx.worker_status_dict(),
            }
