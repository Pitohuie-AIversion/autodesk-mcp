"""R2 topology, work geometry, and full 3D part modeling handlers (M1)."""

from __future__ import annotations

import contextlib
import math
from typing import Any, Callable

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    compute_mass_properties_dict,
    execute_cow_mutation,
    feature_health_name,
    get_doc_units_str,
    get_unhealthy_features,
    iter_com_collection,
    open_target_document,
    parse_angle_rad,
    parse_length_cm,
    require_doc_type,
)
from inventor_mcp.bridge.handlers.selectors import (
    get_edge_info,
    get_face_info,
    resolve_entity_selector,
    resolve_occurrence,
    resolve_plane_or_axis,
)
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    CURVE_TYPE_NAMES,
    DocumentTypeEnum,
    PartFeatureExtentDirectionEnum,
    PartFeatureOperationEnum,
    PatternSpacingTypeEnum,
    ShellDirectionEnum,
    SurfaceTypeEnum,
)
from inventor_mcp.schemas import EntitySelector, ErrorCode

HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

# Verified RxInventor.tlb enum values
_SWEEP_PATH_TYPE = 104449  # SweepTypeEnum.kPathSweepType
_SWEEP_PATH_GUIDE_RAIL_TYPE = 104450  # SweepTypeEnum.kPathAndGuidRailSweepType
_PATTERN_IDENTICAL_COMPUTE = 47361  # PatternComputeTypeEnum.kIdenticalCompute

_BOOLEAN_MAP: dict[str, int] = {
    "join": int(PartFeatureOperationEnum.kJoinOperation),
    "cut": int(PartFeatureOperationEnum.kCutOperation),
    "intersect": int(PartFeatureOperationEnum.kIntersectOperation),
    "new_body": int(PartFeatureOperationEnum.kNewBodyOperation),
}

_DIRECTION_MAP: dict[str, int] = {
    "positive": int(PartFeatureExtentDirectionEnum.kPositiveExtentDirection),
    "negative": int(PartFeatureExtentDirectionEnum.kNegativeExtentDirection),
    "symmetric": int(PartFeatureExtentDirectionEnum.kSymmetricExtentDirection),
}

_SHELL_DIR_MAP: dict[str, int] = {
    "inside": int(ShellDirectionEnum.kInsideShellDirection),
    "outside": int(ShellDirectionEnum.kOutsideShellDirection),
    "both": int(ShellDirectionEnum.kBothSidesShellDirection),
}

_SWEEP_ORIENT_MAP: dict[str, int] = {
    "path_normal": 59649,  # SweepProfileOrientationEnum.kNormalToPath
    "parallel": 59650,  # SweepProfileOrientationEnum.kParallelToOriginalProfile
}

# ObjectTypeEnum point/curve values used for disambiguation
_POINT_OBJ_TYPES: frozenset[int] = frozenset(
    {
        83893504,  # kWorkPointObject
        83893664,  # kWorkPointProxyObject
        83896576,  # kSketchPointObject
        83937792,  # kSketchPoint3DObject
    }
)


def _vec_matches(
    cand: list[float] | None,
    target: list[float],
    tol_deg: float,
    *,
    antiparallel: bool = False,
) -> bool:
    if cand is None or len(target) != 3:
        return False
    tmag = math.sqrt(sum(float(c) * float(c) for c in target))
    if tmag <= 1e-12:
        return False
    tn = [float(c) / tmag for c in target]
    dot = sum(cand[i] * tn[i] for i in range(3))
    if antiparallel:
        dot = abs(dot)
    dot = max(-1.0, min(1.0, dot))
    return math.degrees(math.acos(dot)) <= tol_deg


def _dist3(p1: list[float] | None, p2: list[float]) -> float:
    if p1 is None or len(p1) != 3 or len(p2) != 3:
        return float("inf")
    return math.sqrt(sum((float(p1[i]) - float(p2[i])) ** 2 for i in range(3)))


def _point_in_bbox(
    pt: list[float] | None,
    bmin: list[float] | None,
    bmax: list[float] | None,
) -> bool:
    if pt is None:
        return False
    if bmin is not None:
        for i in range(3):
            if pt[i] < float(bmin[i]) - 1e-6:
                return False
    if bmax is not None:
        for i in range(3):
            if pt[i] > float(bmax[i]) + 1e-6:
                return False
    return True


# ---------------------------------------------------------------------------
# Tool 19: query_topology
# ---------------------------------------------------------------------------


def handle_query_topology(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.QUERY_TOPOLOGY`` (read-only)."""
    target = str(params.get("target", "faces"))
    occurrence_name = params.get("occurrence_name")
    body_index_filter = params.get("body_index")
    geometry_type = params.get("geometry_type")
    normal = params.get("normal")
    normal_tol = float(params.get("normal_tolerance_deg", 5.0))
    match_antiparallel = bool(params.get("match_antiparallel", False))
    near_point_mm = params.get("near_point_mm")
    max_distance_mm = params.get("max_distance_mm")
    bbox_min_mm = params.get("bbox_min_mm")
    bbox_max_mm = params.get("bbox_max_mm")
    min_area_mm2 = params.get("min_area_mm2")
    max_area_mm2 = params.get("max_area_mm2")
    min_length_mm = params.get("min_length_mm")
    max_length_mm = params.get("max_length_mm")
    convexity_filter = str(params.get("convexity", "all"))
    adj_face_index = params.get("adjacent_to_face_index")
    max_results = int(params.get("max_results", 100))
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")

    with open_target_document(
        ctx,
        file_path,
        doc_name,
        read_only_open=True,
        verify_sha256_unchanged=True,
    ) as (doc, _opened_temp):
        doc_type = int(doc.DocumentType)
        require_doc_type(
            doc,
            (int(DocumentTypeEnum.kPartDocumentObject), int(DocumentTypeEnum.kAssemblyDocumentObject)),
            "part or assembly",
        )
        display_name = str(doc.DisplayName)
        target_doc = doc
        comp_def = doc.ComponentDefinition

        if doc_type == int(DocumentTypeEnum.kAssemblyDocumentObject):
            if not occurrence_name:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "query_topology on an Assembly (.iam) requires 'occurrence_name'.",
                )
            occ = resolve_occurrence(comp_def, occurrence_name)
            comp_def = occ.Definition
            target_doc = comp_def.Document
            if int(target_doc.DocumentType) != int(DocumentTypeEnum.kPartDocumentObject):
                raise InventorHandlerError(
                    ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
                    f"Occurrence '{occurrence_name}' is not a Part document.",
                )

        bodies_count = int(comp_def.SurfaceBodies.Count)
        if body_index_filter is not None:
            bidx = int(body_index_filter)
            if bidx < 1 or bidx > bodies_count:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"body_index {bidx} out of range (1..{bodies_count}).",
                )
            body_indices = [bidx]
        else:
            body_indices = list(range(1, bodies_count + 1))

        total_scanned = 0
        matched: list[tuple[float, int, int, dict[str, Any]]] = []

        if target == "bodies":
            for b_idx in body_indices:
                total_scanned += 1
                body = comp_def.SurfaceBodies.Item(b_idx)
                area_mm2 = 0.0
                for f in iter_com_collection(body.Faces):
                    with contextlib.suppress(Exception):
                        area_mm2 += float(f.Evaluator.Area) * 100.0
                vol_mm3 = None
                with contextlib.suppress(Exception):
                    vol_mm3 = round(float(body.Volume(0.001)) * 1000.0, 6)
                bbox = None
                centroid_mm = None
                with contextlib.suppress(Exception):
                    rb = body.RangeBox
                    mn, mx = rb.MinPoint, rb.MaxPoint
                    min_xyz = [round(float(mn.X) * 10.0, 6), round(float(mn.Y) * 10.0, 6), round(float(mn.Z) * 10.0, 6)]
                    max_xyz = [round(float(mx.X) * 10.0, 6), round(float(mx.Y) * 10.0, 6), round(float(mx.Z) * 10.0, 6)]
                    bbox = {
                        "min_xyz": min_xyz,
                        "max_xyz": max_xyz,
                        "size_xyz": [round(max_xyz[i] - min_xyz[i], 6) for i in range(3)],
                    }
                    centroid_mm = [round((min_xyz[i] + max_xyz[i]) * 0.5, 6) for i in range(3)]
                dist = _dist3(centroid_mm, near_point_mm) if near_point_mm is not None else 0.0
                if max_distance_mm is not None and dist > float(max_distance_mm):
                    continue
                if (bbox_min_mm is not None or bbox_max_mm is not None) and not _point_in_bbox(centroid_mm, bbox_min_mm, bbox_max_mm):
                    continue
                sel = EntitySelector(
                    kind="face",
                    body_index=b_idx,
                    index=1 if int(body.Faces.Count) > 0 else None,
                    occurrence_name=occurrence_name,
                ).model_dump(mode="json")
                item = {
                    "index": b_idx,
                    "body_index": b_idx,
                    "geometry_type": "solid_body",
                    "area_mm2": round(area_mm2, 6),
                    "volume_mm3": vol_mm3,
                    "centroid_mm": centroid_mm,
                    "face_count": int(body.Faces.Count),
                    "edge_count": int(body.Edges.Count),
                    "bounding_box_mm": bbox,
                    "occurrence_name": occurrence_name,
                    "selector": sel,
                }
                matched.append((dist, b_idx, b_idx, item))

        elif target == "faces":
            gfilter = geometry_type.strip().lower() if geometry_type else None
            for b_idx in body_indices:
                body = comp_def.SurfaceBodies.Item(b_idx)
                for f_idx, face in enumerate(iter_com_collection(body.Faces), start=1):
                    total_scanned += 1
                    info = get_face_info(target_doc, face, index=f_idx, body_index=b_idx)
                    if gfilter and info["geometry_type"] != gfilter:
                        continue
                    area = info["area_mm2"] or 0.0
                    if min_area_mm2 is not None and area < float(min_area_mm2):
                        continue
                    if max_area_mm2 is not None and area > float(max_area_mm2):
                        continue
                    if normal is not None:
                        vec = info["normal"] if info["normal"] is not None else info["axis"]
                        if not _vec_matches(vec, normal, normal_tol, antiparallel=match_antiparallel):
                            continue
                    if (bbox_min_mm is not None or bbox_max_mm is not None) and not _point_in_bbox(info["centroid_mm"], bbox_min_mm, bbox_max_mm):
                        continue
                    dist = _dist3(info["centroid_mm"], near_point_mm) if near_point_mm is not None else 0.0
                    if max_distance_mm is not None and dist > float(max_distance_mm):
                        continue
                    sel = EntitySelector(
                        kind="face",
                        index=f_idx,
                        body_index=b_idx,
                        transient_key=info["transient_key"],
                        reference_key=info["reference_key"],
                        occurrence_name=occurrence_name,
                    ).model_dump(mode="json")
                    info["occurrence_name"] = occurrence_name
                    info["selector"] = sel
                    matched.append((dist, b_idx, f_idx, info))

        elif target == "edges":
            gfilter = geometry_type.strip().lower() if geometry_type else None
            for b_idx in body_indices:
                body = comp_def.SurfaceBodies.Item(b_idx)
                convex_tkeys: set[int] = set()
                concave_tkeys: set[int] = set()
                with contextlib.suppress(Exception):
                    for ce in iter_com_collection(body.ConvexEdges):
                        convex_tkeys.add(int(ce.TransientKey))
                with contextlib.suppress(Exception):
                    for ce in iter_com_collection(body.ConcaveEdges):
                        concave_tkeys.add(int(ce.TransientKey))

                adj_tkeys: set[int] | None = None
                if adj_face_index is not None:
                    fcount = int(body.Faces.Count)
                    if adj_face_index < 1 or adj_face_index > fcount:
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            f"adjacent_to_face_index {adj_face_index} out of range (1..{fcount}) on body {b_idx}.",
                        )
                    adj_tkeys = {
                        int(e.TransientKey)
                        for e in iter_com_collection(body.Faces.Item(int(adj_face_index)).Edges)
                    }

                for e_idx, edge in enumerate(iter_com_collection(body.Edges), start=1):
                    total_scanned += 1
                    info = get_edge_info(target_doc, edge, index=e_idx, body_index=b_idx)
                    tk = info["transient_key"]
                    if adj_tkeys is not None and (tk is None or tk not in adj_tkeys):
                        continue
                    conv_str = (
                        "convex"
                        if tk in convex_tkeys
                        else ("concave" if tk in concave_tkeys else "smooth")
                    )
                    if convexity_filter != "all" and conv_str != convexity_filter:
                        continue
                    if gfilter and info["geometry_type"] != gfilter:
                        continue
                    elen = info["length_mm"] or 0.0
                    if min_length_mm is not None and elen < float(min_length_mm):
                        continue
                    if max_length_mm is not None and elen > float(max_length_mm):
                        continue
                    if normal is not None and not _vec_matches(
                        info["axis"], normal, normal_tol, antiparallel=True
                    ):
                        continue
                    if (bbox_min_mm is not None or bbox_max_mm is not None) and not _point_in_bbox(info["midpoint_mm"], bbox_min_mm, bbox_max_mm):
                        continue
                    dist = _dist3(info["midpoint_mm"], near_point_mm) if near_point_mm is not None else 0.0
                    if max_distance_mm is not None and dist > float(max_distance_mm):
                        continue
                    sel = EntitySelector(
                        kind="edge",
                        index=e_idx,
                        body_index=b_idx,
                        transient_key=tk,
                        reference_key=info["reference_key"],
                        occurrence_name=occurrence_name,
                    ).model_dump(mode="json")
                    info["convexity"] = conv_str
                    info["occurrence_name"] = occurrence_name
                    info["selector"] = sel
                    matched.append((dist, b_idx, e_idx, info))

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported query_topology target '{target}'.",
            )

        if near_point_mm is not None:
            matched.sort(key=lambda item: (item[0], item[1], item[2]))
        else:
            matched.sort(key=lambda item: (item[1], item[2]))

        total_matched = len(matched)
        truncated = total_matched > max_results
        items = [m[3] for m in matched[:max_results]]

        return {
            "display_name": display_name,
            "target": target,
            "total_scanned": total_scanned,
            "matched_count": total_matched,
            "truncated": truncated,
            "items": items,
            "worker_status": ctx.worker_status_dict(),
        }


# ---------------------------------------------------------------------------
# Tool 21: manage_work_geometry
# ---------------------------------------------------------------------------


def _list_work_geometry(comp_def: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    planes: list[dict[str, Any]] = []
    axes: list[dict[str, Any]] = []
    points: list[dict[str, Any]] = []

    for idx, wp in enumerate(iter_com_collection(comp_def.WorkPlanes), start=1):
        pt_mm = None
        norm = None
        with contextlib.suppress(Exception):
            pl = wp.Plane
            rp = pl.RootPoint
            pt_mm = [round(float(rp.X) * 10.0, 6), round(float(rp.Y) * 10.0, 6), round(float(rp.Z) * 10.0, 6)]
            nv = pl.Normal
            norm = [round(float(nv.X), 6), round(float(nv.Y), 6), round(float(nv.Z), 6)]
        planes.append(
            {
                "name": str(wp.Name),
                "kind": "work_plane",
                "index": idx,
                "construction": bool(getattr(wp, "Construction", False)),
                "is_origin": idx <= 3,
                "point_mm": pt_mm,
                "normal": norm,
            }
        )

    for idx, wa in enumerate(iter_com_collection(comp_def.WorkAxes), start=1):
        pt_mm = None
        axis = None
        with contextlib.suppress(Exception):
            ln = wa.Line
            rp = ln.RootPoint
            pt_mm = [round(float(rp.X) * 10.0, 6), round(float(rp.Y) * 10.0, 6), round(float(rp.Z) * 10.0, 6)]
            dv = ln.Direction
            axis = [round(float(dv.X), 6), round(float(dv.Y), 6), round(float(dv.Z), 6)]
        axes.append(
            {
                "name": str(wa.Name),
                "kind": "work_axis",
                "index": idx,
                "construction": bool(getattr(wa, "Construction", False)),
                "is_origin": idx <= 3,
                "point_mm": pt_mm,
                "axis": axis,
            }
        )

    for idx, wpt in enumerate(iter_com_collection(comp_def.WorkPoints), start=1):
        pt_mm = None
        with contextlib.suppress(Exception):
            pt = wpt.Point
            pt_mm = [round(float(pt.X) * 10.0, 6), round(float(pt.Y) * 10.0, 6), round(float(pt.Z) * 10.0, 6)]
        points.append(
            {
                "name": str(wpt.Name),
                "kind": "work_point",
                "index": idx,
                "construction": bool(getattr(wpt, "Construction", False)),
                "is_origin": idx == 1,
                "point_mm": pt_mm,
            }
        )

    return planes, axes, points


def _resolve_point_arg(app: Any, doc: Any, comp_def: Any, spec: Any, name: str) -> Any:
    if spec is None:
        raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Missing required point parameter '{name}'.")
    if isinstance(spec, (list, tuple)) and len(spec) == 3:
        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)
        tg = app.TransientGeometry
        x_cm = parse_length_cm(uom, spec[0], doc_units, name=f"{name}[0]")
        y_cm = parse_length_cm(uom, spec[1], doc_units, name=f"{name}[1]")
        z_cm = parse_length_cm(uom, spec[2], doc_units, name=f"{name}[2]")
        return comp_def.WorkPoints.AddFixed(tg.CreatePoint(x_cm, y_cm, z_cm), True)
    if isinstance(spec, str):
        return resolve_entity_selector(doc, {"kind": "work_point", "name": spec})
    return resolve_entity_selector(doc, spec)


def _resolve_plane_arg(doc: Any, comp_def: Any, spec: Any, name: str) -> Any:
    if spec is None:
        raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Missing required plane parameter '{name}'.")
    return resolve_plane_or_axis(
        comp_def,
        spec,
        allow_face=True,
        allow_axis=False,
        allow_edge=False,
        doc=doc,
    )


def _resolve_axis_arg(doc: Any, comp_def: Any, spec: Any, name: str) -> Any:
    if spec is None:
        raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Missing required axis/line parameter '{name}'.")
    return resolve_plane_or_axis(
        comp_def,
        spec,
        allow_face=False,
        allow_axis=True,
        allow_edge=True,
        doc=doc,
    )


def handle_manage_work_geometry(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_WORK_GEOMETRY``."""
    action = str(params["action"])
    method = params.get("method")
    name = params.get("name")
    kind = params.get("kind")
    construction = bool(params.get("construction", False))
    retain_dependents = bool(params.get("retain_dependents", False))
    op_params = dict(params.get("params") or {})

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
            require_doc_type(
                doc,
                (int(DocumentTypeEnum.kPartDocumentObject), int(DocumentTypeEnum.kAssemblyDocumentObject)),
                "part or assembly",
            )
            planes, axes, points = _list_work_geometry(doc.ComponentDefinition)
            return {
                "action": "list",
                "kind": None,
                "name": None,
                "work_planes": planes,
                "work_axes": axes,
                "work_points": points,
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(
            doc,
            (int(DocumentTypeEnum.kPartDocumentObject), int(DocumentTypeEnum.kAssemblyDocumentObject)),
            "part or assembly",
        )
        comp_def = doc.ComponentDefinition
        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)
        tg = app.TransientGeometry
        created_kind: str | None = None
        created_name: str | None = None

        if action == "create_plane":
            m = str(method or "offset").strip().lower()
            created_kind = "work_plane"
            if m == "offset":
                base = _resolve_plane_arg(doc, comp_def, op_params.get("plane", "XY"), "plane")
                offset_cm = parse_length_cm(uom, op_params.get("offset_mm", 0.0), doc_units, name="offset_mm")
                wp = comp_def.WorkPlanes.AddByPlaneAndOffset(base, offset_cm, construction)
            elif m == "angle":
                base = _resolve_plane_arg(doc, comp_def, op_params.get("plane", "XY"), "plane")
                axis = _resolve_axis_arg(doc, comp_def, op_params.get("axis", "X"), "axis")
                angle_rad = parse_angle_rad(uom, op_params.get("angle_deg", 0.0), "deg", name="angle_deg")
                wp = comp_def.WorkPlanes.AddByLinePlaneAndAngle(axis, base, angle_rad, construction)
            elif m == "three_points":
                pts = op_params.get("points") or []
                if len(pts) != 3:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "three_points requires 3 points.")
                p1 = _resolve_point_arg(app, doc, comp_def, pts[0], "points[0]")
                p2 = _resolve_point_arg(app, doc, comp_def, pts[1], "points[1]")
                p3 = _resolve_point_arg(app, doc, comp_def, pts[2], "points[2]")
                wp = comp_def.WorkPlanes.AddByThreePoints(p1, p2, p3, construction)
            elif m == "midplane":
                p1 = _resolve_plane_arg(doc, comp_def, op_params.get("plane_one"), "plane_one")
                p2 = _resolve_plane_arg(doc, comp_def, op_params.get("plane_two"), "plane_two")
                wp = comp_def.WorkPlanes.AddByTwoPlanes(p1, p2)
                if construction:
                    wp.Construction = True
            elif m == "tangent":
                face = resolve_entity_selector(doc, op_params.get("face"))
                ref = op_params.get("plane_or_point")
                if ref is None:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "tangent plane requires 'plane_or_point'.")
                if isinstance(ref, str) or (isinstance(ref, dict) and ref.get("kind") in ("work_plane", "face")):
                    pl = _resolve_plane_arg(doc, comp_def, ref, "plane_or_point")
                    prox = face.PointOnFace
                    wp = comp_def.WorkPlanes.AddByPlaneAndTangent(pl, face, prox, construction)
                else:
                    pt = _resolve_point_arg(app, doc, comp_def, ref, "plane_or_point")
                    wp = comp_def.WorkPlanes.AddByPointAndTangent(pt, face, construction)
            elif m == "line_and_point":
                line = _resolve_axis_arg(doc, comp_def, op_params.get("line"), "line")
                pt = _resolve_point_arg(app, doc, comp_def, op_params.get("point"), "point")
                wp = comp_def.WorkPlanes.AddByLineAndPoint(line, pt, construction)
            elif m == "normal_to_curve":
                curve = resolve_entity_selector(doc, op_params.get("curve"))
                pt = _resolve_point_arg(app, doc, comp_def, op_params.get("point"), "point")
                wp = comp_def.WorkPlanes.AddByNormalToCurve(curve, pt, construction)
            else:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported create_plane method '{m}'.")
            if name:
                wp.Name = str(name).strip()
            created_name = str(wp.Name)

        elif action == "create_axis":
            m = str(method or "two_points").strip().lower()
            created_kind = "work_axis"
            if m == "two_points":
                p1 = _resolve_point_arg(app, doc, comp_def, op_params.get("p1"), "p1")
                p2 = _resolve_point_arg(app, doc, comp_def, op_params.get("p2"), "p2")
                wa = comp_def.WorkAxes.AddByTwoPoints(p1, p2, construction)
            elif m == "line_or_edge":
                ent = _resolve_axis_arg(doc, comp_def, op_params.get("edge") or op_params.get("line"), "edge")
                wa = comp_def.WorkAxes.AddByLine(ent, construction)
            elif m == "revolved_face":
                face = resolve_entity_selector(doc, op_params.get("face"))
                wa = comp_def.WorkAxes.AddByRevolvedFace(face, construction)
            elif m == "two_planes":
                pl1 = _resolve_plane_arg(doc, comp_def, op_params.get("plane1"), "plane1")
                pl2 = _resolve_plane_arg(doc, comp_def, op_params.get("plane2"), "plane2")
                wa = comp_def.WorkAxes.AddByTwoPlanes(pl1, pl2, construction)
            elif m == "normal_to_surface":
                face = resolve_entity_selector(doc, op_params.get("face"))
                pt = _resolve_point_arg(app, doc, comp_def, op_params.get("point"), "point")
                wa = comp_def.WorkAxes.AddByNormalToSurface(face, pt, construction)
            elif m == "point_and_plane":
                pt = _resolve_point_arg(app, doc, comp_def, op_params.get("point"), "point")
                pl = _resolve_plane_arg(doc, comp_def, op_params.get("plane"), "plane")
                wa = comp_def.WorkAxes.AddByPointAndPlane(pt, pl, construction)
            else:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported create_axis method '{m}'.")
            if name:
                wa.Name = str(name).strip()
            created_name = str(wa.Name)

        elif action == "create_point":
            m = str(method or "coordinates").strip().lower()
            created_kind = "work_point"
            if m == "coordinates":
                coords = op_params.get("xyz_mm")
                if not isinstance(coords, (list, tuple)) or len(coords) != 3:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "coordinates requires xyz_mm=[x, y, z].")
                x_cm = parse_length_cm(uom, coords[0], doc_units, name="xyz_mm[0]")
                y_cm = parse_length_cm(uom, coords[1], doc_units, name="xyz_mm[1]")
                z_cm = parse_length_cm(uom, coords[2], doc_units, name="xyz_mm[2]")
                wpt = comp_def.WorkPoints.AddFixed(tg.CreatePoint(x_cm, y_cm, z_cm), construction)
            elif m == "midpoint":
                edge = resolve_entity_selector(doc, op_params.get("edge"))
                wpt = comp_def.WorkPoints.AddByMidPoint(edge, construction)
            elif m == "centroid":
                face = resolve_entity_selector(doc, op_params.get("face") or op_params.get("entities"))
                wpt = comp_def.WorkPoints.AddAtCentroid(face, construction)
            elif m == "three_planes":
                p1 = _resolve_plane_arg(doc, comp_def, op_params.get("p1"), "p1")
                p2 = _resolve_plane_arg(doc, comp_def, op_params.get("p2"), "p2")
                p3 = _resolve_plane_arg(doc, comp_def, op_params.get("p3"), "p3")
                wpt = comp_def.WorkPoints.AddByThreePlanes(p1, p2, p3, construction)
            elif m == "two_lines":
                l1 = _resolve_axis_arg(doc, comp_def, op_params.get("l1"), "l1")
                l2 = _resolve_axis_arg(doc, comp_def, op_params.get("l2"), "l2")
                wpt = comp_def.WorkPoints.AddByTwoLines(l1, l2, construction)
            elif m == "sphere_center":
                face = resolve_entity_selector(doc, op_params.get("face"))
                wpt = comp_def.WorkPoints.AddBySphereCenterPoint(face, construction)
            elif m == "curve_and_entity":
                curve = resolve_entity_selector(doc, op_params.get("curve"))
                ent = resolve_entity_selector(doc, op_params.get("entity"))
                wpt = comp_def.WorkPoints.AddByCurveAndEntity(curve, ent, None, construction)
            else:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported create_point method '{m}'.")
            if name:
                wpt.Name = str(name).strip()
            created_name = str(wpt.Name)

        elif action == "delete":
            if not name or not str(name).strip():
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "delete requires 'name'.")
            target_lower = str(name).strip().lower()
            deleted = False
            search_order: list[tuple[str, Any, int]] = []
            if kind in (None, "work_plane"):
                search_order.append(("work_plane", comp_def.WorkPlanes, 3))
            if kind in (None, "work_axis"):
                search_order.append(("work_axis", comp_def.WorkAxes, 3))
            if kind in (None, "work_point"):
                search_order.append(("work_point", comp_def.WorkPoints, 1))

            for k_name, coll, origin_limit in search_order:
                for idx, item in enumerate(iter_com_collection(coll), start=1):
                    if str(item.Name).lower() == target_lower:
                        if idx <= origin_limit:
                            raise InventorHandlerError(
                                ErrorCode.INVALID_PARAMETER,
                                f"Cannot delete origin {k_name} '{item.Name}'.",
                            )
                        created_kind = k_name
                        created_name = str(item.Name)
                        item.Delete(retain_dependents)
                        deleted = True
                        break
                if deleted:
                    break
            if not deleted:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Work geometry '{name}' was not found.",
                    details={"name": name, "kind": kind},
                )
        else:
            raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported action '{action}'.")

        doc.Update2(True)
        planes, axes, points = _list_work_geometry(comp_def)
        return {
            "action": action,
            "kind": created_kind,
            "name": created_name,
            "work_planes": planes,
            "work_axes": axes,
            "work_points": points,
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


# ---------------------------------------------------------------------------
# Tool 22: create_advanced_part_feature
# ---------------------------------------------------------------------------


def _resolve_sketch_and_profile(
    comp_def: Any,
    sketch_name: str,
    profile_index: int = 1,
) -> tuple[Any, Any]:
    lower = sketch_name.strip().lower()
    sketch = None
    for sk in iter_com_collection(comp_def.Sketches):
        if str(sk.Name).lower() == lower:
            sketch = sk
            break
    if sketch is None:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"2D Sketch '{sketch_name}' was not found.",
            details={"sketch_name": sketch_name},
        )
    if int(sketch.Profiles.Count) == 0:
        with contextlib.suppress(Exception):
            return sketch, sketch.Profiles.AddForSolid()
    count = int(sketch.Profiles.Count)
    if profile_index < 1 or profile_index > count:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Profile index {profile_index} out of range (1..{count}) in sketch '{sketch_name}'.",
        )
    return sketch, sketch.Profiles.Item(int(profile_index))


def _resolve_any_sketch(comp_def: Any, sketch_name: str) -> tuple[Any, bool]:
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


def _build_sweep_path(
    app: Any,
    comp_def: Any,
    doc: Any,
    path_sketch: str | None,
    path_entity_indices: list[int] | None,
    path_edges: list[Any] | None,
) -> Any:
    curves_coll = app.TransientObjects.CreateObjectCollection()
    if path_edges:
        for es in path_edges:
            curves_coll.Add(resolve_entity_selector(doc, es))
    else:
        if not path_sketch:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "Sweep path requires 'path_sketch' or 'path_edges'.",
            )
        sk, is_3d = _resolve_any_sketch(comp_def, path_sketch)
        coll = sk.SketchEntities3D if is_3d else sk.SketchEntities
        if path_entity_indices:
            total = int(coll.Count)
            for idx in path_entity_indices:
                i = int(idx)
                if i < 1 or i > total:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        f"Path entity index {i} out of range (1..{total}) in '{path_sketch}'.",
                    )
                curves_coll.Add(coll.Item(i))
        else:
            for ent in iter_com_collection(coll):
                if bool(getattr(ent, "Construction", False)):
                    continue
                if int(getattr(ent, "Type", 0)) in _POINT_OBJ_TYPES:
                    continue
                curves_coll.Add(ent)

    if int(curves_coll.Count) == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            "No non-construction curves found for sweep path.",
        )
    if int(curves_coll.Count) == 1:
        return comp_def.Features.CreatePath(curves_coll.Item(1))
    return comp_def.Features.CreateSpecifiedPath(curves_coll)


def _collect_pattern_parents(app: Any, comp_def: Any, features: list[str] | None, body_indices: list[int] | None) -> Any:
    parents = app.TransientObjects.CreateObjectCollection()
    if body_indices:
        bcount = int(comp_def.SurfaceBodies.Count)
        for bi in body_indices:
            idx = int(bi)
            if idx < 1 or idx > bcount:
                raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, f"body_index {idx} out of range (1..{bcount}).")
            parents.Add(comp_def.SurfaceBodies.Item(idx))
    elif features:
        for fname in features:
            lower = str(fname).strip().lower()
            found = None
            for feat in iter_com_collection(comp_def.Features):
                if str(feat.Name).lower() == lower:
                    found = feat
                    break
            if found is None:
                raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, f"Feature '{fname}' not found.")
            parents.Add(found)
    else:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "Pattern/mirror requires 'features' or 'body_indices'.",
        )
    return parents


def _resolve_thread_info(
    app: Any,
    comp_def: Any,
    face: Any,
    *,
    thread_type: str,
    designation: str | None,
    thread_class: str | None,
    right_hand: bool,
    internal: bool,
) -> Any:
    tf = comp_def.Features.ThreadFeatures
    ttq = None
    with contextlib.suppress(Exception):
        ttq = app.GeneralOptions.ThreadTableQuery

    resolved_type = thread_type
    resolved_desig = designation
    resolved_class = thread_class

    if ttq is not None:
        avail_types: list[str] = []
        with contextlib.suppress(Exception):
            avail_types = [str(t) for t in ttq.GetAvailableThreadTypes()]
        if avail_types:
            exact = next((t for t in avail_types if t.lower() == thread_type.lower()), None)
            if exact is None:
                exact = next((t for t in avail_types if "iso" in t.lower() and "metric" in t.lower()), None)
            if exact is None:
                exact = next((t for t in avail_types if "iso" in t.lower() or "公制" in t), None)
            if exact is not None:
                resolved_type = exact

        if not resolved_desig:
            # Auto-match nominal size from cylindrical face diameter
            dia_mm = 10.0
            with contextlib.suppress(Exception):
                dia_mm = float(face.Geometry.Radius) * 20.0
            sizes: list[str] = []
            with contextlib.suppress(Exception):
                sizes = [str(s) for s in ttq.GetAvailableThreadSizes(internal, resolved_type)]
            best_size = None
            best_diff = float("inf")
            for s in sizes:
                with contextlib.suppress(Exception):
                    num = float(s.lstrip("Mm "))
                    diff = abs(num - dia_mm)
                    if diff < best_diff:
                        best_diff = diff
                        best_size = s
            if best_size is None and sizes:
                best_size = sizes[0]
            if best_size is not None:
                desigs: list[str] = []
                with contextlib.suppress(Exception):
                    desigs = [str(d) for d in ttq.GetAvailableDesignations(internal, resolved_type, best_size)]
                if desigs:
                    resolved_desig = desigs[0]

        if resolved_desig and not resolved_class:
            classes: list[str] = []
            with contextlib.suppress(Exception):
                classes = [str(c) for c in ttq.GetAvailableClasses(internal, resolved_type, resolved_desig)]
            if classes:
                preferred = "6H" if internal else "6g"
                resolved_class = next((c for c in classes if c.lower() == preferred.lower()), classes[0])

    if not resolved_desig:
        resolved_desig = "M10x1.5"
    if not resolved_class:
        resolved_class = "6H" if internal else "6g"

    try:
        return tf.CreateThreadInfo(internal, right_hand, resolved_type, resolved_desig, resolved_class)
    except Exception:
        return tf.CreateStandardThreadInfo(internal, right_hand, resolved_type, resolved_desig, resolved_class)


def handle_create_advanced_part_feature(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.CREATE_ADVANCED_PART_FEATURE`` (CoW-protected)."""
    operation = str(params["operation"])
    op_params = dict(params.get("params") or {})
    feature_name = params.get("feature_name")
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
        comp_def = doc.ComponentDefinition
        feats = comp_def.Features
        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)

        bool_key = str(op_params.get("boolean", "join")).strip().lower()
        if bool_key not in _BOOLEAN_MAP:
            raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid boolean '{bool_key}'.")
        op_enum = _BOOLEAN_MAP[bool_key]

        feat: Any = None

        if operation == "extrude_profile":
            sk_name = str(op_params.get("sketch_name") or "").strip()
            if not sk_name:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "extrude_profile requires params.sketch_name.")
            _, profile = _resolve_sketch_and_profile(comp_def, sk_name, int(op_params.get("profile_index", 1)))
            extent_type = str(op_params.get("extent_type", "distance")).strip().lower()
            dir_key = str(op_params.get("direction", "positive")).strip().lower()
            if dir_key not in _DIRECTION_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid direction '{dir_key}'.")
            dir_enum = _DIRECTION_MAP[dir_key]

            ext_def = feats.ExtrudeFeatures.CreateExtrudeDefinition(profile, op_enum)
            taper_deg = op_params.get("taper_angle_deg")
            if taper_deg is not None and float(taper_deg) != 0.0:
                ext_def.TaperAngle = parse_angle_rad(uom, taper_deg, "deg", name="taper_angle_deg")

            if extent_type == "distance":
                dist_cm = parse_length_cm(uom, op_params.get("distance_mm"), doc_units, positive=True, name="distance_mm")
                ext_def.SetDistanceExtent(dist_cm, dir_enum)
            elif extent_type == "through_all":
                ext_def.SetThroughAllExtent(dir_enum)
            elif extent_type == "to_next":
                if int(comp_def.SurfaceBodies.Count) == 0:
                    raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, "to_next requires an existing SurfaceBody.")
                ext_def.SetToNextExtent(dir_enum, comp_def.SurfaceBodies.Item(1))
            elif extent_type == "to_face":
                to_face = resolve_entity_selector(doc, op_params.get("to_face"))
                ext_def.SetToExtent(to_face, True)
            else:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid extent_type '{extent_type}'.")

            feat = feats.ExtrudeFeatures.Add(ext_def)

        elif operation == "revolve":
            sk_name = str(op_params.get("sketch_name") or "").strip()
            if not sk_name:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "revolve requires params.sketch_name.")
            sketch, profile = _resolve_sketch_and_profile(comp_def, sk_name, int(op_params.get("profile_index", 1)))
            if op_params.get("sketch_line_index") is not None:
                sidx = int(op_params["sketch_line_index"])
                axis_ent = None
                if 1 <= sidx <= int(sketch.SketchEntities.Count):
                    cand = sketch.SketchEntities.Item(sidx)
                    if int(getattr(cand, "Type", 0)) not in _POINT_OBJ_TYPES:
                        axis_ent = cand
                if axis_ent is None and 1 <= sidx <= int(sketch.SketchLines.Count):
                    axis_ent = sketch.SketchLines.Item(sidx)
                if axis_ent is None:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        f"sketch_line_index {sidx} did not resolve to a sketch line in '{sk_name}'.",
                    )
            elif op_params.get("axis") is not None:
                axis_ent = _resolve_axis_arg(doc, comp_def, op_params["axis"], "axis")
            else:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "revolve requires params.axis or params.sketch_line_index.")

            full = (
                bool(op_params["full"])
                if op_params.get("full") is not None
                else ("angle_deg" not in op_params or op_params.get("angle_deg") is None)
            )
            angle_val = op_params.get("angle_deg", 360.0)
            if angle_val is None:
                angle_val = 360.0
            if full or (isinstance(angle_val, (int, float)) and abs(float(angle_val) - 360.0) < 1e-6):
                feat = feats.RevolveFeatures.AddFull(profile, axis_ent, op_enum)
            else:
                angle_rad = parse_angle_rad(uom, angle_val, "deg", positive=True, name="angle_deg")
                dir_key = str(op_params.get("direction", "positive")).strip().lower()
                if dir_key not in _DIRECTION_MAP:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid direction '{dir_key}'.")
                feat = feats.RevolveFeatures.AddByAngle(profile, axis_ent, angle_rad, _DIRECTION_MAP[dir_key], op_enum)

        elif operation == "sweep":
            prof_sk = str(op_params.get("profile_sketch") or "").strip()
            if not prof_sk:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "sweep requires params.profile_sketch.")
            _, profile = _resolve_sketch_and_profile(comp_def, prof_sk, int(op_params.get("profile_index", 1)))
            path = _build_sweep_path(
                app,
                comp_def,
                doc,
                op_params.get("path_sketch"),
                op_params.get("path_entity_indices"),
                op_params.get("path_edges"),
            )
            guide_sk = op_params.get("guide_rail_sketch")
            if guide_sk:
                rail_path = _build_sweep_path(app, comp_def, doc, str(guide_sk), None, None)
                sdef = feats.SweepFeatures.CreateSweepDefinition(
                    _SWEEP_PATH_GUIDE_RAIL_TYPE, profile, path, op_enum
                )
                sdef.GuideRail = rail_path
            else:
                sdef = feats.SweepFeatures.CreateSweepDefinition(
                    _SWEEP_PATH_TYPE, profile, path, op_enum
                )
            orient_key = str(op_params.get("orientation", "path_normal")).strip().lower()
            if orient_key not in _SWEEP_ORIENT_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid orientation '{orient_key}'.")
            sdef.ProfileOrientation = _SWEEP_ORIENT_MAP[orient_key]
            twist_deg = op_params.get("twist_angle_deg")
            if twist_deg is not None and float(twist_deg) != 0.0:
                sdef.TwistAngle = parse_angle_rad(uom, twist_deg, "deg", name="twist_angle_deg")
            feat = feats.SweepFeatures.Add(sdef)

        elif operation == "loft":
            sections_spec = op_params.get("sections") or []
            if len(sections_spec) < 2:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "loft requires at least 2 sections.")
            sec_coll = app.TransientObjects.CreateObjectCollection()
            for sec in sections_spec:
                if isinstance(sec, dict) and sec.get("sketch_name"):
                    _, prof = _resolve_sketch_and_profile(
                        comp_def,
                        str(sec["sketch_name"]),
                        int(sec.get("profile_index", 1)),
                    )
                    sec_coll.Add(prof)
                else:
                    sec_coll.Add(resolve_entity_selector(doc, sec))
            ldef = feats.LoftFeatures.CreateLoftDefinition(sec_coll, op_enum)
            ldef.Closed = bool(op_params.get("closed", False))
            for rail_sk in op_params.get("rails") or []:
                rail_path = _build_sweep_path(app, comp_def, doc, str(rail_sk), None, None)
                ldef.LoftRails.Add(rail_path)
            feat = feats.LoftFeatures.Add(ldef)

        elif operation == "shell":
            thickness_cm = parse_length_cm(uom, op_params.get("thickness_mm"), doc_units, positive=True, name="thickness_mm")
            dir_key = str(op_params.get("direction", "inside")).strip().lower()
            if dir_key not in _SHELL_DIR_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid shell direction '{dir_key}'.")
            faces_coll = app.TransientObjects.CreateFaceCollection()
            for fs in op_params.get("remove_faces") or []:
                faces_coll.Add(resolve_entity_selector(doc, fs))
            sdef = feats.ShellFeatures.CreateShellDefinition(faces_coll, thickness_cm, _SHELL_DIR_MAP[dir_key])
            feat = feats.ShellFeatures.Add(sdef)

        elif operation == "rib":
            sk_name = str(op_params.get("sketch_name") or "").strip()
            if not sk_name:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "rib requires params.sketch_name.")
            sk, is_3d = _resolve_any_sketch(comp_def, sk_name)
            if is_3d:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "rib requires a 2D PlanarSketch.")
            curves_coll = app.TransientObjects.CreateObjectCollection()
            indices = op_params.get("profile_entity_indices")
            if indices:
                total = int(sk.SketchEntities.Count)
                for idx in indices:
                    i = int(idx)
                    if i < 1 or i > total:
                        raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, f"SketchEntity index {i} out of range (1..{total}).")
                    curves_coll.Add(sk.SketchEntities.Item(i))
            else:
                for ent in iter_com_collection(sk.SketchEntities):
                    if bool(getattr(ent, "Construction", False)):
                        continue
                    if int(getattr(ent, "Type", 0)) in _POINT_OBJ_TYPES:
                        continue
                    curves_coll.Add(ent)
            if int(curves_coll.Count) == 0:
                raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, f"No profile curves found in sketch '{sk_name}'.")
            thickness_cm = parse_length_cm(uom, op_params.get("thickness_mm"), doc_units, positive=True, name="thickness_mm")
            is_rib = bool(op_params.get("is_rib", True))
            explicit_dir_rev = (
                "direction_reversed" in op_params and op_params.get("direction_reversed") is not None
            )
            dir_rev = bool(op_params.get("direction_reversed", False))
            extent_key = str(op_params.get("extent", "to_next")).strip().lower()
            depth_cm = (
                parse_length_cm(uom, op_params.get("depth_mm"), doc_units, positive=True, name="depth_mm")
                if extent_key == "finite"
                else None
            )

            def _build_rib_def(reversed_flag: bool) -> Any:
                rdef = feats.RibFeatures.CreateDefinition(
                    curves_coll, is_rib, reversed_flag, thickness_cm
                )
                if extent_key == "finite":
                    rdef.SetFiniteExtent(depth_cm)
                else:
                    rdef.SetToNextExtent()
                return rdef

            existing_rib_count = 0
            with contextlib.suppress(Exception):
                existing_rib_count = int(getattr(feats.RibFeatures, "Count", 0))
            try:
                feat = feats.RibFeatures.Add(_build_rib_def(dir_rev))
            except Exception:
                if not explicit_dir_rev:
                    prev_count = -1
                    while True:
                        cur_count = 0
                        with contextlib.suppress(Exception):
                            cur_count = int(getattr(feats.RibFeatures, "Count", 0))
                        if cur_count <= existing_rib_count or cur_count == prev_count:
                            break
                        prev_count = cur_count
                        with contextlib.suppress(Exception):
                            feats.RibFeatures.Item(cur_count).Delete(True, False, False)
                    feat = feats.RibFeatures.Add(_build_rib_def(not dir_rev))
                else:
                    raise

        elif operation == "draft":
            faces_spec = op_params.get("faces") or []
            if not faces_spec:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "draft requires non-empty params.faces.")
            faces_coll = app.TransientObjects.CreateFaceCollection()
            for fs in faces_spec:
                faces_coll.Add(resolve_entity_selector(doc, fs))
            angle_rad = parse_angle_rad(uom, op_params.get("angle_deg"), "deg", positive=True, name="angle_deg")
            pull_rev = bool(op_params.get("pull_reversed", False))
            draft_def = feats.FaceDraftFeatures.CreateFaceDraftDefinition()

            if op_params.get("fixed_edges"):
                edges_coll = app.TransientObjects.CreateEdgeCollection()
                for es in op_params["fixed_edges"]:
                    edges_coll.Add(resolve_entity_selector(doc, es))
                pull_dir = resolve_plane_or_axis(comp_def, op_params.get("pull_direction", "Z"), doc=doc)
                draft_def.SetFixedEdge(faces_coll, edges_coll, pull_dir, angle_rad, pull_rev)
            else:
                fp_spec = op_params.get("fixed_plane") or op_params.get("pull_direction")
                if fp_spec is None:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "draft requires fixed_plane or fixed_edges.")
                fp = _resolve_plane_arg(doc, comp_def, fp_spec, "fixed_plane")
                draft_def.SetFixedPlane(faces_coll, fp, angle_rad)
                if pull_rev:
                    with contextlib.suppress(Exception):
                        draft_def.PullDirectionReversed = True
            feat = feats.FaceDraftFeatures.Add(draft_def)

        elif operation == "thread":
            face_spec = op_params.get("face")
            if not face_spec:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "thread requires params.face.")
            face = resolve_entity_selector(doc, face_spec)
            if int(face.SurfaceType) != int(SurfaceTypeEnum.kCylinderSurface):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "thread target face must be cylindrical.",
                )
            if op_params.get("start_edge"):
                start_edge = resolve_entity_selector(doc, op_params["start_edge"])
            else:
                start_edge = None
                for ed in iter_com_collection(face.Edges):
                    if CURVE_TYPE_NAMES.get(int(getattr(ed, "CurveType", 0)), "") == "circle":
                        start_edge = ed
                        break
                if start_edge is None and int(face.Edges.Count) > 0:
                    start_edge = face.Edges.Item(1)
            if start_edge is None:
                raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, "Cylindrical face has no StartEdge for thread.")

            internal = bool(op_params.get("internal", False))
            right_hand = bool(op_params.get("right_hand", True))
            full_length = bool(op_params.get("full_length", True))
            dir_rev = bool(op_params.get("direction_reversed", False))
            thread_info = _resolve_thread_info(
                app,
                comp_def,
                face,
                thread_type=str(op_params.get("thread_type", "ISO Metric profile")),
                designation=op_params.get("designation"),
                thread_class=op_params.get("thread_class"),
                right_hand=right_hand,
                internal=internal,
            )
            offset_cm = parse_length_cm(uom, op_params.get("offset_mm", 0.0), doc_units, name="offset_mm")
            if full_length:
                feat = feats.ThreadFeatures.Add(face, start_edge, thread_info, dir_rev, True)
            else:
                len_cm = parse_length_cm(uom, op_params.get("length_mm"), doc_units, positive=True, name="length_mm")
                feat = feats.ThreadFeatures.Add(face, start_edge, thread_info, dir_rev, False, len_cm, offset_cm)

        elif operation == "rectangular_pattern":
            parents = _collect_pattern_parents(app, comp_def, op_params.get("features"), op_params.get("body_indices"))
            x_dir = _resolve_axis_arg(doc, comp_def, op_params.get("x_direction", "X"), "x_direction")
            x_count = int(op_params.get("x_count", 2))
            x_spacing_cm = parse_length_cm(uom, op_params.get("x_spacing_mm"), doc_units, positive=True, name="x_spacing_mm")
            x_nat = bool(op_params.get("x_natural_dir", True))
            rdef = feats.RectangularPatternFeatures.CreateDefinition(
                parents, x_dir, x_nat, x_count, x_spacing_cm, int(PatternSpacingTypeEnum.kDefault)
            )
            if op_params.get("y_direction") is not None and int(op_params.get("y_count", 1)) > 1:
                y_dir = _resolve_axis_arg(doc, comp_def, op_params["y_direction"], "y_direction")
                y_count = int(op_params["y_count"])
                y_spacing_cm = parse_length_cm(uom, op_params.get("y_spacing_mm"), doc_units, positive=True, name="y_spacing_mm")
                rdef.YDirectionEntity = y_dir
                rdef.NaturalYDirection = bool(op_params.get("y_natural_dir", True))
                rdef.YCount = y_count
                rdef.YSpacing = y_spacing_cm
                rdef.YDirectionSpacingType = int(PatternSpacingTypeEnum.kDefault)
            feat = feats.RectangularPatternFeatures.AddByDefinition(rdef)

        elif operation == "circular_pattern":
            parents = _collect_pattern_parents(app, comp_def, op_params.get("features"), op_params.get("body_indices"))
            axis_ent = _resolve_axis_arg(doc, comp_def, op_params.get("axis", "Z"), "axis")
            count = int(op_params.get("count", 4))
            angle_rad = parse_angle_rad(uom, op_params.get("angle_deg", 360.0), "deg", positive=True, name="angle_deg")
            nat_dir = bool(op_params.get("natural_dir", True))
            fit_within = bool(op_params.get("fit_within_angle", True))
            cdef = feats.CircularPatternFeatures.CreateDefinition(parents, axis_ent, nat_dir, count, angle_rad, fit_within)
            feat = feats.CircularPatternFeatures.AddByDefinition(cdef)

        elif operation == "mirror":
            parents = _collect_pattern_parents(app, comp_def, op_params.get("features"), op_params.get("body_indices"))
            mirror_plane = _resolve_plane_arg(doc, comp_def, op_params.get("mirror_plane"), "mirror_plane")
            mdef = feats.MirrorFeatures.CreateDefinition(
                parents, mirror_plane, _PATTERN_IDENTICAL_COMPUTE
            )
            feat = feats.MirrorFeatures.AddByDefinition(mdef)

        elif operation == "combine_bodies":
            bcount = int(comp_def.SurfaceBodies.Count)
            base_idx = int(op_params.get("base_body_index", 1))
            if base_idx < 1 or base_idx > bcount:
                raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, f"base_body_index {base_idx} out of range (1..{bcount}).")
            tool_indices = [int(i) for i in (op_params.get("tool_body_indices") or [])]
            if not tool_indices:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "combine_bodies requires non-empty tool_body_indices.")
            tools_coll = app.TransientObjects.CreateObjectCollection()
            for ti in tool_indices:
                if ti < 1 or ti > bcount or ti == base_idx:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid tool_body_index {ti}.")
                tools_coll.Add(comp_def.SurfaceBodies.Item(ti))
            combine_op_key = str(op_params.get("operation", "join")).strip().lower()
            if combine_op_key not in ("join", "cut", "intersect"):
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid combine operation '{combine_op_key}'.")
            keep_tools = bool(op_params.get("keep_tool_bodies", False))
            feat = feats.CombineFeatures.Add(
                comp_def.SurfaceBodies.Item(base_idx),
                tools_coll,
                _BOOLEAN_MAP[combine_op_key],
                keep_tools,
            )

        else:
            raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported operation '{operation}'.")

        if feature_name and feat is not None:
            feat.Name = str(feature_name).strip()

        try:
            ok_rebuild = bool(doc.Update2(True))
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.REBUILD_FAILED,
                f"Rebuild failed after '{operation}': {exc}",
                details={"unhealthy_features": get_unhealthy_features(doc)},
            ) from exc

        unhealthy = get_unhealthy_features(doc)
        if not ok_rebuild or unhealthy:
            raise InventorHandlerError(
                ErrorCode.REBUILD_FAILED,
                f"Feature '{operation}' produced unhealthy features: {unhealthy}",
                details={"unhealthy_features": unhealthy},
            )

        return {
            "operation": operation,
            "feature_name": str(feat.Name) if feat is not None else "",
            "health_status": feature_health_name(feat) if feat is not None else "up_to_date",
            "solid_bodies_count": int(comp_def.SurfaceBodies.Count),
            "unhealthy_features": unhealthy,
            "mass_properties": compute_mass_properties_dict(doc),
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


# ---------------------------------------------------------------------------
# Tool 23: manage_part_features_and_states
# ---------------------------------------------------------------------------


def _find_feature(comp_def: Any, name: str | None) -> Any:
    if not name or not str(name).strip():
        raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "feature_name is required.")
    target = str(name).strip().lower()
    for feat in iter_com_collection(comp_def.Features):
        if str(feat.Name).lower() == target:
            return feat
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Feature '{name}' was not found.",
        details={"feature_name": name},
    )


def _resolve_appearance_asset(app: Any, doc: Any, appearance_name: str) -> Any:
    target = appearance_name.strip().lower()
    if not target:
        raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "appearance_name must not be empty.")
    for asset in iter_com_collection(doc.AppearanceAssets):
        disp = str(getattr(asset, "DisplayName", "") or "")
        nm = str(getattr(asset, "Name", "") or "")
        if disp.lower() == target or nm.lower() == target:
            return asset
    for lib in iter_com_collection(app.AssetLibraries):
        with contextlib.suppress(Exception):
            for asset in iter_com_collection(lib.AppearanceAssets):
                disp = str(getattr(asset, "DisplayName", "") or "")
                nm = str(getattr(asset, "Name", "") or "")
                if disp.lower() == target or nm.lower() == target:
                    return asset.CopyTo(doc, True)
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Appearance '{appearance_name}' was not found in document or AssetLibraries.",
        details={"appearance_name": appearance_name},
    )


def _model_states_summary(comp_def: Any) -> tuple[list[str], str | None]:
    names: list[str] = []
    active_name: str | None = None
    with contextlib.suppress(Exception):
        ms_coll = comp_def.ModelStates
        for ms in iter_com_collection(ms_coll):
            names.append(str(ms.Name))
        active = getattr(ms_coll, "ActiveModelState", None)
        if active is not None:
            active_name = str(active.Name)
    return names, active_name


def _find_model_state(comp_def: Any, name: str | None) -> Any:
    if not name or not str(name).strip():
        raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "model_state_name is required.")
    target = str(name).strip().lower()
    for ms in iter_com_collection(comp_def.ModelStates):
        if str(ms.Name).lower() == target:
            return ms
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"ModelState '{name}' was not found.",
        details={"model_state_name": name},
    )


def handle_manage_part_features_and_states(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_PART_FEATURES_AND_STATES``."""
    action = str(params["action"])
    feature_name = params.get("feature_name")
    feature_updates = dict(params.get("feature_updates") or {})
    retain_consumed = bool(params.get("retain_consumed_sketches", False))
    retain_dependent = bool(params.get("retain_dependent_features", False))
    appearance_name = params.get("appearance_name")
    appearance_target = str(params.get("appearance_target", "document"))
    body_index = int(params.get("body_index", 1))
    faces = params.get("faces")
    model_state_name = params.get("model_state_name")
    new_model_state_name = params.get("new_model_state_name")

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action == "list_model_states":
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
            comp_def = doc.ComponentDefinition
            ms_names, active_ms = _model_states_summary(comp_def)
            return {
                "action": "list_model_states",
                "display_name": str(doc.DisplayName),
                "feature_name": None,
                "model_states": ms_names,
                "active_model_state": active_ms,
                "appearance_applied": None,
                "unhealthy_features": get_unhealthy_features(doc),
                "mass_properties": compute_mass_properties_dict(doc),
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
        comp_def = doc.ComponentDefinition
        applied_appearance: str | None = None
        result_feature_name: str | None = feature_name

        if action == "edit_feature":
            feat = _find_feature(comp_def, feature_name)
            if "suppressed" in feature_updates:
                feat.Suppressed = bool(feature_updates["suppressed"])
            if "new_name" in feature_updates and feature_updates["new_name"]:
                feat.Name = str(feature_updates["new_name"]).strip()

            if "distance_mm" in feature_updates:
                expr = f"{feature_updates['distance_mm']} mm"
                updated_dist = False
                with contextlib.suppress(Exception):
                    feat.Extent.Distance.Expression = expr
                    updated_dist = True
                if not updated_dist:
                    for p in iter_com_collection(feat.Parameters):
                        if str(getattr(p, "Units", "")).lower() in ("mm", "cm", "in", "m"):
                            p.Expression = expr
                            updated_dist = True
                            break
                if not updated_dist:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Feature '{feat.Name}' has no distance parameter.")

            if "angle_deg" in feature_updates:
                expr = f"{feature_updates['angle_deg']} deg"
                updated_ang = False
                with contextlib.suppress(Exception):
                    feat.Extent.Angle.Expression = expr
                    updated_ang = True
                if not updated_ang:
                    for p in iter_com_collection(feat.Parameters):
                        if str(getattr(p, "Units", "")).lower() in ("deg", "rad"):
                            p.Expression = expr
                            updated_ang = True
                            break
                if not updated_ang:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Feature '{feat.Name}' has no angle parameter.")

            if "thickness_mm" in feature_updates:
                expr = f"{feature_updates['thickness_mm']} mm"
                updated_thk = False
                with contextlib.suppress(Exception):
                    feat.Definition.Thickness.Expression = expr
                    updated_thk = True
                if not updated_thk:
                    for p in iter_com_collection(feat.Parameters):
                        if str(getattr(p, "Units", "")).lower() in ("mm", "cm", "in", "m"):
                            p.Expression = expr
                            updated_thk = True
                            break
                if not updated_thk:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Feature '{feat.Name}' has no thickness parameter.")

            if "radius_mm" in feature_updates:
                expr = f"{feature_updates['radius_mm']} mm"
                updated_rad = False
                with contextlib.suppress(Exception):
                    feat.FilletEdgeSets.Item(1).Radius.Expression = expr
                    updated_rad = True
                if not updated_rad:
                    for p in iter_com_collection(feat.Parameters):
                        if str(getattr(p, "Units", "")).lower() in ("mm", "cm", "in", "m"):
                            p.Expression = expr
                            updated_rad = True
                            break
                if not updated_rad:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Feature '{feat.Name}' has no radius parameter.")

            param_updates = feature_updates.get("parameter_updates") or {}
            if param_updates:
                for pname, pexpr in param_updates.items():
                    matched_p = None
                    for p in iter_com_collection(feat.Parameters):
                        if str(p.Name).lower() == str(pname).strip().lower():
                            matched_p = p
                            break
                    if matched_p is None:
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            f"Parameter '{pname}' not found on feature '{feat.Name}'.",
                        )
                    matched_p.Expression = str(pexpr)

            result_feature_name = str(feat.Name)

        elif action == "delete_feature":
            feat = _find_feature(comp_def, feature_name)
            result_feature_name = str(feat.Name)
            feat.Delete(retain_consumed, retain_dependent, False)

        elif action == "set_appearance":
            if not appearance_name:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "set_appearance requires appearance_name.")
            asset = _resolve_appearance_asset(app, doc, str(appearance_name))
            applied_appearance = str(getattr(asset, "DisplayName", "") or getattr(asset, "Name", "") or appearance_name)
            if appearance_target == "document":
                doc.ActiveAppearance = asset
            elif appearance_target == "body":
                bcount = int(comp_def.SurfaceBodies.Count)
                if body_index < 1 or body_index > bcount:
                    raise InventorHandlerError(ErrorCode.NODE_NOT_FOUND, f"body_index {body_index} out of range (1..{bcount}).")
                comp_def.SurfaceBodies.Item(body_index).Appearance = asset
            elif appearance_target == "faces":
                if not faces:
                    raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "faces list is required when appearance_target='faces'.")
                for fs in faces:
                    face_obj = resolve_entity_selector(doc, fs)
                    face_obj.Appearance = asset
            else:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported appearance_target '{appearance_target}'.")

        elif action == "create_model_state":
            if not model_state_name or not str(model_state_name).strip():
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "create_model_state requires model_state_name.")
            ms = comp_def.ModelStates.Add(str(model_state_name).strip())
            result_feature_name = str(ms.Name)

        elif action == "activate_model_state":
            ms = _find_model_state(comp_def, model_state_name)
            ms.Activate()
            result_feature_name = str(ms.Name)

        elif action == "delete_model_state":
            ms = _find_model_state(comp_def, model_state_name)
            result_feature_name = str(ms.Name)
            ms.Delete()

        elif action == "copy_model_state":
            if not new_model_state_name or not str(new_model_state_name).strip():
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, "copy_model_state requires new_model_state_name.")
            ms = _find_model_state(comp_def, model_state_name)
            copied = ms.Copy(str(new_model_state_name).strip())
            result_feature_name = str(copied.Name) if copied is not None else str(new_model_state_name).strip()

        else:
            raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Unsupported action '{action}'.")

        try:
            ok_rebuild = bool(doc.Update2(True))
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.REBUILD_FAILED,
                f"Rebuild failed after '{action}': {exc}",
                details={"unhealthy_features": get_unhealthy_features(doc)},
            ) from exc

        unhealthy = get_unhealthy_features(doc)
        if not ok_rebuild or unhealthy:
            raise InventorHandlerError(
                ErrorCode.REBUILD_FAILED,
                f"Action '{action}' produced unhealthy features: {unhealthy}",
                details={"unhealthy_features": unhealthy},
            )

        ms_names, active_ms = _model_states_summary(comp_def)
        return {
            "action": action,
            "feature_name": result_feature_name,
            "model_states": ms_names,
            "active_model_state": active_ms,
            "appearance_applied": applied_appearance,
            "unhealthy_features": unhealthy,
            "mass_properties": compute_mass_properties_dict(doc),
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
        "display_name": cow_meta["display_name"],
        "target_path": cow_meta["target_path"],
        "saved_to_disk": cow_meta["saved_to_disk"],
        "sha256": cow_meta["sha256"],
        "worker_status": ctx.worker_status_dict(),
    }


HANDLERS: dict[BridgeAction, HandlerFn] = {
    BridgeAction.QUERY_TOPOLOGY: handle_query_topology,
    BridgeAction.MANAGE_WORK_GEOMETRY: handle_manage_work_geometry,
    BridgeAction.CREATE_ADVANCED_PART_FEATURE: handle_create_advanced_part_feature,
    BridgeAction.MANAGE_PART_FEATURES_AND_STATES: handle_manage_part_features_and_states,
}
