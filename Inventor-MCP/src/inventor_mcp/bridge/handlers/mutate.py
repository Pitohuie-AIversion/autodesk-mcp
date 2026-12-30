"""Copy-on-Write protected parametric, metadata, 3D modeling, and iLogic handlers."""

from __future__ import annotations

import contextlib
import math
from typing import Any

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    compute_mass_properties_dict,
    convert_parameter_value_to_units,
    execute_cow_mutation,
    feature_health_name,
    find_open_document,
    get_doc_type_name,
    get_doc_units_str,
    get_unhealthy_features,
    iter_com_collection,
    open_target_document,
    parse_length_cm,
    require_doc_type,
)
from inventor_mcp.bridge.handlers.inspect import _find_property_set, read_iproperties_dict
from inventor_mcp.config import (
    ILOGIC_ADDIN_GUID,
    ORIGIN_WORKPLANE_INDICES,
    PROPSET_USER_DEFINED,
    STANDARD_IPROPERTY_MAP,
    DocumentTypeEnum,
    PartFeatureExtentDirectionEnum,
    PartFeatureOperationEnum,
)
from inventor_mcp.schemas import ErrorCode

_BOOLEAN_MAP: dict[str, int] = {
    "join": int(PartFeatureOperationEnum.kJoinOperation),
    "cut": int(PartFeatureOperationEnum.kCutOperation),
    "new_body": int(PartFeatureOperationEnum.kNewBodyOperation),
    "intersect": int(PartFeatureOperationEnum.kIntersectOperation),
}

_DIRECTION_MAP: dict[str, int] = {
    "positive": int(PartFeatureExtentDirectionEnum.kPositiveExtentDirection),
    "negative": int(PartFeatureExtentDirectionEnum.kNegativeExtentDirection),
    "symmetric": int(PartFeatureExtentDirectionEnum.kSymmetricExtentDirection),
}


def _find_parameter(params_coll: Any, name: str) -> Any | None:
    for p in iter_com_collection(params_coll):
        if str(p.Name) == name:
            return p
    return None


def handle_update_parameters(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.UPDATE_PARAMETERS`` (CoW-protected)."""
    updates = list(params.get("updates") or [])
    if not updates:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "updates must be a non-empty list.",
        )

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))
    create_if_missing = bool(params.get("create_if_missing", False))
    rebuild = bool(params.get("rebuild", True))

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        del app
        doc_type = int(doc.DocumentType)
        if doc_type in (
            int(DocumentTypeEnum.kPartDocumentObject),
            int(DocumentTypeEnum.kAssemblyDocumentObject),
        ):
            params_coll = doc.ComponentDefinition.Parameters
        elif doc_type == int(DocumentTypeEnum.kDrawingDocumentObject):
            params_coll = doc.Parameters
        else:
            raise InventorHandlerError(
                ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
                f"Document type '{get_doc_type_name(doc)}' does not expose Parameters.",
            )

        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)
        updated_records: list[dict[str, Any]] = []

        for upd in updates:
            p_name = str(upd["name"]).strip()
            expr = str(upd["expression"]).strip()
            explicit_units = upd.get("units")
            comment = upd.get("comment")

            if not p_name or not expr:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Parameter update requires non-empty name and expression.",
                )

            existing = _find_parameter(params_coll, p_name)
            if existing is None and not create_if_missing:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Parameter '{p_name}' not found in '{doc.DisplayName}' (set create_if_missing=True to create a UserParameter).",
                    details={"parameter_name": p_name},
                )

            target_units = (
                str(explicit_units).strip()
                if explicit_units
                else (str(existing.Units) if existing is not None else doc_units)
            )
            is_text_or_bool = target_units.lower() in ("text", "boolean")

            if not is_text_or_bool:
                try:
                    parsed_num = float(expr)
                except ValueError:
                    parsed_num = None
                if parsed_num is not None and not math.isfinite(parsed_num):
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Parameter '{p_name}' expression must be finite, got '{expr}'.",
                        details={"parameter_name": p_name, "expression": expr, "units": target_units},
                    )
                try:
                    valid = bool(uom.IsExpressionValid(expr, target_units))
                except Exception:
                    valid = False
                if not valid:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Invalid expression '{expr}' for parameter '{p_name}' (units '{target_units}').",
                        details={"parameter_name": p_name, "expression": expr, "units": target_units},
                    )
                try:
                    eval_val = float(uom.GetValueFromExpression(expr, target_units))
                except Exception as exc:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Failed to evaluate expression '{expr}' for '{p_name}': {exc}",
                        details={"parameter_name": p_name, "expression": expr, "units": target_units},
                    ) from exc
                if not math.isfinite(eval_val):
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Expression '{expr}' for '{p_name}' evaluated to non-finite value {eval_val!r}.",
                        details={"parameter_name": p_name, "expression": expr, "units": target_units},
                    )

            if existing is not None:
                old_expr = str(existing.Expression)
                old_units = str(getattr(existing, "Units", "") or "")
                old_val = convert_parameter_value_to_units(uom, existing.Value, old_expr, old_units)
                try:
                    existing.Expression = expr
                except Exception as exc:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Inventor rejected expression '{expr}' for '{p_name}': {exc}",
                    ) from exc
                if comment is not None:
                    existing.Comment = str(comment)
                param_obj = existing
                created = False
            else:
                old_expr = None
                old_val = None
                try:
                    param_obj = params_coll.UserParameters.AddByExpression(p_name, expr, target_units)
                except Exception as exc:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"Failed to create UserParameter '{p_name}' with '{expr}': {exc}",
                    ) from exc
                if comment is not None:
                    param_obj.Comment = str(comment)
                created = True

            new_expr = str(param_obj.Expression)
            new_units = str(getattr(param_obj, "Units", "") or "")
            new_val = convert_parameter_value_to_units(uom, param_obj.Value, new_expr, new_units)
            updated_records.append(
                {
                    "name": p_name,
                    "old_expression": old_expr,
                    "new_expression": new_expr,
                    "old_value": old_val,
                    "new_value": new_val,
                    "units": new_units,
                    "created": created,
                }
            )

        if rebuild:
            try:
                ok_rebuild = bool(doc.Update2(True))
            except Exception as exc:
                raise InventorHandlerError(
                    ErrorCode.REBUILD_FAILED,
                    f"Model rebuild failed after updating parameters: {exc}",
                    details={"unhealthy_features": get_unhealthy_features(doc)},
                ) from exc

            unhealthy = get_unhealthy_features(doc)
            if not ok_rebuild or unhealthy:
                raise InventorHandlerError(
                    ErrorCode.REBUILD_FAILED,
                    f"Model rebuild produced unhealthy features: {unhealthy}",
                    details={"unhealthy_features": unhealthy},
                )
        else:
            unhealthy = get_unhealthy_features(doc)

        mass_props = None
        if doc_type in (
            int(DocumentTypeEnum.kPartDocumentObject),
            int(DocumentTypeEnum.kAssemblyDocumentObject),
        ):
            mass_props = compute_mass_properties_dict(doc)

        return {
            "updated": updated_records,
            "unhealthy_features": unhealthy,
            "mass_properties": mass_props,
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


def _apply_part_material(app: Any, doc: Any, material_name: str) -> str:
    """Resolve and assign ``doc.ActiveMaterial`` from document or Inventor AssetLibraries."""
    require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
    target = material_name.strip().lower()
    if not target:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "Material name must be a non-empty string.",
        )

    # 1. Search document's existing MaterialAssets
    for asset in iter_com_collection(doc.MaterialAssets):
        disp = str(getattr(asset, "DisplayName", "") or "")
        name = str(getattr(asset, "Name", "") or "")
        if disp.lower() == target or name.lower() == target:
            doc.ActiveMaterial = asset
            return disp or name

    # 2. Search application AssetLibraries and CopyTo(doc, True)
    for lib in iter_com_collection(app.AssetLibraries):
        with contextlib.suppress(Exception):
            for asset in iter_com_collection(lib.MaterialAssets):
                disp = str(getattr(asset, "DisplayName", "") or "")
                name = str(getattr(asset, "Name", "") or "")
                if disp.lower() == target or name.lower() == target:
                    copied = asset.CopyTo(doc, True)
                    doc.ActiveMaterial = copied
                    return str(getattr(copied, "DisplayName", "") or disp or name)

    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Material '{material_name}' was not found in document or Inventor AssetLibraries.",
        details={"material": material_name},
    )


def handle_update_iproperties(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.UPDATE_IPROPERTIES`` (CoW-protected)."""
    properties = dict(params.get("properties") or {})
    custom_properties = dict(params.get("custom_properties") or {})
    material = params.get("material")

    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    # Validate standard property keys upfront
    normalized_std: dict[str, Any] = {}
    for raw_k, val in properties.items():
        k = str(raw_k).strip().lower()
        if k not in STANDARD_IPROPERTY_MAP:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Unknown standard iProperty '{raw_k}'. Valid keys: {sorted(STANDARD_IPROPERTY_MAP.keys())}.",
                details={"property": raw_k, "valid_keys": sorted(STANDARD_IPROPERTY_MAP.keys())},
            )
        normalized_std[k] = val

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        updated_std: list[str] = []
        updated_custom: list[str] = []
        material_applied: str | None = None

        for k, val in normalized_std.items():
            if k == "material" and int(doc.DocumentType) == int(DocumentTypeEnum.kPartDocumentObject):
                if material is None and isinstance(val, str) and val.strip():
                    material_applied = _apply_part_material(app, doc, val)
                    updated_std.append(k)
                    continue

            guid, prop_id = STANDARD_IPROPERTY_MAP[k]
            ps = _find_property_set(doc, guid)
            if ps is None:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"PropertySet '{guid}' not found on document '{doc.DisplayName}'.",
                )
            prop = ps.ItemByPropId(prop_id)
            prop.Value = val
            updated_std.append(k)

        if custom_properties:
            user_ps = _find_property_set(doc, PROPSET_USER_DEFINED)
            if user_ps is None:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"User-defined PropertySet '{PROPSET_USER_DEFINED}' not found on '{doc.DisplayName}'.",
                )
            for k, val in custom_properties.items():
                key_str = str(k)
                existing_prop = None
                for p in iter_com_collection(user_ps):
                    if str(p.Name) == key_str:
                        existing_prop = p
                        break
                if existing_prop is not None:
                    existing_prop.Value = val
                else:
                    user_ps.Add(val, key_str)
                updated_custom.append(key_str)

        if material is not None:
            material_applied = _apply_part_material(app, doc, str(material))

        props_snapshot = read_iproperties_dict(doc)
        return {
            "updated_standard": updated_std,
            "updated_custom": updated_custom,
            "material_applied": material_applied,
            "iproperties": props_snapshot,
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


def _resolve_workplane(comp_def: Any, plane_spec: Any) -> Any:
    """Resolve an origin work plane ('XY'|'XZ'|'YZ') by index or custom WorkPlane by name."""
    if not isinstance(plane_spec, str) or not plane_spec.strip():
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Work plane specification must be a non-empty string, got {plane_spec!r}.",
        )
    key = plane_spec.strip().upper()
    if key in ORIGIN_WORKPLANE_INDICES:
        return comp_def.WorkPlanes.Item(ORIGIN_WORKPLANE_INDICES[key])

    target = plane_spec.strip().lower()
    for wp in iter_com_collection(comp_def.WorkPlanes):
        if str(wp.Name).lower() == target:
            return wp

    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Work plane '{plane_spec}' not found on part.",
        details={"plane": plane_spec},
    )


def _resolve_planar_entity(comp_def: Any, spec: Any) -> Any:
    """Resolve a planar face by 1-based index or a WorkPlane by name/XY/XZ/YZ."""
    if isinstance(spec, int) and not isinstance(spec, bool):
        if int(comp_def.SurfaceBodies.Count) == 0:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                "Part has no solid bodies to select a face from.",
            )
        faces = comp_def.SurfaceBodies.Item(1).Faces
        if spec < 1 or spec > int(faces.Count):
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Face index {spec} out of range (1..{int(faces.Count)}).",
                details={"face_index": spec, "face_count": int(faces.Count)},
            )
        return faces.Item(spec)

    if isinstance(spec, str) and spec.strip().isdigit():
        return _resolve_planar_entity(comp_def, int(spec.strip()))

    return _resolve_workplane(comp_def, spec)


def _collect_edges(
    app: Any,
    comp_def: Any,
    edge_selection: str,
    edge_indices: list[int] | None,
) -> Any:
    if int(comp_def.SurfaceBodies.Count) == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            "Part has no solid bodies for edge selection.",
        )
    body = comp_def.SurfaceBodies.Item(1)
    edge_coll = app.TransientObjects.CreateEdgeCollection()

    sel = edge_selection.strip().lower()
    if sel == "all":
        for edge in iter_com_collection(body.Edges):
            edge_coll.Add(edge)
    elif sel == "all_convex":
        for edge in iter_com_collection(body.ConvexEdges):
            edge_coll.Add(edge)
    elif sel == "all_concave":
        for edge in iter_com_collection(body.ConcaveEdges):
            edge_coll.Add(edge)
    elif sel == "indices":
        if not edge_indices:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "edge_indices must be provided and non-empty when edge_selection='indices'.",
            )
        total = int(body.Edges.Count)
        for idx in edge_indices:
            i = int(idx)
            if i < 1 or i > total:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Edge index {i} out of range (1..{total}).",
                    details={"edge_index": i, "edge_count": total},
                )
            edge_coll.Add(body.Edges.Item(i))
    else:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unsupported edge_selection '{edge_selection}'.",
        )

    if int(edge_coll.Count) == 0:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"No edges matched edge_selection='{edge_selection}'.",
        )
    return edge_coll


def handle_create_part_feature(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.CREATE_PART_FEATURE`` (CoW-protected)."""
    operation = str(params["operation"])
    op_params = dict(params.get("params") or {})
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        require_doc_type(doc, (int(DocumentTypeEnum.kPartDocumentObject),), "part")
        comp_def = doc.ComponentDefinition
        uom = doc.UnitsOfMeasure
        doc_units = get_doc_units_str(doc)
        tg = app.TransientGeometry

        feat: Any = None
        if operation == "sketch_rectangle_extrude":
            wp = _resolve_workplane(comp_def, op_params.get("plane", "XY"))
            w_cm = parse_length_cm(uom, op_params.get("width"), doc_units, positive=True, name="width")
            h_cm = parse_length_cm(uom, op_params.get("height"), doc_units, positive=True, name="height")
            cx_cm = parse_length_cm(uom, op_params.get("center_x", 0), doc_units, name="center_x")
            cy_cm = parse_length_cm(uom, op_params.get("center_y", 0), doc_units, name="center_y")
            dist_cm = parse_length_cm(uom, op_params.get("distance"), doc_units, positive=True, name="distance")

            bool_key = str(op_params.get("boolean", "join")).strip().lower()
            dir_key = str(op_params.get("direction", "positive")).strip().lower()
            if bool_key not in _BOOLEAN_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid boolean '{bool_key}'.")
            if dir_key not in _DIRECTION_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid direction '{dir_key}'.")

            sketch = comp_def.Sketches.Add(wp)
            if op_params.get("sketch_name"):
                sketch.Name = str(op_params["sketch_name"])
            p1 = tg.CreatePoint2d(cx_cm - w_cm / 2.0, cy_cm - h_cm / 2.0)
            p2 = tg.CreatePoint2d(cx_cm + w_cm / 2.0, cy_cm + h_cm / 2.0)
            sketch.SketchLines.AddAsTwoPointRectangle(p1, p2)
            profile = sketch.Profiles.AddForSolid()
            feat = comp_def.Features.ExtrudeFeatures.AddByDistanceExtent(
                profile,
                dist_cm,
                _DIRECTION_MAP[dir_key],
                _BOOLEAN_MAP[bool_key],
            )
            if op_params.get("feature_name"):
                feat.Name = str(op_params["feature_name"])

        elif operation == "sketch_circle_extrude":
            wp = _resolve_workplane(comp_def, op_params.get("plane", "XY"))
            dia_cm = parse_length_cm(uom, op_params.get("diameter"), doc_units, positive=True, name="diameter")
            cx_cm = parse_length_cm(uom, op_params.get("center_x", 0), doc_units, name="center_x")
            cy_cm = parse_length_cm(uom, op_params.get("center_y", 0), doc_units, name="center_y")
            dist_cm = parse_length_cm(uom, op_params.get("distance"), doc_units, positive=True, name="distance")

            bool_key = str(op_params.get("boolean", "join")).strip().lower()
            dir_key = str(op_params.get("direction", "positive")).strip().lower()
            if bool_key not in _BOOLEAN_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid boolean '{bool_key}'.")
            if dir_key not in _DIRECTION_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid direction '{dir_key}'.")

            sketch = comp_def.Sketches.Add(wp)
            if op_params.get("sketch_name"):
                sketch.Name = str(op_params["sketch_name"])
            sketch.SketchCircles.AddByCenterRadius(tg.CreatePoint2d(cx_cm, cy_cm), dia_cm / 2.0)
            profile = sketch.Profiles.AddForSolid()
            feat = comp_def.Features.ExtrudeFeatures.AddByDistanceExtent(
                profile,
                dist_cm,
                _DIRECTION_MAP[dir_key],
                _BOOLEAN_MAP[bool_key],
            )
            if op_params.get("feature_name"):
                feat.Name = str(op_params["feature_name"])

        elif operation == "fillet_edges":
            radius_cm = parse_length_cm(uom, op_params.get("radius"), doc_units, positive=True, name="radius")
            edge_sel = str(op_params.get("edge_selection", "all"))
            edge_indices = op_params.get("edge_indices")
            edge_coll = _collect_edges(app, comp_def, edge_sel, edge_indices)
            feat = comp_def.Features.FilletFeatures.AddSimple(
                edge_coll,
                radius_cm,
                False,
                False,
                True,
                True,
                True,
                True,
            )
            if op_params.get("feature_name"):
                feat.Name = str(op_params["feature_name"])

        elif operation == "chamfer_edges":
            dist_cm = parse_length_cm(uom, op_params.get("distance"), doc_units, positive=True, name="distance")
            edge_sel = str(op_params.get("edge_selection", "all"))
            edge_indices = op_params.get("edge_indices")
            if edge_sel.strip().lower() not in ("all", "indices"):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"chamfer_edges supports edge_selection 'all' or 'indices', got '{edge_sel}'.",
                )
            edge_coll = _collect_edges(app, comp_def, edge_sel, edge_indices)
            feat = comp_def.Features.ChamferFeatures.AddUsingDistance(
                edge_coll,
                dist_cm,
                True,
                True,
                True,
            )
            if op_params.get("feature_name"):
                feat.Name = str(op_params["feature_name"])

        elif operation == "create_hole":
            plane_spec = op_params.get("plane_or_face_index", op_params.get("plane", "XY"))
            planar_entity = _resolve_planar_entity(comp_def, plane_spec)
            x_cm = parse_length_cm(uom, op_params.get("x", 0), doc_units, name="x")
            y_cm = parse_length_cm(uom, op_params.get("y", 0), doc_units, name="y")
            dia_cm = parse_length_cm(uom, op_params.get("diameter"), doc_units, positive=True, name="diameter")
            through_all = bool(op_params.get("through_all", False))
            dir_key = str(op_params.get("direction", "positive")).strip().lower()
            if dir_key not in _DIRECTION_MAP:
                raise InventorHandlerError(ErrorCode.INVALID_PARAMETER, f"Invalid direction '{dir_key}'.")

            sketch = comp_def.Sketches.Add(planar_entity)
            pt = sketch.SketchPoints.Add(tg.CreatePoint2d(x_cm, y_cm), True)
            pts = app.TransientObjects.CreateObjectCollection()
            pts.Add(pt)
            placement = comp_def.Features.HoleFeatures.CreateSketchPlacementDefinition(pts)
            if through_all:
                feat = comp_def.Features.HoleFeatures.AddDrilledByThroughAllExtent(
                    placement,
                    dia_cm,
                    _DIRECTION_MAP[dir_key],
                )
            else:
                depth_cm = parse_length_cm(uom, op_params.get("depth"), doc_units, positive=True, name="depth")
                feat = comp_def.Features.HoleFeatures.AddDrilledByDistanceExtent(
                    placement,
                    dia_cm,
                    depth_cm,
                    _DIRECTION_MAP[dir_key],
                    True,
                )
            if op_params.get("feature_name"):
                feat.Name = str(op_params["feature_name"])

        elif operation in ("suppress_feature", "unsuppress_feature"):
            target_name = str(op_params.get("feature_name") or "").strip()
            if not target_name:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"'{operation}' requires params.feature_name.",
                )
            for f in iter_com_collection(comp_def.Features):
                if str(f.Name) == target_name or str(f.Name).lower() == target_name.lower():
                    feat = f
                    break
            if feat is None:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Feature '{target_name}' not found in '{doc.DisplayName}'.",
                    details={"feature_name": target_name},
                )
            feat.Suppressed = operation == "suppress_feature"

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported part feature operation '{operation}'.",
            )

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

        mass_props = compute_mass_properties_dict(doc)
        return {
            "operation": operation,
            "feature_name": str(feat.Name) if feat is not None else "",
            "health_status": feature_health_name(feat) if feat is not None else "up_to_date",
            "unhealthy_features": unhealthy,
            "mass_properties": mass_props,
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
        "operation": result["operation"],
        "feature_name": result["feature_name"],
        "health_status": result["health_status"],
        "target_path": cow_meta["target_path"],
        "saved_to_disk": cow_meta["saved_to_disk"],
        "sha256": cow_meta["sha256"],
        "unhealthy_features": result["unhealthy_features"],
        "mass_properties": result["mass_properties"],
        "worker_status": ctx.worker_status_dict(),
    }


def _get_ilogic_automation(app: Any) -> Any:
    try:
        addin = app.ApplicationAddIns.ItemById(ILOGIC_ADDIN_GUID)
    except Exception as exc:
        raise InventorHandlerError(
            ErrorCode.INVENTOR_UNAVAILABLE,
            f"iLogic AddIn ({ILOGIC_ADDIN_GUID}) not found: {exc}",
        ) from exc
    if addin is None:
        raise InventorHandlerError(
            ErrorCode.INVENTOR_UNAVAILABLE,
            f"iLogic AddIn ({ILOGIC_ADDIN_GUID}) is not installed.",
        )
    if not bool(getattr(addin, "Activated", False)):
        addin.Activate()
    auto = getattr(addin, "Automation", None)
    if auto is None:
        raise InventorHandlerError(
            ErrorCode.INVENTOR_UNAVAILABLE,
            "iLogic AddIn Automation interface is unavailable.",
        )
    return auto


def _list_doc_ilogic_rules(auto: Any, doc: Any) -> list[str]:
    rules_coll = auto.Rules(doc)
    if rules_coll is None:
        return []
    names: list[str] = []
    for r in iter_com_collection(rules_coll):
        try:
            names.append(str(r.Name))
        except Exception:
            continue
    return names


def handle_run_ilogic_rule(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.RUN_ILOGIC_RULE`` (list read-only; run CoW-protected)."""
    action = str(params["action"])
    rule_name = params.get("rule_name")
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
            auto = _get_ilogic_automation(ctx.app)
            rules = _list_doc_ilogic_rules(auto, doc)
            return {
                "action": "list",
                "display_name": str(doc.DisplayName),
                "rules": rules,
                "executed_rule": None,
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    if action == "run":
        if not rule_name or not str(rule_name).strip():
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "rule_name is required when action='run'.",
            )
        target_rule = str(rule_name).strip()

        def _mutator(app: Any, doc: Any) -> dict[str, Any]:
            auto = _get_ilogic_automation(app)
            rules = _list_doc_ilogic_rules(auto, doc)
            matched = next((r for r in rules if r == target_rule or r.lower() == target_rule.lower()), None)
            if matched is None:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"iLogic rule '{target_rule}' not found in '{doc.DisplayName}'. Available rules: {rules}.",
                    details={"rule_name": target_rule, "available_rules": rules},
                )
            auto.RunRule(doc, matched)
            doc.Update2(True)
            return {
                "rules": rules,
                "executed_rule": matched,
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
            "action": "run",
            "display_name": cow_meta["display_name"],
            "rules": result["rules"],
            "executed_rule": result["executed_rule"],
            "target_path": cow_meta["target_path"],
            "saved_to_disk": cow_meta["saved_to_disk"],
            "sha256": cow_meta["sha256"],
            "worker_status": ctx.worker_status_dict(),
        }

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported run_ilogic_rule action '{action}'.",
    )
