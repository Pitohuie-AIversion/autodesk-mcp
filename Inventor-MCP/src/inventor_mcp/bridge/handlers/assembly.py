"""R3 assembly editing, constraints, joints, analysis, and CAD import handlers."""

from __future__ import annotations

import contextlib
import math
from pathlib import Path
from typing import Any, Callable

import pythoncom
import pywintypes
import win32com.client

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    create_matrix_mm_deg,
    execute_cow_mutation,
    feature_health_name,
    file_write_lock,
    format_com_error,
    get_doc_units_str,
    iter_com_collection,
    open_target_document,
    parse_angle_rad,
    parse_length_cm,
    require_doc_type,
    validate_user_path,
)
from inventor_mcp.bridge.handlers.inspect import _collect_occurrences
from inventor_mcp.bridge.handlers.selectors import (
    resolve_entity_selector,
    resolve_occurrence,
    resolve_plane_or_axis,
)
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    BOM_STRUCTURE_NAMES,
    TRANSLATOR_ADDINS,
    AssemblyJointTypeEnum,
    BOMStructureEnum,
    BOMViewTypeEnum,
    DocumentTypeEnum,
    IOMechanismEnum,
    PointIntentEnum,
    SurfaceTypeEnum,
)
from inventor_mcp.schemas import EntitySelector, ErrorCode, JointOriginSpec

HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

_BOM_STRUCTURE_MAP: dict[str, int] = {
    "default": int(BOMStructureEnum.kDefaultBOMStructure),
    "normal": int(BOMStructureEnum.kNormalBOMStructure),
    "phantom": int(BOMStructureEnum.kPhantomBOMStructure),
    "reference": int(BOMStructureEnum.kReferenceBOMStructure),
    "purchased": int(BOMStructureEnum.kPurchasedBOMStructure),
    "inseparable": int(BOMStructureEnum.kInseparableBOMStructure),
}

_ANGLE_SOLUTION_MAP: dict[str, int] = {
    "directed": 78593,            # AngleConstraintSolutionTypeEnum.kDirectedSolution
    "undirected": 78594,          # AngleConstraintSolutionTypeEnum.kUndirectedSolution
    "explicit_reference": 78595,  # AngleConstraintSolutionTypeEnum.kReferenceVectorSolution
}

_JOINT_TYPE_MAP: dict[str, int] = {
    "rigid": int(AssemblyJointTypeEnum.kRigidJointType),
    "rotational": int(AssemblyJointTypeEnum.kRotationalJointType),
    "slider": int(AssemblyJointTypeEnum.kSlideJointType),
    "cylindrical": int(AssemblyJointTypeEnum.kCylindricalJointType),
    "planar": int(AssemblyJointTypeEnum.kPlanarJointType),
    "ball": int(AssemblyJointTypeEnum.kBallJointType),
}

_POINT_INTENT_MAP: dict[str, int] = {
    "center": int(PointIntentEnum.kCenterPointIntent),
    "midpoint": int(PointIntentEnum.kMidPointIntent),
    "start": int(PointIntentEnum.kStartPointIntent),
    "end": int(PointIntentEnum.kEndPointIntent),
    "planar_center": int(PointIntentEnum.kPlanarFaceCenterPointIntent),
}

# DerivedPartMirrorPlaneEnum (verified RxInventor.tlb)
_DERIVED_MIRROR_XY = 27393
_DERIVED_MIRROR_YZ = 27394
_DERIVED_MIRROR_XZ = 27395

_SUPPORTED_IMPORT_EXTS: frozenset[str] = frozenset(
    {".stp", ".step", ".igs", ".iges", ".sat", ".x_t", ".x_b"}
)


def _rebuild_assembly(doc: Any, action_label: str) -> None:
    try:
        doc.Update2(True)
    except Exception as exc:
        hr, msg = format_com_error(exc)
        raise InventorHandlerError(
            ErrorCode.REBUILD_FAILED,
            f"Assembly rebuild failed during '{action_label}': {msg}",
            details={"action": action_label, "hresult": hr, "com_message": msg},
        ) from exc


def _occ_position_mm(occ: Any) -> list[float]:
    pt = occ.Transformation.Translation
    return [
        round(float(pt.X) * 10.0, 6),
        round(float(pt.Y) * 10.0, 6),
        round(float(pt.Z) * 10.0, 6),
    ]


def _find_named_item(coll: Any, name: str, kind_label: str) -> Any:
    if not name or not name.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"{kind_label} name must be a non-empty string.",
        )
    target = name.strip()
    lowered = target.lower()
    for item in iter_com_collection(coll):
        iname = str(getattr(item, "Name", "") or "")
        if iname == target:
            return item
    for item in iter_com_collection(coll):
        iname = str(getattr(item, "Name", "") or "")
        if iname.lower() == lowered:
            return item
    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"{kind_label} '{name}' was not found.",
        details={"name": name, "kind": kind_label},
    )


def _apply_occurrence_transform(occ: Any, mat: Any) -> None:
    try:
        occ.Transformation = mat
        return
    except Exception:
        pass
    try:
        occ.SetTransformWithoutConstraints(mat)
    except Exception as exc:
        hr, msg = format_com_error(exc)
        raise InventorHandlerError(
            ErrorCode.COM_ERROR,
            f"Failed to transform occurrence '{getattr(occ, 'Name', '')}': {msg}",
            details={"hresult": hr, "com_message": msg},
        ) from exc


# ---------------------------------------------------------------------------
# Tool 24: manage_assembly_components
# ---------------------------------------------------------------------------

def handle_manage_assembly_components(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_ASSEMBLY_COMPONENTS`` (CoW-protected)."""
    action = str(params["action"])
    component_path = params.get("component_path")
    occurrence_name = params.get("occurrence_name")
    position_mm = params.get("position_mm")
    rotation_deg = params.get("rotation_deg")
    relative = bool(params.get("relative", False))
    replace_all = bool(params.get("replace_all", False))
    grounded = params.get("grounded")
    suppressed = params.get("suppressed")
    visible = params.get("visible")
    bom_structure = params.get("bom_structure")
    skip_document_save = bool(params.get("skip_document_save", True))

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
        comp_def = doc.ComponentDefinition
        tg = app.TransientGeometry

        target_occ: Any = None
        final_occ_name: str | None = occurrence_name

        if action == "place":
            if not component_path:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "component_path is required when action='place'.",
                )
            comp_file = validate_user_path(str(component_path), ctx)
            if not comp_file.is_file():
                raise InventorHandlerError(
                    ErrorCode.MODEL_NOT_FOUND,
                    f"Component file does not exist on disk: '{comp_file}'.",
                    details={"component_path": str(comp_file)},
                )
            mat = create_matrix_mm_deg(tg, position_mm, rotation_deg)
            target_occ = comp_def.Occurrences.Add(str(comp_file), mat)
            if occurrence_name:
                try:
                    target_occ.Name = str(occurrence_name)
                except Exception as exc:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Failed to rename placed occurrence to '{occurrence_name}': {exc}",
                    ) from exc
            if grounded is not None:
                target_occ.Grounded = bool(grounded)
            if visible is not None:
                target_occ.Visible = bool(visible)
            if bom_structure is not None:
                target_occ.BOMStructure = _BOM_STRUCTURE_MAP[str(bom_structure)]
            if suppressed is True:
                target_occ.Suppress(skip_document_save)
            final_occ_name = str(target_occ.Name)

        elif action == "replace":
            if not occurrence_name or not component_path:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Both occurrence_name and component_path are required when action='replace'.",
                )
            comp_file = validate_user_path(str(component_path), ctx)
            if not comp_file.is_file():
                raise InventorHandlerError(
                    ErrorCode.MODEL_NOT_FOUND,
                    f"Replacement component file does not exist on disk: '{comp_file}'.",
                    details={"component_path": str(comp_file)},
                )
            target_occ = resolve_occurrence(comp_def, str(occurrence_name))
            try:
                target_occ.Replace(str(comp_file), replace_all)
            except Exception:
                target_occ.Replace2(str(comp_file), replace_all, False, True)
            final_occ_name = str(target_occ.Name)

        elif action == "delete":
            if not occurrence_name:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "occurrence_name is required when action='delete'.",
                )
            target_occ = resolve_occurrence(comp_def, str(occurrence_name))
            final_occ_name = str(target_occ.Name)
            try:
                target_occ.Delete2(skip_document_save)
            except Exception:
                target_occ.Delete()
            target_occ = None

        elif action == "transform":
            if not occurrence_name:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "occurrence_name is required when action='transform'.",
                )
            if position_mm is None and rotation_deg is None:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "At least one of position_mm or rotation_deg is required when action='transform'.",
                )
            target_occ = resolve_occurrence(comp_def, str(occurrence_name))
            delta_or_abs = create_matrix_mm_deg(tg, position_mm, rotation_deg)
            if relative:
                new_mat = target_occ.Transformation.Copy()
                new_mat.PreMultiplyBy(delta_or_abs)
            else:
                new_mat = delta_or_abs
            _apply_occurrence_transform(target_occ, new_mat)
            final_occ_name = str(target_occ.Name)

        elif action == "set_state":
            if not occurrence_name:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "occurrence_name is required when action='set_state'.",
                )
            if all(v is None for v in (grounded, suppressed, visible, bom_structure)):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "At least one of grounded, suppressed, visible, or bom_structure must be provided.",
                )
            target_occ = resolve_occurrence(comp_def, str(occurrence_name))
            if suppressed is False and bool(getattr(target_occ, "Suppressed", False)):
                target_occ.Unsuppress()
            if grounded is not None:
                target_occ.Grounded = bool(grounded)
            if visible is not None:
                target_occ.Visible = bool(visible)
            if bom_structure is not None:
                target_occ.BOMStructure = _BOM_STRUCTURE_MAP[str(bom_structure)]
            if suppressed is True and not bool(getattr(target_occ, "Suppressed", False)):
                target_occ.Suppress(skip_document_save)
            final_occ_name = str(target_occ.Name)

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported component action '{action}'.",
            )

        _rebuild_assembly(doc, action)

        occs_list = _collect_occurrences(
            comp_def.Occurrences,
            depth=1,
            max_depth=3,
            max_items=200,
            counter=[0],
        )

        occ_grounded: bool | None = None
        occ_suppressed: bool | None = None
        occ_visible: bool | None = None
        occ_bom: str | None = None
        occ_pos: list[float] | None = None

        if target_occ is not None:
            with contextlib.suppress(Exception):
                occ_suppressed = bool(target_occ.Suppressed)
            with contextlib.suppress(Exception):
                occ_grounded = bool(target_occ.Grounded)
            with contextlib.suppress(Exception):
                occ_visible = bool(target_occ.Visible)
            with contextlib.suppress(Exception):
                occ_bom = BOM_STRUCTURE_NAMES.get(int(target_occ.BOMStructure), "normal")
            if not occ_suppressed:
                with contextlib.suppress(Exception):
                    occ_pos = _occ_position_mm(target_occ)

        return {
            "action": action,
            "occurrence_name": final_occ_name,
            "occurrence_count": int(comp_def.Occurrences.Count),
            "grounded": occ_grounded,
            "suppressed": occ_suppressed,
            "visible": occ_visible,
            "bom_structure": occ_bom,
            "position_mm": occ_pos,
            "occurrences": occs_list,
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
# Tool 25: manage_assembly_relationships
# ---------------------------------------------------------------------------

def _resolve_joint_origin(doc: Any, comp_def: Any, origin_raw: Any, label: str) -> tuple[Any, JointOriginSpec]:
    if origin_raw is None:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"{label} is required when action='add_joint'.",
        )
    spec = (
        origin_raw
        if isinstance(origin_raw, JointOriginSpec)
        else JointOriginSpec.model_validate(origin_raw)
    )
    geom_sel = spec.geometry
    if spec.occurrence_name and not geom_sel.occurrence_name:
        geom_sel = geom_sel.model_copy(update={"occurrence_name": spec.occurrence_name})
    geom = resolve_entity_selector(doc, geom_sel)

    intent_val: int | None = None
    if spec.intent is not None:
        intent_val = _POINT_INTENT_MAP.get(spec.intent)
    else:
        with contextlib.suppress(Exception):
            if int(getattr(geom, "SurfaceType", 0)) == int(SurfaceTypeEnum.kPlaneSurface):
                intent_val = int(PointIntentEnum.kPlanarFaceCenterPointIntent)

    if intent_val is not None:
        try:
            return comp_def.CreateGeometryIntent(geom, intent_val), spec
        except Exception:
            pass
    try:
        return comp_def.CreateGeometryIntent(geom), spec
    except Exception:
        return geom, spec


def _extract_plane_point_normal_cm(plane_entity: Any) -> tuple[list[float], list[float]]:
    """Extract ``(point_cm, unit_normal)`` from a WorkPlane or planar Face."""
    plane_obj = None
    with contextlib.suppress(Exception):
        plane_obj = plane_entity.Plane
    if plane_obj is None:
        with contextlib.suppress(Exception):
            plane_obj = plane_entity.Geometry

    if plane_obj is None:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "mirror_plane must resolve to a planar WorkPlane or planar Face.",
        )

    rp = plane_obj.RootPoint
    nv = plane_obj.Normal
    p0 = [float(rp.X), float(rp.Y), float(rp.Z)]
    n = [float(nv.X), float(nv.Y), float(nv.Z)]
    mag = math.sqrt(sum(c * c for c in n))
    if mag <= 1e-12:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "mirror_plane has degenerate zero normal vector.",
        )
    return p0, [c / mag for c in n]


def _reflect_vec(v: list[float], n: list[float]) -> list[float]:
    dot = v[0] * n[0] + v[1] * n[1] + v[2] * n[2]
    return [v[i] - 2.0 * dot * n[i] for i in range(3)]


def _reflect_point(p: list[float], p0: list[float], n: list[float]) -> list[float]:
    diff = [p[i] - p0[i] for i in range(3)]
    ref = _reflect_vec(diff, n)
    return [p0[i] + ref[i] for i in range(3)]


def _cross(a: list[float], b: list[float]) -> list[float]:
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _normalize(v: list[float]) -> list[float]:
    mag = math.sqrt(sum(c * c for c in v))
    if mag <= 1e-12:
        return v
    return [c / mag for c in v]


def _build_reflected_rigid_matrix(tg: Any, occ: Any, p0_cm: list[float], n: list[float]) -> Any:
    """Build a valid right-handed (det=+1) mirrored placement matrix for ``occ``."""
    mat = occ.Transformation
    cells = [float(mat.Cell(r, c)) for r in range(1, 5) for c in range(1, 5)]
    # Columns 1,2,3 are local X, Y, Z axes in assembly space; col 4 is translation in cm
    x_orig = [cells[0], cells[4], cells[8]]
    y_orig = [cells[1], cells[5], cells[9]]
    t_orig = [cells[3], cells[7], cells[11]]

    x_ref = _normalize(_reflect_vec(x_orig, n))
    y_ref = _normalize(_reflect_vec(y_orig, n))
    # Cross product guarantees right-handed det = +1 rigid rotation
    z_ref = _normalize(_cross(x_ref, y_ref))
    y_ref = _normalize(_cross(z_ref, x_ref))

    # Reflect the occurrence's bounding-box center if available so asymmetric parts mirror cleanly
    center_orig = t_orig
    with contextlib.suppress(Exception):
        rb = occ.RangeBox
        mn = rb.MinPoint
        mx = rb.MaxPoint
        center_orig = [
            0.5 * (float(mn.X) + float(mx.X)),
            0.5 * (float(mn.Y) + float(mx.Y)),
            0.5 * (float(mn.Z) + float(mx.Z)),
        ]
    center_ref = _reflect_point(center_orig, p0_cm, n)

    # Local offset from origin to center in original frame: c_local = R_orig^T * (center_orig - t_orig)
    z_orig = [cells[2], cells[6], cells[10]]
    delta = [center_orig[i] - t_orig[i] for i in range(3)]
    c_local = [
        sum(x_orig[i] * delta[i] for i in range(3)),
        sum(y_orig[i] * delta[i] for i in range(3)),
        sum(z_orig[i] * delta[i] for i in range(3)),
    ]
    # Place origin so reflected center lands at center_ref: t_ref = center_ref - R_ref * c_local
    t_ref = [
        center_ref[i] - (x_ref[i] * c_local[0] + y_ref[i] * c_local[1] + z_ref[i] * c_local[2])
        for i in range(3)
    ]

    out_mat = tg.CreateMatrix()
    out_mat.SetCoordinateSystem(
        tg.CreatePoint(*t_ref),
        tg.CreateVector(*x_ref),
        tg.CreateVector(*y_ref),
        tg.CreateVector(*z_ref),
    )
    return out_mat


def _pick_mirror_plane_enum(plane_spec: Any, normal: list[float]) -> int:
    if isinstance(plane_spec, str):
        upper = plane_spec.strip().upper()
        if "YZ" in upper:
            return _DERIVED_MIRROR_YZ
        if "XZ" in upper:
            return _DERIVED_MIRROR_XZ
        if "XY" in upper:
            return _DERIVED_MIRROR_XY
    ax = [abs(normal[0]), abs(normal[1]), abs(normal[2])]
    idx = ax.index(max(ax))
    return [_DERIVED_MIRROR_YZ, _DERIVED_MIRROR_XZ, _DERIVED_MIRROR_XY][idx]


def _unique_file_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    if not candidate.exists():
        return candidate
    idx = 1
    while True:
        cand = directory / f"{stem}_{idx}{suffix}"
        if not cand.exists():
            return cand
        idx += 1


def handle_manage_assembly_relationships(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_ASSEMBLY_RELATIONSHIPS`` (CoW-protected)."""
    action = str(params["action"])
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
        comp_def = doc.ComponentDefinition
        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)
        tg = app.TransientGeometry

        rel_name = ""
        health_status = "up_to_date"
        created_occurrences: list[str] = []

        if action == "add_constraint":
            ctype = params.get("constraint_type")
            ent1_spec = params.get("entity_one")
            ent2_spec = params.get("entity_two")
            if not ctype or ent1_spec is None or ent2_spec is None:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "constraint_type, entity_one, and entity_two are required for 'add_constraint'.",
                )
            e1 = resolve_entity_selector(doc, ent1_spec)
            e2 = resolve_entity_selector(doc, ent2_spec)

            offset_raw = params.get("offset_mm")
            offset_cm = parse_length_cm(
                uom, 0.0 if offset_raw is None else offset_raw, doc_units, name="offset_mm"
            )
            angle_raw = params.get("angle_deg")
            angle_rad = parse_angle_rad(
                uom, 0.0 if angle_raw is None else angle_raw, "deg", name="angle_deg"
            )

            constraints = comp_def.Constraints
            if ctype == "mate":
                con = constraints.AddMateConstraint(e1, e2, offset_cm)
            elif ctype == "flush":
                con = constraints.AddFlushConstraint(e1, e2, offset_cm)
            elif ctype == "angle":
                sol_key = str(params.get("angle_solution", "directed")).strip().lower()
                if sol_key not in _ANGLE_SOLUTION_MAP:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Unsupported angle_solution '{sol_key}'.",
                    )
                sol_enum = _ANGLE_SOLUTION_MAP[sol_key]
                ref_vec_spec = params.get("reference_vector_entity")
                if ref_vec_spec is not None:
                    ref_ent = resolve_plane_or_axis(comp_def, ref_vec_spec, doc=doc)
                    con = constraints.AddAngleConstraint(e1, e2, angle_rad, sol_enum, ref_ent)
                else:
                    con = constraints.AddAngleConstraint(e1, e2, angle_rad, sol_enum)
            elif ctype == "tangent":
                inside = bool(params.get("inside_tangency", True))
                con = constraints.AddTangentConstraint(e1, e2, inside, offset_cm)
            elif ctype == "insert":
                opposed = bool(params.get("axes_opposed", True))
                con = constraints.AddInsertConstraint(e1, e2, opposed, offset_cm)
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported constraint_type '{ctype}'.",
                )

            if params.get("constraint_name"):
                con.Name = str(params["constraint_name"])
            _rebuild_assembly(doc, f"add_constraint:{ctype}")
            rel_name = str(con.Name)
            health_status = feature_health_name(con)

        elif action == "edit_constraint":
            cname = str(params.get("constraint_name") or "").strip()
            if not cname:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "constraint_name is required when action='edit_constraint'.",
                )
            con = _find_named_item(comp_def.Constraints, cname, "AssemblyConstraint")
            if params.get("suppressed") is not None:
                con.Suppressed = bool(params["suppressed"])
            if params.get("offset_mm") is not None:
                offset_cm = parse_length_cm(uom, params["offset_mm"], doc_units, name="offset_mm")
                if hasattr(con, "Offset"):
                    con.Offset.Value = offset_cm
                elif hasattr(con, "Distance"):
                    con.Distance.Value = offset_cm
                else:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Constraint '{cname}' does not expose an Offset or Distance parameter.",
                    )
            if params.get("angle_deg") is not None:
                angle_rad = parse_angle_rad(uom, params["angle_deg"], "deg", name="angle_deg")
                if hasattr(con, "Angle"):
                    con.Angle.Value = angle_rad
                else:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Constraint '{cname}' does not expose an Angle parameter.",
                    )
            _rebuild_assembly(doc, "edit_constraint")
            rel_name = str(con.Name)
            health_status = feature_health_name(con)

        elif action == "delete_constraint":
            cname = str(params.get("constraint_name") or "").strip()
            if not cname:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "constraint_name is required when action='delete_constraint'.",
                )
            con = _find_named_item(comp_def.Constraints, cname, "AssemblyConstraint")
            rel_name = str(con.Name)
            con.Delete()
            _rebuild_assembly(doc, "delete_constraint")

        elif action == "add_joint":
            jtype = str(params.get("joint_type") or "").strip().lower()
            if jtype not in _JOINT_TYPE_MAP:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Valid joint_type is required when action='add_joint', got {jtype!r}.",
                )
            gi1, spec1 = _resolve_joint_origin(doc, comp_def, params.get("origin_one"), "origin_one")
            gi2, spec2 = _resolve_joint_origin(doc, comp_def, params.get("origin_two"), "origin_two")

            joints = comp_def.Joints
            jdef = joints.CreateAssemblyJointDefinition(_JOINT_TYPE_MAP[jtype], gi1, gi2)
            if spec1.origin_type == "offset":
                x1 = parse_length_cm(uom, spec1.x_offset_mm, doc_units, name="origin_one.x_offset_mm")
                y1 = parse_length_cm(uom, spec1.y_offset_mm, doc_units, name="origin_one.y_offset_mm")
                jdef.SetOriginOneAsOffset(x1, y1)
            if spec2.origin_type == "offset":
                x2 = parse_length_cm(uom, spec2.x_offset_mm, doc_units, name="origin_two.x_offset_mm")
                y2 = parse_length_cm(uom, spec2.y_offset_mm, doc_units, name="origin_two.y_offset_mm")
                jdef.SetOriginTwoAsOffset(x2, y2)
            if params.get("flip_origin_direction") is not None:
                jdef.FlipOriginDirection = bool(params["flip_origin_direction"])
            if params.get("flip_alignment_direction") is not None:
                jdef.FlipAlignmentDirection = bool(params["flip_alignment_direction"])

            joint = joints.Add(jdef)
            if params.get("joint_name"):
                joint.Name = str(params["joint_name"])
            _rebuild_assembly(doc, f"add_joint:{jtype}")
            rel_name = str(joint.Name)
            health_status = feature_health_name(joint)

        elif action == "delete_joint":
            jname = str(params.get("joint_name") or "").strip()
            if not jname:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "joint_name is required when action='delete_joint'.",
                )
            joint = _find_named_item(comp_def.Joints, jname, "AssemblyJoint")
            rel_name = str(joint.Name)
            joint.Delete()
            _rebuild_assembly(doc, "delete_joint")

        elif action == "add_pattern":
            ptype = str(params.get("pattern_type") or "").strip().lower()
            parent_names = list(params.get("parent_occurrences") or [])
            axis_or_dir1 = params.get("axis_or_dir1")
            if ptype not in ("rectangular", "circular") or not parent_names or axis_or_dir1 is None:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "pattern_type ('rectangular'|'circular'), parent_occurrences, and axis_or_dir1 are required.",
                )
            parent_set: set[str] = set()
            parents_coll = app.TransientObjects.CreateObjectCollection()
            for pname in parent_names:
                occ = resolve_occurrence(comp_def, str(pname))
                parents_coll.Add(occ)
                parent_set.add(str(occ.Name))

            dir1_ent = resolve_plane_or_axis(comp_def, axis_or_dir1, doc=doc)
            count1 = int(params.get("count1", 2))
            dir1_natural = bool(params.get("dir1_natural", True))

            if ptype == "rectangular":
                col_offset_cm = parse_length_cm(
                    uom, params.get("spacing1_mm_or_deg", 10.0), doc_units, name="spacing1_mm_or_deg"
                )
                count2 = int(params.get("count2", 1))
                row_offset_cm = parse_length_cm(
                    uom, params.get("spacing2_mm", 0.0), doc_units, name="spacing2_mm"
                )
                dir2_natural = bool(params.get("dir2_natural", True))
                dir2_spec = params.get("dir2")
                if dir2_spec is not None:
                    dir2_ent = resolve_plane_or_axis(comp_def, dir2_spec, doc=doc)
                else:
                    # Pick an orthogonal origin axis when single-direction pattern
                    dir1_name = str(getattr(dir1_ent, "Name", "")).upper()
                    dir2_ent = comp_def.WorkAxes.Item(2 if "X" in dir1_name else 1)

                pat = comp_def.OccurrencePatterns.AddRectangularPattern(
                    parents_coll,
                    dir1_ent,
                    dir1_natural,
                    col_offset_cm,
                    count1,
                    dir2_ent,
                    dir2_natural,
                    row_offset_cm,
                    count2,
                )
            else:
                angle_rad = parse_angle_rad(
                    uom, params.get("spacing1_mm_or_deg", 90.0), "deg", name="spacing1_mm_or_deg"
                )
                pat = comp_def.OccurrencePatterns.AddCircularPattern(
                    parents_coll,
                    dir1_ent,
                    dir1_natural,
                    angle_rad,
                    count1,
                )

            if params.get("pattern_name"):
                pat.Name = str(params["pattern_name"])
            _rebuild_assembly(doc, f"add_pattern:{ptype}")
            rel_name = str(pat.Name)
            health_status = feature_health_name(pat)
            with contextlib.suppress(Exception):
                for elem in iter_com_collection(pat.OccurrencePatternElements):
                    for o in iter_com_collection(elem.Occurrences):
                        oname = str(o.Name)
                        if oname not in parent_set:
                            created_occurrences.append(oname)

        elif action == "mirror_components":
            plane_spec = params.get("mirror_plane")
            occ_names = list(params.get("mirror_occurrences") or params.get("parent_occurrences") or [])
            mirror_mode = str(params.get("mirror_mode", "reuse_transformed"))
            if plane_spec is None or not occ_names:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "mirror_plane and mirror_occurrences (or parent_occurrences) are required.",
                )

            plane_ent = resolve_plane_or_axis(
                comp_def, plane_spec, allow_axis=False, allow_edge=False, doc=doc
            )
            p0_cm, n = _extract_plane_point_normal_cm(plane_ent)

            if mirror_mode == "reuse_transformed":
                for occ_name in occ_names:
                    src_occ = resolve_occurrence(comp_def, str(occ_name))
                    mir_mat = _build_reflected_rigid_matrix(tg, src_occ, p0_cm, n)
                    try:
                        new_occ = comp_def.Occurrences.AddByComponentDefinition(
                            src_occ.Definition, mir_mat
                        )
                    except Exception:
                        src_path = str(src_occ.Definition.Document.FullFileName or "")
                        if not src_path:
                            raise
                        new_occ = comp_def.Occurrences.Add(src_path, mir_mat)
                    with contextlib.suppress(Exception):
                        new_occ.Grounded = bool(src_occ.Grounded)
                    created_occurrences.append(str(new_occ.Name))
                rel_name = f"MirrorReuse({len(created_occurrences)})"

            elif mirror_mode == "create_mirrored_parts":
                mir_dir_raw = params.get("mirrored_output_dir")
                if mir_dir_raw:
                    out_dir = validate_user_path(str(mir_dir_raw), ctx)
                elif output_path:
                    out_dir = validate_user_path(str(output_path), ctx).parent
                else:
                    doc_full = str(getattr(doc, "FullFileName", "") or "")
                    if doc_full:
                        out_dir = Path(doc_full).parent
                    else:
                        raise InventorHandlerError(
                            ErrorCode.INVALID_PARAMETER,
                            "mirrored_output_dir is required for unsaved assemblies in 'create_mirrored_parts' mode.",
                        )
                out_dir.mkdir(parents=True, exist_ok=True)
                mirror_plane_enum = _pick_mirror_plane_enum(plane_spec, n)
                local_signs = {
                    _DERIVED_MIRROR_YZ: (-1.0, 1.0, 1.0),
                    _DERIVED_MIRROR_XZ: (1.0, -1.0, 1.0),
                    _DERIVED_MIRROR_XY: (1.0, 1.0, -1.0),
                }[mirror_plane_enum]

                for occ_name in occ_names:
                    src_occ = resolve_occurrence(comp_def, str(occ_name))
                    if int(src_occ.DefinitionDocumentType) != int(DocumentTypeEnum.kPartDocumentObject):
                        raise InventorHandlerError(
                            ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
                            f"create_mirrored_parts only supports part (.ipt) occurrences, got '{occ_name}'.",
                        )
                    src_full = str(src_occ.Definition.Document.FullFileName or "")
                    if not src_full or not Path(src_full).is_file():
                        raise InventorHandlerError(
                            ErrorCode.MODEL_NOT_FOUND,
                            f"Source part for '{occ_name}' must be saved on disk before creating a mirrored derived part.",
                        )

                    mir_path = _unique_file_path(
                        out_dir, f"{Path(src_full).stem}_mirrored", ".ipt"
                    )
                    tmpl = app.FileManager.GetTemplateFile(
                        int(DocumentTypeEnum.kPartDocumentObject)
                    )
                    new_part = app.Documents.Add(
                        int(DocumentTypeEnum.kPartDocumentObject), tmpl, False
                    )
                    try:
                        pdef = new_part.ComponentDefinition
                        dp_comps = pdef.ReferenceComponents.DerivedPartComponents
                        dp_def = dp_comps.CreateUniformScaleDef(src_full)
                        dp_def.Mirror = True
                        dp_def.MirrorPlane = mirror_plane_enum
                        dp_comps.Add(dp_def)
                        new_part.Update2(True)
                        with file_write_lock(mir_path, ctx):
                            new_part.SaveAs(str(mir_path), False)
                    finally:
                        with contextlib.suppress(Exception):
                            new_part.Close(True)

                    # Place derived mirrored part preserving reflected orientation & translation:
                    # R_place = R_plane * R_orig * S_local (det = +1), t_place = reflect(t_orig, p0, n)
                    src_mat = src_occ.Transformation
                    cells = [float(src_mat.Cell(r, c)) for r in range(1, 5) for c in range(1, 5)]
                    x_orig = [cells[0], cells[4], cells[8]]
                    y_orig = [cells[1], cells[5], cells[9]]
                    t_orig = [cells[3], cells[7], cells[11]]

                    x_s = [local_signs[0] * c for c in x_orig]
                    y_s = [local_signs[1] * c for c in y_orig]
                    x_place = _normalize(_reflect_vec(x_s, n))
                    y_place = _normalize(_reflect_vec(y_s, n))
                    z_place = _normalize(_cross(x_place, y_place))
                    y_place = _normalize(_cross(z_place, x_place))

                    p0_eff = p0_cm if any(abs(c) > 1e-9 for c in p0_cm) else [0.0, 0.0, 0.0]
                    t_place = _reflect_point(t_orig, p0_eff, n)

                    place_mat = tg.CreateMatrix()
                    place_mat.SetCoordinateSystem(
                        tg.CreatePoint(*t_place),
                        tg.CreateVector(*x_place),
                        tg.CreateVector(*y_place),
                        tg.CreateVector(*z_place),
                    )
                    new_occ = comp_def.Occurrences.Add(str(mir_path), place_mat)
                    with contextlib.suppress(Exception):
                        new_occ.Grounded = bool(src_occ.Grounded)
                    created_occurrences.append(str(new_occ.Name))
                rel_name = f"MirrorDerived({len(created_occurrences)})"
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported mirror_mode '{mirror_mode}'.",
                )

            _rebuild_assembly(doc, "mirror_components")

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported relationship action '{action}'.",
            )

        joint_count = 0
        with contextlib.suppress(Exception):
            joint_count = int(comp_def.Joints.Count)

        return {
            "action": action,
            "relationship_name": rel_name,
            "health_status": health_status,
            "created_occurrences": created_occurrences,
            "constraint_count": int(comp_def.Constraints.Count),
            "joint_count": joint_count,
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
# Tool 26: analyze_assembly
# ---------------------------------------------------------------------------

def _collect_analysis_occurrences(
    app: Any,
    comp_def: Any,
    names: list[str] | None,
    include_subassemblies_as_single: bool,
) -> Any:
    coll = app.TransientObjects.CreateObjectCollection()
    if names:
        for name in names:
            occ = resolve_occurrence(comp_def, str(name))
            if bool(getattr(occ, "Suppressed", False)):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Occurrence '{name}' is suppressed and cannot be analyzed.",
                )
            coll.Add(occ)
        return coll

    source = (
        comp_def.Occurrences
        if include_subassemblies_as_single
        else comp_def.Occurrences.AllLeafOccurrences()
    )
    for occ in iter_com_collection(source):
        if not bool(getattr(occ, "Suppressed", False)):
            coll.Add(occ)
    return coll


def _vectors_to_list(vecs_obj: Any) -> list[list[float]]:
    if vecs_obj is None:
        return []
    out: list[list[float]] = []
    with contextlib.suppress(Exception):
        for v in iter_com_collection(vecs_obj):
            out.append([round(float(v.X), 6), round(float(v.Y), 6), round(float(v.Z), 6)])
    return out


def _read_occurrence_dof(occ: Any) -> tuple[int, list[list[float]], int, list[list[float]]]:
    """Read ``ComponentOccurrence.GetDegreesOfFreedom`` across early/late COM bindings."""
    # Early-bound tuple return
    try:
        res = occ.GetDegreesOfFreedom()
        if isinstance(res, tuple) and len(res) >= 4:
            t_cnt, t_vecs, r_cnt, r_vecs = res[0], res[1], res[2], res[3]
            return (
                int(t_cnt),
                _vectors_to_list(t_vecs),
                int(r_cnt),
                _vectors_to_list(r_vecs),
            )
    except Exception:
        pass

    # Late-bound VT_BYREF VARIANT parameters
    t_cnt_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    t_vecs_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)
    r_cnt_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    r_vecs_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)
    dof_center_var = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None)

    occ.GetDegreesOfFreedom(
        t_cnt_var,
        t_vecs_var,
        r_cnt_var,
        r_vecs_var,
        dof_center_var,
    )
    return (
        int(t_cnt_var.value or 0),
        _vectors_to_list(t_vecs_var.value),
        int(r_cnt_var.value or 0),
        _vectors_to_list(r_vecs_var.value),
    )


def _iter_all_bom_rows(bom_rows: Any) -> list[Any]:
    rows: list[Any] = []
    for row in iter_com_collection(bom_rows):
        rows.append(row)
        with contextlib.suppress(Exception):
            child_rows = getattr(row, "ChildRows", None)
            if child_rows is not None and int(child_rows.Count) > 0:
                rows.extend(_iter_all_bom_rows(child_rows))
    return rows


def _bom_row_matches(row: Any, key: str) -> bool:
    target = key.strip().lower()
    if not target:
        return False

    # 1. ItemNumber
    with contextlib.suppress(Exception):
        if str(getattr(row, "ItemNumber", "") or "").strip().lower() == target:
            return True

    # 2. ComponentOccurrences names on BOMRow
    with contextlib.suppress(Exception):
        for occ in iter_com_collection(row.ComponentOccurrences):
            if str(getattr(occ, "Name", "") or "").strip().lower() == target:
                return True

    # 3. ReferencedFileDescriptor / ComponentDefinitions FullFileName or filename
    candidates: list[str] = []
    with contextlib.suppress(Exception):
        rfd = getattr(row, "ReferencedFileDescriptor", None)
        if rfd is not None:
            candidates.append(str(getattr(rfd, "FullFileName", "") or ""))
    with contextlib.suppress(Exception):
        defs = row.ComponentDefinitions
        if defs is not None and int(defs.Count) > 0:
            cdoc = defs.Item(1).Document
            candidates.append(str(getattr(cdoc, "FullFileName", "") or ""))
            candidates.append(str(getattr(cdoc, "DisplayName", "") or ""))

    for cand in candidates:
        if not cand:
            continue
        low = cand.strip().lower()
        if low == target:
            return True
        p = Path(cand)
        if p.name.lower() == target or p.stem.lower() == target:
            return True
    return False


def handle_analyze_assembly(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.ANALYZE_ASSEMBLY`` (read-only for interference/dof; CoW for edit_bom)."""
    action = str(params["action"])
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action == "interference":
        occurrences_one = params.get("occurrences_one")
        occurrences_two = params.get("occurrences_two")
        include_sub = bool(params.get("include_subassemblies_as_single", True))

        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
            app = ctx.app
            assert app is not None
            comp_def = doc.ComponentDefinition

            set1 = _collect_analysis_occurrences(app, comp_def, occurrences_one, include_sub)
            set2 = (
                _collect_analysis_occurrences(app, comp_def, occurrences_two, include_sub)
                if occurrences_two is not None
                else None
            )

            interferences: list[dict[str, Any]] = []
            if int(set1.Count) > 0 and (
                (set2 is None and int(set1.Count) >= 2) or (set2 is not None and int(set2.Count) > 0)
            ):
                results = (
                    comp_def.AnalyzeInterference(set1)
                    if set2 is None
                    else comp_def.AnalyzeInterference(set1, set2)
                )
                for idx, item in enumerate(iter_com_collection(results), start=1):
                    c = item.Centroid
                    interferences.append(
                        {
                            "index": idx,
                            "occurrence_one": str(item.OccurrenceOne.Name),
                            "occurrence_two": str(item.OccurrenceTwo.Name),
                            "volume_mm3": round(float(item.Volume) * 1000.0, 6),
                            "centroid_mm": [
                                round(float(c.X) * 10.0, 6),
                                round(float(c.Y) * 10.0, 6),
                                round(float(c.Z) * 10.0, 6),
                            ],
                        }
                    )

            return {
                "action": "interference",
                "display_name": str(doc.DisplayName),
                "interference_count": len(interferences),
                "interferences": interferences,
                "worker_status": ctx.worker_status_dict(),
            }

    if action == "dof":
        occurrences_one = params.get("occurrences_one")
        include_sub = bool(params.get("include_subassemblies_as_single", True))

        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
            comp_def = doc.ComponentDefinition

            target_occs: list[Any] = []
            if occurrences_one:
                target_occs = [resolve_occurrence(comp_def, str(n)) for n in occurrences_one]
            else:
                src = (
                    comp_def.Occurrences
                    if include_sub
                    else comp_def.Occurrences.AllLeafOccurrences()
                )
                target_occs = list(iter_com_collection(src))

            dof_summary: list[dict[str, Any]] = []
            fully_cnt = 0
            under_cnt = 0

            for occ in target_occs:
                suppressed = bool(getattr(occ, "Suppressed", False))
                grounded = bool(getattr(occ, "Grounded", False))
                if suppressed:
                    dof_summary.append(
                        {
                            "occurrence_name": str(occ.Name),
                            "suppressed": True,
                            "grounded": grounded,
                            "translation_dof": 0,
                            "rotation_dof": 0,
                            "total_dof": 0,
                            "translation_vectors": [],
                            "rotation_vectors": [],
                            "is_fully_constrained": False,
                        }
                    )
                    continue

                t_cnt, t_vecs, r_cnt, r_vecs = _read_occurrence_dof(occ)
                total = t_cnt + r_cnt
                is_full = total == 0
                if is_full:
                    fully_cnt += 1
                else:
                    under_cnt += 1
                dof_summary.append(
                    {
                        "occurrence_name": str(occ.Name),
                        "suppressed": False,
                        "grounded": grounded,
                        "translation_dof": t_cnt,
                        "rotation_dof": r_cnt,
                        "total_dof": total,
                        "translation_vectors": t_vecs,
                        "rotation_vectors": r_vecs,
                        "is_fully_constrained": is_full,
                    }
                )

            return {
                "action": "dof",
                "display_name": str(doc.DisplayName),
                "dof_summary": dof_summary,
                "fully_constrained_count": fully_cnt,
                "under_constrained_count": under_cnt,
                "worker_status": ctx.worker_status_dict(),
            }

    if action == "edit_bom":
        bom_updates = list(params.get("bom_updates") or [])
        if not bom_updates:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "bom_updates must be non-empty when action='edit_bom'.",
            )
        bom_view_type = str(params.get("bom_view_type", "structured"))
        target_view_enum = {
            "structured": int(BOMViewTypeEnum.kStructuredBOMViewType),
            "parts_only": int(BOMViewTypeEnum.kPartsOnlyBOMViewType),
        }.get(bom_view_type)
        if target_view_enum is None:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported bom_view_type '{bom_view_type}'.",
            )

        def _mutator(app: Any, doc: Any) -> dict[str, Any]:
            del app
            require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
            comp_def = doc.ComponentDefinition
            bom = comp_def.BOM

            if bom_view_type == "structured" and not bool(bom.StructuredViewEnabled):
                bom.StructuredViewEnabled = True
            elif bom_view_type == "parts_only" and not bool(bom.PartsOnlyViewEnabled):
                bom.PartsOnlyViewEnabled = True

            target_view = None
            for bv in iter_com_collection(bom.BOMViews):
                if int(bv.ViewType) == target_view_enum:
                    target_view = bv
                    break
            if target_view is None:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"BOM view '{bom_view_type}' not found on '{doc.DisplayName}'.",
                )

            all_rows = _iter_all_bom_rows(target_view.BOMRows)
            updated_count = 0

            for upd in bom_updates:
                key = str(upd["occurrence_name_or_file"]).strip()
                matched_rows = [r for r in all_rows if _bom_row_matches(r, key)]

                # Also locate assembly occurrence by name or referenced file (strictly assembly-level!)
                matched_occs: list[Any] = []
                for occ in iter_com_collection(comp_def.Occurrences):
                    oname = str(getattr(occ, "Name", "") or "")
                    rfile = ""
                    with contextlib.suppress(Exception):
                        rfile = str(occ.ReferencedDocumentDescriptor.FullDocumentName or "")
                    if (
                        oname.lower() == key.lower()
                        or (rfile and (rfile.lower() == key.lower() or Path(rfile).name.lower() == key.lower() or Path(rfile).stem.lower() == key.lower()))
                    ):
                        matched_occs.append(occ)

                if not matched_rows and not matched_occs:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        f"No BOMRow or Occurrence matched '{key}' in '{doc.DisplayName}'.",
                        details={"occurrence_name_or_file": key},
                    )

                item_number = upd.get("item_number")
                bom_struct = upd.get("bom_structure")
                qty_override = upd.get("quantity_override")

                # Assembly-level occurrence BOMStructure override first (never mutates child ComponentDefinition on disk)
                occ_bom_updated = False
                if bom_struct is not None:
                    bom_enum_val = _BOM_STRUCTURE_MAP[str(bom_struct)]
                    if not matched_occs and matched_rows:
                        row_doc_names: set[str] = set()
                        for row in matched_rows:
                            with contextlib.suppress(Exception):
                                for cd in iter_com_collection(row.ComponentDefinitions):
                                    with contextlib.suppress(Exception):
                                        fn = str(cd.Document.FullFileName or "").lower()
                                        if fn:
                                            row_doc_names.add(fn)
                        if row_doc_names:
                            for occ in iter_com_collection(comp_def.Occurrences):
                                rfile = ""
                                with contextlib.suppress(Exception):
                                    rfile = str(occ.ReferencedDocumentDescriptor.FullDocumentName or "").lower()
                                if rfile and rfile in row_doc_names:
                                    matched_occs.append(occ)
                    for occ in matched_occs:
                        try:
                            occ.BOMStructure = bom_enum_val
                            occ_bom_updated = True
                        except Exception:
                            pass

                for row in matched_rows:
                    if item_number is not None:
                        row.ItemNumber = str(item_number)
                        with contextlib.suppress(Exception):
                            row.ItemNumberLocked = True
                    if bom_struct is not None and not occ_bom_updated:
                        row.BOMStructure = _BOM_STRUCTURE_MAP[str(bom_struct)]
                    if qty_override is not None:
                        try:
                            row.TotalQuantity = str(qty_override)
                        except pywintypes.com_error as exc:
                            hr, msg = format_com_error(exc)
                            raise InventorHandlerError(
                                ErrorCode.INVALID_PARAMETER,
                                f"Cannot set quantity_override on BOM view '{bom_view_type}' for '{key}': {msg}",
                                details={
                                    "bom_view_type": bom_view_type,
                                    "quantity_override": qty_override,
                                    "hresult": hr,
                                    "com_message": msg,
                                },
                            ) from exc

                updated_count += 1

            _rebuild_assembly(doc, "edit_bom")
            return {
                "action": "edit_bom",
                "bom_updated_count": updated_count,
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

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported analyze_assembly action '{action}'.",
    )


# ---------------------------------------------------------------------------
# Tool 27: manage_assembly_views_and_import
# ---------------------------------------------------------------------------

def _get_rep_collection_and_active(comp_def: Any, action: str) -> tuple[Any, str | None]:
    if action == "design_view":
        rm = comp_def.RepresentationsManager
        coll = rm.DesignViewRepresentations
        active = None
        with contextlib.suppress(Exception):
            active = str(rm.ActiveDesignViewRepresentation.Name)
        return coll, active
    if action == "positional_rep":
        rm = comp_def.RepresentationsManager
        coll = rm.PositionalRepresentations
        active = None
        with contextlib.suppress(Exception):
            active = str(rm.ActivePositionalRepresentation.Name)
        return coll, active
    if action == "model_state":
        coll = comp_def.ModelStates
        active = None
        with contextlib.suppress(Exception):
            active = str(coll.ActiveModelState.Name)
        return coll, active
    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported representation action '{action}'.",
    )


def _open_foreign_cad_document(app: Any, import_path: Path) -> Any:
    """Open STEP/IGES/SAT/Parasolid via ``TranslatorAddIn.Open`` (never ``OpenWithOptions``)."""
    ext = import_path.suffix.lower()
    fmt_by_ext = {
        ".stp": "step",
        ".step": "step",
        ".igs": "iges",
        ".iges": "iges",
        ".sat": "sat",
        ".x_t": "x_t",
        ".x_b": "x_b",
    }
    fmt = fmt_by_ext.get(ext)
    if fmt and fmt in TRANSLATOR_ADDINS:
        client_id = str(TRANSLATOR_ADDINS[fmt]["client_id"])
        with contextlib.suppress(Exception):
            addin = app.ApplicationAddIns.ItemById(client_id)
            if addin is not None:
                if not bool(getattr(addin, "Activated", False)):
                    addin.Activate()
                trans_ctx = app.TransientObjects.CreateTranslationContext()
                trans_ctx.Type = int(IOMechanismEnum.kFileBrowseIOMechanism)
                nvm = app.TransientObjects.CreateNameValueMap()
                data_medium = app.TransientObjects.CreateDataMedium()
                data_medium.FileName = str(import_path)
                with contextlib.suppress(Exception):
                    addin.HasOpenOptions(data_medium, trans_ctx, nvm)
                try:
                    doc = addin.Open(data_medium, trans_ctx, nvm)
                    if doc is not None:
                        return doc
                except Exception:
                    out_var = win32com.client.VARIANT(
                        pythoncom.VT_BYREF | pythoncom.VT_DISPATCH, None
                    )
                    addin.Open(data_medium, trans_ctx, nvm, out_var)
                    if out_var.value is not None:
                        return out_var.value

    return app.Documents.Open(str(import_path), False)


def handle_manage_assembly_views_and_import(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_ASSEMBLY_VIEWS_AND_IMPORT``."""
    action = str(params["action"])
    sub_action = str(params.get("sub_action", "list"))
    name = params.get("name")
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action in ("design_view", "positional_rep", "model_state"):
        if sub_action == "list":
            with open_target_document(
                ctx,
                file_path,
                doc_name,
                read_only_open=True,
                verify_sha256_unchanged=True,
            ) as (doc, _opened_temp):
                require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
                coll, active = _get_rep_collection_and_active(doc.ComponentDefinition, action)
                items = [str(item.Name) for item in iter_com_collection(coll)]
                return {
                    "action": action,
                    "sub_action": "list",
                    "items": items,
                    "active_item": active,
                    "display_name": str(doc.DisplayName),
                    "worker_status": ctx.worker_status_dict(),
                }

        if sub_action not in ("create", "activate", "delete"):
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported sub_action '{sub_action}'.",
            )
        if not name or not str(name).strip():
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"name is required for {action} sub_action='{sub_action}'.",
            )
        target_name = str(name).strip()

        def _rep_mutator(app: Any, doc: Any) -> dict[str, Any]:
            del app
            require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
            comp_def = doc.ComponentDefinition
            coll, active_before = _get_rep_collection_and_active(comp_def, action)
            will_save = file_path is not None or output_path is not None or in_place

            if sub_action == "create":
                if action == "model_state":
                    # Ensure Master PositionalRep and Master ModelState are active before adding a ModelState
                    with contextlib.suppress(Exception):
                        rm = comp_def.RepresentationsManager
                        if int(rm.PositionalRepresentations.Count) >= 1:
                            master_pr = rm.PositionalRepresentations.Item(1)
                            if str(rm.ActivePositionalRepresentation.Name) != str(master_pr.Name):
                                master_pr.Activate()
                    with contextlib.suppress(Exception):
                        if bool(getattr(comp_def, "IsModelStateMember", False)) and int(coll.Count) >= 1:
                            coll.Item(1).Activate()
                created = coll.Add(target_name)
                with contextlib.suppress(Exception):
                    created.Activate()
            elif sub_action == "activate":
                item = _find_named_item(coll, target_name, action)
                item.Activate()
            elif sub_action == "delete":
                item = _find_named_item(coll, target_name, action)
                if (
                    active_before is not None
                    and active_before.lower() == str(item.Name).lower()
                    and int(coll.Count) >= 1
                ):
                    with contextlib.suppress(Exception):
                        coll.Item(1).Activate()
                item.Delete()

            _rebuild_assembly(doc, f"{action}:{sub_action}")
            coll_after, active_after = _get_rep_collection_and_active(comp_def, action)
            items = [str(item.Name) for item in iter_com_collection(coll_after)]

            # Inventor 2025 refuses doc.Save() while a non-master PositionalRepresentation is active;
            # switch back to Master (Item(1)) before execute_cow_mutation saves to disk.
            if (
                action == "positional_rep"
                and sub_action in ("create", "activate")
                and will_save
                and int(coll_after.Count) >= 1
            ):
                with contextlib.suppress(Exception):
                    coll_after.Item(1).Activate()

            return {
                "action": action,
                "sub_action": sub_action,
                "items": items,
                "active_item": active_after,
            }

        result, cow_meta = execute_cow_mutation(
            ctx,
            file_path=file_path,
            doc_name=doc_name,
            output_path=output_path,
            in_place=in_place,
            mutator=_rep_mutator,
        )
        return {
            **cow_meta,
            **result,
            "worker_status": ctx.worker_status_dict(),
        }

    if action == "import_cad":
        import_file_raw = params.get("import_file_path")
        if not import_file_raw:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "import_file_path is required when action='import_cad'.",
            )
        import_path = validate_user_path(str(import_file_raw), ctx)
        if not import_path.is_file():
            raise InventorHandlerError(
                ErrorCode.MODEL_NOT_FOUND,
                f"Import CAD file does not exist on disk: '{import_path}'.",
                details={"import_file_path": str(import_path)},
            )
        if import_path.suffix.lower() not in _SUPPORTED_IMPORT_EXTS:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported import CAD extension '{import_path.suffix}'. Supported: {sorted(_SUPPORTED_IMPORT_EXTS)}.",
            )

        import_mode = str(params.get("import_mode", "convert_and_place"))
        converted_output_dir = params.get("converted_output_dir")
        position_mm = params.get("position_mm")
        rotation_deg = params.get("rotation_deg")
        grounded = bool(params.get("grounded", False))

        def _import_mutator(app: Any, doc: Any) -> dict[str, Any]:
            require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
            comp_def = doc.ComponentDefinition
            tg = app.TransientGeometry
            mat = create_matrix_mm_deg(tg, position_mm, rotation_deg)

            if import_mode == "convert_and_place":
                if converted_output_dir:
                    out_dir = validate_user_path(str(converted_output_dir), ctx)
                elif output_path:
                    out_dir = validate_user_path(str(output_path), ctx).parent
                else:
                    doc_full = str(getattr(doc, "FullFileName", "") or "")
                    if doc_full:
                        out_dir = Path(doc_full).parent
                    else:
                        raise InventorHandlerError(
                            ErrorCode.INVALID_PARAMETER,
                            "converted_output_dir (or output_path) is required when importing into an unsaved assembly.",
                        )
                out_dir.mkdir(parents=True, exist_ok=True)

                imported_doc = _open_foreign_cad_document(app, import_path)
                try:
                    ext = (
                        ".iam"
                        if int(imported_doc.DocumentType) == int(DocumentTypeEnum.kAssemblyDocumentObject)
                        else ".ipt"
                    )
                    converted_path = _unique_file_path(
                        out_dir, f"{import_path.stem}_imported", ext
                    )
                    with file_write_lock(converted_path, ctx):
                        imported_doc.SaveAs(str(converted_path), False)
                finally:
                    with contextlib.suppress(Exception):
                        imported_doc.Close(True)

                occ = comp_def.Occurrences.Add(str(converted_path), mat)
                if grounded:
                    occ.Grounded = True
                _rebuild_assembly(doc, "import_cad:convert_and_place")
                return {
                    "action": "import_cad",
                    "sub_action": import_mode,
                    "imported_occurrence_name": str(occ.Name),
                    "imported_file": str(converted_path),
                }

            if import_mode == "anycad_reference":
                pre_names = {
                    str(o.Name) for o in iter_com_collection(comp_def.Occurrences)
                }
                placed_occ: Any = None
                try:
                    imp_comps = comp_def.ImportedComponents
                    imp_def = imp_comps.CreateDefinition(str(import_path))
                    imp_comps.Add(imp_def)
                    for o in iter_com_collection(comp_def.Occurrences):
                        if str(o.Name) not in pre_names:
                            placed_occ = o
                            break
                    if placed_occ is not None and (position_mm is not None or rotation_deg is not None):
                        _apply_occurrence_transform(placed_occ, mat)
                except Exception:
                    placed_occ = comp_def.Occurrences.Add(str(import_path), mat)

                if placed_occ is not None and grounded:
                    placed_occ.Grounded = True
                _rebuild_assembly(doc, "import_cad:anycad_reference")
                return {
                    "action": "import_cad",
                    "sub_action": import_mode,
                    "imported_occurrence_name": str(placed_occ.Name) if placed_occ is not None else None,
                    "imported_file": str(import_path),
                }

            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported import_mode '{import_mode}'.",
            )

        result, cow_meta = execute_cow_mutation(
            ctx,
            file_path=file_path,
            doc_name=doc_name,
            output_path=output_path,
            in_place=in_place,
            mutator=_import_mutator,
        )
        return {
            **cow_meta,
            **result,
            "worker_status": ctx.worker_status_dict(),
        }

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported manage_assembly_views_and_import action '{action}'.",
    )


HANDLERS: dict[BridgeAction, HandlerFn] = {
    BridgeAction.MANAGE_ASSEMBLY_COMPONENTS: handle_manage_assembly_components,
    BridgeAction.MANAGE_ASSEMBLY_RELATIONSHIPS: handle_manage_assembly_relationships,
    BridgeAction.ANALYZE_ASSEMBLY: handle_analyze_assembly,
    BridgeAction.MANAGE_ASSEMBLY_VIEWS_AND_IMPORT: handle_manage_assembly_views_and_import,
}
