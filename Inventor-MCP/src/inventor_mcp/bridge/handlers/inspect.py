"""Strictly read-only inspection and introspection handlers for Inventor 2025."""

from __future__ import annotations

import contextlib
from datetime import datetime
from typing import Any

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    compute_bounding_box_mm,
    compute_mass_properties_dict,
    convert_parameter_value_to_units,
    feature_health_name,
    get_doc_type_name,
    get_doc_units_str,
    get_unhealthy_features,
    iter_com_collection,
    open_target_document,
    pattern_matches,
    require_doc_type,
)
from inventor_mcp.config import (
    BOM_STRUCTURE_NAMES,
    CONSTRAINT_STATUS_NAMES,
    DESIGN_TRACKING_PROPS,
    DOC_SUMMARY_PROPS,
    DOCUMENT_TYPE_NAMES,
    PROPSET_DESIGN_TRACKING,
    PROPSET_DOC_SUMMARY_INFO,
    PROPSET_SUMMARY_INFO,
    PROPSET_USER_DEFINED,
    SHEET_METAL_SUBTYPE_GUID,
    SUMMARY_INFO_PROPS,
    BOMViewTypeEnum,
    DocumentTypeEnum,
    DrawingSheetSizeEnum,
    DrawingViewTypeEnum,
    ParameterTypeEnum,
)
from inventor_mcp.schemas import ErrorCode

_SHEET_SIZE_NAMES: dict[int, str] = {
    item.value: item.name.removeprefix("k").removesuffix("DrawingSheetSize")
    for item in DrawingSheetSizeEnum
}

_DRAWING_VIEW_TYPE_NAMES: dict[int, str] = {
    item.value: item.name.removeprefix("k").removesuffix("DrawingViewType")
    for item in DrawingViewTypeEnum
}

_PARAM_TYPE_NAMES: dict[int, str] = {
    ParameterTypeEnum.kModelParameter: "model",
    ParameterTypeEnum.kReferenceParameter: "reference",
    ParameterTypeEnum.kTableParameter: "table",
    ParameterTypeEnum.kUserParameter: "user",
    ParameterTypeEnum.kDerivedParameter: "derived",
    ParameterTypeEnum.kFinishParameter: "finish",
}


def _get_com_type_name(obj: Any, default: str = "object") -> str:
    try:
        ole = getattr(obj, "_oleobj_", None)
        if ole is not None:
            ti = ole.GetTypeInfo(0)
            name = ti.GetDocumentation(-1)[0]
            if name:
                return str(name)
    except Exception:
        pass
    try:
        return str(getattr(obj, "Type", default))
    except Exception:
        return default


def _to_json_safe(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, datetime):
        return val.isoformat()
    if hasattr(val, "Format"):
        try:
            return val.Format("%Y-%m-%dT%H:%M:%S")
        except Exception:
            pass
    return str(val)


def _find_property_set(doc: Any, guid: str) -> Any | None:
    target = guid.strip().upper()
    for ps in iter_com_collection(doc.PropertySets):
        try:
            internal = str(getattr(ps, "InternalName", "") or "").strip().upper()
            if internal == target:
                return ps
        except Exception:
            continue
    return None


def read_iproperties_dict(doc: Any) -> dict[str, Any]:
    """Read structured iProperties from ``doc`` strictly via GUID InternalName & PropId."""

    def _read_map(guid: str, prop_map: dict[str, int]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        ps = _find_property_set(doc, guid)
        if ps is None:
            return out
        for name, prop_id in prop_map.items():
            try:
                prop = ps.ItemByPropId(prop_id)
                out[name] = _to_json_safe(prop.Value)
            except Exception:
                out[name] = None
        return out

    summary = _read_map(PROPSET_SUMMARY_INFO, SUMMARY_INFO_PROPS)
    doc_summary = _read_map(PROPSET_DOC_SUMMARY_INFO, DOC_SUMMARY_PROPS)
    design_tracking = _read_map(PROPSET_DESIGN_TRACKING, DESIGN_TRACKING_PROPS)

    custom: dict[str, Any] = {}
    user_ps = _find_property_set(doc, PROPSET_USER_DEFINED)
    if user_ps is not None:
        for prop in iter_com_collection(user_ps):
            try:
                custom[str(prop.Name)] = _to_json_safe(prop.Value)
            except Exception:
                continue

    return {
        "display_name": str(doc.DisplayName),
        "document_type": get_doc_type_name(doc),
        "summary": summary,
        "document_summary": doc_summary,
        "design_tracking": design_tracking,
        "custom": custom,
    }


def _collect_occurrences(
    occs_coll: Any,
    *,
    depth: int,
    max_depth: int,
    max_items: int,
    counter: list[int],
) -> list[dict[str, Any]]:
    if depth > max_depth:
        return []
    result: list[dict[str, Any]] = []
    for occ in iter_com_collection(occs_coll):
        counter[0] += 1
        if counter[0] > max_items:
            continue
        def_file = ""
        try:
            rdd = getattr(occ, "ReferencedDocumentDescriptor", None)
            if rdd is not None:
                def_file = str(getattr(rdd, "FullDocumentName", "") or "")
        except Exception:
            pass
        if not def_file:
            try:
                def_file = str(occ.Definition.Document.FullFileName or "")
            except Exception:
                def_file = ""

        try:
            def_doc_type = DOCUMENT_TYPE_NAMES.get(int(occ.DefinitionDocumentType), "unknown")
        except Exception:
            def_doc_type = "unknown"

        try:
            bom_struct = BOM_STRUCTURE_NAMES.get(int(occ.BOMStructure), "normal")
        except Exception:
            bom_struct = "normal"

        children: list[dict[str, Any]] = []
        if depth < max_depth:
            try:
                sub = getattr(occ, "SubOccurrences", None)
                if sub is not None and int(sub.Count) > 0:
                    children = _collect_occurrences(
                        sub,
                        depth=depth + 1,
                        max_depth=max_depth,
                        max_items=max_items,
                        counter=counter,
                    )
            except Exception:
                pass

        result.append(
            {
                "name": str(getattr(occ, "Name", "")),
                "definition_file": def_file,
                "document_type": def_doc_type,
                "suppressed": bool(getattr(occ, "Suppressed", False)),
                "grounded": bool(getattr(occ, "Grounded", False)),
                "bom_structure": bom_struct,
                "children": children,
            }
        )
    return result


def handle_inspect_model(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.INSPECT_MODEL``."""
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    max_depth = int(params.get("max_depth", 3))
    max_items = int(params.get("max_items", 200))
    include_sketches = bool(params.get("include_sketches", True))
    include_work_features = bool(params.get("include_work_features", True))
    include_constraints = bool(params.get("include_constraints", False))

    with open_target_document(
        ctx,
        file_path,
        doc_name,
        read_only_open=True,
        verify_sha256_unchanged=True,
    ) as (doc, _opened_temp):
        doc_type = int(doc.DocumentType)
        doc_type_name = get_doc_type_name(doc)
        units = get_doc_units_str(doc)

        result: dict[str, Any] = {
            "display_name": str(doc.DisplayName),
            "full_file_name": str(getattr(doc, "FullFileName", "") or ""),
            "document_type": doc_type_name,
            "units": units,
            "bounding_box_mm": None,
            "solid_bodies_count": 0,
            "is_sheet_metal": False,
            "has_flat_pattern": False,
            "part_features": [],
            "unhealthy_features": [],
            "sketches": [],
            "work_planes": [],
            "work_axes": [],
            "work_points": [],
            "occurrences": [],
            "constraints": [],
            "sheets": [],
            "publications": [],
            "total_count": 0,
            "truncated": False,
        }

        counter = [0]

        if doc_type == int(DocumentTypeEnum.kPartDocumentObject):
            comp_def = doc.ComponentDefinition
            subtype = str(getattr(doc, "SubType", "") or "").strip().upper()
            is_sm = subtype == SHEET_METAL_SUBTYPE_GUID.upper()
            result["is_sheet_metal"] = is_sm
            if is_sm:
                with contextlib.suppress(Exception):
                    result["has_flat_pattern"] = bool(getattr(comp_def, "HasFlatPattern", False))
            result["solid_bodies_count"] = int(comp_def.SurfaceBodies.Count)
            result["bounding_box_mm"] = compute_bounding_box_mm(comp_def, doc.UnitsOfMeasure)
            result["unhealthy_features"] = get_unhealthy_features(doc)

            features_out: list[dict[str, Any]] = []
            for feat in iter_com_collection(comp_def.Features):
                counter[0] += 1
                if counter[0] > max_items:
                    continue
                features_out.append(
                    {
                        "name": str(feat.Name),
                        "type": _get_com_type_name(feat, "PartFeature"),
                        "suppressed": bool(getattr(feat, "Suppressed", False)),
                        "health_status": feature_health_name(feat),
                    }
                )
            result["part_features"] = features_out

            if include_sketches:
                sketches_out: list[dict[str, Any]] = []
                for sk in iter_com_collection(comp_def.Sketches):
                    counter[0] += 1
                    if counter[0] > max_items:
                        continue
                    try:
                        pcount = int(sk.Profiles.Count)
                    except Exception:
                        pcount = 0
                    try:
                        ecount = int(sk.SketchEntities.Count)
                    except Exception:
                        ecount = 0
                    try:
                        cstatus = CONSTRAINT_STATUS_NAMES.get(int(sk.ConstraintStatus), "unknown")
                    except Exception:
                        cstatus = "unknown"
                    sketches_out.append(
                        {
                            "name": str(sk.Name),
                            "profile_count": pcount,
                            "constraint_status": cstatus,
                            "entity_count": ecount,
                        }
                    )
                result["sketches"] = sketches_out

            if include_work_features:
                result["work_planes"] = [str(wp.Name) for wp in iter_com_collection(comp_def.WorkPlanes)]
                result["work_axes"] = [str(wa.Name) for wa in iter_com_collection(comp_def.WorkAxes)]
                result["work_points"] = [str(wpt.Name) for wpt in iter_com_collection(comp_def.WorkPoints)]

        elif doc_type == int(DocumentTypeEnum.kAssemblyDocumentObject):
            comp_def = doc.ComponentDefinition
            result["solid_bodies_count"] = int(comp_def.SurfaceBodies.Count)
            result["bounding_box_mm"] = compute_bounding_box_mm(comp_def, doc.UnitsOfMeasure)
            result["occurrences"] = _collect_occurrences(
                comp_def.Occurrences,
                depth=1,
                max_depth=max_depth,
                max_items=max_items,
                counter=counter,
            )
            if include_constraints:
                cons_out: list[dict[str, Any]] = []
                for con in iter_com_collection(comp_def.Constraints):
                    counter[0] += 1
                    if counter[0] > max_items:
                        continue
                    occ1 = ""
                    occ2 = ""
                    with contextlib.suppress(Exception):
                        occ1 = str(con.OccurrenceOne.Name)
                    with contextlib.suppress(Exception):
                        occ2 = str(con.OccurrenceTwo.Name)
                    cons_out.append(
                        {
                            "name": str(con.Name),
                            "type": _get_com_type_name(con, "AssemblyConstraint"),
                            "suppressed": bool(getattr(con, "Suppressed", False)),
                            "health_status": feature_health_name(con),
                            "occurrence_one": occ1,
                            "occurrence_two": occ2,
                        }
                    )
                result["constraints"] = cons_out

            if include_work_features:
                result["work_planes"] = [str(wp.Name) for wp in iter_com_collection(comp_def.WorkPlanes)]
                result["work_axes"] = [str(wa.Name) for wa in iter_com_collection(comp_def.WorkAxes)]
                result["work_points"] = [str(wpt.Name) for wpt in iter_com_collection(comp_def.WorkPoints)]

        elif doc_type == int(DocumentTypeEnum.kDrawingDocumentObject):
            sheets_out: list[dict[str, Any]] = []
            for sheet in iter_com_collection(doc.Sheets):
                counter[0] += 1
                if counter[0] > max_items:
                    continue
                views_out: list[dict[str, Any]] = []
                for view in iter_com_collection(sheet.DrawingViews):
                    counter[0] += 1
                    if counter[0] > max_items:
                        continue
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
            result["sheets"] = sheets_out

        elif doc_type == int(DocumentTypeEnum.kPresentationDocumentObject):
            pubs_out: list[dict[str, Any]] = []
            pubs_coll: Any = None
            with contextlib.suppress(Exception):
                app = ctx.app or getattr(doc, "Parent", None) or ctx.ensure_app()
                nvm = app.TransientObjects.CreateNameValueMap()
                nvm.Add("LicenseKey", "93708A4B-8D84-4360-8C7A-29D1A4A2576B")
                pubs_coll = doc.Publications(nvm)
            if pubs_coll is None:
                with contextlib.suppress(Exception):
                    raw_pubs = doc.Publications
                    if not callable(raw_pubs):
                        pubs_coll = raw_pubs

            if pubs_coll is not None:
                with contextlib.suppress(Exception):
                    for pub in iter_com_collection(pubs_coll):
                        counter[0] += 1
                        if counter[0] > max_items:
                            continue
                        comp_count = 0
                        sb_count = 0
                        tweak_count = 0
                        disp_name = ""
                        internal_name = ""
                        with contextlib.suppress(Exception):
                            disp_name = str(getattr(pub, "DisplayName", "") or "")
                        with contextlib.suppress(Exception):
                            internal_name = str(getattr(pub, "InternalName", "") or "")
                        with contextlib.suppress(Exception):
                            comp_count = int(pub.PublicationComponents.Count)
                        with contextlib.suppress(Exception):
                            sbs = pub.Storyboards
                            sb_count = int(sbs.Count)
                            for sb in iter_com_collection(sbs):
                                with contextlib.suppress(Exception):
                                    tweak_count += int(sb.Tweaks.Count)
                        pubs_out.append(
                            {
                                "display_name": disp_name,
                                "internal_name": internal_name,
                                "components_count": comp_count,
                                "storyboards_count": sb_count,
                                "tweaks_count": tweak_count,
                            }
                        )
            result["publications"] = pubs_out

        result["total_count"] = counter[0]
        result["truncated"] = counter[0] > max_items
        result["worker_status"] = ctx.worker_status_dict()
        return result


def handle_get_parameters(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.GET_PARAMETERS``."""
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    filter_type = str(params.get("filter_type", "all"))
    name_pattern = params.get("name_pattern")

    with open_target_document(
        ctx,
        file_path,
        doc_name,
        read_only_open=True,
        verify_sha256_unchanged=True,
    ) as (doc, _opened_temp):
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
        items: list[dict[str, Any]] = []
        for p in iter_com_collection(params_coll):
            p_name = str(p.Name)
            ptype = _PARAM_TYPE_NAMES.get(int(p.ParameterType), "model")
            if filter_type != "all" and ptype != filter_type:
                continue
            if not pattern_matches(p_name, name_pattern):
                continue

            expr = str(p.Expression)
            units = str(getattr(p, "Units", "") or "")
            raw_val = p.Value
            val = convert_parameter_value_to_units(uom, raw_val, expr, units)
            is_driven = int(p.ParameterType) == int(ParameterTypeEnum.kReferenceParameter)

            items.append(
                {
                    "name": p_name,
                    "expression": expr,
                    "value": _to_json_safe(val),
                    "units": units,
                    "parameter_type": ptype,
                    "comment": str(getattr(p, "Comment", "") or ""),
                    "is_driven": is_driven,
                    "health_status": feature_health_name(p),
                }
            )

        return {
            "display_name": str(doc.DisplayName),
            "document_type": get_doc_type_name(doc),
            "units": get_doc_units_str(doc),
            "parameters": items,
            "count": len(items),
            "worker_status": ctx.worker_status_dict(),
        }


def handle_get_iproperties(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.GET_IPROPERTIES``."""
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")

    with open_target_document(
        ctx,
        file_path,
        doc_name,
        read_only_open=True,
        verify_sha256_unchanged=True,
    ) as (doc, _opened_temp):
        data = read_iproperties_dict(doc)
        data["worker_status"] = ctx.worker_status_dict()
        return data


def handle_get_mass_properties(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.GET_MASS_PROPERTIES``."""
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")

    with open_target_document(
        ctx,
        file_path,
        doc_name,
        read_only_open=True,
        verify_sha256_unchanged=True,
    ) as (doc, _opened_temp):
        mp = compute_mass_properties_dict(doc)
        mp["display_name"] = str(doc.DisplayName)
        mp["document_type"] = get_doc_type_name(doc)
        mp["worker_status"] = ctx.worker_status_dict()
        return mp


def _read_bom_row_props(bom_row: Any) -> tuple[str, str, str, str]:
    """Extract (part_number, description, material, file_path) from a BOMRow."""
    part_number = ""
    description = ""
    material = ""
    file_path = ""

    comp_doc: Any | None = None
    with contextlib.suppress(Exception):
        defs = bom_row.ComponentDefinitions
        if defs is not None and int(defs.Count) > 0:
            comp_doc = defs.Item(1).Document
    if comp_doc is not None:
        with contextlib.suppress(Exception):
            file_path = str(getattr(comp_doc, "FullFileName", "") or "")
        with contextlib.suppress(Exception):
            dt_ps = _find_property_set(comp_doc, PROPSET_DESIGN_TRACKING)
            if dt_ps is not None:
                with contextlib.suppress(Exception):
                    part_number = str(dt_ps.ItemByPropId(DESIGN_TRACKING_PROPS["part_number"]).Value or "")
                with contextlib.suppress(Exception):
                    description = str(dt_ps.ItemByPropId(DESIGN_TRACKING_PROPS["description"]).Value or "")
                with contextlib.suppress(Exception):
                    material = str(dt_ps.ItemByPropId(DESIGN_TRACKING_PROPS["material"]).Value or "")
        if not material:
            with contextlib.suppress(Exception):
                active_mat = getattr(comp_doc, "ActiveMaterial", None)
                if active_mat is not None:
                    material = str(getattr(active_mat, "DisplayName", "") or getattr(active_mat, "Name", ""))

    if not file_path:
        with contextlib.suppress(Exception):
            rfd = getattr(bom_row, "ReferencedFileDescriptor", None)
            if rfd is not None:
                file_path = str(getattr(rfd, "FullFileName", "") or "")

    return part_number, description, material, file_path


def _traverse_bom_rows(
    bom_rows: Any,
    *,
    max_rows: int,
    counter: list[int],
) -> list[dict[str, Any]]:
    rows_out: list[dict[str, Any]] = []
    for row in iter_com_collection(bom_rows):
        counter[0] += 1
        if counter[0] > max_rows:
            continue

        part_number, description, material, file_path = _read_bom_row_props(row)
        try:
            qty_raw = getattr(row, "TotalQuantity", getattr(row, "ItemQuantity", 0))
            qty: int | float = int(qty_raw) if float(qty_raw).is_integer() else float(qty_raw)
        except Exception:
            qty = 0

        try:
            bom_struct = BOM_STRUCTURE_NAMES.get(int(row.BOMStructure), "normal")
        except Exception:
            bom_struct = "normal"

        children: list[dict[str, Any]] = []
        with contextlib.suppress(Exception):
            child_rows = getattr(row, "ChildRows", None)
            if child_rows is not None and int(child_rows.Count) > 0:
                children = _traverse_bom_rows(child_rows, max_rows=max_rows, counter=counter)

        rows_out.append(
            {
                "item_number": str(getattr(row, "ItemNumber", "") or ""),
                "part_number": part_number,
                "description": description,
                "material": material,
                "quantity": qty,
                "bom_structure": bom_struct,
                "file_path": file_path,
                "children": children,
            }
        )
    return rows_out


def handle_get_assembly_bom(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.GET_ASSEMBLY_BOM``."""
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    view_type = str(params.get("view_type", "structured"))
    max_rows = int(params.get("max_rows", 200))

    with open_target_document(
        ctx,
        file_path,
        doc_name,
        read_only_open=True,
        verify_sha256_unchanged=True,
    ) as (doc, opened_temp):
        require_doc_type(
            doc,
            (int(DocumentTypeEnum.kAssemblyDocumentObject),),
            "assembly",
        )
        bom = doc.ComponentDefinition.BOM
        was_dirty = bool(getattr(doc, "Dirty", False))

        prior_structured = bool(bom.StructuredViewEnabled)
        prior_parts_only = bool(bom.PartsOnlyViewEnabled)
        toggled_structured = False
        toggled_parts_only = False

        try:
            if view_type == "structured":
                target_enum = int(BOMViewTypeEnum.kStructuredBOMViewType)
                if not prior_structured:
                    bom.StructuredViewEnabled = True
                    toggled_structured = True
            elif view_type == "parts_only":
                target_enum = int(BOMViewTypeEnum.kPartsOnlyBOMViewType)
                if not prior_parts_only:
                    bom.PartsOnlyViewEnabled = True
                    toggled_parts_only = True
            elif view_type == "model_data":
                target_enum = int(BOMViewTypeEnum.kModelDataBOMViewType)
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported BOM view_type '{view_type}'.",
                )

            target_view = None
            for bv in iter_com_collection(bom.BOMViews):
                if int(bv.ViewType) == target_enum:
                    target_view = bv
                    break

            if target_view is None:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"BOM view '{view_type}' was not found on '{doc.DisplayName}'.",
                )

            counter = [0]
            rows = _traverse_bom_rows(target_view.BOMRows, max_rows=max_rows, counter=counter)

            return {
                "display_name": str(doc.DisplayName),
                "view_type": view_type,
                "rows": rows,
                "total_rows": counter[0],
                "truncated": counter[0] > max_rows,
                "worker_status": ctx.worker_status_dict(),
            }
        finally:
            if toggled_structured:
                with contextlib.suppress(Exception):
                    bom.StructuredViewEnabled = prior_structured
            if toggled_parts_only:
                with contextlib.suppress(Exception):
                    bom.PartsOnlyViewEnabled = prior_parts_only
            if not opened_temp and not was_dirty:
                with contextlib.suppress(Exception):
                    doc.Dirty = False
