"""Unified EntitySelector & Topology Resolution Engine for Inventor 2025 COM."""

from __future__ import annotations

import contextlib
import math
from typing import Any

import pythoncom
import win32com.client
from pydantic import ValidationError

from inventor_mcp.bridge.handlers import InventorHandlerError, iter_com_collection
from inventor_mcp.config import (
    CURVE_TYPE_NAMES,
    ORIGIN_WORKPLANE_INDICES,
    SURFACE_TYPE_NAMES,
    DocumentTypeEnum,
    PointIntentEnum,
    SurfaceTypeEnum,
)
from inventor_mcp.schemas import EntitySelector, ErrorCode

_ORIGIN_AXIS_INDICES: dict[str, int] = {
    "X": 1,
    "X AXIS": 1,
    "X 轴": 1,
    "Y": 2,
    "Y AXIS": 2,
    "Y 轴": 2,
    "Z": 3,
    "Z AXIS": 3,
    "Z 轴": 3,
}

_ORIGIN_PLANE_ALIASES: dict[str, int] = {
    "YZ": ORIGIN_WORKPLANE_INDICES["YZ"],
    "YZ PLANE": ORIGIN_WORKPLANE_INDICES["YZ"],
    "YZ 平面": ORIGIN_WORKPLANE_INDICES["YZ"],
    "XZ": ORIGIN_WORKPLANE_INDICES["XZ"],
    "XZ PLANE": ORIGIN_WORKPLANE_INDICES["XZ"],
    "XZ 平面": ORIGIN_WORKPLANE_INDICES["XZ"],
    "XY": ORIGIN_WORKPLANE_INDICES["XY"],
    "XY PLANE": ORIGIN_WORKPLANE_INDICES["XY"],
    "XY 平面": ORIGIN_WORKPLANE_INDICES["XY"],
}


def coerce_selector(spec: EntitySelector | dict[str, Any]) -> EntitySelector:
    """Validate and normalize an ``EntitySelector`` or raw dict."""
    if isinstance(spec, EntitySelector):
        return spec
    if not isinstance(spec, dict):
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"EntitySelector must be a dict or EntitySelector, got {type(spec).__name__}.",
        )
    try:
        return EntitySelector.model_validate(spec)
    except ValidationError as exc:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid EntitySelector specification: {exc}",
            details={"validation_errors": exc.errors()},
        ) from exc


# ---------------------------------------------------------------------------
# Early/Late COM Helper Wrappers for Evaluators, Proxies & Reference Keys
# ---------------------------------------------------------------------------

def get_reference_key_str(doc: Any, entity: Any) -> str | None:
    """Extract a stable ``ReferenceKeyManager.KeyToString`` key for ``entity``."""
    try:
        rkm = doc.ReferenceKeyManager
    except Exception:
        return None

    # Try early-bound return value first
    try:
        ref_key = entity.GetReferenceKey()
        if ref_key:
            return str(rkm.KeyToString(ref_key))
    except Exception:
        pass

    # Late-bound VT_BYREF BYTE SAFEARRAY fallback
    try:
        ref_var = win32com.client.VARIANT(
            pythoncom.VT_BYREF | pythoncom.VT_ARRAY | pythoncom.VT_UI1,
            b"",
        )
        entity.GetReferenceKey(ref_var)
        if ref_var.value:
            return str(rkm.KeyToString(ref_var.value))
    except Exception:
        pass

    return None


def bind_reference_key_str(doc: Any, key_str: str) -> Any:
    """Bind a ``ReferenceKeyManager`` string key back to its live COM object."""
    if not key_str or not isinstance(key_str, str):
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "reference_key must be a non-empty string.",
        )
    try:
        rkm = doc.ReferenceKeyManager
    except Exception as exc:
        raise InventorHandlerError(
            ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
            f"Document does not expose ReferenceKeyManager: {exc}",
        ) from exc

    ref_key: Any = None
    try:
        ref_key = rkm.StringToKey(key_str)
    except Exception:
        try:
            key_var = win32com.client.VARIANT(
                pythoncom.VT_BYREF | pythoncom.VT_ARRAY | pythoncom.VT_UI1,
                b"",
            )
            rkm.StringToKey(key_str, key_var)
            ref_key = key_var.value
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Failed to decode reference_key '{key_str}': {exc}",
                details={"reference_key": key_str},
            ) from exc

    try:
        obj = rkm.BindKeyToObject(ref_key, 0)
        if obj is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"reference_key '{key_str}' bound to None.",
                details={"reference_key": key_str},
            )
        return obj
    except InventorHandlerError:
        raise
    except Exception as exc:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Failed to bind reference_key '{key_str}' to an entity: {exc}",
            details={"reference_key": key_str},
        ) from exc


def wrap_geometry_proxy(occ: Any, native_entity: Any) -> Any:
    """Wrap ``native_entity`` inside ``occ`` via ``ComponentOccurrence.CreateGeometryProxy``."""
    # Try early-bound return value first
    try:
        proxy = occ.CreateGeometryProxy(native_entity)
        if proxy is not None:
            return proxy
    except Exception:
        pass

    # Late-bound VT_BYREF | VT_DISPATCH fallback
    try:
        out_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)
        occ.CreateGeometryProxy(native_entity, out_var)
        if out_var.value is not None:
            return out_var.value
    except Exception as exc:
        raise InventorHandlerError(
            ErrorCode.COM_ERROR,
            f"CreateGeometryProxy failed for occurrence '{getattr(occ, 'Name', '')}': {exc}",
        ) from exc

    raise InventorHandlerError(
        ErrorCode.COM_ERROR,
        f"CreateGeometryProxy returned None for occurrence '{getattr(occ, 'Name', '')}'.",
    )


def resolve_occurrence(comp_def: Any, occurrence_name: str) -> Any:
    """Resolve a top-level or nested occurrence path like ``'SubAssy:1/Part1:1'``."""
    if not occurrence_name or not occurrence_name.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "occurrence_name must be a non-empty string.",
        )
    parts = [p.strip() for p in occurrence_name.strip().split("/") if p.strip()]
    if not parts:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid occurrence_name '{occurrence_name}'.",
        )

    current_coll = comp_def.Occurrences
    current_occ: Any = None
    for part in parts:
        matched: Any = None
        with contextlib.suppress(Exception):
            matched = current_coll.ItemByName(part)
        if matched is None:
            lowered = part.lower()
            for cand in iter_com_collection(current_coll):
                if str(getattr(cand, "Name", "")).lower() == lowered:
                    matched = cand
                    break
        if matched is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Occurrence '{part}' (from path '{occurrence_name}') was not found.",
                details={"occurrence_name": occurrence_name, "missing_segment": part},
            )
        current_occ = matched
        with contextlib.suppress(Exception):
            current_coll = current_occ.SubOccurrences
    return current_occ


def _get_face_normal(face: Any) -> list[float] | None:
    """Compute outward unit face normal at ``face.PointOnFace`` (or plane normal)."""
    try:
        if int(face.SurfaceType) == int(SurfaceTypeEnum.kPlaneSurface):
            n = face.Geometry.Normal
            vec = [float(n.X), float(n.Y), float(n.Z)]
            if bool(getattr(face, "IsParamReversed", False)):
                vec = [-c for c in vec]
            mag = math.sqrt(sum(c * c for c in vec))
            if mag > 1e-12:
                return [c / mag for c in vec]
    except Exception:
        pass

    try:
        pt = face.PointOnFace
        ev = face.Evaluator
        coords = [float(pt.X), float(pt.Y), float(pt.Z)]
        try:
            res = ev.GetNormalAtPoint(coords)
            vec_raw = None
            if isinstance(res, (tuple, list)):
                if len(res) == 2 and isinstance(res[1], (tuple, list)) and len(res[1]) >= 3:
                    vec_raw = res[1]
                elif len(res) >= 3 and all(isinstance(v, (int, float)) for v in res[:3]):
                    vec_raw = res[:3]
            if vec_raw is not None:
                vec = [float(vec_raw[0]), float(vec_raw[1]), float(vec_raw[2])]
                mag = math.sqrt(sum(c * c for c in vec))
                if mag > 1e-12:
                    return [c / mag for c in vec]
        except Exception:
            pass

        n_var = win32com.client.VARIANT(
            pythoncom.VT_BYREF | pythoncom.VT_ARRAY | pythoncom.VT_R8,
            [0.0, 0.0, 0.0],
        )
        ev.GetNormalAtPoint(coords, n_var)
        res = n_var.value
        if res and len(res) >= 3:
            vec = [float(res[0]), float(res[1]), float(res[2])]
            mag = math.sqrt(sum(c * c for c in vec))
            if mag > 1e-12:
                return [c / mag for c in vec]
    except Exception:
        pass
    return None


def _get_face_axis(face: Any) -> tuple[list[float] | None, float | None]:
    """Return ``(axis_unit_vec, radius_mm)`` for cylindrical/conical/toroidal faces if available."""
    axis: list[float] | None = None
    radius_mm: float | None = None
    try:
        geom = face.Geometry
        with contextlib.suppress(Exception):
            av = geom.AxisVector
            vec = [float(av.X), float(av.Y), float(av.Z)]
            mag = math.sqrt(sum(c * c for c in vec))
            if mag > 1e-12:
                axis = [c / mag for c in vec]
        with contextlib.suppress(Exception):
            r = float(geom.Radius)
            if math.isfinite(r):
                radius_mm = r * 10.0
    except Exception:
        pass
    return axis, radius_mm


def _get_face_point_mm(face: Any) -> list[float] | None:
    try:
        pt = face.PointOnFace
        return [float(pt.X) * 10.0, float(pt.Y) * 10.0, float(pt.Z) * 10.0]
    except Exception:
        return None


def _get_edge_endpoints_mm(edge: Any) -> tuple[list[float] | None, list[float] | None]:
    try:
        ev = edge.Evaluator
        try:
            res = ev.GetEndPoints()
            if isinstance(res, tuple) and len(res) == 2:
                s, e = res
                return [float(s[0]) * 10.0, float(s[1]) * 10.0, float(s[2]) * 10.0], [
                    float(e[0]) * 10.0,
                    float(e[1]) * 10.0,
                    float(e[2]) * 10.0,
                ]
        except Exception:
            pass
    except Exception:
        pass

    try:
        sv = edge.StartVertex.Point
        ev_pt = edge.StopVertex.Point
        return (
            [float(sv.X) * 10.0, float(sv.Y) * 10.0, float(sv.Z) * 10.0],
            [float(ev_pt.X) * 10.0, float(ev_pt.Y) * 10.0, float(ev_pt.Z) * 10.0],
        )
    except Exception:
        return None, None


def _get_edge_length_mm(edge: Any) -> float | None:
    try:
        ev = edge.Evaluator
        try:
            min_p, max_p = ev.GetParamExtents()
            length_cm = float(ev.GetLengthAtParam(float(min_p), float(max_p)))
            return length_cm * 10.0
        except Exception:
            p1 = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
            p2 = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
            ev.GetParamExtents(p1, p2)
            l_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
            ev.GetLengthAtParam(float(p1.value), float(p2.value), l_var)
            return float(l_var.value) * 10.0
    except Exception:
        return None


def _get_edge_midpoint_mm(edge: Any) -> list[float] | None:
    try:
        pt = edge.PointOnEdge
        return [float(pt.X) * 10.0, float(pt.Y) * 10.0, float(pt.Z) * 10.0]
    except Exception:
        pass
    start, end = _get_edge_endpoints_mm(edge)
    if start is not None and end is not None:
        return [
            (start[0] + end[0]) * 0.5,
            (start[1] + end[1]) * 0.5,
            (start[2] + end[2]) * 0.5,
        ]
    return None


def _get_edge_axis_and_radius(edge: Any) -> tuple[list[float] | None, float | None]:
    axis: list[float] | None = None
    radius_mm: float | None = None
    try:
        geom = edge.Geometry
        with contextlib.suppress(Exception):
            d = geom.Direction
            vec = [float(d.X), float(d.Y), float(d.Z)]
            mag = math.sqrt(sum(c * c for c in vec))
            if mag > 1e-12:
                axis = [c / mag for c in vec]
        if axis is None:
            with contextlib.suppress(Exception):
                n = geom.Normal
                vec = [float(n.X), float(n.Y), float(n.Z)]
                mag = math.sqrt(sum(c * c for c in vec))
                if mag > 1e-12:
                    axis = [c / mag for c in vec]
        with contextlib.suppress(Exception):
            r = float(geom.Radius)
            if math.isfinite(r):
                radius_mm = r * 10.0
    except Exception:
        pass
    return axis, radius_mm


def get_face_info(doc: Any, face: Any, *, index: int, body_index: int = 1) -> dict[str, Any]:
    """Extract normalized geometric metadata for a ``Face`` (all lengths/areas in mm/mm2)."""
    try:
        geom_type = SURFACE_TYPE_NAMES.get(int(face.SurfaceType), "unknown")
    except Exception:
        geom_type = "unknown"

    area_mm2 = 0.0
    with contextlib.suppress(Exception):
        area_mm2 = float(face.Evaluator.Area) * 100.0

    normal = _get_face_normal(face)
    axis, radius_mm = _get_face_axis(face)
    centroid_mm = _get_face_point_mm(face)
    tkey: int | None = None
    with contextlib.suppress(Exception):
        tkey = int(face.TransientKey)
    rkey = get_reference_key_str(doc, face)

    bbox = None
    with contextlib.suppress(Exception):
        rb = face.Evaluator.RangeBox
        mn = rb.MinPoint
        mx = rb.MaxPoint
        min_xyz = [round(float(mn.X) * 10.0, 6), round(float(mn.Y) * 10.0, 6), round(float(mn.Z) * 10.0, 6)]
        max_xyz = [round(float(mx.X) * 10.0, 6), round(float(mx.Y) * 10.0, 6), round(float(mx.Z) * 10.0, 6)]
        bbox = {
            "min_xyz": min_xyz,
            "max_xyz": max_xyz,
            "size_xyz": [round(max_xyz[i] - min_xyz[i], 6) for i in range(3)],
        }

    return {
        "index": index,
        "body_index": body_index,
        "transient_key": tkey,
        "reference_key": rkey,
        "geometry_type": geom_type,
        "area_mm2": round(area_mm2, 6),
        "normal": [round(c, 6) for c in normal] if normal else None,
        "axis": [round(c, 6) for c in axis] if axis else None,
        "centroid_mm": [round(c, 6) for c in centroid_mm] if centroid_mm else None,
        "radius_mm": round(radius_mm, 6) if radius_mm is not None else None,
        "bounding_box_mm": bbox,
    }


def get_edge_info(doc: Any, edge: Any, *, index: int, body_index: int = 1) -> dict[str, Any]:
    """Extract normalized geometric metadata for an ``Edge`` (all lengths in mm)."""
    try:
        geom_type = CURVE_TYPE_NAMES.get(int(edge.CurveType), "unknown")
    except Exception:
        geom_type = "unknown"

    length_mm = _get_edge_length_mm(edge)
    start_mm, end_mm = _get_edge_endpoints_mm(edge)
    midpoint_mm = _get_edge_midpoint_mm(edge)
    axis, radius_mm = _get_edge_axis_and_radius(edge)
    tkey: int | None = None
    with contextlib.suppress(Exception):
        tkey = int(edge.TransientKey)
    rkey = get_reference_key_str(doc, edge)

    bbox = None
    with contextlib.suppress(Exception):
        rb = edge.Evaluator.RangeBox
        mn = rb.MinPoint
        mx = rb.MaxPoint
        min_xyz = [round(float(mn.X) * 10.0, 6), round(float(mn.Y) * 10.0, 6), round(float(mn.Z) * 10.0, 6)]
        max_xyz = [round(float(mx.X) * 10.0, 6), round(float(mx.Y) * 10.0, 6), round(float(mx.Z) * 10.0, 6)]
        bbox = {
            "min_xyz": min_xyz,
            "max_xyz": max_xyz,
            "size_xyz": [round(max_xyz[i] - min_xyz[i], 6) for i in range(3)],
        }

    return {
        "index": index,
        "body_index": body_index,
        "transient_key": tkey,
        "reference_key": rkey,
        "geometry_type": geom_type,
        "length_mm": round(length_mm, 6) if length_mm is not None else None,
        "axis": [round(c, 6) for c in axis] if axis else None,
        "midpoint_mm": [round(c, 6) for c in midpoint_mm] if midpoint_mm else None,
        "start_mm": [round(c, 6) for c in start_mm] if start_mm else None,
        "end_mm": [round(c, 6) for c in end_mm] if end_mm else None,
        "radius_mm": round(radius_mm, 6) if radius_mm is not None else None,
        "bounding_box_mm": bbox,
    }


def _vector_matches(
    cand_vec: list[float] | None,
    target_vec: list[float],
    tol_deg: float,
    *,
    allow_antiparallel: bool = False,
) -> bool:
    if cand_vec is None or len(target_vec) != 3:
        return False
    t_mag = math.sqrt(sum(float(c) * float(c) for c in target_vec))
    if t_mag <= 1e-12:
        return False
    tn = [float(c) / t_mag for c in target_vec]
    dot = sum(cand_vec[i] * tn[i] for i in range(3))
    if allow_antiparallel:
        dot = abs(dot)
    dot = max(-1.0, min(1.0, dot))
    angle_deg = math.degrees(math.acos(dot))
    return angle_deg <= tol_deg


def _distance_mm(p1: list[float] | None, p2: list[float]) -> float:
    if p1 is None or len(p1) < 2 or len(p2) < 2:
        return float("inf")
    dims = min(len(p1), len(p2))
    return math.sqrt(sum((float(p1[i]) - float(p2[i])) ** 2 for i in range(dims)))


# ---------------------------------------------------------------------------
# Work Features, Sketch Entities & Drawing Curves
# ---------------------------------------------------------------------------

def _resolve_work_plane(comp_def: Any, name: str | None) -> Any:
    if not name or not name.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "work_plane selector requires 'name' (e.g. 'XY', 'XZ', 'YZ', or custom WorkPlane name).",
        )
    upper = name.strip().upper()
    if upper in _ORIGIN_PLANE_ALIASES:
        return comp_def.WorkPlanes.Item(_ORIGIN_PLANE_ALIASES[upper])
    lower = name.strip().lower()
    for wp in iter_com_collection(comp_def.WorkPlanes):
        if str(wp.Name).lower() == lower:
            return wp
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"WorkPlane '{name}' was not found.",
        details={"work_plane": name},
    )


def _resolve_work_axis(comp_def: Any, name: str | None) -> Any:
    if not name or not name.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "work_axis selector requires 'name' (e.g. 'X', 'Y', 'Z', or custom WorkAxis name).",
        )
    upper = name.strip().upper()
    if upper in _ORIGIN_AXIS_INDICES:
        return comp_def.WorkAxes.Item(_ORIGIN_AXIS_INDICES[upper])
    lower = name.strip().lower()
    for wa in iter_com_collection(comp_def.WorkAxes):
        if str(wa.Name).lower() == lower:
            return wa
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"WorkAxis '{name}' was not found.",
        details={"work_axis": name},
    )


def _resolve_work_point(comp_def: Any, name: str | None) -> Any:
    if not name or not name.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "work_point selector requires 'name' (e.g. 'Center Point' or custom WorkPoint name).",
        )
    lower = name.strip().lower()
    if lower in ("origin", "center point", "原点"):
        return comp_def.WorkPoints.Item(1)
    for wpt in iter_com_collection(comp_def.WorkPoints):
        if str(wpt.Name).lower() == lower:
            return wpt
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"WorkPoint '{name}' was not found.",
        details={"work_point": name},
    )


def _resolve_sketch(comp_def: Any, sketch_name: str | None) -> tuple[Any, bool]:
    if not sketch_name or not sketch_name.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "sketch selector requires 'sketch_name'.",
        )
    lower = sketch_name.strip().lower()
    with contextlib.suppress(Exception):
        for sk in iter_com_collection(comp_def.Sketches):
            if str(sk.Name).lower() == lower:
                return sk, False
    with contextlib.suppress(Exception):
        for sk3d in iter_com_collection(comp_def.Sketches3D):
            if str(sk3d.Name).lower() == lower:
                return sk3d, True
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Sketch '{sketch_name}' was not found.",
        details={"sketch_name": sketch_name},
    )


def resolve_drawing_curve(
    doc: Any,
    sel: EntitySelector,
) -> tuple[Any, Any]:
    """Resolve a ``DrawingCurve`` on ``doc`` and return ``(sheet, curve)``."""
    require_drawing = int(DocumentTypeEnum.kDrawingDocumentObject)
    if int(doc.DocumentType) != require_drawing:
        raise InventorHandlerError(
            ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
            "drawing_curve selector requires a Drawing document (.idw/.dwg).",
        )
    sheet = doc.ActiveSheet
    target_view = None
    if sel.view_name:
        vlower = sel.view_name.strip().lower()
        for sh in iter_com_collection(doc.Sheets):
            for v in iter_com_collection(sh.DrawingViews):
                if str(v.Name).lower() == vlower:
                    sheet = sh
                    target_view = v
                    break
            if target_view is not None:
                break
        if target_view is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"DrawingView '{sel.view_name}' was not found.",
                details={"view_name": sel.view_name},
            )
    else:
        if int(sheet.DrawingViews.Count) == 0:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                "Active drawing sheet has no DrawingViews.",
            )
        target_view = sheet.DrawingViews.Item(1)

    curves = target_view.DrawingCurves
    count = int(curves.Count)
    if sel.index is not None:
        idx = int(sel.index)
        if idx < 1 or idx > count:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"DrawingCurve index {idx} out of range (1..{count}) in view '{target_view.Name}'.",
                details={"index": idx, "curve_count": count, "view_name": str(target_view.Name)},
            )
        return sheet, curves.Item(idx)

    # Geometric curve filter (near_point_mm in sheet mm / geometry_type)
    candidates: list[tuple[float, int, Any]] = []
    for idx, curve in enumerate(iter_com_collection(curves), start=1):
        with contextlib.suppress(Exception):
            if int(curve.Segments.Count) == 0:
                continue
        if sel.geometry_type:
            ctype = CURVE_TYPE_NAMES.get(int(getattr(curve, "CurveType", 0)), "unknown")
            if ctype != sel.geometry_type.strip().lower():
                continue
        dist = 0.0
        if sel.near_point_mm is not None:
            mid = getattr(curve, "MidPoint", None)
            if mid is not None:
                mid_mm = [float(mid.X) * 10.0, float(mid.Y) * 10.0]
                dist = _distance_mm(mid_mm, sel.near_point_mm)
                if dist > sel.max_distance_mm:
                    continue
            else:
                continue
        candidates.append((dist, idx, curve))

    if not candidates:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"No DrawingCurve matched selector criteria in view '{target_view.Name}'.",
        )
    candidates.sort(key=lambda item: (item[0], item[1]))
    return sheet, candidates[0][2]


def _resolve_brep_entity(
    doc: Any,
    comp_def: Any,
    sel: EntitySelector,
    *,
    require_unique: bool = False,
) -> Any:
    """Resolve ``face``, ``edge``, or ``vertex`` on a Part/SheetMetal/Assembly ComponentDefinition."""
    if sel.reference_key:
        return bind_reference_key_str(doc, sel.reference_key)

    bodies_count = int(comp_def.SurfaceBodies.Count)
    if bodies_count == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            "ComponentDefinition has no SurfaceBodies.",
        )
    if sel.body_index < 1 or sel.body_index > bodies_count:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"body_index {sel.body_index} out of range (1..{bodies_count}).",
            details={"body_index": sel.body_index, "bodies_count": bodies_count},
        )
    body = comp_def.SurfaceBodies.Item(sel.body_index)

    coll_name = {"face": "Faces", "edge": "Edges", "vertex": "Vertices"}[sel.kind]
    coll = getattr(body, coll_name)
    total = int(coll.Count)

    if sel.transient_key is not None:
        target_tk = int(sel.transient_key)
        for b in iter_com_collection(comp_def.SurfaceBodies):
            b_coll = getattr(b, coll_name)
            for item in iter_com_collection(b_coll):
                try:
                    if int(item.TransientKey) == target_tk:
                        return item
                except Exception:
                    continue
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"No {sel.kind} found with transient_key={target_tk}.",
            details={"kind": sel.kind, "transient_key": target_tk},
        )

    if sel.index is not None:
        idx = int(sel.index)
        if idx < 1 or idx > total:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"{sel.kind} index {idx} out of range (1..{total}) on body {sel.body_index}.",
                details={"kind": sel.kind, "index": idx, "count": total, "body_index": sel.body_index},
            )
        return coll.Item(idx)

    if sel.kind == "vertex":
        if sel.near_point_mm is None:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "vertex selector requires reference_key, transient_key, index, or near_point_mm.",
            )
        matches: list[tuple[float, int, Any]] = []
        for idx, v in enumerate(iter_com_collection(coll), start=1):
            pt = v.Point
            v_mm = [float(pt.X) * 10.0, float(pt.Y) * 10.0, float(pt.Z) * 10.0]
            dist = _distance_mm(v_mm, sel.near_point_mm)
            if dist <= sel.max_distance_mm:
                tkey = int(getattr(v, "TransientKey", idx))
                matches.append((dist, tkey, v))
        if not matches:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"No vertex found within {sel.max_distance_mm} mm of {sel.near_point_mm}.",
            )
        matches.sort(key=lambda m: (m[0], m[1]))
        if require_unique and len(matches) > 1:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Ambiguous vertex selector matched {len(matches)} vertices.",
                details={"matched_count": len(matches)},
            )
        return matches[0][2]

    if sel.kind == "face":
        face_matches: list[tuple[float, float, int, Any]] = []
        for idx, face in enumerate(iter_com_collection(coll), start=1):
            gtype = SURFACE_TYPE_NAMES.get(int(getattr(face, "SurfaceType", 0)), "unknown")
            if sel.geometry_type and gtype != sel.geometry_type.strip().lower():
                continue
            area_mm2 = float(face.Evaluator.Area) * 100.0
            if sel.min_area_mm2 is not None and area_mm2 < sel.min_area_mm2:
                continue
            if sel.max_area_mm2 is not None and area_mm2 > sel.max_area_mm2:
                continue
            if sel.normal is not None:
                fnorm = _get_face_normal(face)
                if fnorm is None:
                    faxis, _ = _get_face_axis(face)
                    if not _vector_matches(
                        faxis, sel.normal, sel.normal_tolerance_deg, allow_antiparallel=True
                    ):
                        continue
                elif not _vector_matches(fnorm, sel.normal, sel.normal_tolerance_deg):
                    continue
            dist = 0.0
            if sel.near_point_mm is not None:
                fpt = _get_face_point_mm(face)
                dist = _distance_mm(fpt, sel.near_point_mm)
                if dist > sel.max_distance_mm:
                    continue
            tkey = int(getattr(face, "TransientKey", idx))
            face_matches.append((dist, -area_mm2, tkey, face))

        if not face_matches:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                "No face matched the provided EntitySelector criteria.",
                details={"selector": sel.model_dump(mode="json")},
            )
        face_matches.sort(key=lambda m: (m[0], m[1], m[2]))
        if require_unique and len(face_matches) > 1:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Ambiguous face selector matched {len(face_matches)} faces; narrow criteria or use index/transient_key.",
                details={"matched_count": len(face_matches)},
            )
        return face_matches[0][3]

    # sel.kind == "edge"
    edge_matches: list[tuple[float, float, int, Any]] = []
    for idx, edge in enumerate(iter_com_collection(coll), start=1):
        gtype = CURVE_TYPE_NAMES.get(int(getattr(edge, "CurveType", 0)), "unknown")
        if sel.geometry_type and gtype != sel.geometry_type.strip().lower():
            continue
        length_mm = _get_edge_length_mm(edge) or 0.0
        if sel.min_length_mm is not None and length_mm < sel.min_length_mm:
            continue
        if sel.max_length_mm is not None and length_mm > sel.max_length_mm:
            continue
        if sel.normal is not None:
            eaxis, _ = _get_edge_axis_and_radius(edge)
            if not _vector_matches(
                eaxis, sel.normal, sel.normal_tolerance_deg, allow_antiparallel=True
            ):
                continue
        dist = 0.0
        if sel.near_point_mm is not None:
            ept = _get_edge_midpoint_mm(edge)
            dist = _distance_mm(ept, sel.near_point_mm)
            if dist > sel.max_distance_mm:
                continue
        tkey = int(getattr(edge, "TransientKey", idx))
        edge_matches.append((dist, -length_mm, tkey, edge))

    if not edge_matches:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            "No edge matched the provided EntitySelector criteria.",
            details={"selector": sel.model_dump(mode="json")},
        )
    edge_matches.sort(key=lambda m: (m[0], m[1], m[2]))
    if require_unique and len(edge_matches) > 1:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Ambiguous edge selector matched {len(edge_matches)} edges; narrow criteria or use index/transient_key.",
            details={"matched_count": len(edge_matches)},
        )
    return edge_matches[0][3]


# ---------------------------------------------------------------------------
# Public Resolution Entry Points
# ---------------------------------------------------------------------------

def resolve_entity_selector(
    doc: Any,
    spec: EntitySelector | dict[str, Any],
    *,
    require_unique: bool = False,
    wrap_drawing_intent: bool = True,
) -> Any:
    """Resolve an ``EntitySelector`` on Part, Assembly, or Drawing documents."""
    sel = coerce_selector(spec)

    if sel.kind == "drawing_curve":
        sheet, curve = resolve_drawing_curve(doc, sel)
        if wrap_drawing_intent:
            return sheet.CreateGeometryIntent(curve, int(PointIntentEnum.kMidPointIntent))
        return curve

    doc_type = int(doc.DocumentType)
    if doc_type not in (
        int(DocumentTypeEnum.kPartDocumentObject),
        int(DocumentTypeEnum.kAssemblyDocumentObject),
    ):
        raise InventorHandlerError(
            ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
            f"EntitySelector kind '{sel.kind}' is not supported on document type {doc_type}.",
        )
    comp_def = doc.ComponentDefinition

    # Assembly proxy resolution when occurrence_name is provided or kind == 'occurrence_entity'
    if sel.occurrence_name is not None or sel.kind == "occurrence_entity":
        if not sel.occurrence_name:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "occurrence_entity selector requires 'occurrence_name'.",
            )
        if doc_type != int(DocumentTypeEnum.kAssemblyDocumentObject):
            raise InventorHandlerError(
                ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
                "occurrence_name selector requires an Assembly (.iam) document.",
            )
        occ = resolve_occurrence(comp_def, sel.occurrence_name)
        occ_def = occ.Definition
        occ_doc = occ_def.Document

        # Determine native entity kind inside occurrence definition
        inferred_kind = sel.kind
        if sel.kind == "occurrence_entity":
            if sel.name and sel.name.strip().upper() in _ORIGIN_PLANE_ALIASES:
                inferred_kind = "work_plane"
            elif sel.name and sel.name.strip().upper() in _ORIGIN_AXIS_INDICES:
                inferred_kind = "work_axis"
            elif sel.sketch_name:
                inferred_kind = "sketch_entity"
            elif sel.min_length_mm is not None or sel.max_length_mm is not None:
                inferred_kind = "edge"
            else:
                inferred_kind = "face"

        inner_sel = sel.model_copy(
            update={"kind": inferred_kind, "occurrence_name": None}
        )
        native_entity = resolve_entity_selector(
            occ_doc,
            inner_sel,
            require_unique=require_unique,
            wrap_drawing_intent=False,
        )
        return wrap_geometry_proxy(occ, native_entity)

    if sel.kind in ("face", "edge", "vertex"):
        return _resolve_brep_entity(doc, comp_def, sel, require_unique=require_unique)

    if sel.kind == "work_plane":
        if sel.reference_key:
            return bind_reference_key_str(doc, sel.reference_key)
        if sel.index is not None:
            idx = int(sel.index)
            total = int(comp_def.WorkPlanes.Count)
            if idx < 1 or idx > total:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"WorkPlane index {idx} out of range (1..{total}).",
                )
            return comp_def.WorkPlanes.Item(idx)
        return _resolve_work_plane(comp_def, sel.name)

    if sel.kind == "work_axis":
        if sel.reference_key:
            return bind_reference_key_str(doc, sel.reference_key)
        if sel.index is not None:
            idx = int(sel.index)
            total = int(comp_def.WorkAxes.Count)
            if idx < 1 or idx > total:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"WorkAxis index {idx} out of range (1..{total}).",
                )
            return comp_def.WorkAxes.Item(idx)
        return _resolve_work_axis(comp_def, sel.name)

    if sel.kind == "work_point":
        if sel.reference_key:
            return bind_reference_key_str(doc, sel.reference_key)
        if sel.index is not None:
            idx = int(sel.index)
            total = int(comp_def.WorkPoints.Count)
            if idx < 1 or idx > total:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"WorkPoint index {idx} out of range (1..{total}).",
                )
            return comp_def.WorkPoints.Item(idx)
        return _resolve_work_point(comp_def, sel.name)

    if sel.kind in ("sketch_entity", "sketch_profile"):
        sketch, is_3d = _resolve_sketch(comp_def, sel.sketch_name)
        if sel.kind == "sketch_profile":
            if is_3d:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"3D sketch '{sel.sketch_name}' does not expose 2D Profiles.",
                )
            idx = int(sel.index or 1)
            total = int(sketch.Profiles.Count)
            if idx < 1 or idx > total:
                if total == 0:
                    return sketch.Profiles.AddForSolid()
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Profile index {idx} out of range (1..{total}) in sketch '{sel.sketch_name}'.",
                )
            return sketch.Profiles.Item(idx)

        coll = sketch.SketchEntities3D if is_3d else sketch.SketchEntities
        total = int(coll.Count)
        if sel.index is None:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "sketch_entity selector requires 1-based 'index'.",
            )
        idx = int(sel.index)
        if idx < 1 or idx > total:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"SketchEntity index {idx} out of range (1..{total}) in sketch '{sel.sketch_name}'.",
            )
        return coll.Item(idx)

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported EntitySelector kind '{sel.kind}'.",
    )


def resolve_plane_or_axis(
    comp_def: Any,
    spec: EntitySelector | dict[str, Any] | str,
    *,
    allow_face: bool = True,
    allow_axis: bool = True,
    allow_edge: bool = True,
    doc: Any | None = None,
) -> Any:
    """Resolve a WorkPlane, Origin Plane, planar Face, WorkAxis, or linear Edge."""
    target_doc = doc
    if target_doc is None:
        with contextlib.suppress(Exception):
            target_doc = comp_def.Document

    if isinstance(spec, str):
        cleaned = spec.strip()
        if not cleaned:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "Plane or axis specification must not be empty.",
            )
        upper = cleaned.upper()
        if upper in _ORIGIN_PLANE_ALIASES:
            return comp_def.WorkPlanes.Item(_ORIGIN_PLANE_ALIASES[upper])
        if allow_axis and upper in _ORIGIN_AXIS_INDICES:
            return comp_def.WorkAxes.Item(_ORIGIN_AXIS_INDICES[upper])

        lower = cleaned.lower()
        for wp in iter_com_collection(comp_def.WorkPlanes):
            if str(wp.Name).lower() == lower:
                return wp
        if allow_axis:
            for wa in iter_com_collection(comp_def.WorkAxes):
                if str(wa.Name).lower() == lower:
                    return wa
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Plane or axis '{spec}' was not found.",
            details={"spec": spec},
        )

    sel = coerce_selector(spec)
    if sel.kind == "face" and not allow_face:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "A face selector is not allowed for this plane/axis parameter.",
        )
    if sel.kind == "work_axis" and not allow_axis:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "A work_axis selector is not allowed for this plane parameter.",
        )
    if sel.kind == "edge" and not allow_edge:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "An edge selector is not allowed for this plane/axis parameter.",
        )

    if target_doc is None:
        raise InventorHandlerError(
            ErrorCode.COM_ERROR,
            "Cannot resolve EntitySelector without a parent Document reference.",
        )
    return resolve_entity_selector(target_doc, sel)
