"""R4 sheet metal rules, modeling features, and flat pattern export handlers."""

from __future__ import annotations

import contextlib
import math
from pathlib import Path
from typing import Any, Callable

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    execute_cow_mutation,
    file_write_lock,
    format_com_error,
    get_doc_units_str,
    get_templates_exempt_roots,
    get_unhealthy_features,
    iter_com_collection,
    open_target_document,
    parse_angle_rad,
    parse_length_cm,
    require_doc_type,
    session_lock_if_attached,
    validate_user_path,
)
from inventor_mcp.bridge.handlers.selectors import coerce_selector, resolve_entity_selector
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    DEFAULT_TEMPLATES_ROOT,
    SHEET_METAL_RULE_ALIASES,
    SHEET_METAL_SUBTYPE_GUID,
    SHEET_METAL_UNFOLD_ALIASES,
    DocumentTypeEnum,
    PartFeatureExtentDirectionEnum,
    SurfaceTypeEnum,
)
from inventor_mcp.safety import SafetyError, compute_sha256, normalize_and_validate_path
from inventor_mcp.schemas import ErrorCode

HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

_HEIGHT_DATUM_OUTER = 75521  # HeightDatumTypeEnum.kHeightDatumOuter
_POINT_OBJ_TYPES: frozenset[int] = frozenset({83896576, 83924992})


def _merge_coincident_sketch_endpoints(
    sketch: Any, curves: list[Any], tol_cm: float = 1e-5
) -> bool:
    """Merge coincident distinct endpoints on sketch curves and re-solve the sketch."""
    endpoints: list[tuple[Any, float, float, int | None]] = []
    for curve in curves:
        for attr in ("StartSketchPoint", "EndSketchPoint"):
            pt = getattr(curve, attr, None)
            if pt is None:
                continue
            try:
                geom = pt.Geometry
                x = float(geom.X)
                y = float(geom.Y)
            except Exception:
                continue
            tkey_raw = getattr(pt, "TransientKey", None)
            tkey = int(tkey_raw) if isinstance(tkey_raw, int) and not isinstance(tkey_raw, bool) else None
            endpoints.append((pt, x, y, tkey))

    absorbed: set[int] = set()
    merged_any = False
    for i in range(len(endpoints)):
        if i in absorbed:
            continue
        pt_i, xi, yi, tk_i = endpoints[i]
        for j in range(i + 1, len(endpoints)):
            if j in absorbed:
                continue
            pt_j, xj, yj, tk_j = endpoints[j]
            if tk_i is not None and tk_j is not None and tk_i == tk_j:
                continue
            if math.hypot(xi - xj, yi - yj) <= tol_cm:
                with contextlib.suppress(Exception):
                    pt_i.Merge(pt_j)
                    absorbed.add(j)
                    merged_any = True

    if merged_any:
        with contextlib.suppress(Exception):
            sketch.Solve()
    return merged_any

_DIRECTION_MAP: dict[str, int] = {
    "positive": int(PartFeatureExtentDirectionEnum.kPositiveExtentDirection),
    "negative": int(PartFeatureExtentDirectionEnum.kNegativeExtentDirection),
}


def _is_sheet_metal(doc: Any) -> bool:
    subtype = str(getattr(doc, "SubType", "") or "").strip().upper()
    return subtype == SHEET_METAL_SUBTYPE_GUID.upper()


def _require_sheet_metal(doc: Any) -> Any:
    require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "sheet metal part")
    if not _is_sheet_metal(doc):
        raise InventorHandlerError(
            ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
            f"Part '{doc.DisplayName}' is not a Sheet Metal part (use action='convert_to_sheet_metal' first).",
            details={"subtype": str(getattr(doc, "SubType", "") or "")},
        )
    return doc.ComponentDefinition


def _build_alias_candidates(name: str, alias_map: dict[str, tuple[str, ...]]) -> set[str]:
    cleaned = name.strip()
    lower = cleaned.lower()
    cands = {lower, lower.removeprefix("1:")}
    for alias in alias_map.get(lower, ()):
        al = alias.strip().lower()
        cands.add(al)
        cands.add(al.removeprefix("1:"))
    return cands


def _find_sheet_metal_style(comp_def: Any, rule_name: str) -> Any:
    cands = _build_alias_candidates(rule_name, SHEET_METAL_RULE_ALIASES)
    avail: list[str] = []
    for st in iter_com_collection(comp_def.SheetMetalStyles):
        sname = str(getattr(st, "Name", "") or "")
        iname = str(getattr(st, "InternalName", "") or "").strip()
        avail.append(sname)
        if sname.strip().lower() in cands or iname.lower() in cands or iname.lower().removeprefix("1:") in cands:
            return st
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Sheet metal rule '{rule_name}' not found. Available rules: {avail}.",
        details={"rule_name": rule_name, "available_rules": avail},
    )


def _find_unfold_method(comp_def: Any, unfold_name: str) -> Any:
    cands = _build_alias_candidates(unfold_name, SHEET_METAL_UNFOLD_ALIASES)
    avail: list[str] = []
    for um in iter_com_collection(comp_def.UnfoldMethods):
        uname = str(getattr(um, "Name", "") or "")
        iname = str(getattr(um, "InternalName", "") or "").strip()
        avail.append(uname)
        if uname.strip().lower() in cands or iname.lower() in cands or iname.lower().removeprefix("1:") in cands:
            return um
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Unfold method '{unfold_name}' not found. Available unfold methods: {avail}.",
        details={"unfold_method_name": unfold_name, "available_unfold_methods": avail},
    )


def _read_sheet_metal_state(doc: Any, comp_def: Any) -> dict[str, Any]:
    is_sm = _is_sheet_metal(doc)
    active_rule: str | None = None
    active_unfold: str | None = None
    k_factor: float | None = None
    thickness_mm: float | None = None
    avail_rules: list[str] = []
    avail_unfolds: list[str] = []
    has_flat = False
    extents_mm: dict[str, float] | None = None

    if is_sm:
        with contextlib.suppress(Exception):
            active_rule = str(comp_def.ActiveSheetMetalStyle.Name)
        with contextlib.suppress(Exception):
            avail_rules = [str(s.Name) for s in iter_com_collection(comp_def.SheetMetalStyles)]
        with contextlib.suppress(Exception):
            avail_unfolds = [str(u.Name) for u in iter_com_collection(comp_def.UnfoldMethods)]
        with contextlib.suppress(Exception):
            um = comp_def.UnfoldMethod
            if um is not None:
                active_unfold = str(um.Name)
                with contextlib.suppress(Exception):
                    k_factor = round(float(um.kFactor), 6)
        with contextlib.suppress(Exception):
            thickness_mm = round(float(comp_def.Thickness.Value) * 10.0, 6)
        with contextlib.suppress(Exception):
            has_flat = bool(comp_def.HasFlatPattern)
        if has_flat:
            with contextlib.suppress(Exception):
                fp = comp_def.FlatPattern
                extents_mm = {
                    "length_mm": round(float(fp.Length) * 10.0, 6),
                    "width_mm": round(float(fp.Width) * 10.0, 6),
                    "thickness_mm": thickness_mm or 0.0,
                    "bend_count": float(int(fp.FlatBendResults.Count)),
                }

    return {
        "display_name": str(doc.DisplayName),
        "is_sheet_metal": is_sm,
        "active_rule": active_rule,
        "active_unfold_method": active_unfold,
        "k_factor": k_factor,
        "thickness_mm": thickness_mm,
        "available_rules": avail_rules,
        "available_unfold_methods": avail_unfolds,
        "has_flat_pattern": has_flat,
        "flat_pattern_extents_mm": extents_mm,
    }


def _apply_rule_settings(comp_def: Any, doc: Any, params: dict[str, Any]) -> None:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)

    rule_name = params.get("rule_name")
    unfold_method_name = params.get("unfold_method_name")
    k_factor = params.get("k_factor")
    thickness_mm = params.get("thickness_mm")
    bend_radius_mm = params.get("bend_radius_mm")

    if rule_name:
        style = _find_sheet_metal_style(comp_def, str(rule_name))
        style.Activate()

    if unfold_method_name:
        um = _find_unfold_method(comp_def, str(unfold_method_name))
        with contextlib.suppress(Exception):
            comp_def.UseSheetMetalStyleUnfoldMethod = False
        comp_def.UnfoldMethod = um

    if k_factor is not None:
        kf = float(k_factor)
        if kf <= 0.0 or kf >= 1.0:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"k_factor must be in (0, 1), got {k_factor!r}.",
            )
        with contextlib.suppress(Exception):
            comp_def.UseSheetMetalStyleUnfoldMethod = False
        um = comp_def.UnfoldMethod
        if um is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                "Sheet metal document has no active UnfoldMethod.",
            )
        try:
            um.kFactor = kf
        except Exception:
            with contextlib.suppress(Exception):
                um.ConvertToLocal()
            um.kFactor = kf

    if thickness_mm is not None:
        t_cm = parse_length_cm(uom, thickness_mm, doc_units, positive=True, name="thickness_mm")
        with contextlib.suppress(Exception):
            comp_def.UseSheetMetalStyleThickness = False
        comp_def.Thickness.Value = t_cm

    if bend_radius_mm is not None:
        r_cm = parse_length_cm(uom, bend_radius_mm, doc_units, positive=True, name="bend_radius_mm")
        try:
            comp_def.BendRadius.Value = r_cm
        except Exception:
            comp_def.BendRadius.Expression = f"{r_cm * 10.0} mm"


def _resolve_sketch(comp_def: Any, sketch_name: str | None) -> Any:
    if int(comp_def.Sketches.Count) == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            "Part has no 2D sketches.",
        )
    if sketch_name and sketch_name.strip():
        target = sketch_name.strip().lower()
        for sk in iter_com_collection(comp_def.Sketches):
            if str(sk.Name).lower() == target:
                return sk
        avail = [str(sk.Name) for sk in iter_com_collection(comp_def.Sketches)]
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Sketch '{sketch_name}' not found. Available: {avail}.",
            details={"sketch_name": sketch_name},
        )
    return comp_def.Sketches.Item(int(comp_def.Sketches.Count))


def _resolve_profile(comp_def: Any, sketch_name: str | None, profile_index: int) -> Any:
    sk = _resolve_sketch(comp_def, sketch_name)
    if int(sk.Profiles.Count) == 0:
        return sk.Profiles.AddForSolid()
    if profile_index < 1 or profile_index > int(sk.Profiles.Count):
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"profile_index {profile_index} out of range (1..{int(sk.Profiles.Count)}) in sketch '{sk.Name}'.",
        )
    return sk.Profiles.Item(profile_index)


def _collect_edges(app: Any, doc: Any, edge_selectors: list[Any] | None) -> Any:
    if not edge_selectors:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "edges must be a non-empty list of EntitySelectors.",
        )
    edge_coll = app.TransientObjects.CreateEdgeCollection()
    for raw_sel in edge_selectors:
        sel = coerce_selector(raw_sel)
        if sel.kind != "edge":
            sel = sel.model_copy(update={"kind": "edge"})
        edge_coll.Add(resolve_entity_selector(doc, sel))
    if int(edge_coll.Count) == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            "No edges matched the provided selectors.",
        )
    return edge_coll


def _export_flat_pattern_file(
    comp_def: Any,
    export_format: str,
    out_path: Path,
    acad_version: str,
) -> tuple[str, int]:
    fmt = export_format.strip().lower()
    if fmt == "dxf":
        fmt_str = f"FLAT PATTERN DXF?AcadVersion={acad_version}&OuterProfileLayer=IV_OUTER_PROFILE"
    elif fmt == "dwg":
        fmt_str = f"FLAT PATTERN DWG?AcadVersion={acad_version}&OuterProfileLayer=IV_OUTER_PROFILE"
    else:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported flat pattern export_format '{export_format}'. Expected 'dxf' or 'dwg'.",
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        try:
            comp_def.DataIO.WriteDataToFile(fmt_str, str(out_path))
        except Exception:
            comp_def.FlatPattern.DataIO.WriteDataToFile(fmt_str, str(out_path))
    except Exception as exc:
        hr, msg = format_com_error(exc)
        raise InventorHandlerError(
            ErrorCode.EXPORT_FAILED,
            f"Failed to export flat pattern ({fmt.upper()}) to '{out_path}': {msg}",
            details={"format": fmt, "output_path": str(out_path), "hresult": hr, "com_message": msg},
        ) from exc
    finally:
        with contextlib.suppress(Exception):
            if bool(comp_def.HasFlatPattern):
                comp_def.FlatPattern.ExitEdit()

    if not out_path.is_file() or out_path.stat().st_size <= 0:
        raise InventorHandlerError(
            ErrorCode.EXPORT_FAILED,
            f"Flat pattern export produced no output or an empty file at '{out_path}'.",
            details={"format": fmt, "output_path": str(out_path)},
        )

    return compute_sha256(out_path), out_path.stat().st_size


# ---------------------------------------------------------------------------
# Tool 31: BridgeAction.MANAGE_SHEET_METAL
# ---------------------------------------------------------------------------

def handle_manage_sheet_metal(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_SHEET_METAL``."""
    action = str(params["action"])
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    export_format = str(params.get("export_format", "dxf")).strip().lower()
    export_output_path = params.get("export_output_path")
    acad_version = str(params.get("acad_version", "2018")).strip()

    if action == "list_rules":
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
            comp_def = doc.ComponentDefinition
            state = _read_sheet_metal_state(doc, comp_def)
            return {
                "action": "list_rules",
                **state,
                "exported_path": None,
                "exported_sha256": None,
                "exported_size_bytes": None,
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    # Special handling for export_flat_pattern:
    # If file_path is provided WITHOUT output_path or in_place, allow strictly read-only export
    # if the part ALREADY has a flat pattern; if it needs Unfold(), enforce CoW!
    if action == "export_flat_pattern":
        if not export_output_path:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "export_output_path is required when action='export_flat_pattern'.",
            )
        resolved_export = validate_user_path(str(export_output_path), ctx)
        if file_path is not None and output_path is None and not in_place:
            with session_lock_if_attached(ctx), file_write_lock(resolved_export, ctx):
                with open_target_document(
                    ctx,
                    file_path,
                    doc_name,
                    read_only_open=True,
                    verify_sha256_unchanged=True,
                ) as (doc, _opened_temp):
                    comp_def = _require_sheet_metal(doc)
                    if not bool(comp_def.HasFlatPattern):
                        raise InventorHandlerError(
                            ErrorCode.COW_VIOLATION,
                            "Part does not have a FlatPattern yet; unfolding requires output_path (CoW) or in_place=True.",
                            details={"file_path": str(file_path)},
                        )
                    exp_sha, exp_size = _export_flat_pattern_file(
                        comp_def, export_format, resolved_export, acad_version
                    )
                    state = _read_sheet_metal_state(doc, comp_def)
                    return {
                        "action": "export_flat_pattern",
                        **state,
                        "exported_path": str(resolved_export),
                        "exported_sha256": exp_sha,
                        "exported_size_bytes": exp_size,
                        "target_path": None,
                        "saved_to_disk": False,
                        "sha256": None,
                        "worker_status": ctx.worker_status_dict(),
                    }

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "sheet metal part")
        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)
        tg = app.TransientGeometry

        exported_path: str | None = None
        exported_sha256: str | None = None
        exported_size_bytes: int | None = None

        if action == "convert_to_sheet_metal":
            if not _is_sheet_metal(doc):
                doc.SubType = SHEET_METAL_SUBTYPE_GUID
            # Must re-fetch ComponentDefinition after SubType reassignment
            comp_def = doc.ComponentDefinition
            _apply_rule_settings(comp_def, doc, params)

        else:
            comp_def = _require_sheet_metal(doc)
            dir_key = str(params.get("flange_direction", "positive")).strip().lower()
            if dir_key not in _DIRECTION_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Invalid flange_direction '{dir_key}'. Expected 'positive' or 'negative'.",
                )
            dir_enum = _DIRECTION_MAP[dir_key]

            if action == "set_rule":
                _apply_rule_settings(comp_def, doc, params)

            elif action == "face":
                if params.get("thickness_mm") is not None:
                    _apply_rule_settings(comp_def, doc, {"thickness_mm": params["thickness_mm"]})
                profile = _resolve_profile(
                    comp_def, params.get("sketch_name"), int(params.get("profile_index", 1))
                )
                face_def = comp_def.Features.FaceFeatures.CreateFaceFeatureDefinition(profile)
                face_def.Direction = dir_enum
                comp_def.Features.FaceFeatures.Add(face_def)

            elif action == "flange":
                edge_coll = _collect_edges(app, doc, params.get("edges"))
                height_val = params.get("height_mm")
                if height_val is None:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "height_mm is required when action='flange'.",
                    )
                dist_cm = parse_length_cm(uom, height_val, doc_units, positive=True, name="height_mm")
                angle_rad = parse_angle_rad(
                    uom, params.get("angle_deg", 90.0), "deg", positive=True, name="angle_deg"
                )
                flange_def = comp_def.Features.FlangeFeatures.CreateFlangeDefinition(
                    edge_coll, angle_rad, dist_cm
                )
                with contextlib.suppress(Exception):
                    flange_def.SetDistanceHeightExtent(dist_cm, dir_enum, _HEIGHT_DATUM_OUTER)
                if params.get("bend_radius_mm") is not None:
                    flange_def.BendRadius = parse_length_cm(
                        uom, params["bend_radius_mm"], doc_units, positive=True, name="bend_radius_mm"
                    )
                comp_def.Features.FlangeFeatures.Add(flange_def)

            elif action == "contour_flange":
                sk = _resolve_sketch(comp_def, params.get("sketch_name"))
                curve_list: list[Any] = []
                curves_coll = app.TransientObjects.CreateObjectCollection()
                for ent in iter_com_collection(sk.SketchEntities):
                    if bool(getattr(ent, "Construction", False)):
                        continue
                    if int(getattr(ent, "Type", 0)) in _POINT_OBJ_TYPES:
                        continue
                    curve_list.append(ent)
                    curves_coll.Add(ent)
                if int(curves_coll.Count) == 0:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        f"Sketch '{sk.Name}' has no non-construction geometry for contour_flange.",
                    )

                def _build_cf_path() -> Any:
                    if int(curves_coll.Count) == 1:
                        return comp_def.Features.CreatePath(curves_coll.Item(1))
                    try:
                        return comp_def.Features.CreateSpecifiedPath(curves_coll)
                    except Exception:
                        return comp_def.Features.CreatePath(curves_coll.Item(1))

                def _create_and_add_cf(path_obj: Any) -> Any:
                    if params.get("edges"):
                        edge_coll = _collect_edges(app, doc, params.get("edges"))
                        cf_def = comp_def.Features.ContourFlangeFeatures.CreateContourFlangeDefinition(
                            path_obj, edge_coll
                        )
                    else:
                        cf_def = comp_def.Features.ContourFlangeFeatures.CreateContourFlangeDefinition(
                            path_obj
                        )
                        height_val = params.get("height_mm")
                        if height_val is not None:
                            dist_cm = parse_length_cm(
                                uom, height_val, doc_units, positive=True, name="height_mm"
                            )
                            cf_def.SetDistanceExtent(dist_cm, dir_enum)
                    if params.get("bend_radius_mm") is not None:
                        cf_def.BendRadius = parse_length_cm(
                            uom, params["bend_radius_mm"], doc_units, positive=True, name="bend_radius_mm"
                        )
                    return comp_def.Features.ContourFlangeFeatures.Add(cf_def)

                existing_cf_count = 0
                with contextlib.suppress(Exception):
                    existing_cf_count = int(
                        getattr(comp_def.Features.ContourFlangeFeatures, "Count", 0)
                    )
                try:
                    _create_and_add_cf(_build_cf_path())
                except Exception:
                    if len(curve_list) >= 2 and _merge_coincident_sketch_endpoints(sk, curve_list):
                        prev_count = -1
                        while True:
                            cur_count = 0
                            with contextlib.suppress(Exception):
                                cur_count = int(
                                    getattr(comp_def.Features.ContourFlangeFeatures, "Count", 0)
                                )
                            if cur_count <= existing_cf_count or cur_count == prev_count:
                                break
                            prev_count = cur_count
                            with contextlib.suppress(Exception):
                                comp_def.Features.ContourFlangeFeatures.Item(cur_count).Delete(
                                    True, False, False
                                )
                        curves_coll = app.TransientObjects.CreateObjectCollection()
                        for ent in curve_list:
                            curves_coll.Add(ent)
                        _create_and_add_cf(_build_cf_path())
                    else:
                        raise

            elif action == "bend":
                bend_line_sketch = params.get("bend_line_sketch")
                bend_edges = params.get("bend_edges") or params.get("edges")
                if bend_line_sketch:
                    sk = _resolve_sketch(comp_def, str(bend_line_sketch))
                    bend_line = None
                    for ln in iter_com_collection(sk.SketchLines):
                        if not bool(getattr(ln, "Construction", False)):
                            bend_line = ln
                            break
                    if bend_line is None:
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            f"Sketch '{sk.Name}' has no non-construction SketchLine for bend.",
                        )
                    angle_rad = parse_angle_rad(
                        uom, params.get("angle_deg", 90.0), "deg", positive=True, name="angle_deg"
                    )
                    fold_def = comp_def.Features.FoldFeatures.CreateFoldDefinition(bend_line, angle_rad)
                    if params.get("bend_radius_mm") is not None:
                        fold_def.BendRadius = parse_length_cm(
                            uom, params["bend_radius_mm"], doc_units, positive=True, name="bend_radius_mm"
                        )
                    comp_def.Features.FoldFeatures.Add(fold_def)
                elif bend_edges:
                    edge_coll = _collect_edges(app, doc, bend_edges)
                    bend_def = comp_def.Features.BendFeatures.CreateBendDefinition(edge_coll)
                    if params.get("bend_radius_mm") is not None:
                        bend_def.BendRadius = parse_length_cm(
                            uom, params["bend_radius_mm"], doc_units, positive=True, name="bend_radius_mm"
                        )
                    comp_def.Features.BendFeatures.Add(bend_def)
                else:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "action='bend' requires either bend_line_sketch or bend_edges/edges.",
                    )

            elif action == "hem":
                edge_coll = _collect_edges(app, doc, params.get("edges"))
                hem_def = comp_def.Features.HemFeatures.CreateHemDefinition(edge_coll)
                hem_type = str(params.get("hem_type", "single")).strip().lower()
                gap_cm = parse_length_cm(
                    uom, params.get("gap_mm", 1.0), doc_units, positive=True, name="gap_mm"
                )
                len_cm = parse_length_cm(
                    uom, params.get("hem_length_mm", 6.0), doc_units, positive=True, name="hem_length_mm"
                )
                if hem_type == "single":
                    hem_def.SetSingleHemType(gap_cm, len_cm)
                elif hem_type == "double":
                    hem_def.SetDoubleHemType(gap_cm, len_cm)
                elif hem_type == "rolled":
                    ang_rad = parse_angle_rad(
                        uom, params.get("angle_deg", 180.0), "deg", positive=True, name="angle_deg"
                    )
                    hem_def.SetRolledHemType(gap_cm * 0.5, ang_rad)
                elif hem_type == "teardrop":
                    ang_rad = parse_angle_rad(
                        uom, params.get("angle_deg", 180.0), "deg", positive=True, name="angle_deg"
                    )
                    hem_def.SetTeardropHemType(gap_cm * 0.5, ang_rad)
                else:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Unsupported hem_type '{hem_type}'.",
                    )
                comp_def.Features.HemFeatures.Add(hem_def)

            elif action == "cut":
                profile = _resolve_profile(
                    comp_def, params.get("sketch_name"), int(params.get("profile_index", 1))
                )
                cut_def = comp_def.Features.CutFeatures.CreateCutDefinition(profile)
                cut_across_bend = bool(params.get("cut_across_bend", False))
                through_all = bool(params.get("through_all", True))
                cut_depth_mm = params.get("cut_depth_mm")

                if cut_across_bend:
                    depth_val = cut_depth_mm if cut_depth_mm is not None else float(comp_def.Thickness.Value) * 10.0
                    d_cm = parse_length_cm(uom, depth_val, doc_units, positive=True, name="cut_depth_mm")
                    cut_def.SetCutAcrossBendsExtent(d_cm)
                elif through_all:
                    cut_def.SetThroughAllExtent(dir_enum)
                else:
                    if cut_depth_mm is None:
                        raise InventorHandlerError(
                            ErrorCode.INVALID_PARAMETER,
                            "cut_depth_mm is required when through_all=False.",
                        )
                    d_cm = parse_length_cm(uom, cut_depth_mm, doc_units, positive=True, name="cut_depth_mm")
                    cut_def.SetDistanceExtent(d_cm, dir_enum)
                comp_def.Features.CutFeatures.Add(cut_def)

            elif action == "punch":
                punch_ide_raw = params.get("punch_ide_path")
                if not punch_ide_raw:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "punch_ide_path is required when action='punch'.",
                    )
                punch_exempt = [*get_templates_exempt_roots(ctx), DEFAULT_TEMPLATES_ROOT.parent / "Catalog"]
                try:
                    ide_path = normalize_and_validate_path(
                        str(punch_ide_raw),
                        allowed_roots=ctx.settings.allowed_roots,
                        exempt_roots=punch_exempt,
                    )
                except SafetyError as exc:
                    raise InventorHandlerError(
                        code=exc.code,
                        message=exc.message,
                        details=exc.details,
                        recovery_hint=exc.recovery_hint,
                    ) from exc
                if not ide_path.is_file():
                    raise InventorHandlerError(
                        ErrorCode.MODEL_NOT_FOUND,
                        f"Punch iFeature (.ide) file not found: '{ide_path}'.",
                        details={"punch_ide_path": str(ide_path)},
                    )

                sketch_name = params.get("sketch_name")
                points_mm = params.get("points_mm")
                pts_coll = app.TransientObjects.CreateObjectCollection()

                if sketch_name:
                    sk = _resolve_sketch(comp_def, str(sketch_name))
                    if points_mm:
                        for pt in points_mm:
                            if len(pt) != 2:
                                raise InventorHandlerError(
                                    ErrorCode.INVALID_PARAMETER,
                                    f"Each punch point must be [x_mm, y_mm], got {pt!r}.",
                                )
                            sp = sk.SketchPoints.Add(
                                tg.CreatePoint2d(float(pt[0]) * 0.1, float(pt[1]) * 0.1), True
                            )
                            pts_coll.Add(sp)
                    else:
                        hole_pts = [
                            sp
                            for sp in iter_com_collection(sk.SketchPoints)
                            if bool(getattr(sp, "HoleCenter", False))
                        ]
                        if hole_pts:
                            for sp in hole_pts:
                                pts_coll.Add(sp)
                        else:
                            for sp in iter_com_collection(sk.SketchPoints):
                                if getattr(sp, "AttachedEntity", None) is None:
                                    pts_coll.Add(sp)
                            if int(pts_coll.Count) == 0:
                                for idx, sp in enumerate(iter_com_collection(sk.SketchPoints), start=1):
                                    if idx > 1 or int(sk.SketchPoints.Count) == 1:
                                        pts_coll.Add(sp)
                elif points_mm:
                    if int(comp_def.SurfaceBodies.Count) == 0:
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            "Sheet metal part has no solid body face to place punch sketch.",
                        )
                    best_face = None
                    best_area = -1.0
                    for f in iter_com_collection(comp_def.SurfaceBodies.Item(1).Faces):
                        if int(getattr(f, "SurfaceType", 0)) == int(SurfaceTypeEnum.kPlaneSurface):
                            area = float(f.Evaluator.Area)
                            if area > best_area:
                                best_area = area
                                best_face = f
                    if best_face is None:
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            "No planar face found on sheet metal part for punch placement.",
                        )
                    sk = comp_def.Sketches.Add(best_face)
                    for pt in points_mm:
                        if len(pt) != 2:
                            raise InventorHandlerError(
                                ErrorCode.INVALID_PARAMETER,
                                f"Each punch point must be [x_mm, y_mm], got {pt!r}.",
                            )
                        sp = sk.SketchPoints.Add(
                            tg.CreatePoint2d(float(pt[0]) * 0.1, float(pt[1]) * 0.1), True
                        )
                        pts_coll.Add(sp)
                else:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "action='punch' requires sketch_name and/or points_mm.",
                    )

                if int(pts_coll.Count) == 0:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        "No punch center SketchPoints were found or created.",
                    )

                idef = comp_def.Features.PunchToolFeatures.CreateiFeatureDefinition(str(ide_path))
                punch_rad = parse_angle_rad(
                    uom, params.get("punch_angle_deg", 0.0), "deg", name="punch_angle_deg"
                )
                cut_across = bool(params.get("cut_across_bend", False))
                comp_def.Features.PunchToolFeatures.Add(pts_coll, idef, punch_rad, cut_across)

            elif action == "generate_flat_pattern":
                if not bool(comp_def.HasFlatPattern):
                    comp_def.Unfold()
                with contextlib.suppress(Exception):
                    comp_def.FlatPattern.ExitEdit()

            elif action == "export_flat_pattern":
                resolved_export = validate_user_path(str(export_output_path), ctx)
                if not bool(comp_def.HasFlatPattern):
                    comp_def.Unfold()
                    doc.Update2(True)
                with file_write_lock(resolved_export, ctx):
                    exp_sha, exp_size = _export_flat_pattern_file(
                        comp_def, export_format, resolved_export, acad_version
                    )
                exported_path = str(resolved_export)
                exported_sha256 = exp_sha
                exported_size_bytes = exp_size

            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported manage_sheet_metal action '{action}'.",
                )

        try:
            ok_rebuild = bool(doc.Update2(True))
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.REBUILD_FAILED,
                f"Rebuild failed after sheet metal '{action}': {exc}",
                details={"unhealthy_features": get_unhealthy_features(doc)},
            ) from exc

        unhealthy = get_unhealthy_features(doc)
        if not ok_rebuild or unhealthy:
            raise InventorHandlerError(
                ErrorCode.REBUILD_FAILED,
                f"Sheet metal '{action}' produced unhealthy features: {unhealthy}",
                details={"unhealthy_features": unhealthy},
            )

        state = _read_sheet_metal_state(doc, comp_def)
        return {
            "action": action,
            **state,
            "exported_path": exported_path,
            "exported_sha256": exported_sha256,
            "exported_size_bytes": exported_size_bytes,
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
        **result,
        "target_path": cow_meta["target_path"],
        "saved_to_disk": cow_meta["saved_to_disk"],
        "sha256": cow_meta["sha256"],
        "worker_status": ctx.worker_status_dict(),
    }


HANDLERS: dict[BridgeAction, HandlerFn] = {
    BridgeAction.MANAGE_SHEET_METAL: handle_manage_sheet_metal,
}
