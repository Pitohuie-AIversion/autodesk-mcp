"""R4 drawing sheets, views, annotations, parts list, and title block handlers."""

from __future__ import annotations

import contextlib
import math
import re
from typing import Any, Callable

import pythoncom
import win32com.client

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    execute_cow_mutation,
    find_open_document,
    format_com_error,
    iter_com_collection,
    open_document_with_options,
    open_target_document,
    require_doc_type,
    validate_user_path,
)
from inventor_mcp.bridge.handlers.inspect import _find_property_set
from inventor_mcp.bridge.handlers.selectors import resolve_drawing_curve
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    CURVE_TYPE_NAMES,
    PROPSET_USER_DEFINED,
    STANDARD_IPROPERTY_MAP,
    CurveTypeEnum,
    DimensionTypeEnum,
    DocumentTypeEnum,
    DrawingSheetSizeEnum,
    DrawingViewStyleEnum,
    DrawingViewTypeEnum,
    GeometricCharacteristicEnum,
    PointIntentEnum,
    SurfaceTextureTypeEnum,
    ViewOrientationTypeEnum,
)
from inventor_mcp.schemas import EntitySelector, ErrorCode

HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

_SHEET_SIZE_MAP: dict[str, int] = {
    "A0": int(DrawingSheetSizeEnum.kA0DrawingSheetSize),
    "A1": int(DrawingSheetSizeEnum.kA1DrawingSheetSize),
    "A2": int(DrawingSheetSizeEnum.kA2DrawingSheetSize),
    "A3": int(DrawingSheetSizeEnum.kA3DrawingSheetSize),
    "A4": int(DrawingSheetSizeEnum.kA4DrawingSheetSize),
    "A": int(DrawingSheetSizeEnum.kADrawingSheetSize),
    "B": int(DrawingSheetSizeEnum.kBDrawingSheetSize),
    "C": int(DrawingSheetSizeEnum.kCDrawingSheetSize),
    "D": int(DrawingSheetSizeEnum.kDDrawingSheetSize),
    "E": int(DrawingSheetSizeEnum.kEDrawingSheetSize),
    "F": int(DrawingSheetSizeEnum.kFDrawingSheetSize),
    "CUSTOM": int(DrawingSheetSizeEnum.kCustomDrawingSheetSize),
}

_SHEET_SIZE_NAMES: dict[int, str] = {
    item.value: item.name.removeprefix("k").removesuffix("DrawingSheetSize")
    for item in DrawingSheetSizeEnum
}

_DRAWING_VIEW_TYPE_NAMES: dict[int, str] = {
    item.value: item.name.removeprefix("k").removesuffix("DrawingViewType")
    for item in DrawingViewTypeEnum
}

_PAGE_ORIENTATION_MAP: dict[str, int] = {
    "landscape": 10242,  # kLandscapePageOrientation
    "portrait": 10243,   # kPortraitPageOrientation
}

_VIEW_STYLE_MAP: dict[str, int] = {
    "hidden_line": int(DrawingViewStyleEnum.kHiddenLineDrawingViewStyle),
    "hidden_line_removed": int(DrawingViewStyleEnum.kHiddenLineRemovedDrawingViewStyle),
    "shaded": int(DrawingViewStyleEnum.kShadedDrawingViewStyle),
}

_BASE_ORIENTATION_MAP: dict[str, int] = {
    "front": int(ViewOrientationTypeEnum.kFrontViewOrientation),
    "back": int(ViewOrientationTypeEnum.kBackViewOrientation),
    "top": int(ViewOrientationTypeEnum.kTopViewOrientation),
    "bottom": int(ViewOrientationTypeEnum.kBottomViewOrientation),
    "left": int(ViewOrientationTypeEnum.kLeftViewOrientation),
    "right": int(ViewOrientationTypeEnum.kRightViewOrientation),
    "iso_top_right": int(ViewOrientationTypeEnum.kIsoTopRightViewOrientation),
    "iso_top_left": int(ViewOrientationTypeEnum.kIsoTopLeftViewOrientation),
}

_BREAK_ORIENTATION_MAP: dict[str, int] = {
    "horizontal": 84225,  # kHorizontalBreakOrientation
    "vertical": 84226,    # kVerticalBreakOrientation
}

_BREAK_STYLE_RECTANGULAR = 84481

_PARTS_LIST_LEVEL_MAP: dict[str, int] = {
    "structured": 46593,  # kStructured
    "parts_only": 46594,  # kPartsOnly
}

_SURFACE_TYPE_MAP: dict[str, int] = {
    "basic": int(SurfaceTextureTypeEnum.kBasicSurfaceType),
    "material_removal_required": int(SurfaceTextureTypeEnum.kMaterialRemovalRequiredSurfaceType),
    "material_removal_prohibited": int(SurfaceTextureTypeEnum.kMaterialRemovalProhibitedSurfaceType),
}

_GDT_SYMBOL_MAP: dict[str, int] = {
    "flatness": int(GeometricCharacteristicEnum.kFlatness),
    "straightness": int(GeometricCharacteristicEnum.kStraightness),
    "circularity": int(GeometricCharacteristicEnum.kCircularity),
    "cylindricity": int(GeometricCharacteristicEnum.kCylindricity),
    "perpendicularity": int(GeometricCharacteristicEnum.kPerpendicularity),
    "parallelism": int(GeometricCharacteristicEnum.kParallelism),
    "angularity": int(GeometricCharacteristicEnum.kAngularity),
    "position": int(GeometricCharacteristicEnum.kPosition),
    "concentricity": int(GeometricCharacteristicEnum.kConcentricityAndCoaxiality),
    "symmetry": int(GeometricCharacteristicEnum.kSymmetry),
    "circular_runout": int(GeometricCharacteristicEnum.kCircularRunout),
    "total_runout": int(GeometricCharacteristicEnum.kTotalRunout),
    "profile_surface": int(GeometricCharacteristicEnum.kProfileOfAnySurface),
    "profile_line": int(GeometricCharacteristicEnum.kProfileOfAnyLine),
}


def _resolve_sheet(
    doc: Any,
    sheet_name: str | None = None,
    sheet_index: int | None = None,
) -> Any:
    if sheet_name is not None and sheet_name.strip():
        target = sheet_name.strip()
        lower = target.lower()
        for sh in iter_com_collection(doc.Sheets):
            if str(sh.Name) == target:
                return sh
        for sh in iter_com_collection(doc.Sheets):
            if str(sh.Name).lower() == lower:
                return sh
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Drawing sheet '{sheet_name}' was not found.",
            details={"sheet_name": sheet_name},
        )
    if sheet_index is not None:
        idx = int(sheet_index)
        count = int(doc.Sheets.Count)
        if idx < 1 or idx > count:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"sheet_index {idx} out of range (1..{count}).",
                details={"sheet_index": idx, "sheet_count": count},
            )
        return doc.Sheets.Item(idx)
    return doc.ActiveSheet


def _resolve_view(sheet: Any, view_name: str | None = None) -> Any:
    views = sheet.DrawingViews
    count = int(views.Count)
    if view_name is not None and view_name.strip():
        target = view_name.strip().lower()
        for v in iter_com_collection(views):
            if str(v.Name).lower() == target:
                return v
        available = [str(v.Name) for v in iter_com_collection(views)]
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"DrawingView '{view_name}' not found on sheet '{sheet.Name}'. Available: {available}.",
            details={"view_name": view_name, "sheet_name": str(sheet.Name)},
        )
    if count == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Sheet '{sheet.Name}' has no DrawingViews.",
            details={"sheet_name": str(sheet.Name)},
        )
    return views.Item(1)


def _collect_sheets_info(doc: Any) -> list[dict[str, Any]]:
    sheets_out: list[dict[str, Any]] = []
    for sheet in iter_com_collection(doc.Sheets):
        views_out: list[dict[str, Any]] = []
        for view in iter_com_collection(sheet.DrawingViews):
            ref_file = ""
            with contextlib.suppress(Exception):
                rdd = getattr(view, "ReferencedDocumentDescriptor", None)
                if rdd is not None:
                    ref_file = str(getattr(rdd, "FullDocumentName", "") or "")
            if not ref_file:
                with contextlib.suppress(Exception):
                    rf = getattr(view, "ReferencedFile", None)
                    if rf is not None:
                        ref_file = str(getattr(rf, "FullFileName", "") or "")
            try:
                vtype = _DRAWING_VIEW_TYPE_NAMES.get(int(view.ViewType), "custom")
            except Exception:
                vtype = "custom"
            try:
                scale = float(view.Scale)
            except Exception:
                scale = None
            views_out.append(
                {
                    "name": str(view.Name),
                    "view_type": vtype,
                    "scale": scale,
                    "referenced_file": ref_file,
                }
            )
        try:
            size_name = _SHEET_SIZE_NAMES.get(int(sheet.Size), str(sheet.Size))
        except Exception:
            size_name = "Custom"
        pl_count = 0
        bl_count = 0
        dim_count = 0
        with contextlib.suppress(Exception):
            pl_count = int(sheet.PartsLists.Count)
        with contextlib.suppress(Exception):
            bl_count = int(sheet.Balloons.Count)
        with contextlib.suppress(Exception):
            dim_count = int(sheet.DrawingDimensions.Count)
        sheets_out.append(
            {
                "name": str(sheet.Name),
                "size": size_name,
                "width_mm": round(float(sheet.Width) * 10.0, 3),
                "height_mm": round(float(sheet.Height) * 10.0, 3),
                "views": views_out,
                "parts_lists_count": pl_count,
                "balloons_count": bl_count,
                "dimensions_count": dim_count,
            }
        )
    return sheets_out


def _read_title_block_texts(sheet: Any) -> list[str]:
    texts: list[str] = []
    tb = getattr(sheet, "TitleBlock", None)
    if tb is None:
        return texts
    try:
        tb_def = tb.Definition
        sketch = tb_def.Sketch
        for tbox in iter_com_collection(sketch.TextBoxes):
            val = ""
            try:
                val = str(tb.GetResultText(tbox) or "").strip()
            except Exception:
                with contextlib.suppress(Exception):
                    val = str(tbox.Text or "").strip()
            if val:
                texts.append(val)
    except Exception:
        pass
    return texts


def _extract_prompt_tag(tbox: Any) -> str | None:
    fmt = ""
    with contextlib.suppress(Exception):
        fmt = str(getattr(tbox, "FormattedText", "") or "")
    m = re.search(r"<Prompt[^>]*>(.*?)</Prompt>", fmt, flags=re.IGNORECASE | re.DOTALL)
    if m:
        return re.sub(r"<[^>]+>", "", m.group(1)).strip()
    return None


def _normalize_prompt_key(raw: str) -> str:
    return re.sub(r"[\s:：<>\[\]]+", "", raw).lower()


def _apply_drawing_iproperties(doc: Any, iprops: dict[str, Any]) -> None:
    for raw_k, val in iprops.items():
        k = str(raw_k).strip().lower()
        if k in STANDARD_IPROPERTY_MAP:
            guid, prop_id = STANDARD_IPROPERTY_MAP[k]
            ps = _find_property_set(doc, guid)
            if ps is not None:
                ps.ItemByPropId(prop_id).Value = val
                continue
        user_ps = _find_property_set(doc, PROPSET_USER_DEFINED)
        if user_ps is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"PropertySet for '{raw_k}' not found on '{doc.DisplayName}'.",
            )
        key_str = str(raw_k).strip()
        existing = None
        for p in iter_com_collection(user_ps):
            if str(p.Name).lower() == key_str.lower():
                existing = p
                break
        if existing is not None:
            existing.Value = val
        else:
            user_ps.Add(val, key_str)


def _attach_border(doc: Any, sheet: Any, border_name: str | None) -> None:
    if getattr(sheet, "Border", None) is not None:
        sheet.Border.Delete()
    if border_name and border_name.strip():
        target = border_name.strip().lower()
        matched = None
        for bd in iter_com_collection(doc.BorderDefinitions):
            if str(bd.Name).lower() == target:
                matched = bd
                break
        if matched is None:
            avail = [str(bd.Name) for bd in iter_com_collection(doc.BorderDefinitions)]
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"BorderDefinition '{border_name}' not found. Available: {avail}.",
                details={"border_name": border_name, "available": avail},
            )
        sheet.AddBorder(matched)
    else:
        sheet.AddDefaultBorder()


def _attach_title_block(doc: Any, sheet: Any, title_block_name: str) -> None:
    target = title_block_name.strip().lower()
    matched = None
    for tbd in iter_com_collection(doc.TitleBlockDefinitions):
        if str(tbd.Name).lower() == target:
            matched = tbd
            break
    if matched is None:
        avail = [str(tbd.Name) for tbd in iter_com_collection(doc.TitleBlockDefinitions)]
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"TitleBlockDefinition '{title_block_name}' not found. Available: {avail}.",
            details={"title_block_name": title_block_name, "available": avail},
        )
    if getattr(sheet, "TitleBlock", None) is not None:
        sheet.TitleBlock.Delete()
    sheet.AddTitleBlock(matched)


# ---------------------------------------------------------------------------
# Tool 28: BridgeAction.MANAGE_DRAWING_SHEETS
# ---------------------------------------------------------------------------

def handle_manage_drawing_sheets(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_DRAWING_SHEETS``."""
    action = str(params["action"])
    sheet_name = params.get("sheet_name")
    sheet_index = params.get("sheet_index")
    size_key = str(params.get("size", "A3")).strip().upper()
    orientation_key = str(params.get("orientation", "landscape")).strip().lower()
    width_mm = params.get("width_mm")
    height_mm = params.get("height_mm")
    border_name = params.get("border_name")
    title_block_name = params.get("title_block_name")
    prompt_texts = params.get("prompt_texts")
    iproperties = params.get("iproperties")

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action == "list":
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(doc, (int(DocumentTypeEnum.kDrawingDocumentObject),), "drawing")
            active_sh = doc.ActiveSheet
            return {
                "action": "list",
                "active_sheet_name": str(active_sh.Name),
                "sheet_count": int(doc.Sheets.Count),
                "sheets": _collect_sheets_info(doc),
                "updated_prompt_fields": [],
                "title_block_texts": _read_title_block_texts(active_sh),
                "display_name": str(doc.DisplayName),
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        del app
        require_doc_type(doc, (int(DocumentTypeEnum.kDrawingDocumentObject),), "drawing")
        updated_prompt_fields: list[str] = []

        if action == "add":
            if size_key not in _SHEET_SIZE_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported sheet size '{size_key}'.",
                )
            if orientation_key not in _PAGE_ORIENTATION_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported sheet orientation '{orientation_key}'.",
                )
            size_enum = _SHEET_SIZE_MAP[size_key]
            orient_enum = _PAGE_ORIENTATION_MAP[orientation_key]
            if size_key == "CUSTOM":
                if width_mm is None or height_mm is None or float(width_mm) <= 0 or float(height_mm) <= 0:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "Custom sheet size requires positive width_mm and height_mm.",
                    )
                new_sheet = doc.Sheets.Add(
                    size_enum,
                    orient_enum,
                    str(sheet_name) if sheet_name else "",
                    float(width_mm) * 0.1,
                    float(height_mm) * 0.1,
                )
            elif sheet_name:
                new_sheet = doc.Sheets.Add(size_enum, orient_enum, str(sheet_name))
            else:
                new_sheet = doc.Sheets.Add(size_enum, orient_enum)

            new_sheet.Activate()
            if border_name:
                _attach_border(doc, new_sheet, border_name)
            elif int(doc.BorderDefinitions.Count) > 0:
                with contextlib.suppress(Exception):
                    new_sheet.AddDefaultBorder()

            if title_block_name:
                _attach_title_block(doc, new_sheet, title_block_name)
            elif int(doc.TitleBlockDefinitions.Count) > 0:
                with contextlib.suppress(Exception):
                    first_tb = doc.Sheets.Item(1).TitleBlock
                    if first_tb is not None:
                        new_sheet.AddTitleBlock(first_tb.Definition)

        elif action == "activate":
            target_sh = _resolve_sheet(doc, sheet_name=sheet_name, sheet_index=sheet_index)
            target_sh.Activate()

        elif action == "delete":
            if int(doc.Sheets.Count) <= 1:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Cannot delete the only remaining sheet in a drawing document.",
                )
            target_sh = _resolve_sheet(doc, sheet_name=sheet_name, sheet_index=sheet_index)
            target_sh.Delete()

        elif action == "configure_border":
            target_sh = _resolve_sheet(doc, sheet_name=sheet_name, sheet_index=sheet_index)
            target_sh.Activate()
            _attach_border(doc, target_sh, border_name)

        elif action == "populate_title_block":
            target_sh = _resolve_sheet(doc, sheet_name=sheet_name, sheet_index=sheet_index)
            target_sh.Activate()
            if title_block_name:
                _attach_title_block(doc, target_sh, title_block_name)
            if iproperties:
                _apply_drawing_iproperties(doc, dict(iproperties))

            tb = getattr(target_sh, "TitleBlock", None)
            if tb is not None and prompt_texts:
                norm_prompts = {_normalize_prompt_key(str(k)): (str(k), str(v)) for k, v in prompt_texts.items()}
                tb_def = tb.Definition
                sketch = tb_def.Sketch
                for tbox in iter_com_collection(sketch.TextBoxes):
                    prompt_tag = _extract_prompt_tag(tbox)
                    if prompt_tag is None:
                        continue
                    box_text = ""
                    with contextlib.suppress(Exception):
                        box_text = str(tbox.Text or "")
                    matched_entry = None
                    for cand in (prompt_tag, box_text):
                        nkey = _normalize_prompt_key(cand)
                        if nkey and nkey in norm_prompts:
                            matched_entry = norm_prompts[nkey]
                            break
                    if matched_entry is not None:
                        orig_k, new_val = matched_entry
                        try:
                            tb.SetPromptResultText(tbox, new_val)
                            updated_prompt_fields.append(orig_k)
                        except Exception:
                            pass

            with contextlib.suppress(Exception):
                target_sh.Update()

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported manage_drawing_sheets action '{action}'.",
            )

        with contextlib.suppress(Exception):
            doc.Update2(True)

        active_sh = doc.ActiveSheet
        return {
            "action": action,
            "active_sheet_name": str(active_sh.Name),
            "sheet_count": int(doc.Sheets.Count),
            "sheets": _collect_sheets_info(doc),
            "updated_prompt_fields": updated_prompt_fields,
            "title_block_texts": _read_title_block_texts(active_sh),
        }

    result, cow_meta = execute_cow_mutation(
        ctx,
        file_path=file_path,
        doc_name=doc_name,
        output_path=output_path,
        in_place=in_place,
        mutator=_mutator,
    )
    return {
        **cow_meta,
        **result,
        "worker_status": ctx.worker_status_dict(),
    }


# ---------------------------------------------------------------------------
# Tool 29: BridgeAction.CREATE_DRAWING_VIEWS
# ---------------------------------------------------------------------------

def _view_summary(action: str, sheet: Any, view: Any) -> dict[str, Any]:
    try:
        vtype = _DRAWING_VIEW_TYPE_NAMES.get(int(view.ViewType), "custom")
    except Exception:
        vtype = "custom"
    center_mm = [0.0, 0.0]
    with contextlib.suppress(Exception):
        c = view.Center
        center_mm = [round(float(c.X) * 10.0, 3), round(float(c.Y) * 10.0, 3)]
    width_mm = 0.0
    height_mm = 0.0
    with contextlib.suppress(Exception):
        width_mm = round(float(view.Width) * 10.0, 3)
        height_mm = round(float(view.Height) * 10.0, 3)
    curve_count = 0
    with contextlib.suppress(Exception):
        curve_count = int(view.DrawingCurves.Count)
    return {
        "action": action,
        "sheet_name": str(sheet.Name),
        "view_name": str(view.Name),
        "view_type": vtype,
        "scale": round(float(view.Scale), 6),
        "center_mm": center_mm,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "curve_count": curve_count,
    }


def _auto_projected_position_cm(parent_view: Any, direction: str) -> tuple[float, float]:
    c = parent_view.Center
    cx, cy = float(c.X), float(c.Y)
    pw = max(float(getattr(parent_view, "Width", 4.0) or 4.0), 2.0)
    ph = max(float(getattr(parent_view, "Height", 4.0) or 4.0), 2.0)
    gap = 3.0  # 30 mm spacing
    dx = pw + gap
    dy = ph + gap
    offsets: dict[str, tuple[float, float]] = {
        "right": (dx, 0.0),
        "left": (-dx, 0.0),
        "top": (0.0, dy),
        "bottom": (0.0, -dy),
        "iso_top_right": (dx, dy),
        "iso_top_left": (-dx, dy),
    }
    ox, oy = offsets.get(direction, (dx, 0.0))
    return cx + ox, cy + oy


def handle_create_drawing_views(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.CREATE_DRAWING_VIEWS`` (CoW-protected)."""
    action = str(params["action"])
    sheet_name = params.get("sheet_name")
    model_file_path = params.get("model_file_path")
    parent_view_name = params.get("parent_view_name")
    position_mm = params.get("position_mm")
    direction = str(params.get("direction") or "right").strip().lower()
    scale = params.get("scale")
    orientation = str(params.get("orientation", "front")).strip().lower()
    view_style = str(params.get("view_style", "hidden_line")).strip().lower()
    model_state = params.get("model_state")
    design_view = params.get("design_view")
    section_line_points_mm = params.get("section_line_points_mm")
    section_full_depth = bool(params.get("section_full_depth", True))
    section_depth_mm = params.get("section_depth_mm")
    detail_circular = bool(params.get("detail_circular", True))
    detail_center_mm = params.get("detail_center_mm")
    detail_radius_mm = float(params.get("detail_radius_mm", 15.0))
    detail_corner2_mm = params.get("detail_corner2_mm")
    break_orientation = str(params.get("break_orientation", "horizontal")).strip().lower()
    break_start_mm = params.get("break_start_mm")
    break_end_mm = params.get("break_end_mm")
    break_gap_mm = float(params.get("break_gap_mm", 6.0))
    view_label = params.get("view_label")
    show_label = bool(params.get("show_label", True))

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if view_style not in _VIEW_STYLE_MAP:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported view_style '{view_style}'.",
        )
    style_enum = _VIEW_STYLE_MAP[view_style]

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kDrawingDocumentObject),), "drawing")
        tg = app.TransientGeometry
        sheet = _resolve_sheet(doc, sheet_name=sheet_name)
        sheet.Activate()

        opened_model_doc: Any = None
        opened_model_temp = False
        created_view: Any = None

        try:
            if action == "base":
                if not model_file_path:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "model_file_path is required when action='base'.",
                    )
                if orientation not in _BASE_ORIENTATION_MAP:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Unsupported base view orientation '{orientation}'.",
                    )
                resolved_model = validate_user_path(str(model_file_path), ctx)
                if not resolved_model.is_file():
                    raise InventorHandlerError(
                        ErrorCode.MODEL_NOT_FOUND,
                        f"Model file does not exist: '{resolved_model}'.",
                        details={"model_file_path": str(resolved_model)},
                    )
                existing_model = find_open_document(app, file_path=resolved_model)
                if existing_model is not None:
                    opened_model_doc = existing_model
                else:
                    opened_model_doc = open_document_with_options(
                        app,
                        resolved_model,
                        visible=False,
                        skip_unresolved=True,
                    )
                    opened_model_temp = True

                pos_x_cm = (
                    float(position_mm[0]) * 0.1
                    if position_mm is not None
                    else float(sheet.Width) * 0.35
                )
                pos_y_cm = (
                    float(position_mm[1]) * 0.1
                    if position_mm is not None
                    else float(sheet.Height) * 0.55
                )
                pos_pt = tg.CreatePoint2d(pos_x_cm, pos_y_cm)
                view_scale = float(scale) if scale is not None else 1.0
                orient_enum = _BASE_ORIENTATION_MAP[orientation]

                add_opts = None
                if model_state or design_view:
                    add_opts = app.TransientObjects.CreateNameValueMap()
                    if model_state:
                        add_opts.Add("ModelState", str(model_state))
                    if design_view:
                        add_opts.Add("DesignViewRepresentation", str(design_view))

                if add_opts is not None:
                    created_view = sheet.DrawingViews.AddBaseView(
                        opened_model_doc,
                        pos_pt,
                        view_scale,
                        orient_enum,
                        style_enum,
                        "",
                        None,
                        add_opts,
                    )
                else:
                    created_view = sheet.DrawingViews.AddBaseView(
                        opened_model_doc,
                        pos_pt,
                        view_scale,
                        orient_enum,
                        style_enum,
                    )

            elif action == "projected":
                parent_view = _resolve_view(sheet, parent_view_name)
                if position_mm is not None:
                    pos_x_cm, pos_y_cm = float(position_mm[0]) * 0.1, float(position_mm[1]) * 0.1
                else:
                    pos_x_cm, pos_y_cm = _auto_projected_position_cm(parent_view, direction)
                pos_pt = tg.CreatePoint2d(pos_x_cm, pos_y_cm)
                if scale is not None:
                    created_view = sheet.DrawingViews.AddProjectedView(
                        parent_view, pos_pt, style_enum, float(scale)
                    )
                else:
                    created_view = sheet.DrawingViews.AddProjectedView(
                        parent_view, pos_pt, style_enum
                    )

            elif action == "section":
                parent_view = _resolve_view(sheet, parent_view_name)
                if not section_line_points_mm or len(section_line_points_mm) < 2:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "section_line_points_mm must contain at least 2 [x_mm, y_mm] points.",
                    )
                for pt in section_line_points_mm:
                    if len(pt) != 2:
                        raise InventorHandlerError(
                            ErrorCode.INVALID_PARAMETER,
                            f"Each section line point must be [x_mm, y_mm], got {pt!r}.",
                        )

                sec_sketch = parent_view.Sketches.Add()
                sec_sketch.Edit()
                try:
                    view_pts = []
                    for pt in section_line_points_mm:
                        sheet_pt = tg.CreatePoint2d(float(pt[0]) * 0.1, float(pt[1]) * 0.1)
                        try:
                            view_pts.append(sec_sketch.SheetToSketchSpace(sheet_pt))
                        except Exception:
                            view_pts.append(parent_view.SheetToDrawingViewSpace(sheet_pt))

                    prev_line = None
                    for idx in range(len(view_pts) - 1):
                        p1 = prev_line.EndSketchPoint if prev_line is not None else view_pts[idx]
                        p2 = view_pts[idx + 1]
                        prev_line = sec_sketch.SketchLines.AddByTwoPoints(p1, p2)
                finally:
                    with contextlib.suppress(Exception):
                        sec_sketch.ExitEdit()

                if position_mm is not None:
                    pos_pt = tg.CreatePoint2d(float(position_mm[0]) * 0.1, float(position_mm[1]) * 0.1)
                else:
                    px, py = _auto_projected_position_cm(parent_view, "right")
                    pos_pt = tg.CreatePoint2d(px, py)

                sec_scale = float(scale) if scale is not None else float(parent_view.Scale)
                lbl = str(view_label) if view_label else ""
                if not section_full_depth and section_depth_mm is not None:
                    created_view = sheet.DrawingViews.AddSectionView(
                        parent_view,
                        sec_sketch,
                        pos_pt,
                        style_enum,
                        sec_scale,
                        show_label,
                        lbl,
                        False,
                        False,
                        float(section_depth_mm) * 0.1,
                    )
                else:
                    created_view = sheet.DrawingViews.AddSectionView(
                        parent_view,
                        sec_sketch,
                        pos_pt,
                        style_enum,
                        sec_scale,
                        show_label,
                        lbl,
                    )

            elif action == "detail":
                parent_view = _resolve_view(sheet, parent_view_name)
                if detail_center_mm is not None:
                    fc_x_cm, fc_y_cm = float(detail_center_mm[0]) * 0.1, float(detail_center_mm[1]) * 0.1
                else:
                    pc = parent_view.Center
                    fc_x_cm, fc_y_cm = float(pc.X), float(pc.Y)
                fence_pt1 = tg.CreatePoint2d(fc_x_cm, fc_y_cm)

                if detail_circular:
                    fence_arg2: Any = tg.CreatePoint2d(fc_x_cm + detail_radius_mm * 0.1, fc_y_cm)
                else:
                    if detail_corner2_mm is None:
                        fence_arg2 = tg.CreatePoint2d(
                            fc_x_cm + detail_radius_mm * 0.1,
                            fc_y_cm + detail_radius_mm * 0.1,
                        )
                    else:
                        fence_arg2 = tg.CreatePoint2d(
                            float(detail_corner2_mm[0]) * 0.1,
                            float(detail_corner2_mm[1]) * 0.1,
                        )

                if position_mm is not None:
                    pos_pt = tg.CreatePoint2d(float(position_mm[0]) * 0.1, float(position_mm[1]) * 0.1)
                else:
                    px, py = _auto_projected_position_cm(parent_view, "iso_top_right")
                    pos_pt = tg.CreatePoint2d(px, py)

                det_scale = float(scale) if scale is not None else max(float(parent_view.Scale) * 2.0, 2.0)
                lbl = str(view_label) if view_label else ""
                try:
                    created_view = sheet.DrawingViews.AddDetailView(
                        parent_view,
                        pos_pt,
                        style_enum,
                        detail_circular,
                        fence_pt1,
                        fence_arg2,
                        None,
                        det_scale,
                        show_label,
                        lbl,
                    )
                except Exception:
                    if detail_circular:
                        created_view = sheet.DrawingViews.AddDetailView(
                            parent_view,
                            pos_pt,
                            style_enum,
                            True,
                            fence_pt1,
                            detail_radius_mm * 0.1,
                            None,
                            det_scale,
                            show_label,
                            lbl,
                        )
                    else:
                        raise

            elif action == "break":
                parent_view = _resolve_view(sheet, parent_view_name)
                if break_orientation not in _BREAK_ORIENTATION_MAP:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Unsupported break_orientation '{break_orientation}'.",
                    )
                b_orient = _BREAK_ORIENTATION_MAP[break_orientation]
                vc = parent_view.Center
                cx_cm, cy_cm = float(vc.X), float(vc.Y)
                pw_cm = max(float(getattr(parent_view, "Width", 4.0) or 4.0), 1.0)
                ph_cm = max(float(getattr(parent_view, "Height", 4.0) or 4.0), 1.0)

                if break_orientation == "horizontal":
                    s_x = float(break_start_mm) * 0.1 if break_start_mm is not None else (cx_cm - pw_cm * 0.15)
                    e_x = float(break_end_mm) * 0.1 if break_end_mm is not None else (cx_cm + pw_cm * 0.15)
                    pt1 = tg.CreatePoint2d(s_x, cy_cm)
                    pt2 = tg.CreatePoint2d(e_x, cy_cm)
                else:
                    s_y = float(break_start_mm) * 0.1 if break_start_mm is not None else (cy_cm - ph_cm * 0.15)
                    e_y = float(break_end_mm) * 0.1 if break_end_mm is not None else (cy_cm + ph_cm * 0.15)
                    pt1 = tg.CreatePoint2d(cx_cm, s_y)
                    pt2 = tg.CreatePoint2d(cx_cm, e_y)

                parent_view.BreakOperations.Add(
                    b_orient,
                    pt1,
                    pt2,
                    _BREAK_STYLE_RECTANGULAR,
                    1,
                    break_gap_mm * 0.1,
                )
                created_view = parent_view

            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported create_drawing_views action '{action}'.",
                )

            if created_view is not None and view_label and action in ("base", "projected"):
                with contextlib.suppress(Exception):
                    created_view.Name = str(view_label)
            if created_view is not None and action != "break":
                with contextlib.suppress(Exception):
                    created_view.ShowLabel = show_label

            with contextlib.suppress(Exception):
                sheet.Update()
            doc.Update2(True)

            return _view_summary(action, sheet, created_view)
        finally:
            if opened_model_temp and opened_model_doc is not None:
                with contextlib.suppress(Exception):
                    opened_model_doc.Close(True)

    result, cow_meta = execute_cow_mutation(
        ctx,
        file_path=file_path,
        doc_name=doc_name,
        output_path=output_path,
        in_place=in_place,
        mutator=_mutator,
    )
    return {
        **cow_meta,
        **result,
        "worker_status": ctx.worker_status_dict(),
    }


# ---------------------------------------------------------------------------
# Tool 30: BridgeAction.ANNOTATE_DRAWING
# ---------------------------------------------------------------------------

def _resolve_curves_for_annotation(
    doc: Any,
    sheet: Any,
    view: Any,
    curve_indices: list[int] | None,
    curve_query: dict[str, Any] | None,
) -> list[Any]:
    curves_coll = view.DrawingCurves
    total = int(curves_coll.Count)
    if curve_indices:
        out: list[Any] = []
        for idx in curve_indices:
            i = int(idx)
            if i < 1 or i > total:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"DrawingCurve index {i} out of range (1..{total}) in view '{view.Name}'.",
                )
            out.append(curves_coll.Item(i))
        return out

    if curve_query:
        sel = EntitySelector(
            kind="drawing_curve",
            view_name=str(view.Name),
            geometry_type=curve_query.get("curve_type") or curve_query.get("geometry_type"),
            near_point_mm=curve_query.get("near_point_mm"),
            max_distance_mm=float(curve_query.get("max_distance_mm", 50.0)),
        )
        _, curve = resolve_drawing_curve(doc, sel)
        return [curve]

    return []


def _valid_drawing_curves(view: Any) -> list[tuple[int, Any]]:
    valid: list[tuple[int, Any]] = []
    for idx, c in enumerate(iter_com_collection(view.DrawingCurves), start=1):
        try:
            if int(c.Segments.Count) > 0:
                valid.append((idx, c))
        except Exception:
            continue
    return valid


def _curve_sheet_point_cm(curve: Any, fallback_view: Any) -> tuple[float, float]:
    for attr in ("MidPoint", "StartPoint", "CenterPoint"):
        with contextlib.suppress(Exception):
            pt = getattr(curve, attr, None)
            if pt is not None:
                return float(pt.X), float(pt.Y)
    vc = fallback_view.Center
    return float(vc.X), float(vc.Y)


def _get_curve_referenced_key(curve: Any) -> str:
    """Derive a deduplication key for a curve's originating component/file in auto_balloon."""
    with contextlib.suppress(Exception):
        mg = curve.ModelGeometry
        if mg is not None:
            with contextlib.suppress(Exception):
                occ = mg.ContainingOccurrence
                if occ is not None:
                    with contextlib.suppress(Exception):
                        return f"occ_doc:{occ.Definition.Document.FullFileName}"
                    return f"occ:{occ.Name}"
            with contextlib.suppress(Exception):
                parent = mg.Parent
                if parent is not None:
                    with contextlib.suppress(Exception):
                        return f"doc:{parent.Document.FullFileName}"
    return "default_model"


def handle_annotate_drawing(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.ANNOTATE_DRAWING`` (CoW-protected)."""
    action = str(params["action"])
    sheet_name = params.get("sheet_name")
    view_name = params.get("view_name")
    dimension_type = str(params.get("dimension_type", "linear")).strip().lower()
    curve_indices = params.get("curve_indices")
    curve_query = params.get("curve_query")
    text_origin_mm = params.get("text_origin_mm")
    centerline_mode = str(params.get("centerline_mode", "automated")).strip().lower()
    roughness_ra = str(params.get("roughness_ra", "1.6"))
    surface_type = str(params.get("surface_type", "material_removal_required")).strip().lower()
    point_mm = params.get("point_mm")
    gdt_symbol = str(params.get("gdt_symbol", "perpendicularity")).strip().lower()
    gdt_tolerance = str(params.get("gdt_tolerance", "0.05"))
    gdt_diameter_zone = bool(params.get("gdt_diameter_zone", False))
    datum_a = params.get("datum_a")
    datum_b = params.get("datum_b")
    datum_c = params.get("datum_c")
    leader_points_mm = params.get("leader_points_mm")
    parts_list_level = str(params.get("parts_list_level", "structured")).strip().lower()
    position_mm = params.get("position_mm")
    balloon_curve_indices = params.get("balloon_curve_indices")
    balloon_offset_mm = float(params.get("balloon_offset_mm", 15.0))

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kDrawingDocumentObject),), "drawing")
        tg = app.TransientGeometry
        sheet = _resolve_sheet(doc, sheet_name=sheet_name)
        sheet.Activate()
        view = _resolve_view(sheet, view_name=view_name)

        created_count = 0
        parts_list_rows_count = 0
        details: dict[str, Any] = {"view_name": str(view.Name)}

        if action == "retrieve_dimensions":
            before_dims = int(sheet.DrawingDimensions.Count)
            gen_dims = sheet.DrawingDimensions.GeneralDimensions
            retrieved = gen_dims.Retrieve(view)
            after_dims = int(sheet.DrawingDimensions.Count)
            ret_count = 0
            with contextlib.suppress(Exception):
                ret_count = int(retrieved.Count)
            created_count = max(after_dims - before_dims, ret_count)
            details["retrieved_count"] = created_count

        elif action == "add_dimension":
            gen_dims = sheet.DrawingDimensions.GeneralDimensions
            curves = _resolve_curves_for_annotation(doc, sheet, view, curve_indices, curve_query)
            valid_curves = _valid_drawing_curves(view)

            if not curves:
                if dimension_type in ("diameter", "radius"):
                    target_types = (
                        int(CurveTypeEnum.kCircleCurve),
                        int(CurveTypeEnum.kCircularArcCurve),
                    )
                    curves = [c for _, c in valid_curves if int(getattr(c, "CurveType", 0)) in target_types][:1]
                elif dimension_type == "angular":
                    line_types = (int(CurveTypeEnum.kLineCurve), int(CurveTypeEnum.kLineSegmentCurve))
                    curves = [c for _, c in valid_curves if int(getattr(c, "CurveType", 0)) in line_types][:2]
                else:
                    line_types = (int(CurveTypeEnum.kLineCurve), int(CurveTypeEnum.kLineSegmentCurve))
                    curves = [c for _, c in valid_curves if int(getattr(c, "CurveType", 0)) in line_types][:1]

            if not curves:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"No suitable DrawingCurves found in view '{view.Name}' for '{dimension_type}' dimension.",
                )

            if text_origin_mm is not None:
                tx_cm, ty_cm = float(text_origin_mm[0]) * 0.1, float(text_origin_mm[1]) * 0.1
            else:
                cx_cm, cy_cm = _curve_sheet_point_cm(curves[0], view)
                tx_cm, ty_cm = cx_cm + 1.2, cy_cm + 1.2
            text_pt = tg.CreatePoint2d(tx_cm, ty_cm)

            if dimension_type == "linear":
                intent1 = sheet.CreateGeometryIntent(curves[0])
                if len(curves) >= 2:
                    intent2 = sheet.CreateGeometryIntent(curves[1])
                    gen_dims.AddLinear(
                        text_pt, intent1, intent2, int(DimensionTypeEnum.kAlignedDimensionType)
                    )
                else:
                    gen_dims.AddLinear(
                        text_pt, intent1, None, int(DimensionTypeEnum.kAlignedDimensionType)
                    )
                created_count = 1

            elif dimension_type == "diameter":
                intent1 = sheet.CreateGeometryIntent(curves[0])
                gen_dims.AddDiameter(text_pt, intent1)
                created_count = 1

            elif dimension_type == "radius":
                intent1 = sheet.CreateGeometryIntent(curves[0])
                gen_dims.AddRadius(text_pt, intent1)
                created_count = 1

            elif dimension_type == "angular":
                if len(curves) < 2:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "Angular dimension requires 2 curves.",
                    )
                intent1 = sheet.CreateGeometryIntent(curves[0])
                intent2 = sheet.CreateGeometryIntent(curves[1])
                gen_dims.AddAngular(text_pt, intent1, intent2)
                created_count = 1
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported dimension_type '{dimension_type}'.",
                )
            details["dimension_type"] = dimension_type

        elif action == "add_centerlines":
            before_total = int(sheet.Centerlines.Count) + int(sheet.Centermarks.Count)
            if centerline_mode == "automated":
                acs = None
                try:
                    acs = view.GetAutomatedCenterlineSettings()
                except Exception:
                    out_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)
                    view.GetAutomatedCenterlineSettings(out_var)
                    acs = out_var.value
                if acs is not None:
                    for prop in (
                        "ApplyToHoles",
                        "ApplyToCylinders",
                        "ApplyToRevolutions",
                        "ApplyToCircularPatterns",
                        "ApplyToBends",
                        "ApplyToFillets",
                        "ApplyToPunches",
                        "ApplyToRectangularPatterns",
                        "ProjectionNormalAxis",
                        "ProjectionParallelAxis",
                    ):
                        with contextlib.suppress(Exception):
                            setattr(acs, prop, True)
                    res_coll = view.SetAutomatedCenterlineSettings(acs)
                else:
                    res_coll = view.SetAutomatedCenterlineSettings()
                after_total = int(sheet.Centerlines.Count) + int(sheet.Centermarks.Count)
                res_count = 0
                with contextlib.suppress(Exception):
                    if res_coll is not None:
                        res_count = int(res_coll.Count)
                created_count = max(after_total - before_total, res_count)

            elif centerline_mode == "centermark_circles":
                curves = _resolve_curves_for_annotation(doc, sheet, view, curve_indices, curve_query)
                if not curves:
                    target_types = (
                        int(CurveTypeEnum.kCircleCurve),
                        int(CurveTypeEnum.kCircularArcCurve),
                    )
                    curves = [
                        c
                        for _, c in _valid_drawing_curves(view)
                        if int(getattr(c, "CurveType", 0)) in target_types
                    ]
                for c in curves:
                    with contextlib.suppress(Exception):
                        intent = sheet.CreateGeometryIntent(c)
                        sheet.Centermarks.Add(intent)
                        created_count += 1

            elif centerline_mode == "bisector":
                curves = _resolve_curves_for_annotation(doc, sheet, view, curve_indices, curve_query)
                if len(curves) < 2:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "bisector centerline mode requires at least 2 curve_indices.",
                    )
                intent1 = sheet.CreateGeometryIntent(curves[0])
                intent2 = sheet.CreateGeometryIntent(curves[1])
                sheet.Centerlines.AddBisector(intent1, intent2)
                created_count = 1
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported centerline_mode '{centerline_mode}'.",
                )
            details["centerline_mode"] = centerline_mode

        elif action == "add_surface_texture":
            if surface_type not in _SURFACE_TYPE_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported surface_type '{surface_type}'.",
                )
            st_enum = _SURFACE_TYPE_MAP[surface_type]
            pts_coll = app.TransientObjects.CreateObjectCollection()

            curves = _resolve_curves_for_annotation(doc, sheet, view, curve_indices, curve_query)
            if curves:
                pts_coll.Add(sheet.CreateGeometryIntent(curves[0], int(PointIntentEnum.kMidPointIntent)))
                cx_cm, cy_cm = _curve_sheet_point_cm(curves[0], view)
                if point_mm is not None:
                    pts_coll.Add(tg.CreatePoint2d(float(point_mm[0]) * 0.1, float(point_mm[1]) * 0.1))
                else:
                    pts_coll.Add(tg.CreatePoint2d(cx_cm + 0.8, cy_cm + 0.8))
            elif leader_points_mm:
                for lp in leader_points_mm:
                    pts_coll.Add(tg.CreatePoint2d(float(lp[0]) * 0.1, float(lp[1]) * 0.1))
            elif point_mm is not None:
                pts_coll.Add(tg.CreatePoint2d(float(point_mm[0]) * 0.1, float(point_mm[1]) * 0.1))
            else:
                vc = view.Center
                pts_coll.Add(
                    tg.CreatePoint2d(
                        float(vc.X),
                        float(vc.Y) + float(getattr(view, "Height", 2.0) or 2.0) * 0.5,
                    )
                )

            try:
                sdef = sheet.SurfaceTextureSymbols.CreateDefinition()
                sdef.SurfaceTextureType = st_enum
                set_ok = False
                for prop_name in ("FirstRequirement", "MaximumRoughness"):
                    try:
                        setattr(sdef, prop_name, roughness_ra)
                        set_ok = True
                        break
                    except Exception:
                        continue
                if not set_ok:
                    with contextlib.suppress(Exception):
                        sdef.StandardReference.FirstRequirement = roughness_ra
                sheet.SurfaceTextureSymbols.AddByDefinition(pts_coll, sdef)
            except Exception:
                sheet.SurfaceTextureSymbols.Add(pts_coll, st_enum, False, False, False, roughness_ra)
            created_count = 1
            details["roughness_ra"] = roughness_ra

        elif action == "add_gdt":
            if gdt_symbol not in _GDT_SYMBOL_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported gdt_symbol '{gdt_symbol}'.",
                )
            char_enum = _GDT_SYMBOL_MAP[gdt_symbol]
            tol_str = (
                f"Ø{gdt_tolerance}"
                if gdt_diameter_zone and not gdt_tolerance.startswith(("Ø", "∅", "%%c"))
                else gdt_tolerance
            )
            fcf_coll = sheet.FeatureControlFrames
            rows = fcf_coll.CreateFeatureControlFrameRows()
            rows.Add(
                char_enum,
                tol_str,
                "",
                datum_a or "",
                datum_b or "",
                datum_c or "",
            )

            pts_coll = app.TransientObjects.CreateObjectCollection()
            curves = _resolve_curves_for_annotation(doc, sheet, view, curve_indices, curve_query)
            if curves:
                pts_coll.Add(sheet.CreateGeometryIntent(curves[0], int(PointIntentEnum.kMidPointIntent)))
            if leader_points_mm:
                for lp in leader_points_mm:
                    if len(lp) != 2:
                        raise InventorHandlerError(
                            ErrorCode.INVALID_PARAMETER,
                            f"Each leader point must be [x_mm, y_mm], got {lp!r}.",
                        )
                    pts_coll.Add(tg.CreatePoint2d(float(lp[0]) * 0.1, float(lp[1]) * 0.1))
            elif point_mm is not None:
                pts_coll.Add(tg.CreatePoint2d(float(point_mm[0]) * 0.1, float(point_mm[1]) * 0.1))
            elif int(pts_coll.Count) == 0:
                vc = view.Center
                vh = float(getattr(view, "Height", 2.0) or 2.0)
                vw = float(getattr(view, "Width", 2.0) or 2.0)
                pts_coll.Add(tg.CreatePoint2d(float(vc.X) + vw * 0.4, float(vc.Y) + vh * 0.4))
                pts_coll.Add(tg.CreatePoint2d(float(vc.X) + vw * 0.6 + 1.5, float(vc.Y) + vh * 0.6 + 1.0))
            elif int(pts_coll.Count) == 1:
                cx_cm, cy_cm = _curve_sheet_point_cm(curves[0], view)
                pts_coll.Add(tg.CreatePoint2d(cx_cm + 1.5, cy_cm + 1.5))

            fcf_coll.Add(pts_coll, rows)
            created_count = 1
            details["gdt_symbol"] = gdt_symbol
            details["gdt_tolerance"] = tol_str

        elif action == "insert_parts_list":
            if parts_list_level not in _PARTS_LIST_LEVEL_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported parts_list_level '{parts_list_level}'.",
                )
            level_enum = _PARTS_LIST_LEVEL_MAP[parts_list_level]
            if position_mm is not None:
                pos_pt = tg.CreatePoint2d(float(position_mm[0]) * 0.1, float(position_mm[1]) * 0.1)
            else:
                pos_pt = tg.CreatePoint2d(
                    max(float(sheet.Width) - 2.0, 2.0),
                    max(float(sheet.Height) - 2.0, 2.0),
                )
            pl = sheet.PartsLists.Add(view, pos_pt, level_enum)
            created_count = 1
            parts_list_rows_count = int(pl.PartsListRows.Count)
            details["parts_list_title"] = str(getattr(pl, "Title", "") or "")

        elif action == "auto_balloon":
            valid_curves = _valid_drawing_curves(view)
            vc = view.Center
            vcx, vcy = float(vc.X), float(vc.Y)
            offset_cm = max(abs(balloon_offset_mm) * 0.1, 0.5)

            def _build_balloon_pts(curve: Any, stagger_idx: int) -> Any:
                ax_cm, ay_cm = _curve_sheet_point_cm(curve, view)
                dx = ax_cm - vcx
                dy = ay_cm - vcy
                mag = math.hypot(dx, dy)
                if mag < 1e-4:
                    angle = (stagger_idx * 0.7) + 0.6
                    ux, uy = math.cos(angle), math.sin(angle)
                else:
                    ux, uy = dx / mag, dy / mag

                bx_cm = ax_cm + ux * offset_cm
                by_cm = ay_cm + uy * offset_cm + (stagger_idx * 0.4)

                pts_coll = app.TransientObjects.CreateObjectCollection()
                # Inventor Balloons.Add requires LeaderPoints ordered from balloon placement
                # Point2d (first) to attached GeometryIntent on DrawingCurve (last).
                pts_coll.Add(tg.CreatePoint2d(bx_cm, by_cm))
                try:
                    intent = sheet.CreateGeometryIntent(curve, int(PointIntentEnum.kMidPointIntent))
                except Exception:
                    intent = sheet.CreateGeometryIntent(curve)
                pts_coll.Add(intent)
                return pts_coll

            if balloon_curve_indices:
                by_idx = {idx: c for idx, c in valid_curves}
                selected_curves: list[Any] = []
                for req_idx in balloon_curve_indices:
                    i = int(req_idx)
                    if i not in by_idx:
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            f"DrawingCurve index {i} not found or has 0 visible segments in view '{view.Name}'.",
                        )
                    selected_curves.append(by_idx[i])

                if not selected_curves:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        f"No visible DrawingCurves with Segments > 0 found in view '{view.Name}' for auto_balloon.",
                    )

                for b_idx, curve in enumerate(selected_curves):
                    pts_coll = _build_balloon_pts(curve, b_idx)
                    sheet.Balloons.Add(pts_coll)
                    created_count += 1
            else:
                curves_by_key: dict[str, list[Any]] = {}
                for _, c in valid_curves:
                    key = _get_curve_referenced_key(c)
                    curves_by_key.setdefault(key, []).append(c)

                if not curves_by_key:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        f"No visible DrawingCurves with Segments > 0 found in view '{view.Name}' for auto_balloon.",
                    )

                if any(k.startswith("occ") for k in curves_by_key):
                    candidate_groups = [
                        curves for k, curves in curves_by_key.items() if k.startswith("occ")
                    ]
                else:
                    candidate_groups = list(curves_by_key.values())

                for b_idx, group_curves in enumerate(candidate_groups):
                    for curve in group_curves:
                        try:
                            pts_coll = _build_balloon_pts(curve, b_idx)
                            sheet.Balloons.Add(pts_coll)
                            created_count += 1
                            break
                        except Exception:
                            continue

                if created_count == 0:
                    raise InventorHandlerError(
                        ErrorCode.COM_ERROR,
                        "Failed to attach any balloons to view curves.",
                    )

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported annotate_drawing action '{action}'.",
            )

        with contextlib.suppress(Exception):
            sheet.Update()
        doc.Update2(True)

        if parts_list_rows_count == 0 and int(sheet.PartsLists.Count) > 0:
            with contextlib.suppress(Exception):
                parts_list_rows_count = int(sheet.PartsLists.Item(1).PartsListRows.Count)

        return {
            "action": action,
            "sheet_name": str(sheet.Name),
            "created_count": created_count,
            "dimension_count": int(sheet.DrawingDimensions.Count),
            "parts_list_rows_count": parts_list_rows_count,
            "balloon_count": int(sheet.Balloons.Count),
            "details": details,
        }

    result, cow_meta = execute_cow_mutation(
        ctx,
        file_path=file_path,
        doc_name=doc_name,
        output_path=output_path,
        in_place=in_place,
        mutator=_mutator,
    )
    return {
        **cow_meta,
        **result,
        "worker_status": ctx.worker_status_dict(),
    }


HANDLERS: dict[BridgeAction, HandlerFn] = {
    BridgeAction.MANAGE_DRAWING_SHEETS: handle_manage_drawing_sheets,
    BridgeAction.CREATE_DRAWING_VIEWS: handle_create_drawing_views,
    BridgeAction.ANNOTATE_DRAWING: handle_annotate_drawing,
}
