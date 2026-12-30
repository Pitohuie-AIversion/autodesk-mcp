"""R2 2D/3D sketch handlers (M1)."""

from __future__ import annotations

import contextlib
import math
from typing import Any, Callable

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    convert_parameter_value_to_units,
    execute_cow_mutation,
    get_doc_units_str,
    iter_com_collection,
    open_target_document,
    parse_angle_rad,
    parse_length_cm,
    require_doc_type,
)
from inventor_mcp.bridge.handlers.selectors import resolve_entity_selector, resolve_plane_or_axis
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    CONSTRAINT_STATUS_NAMES,
    DocumentTypeEnum,
    HelicalShapeDefinitionTypeEnum,
)
from inventor_mcp.schemas import ErrorCode

HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

# Verified ObjectTypeEnum values for 2D & 3D sketch entities
_SKETCH_ENTITY_TYPE_NAMES: dict[int, str] = {
    83896064: "line",
    83896576: "point",
    83898880: "arc",
    83899136: "spline",
    83899392: "ellipse",
    83899648: "circle",
    83937280: "line_3d",
    83937792: "point_3d",
    83938304: "arc_3d",
    83939072: "spline_3d",
    83939840: "circle_3d",
    84073984: "helical_curve",
}

_SKETCH_POINT_TYPES: frozenset[int] = frozenset({83896576, 83937792})
_SKETCH_LINE_TYPES: frozenset[int] = frozenset({83896064, 83937280})

# Verified RxInventor.tlb DimensionOrientationEnum (for PlanarSketch.DimensionConstraints)
_DIM_ORIENTATION_MAP: dict[str, int] = {
    "horizontal": 19201,  # DimensionOrientationEnum.kHorizontalDim
    "vertical": 19202,    # DimensionOrientationEnum.kVerticalDim
    "aligned": 19203,     # DimensionOrientationEnum.kAlignedDim
}

_HELICAL_SHAPE_MAP: dict[str, int] = {
    "pitch_and_revolution": int(HelicalShapeDefinitionTypeEnum.kPitchAndRevolutionShapeType),
    "pitch_and_height": int(HelicalShapeDefinitionTypeEnum.kPitchAndHeightShapeType),
    "revolution_and_height": int(HelicalShapeDefinitionTypeEnum.kRevolutionAndHeightShapeType),
    "spiral": int(HelicalShapeDefinitionTypeEnum.kSpiralShapeType),
}


def _pt2d(tg: Any, uom: Any, doc_units: str, coords: Any, name: str) -> Any:
    if not isinstance(coords, (list, tuple)) or len(coords) < 2:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"2D point '{name}' must be [x_mm, y_mm], got {coords!r}.",
        )
    x_cm = parse_length_cm(uom, coords[0], doc_units, name=f"{name}[0]")
    y_cm = parse_length_cm(uom, coords[1], doc_units, name=f"{name}[1]")
    return tg.CreatePoint2d(x_cm, y_cm)


def _pt3d(tg: Any, uom: Any, doc_units: str, coords: Any, name: str) -> Any:
    if not isinstance(coords, (list, tuple)) or len(coords) != 3:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"3D point '{name}' must be [x_mm, y_mm, z_mm], got {coords!r}.",
        )
    x_cm = parse_length_cm(uom, coords[0], doc_units, name=f"{name}[0]")
    y_cm = parse_length_cm(uom, coords[1], doc_units, name=f"{name}[1]")
    z_cm = parse_length_cm(uom, coords[2], doc_units, name=f"{name}[2]")
    return tg.CreatePoint(x_cm, y_cm, z_cm)


def _point_to_mm_list(pt: Any) -> list[float] | None:
    if pt is None:
        return None
    try:
        z = getattr(pt, "Z", None)
        if z is not None:
            return [round(float(pt.X) * 10.0, 6), round(float(pt.Y) * 10.0, 6), round(float(z) * 10.0, 6)]
        return [round(float(pt.X) * 10.0, 6), round(float(pt.Y) * 10.0, 6)]
    except Exception:
        return None


def _resolve_target_sketch(comp_def: Any, sketch_name: str | None) -> tuple[Any, bool]:
    if sketch_name and sketch_name.strip():
        lower = sketch_name.strip().lower()
        for sk in iter_com_collection(comp_def.Sketches):
            if str(sk.Name).lower() == lower:
                return sk, False
        for sk3d in iter_com_collection(comp_def.Sketches3D):
            if str(sk3d.Name).lower() == lower:
                return sk3d, True
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Sketch '{sketch_name}' was not found.",
            details={"sketch_name": sketch_name},
        )

    # Default to the most recently added sketch when sketch_name is omitted
    if int(comp_def.Sketches.Count) > 0:
        return comp_def.Sketches.Item(int(comp_def.Sketches.Count)), False
    if int(comp_def.Sketches3D.Count) > 0:
        return comp_def.Sketches3D.Item(int(comp_def.Sketches3D.Count)), True
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        "Part has no 2D or 3D sketches.",
    )


def _describe_sketch_entities(sketch: Any, is_3d: bool) -> list[dict[str, Any]]:
    coll = sketch.SketchEntities3D if is_3d else sketch.SketchEntities
    items: list[dict[str, Any]] = []
    for idx, ent in enumerate(iter_com_collection(coll), start=1):
        try:
            t_id = int(ent.Type)
        except Exception:
            t_id = 0
        type_name = _SKETCH_ENTITY_TYPE_NAMES.get(t_id, f"type_{t_id}")
        construction = False
        with contextlib.suppress(Exception):
            construction = bool(ent.Construction)

        start_mm = None
        end_mm = None
        center_mm = None
        point_mm = None
        radius_mm = None
        length_mm = None

        with contextlib.suppress(Exception):
            if t_id in _SKETCH_POINT_TYPES:
                point_mm = _point_to_mm_list(ent.Geometry)
            else:
                with contextlib.suppress(Exception):
                    sp = ent.StartSketchPoint
                    start_mm = _point_to_mm_list(sp.Geometry)
                with contextlib.suppress(Exception):
                    ep = ent.EndSketchPoint
                    end_mm = _point_to_mm_list(ep.Geometry)
                if start_mm is None:
                    with contextlib.suppress(Exception):
                        start_mm = _point_to_mm_list(ent.StartPoint)
                if end_mm is None:
                    with contextlib.suppress(Exception):
                        end_mm = _point_to_mm_list(ent.EndPoint)
                with contextlib.suppress(Exception):
                    cp = getattr(ent, "CenterSketchPoint", None)
                    if cp is not None:
                        center_mm = _point_to_mm_list(cp.Geometry)
                    else:
                        center_mm = _point_to_mm_list(ent.CenterPoint)
                with contextlib.suppress(Exception):
                    radius_mm = round(float(ent.Radius) * 10.0, 6)
                with contextlib.suppress(Exception):
                    length_mm = round(float(ent.Length) * 10.0, 6)

        items.append(
            {
                "index": idx,
                "type": type_name,
                "construction": construction,
                "start_mm": start_mm,
                "end_mm": end_mm,
                "center_mm": center_mm,
                "point_mm": point_mm,
                "radius_mm": radius_mm,
                "length_mm": length_mm,
            }
        )
    return items


def _sketch_summary(
    sketch: Any,
    is_3d: bool,
    *,
    action: str,
    created_entity_indices: list[list[int]] | None = None,
    created_constraints: list[str] | None = None,
    created_dimensions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    entities = _describe_sketch_entities(sketch, is_3d)
    profile_count = 0
    constraint_status = "unknown"
    if not is_3d:
        with contextlib.suppress(Exception):
            profile_count = int(sketch.Profiles.Count)
        with contextlib.suppress(Exception):
            constraint_status = CONSTRAINT_STATUS_NAMES.get(int(sketch.ConstraintStatus), "unknown")

    return {
        "action": action,
        "sketch_name": str(sketch.Name),
        "is_3d": is_3d,
        "constraint_status": constraint_status,
        "profile_count": profile_count,
        "entity_count": len(entities),
        "entities": entities,
        "created_entity_indices": created_entity_indices or [],
        "created_constraints": created_constraints or [],
        "created_dimensions": created_dimensions or [],
    }


def _pre_resolve_sketch_ref(sketch: Any, is_3d: bool, ref: dict[str, Any] | None) -> tuple[Any, str | None, int]:
    """Resolve the 1-based base SketchEntity COM object before batch mutations shift indices."""
    if ref is None:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "Missing sketch entity reference.",
        )
    coll = sketch.SketchEntities3D if is_3d else sketch.SketchEntities
    total = int(coll.Count)
    idx = int(ref["index"])
    if idx < 1 or idx > total:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"SketchEntity index {idx} out of range (1..{total}) in sketch '{sketch.Name}'.",
            details={"index": idx, "entity_count": total, "sketch_name": str(sketch.Name)},
        )
    return coll.Item(idx), ref.get("sub_point"), idx


def _materialize_sketch_ref(ent: Any, sub_point: str | None, idx: int) -> Any:
    if not sub_point:
        return ent

    if sub_point == "start":
        with contextlib.suppress(Exception):
            return ent.StartSketchPoint
        with contextlib.suppress(Exception):
            return ent.FitPoint(1)
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Entity index {idx} does not expose a start point.",
        )
    if sub_point == "end":
        with contextlib.suppress(Exception):
            return ent.EndSketchPoint
        with contextlib.suppress(Exception):
            return ent.FitPoint(int(ent.FitPointCount))
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Entity index {idx} does not expose an end point.",
        )
    if sub_point == "center":
        with contextlib.suppress(Exception):
            return ent.CenterSketchPoint
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Entity index {idx} does not expose a center sketch point.",
        )
    if sub_point == "mid":
        # Some callers pass mid for midpoint constraint; return entity itself if no midpoint object
        return ent
    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported sub_point '{sub_point}'.",
    )


def _resolve_sketch_entity_ref(sketch: Any, is_3d: bool, ref: dict[str, Any] | None) -> Any:
    ent, sub_point, idx = _pre_resolve_sketch_ref(sketch, is_3d, ref)
    return _materialize_sketch_ref(ent, sub_point, idx)


def _is_point_entity(ent: Any) -> bool:
    try:
        return int(ent.Type) in _SKETCH_POINT_TYPES
    except Exception:
        return False


def _is_line_entity(ent: Any) -> bool:
    try:
        return int(ent.Type) in _SKETCH_LINE_TYPES
    except Exception:
        return False


def _refresh_sketch_profiles(sketch: Any) -> None:
    with contextlib.suppress(Exception):
        if int(sketch.Profiles.Count) == 0:
            sketch.Profiles.AddForSolid()


def _add_geometry_2d(app: Any, doc: Any, sketch: Any, entities: list[dict[str, Any]]) -> list[list[int]]:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)
    tg = app.TransientGeometry
    created_groups: list[list[int]] = []

    for spec in entities:
        etype = str(spec["type"])
        construction = bool(spec.get("construction", False))
        # Re-read SketchEntities directly each iteration (Inventor returns a snapshot enumerator)
        before = int(sketch.SketchEntities.Count)

        if etype == "line":
            p1 = _pt2d(tg, uom, doc_units, spec.get("start_mm"), "start_mm")
            p2 = _pt2d(tg, uom, doc_units, spec.get("end_mm"), "end_mm")
            line = sketch.SketchLines.AddByTwoPoints(p1, p2)
            if construction:
                line.Construction = True

        elif etype == "rectangle":
            p1 = _pt2d(tg, uom, doc_units, spec.get("p1_mm") or spec.get("start_mm"), "p1_mm")
            p2 = _pt2d(tg, uom, doc_units, spec.get("p2_mm") or spec.get("end_mm"), "p2_mm")
            rect_lines = sketch.SketchLines.AddAsTwoPointRectangle(p1, p2)
            if construction:
                for rl in iter_com_collection(rect_lines):
                    with contextlib.suppress(Exception):
                        rl.Construction = True

        elif etype == "circle":
            center = _pt2d(tg, uom, doc_units, spec.get("center_mm") or [0.0, 0.0], "center_mm")
            if spec.get("radius_mm") is not None:
                r_cm = parse_length_cm(uom, spec["radius_mm"], doc_units, positive=True, name="radius_mm")
            elif spec.get("diameter_mm") is not None:
                r_cm = parse_length_cm(uom, spec["diameter_mm"], doc_units, positive=True, name="diameter_mm") * 0.5
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "circle requires radius_mm or diameter_mm.",
                )
            circ = sketch.SketchCircles.AddByCenterRadius(center, r_cm)
            if construction:
                circ.Construction = True

        elif etype == "arc_center":
            c_raw = spec.get("center_mm")
            s_raw = spec.get("start_mm")
            center = _pt2d(tg, uom, doc_units, c_raw, "center_mm")
            start = _pt2d(tg, uom, doc_units, s_raw, "start_mm")
            dx = float(start.X) - float(center.X)
            dy = float(start.Y) - float(center.Y)
            radius_cm = math.hypot(dx, dy)
            if radius_cm <= 1e-9:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "arc_center start_mm cannot coincide with center_mm.",
                )
            start_angle = math.atan2(dy, dx)
            sweep_rad = parse_angle_rad(uom, spec.get("sweep_deg"), "deg", name="sweep_deg")
            if not bool(spec.get("counter_clockwise", True)) and sweep_rad > 0:
                sweep_rad = -sweep_rad
            arc = sketch.SketchArcs.AddByCenterStartSweepAngle(center, radius_cm, start_angle, sweep_rad)
            if construction:
                arc.Construction = True

        elif etype == "arc_three_point":
            p_start = _pt2d(tg, uom, doc_units, spec.get("start_mm"), "start_mm")
            p_mid = _pt2d(tg, uom, doc_units, spec.get("mid_mm"), "mid_mm")
            p_end = _pt2d(tg, uom, doc_units, spec.get("end_mm"), "end_mm")
            arc = sketch.SketchArcs.AddByThreePoints(p_start, p_mid, p_end)
            if construction:
                arc.Construction = True

        elif etype == "spline":
            pts_raw = spec.get("points_mm") or []
            if len(pts_raw) < 2:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "spline requires at least 2 points in points_mm.",
                )
            pts_coll = app.TransientObjects.CreateObjectCollection()
            for i, pt_raw in enumerate(pts_raw):
                pts_coll.Add(_pt2d(tg, uom, doc_units, pt_raw, f"points_mm[{i}]"))
            sp = sketch.SketchSplines.Add(pts_coll)
            if construction:
                sp.Construction = True

        elif etype == "polygon":
            c_raw = spec.get("center_mm") or [0.0, 0.0]
            center = _pt2d(tg, uom, doc_units, c_raw, "center_mm")
            r_val = spec.get("circumradius_mm") if spec.get("circumradius_mm") is not None else spec.get("radius_mm")
            r_cm = parse_length_cm(uom, r_val, doc_units, positive=True, name="circumradius_mm")
            sides = int(spec.get("sides") or 6)
            inscribed = bool(spec.get("inscribed", True))
            circum_pt = tg.CreatePoint2d(float(center.X) + r_cm, float(center.Y))
            poly = sketch.SketchLines.AddAsPolygon(sides, center, circum_pt, inscribed)
            if construction:
                for pl in iter_com_collection(poly):
                    with contextlib.suppress(Exception):
                        pl.Construction = True

        elif etype == "slot":
            p1 = _pt2d(tg, uom, doc_units, spec.get("p1_mm") or spec.get("start_mm"), "p1_mm")
            p2 = _pt2d(tg, uom, doc_units, spec.get("p2_mm") or spec.get("end_mm"), "p2_mm")
            w_cm = parse_length_cm(uom, spec.get("width_mm"), doc_units, positive=True, name="width_mm")
            slot_ents = sketch.AddStraightSlotByCenterToCenter(p1, p2, w_cm)
            if construction and slot_ents is not None:
                for se in iter_com_collection(slot_ents):
                    with contextlib.suppress(Exception):
                        se.Construction = True

        elif etype == "point":
            p = _pt2d(tg, uom, doc_units, spec.get("point_mm") or spec.get("start_mm"), "point_mm")
            pt_obj = sketch.SketchPoints.Add(p, False)
            if construction:
                with contextlib.suppress(Exception):
                    pt_obj.Construction = True

        elif etype == "project_entity":
            target = spec.get("target")
            if not target:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "project_entity requires 'target' EntitySelector.",
                )
            native = resolve_entity_selector(doc, target, wrap_drawing_intent=False)
            proj = sketch.AddByProjectingEntity(native)
            if construction and proj is not None:
                with contextlib.suppress(Exception):
                    proj.Construction = True

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Entity type '{etype}' is not supported on a 2D PlanarSketch.",
            )

        after = int(sketch.SketchEntities.Count)
        created_groups.append(list(range(before + 1, after + 1)))

    _refresh_sketch_profiles(sketch)
    return created_groups


def _add_geometry_3d(app: Any, doc: Any, sketch3d: Any, entities: list[dict[str, Any]]) -> list[list[int]]:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)
    tg = app.TransientGeometry
    created_groups: list[list[int]] = []

    for spec in entities:
        etype = str(spec["type"])
        construction = bool(spec.get("construction", False))
        # Re-read SketchEntities3D directly each iteration (Inventor returns a snapshot enumerator)
        before = int(sketch3d.SketchEntities3D.Count)

        if etype in ("line_3d", "line"):
            p1 = _pt3d(tg, uom, doc_units, spec.get("start_mm"), "start_mm")
            p2 = _pt3d(tg, uom, doc_units, spec.get("end_mm"), "end_mm")
            line = sketch3d.SketchLines3D.AddByTwoPoints(p1, p2)
            if construction:
                line.Construction = True

        elif etype in ("spline_3d", "spline"):
            pts_raw = spec.get("points_mm") or []
            if len(pts_raw) < 2:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "spline_3d requires at least 2 points in points_mm.",
                )
            pts_coll = app.TransientObjects.CreateObjectCollection()
            for i, pt_raw in enumerate(pts_raw):
                pts_coll.Add(_pt3d(tg, uom, doc_units, pt_raw, f"points_mm[{i}]"))
            sp = sketch3d.SketchSplines3D.Add(pts_coll)
            if construction:
                sp.Construction = True

        elif etype in ("point_3d", "point"):
            p = _pt3d(tg, uom, doc_units, spec.get("point_mm") or spec.get("start_mm"), "point_mm")
            pt_obj = sketch3d.SketchPoints3D.Add(p, False)
            if construction:
                with contextlib.suppress(Exception):
                    pt_obj.Construction = True

        elif etype == "helical_curve":
            shape_key = str(spec.get("shape_type", "pitch_and_revolution")).strip().lower()
            if shape_key not in _HELICAL_SHAPE_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported helical_curve shape_type '{shape_key}'.",
                )
            axis_start = _pt3d(tg, uom, doc_units, spec.get("axis_start_mm") or [0.0, 0.0, 0.0], "axis_start_mm")
            axis_end = _pt3d(tg, uom, doc_units, spec.get("axis_end_mm") or [0.0, 0.0, 10.0], "axis_end_mm")
            dia_cm = parse_length_cm(uom, spec.get("diameter_mm"), doc_units, positive=True, name="diameter_mm")
            default_start = [
                float(axis_start.X) * 10.0 + (dia_cm * 5.0),
                float(axis_start.Y) * 10.0,
                float(axis_start.Z) * 10.0,
            ]
            curve_start = _pt3d(
                tg,
                uom,
                doc_units,
                spec.get("start_point_mm") or default_start,
                "start_point_mm",
            )
            pitch_cm = (
                parse_length_cm(uom, spec["pitch_mm"], doc_units, positive=True, name="pitch_mm")
                if spec.get("pitch_mm") is not None
                else 0.0
            )
            rev_count = float(spec["revolution_count"]) if spec.get("revolution_count") is not None else 0.0
            height_cm = (
                parse_length_cm(uom, spec["height_mm"], doc_units, positive=True, name="height_mm")
                if spec.get("height_mm") is not None
                else 0.0
            )
            helix_def = sketch3d.HelicalCurves.CreateConstantShapeDefinition(
                _HELICAL_SHAPE_MAP[shape_key],
                axis_start,
                axis_end,
                curve_start,
                dia_cm,
                pitch_cm,
                rev_count,
                height_cm,
            )
            helix_def.Clockwise = bool(spec.get("clockwise", True))
            helix = sketch3d.HelicalCurves.Add(helix_def)
            if construction:
                with contextlib.suppress(Exception):
                    helix.Construction = True

        elif etype in ("include_entity", "project_entity"):
            target = spec.get("target")
            if not target:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "include_entity requires 'target' EntitySelector.",
                )
            native = resolve_entity_selector(doc, target, wrap_drawing_intent=False)
            inc = sketch3d.Include(native)
            if construction and inc is not None:
                with contextlib.suppress(Exception):
                    inc.Construction = True

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Entity type '{etype}' is not supported on a 3D Sketch3D.",
            )

        after = int(sketch3d.SketchEntities3D.Count)
        created_groups.append(list(range(before + 1, after + 1)))

    return created_groups


def _transient_key(ent: Any) -> int | None:
    if ent is None:
        return None
    try:
        tk = getattr(ent, "TransientKey", None)
        return int(tk) if tk is not None else None
    except Exception:
        return None


def _resolve_point_redirect(
    ent: Any,
    sub_point: str | None,
    idx: int,
    pre_tk: int | None,
    point_redirects: dict[int, Any],
) -> Any:
    if sub_point is None and pre_tk is not None and pre_tk in point_redirects:
        return point_redirects[pre_tk]
    mat = _materialize_sketch_ref(ent, sub_point, idx)
    tk = _transient_key(mat)
    if tk is not None and tk in point_redirects:
        return point_redirects[tk]
    return mat


def _add_constraints_2d(app: Any, doc: Any, sketch: Any, constraints: list[dict[str, Any]]) -> list[str]:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)
    tg = app.TransientGeometry
    gc = sketch.GeometricConstraints

    # Pre-resolve all base entity COM references before applying any constraints,
    # because SketchPoint.Merge shifts 1-based SketchEntities indices and absorbs points.
    resolved_specs: list[
        tuple[
            dict[str, Any],
            tuple[Any, str | None, int, int | None],
            tuple[Any, str | None, int, int | None] | None,
            tuple[Any, str | None, int, int | None] | None,
        ]
    ] = []
    for spec in constraints:
        r1 = _pre_resolve_sketch_ref(sketch, False, spec.get("entity_one"))
        r2 = _pre_resolve_sketch_ref(sketch, False, spec.get("entity_two")) if spec.get("entity_two") else None
        rs = _pre_resolve_sketch_ref(sketch, False, spec.get("symmetry_axis")) if spec.get("symmetry_axis") else None
        resolved_specs.append(
            (
                spec,
                (*r1, _transient_key(r1[0]) if r1[1] is None else None),
                (*r2, _transient_key(r2[0]) if r2[1] is None else None) if r2 is not None else None,
                (*rs, _transient_key(rs[0]) if rs[1] is None else None) if rs is not None else None,
            )
        )

    created: list[str] = []
    point_redirects: dict[int, Any] = {}

    for spec, r1, r2, rs in resolved_specs:
        ctype = str(spec["type"])
        e1 = _resolve_point_redirect(*r1, point_redirects)
        e2 = _resolve_point_redirect(*r2, point_redirects) if r2 is not None else None

        if ctype == "coincident":
            if e2 is not None and _is_point_entity(e1) and _is_point_entity(e2):
                k1 = _transient_key(e1)
                k2 = _transient_key(e2)
                if not ((k1 is not None and k1 == k2) or e1 is e2):
                    if k2 is not None:
                        for rk, rv in list(point_redirects.items()):
                            if rv is e2 or _transient_key(rv) == k2:
                                point_redirects[rk] = e1
                        point_redirects[k2] = e1
                    e1.Merge(e2)
            else:
                gc.AddCoincident(e1, e2)
        elif ctype == "collinear":
            gc.AddCollinear(e1, e2)
        elif ctype == "concentric":
            gc.AddConcentric(e1, e2)
        elif ctype == "equal_length":
            gc.AddEqualLength(e1, e2)
        elif ctype == "equal_radius":
            gc.AddEqualRadius(e1, e2)
        elif ctype == "equal":
            if _is_line_entity(e1) and _is_line_entity(e2):
                gc.AddEqualLength(e1, e2)
            else:
                gc.AddEqualRadius(e1, e2)
        elif ctype == "ground":
            gc.AddGround(e1)
        elif ctype == "horizontal":
            if e2 is not None:
                gc.AddHorizontalAlign(e1, e2)
            else:
                gc.AddHorizontal(e1)
        elif ctype == "vertical":
            if e2 is not None:
                gc.AddVerticalAlign(e1, e2)
            else:
                gc.AddVertical(e1)
        elif ctype == "midpoint":
            if _is_point_entity(e2) and not _is_point_entity(e1):
                gc.AddMidpoint(e2, e1)
            else:
                gc.AddMidpoint(e1, e2)
        elif ctype == "parallel":
            gc.AddParallel(e1, e2)
        elif ctype == "perpendicular":
            gc.AddPerpendicular(e1, e2)
        elif ctype == "smooth":
            if spec.get("proximity_point_mm"):
                gc.AddSmooth(e1, e2, _pt2d(tg, uom, doc_units, spec["proximity_point_mm"], "proximity_point_mm"))
            else:
                gc.AddSmooth(e1, e2)
        elif ctype == "symmetry":
            sym_axis = _resolve_point_redirect(*rs, point_redirects) if rs is not None else None
            gc.AddSymmetry(e1, e2, sym_axis)
        elif ctype == "tangent":
            if spec.get("proximity_point_mm"):
                gc.AddTangent(e1, e2, _pt2d(tg, uom, doc_units, spec["proximity_point_mm"], "proximity_point_mm"))
            else:
                gc.AddTangent(e1, e2)
        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported 2D constraint type '{ctype}'.",
            )
        created.append(ctype)

    sketch.Solve()
    _refresh_sketch_profiles(sketch)
    return created


def _add_constraints_3d(app: Any, doc: Any, sketch3d: Any, constraints: list[dict[str, Any]]) -> list[str]:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)
    tg = app.TransientGeometry
    gc = sketch3d.GeometricConstraints3D

    # Pre-resolve all base entity COM references before applying any constraints.
    resolved_specs: list[tuple[dict[str, Any], tuple[Any, str | None, int], tuple[Any, str | None, int] | None]] = []
    for spec in constraints:
        r1 = _pre_resolve_sketch_ref(sketch3d, True, spec.get("entity_one"))
        r2 = _pre_resolve_sketch_ref(sketch3d, True, spec.get("entity_two")) if spec.get("entity_two") else None
        resolved_specs.append((spec, r1, r2))

    created: list[str] = []

    for spec, r1, r2 in resolved_specs:
        ctype = str(spec["type"])
        e1 = _materialize_sketch_ref(*r1)
        e2 = _materialize_sketch_ref(*r2) if r2 is not None else None

        if ctype == "coincident":
            gc.AddCoincident(e1, e2)
        elif ctype == "collinear":
            gc.AddCollinear(e1, e2)
        elif ctype == "parallel":
            gc.AddParallel(e1, e2)
        elif ctype == "perpendicular":
            gc.AddPerpendicular(e1, e2)
        elif ctype == "tangent":
            if spec.get("proximity_point_mm"):
                gc.AddTangent(e1, e2, _pt3d(tg, uom, doc_units, spec["proximity_point_mm"], "proximity_point_mm"))
            else:
                gc.AddTangent(e1, e2)
        elif ctype == "ground":
            gc.AddGround(e1)
        elif ctype in ("equal", "equal_length", "equal_radius"):
            gc.AddEqual(e1, e2)
        elif ctype == "midpoint":
            if _is_point_entity(e2) and not _is_point_entity(e1):
                gc.AddMidpoint(e2, e1)
            else:
                gc.AddMidpoint(e1, e2)
        elif ctype == "smooth":
            if spec.get("proximity_point_mm"):
                gc.AddSmooth(e1, e2, _pt3d(tg, uom, doc_units, spec["proximity_point_mm"], "proximity_point_mm"))
            else:
                gc.AddSmooth(e1, e2)
        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Constraint type '{ctype}' is not supported on a 3D Sketch3D.",
            )
        created.append(ctype)

    with contextlib.suppress(Exception):
        sketch3d.Solve()
    return created


def _apply_dim_parameter(uom: Any, dim: Any, spec: dict[str, Any], *, is_angle: bool) -> dict[str, Any]:
    param = dim.Parameter
    if spec.get("parameter_name"):
        param.Name = str(spec["parameter_name"]).strip()
    val_or_expr = spec.get("value_or_expression")
    if val_or_expr is not None:
        if isinstance(val_or_expr, (int, float)) and not isinstance(val_or_expr, bool):
            unit_suffix = "deg" if is_angle else "mm"
            expr = f"{val_or_expr} {unit_suffix}"
        else:
            expr = str(val_or_expr).strip()
        try:
            param.Expression = expr
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Failed to set dimension expression '{expr}': {exc}",
            ) from exc

    p_expr = str(param.Expression)
    p_units = str(getattr(param, "Units", "") or "")
    p_val = convert_parameter_value_to_units(uom, param.Value, p_expr, p_units)
    return {
        "type": str(spec["type"]),
        "parameter_name": str(param.Name),
        "expression": p_expr,
        "value": p_val,
        "units": p_units,
        "driven": bool(spec.get("driven", False)),
    }


def _add_dimensions_2d(app: Any, doc: Any, sketch: Any, dimensions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)
    tg = app.TransientGeometry
    dc = sketch.DimensionConstraints
    created: list[dict[str, Any]] = []

    for i, spec in enumerate(dimensions):
        dtype = str(spec["type"])
        e1 = _resolve_sketch_entity_ref(sketch, False, spec.get("entity_one"))
        e2 = _resolve_sketch_entity_ref(sketch, False, spec.get("entity_two")) if spec.get("entity_two") else None
        e3 = _resolve_sketch_entity_ref(sketch, False, spec.get("entity_three")) if spec.get("entity_three") else None
        driven = bool(spec.get("driven", False))
        text_pt = (
            _pt2d(tg, uom, doc_units, spec["text_pos_mm"], "text_pos_mm")
            if spec.get("text_pos_mm") is not None
            else tg.CreatePoint2d(1.0 + i * 0.5, 1.0 + i * 0.5)
        )

        is_angle = False
        if dtype == "two_point_distance":
            orient_key = str(spec.get("orientation", "aligned")).strip().lower()
            if orient_key not in _DIM_ORIENTATION_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported dimension orientation '{orient_key}'.",
                )
            if e2 is None and _is_line_entity(e1):
                p1 = e1.StartSketchPoint
                p2 = e1.EndSketchPoint
            else:
                p1, p2 = e1, e2
            dim = dc.AddTwoPointDistance(p1, p2, _DIM_ORIENTATION_MAP[orient_key], text_pt, driven)
        elif dtype == "diameter":
            dim = dc.AddDiameter(e1, text_pt, driven)
        elif dtype == "radius":
            dim = dc.AddRadius(e1, text_pt, driven)
        elif dtype == "two_line_angle":
            is_angle = True
            dim = dc.AddTwoLineAngle(e1, e2, text_pt, driven)
        elif dtype == "three_point_angle":
            is_angle = True
            dim = dc.AddThreePointAngle(e1, e2, e3, text_pt, driven)
        elif dtype == "arc_length":
            dim = dc.AddArcLength(e1, text_pt, driven)
        elif dtype == "offset":
            dim = dc.AddOffset(e1, e2, text_pt, bool(spec.get("linear_diameter", False)), driven)
        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Dimension type '{dtype}' is not supported on a 2D PlanarSketch.",
            )

        created.append(_apply_dim_parameter(uom, dim, spec, is_angle=is_angle))

    sketch.Solve()
    _refresh_sketch_profiles(sketch)
    return created


def _add_dimensions_3d(app: Any, doc: Any, sketch3d: Any, dimensions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    uom = doc.UnitsOfMeasure
    doc_units = get_doc_units_str(doc)
    tg = app.TransientGeometry
    dc = sketch3d.DimensionConstraints3D
    created: list[dict[str, Any]] = []

    for i, spec in enumerate(dimensions):
        dtype = str(spec["type"])
        e1 = _resolve_sketch_entity_ref(sketch3d, True, spec.get("entity_one"))
        e2 = _resolve_sketch_entity_ref(sketch3d, True, spec.get("entity_two")) if spec.get("entity_two") else None
        driven = bool(spec.get("driven", False))
        text_pt = (
            _pt3d(tg, uom, doc_units, spec["text_pos_mm"], "text_pos_mm")
            if spec.get("text_pos_mm") is not None
            else tg.CreatePoint(1.0 + i * 0.5, 1.0 + i * 0.5, 1.0)
        )

        is_angle = False
        if dtype in ("point_distance", "two_point_distance"):
            dim = dc.AddTwoPointDistance(e1, e2, text_pt, driven)
        elif dtype == "line_length":
            dim = dc.AddLineLength(e1, text_pt, driven)
        elif dtype == "two_line_angle":
            is_angle = True
            dim = dc.AddTwoLineAngle(e1, e2, text_pt, driven)
        elif dtype == "three_point_angle":
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "3D sketches do not support 'three_point_angle'; use 'two_line_angle', 'two_point_distance', 'line_length', or 'radius'.",
            )
        elif dtype == "radius":
            dim = dc.AddRadius(e1, text_pt, driven)
        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Dimension type '{dtype}' is not supported on a 3D Sketch3D.",
            )

        created.append(_apply_dim_parameter(uom, dim, spec, is_angle=is_angle))

    with contextlib.suppress(Exception):
        sketch3d.Solve()
    return created


def handle_manage_sketch(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_SKETCH``."""
    action = str(params["action"])
    sketch_name = params.get("sketch_name")
    plane_or_face = params.get("plane_or_face")
    entities = list(params.get("entities") or [])
    constraints = list(params.get("constraints") or [])
    dimensions = list(params.get("dimensions") or [])

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action == "solve_and_inspect":
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
            comp_def = doc.ComponentDefinition
            sketch, is_3d = _resolve_target_sketch(comp_def, sketch_name)
            with contextlib.suppress(Exception):
                sketch.Solve()
            summary = _sketch_summary(sketch, is_3d, action="solve_and_inspect")
            return {
                **summary,
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
        comp_def = doc.ComponentDefinition

        if action == "create_2d":
            plane_spec = plane_or_face if plane_or_face is not None else "XY"
            planar = resolve_plane_or_axis(
                comp_def,
                plane_spec,
                allow_face=True,
                allow_axis=False,
                allow_edge=False,
                doc=doc,
            )
            sketch = comp_def.Sketches.Add(planar)
            if sketch_name:
                sketch.Name = str(sketch_name).strip()
            created_groups = _add_geometry_2d(app, doc, sketch, entities) if entities else []
            created_c = _add_constraints_2d(app, doc, sketch, constraints) if constraints else []
            created_d = _add_dimensions_2d(app, doc, sketch, dimensions) if dimensions else []
            doc.Update2(True)
            return _sketch_summary(
                sketch,
                False,
                action="create_2d",
                created_entity_indices=created_groups,
                created_constraints=created_c,
                created_dimensions=created_d,
            )

        if action == "create_3d":
            sketch3d = comp_def.Sketches3D.Add()
            if sketch_name:
                sketch3d.Name = str(sketch_name).strip()
            created_groups = _add_geometry_3d(app, doc, sketch3d, entities) if entities else []
            created_c = _add_constraints_3d(app, doc, sketch3d, constraints) if constraints else []
            created_d = _add_dimensions_3d(app, doc, sketch3d, dimensions) if dimensions else []
            doc.Update2(True)
            return _sketch_summary(
                sketch3d,
                True,
                action="create_3d",
                created_entity_indices=created_groups,
                created_constraints=created_c,
                created_dimensions=created_d,
            )

        sketch, is_3d = _resolve_target_sketch(comp_def, sketch_name)

        if action == "delete_sketch":
            deleted_name = str(sketch.Name)
            sketch.Delete()
            doc.Update2(True)
            return {
                "action": "delete_sketch",
                "sketch_name": deleted_name,
                "is_3d": is_3d,
                "constraint_status": "unknown",
                "profile_count": 0,
                "entity_count": 0,
                "entities": [],
                "created_entity_indices": [],
                "created_constraints": [],
                "created_dimensions": [],
            }

        if action == "add_geometry":
            if not entities:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "add_geometry requires a non-empty 'entities' list.",
                )
            created_groups = (
                _add_geometry_3d(app, doc, sketch, entities)
                if is_3d
                else _add_geometry_2d(app, doc, sketch, entities)
            )
            doc.Update2(True)
            return _sketch_summary(
                sketch,
                is_3d,
                action="add_geometry",
                created_entity_indices=created_groups,
            )

        if action == "add_constraints":
            if not constraints:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "add_constraints requires a non-empty 'constraints' list.",
                )
            created_c = (
                _add_constraints_3d(app, doc, sketch, constraints)
                if is_3d
                else _add_constraints_2d(app, doc, sketch, constraints)
            )
            doc.Update2(True)
            return _sketch_summary(
                sketch,
                is_3d,
                action="add_constraints",
                created_constraints=created_c,
            )

        if action == "add_dimensions":
            if not dimensions:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "add_dimensions requires a non-empty 'dimensions' list.",
                )
            created_d = (
                _add_dimensions_3d(app, doc, sketch, dimensions)
                if is_3d
                else _add_dimensions_2d(app, doc, sketch, dimensions)
            )
            doc.Update2(True)
            return _sketch_summary(
                sketch,
                is_3d,
                action="add_dimensions",
                created_dimensions=created_d,
            )

        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported manage_sketch action '{action}'.",
        )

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
    BridgeAction.MANAGE_SKETCH: handle_manage_sketch,
}
