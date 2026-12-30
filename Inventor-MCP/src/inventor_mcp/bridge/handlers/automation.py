"""R5 handlers: iLogic CRUD & triggers, Transactions, Content Center, IPN, and controlled COM Probe."""

from __future__ import annotations

import contextlib
import itertools
import json
import math
import re
import shutil
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

import pythoncom
import pywintypes
import win32com.client

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    create_matrix_mm_deg,
    execute_cow_mutation,
    find_open_document,
    format_com_error,
    get_templates_exempt_roots,
    iter_com_collection,
    open_target_document,
    require_doc_type,
    session_lock_if_attached,
    validate_user_path,
)
from inventor_mcp.bridge.handlers.mutate import _get_ilogic_automation, _list_doc_ilogic_rules
from inventor_mcp.bridge.handlers.session import _resolve_template_path
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import (
    DEFAULT_INVENTOR_BIN_DIR,
    DocumentTypeEnum,
    TweakTypeEnum,
)
from inventor_mcp.safety import (
    SafetyError,
    compute_sha256,
    normalize_and_validate_path,
)
from inventor_mcp.schemas import ErrorCode

HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_CC_LIBRARIES_DIR = Path(r"C:\ProgramData\Autodesk\Inventor 2025\Content Center\Libraries")

_ATTR_INTEGER_TYPE = 14593  # ValueTypeEnum.kIntegerType
_ATTR_STRING_TYPE = 14595  # ValueTypeEnum.kStringType

_PRESENTATION_LICENSE_KEY = "93708A4B-8D84-4360-8C7A-29D1A4A2576B"

_ILOGIC_EVENTS_RULES_GUID = "{2C540830-0723-455E-A8E2-891722EB4C3E}"
_ILOGIC_EVENT_PROPID_BASES: dict[str, int] = {
    "AfterDocOpen": 400,
    "CloseDoc": 500,
    "BeforeDocSave": 700,
    "AfterDocSave": 800,
    "AnyModelParameterChange": 1000,
    "PartBodyChanges": 1200,
    "FeatureSuppressionChange": 1300,
    "iPropChange": 1400,
    "ComponentSuppressionChange": 1500,
    "NewDoc": 1600,
    "DrawingViewUpdate": 1800,
    "MaterialChange": 2000,
}

_TRIGGER_FILTER_TO_ENUM: dict[str, int] = {
    "all": 119809,  # kAllEventsEnabled
    "except_open_close": 119810,  # kAllEventsEnabledExceptAfterOpenAndClose
    "none": 119811,  # kNoEventsEnabled
}
_ENUM_TO_TRIGGER_FILTER: dict[int, str] = {v: k for k, v in _TRIGGER_FILTER_TO_ENUM.items()}

_TXN_POINT_CURRENT = 3588  # TransactionPointEnum.kCurrentTransaction
_TXN_SEQ = itertools.count(1)

# ---------------------------------------------------------------------------
# Pure-Python COM Probe Security Policy & Path Parser
# ---------------------------------------------------------------------------

COM_PROBE_HARD_BLOCKLIST: frozenset[str] = frozenset(
    {
        "quit",
        "deletefile",
        "kill",
        "shell",
        "execute",
        "vbaproject",
        "runcommand",
        "postprivateevent",
        "save",
        "save2",
        "saveas",
        "saveas2",
        "saveaswithoptions",
        "saveasinventordwg",
        "savecopyas",
        "copyfile",
        "movefile",
        "close",
        "writedatatofile",
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "ag_frame",
        "f_globals",
        "f_locals",
        "f_builtins",
        "f_back",
        "f_code",
    }
)

COM_PROBE_QUALIFIED_BLOCKLIST: frozenset[tuple[str, str]] = frozenset(
    {
        ("documents", "open"),
        ("documents", "openwithoptions"),
        ("documents", "add"),
    }
)

COM_PROBE_READONLY_METHODS: frozenset[str] = frozenset(
    {
        "Item",
        "ItemByName",
        "ItemByPropId",
        "ItemById",
        "Count",
        "GetReferenceKey",
        "KeyToString",
        "GetStringFromType",
        "GetValueFromExpression",
        "IsExpressionValid",
        "ConvertUnits",
        "FindUsingPoint",
        "FindUsingRay",
        "FindUsingVector",
        "GetDegreesOfFreedom",
        "GetNormalAtPoint",
        "GetLengthAtParam",
        "GetEndPoints",
        "GetOutputFormats",
        "GetInputFormats",
    }
)
_READONLY_METHODS_LOWER: dict[str, str] = {m.lower(): m for m in COM_PROBE_READONLY_METHODS}
_PATH_LOOKUP_METHODS_LOWER: frozenset[str] = frozenset(
    {"item", "itembyname", "itembypropid", "itembyid"}
)
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_SEGMENT_CALL_RE = re.compile(
    r"""^(?P<name>[A-Za-z][A-Za-z0-9_]*)(?:\(\s*(?:(?P<int>-?\d+)|"(?P<dq>[^"\\]*)"|'(?P<sq>[^'\\]*)')\s*\))?$"""
)

_PATH_LIKE_EXTENSIONS = (
    ".ipt",
    ".iam",
    ".idw",
    ".dwg",
    ".ipn",
    ".stp",
    ".step",
    ".igs",
    ".iges",
    ".sat",
    ".stl",
    ".obj",
    ".pdf",
    ".dxf",
    ".dwf",
    ".dwfx",
    ".glb",
    ".gltf",
    ".x_t",
    ".x_b",
    ".xml",
    ".txt",
    ".csv",
    ".json",
    ".png",
    ".jpg",
    ".jpeg",
    ".ide",
)


@dataclass(frozen=True, slots=True)
class ComPathSegment:
    """Single validated traversal segment in a ``com_probe`` path."""

    name: str
    is_call: bool = False
    arg: int | str | None = None


def parse_com_path(path: str) -> list[ComPathSegment]:
    """Parse a strict dotted COM traversal path without ``eval`` or ``exec``.

    Supported grammar: empty string, or ``.``-separated segments where each segment is
    either ``Identifier`` or ``Item(int|"str"|'str')`` / ``ItemByName(...)`` /
    ``ItemByPropId(...)`` / ``ItemById(...)``. Dunder/private identifiers starting with
    ``_`` and any arbitrary expressions are rejected.
    """
    if not isinstance(path, str):
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "com_probe path must be a string.",
        )
    if "\x00" in path:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            "com_probe path contains illegal null byte.",
        )
    stripped = path.strip()
    if not stripped:
        return []

    # Split on '.' outside of single/double quotes
    raw_parts: list[str] = []
    buf: list[str] = []
    quote_char: str | None = None
    paren_depth = 0
    for ch in stripped:
        if quote_char is not None:
            if ch == quote_char:
                quote_char = None
            buf.append(ch)
            continue
        if ch in ("'", '"'):
            quote_char = ch
            buf.append(ch)
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            continue
        if ch == ")":
            paren_depth -= 1
            if paren_depth < 0:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Malformed parentheses in com_probe path: {path!r}.",
                )
            buf.append(ch)
            continue
        if ch == "." and paren_depth == 0:
            part = "".join(buf).strip()
            if not part:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Empty segment in com_probe path: {path!r}.",
                )
            raw_parts.append(part)
            buf.clear()
            continue
        buf.append(ch)

    if quote_char is not None or paren_depth != 0:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Unclosed quote or parenthesis in com_probe path: {path!r}.",
        )
    tail = "".join(buf).strip()
    if not tail:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Trailing '.' in com_probe path: {path!r}.",
        )
    raw_parts.append(tail)

    segments: list[ComPathSegment] = []
    for part in raw_parts:
        m = _SEGMENT_CALL_RE.match(part)
        if m is None:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Illegal com_probe path segment {part!r}; only identifiers and .Item(int|str) are permitted.",
                details={"segment": part, "path": path},
            )
        name = m.group("name")
        if m.group("int") is not None:
            if name.lower() not in _PATH_LOOKUP_METHODS_LOWER:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Method call '{name}(...)' is not permitted in traversal path; only Item/ItemByName/ItemByPropId/ItemById are allowed.",
                    details={"segment": part},
                )
            segments.append(ComPathSegment(name=name, is_call=True, arg=int(m.group("int"))))
        elif m.group("dq") is not None or m.group("sq") is not None:
            if name.lower() not in _PATH_LOOKUP_METHODS_LOWER:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Method call '{name}(...)' is not permitted in traversal path; only Item/ItemByName/ItemByPropId/ItemById are allowed.",
                    details={"segment": part},
                )
            str_arg = m.group("dq") if m.group("dq") is not None else m.group("sq")
            segments.append(ComPathSegment(name=name, is_call=True, arg=str(str_arg)))
        else:
            segments.append(ComPathSegment(name=name, is_call=False, arg=None))

    return segments


def _is_blocked_member(name: str, parent_name: str | None = None) -> bool:
    low = name.strip().lower()
    if low in COM_PROBE_HARD_BLOCKLIST or low.startswith("saveas"):
        return True
    if parent_name is not None and (parent_name.strip().lower(), low) in COM_PROBE_QUALIFIED_BLOCKLIST:
        return True
    return False


def _looks_like_filesystem_path(val: str) -> bool:
    s = val.strip()
    if not s:
        return False
    if "\\" in s or "/" in s:
        return True
    if len(s) >= 2 and s[1] == ":" and s[0].isalpha():
        return True
    low = s.lower()
    return any(low.endswith(ext) for ext in _PATH_LIKE_EXTENSIONS)


def _validate_path_args(
    args: Sequence[Any],
    *,
    allowed_roots: Sequence[Path] | None,
    exempt_roots: Sequence[Path] | None,
) -> None:
    if not allowed_roots:
        return
    for arg in args:
        if isinstance(arg, str) and _looks_like_filesystem_path(arg):
            try:
                normalize_and_validate_path(
                    arg,
                    allowed_roots=allowed_roots,
                    exempt_roots=exempt_roots,
                )
            except SafetyError as exc:
                raise InventorHandlerError(
                    code=exc.code,
                    message=exc.message,
                    details=exc.details,
                    recovery_hint=exc.recovery_hint,
                ) from exc
        elif isinstance(arg, (list, tuple)):
            _validate_path_args(arg, allowed_roots=allowed_roots, exempt_roots=exempt_roots)
        elif isinstance(arg, dict) and "__com_ref__" not in arg:
            _validate_path_args(
                list(arg.values()),
                allowed_roots=allowed_roots,
                exempt_roots=exempt_roots,
            )


def _validate_com_ref_args(
    value: Any,
    *,
    allowed_roots: Sequence[Path] | None,
    exempt_roots: Sequence[Path] | None,
) -> None:
    if isinstance(value, dict):
        if "__com_ref__" in value:
            ref = value["__com_ref__"]
            if not isinstance(ref, dict):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "__com_ref__ argument must be an object with 'root' and 'path'.",
                )
            ref_root = ref.get("root", "active_doc")
            if ref_root not in ("app", "active_doc", "doc"):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported __com_ref__ root '{ref_root}'; must be 'app', 'active_doc', or 'doc'.",
                    details={"root": ref_root},
                )
            ref_fp = ref.get("file_path")
            if ref_fp is not None:
                if not isinstance(ref_fp, str) or not ref_fp.strip():
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "__com_ref__ file_path must be a non-empty string.",
                    )
                try:
                    normalize_and_validate_path(
                        ref_fp,
                        allowed_roots=allowed_roots,
                        exempt_roots=exempt_roots,
                    )
                except SafetyError as exc:
                    raise InventorHandlerError(
                        code=exc.code,
                        message=exc.message,
                        details=exc.details,
                        recovery_hint=exc.recovery_hint,
                    ) from exc
            ref_path = str(ref.get("path", "") or "")
            ref_segs = parse_com_path(ref_path)
            rprev: str | None = None
            for rseg in ref_segs:
                if _is_blocked_member(rseg.name, rprev):
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        f"COM member '{rseg.name}' inside __com_ref__ is forbidden.",
                        details={"member": rseg.name, "path": ref_path},
                    )
                rprev = rseg.name
            return
        for v in value.values():
            _validate_com_ref_args(
                v, allowed_roots=allowed_roots, exempt_roots=exempt_roots
            )
    elif isinstance(value, (list, tuple)):
        for item in value:
            _validate_com_ref_args(
                item, allowed_roots=allowed_roots, exempt_roots=exempt_roots
            )


def validate_com_probe_policy(
    *,
    action: str,
    path: str = "",
    operation: str = "get_property",
    member_name: str | None = None,
    args: Sequence[Any] = (),
    allow_write: bool = False,
    root: str = "active_doc",
    allowed_roots: Sequence[Path] | None = None,
    exempt_roots: Sequence[Path] | None = None,
) -> list[ComPathSegment]:
    """Enforce ``com_probe`` path parser, blocklist, write-gate, and arg-path policies."""
    segments = parse_com_path(path)

    prev_name: str | None = None
    for seg in segments:
        if _is_blocked_member(seg.name, prev_name):
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"COM member '{seg.name}' is forbidden by the com_probe security blocklist.",
                details={"member": seg.name, "path": path},
            )
        prev_name = seg.name

    # Validate any nested __com_ref__ arguments recursively
    _validate_com_ref_args(args, allowed_roots=allowed_roots, exempt_roots=exempt_roots)

    if action == "invoke_com":
        if not member_name or not _SAFE_IDENT_RE.match(member_name.strip()):
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Invalid member_name {member_name!r}; must match [A-Za-z][A-Za-z0-9_]*.",
            )
        clean_member = member_name.strip()
        if _is_blocked_member(clean_member, prev_name):
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"COM member '{clean_member}' is forbidden by the com_probe security blocklist.",
                details={"member": clean_member, "path": path},
            )

        if allow_write and root == "app":
            chain = [seg.name.lower() for seg in segments] + [clean_member.lower()]
            forbidden_doc_roots = {"documents", "activeeditdocument", "activeeditobject"}
            has_forbidden_seg = any(name in forbidden_doc_roots for name in chain)
            has_active_view_doc = any(
                chain[i] == "activeview" and chain[i + 1] == "document"
                for i in range(len(chain) - 1)
            )
            if has_forbidden_seg or has_active_view_doc:
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    "Mutating documents via root='app' path traversal is not allowed under CoW. "
                    "Use root='doc' or root='active_doc' with output_path/in_place to mutate documents safely under CoW.",
                    details={"path": path, "member": clean_member, "root": root},
                )

        if operation == "set_property":
            if not allow_write:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "set_property requires allow_write=True.",
                    details={"member": clean_member, "operation": operation},
                )
            if len(args) != 1:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"set_property requires exactly 1 value in args, got {len(args)}.",
                )
        elif operation == "call_method":
            if not allow_write and clean_member.lower() not in _READONLY_METHODS_LOWER:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Method '{clean_member}' is not in the read-only com_probe allowlist; set allow_write=True to invoke mutating COM methods.",
                    details={
                        "member": clean_member,
                        "readonly_allowlist": sorted(COM_PROBE_READONLY_METHODS),
                    },
                )
        elif operation != "get_property":
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported invoke_com operation '{operation}'.",
            )

        if allow_write:
            _validate_path_args(args, allowed_roots=allowed_roots, exempt_roots=exempt_roots)

    return segments


# ---------------------------------------------------------------------------
# Tool 32: manage_ilogic
# ---------------------------------------------------------------------------


def _find_attribute_set(doc: Any, name: str) -> Any | None:
    try:
        asets = doc.AttributeSets
        if not bool(asets.NameIsUsed(name)):
            return None
        for aset in iter_com_collection(asets):
            if str(getattr(aset, "Name", "")) == name:
                return aset
    except Exception:
        pass
    return None


def _read_ilogic_triggers(doc: Any, app: Any) -> tuple[dict[str, list[str]], str | None]:
    triggers: dict[str, list[str]] = {}
    aset = _find_attribute_set(doc, "iLogicEventTriggers")
    if aset is not None:
        bucket: dict[str, list[tuple[int, str]]] = {}
        for attr in iter_com_collection(aset):
            try:
                aname = str(attr.Name)
                aval = str(attr.Value)
            except Exception:
                continue
            if "__" in aname:
                ev, idx_str = aname.rsplit("__", 1)
                try:
                    idx = int(idx_str)
                except ValueError:
                    ev = aname
                    idx = 0
                bucket.setdefault(ev, []).append((idx, aval))
            elif ":" in aname:
                ev, idx_str = aname.rsplit(":", 1)
                try:
                    idx = int(idx_str)
                except ValueError:
                    ev = aname
                    idx = 0
                bucket.setdefault(ev, []).append((idx, aval))
            else:
                try:
                    parsed = json.loads(aval)
                    if isinstance(parsed, list):
                        bucket.setdefault(aname, []).extend(
                            (i, str(item)) for i, item in enumerate(parsed)
                        )
                        continue
                except Exception:
                    pass
                bucket.setdefault(aname, []).append((0, aval))
        for ev, items in bucket.items():
            items.sort(key=lambda pair: pair[0])
            triggers[ev] = [name for _, name in items]
    else:
        # Fallback: inspect native iLogicEventsRules PropertySet if present
        with contextlib.suppress(Exception):
            for ps in iter_com_collection(doc.PropertySets):
                if str(getattr(ps, "InternalName", "")).upper() == _ILOGIC_EVENTS_RULES_GUID:
                    bucket_ps: dict[str, list[tuple[int, str]]] = {}
                    for prop in iter_com_collection(ps):
                        pname = str(getattr(prop, "Name", ""))
                        pval = str(getattr(prop, "Value", ""))
                        m = re.match(r"^([A-Za-z_]+?)(\d+)$", pname)
                        if m and pval:
                            bucket_ps.setdefault(m.group(1), []).append((int(m.group(2)), pval))
                    for ev, items in bucket_ps.items():
                        items.sort(key=lambda pair: pair[0])
                        triggers[ev] = [val for _, val in items]

    filter_name: str | None = None
    with contextlib.suppress(Exception):
        raw_filter = int(app.iLogicOptions.EventTriggersFilter)
        filter_name = _ENUM_TO_TRIGGER_FILTER.get(raw_filter)
    return triggers, filter_name


def _write_ilogic_triggers(
    doc: Any,
    app: Any,
    triggers: dict[str, list[str]] | None,
    event_triggers_filter: str | None,
) -> None:
    if triggers is not None:
        has_any = any(bool(v) for v in triggers.values())
        enabled_set = _find_attribute_set(doc, "iLogicEventsEnabled")
        if enabled_set is None:
            enabled_set = doc.AttributeSets.Add("iLogicEventsEnabled")
        for attr in list(iter_com_collection(enabled_set)):
            with contextlib.suppress(Exception):
                attr.Delete()
        enabled_set.Add("iLogicEventsEnabled", _ATTR_INTEGER_TYPE, 1 if has_any else 0)

        trig_set = _find_attribute_set(doc, "iLogicEventTriggers")
        if trig_set is None:
            trig_set = doc.AttributeSets.Add("iLogicEventTriggers")
        for attr in list(iter_com_collection(trig_set)):
            with contextlib.suppress(Exception):
                attr.Delete()

        for event_name, rule_names in triggers.items():
            ev = str(event_name).strip()
            for idx, rname in enumerate(rule_names):
                trig_set.Add(f"{ev}__{idx}", _ATTR_STRING_TYPE, str(rname).strip())

        # Best-effort sync to native Inventor iLogicEventsRules PropertySet for known events
        with contextlib.suppress(Exception):
            target_ps = None
            for ps in iter_com_collection(doc.PropertySets):
                if str(getattr(ps, "InternalName", "")).upper() == _ILOGIC_EVENTS_RULES_GUID:
                    target_ps = ps
                    break
            if target_ps is None and has_any:
                target_ps = doc.PropertySets.Add("_iLogicEventsRules", _ILOGIC_EVENTS_RULES_GUID)
            if target_ps is not None:
                for p in list(iter_com_collection(target_ps)):
                    with contextlib.suppress(Exception):
                        p.Delete()
                for event_name, rule_names in triggers.items():
                    base = _ILOGIC_EVENT_PROPID_BASES.get(event_name)
                    if base is not None:
                        for idx, rname in enumerate(rule_names):
                            target_ps.Add(str(rname).strip(), f"{event_name}{idx}", base + idx)

    if event_triggers_filter is not None:
        enum_val = _TRIGGER_FILTER_TO_ENUM.get(event_triggers_filter)
        if enum_val is None:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Invalid event_triggers_filter '{event_triggers_filter}'.",
            )
        app.iLogicOptions.EventTriggersFilter = enum_val


def _serialize_ilogic_rule(rule: Any) -> dict[str, Any]:
    return {
        "name": str(getattr(rule, "Name", "")),
        "text": str(getattr(rule, "Text", "")),
        "is_active": bool(getattr(rule, "IsActive", True)),
        "automatic_on_param_change": bool(getattr(rule, "AutomaticOnParamChange", True)),
        "silent_operation": bool(getattr(rule, "SilentOperation", False)),
    }


def _find_ilogic_rule(auto: Any, doc: Any, rule_name: str) -> tuple[str, Any]:
    rules = _list_doc_ilogic_rules(auto, doc)
    target = rule_name.strip()
    matched = next((r for r in rules if r == target or r.lower() == target.lower()), None)
    if matched is None:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"iLogic rule '{target}' not found in '{doc.DisplayName}'. Available rules: {rules}.",
            details={"rule_name": target, "available_rules": rules},
        )
    rule_obj = auto.GetRule(doc, matched)
    if rule_obj is None:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"iLogic rule '{matched}' could not be retrieved.",
        )
    return matched, rule_obj


def handle_manage_ilogic(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_ILOGIC``."""
    action = str(params["action"])
    rule_name = params.get("rule_name")
    rule_text = params.get("rule_text")
    is_active = params.get("is_active")
    auto_on_param = params.get("automatic_on_param_change")
    silent_op = params.get("silent_operation")
    arguments = params.get("arguments")
    triggers = params.get("triggers")
    event_triggers_filter = params.get("event_triggers_filter")
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action in ("list", "get", "get_triggers"):
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            auto = _get_ilogic_automation(ctx.app)
            rules = _list_doc_ilogic_rules(auto, doc)
            rule_detail: dict[str, Any] | None = None
            event_triggers: dict[str, list[str]] = {}
            filter_val: str | None = None

            if action == "get":
                if not rule_name or not str(rule_name).strip():
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "rule_name is required when action='get'.",
                    )
                _, rule_obj = _find_ilogic_rule(auto, doc, str(rule_name))
                rule_detail = _serialize_ilogic_rule(rule_obj)
            elif action == "get_triggers":
                event_triggers, filter_val = _read_ilogic_triggers(doc, ctx.app)

            return {
                "action": action,
                "display_name": str(doc.DisplayName),
                "rules": rules,
                "rule_detail": rule_detail,
                "event_triggers": event_triggers,
                "event_triggers_filter": filter_val,
                "executed_rule": None,
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    def _mutator(app: Any, doc: Any) -> dict[str, Any]:
        auto = _get_ilogic_automation(app)
        rule_detail: dict[str, Any] | None = None
        event_triggers: dict[str, list[str]] = {}
        filter_val: str | None = None
        executed_rule: str | None = None

        if action == "create":
            if not rule_name or not str(rule_name).strip() or rule_text is None:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "create requires non-empty rule_name and rule_text.",
                )
            clean_name = str(rule_name).strip()
            existing_rules = _list_doc_ilogic_rules(auto, doc)
            if any(r.lower() == clean_name.lower() for r in existing_rules):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"iLogic rule '{clean_name}' already exists in '{doc.DisplayName}'.",
                    details={"rule_name": clean_name},
                )
            rule_obj = auto.AddRule(doc, clean_name, str(rule_text))
            if is_active is not None:
                rule_obj.IsActive = bool(is_active)
            if auto_on_param is not None:
                rule_obj.AutomaticOnParamChange = bool(auto_on_param)
            if silent_op is not None:
                rule_obj.SilentOperation = bool(silent_op)
            doc.Update2(True)
            rule_detail = _serialize_ilogic_rule(rule_obj)

        elif action == "update":
            if not rule_name or not str(rule_name).strip():
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "rule_name is required when action='update'.",
                )
            _, rule_obj = _find_ilogic_rule(auto, doc, str(rule_name))
            if rule_text is not None:
                rule_obj.Text = str(rule_text)
            if is_active is not None:
                rule_obj.IsActive = bool(is_active)
            if auto_on_param is not None:
                rule_obj.AutomaticOnParamChange = bool(auto_on_param)
            if silent_op is not None:
                rule_obj.SilentOperation = bool(silent_op)
            doc.Update2(True)
            rule_detail = _serialize_ilogic_rule(rule_obj)

        elif action == "delete":
            if not rule_name or not str(rule_name).strip():
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "rule_name is required when action='delete'.",
                )
            matched, _ = _find_ilogic_rule(auto, doc, str(rule_name))
            auto.DeleteRule(doc, matched)
            doc.Update2(True)

        elif action == "run":
            if not rule_name or not str(rule_name).strip():
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "rule_name is required when action='run'.",
                )
            matched, _ = _find_ilogic_rule(auto, doc, str(rule_name))
            if arguments:
                nvm = app.TransientObjects.CreateNameValueMap()
                for k, v in arguments.items():
                    nvm.Add(str(k), v)
                auto.RunRuleWithArguments(doc, matched, nvm)
            else:
                auto.RunRule(doc, matched)
            doc.Update2(True)
            executed_rule = matched

        elif action == "set_triggers":
            if triggers is None and event_triggers_filter is None:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "set_triggers requires triggers and/or event_triggers_filter.",
                )
            _write_ilogic_triggers(doc, app, triggers, event_triggers_filter)
            event_triggers, filter_val = _read_ilogic_triggers(doc, app)

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported manage_ilogic action '{action}'.",
            )

        rules = _list_doc_ilogic_rules(auto, doc)
        return {
            "rules": rules,
            "rule_detail": rule_detail,
            "event_triggers": event_triggers,
            "event_triggers_filter": filter_val,
            "executed_rule": executed_rule,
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
        "action": action,
        "display_name": cow_meta["display_name"],
        "rules": result["rules"],
        "rule_detail": result["rule_detail"],
        "event_triggers": result["event_triggers"],
        "event_triggers_filter": result["event_triggers_filter"],
        "executed_rule": result["executed_rule"],
        "target_path": cow_meta["target_path"],
        "saved_to_disk": cow_meta["saved_to_disk"],
        "sha256": cow_meta["sha256"],
        "worker_status": ctx.worker_status_dict(),
    }


# ---------------------------------------------------------------------------
# Tool 33: manage_transactions
# ---------------------------------------------------------------------------


def _is_ambient_unidentified_txn(cur_name: str | None) -> bool:
    return cur_name is not None and cur_name.strip().lower() == "unidentified transaction"


def _read_tm_counts(tm: Any) -> tuple[int, int, str | None, int | None, bool]:
    committed_count = int(tm.CommittedTransactions.Count)
    undone_count = int(tm.UndoneTransactions.Count)
    cur_txn = getattr(tm, "CurrentTransaction", None)
    raw_name = str(cur_txn.DisplayName) if cur_txn is not None else None
    cur_id = int(cur_txn.Id) if cur_txn is not None else None
    is_ambient = _is_ambient_unidentified_txn(raw_name)
    is_explicit_active = cur_txn is not None and not is_ambient
    reported_name = raw_name if is_explicit_active else None
    return committed_count, undone_count, reported_name, cur_id, is_explicit_active


def handle_manage_transactions(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_TRANSACTIONS``."""
    action = str(params["action"])
    display_name = str(params.get("display_name") or "InventorMCP Transaction")
    steps = int(params.get("steps", 1))
    checkpoint_id = params.get("checkpoint_id")
    doc_name = params.get("doc_name")

    if steps < 1:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"steps must be >= 1, got {steps}.",
        )

    app = ctx.ensure_app()
    doc = find_open_document(app, doc_name=str(doc_name)) if doc_name else app.ActiveDocument
    if doc is None:
        raise InventorHandlerError(
            ErrorCode.DOCUMENT_NOT_OPEN,
            f"Open document '{doc_name}' was not found."
            if doc_name
            else "No active document is currently open in Inventor.",
        )

    doc_internal = str(getattr(doc, "InternalName", "") or "")
    doc_disp = str(getattr(doc, "DisplayName", ""))
    tm = app.TransactionManager
    active_cp_id: int | None = None

    with session_lock_if_attached(ctx):
        _, _, _, cur_id, is_explicit_active = _read_tm_counts(tm)

        if action == "status":
            pass

        elif action == "start":
            txn = tm.StartTransaction(doc, display_name)
            txn_id = int(txn.Id)
            ctx.tracked_transactions[:] = [
                r for r in ctx.tracked_transactions if r["state"] != "undone"
            ]
            ctx.tracked_transactions.append(
                {
                    "id": txn_id,
                    "display_name": str(getattr(txn, "DisplayName", display_name)),
                    "doc_internal": doc_internal,
                    "state": "active",
                    "txn": txn,
                }
            )

        elif action == "commit":
            active_recs = [
                r
                for r in ctx.tracked_transactions
                if r["state"] == "active"
                and (not doc_internal or r["doc_internal"] == doc_internal)
            ]
            if not active_recs:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    "No active worker-tracked transaction to commit.",
                )
            rec = active_recs[-1]
            if cur_id is not None and cur_id != rec["id"]:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Current Inventor TransactionManager transaction does not match worker-tracked transaction.",
                    details={"current_txn_id": cur_id, "tracked_txn_id": rec["id"]},
                )
            tm.EndTransaction()
            rec["state"] = "committed"
            rec["commit_seq"] = next(_TXN_SEQ)
            rec.pop("undo_seq", None)
            ctx.tracked_transactions[:] = [
                r for r in ctx.tracked_transactions if r["state"] != "undone"
            ]

        elif action == "abort":
            active_recs = [
                r
                for r in ctx.tracked_transactions
                if r["state"] == "active"
                and (not doc_internal or r["doc_internal"] == doc_internal)
            ]
            if not active_recs:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    "No active worker-tracked transaction to abort.",
                )
            rec = active_recs[-1]
            if cur_id is not None and cur_id != rec["id"]:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Current Inventor TransactionManager transaction does not match worker-tracked transaction.",
                    details={"current_txn_id": cur_id, "tracked_txn_id": rec["id"]},
                )
            try:
                rec["txn"].Abort()
            except Exception:
                tm.AbortTransaction(_TXN_POINT_CURRENT, rec["txn"])
            rec["state"] = "aborted"
            for cid in [k for k, v in ctx.tracked_checkpoints.items() if v["txn_id"] == rec["id"]]:
                ctx.tracked_checkpoints.pop(cid, None)
            with contextlib.suppress(Exception):
                doc.Update2(True)

        elif action == "set_checkpoint":
            active_recs = [
                r
                for r in ctx.tracked_transactions
                if r["state"] == "active"
                and (not doc_internal or r["doc_internal"] == doc_internal)
            ]
            if not active_recs:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    "set_checkpoint requires an active worker-tracked transaction.",
                )
            rec = active_recs[-1]
            if cur_id is not None and cur_id != rec["id"]:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Current transaction is not worker-tracked; refusing to set checkpoint.",
                )
            cp = tm.SetCheckPoint()
            cp_id = ctx.next_checkpoint_id
            ctx.next_checkpoint_id += 1
            ctx.tracked_checkpoints[cp_id] = {
                "checkpoint_id": cp_id,
                "com_id": int(cp.Id),
                "txn_id": rec["id"],
                "doc_internal": doc_internal,
                "checkpoint": cp,
            }
            active_cp_id = cp_id

        elif action == "goto_checkpoint":
            if checkpoint_id is None:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "checkpoint_id is required when action='goto_checkpoint'.",
                )
            cp_id_int = int(checkpoint_id)
            cp_rec = ctx.tracked_checkpoints.get(cp_id_int)
            if cp_rec is None or (doc_internal and cp_rec["doc_internal"] != doc_internal):
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Worker-tracked checkpoint {cp_id_int} was not found.",
                    details={"checkpoint_ids": sorted(ctx.tracked_checkpoints.keys())},
                )
            if not is_explicit_active or cur_id is None or cur_id != cp_rec["txn_id"]:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "goto_checkpoint can only restore a checkpoint within its still-active transaction.",
                )
            tm.GoToCheckPoint(cp_rec["checkpoint"])
            for k in [
                cid
                for cid, v in ctx.tracked_checkpoints.items()
                if v["txn_id"] == cp_rec["txn_id"] and cid > cp_id_int
            ]:
                ctx.tracked_checkpoints.pop(k, None)
            active_cp_id = cp_id_int
            with contextlib.suppress(Exception):
                doc.Update2(True)

        elif action == "undo":
            if any(r["state"] == "active" for r in ctx.tracked_transactions) or is_explicit_active:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Cannot undo while an active transaction is uncommitted; commit or abort it first.",
                )
            committed_tracked = sorted(
                [
                    r
                    for r in ctx.tracked_transactions
                    if r["state"] == "committed"
                    and (not doc_internal or r["doc_internal"] == doc_internal)
                ],
                key=lambda r: int(r.get("commit_seq", 0)),
            )
            if len(committed_tracked) < steps:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Cannot undo {steps} step(s): only {len(committed_tracked)} worker-tracked committed transaction(s) exist.",
                )
            for _ in range(steps):
                # Ensure top of CommittedTransactions belongs to our tracked stack
                comm_coll = tm.CommittedTransactions
                if int(comm_coll.Count) == 0:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        "No committed transactions remaining in TransactionManager.",
                    )
                top_txn = comm_coll.Item(int(comm_coll.Count))
                top_id = int(top_txn.Id)
                rec = committed_tracked.pop()
                if top_id != rec["id"]:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "Top TransactionManager transaction does not belong to this worker; refusing to undo external GUI transaction.",
                        details={"top_txn_id": top_id, "tracked_txn_id": rec["id"]},
                    )
                tm.UndoTransaction()
                rec["state"] = "undone"
                rec["undo_seq"] = next(_TXN_SEQ)

        elif action == "redo":
            if any(r["state"] == "active" for r in ctx.tracked_transactions) or is_explicit_active:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "Cannot redo while an active transaction is uncommitted; commit or abort it first.",
                )
            undone_tracked = sorted(
                [
                    r
                    for r in ctx.tracked_transactions
                    if r["state"] == "undone"
                    and (not doc_internal or r["doc_internal"] == doc_internal)
                ],
                key=lambda r: int(r.get("undo_seq", 0)),
            )
            if len(undone_tracked) < steps:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Cannot redo {steps} step(s): only {len(undone_tracked)} worker-tracked undone transaction(s) exist.",
                )
            for _ in range(steps):
                undone_coll = tm.UndoneTransactions
                if int(undone_coll.Count) == 0:
                    raise InventorHandlerError(
                        ErrorCode.NODE_NOT_FOUND,
                        "No undone transactions remaining in TransactionManager.",
                    )
                top_undone = undone_coll.Item(int(undone_coll.Count))
                top_id = int(top_undone.Id)
                # Also check Item(1) in case UndoneTransactions is LIFO-ordered at index 1
                first_id = int(undone_coll.Item(1).Id)
                rec = undone_tracked.pop()
                if rec["id"] not in (top_id, first_id):
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "Next undone transaction does not belong to this worker; refusing to redo external GUI transaction.",
                        details={"undone_ids": [first_id, top_id], "tracked_txn_id": rec["id"]},
                    )
                tm.RedoTransaction()
                rec["state"] = "committed"
                rec["commit_seq"] = next(_TXN_SEQ)
                rec.pop("undo_seq", None)
            with contextlib.suppress(Exception):
                doc.Update2(True)

        else:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"Unsupported manage_transactions action '{action}'.",
            )

        committed_count, undone_count, cur_name, _, _ = _read_tm_counts(tm)

    return {
        "action": action,
        "display_name": doc_disp,
        "committed_count": committed_count,
        "undone_count": undone_count,
        "current_transaction_name": cur_name,
        "tracked_transaction_count": len(
            [r for r in ctx.tracked_transactions if r["state"] in ("active", "committed", "undone")]
        ),
        "checkpoint_ids": sorted(ctx.tracked_checkpoints.keys()),
        "active_checkpoint_id": active_cp_id,
        "worker_status": ctx.worker_status_dict(),
    }


# ---------------------------------------------------------------------------
# Tool 34: manage_content_center
# ---------------------------------------------------------------------------


def _scan_installed_idcl_libraries(app: Any) -> list[str]:
    dirs: list[Path] = [DEFAULT_CC_LIBRARIES_DIR]
    with contextlib.suppress(Exception):
        cc_path = str(getattr(app.FileLocations, "ContentCenterPath", "") or "")
        if cc_path:
            dirs.append(Path(cc_path))
    found: set[str] = set()
    for d in dirs:
        if d.is_dir():
            for p in d.glob("*.idcl"):
                found.add(p.name)
    return sorted(found)


def _probe_live_content_center(app: Any) -> tuple[bool, Any | None, str | None]:
    try:
        cc = app.ContentCenter
    except Exception as exc:
        return False, None, f"app.ContentCenter unavailable: {exc}"
    if cc is None:
        return False, None, "app.ContentCenter returned None."
    try:
        top_node = cc.TreeViewTopNode
    except Exception as exc:
        return False, None, f"ContentCenter.TreeViewTopNode unavailable: {exc}"
    if top_node is None:
        return False, None, "ContentCenter.TreeViewTopNode is None."
    try:
        child_count = int(top_node.ChildNodes.Count)
        fam_count = int(top_node.Families.Count)
    except Exception as exc:
        return False, None, f"Failed to query ContentCenter nodes: {exc}"
    if child_count == 0 and fam_count == 0:
        return (
            False,
            top_node,
            "Content Center has 0 mounted categories/families in the active Inventor project (.ipj).",
        )
    return True, top_node, None


def _resolve_cc_category_node(top_node: Any, category_path: str | None) -> Any:
    if not category_path or not category_path.strip():
        return top_node
    parts = [p.strip() for p in re.split(r"[\\/]+", category_path.strip()) if p.strip()]
    cur = top_node
    for seg in parts:
        seg_low = seg.lower()
        matched = None
        children = list(iter_com_collection(cur.ChildNodes))
        for child in children:
            disp = str(getattr(child, "DisplayName", "") or "")
            internal = str(getattr(child, "InternalName", "") or "")
            if disp == seg or internal == seg:
                matched = child
                break
        if matched is None:
            for child in children:
                disp = str(getattr(child, "DisplayName", "") or "").lower()
                internal = str(getattr(child, "InternalName", "") or "").lower()
                if disp == seg_low or internal == seg_low:
                    matched = child
                    break
        if matched is None:
            for child in children:
                disp = str(getattr(child, "DisplayName", "") or "").lower()
                if seg_low in disp:
                    matched = child
                    break
        if matched is None:
            avail = [str(getattr(c, "DisplayName", "")) for c in children[:25]]
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Content Center category '{seg}' not found in path '{category_path}'.",
                details={"segment": seg, "available_children": avail},
            )
        cur = matched
    return cur


def _find_cc_family(top_node: Any, category_path: str | None, family_name: str) -> Any:
    start_node = _resolve_cc_category_node(top_node, category_path)
    target = family_name.strip()
    target_low = target.lower()

    queue: deque[Any] = deque([start_node])
    visited = 0
    partial_match: Any | None = None
    while queue and visited < 500:
        node = queue.popleft()
        visited += 1
        with contextlib.suppress(Exception):
            for fam in iter_com_collection(node.Families):
                disp = str(getattr(fam, "DisplayName", "") or "")
                internal = str(getattr(fam, "InternalName", "") or "")
                if disp == target or internal == target or disp.lower() == target_low or internal.lower() == target_low:
                    return fam
                if partial_match is None and target_low in disp.lower():
                    partial_match = fam
        with contextlib.suppress(Exception):
            for child in iter_com_collection(node.ChildNodes):
                queue.append(child)

    if partial_match is not None:
        return partial_match

    raise InventorHandlerError(
        ErrorCode.NODE_NOT_FOUND,
        f"Content Center family '{family_name}' was not found.",
        details={"family_name": family_name, "category_path": category_path},
    )


def _read_cc_table(
    family: Any,
    row_filter: dict[str, str] | None,
    max_items: int,
) -> tuple[list[str], list[dict[str, Any]]]:
    cols_raw = list(iter_com_collection(family.TableColumns))
    col_names: list[str] = []
    col_internal: list[str] = []
    for c in cols_raw:
        col_names.append(str(getattr(c, "DisplayHeading", "") or getattr(c, "InternalName", "")))
        col_internal.append(str(getattr(c, "InternalName", "") or ""))

    filter_norm = (
        {str(k).strip().lower(): str(v).strip().lower() for k, v in row_filter.items()}
        if row_filter
        else None
    )

    rows_out: list[dict[str, Any]] = []
    for row_idx, row in enumerate(iter_com_collection(family.TableRows), start=1):
        row_vals: dict[str, Any] = {"row_index": row_idx}
        match_ok = True
        for col_idx, cname in enumerate(col_names, start=1):
            val = ""
            with contextlib.suppress(Exception):
                val = str(row.GetCellValue(col_idx))
            row_vals[cname] = val
            if filter_norm:
                int_name = col_internal[col_idx - 1].lower()
                for fk, fv in filter_norm.items():
                    if fk == cname.lower() or fk == int_name:
                        if fv not in val.lower():
                            match_ok = False
        if filter_norm:
            # Ensure all filter keys matched at least one column
            known_keys = {c.lower() for c in col_names} | {c.lower() for c in col_internal}
            for fk in filter_norm:
                if fk not in known_keys:
                    match_ok = False
        if match_ok:
            rows_out.append(row_vals)
            if len(rows_out) >= max_items:
                break

    return col_names, rows_out


def _invoke_create_member(family: Any, row_obj: Any, custom_path: str | None) -> str:
    try:
        if custom_path is not None:
            # 1 = ContentMemberRefreshEnum.kUseDefaultRefreshSetting
            res = family.CreateMember(row_obj, 0, "", 1, True, custom_path)
        else:
            res = family.CreateMember(row_obj, 0, "")
    except pywintypes.com_error as exc:
        hresult, msg = format_com_error(exc)
        raise InventorHandlerError(
            ErrorCode.COM_ERROR,
            f"ContentFamily.CreateMember raised COM error: {msg}",
            details={"hresult": hresult, "custom_path": custom_path},
        ) from exc

    def _unwrap_variant(val: Any) -> Any:
        return getattr(val, "value", val)

    if isinstance(res, tuple):
        member_file = str(_unwrap_variant(res[0]) or "")
        fail_reason = int(_unwrap_variant(res[1]) or 0) if len(res) > 1 else 0
        fail_msg = str(_unwrap_variant(res[2]) or "") if len(res) > 2 else ""
    else:
        member_file = str(_unwrap_variant(res) or "")
        fail_reason = 0
        fail_msg = ""

    if not member_file:
        raise InventorHandlerError(
            ErrorCode.COM_ERROR,
            f"ContentFamily.CreateMember failed (reason={fail_reason}): {fail_msg or 'empty member path'}",
            details={"failure_reason": fail_reason, "failure_message": fail_msg},
        )
    return member_file


def handle_manage_content_center(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_CONTENT_CENTER``."""
    action = str(params["action"])
    category_path = params.get("category_path")
    family_name = params.get("family_name")
    row_index = int(params.get("row_index", 1))
    row_filter = params.get("row_filter")
    member_output_path = params.get("member_output_path")
    target_asm_file = params.get("target_assembly_file_path")
    target_asm_doc = params.get("target_assembly_doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))
    position_mm = params.get("position_mm")
    max_items = int(params.get("max_items", 50))

    app = ctx.ensure_app()
    installed_libs = _scan_installed_idcl_libraries(app)
    available, top_node, unavailable_reason = _probe_live_content_center(app)

    if action == "status":
        return {
            "action": "status",
            "available": available,
            "reason": unavailable_reason,
            "installed_libraries": installed_libs,
            "categories": [],
            "families": [],
            "columns": [],
            "rows": [],
            "placed_member_path": None,
            "placed_occurrence_name": None,
            "target_path": None,
            "saved_to_disk": False,
            "sha256": None,
            "worker_status": ctx.worker_status_dict(),
        }

    if not available or top_node is None:
        if action in ("browse", "list_members"):
            return {
                "action": action,
                "available": False,
                "reason": unavailable_reason,
                "installed_libraries": installed_libs,
                "categories": [],
                "families": [],
                "columns": [],
                "rows": [],
                "placed_member_path": None,
                "placed_occurrence_name": None,
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }
        raise InventorHandlerError(
            ErrorCode.INVENTOR_UNAVAILABLE,
            unavailable_reason or "Content Center is not available in the active Inventor session.",
            details={"installed_libraries": installed_libs},
        )

    if action == "browse":
        node = _resolve_cc_category_node(top_node, category_path)
        categories: list[dict[str, Any]] = []
        for child in list(iter_com_collection(node.ChildNodes))[:max_items]:
            categories.append(
                {
                    "display_name": str(getattr(child, "DisplayName", "")),
                    "internal_name": str(getattr(child, "InternalName", "")),
                    "full_path": str(getattr(child, "FullTreeViewPath", "")),
                    "child_count": int(getattr(child.ChildNodes, "Count", 0)),
                    "family_count": int(getattr(child.Families, "Count", 0)),
                }
            )
        families: list[dict[str, Any]] = []
        for fam in list(iter_com_collection(node.Families))[:max_items]:
            families.append(
                {
                    "display_name": str(getattr(fam, "DisplayName", "")),
                    "internal_name": str(getattr(fam, "InternalName", "")),
                    "standard": str(getattr(fam, "Standard", "")),
                    "standard_organization": str(getattr(fam, "StandardOrganization", "")),
                    "row_count": int(getattr(fam.TableRows, "Count", 0)),
                }
            )
        return {
            "action": "browse",
            "available": True,
            "reason": None,
            "installed_libraries": installed_libs,
            "categories": categories,
            "families": families,
            "columns": [],
            "rows": [],
            "placed_member_path": None,
            "placed_occurrence_name": None,
            "target_path": None,
            "saved_to_disk": False,
            "sha256": None,
            "worker_status": ctx.worker_status_dict(),
        }

    if action == "list_members":
        if not family_name or not str(family_name).strip():
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "family_name is required when action='list_members'.",
            )
        fam = _find_cc_family(top_node, category_path, str(family_name))
        columns, rows = _read_cc_table(fam, row_filter, max_items)
        return {
            "action": "list_members",
            "available": True,
            "reason": None,
            "installed_libraries": installed_libs,
            "categories": [],
            "families": [
                {
                    "display_name": str(getattr(fam, "DisplayName", "")),
                    "internal_name": str(getattr(fam, "InternalName", "")),
                }
            ],
            "columns": columns,
            "rows": rows,
            "placed_member_path": None,
            "placed_occurrence_name": None,
            "target_path": None,
            "saved_to_disk": False,
            "sha256": None,
            "worker_status": ctx.worker_status_dict(),
        }

    if action == "place_member":
        if not family_name or not str(family_name).strip():
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "family_name is required when action='place_member'.",
            )
        fam = _find_cc_family(top_node, category_path, str(family_name))
        target_row_idx = row_index
        if row_filter:
            _, matched_rows = _read_cc_table(fam, row_filter, 1)
            if not matched_rows:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"No Content Center row in family '{family_name}' matched filter {row_filter}.",
                )
            target_row_idx = int(matched_rows[0]["row_index"])

        total_rows = int(fam.TableRows.Count)
        if target_row_idx < 1 or target_row_idx > total_rows:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"row_index {target_row_idx} out of range (1..{total_rows}).",
            )
        row_obj = fam.TableRows.Item(target_row_idx)

        validated_member_out: Path | None = (
            validate_user_path(str(member_output_path), ctx)
            if member_output_path is not None
            else None
        )

        with session_lock_if_attached(ctx):
            if validated_member_out is not None:
                validated_member_out.parent.mkdir(parents=True, exist_ok=True)
                try:
                    placed_member_path = _invoke_create_member(
                        fam, row_obj, str(validated_member_out)
                    )
                except InventorHandlerError:
                    # Non-custom standard families may reject Custom=True; create standard then copy
                    std_path = _invoke_create_member(fam, row_obj, None)
                    shutil.copy2(std_path, validated_member_out)
                    placed_member_path = str(validated_member_out)
            else:
                placed_member_path = _invoke_create_member(fam, row_obj, None)

        placed_occ_name: str | None = None
        cow_meta: dict[str, Any] = {
            "target_path": None,
            "saved_to_disk": False,
            "sha256": None,
        }

        if target_asm_file is not None or target_asm_doc is not None:
            def _place_mutator(live_app: Any, doc: Any) -> dict[str, Any]:
                require_doc_type(doc, (int(DocumentTypeEnum.kAssemblyDocumentObject),), "assembly")
                mat = create_matrix_mm_deg(live_app.TransientGeometry, position_mm, None)
                occ = doc.ComponentDefinition.Occurrences.Add(placed_member_path, mat)
                doc.Update2(True)
                return {"placed_occurrence_name": str(occ.Name)}

            place_res, cow_meta = execute_cow_mutation(
                ctx,
                file_path=target_asm_file,
                doc_name=target_asm_doc,
                output_path=output_path,
                in_place=in_place,
                mutator=_place_mutator,
            )
            placed_occ_name = place_res["placed_occurrence_name"]

        return {
            "action": "place_member",
            "available": True,
            "reason": None,
            "installed_libraries": installed_libs,
            "categories": [],
            "families": [],
            "columns": [],
            "rows": [],
            "placed_member_path": placed_member_path,
            "placed_occurrence_name": placed_occ_name,
            "target_path": cow_meta["target_path"],
            "saved_to_disk": cow_meta["saved_to_disk"],
            "sha256": cow_meta["sha256"],
            "worker_status": ctx.worker_status_dict(),
        }

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported manage_content_center action '{action}'.",
    )


# ---------------------------------------------------------------------------
# Tool 35: manage_presentation
# ---------------------------------------------------------------------------


def _presentation_license_context(app: Any) -> Any:
    nvm = app.TransientObjects.CreateNameValueMap()
    nvm.Add("LicenseKey", _PRESENTATION_LICENSE_KEY)
    return nvm


def _get_presentation_publications(app: Any, doc: Any) -> Any:
    pubs_attr = getattr(doc, "Publications")
    if callable(pubs_attr):
        return pubs_attr(_presentation_license_context(app))
    return pubs_attr


def _get_active_publication(app: Any, doc: Any) -> Any | None:
    active_attr = getattr(doc, "ActivePublication", None)
    if active_attr is None:
        return None
    if callable(active_attr):
        with contextlib.suppress(Exception):
            return active_attr(_presentation_license_context(app))
        return None
    return active_attr


def _collect_pub_components(pub: Any) -> list[Any]:
    """Recursively collect all PublicationComponent objects under a Publication."""
    collected: list[Any] = []

    def _walk(comp: Any) -> None:
        collected.append(comp)
        with contextlib.suppress(Exception):
            for sub in iter_com_collection(comp.SubComponents):
                _walk(sub)

    for top in iter_com_collection(pub.PublicationComponents):
        _walk(top)
    return collected


def _inspect_presentation_doc(
    app: Any,
    doc: Any,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    pubs_out: list[dict[str, Any]] = []
    comp_names: list[str] = []
    tweaks_out: list[dict[str, Any]] = []

    pubs_coll = _get_presentation_publications(app, doc)
    for pub in iter_com_collection(pubs_coll):
        pub_comps = _collect_pub_components(pub)
        for c in pub_comps:
            cname = str(getattr(c, "Name", ""))
            if cname and cname not in comp_names:
                comp_names.append(cname)

        pub_disp = ""
        with contextlib.suppress(Exception):
            pub_disp = str(getattr(pub, "DisplayName", "") or "")
        pub_internal = ""
        with contextlib.suppress(Exception):
            pub_internal = str(getattr(pub, "InternalName", "") or "")

        storyboards = list(iter_com_collection(pub.Storyboards))
        tweak_count = 0
        for sb in storyboards:
            sb_id = int(getattr(sb, "Id", 0))
            for tw in iter_com_collection(sb.Tweaks):
                tweak_count += 1
                ttype_str = "unknown"
                dist_cm = 0.0
                rot_rad = 0.0
                disp_trails = True
                start_t = 0.0
                end_t = 0.0
                with contextlib.suppress(Exception):
                    tdef = tw.Definition
                    with contextlib.suppress(Exception):
                        ttype_val = int(getattr(tdef, "TweakType", 0))
                        ttype_str = {
                            int(TweakTypeEnum.kTranslationTweakType): "translation",
                            int(TweakTypeEnum.kRotationTweakType): "rotation",
                            int(TweakTypeEnum.kTransformTweakType): "transform",
                        }.get(ttype_val, str(ttype_val))
                    with contextlib.suppress(Exception):
                        dist_cm = float(getattr(tdef, "Distance", 0.0) or 0.0)
                    with contextlib.suppress(Exception):
                        rot_rad = float(getattr(tdef, "RotationAngle", 0.0) or 0.0)
                    with contextlib.suppress(Exception):
                        disp_trails = bool(getattr(tdef, "DisplayTrails", True))
                    with contextlib.suppress(Exception):
                        try:
                            res_t = tdef.GetTimeRange()
                            if isinstance(res_t, tuple) and len(res_t) == 2:
                                start_t, end_t = float(res_t[0]), float(res_t[1])
                        except Exception:
                            v_s = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
                            v_e = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
                            tdef.GetTimeRange(v_s, v_e)
                            start_t, end_t = float(v_s.value), float(v_e.value)
                tweaks_out.append(
                    {
                        "publication": pub_disp,
                        "storyboard_id": sb_id,
                        "tweak_type": ttype_str,
                        "distance_mm": round(dist_cm * 10.0, 6),
                        "rotation_deg": round(math.degrees(rot_rad), 6),
                        "display_trails": disp_trails,
                        "start_time_s": start_t,
                        "end_time_s": end_t,
                    }
                )

        pubs_out.append(
            {
                "display_name": pub_disp,
                "internal_name": pub_internal,
                "components_count": len(pub_comps),
                "storyboards_count": len(storyboards),
                "tweaks_count": tweak_count,
            }
        )

    return pubs_out, comp_names, tweaks_out


def _resolve_publication(app: Any, doc: Any, publication_name: str | None) -> Any:
    pubs = list(iter_com_collection(_get_presentation_publications(app, doc)))
    if not pubs:
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Presentation '{doc.DisplayName}' has no Publications.",
        )
    if publication_name:
        target = publication_name.strip().lower()
        for pub in pubs:
            if str(getattr(pub, "DisplayName", "")).lower() == target:
                return pub
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Publication '{publication_name}' not found.",
        )
    active = _get_active_publication(app, doc)
    if active is not None and int(getattr(active.PublicationComponents, "Count", 0)) > 0:
        return active
    for pub in pubs:
        if int(getattr(pub.PublicationComponents, "Count", 0)) > 0:
            return pub
    return active if active is not None else pubs[0]


def _resolve_storyboard(pub: Any, storyboard_id: int | None) -> Any:
    if storyboard_id is not None:
        with contextlib.suppress(Exception):
            sb = pub.Storyboards.ItemById(int(storyboard_id))
            if sb is not None:
                return sb
        sbs = list(iter_com_collection(pub.Storyboards))
        if 1 <= int(storyboard_id) <= len(sbs):
            return sbs[int(storyboard_id) - 1]
        raise InventorHandlerError(
            ErrorCode.NODE_NOT_FOUND,
            f"Storyboard {storyboard_id} not found in publication '{pub.DisplayName}'.",
        )
    active_sb = getattr(pub, "ActiveStoryboard", None)
    if active_sb is not None:
        return active_sb
    sbs = list(iter_com_collection(pub.Storyboards))
    if sbs:
        return sbs[0]
    return pub.Storyboards.Add()


def handle_manage_presentation(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.MANAGE_PRESENTATION``."""
    action = str(params["action"])
    assembly_file_path = params.get("assembly_file_path")
    publication_name = params.get("publication_name")
    storyboard_id = params.get("storyboard_id")
    component_names = params.get("component_names")
    translation_mm = params.get("translation_mm")
    rotation_axis = params.get("rotation_axis")
    rotation_deg = float(params.get("rotation_deg", 0.0))
    display_trails = bool(params.get("display_trails", True))
    start_time_s = float(params.get("start_time_s", 0.0))
    end_time_s = float(params.get("end_time_s", 2.0))
    template = params.get("template")
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action == "inspect":
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            require_doc_type(
                doc,
                (int(DocumentTypeEnum.kPresentationDocumentObject),),
                "presentation",
            )
            pubs_out, comp_names, tweaks_out = _inspect_presentation_doc(ctx.app, doc)
            return {
                "action": "inspect",
                "display_name": str(doc.DisplayName),
                "publications": pubs_out,
                "components": comp_names,
                "tweaks": tweaks_out,
                "target_path": str(getattr(doc, "FullFileName", "") or "") or None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    if action == "create":
        if not assembly_file_path or not str(assembly_file_path).strip():
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "assembly_file_path is required when action='create'.",
            )
        asm_path = validate_user_path(str(assembly_file_path), ctx)
        if not asm_path.is_file():
            raise InventorHandlerError(
                ErrorCode.MODEL_NOT_FOUND,
                f"Source assembly file does not exist: '{asm_path}'.",
                details={"assembly_file_path": str(asm_path)},
            )
        out_path: Path | None = (
            validate_user_path(str(output_path), ctx) if output_path is not None else None
        )

        app = ctx.ensure_app()
        template_used = _resolve_template_path(ctx, app, "presentation", template)

        with session_lock_if_attached(ctx):
            doc = app.Documents.Add(
                int(DocumentTypeEnum.kPresentationDocumentObject),
                template_used,
                False,
            )
            ctx.mark_worker_opened(doc)
            pub_label = (publication_name or "Publication1").strip()
            pubs = _get_presentation_publications(app, doc)
            pub = pubs.Add(pub_label)
            pub.PublicationComponents.Add(str(asm_path), False)
            if int(pub.Storyboards.Count) == 0:
                pub.Storyboards.Add()
            with contextlib.suppress(Exception):
                pub.Activate()
            with contextlib.suppress(Exception):
                doc.Update2(True)

            saved_to_disk = False
            sha256: str | None = None
            target_path: str | None = None
            if out_path is not None:
                from inventor_mcp.bridge.handlers import file_write_lock

                with file_write_lock(out_path, ctx):
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    doc.SaveAs(str(out_path), False)
                    ctx.mark_worker_opened(doc)
                    sha256 = compute_sha256(out_path)
                    saved_to_disk = True
                    target_path = str(out_path)

            pubs_out, comp_names, tweaks_out = _inspect_presentation_doc(app, doc)
            return {
                "action": "create",
                "display_name": str(doc.DisplayName),
                "publications": pubs_out,
                "components": comp_names,
                "tweaks": tweaks_out,
                "target_path": target_path,
                "saved_to_disk": saved_to_disk,
                "sha256": sha256,
                "worker_status": ctx.worker_status_dict(),
            }

    if action == "add_tweak":
        def _tweak_mutator(app: Any, doc: Any) -> dict[str, Any]:
            require_doc_type(
                doc,
                (int(DocumentTypeEnum.kPresentationDocumentObject),),
                "presentation",
            )
            pub = _resolve_publication(app, doc, publication_name)
            sb = _resolve_storyboard(pub, storyboard_id)
            all_comps = _collect_pub_components(pub)
            if not all_comps:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Publication '{pub.DisplayName}' has no components to tweak.",
                )

            comp_coll = app.TransientObjects.CreateObjectCollection()
            if component_names:
                for req_name in component_names:
                    target_low = req_name.strip().lower()
                    matched = next(
                        (
                            c
                            for c in all_comps
                            if str(getattr(c, "Name", "")).lower() == target_low
                        ),
                        None,
                    )
                    if matched is None:
                        avail = [str(getattr(c, "Name", "")) for c in all_comps]
                        raise InventorHandlerError(
                            ErrorCode.NODE_NOT_FOUND,
                            f"PublicationComponent '{req_name}' not found. Available: {avail}.",
                            details={"component_name": req_name, "available": avail},
                        )
                    comp_coll.Add(matched)
            else:
                # Default to leaf components (or top-level components if no subcomponents)
                leaf_comps = [c for c in all_comps if bool(getattr(c, "IsLeaf", False))]
                defaults = leaf_comps if leaf_comps else list(iter_com_collection(pub.PublicationComponents))
                for c in defaults:
                    comp_coll.Add(c)

            tg = app.TransientGeometry
            trans_vec = [float(x) for x in (translation_mm or [0.0, 0.0, 0.0])]
            dist_mm = math.sqrt(sum(v * v for v in trans_vec))
            has_trans = dist_mm > 1e-12
            has_rot = abs(rotation_deg) > 1e-12
            if not has_trans and not has_rot:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    "add_tweak requires a non-zero translation_mm or non-zero rotation_deg.",
                )

            tweaks_coll = sb.Tweaks
            if has_trans and not has_rot:
                tweak_type = int(TweakTypeEnum.kTranslationTweakType)
                dir_vec = tg.CreateUnitVector(
                    trans_vec[0] / dist_mm,
                    trans_vec[1] / dist_mm,
                    trans_vec[2] / dist_mm,
                )
                dist_cm = dist_mm * 0.1
                rot_rad = 0.0
                transform = None
            elif has_rot and not has_trans:
                tweak_type = int(TweakTypeEnum.kRotationTweakType)
                ax = [float(x) for x in (rotation_axis or [0.0, 0.0, 1.0])]
                ax_norm = math.sqrt(sum(v * v for v in ax))
                if ax_norm <= 1e-12:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "rotation_axis must be a non-zero vector.",
                    )
                dir_vec = tg.CreateUnitVector(ax[0] / ax_norm, ax[1] / ax_norm, ax[2] / ax_norm)
                dist_cm = 0.0
                rot_rad = math.radians(rotation_deg)
                transform = None
            else:
                tweak_type = int(TweakTypeEnum.kTransformTweakType)
                dir_vec = tg.CreateUnitVector(0.0, 0.0, 1.0)
                dist_cm = 0.0
                rot_rad = 0.0
                ax = [float(x) for x in (rotation_axis or [0.0, 0.0, 1.0])]
                ax_norm = math.sqrt(sum(v * v for v in ax))
                if ax_norm <= 1e-12:
                    raise InventorHandlerError(
                        ErrorCode.INVALID_PARAMETER,
                        "rotation_axis must be a non-zero vector.",
                    )
                axis_vec = tg.CreateVector(ax[0] / ax_norm, ax[1] / ax_norm, ax[2] / ax_norm)
                origin_pt = tg.CreatePoint(0.0, 0.0, 0.0)
                transform = tg.CreateMatrix()
                transform.SetToRotation(math.radians(rotation_deg), axis_vec, origin_pt)
                transform.SetTranslation(
                    tg.CreateVector(
                        trans_vec[0] * 0.1,
                        trans_vec[1] * 0.1,
                        trans_vec[2] * 0.1,
                    ),
                    False,
                )

            tweak_def = tweaks_coll.CreateTweakDefinition(
                tweak_type,
                comp_coll,
                dir_vec,
                dist_cm,
                rot_rad,
                transform,
                display_trails,
                start_time_s,
                end_time_s,
            )
            tweaks_coll.Add(tweak_def)
            with contextlib.suppress(Exception):
                doc.Update2(True)

            pubs_out, comp_names, tweaks_out = _inspect_presentation_doc(app, doc)
            return {
                "publications": pubs_out,
                "components": comp_names,
                "tweaks": tweaks_out,
            }

        res, cow_meta = execute_cow_mutation(
            ctx,
            file_path=file_path,
            doc_name=doc_name,
            output_path=output_path,
            in_place=in_place,
            mutator=_tweak_mutator,
        )
        return {
            "action": "add_tweak",
            "display_name": cow_meta["display_name"],
            "publications": res["publications"],
            "components": res["components"],
            "tweaks": res["tweaks"],
            "target_path": cow_meta["target_path"],
            "saved_to_disk": cow_meta["saved_to_disk"],
            "sha256": cow_meta["sha256"],
            "worker_status": ctx.worker_status_dict(),
        }

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported manage_presentation action '{action}'.",
    )


# ---------------------------------------------------------------------------
# Tool 36: com_probe
# ---------------------------------------------------------------------------

_TYPEKIND_NAMES: dict[int, str] = {
    0: "enum",
    1: "record",
    2: "module",
    3: "interface",
    4: "dispatch",
    5: "coclass",
    6: "alias",
    7: "union",
}


def _load_inventor_typelib(ctx: WorkerContext) -> Any:
    candidates = [
        ctx.settings.bin_dir / "RxInventor.tlb",
        DEFAULT_INVENTOR_BIN_DIR / "RxInventor.tlb",
    ]
    for path in candidates:
        if path.is_file():
            return pythoncom.LoadTypeLib(str(path))
    raise InventorHandlerError(
        ErrorCode.MODEL_NOT_FOUND,
        f"RxInventor.tlb was not found at {candidates[0]}.",
        details={"searched_paths": [str(p) for p in candidates]},
    )


def _describe_typeinfo(ti: Any, name: str, doc_string: str) -> dict[str, Any]:
    attr = ti.GetTypeAttr()
    props_map: dict[str, dict[str, Any]] = {}
    methods: list[dict[str, Any]] = []
    enum_values: list[dict[str, Any]] = []

    for f_idx in range(attr.cFuncs):
        fd = ti.GetFuncDesc(f_idx)
        names = ti.GetNames(fd.memid)
        if not names:
            continue
        member_name = str(names[0])
        param_names = [str(p) for p in names[1:]]
        if fd.invkind in (2, 4, 8):  # PROPERTYGET / PROPERTYPUT / PROPERTYPUTREF
            entry = props_map.setdefault(
                member_name,
                {"name": member_name, "readable": False, "writable": False},
            )
            if fd.invkind == 2:
                entry["readable"] = True
            if fd.invkind in (4, 8):
                entry["writable"] = True
        elif fd.invkind == 1:  # FUNC
            methods.append({"name": member_name, "params": param_names})

    for v_idx in range(attr.cVars):
        vd = ti.GetVarDesc(v_idx)
        names = ti.GetNames(vd.memid)
        if names:
            enum_values.append(
                {
                    "name": str(names[0]),
                    "value": getattr(vd, "value", None),
                }
            )

    return {
        "name": name,
        "guid": str(attr.iid),
        "type_kind": _TYPEKIND_NAMES.get(int(attr.typekind), str(attr.typekind)),
        "doc_string": doc_string,
        "properties": sorted(props_map.values(), key=lambda x: x["name"]),
        "methods": sorted(methods, key=lambda x: x["name"]),
        "enum_values": enum_values,
    }


def _normalize_com_value(val: Any, depth: int = 0) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    if depth >= 3:
        return repr(val)
    if isinstance(val, (list, tuple)):
        return [_normalize_com_value(item, depth + 1) for item in val[:50]]
    if isinstance(val, dict):
        return {str(k): _normalize_com_value(v, depth + 1) for k, v in list(val.items())[:50]}

    # COM object summary
    obj_type = type(val).__name__
    summary: dict[str, Any] = {"_com_object": obj_type}
    for attr_name in ("Name", "DisplayName", "Count", "Value", "Expression", "X", "Y", "Z"):
        with contextlib.suppress(Exception):
            v = getattr(val, attr_name, None)
            if v is not None and isinstance(v, (bool, int, float, str)):
                summary[attr_name] = _normalize_com_value(v, depth + 1)
    with contextlib.suppress(Exception):
        ti = val._oleobj_.GetTypeInfo()
        summary["_com_type"] = str(ti.GetDocumentation(-1)[0])
    return summary


def _traverse_com_path(root_obj: Any, segments: Sequence[ComPathSegment]) -> Any:
    cur = root_obj
    for seg in segments:
        try:
            member = getattr(cur, seg.name)
        except Exception as exc:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Failed to access COM member '{seg.name}': {exc}",
                details={"segment": seg.name},
            ) from exc

        if seg.is_call:
            try:
                cur = member(seg.arg)
            except Exception as exc:
                raise InventorHandlerError(
                    ErrorCode.NODE_NOT_FOUND,
                    f"Failed to call '{seg.name}({seg.arg!r})': {exc}",
                    details={"segment": seg.name, "arg": seg.arg},
                ) from exc
        else:
            cur = member

        if cur is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"COM member '{seg.name}' returned None.",
                details={"segment": seg.name},
            )
    return cur


def _inspect_live_com_object(obj: Any) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    obj_type = type(obj).__name__
    props: list[dict[str, Any]] = []
    methods: list[dict[str, Any]] = []

    with contextlib.suppress(Exception):
        ti = obj._oleobj_.GetTypeInfo()
        info = _describe_typeinfo(ti, str(ti.GetDocumentation(-1)[0]), "")
        obj_type = info["name"]
        for p in info["properties"][:80]:
            p_entry = dict(p)
            if p_entry.get("readable"):
                with contextlib.suppress(Exception):
                    raw = getattr(obj, p_entry["name"])
                    if raw is None or isinstance(raw, (bool, int, float, str)):
                        p_entry["value"] = _normalize_com_value(raw)
            props.append(p_entry)
        methods = info["methods"][:80]
        return obj_type, props, methods

    # Fallback inspection via win32com dynamic/makepy attributes
    seen: set[str] = set()
    for map_attr, readable, writable in (
        ("_prop_map_get_", True, False),
        ("_prop_map_put_", False, True),
    ):
        mapping = getattr(obj, map_attr, None)
        if isinstance(mapping, dict):
            for k in sorted(mapping.keys()):
                if k.startswith("_") or k in seen:
                    continue
                seen.add(k)
                entry: dict[str, Any] = {
                    "name": k,
                    "readable": readable,
                    "writable": writable,
                }
                if readable:
                    with contextlib.suppress(Exception):
                        raw = getattr(obj, k)
                        if raw is None or isinstance(raw, (bool, int, float, str)):
                            entry["value"] = _normalize_com_value(raw)
                props.append(entry)

    return obj_type, props[:80], methods[:80]


def _resolve_single_arg(ctx: WorkerContext, app: Any, active_doc: Any | None, arg: Any) -> Any:
    if isinstance(arg, dict):
        if "__com_ref__" in arg:
            ref = arg["__com_ref__"]
            ref_root_kind = str(ref.get("root", "active_doc"))
            ref_path = str(ref.get("path", "") or "")
            ref_segs = parse_com_path(ref_path)
            if ref_root_kind == "app":
                ref_root = app
            elif ref_root_kind in ("active_doc", "doc"):
                if ref.get("file_path"):
                    ref_fp = validate_user_path(str(ref["file_path"]), ctx)
                    ref_root = find_open_document(app, file_path=ref_fp)
                elif ref.get("doc_name"):
                    ref_root = find_open_document(app, doc_name=str(ref["doc_name"]))
                else:
                    ref_root = active_doc or app.ActiveDocument
                if ref_root is None:
                    raise InventorHandlerError(
                        ErrorCode.DOCUMENT_NOT_OPEN,
                        "__com_ref__ target document is not open.",
                    )
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported __com_ref__ root '{ref_root_kind}'.",
                )
            return _traverse_com_path(ref_root, ref_segs)
        return {k: _resolve_single_arg(ctx, app, active_doc, v) for k, v in arg.items()}
    if isinstance(arg, list):
        return [_resolve_single_arg(ctx, app, active_doc, item) for item in arg]
    if isinstance(arg, tuple):
        return tuple(_resolve_single_arg(ctx, app, active_doc, item) for item in arg)
    return arg


def _resolve_probe_args(ctx: WorkerContext, app: Any, active_doc: Any | None, args: Sequence[Any]) -> list[Any]:
    return [_resolve_single_arg(ctx, app, active_doc, arg) for arg in args]


def handle_com_probe(ctx: WorkerContext, params: dict[str, Any]) -> dict[str, Any]:
    """Handle ``BridgeAction.COM_PROBE``."""
    action = str(params["action"])
    query = params.get("query")
    root_kind = str(params.get("root", "active_doc"))
    file_path = params.get("file_path")
    doc_name = params.get("doc_name")
    path = str(params.get("path", "") or "")
    operation = str(params.get("operation", "get_property"))
    member_name = params.get("member_name")
    args = list(params.get("args") or [])
    allow_write = bool(params.get("allow_write", False))
    output_path = params.get("output_path")
    in_place = bool(params.get("in_place", False))

    if action == "search_typelib":
        tlb = _load_inventor_typelib(ctx)
        q = str(query or "").strip().lower()
        matches: list[dict[str, Any]] = []
        count = tlb.GetTypeInfoCount()
        for i in range(count):
            doc_tuple = tlb.GetDocumentation(i)
            tname = str(doc_tuple[0] or "")
            if q and q not in tname.lower():
                continue
            tkind = _TYPEKIND_NAMES.get(int(tlb.GetTypeInfoType(i)), "unknown")
            matches.append(
                {
                    "index": i,
                    "name": tname,
                    "doc_string": str(doc_tuple[1] or ""),
                    "type_kind": tkind,
                }
            )
            if len(matches) >= 50:
                break
        return {
            "action": "search_typelib",
            "typelib_matches": matches,
            "type_info": None,
            "object_type": None,
            "properties": [],
            "methods": [],
            "value": None,
            "target_path": None,
            "saved_to_disk": False,
            "sha256": None,
            "worker_status": ctx.worker_status_dict(),
        }

    if action == "inspect_type":
        if not query or not str(query).strip():
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                "query is required when action='inspect_type'.",
            )
        tlb = _load_inventor_typelib(ctx)
        q = str(query).strip()
        q_low = q.lower()
        count = tlb.GetTypeInfoCount()
        exact_idx: int | None = None
        ci_idx: int | None = None
        for i in range(count):
            tname = str(tlb.GetDocumentation(i)[0] or "")
            if tname == q:
                exact_idx = i
                break
            if ci_idx is None and tname.lower() == q_low:
                ci_idx = i
        chosen = exact_idx if exact_idx is not None else ci_idx
        if chosen is None:
            raise InventorHandlerError(
                ErrorCode.NODE_NOT_FOUND,
                f"Type '{q}' was not found in RxInventor.tlb.",
                details={"query": q},
            )
        doc_tuple = tlb.GetDocumentation(chosen)
        tinfo = _describe_typeinfo(
            tlb.GetTypeInfo(chosen),
            str(doc_tuple[0] or q),
            str(doc_tuple[1] or ""),
        )
        return {
            "action": "inspect_type",
            "typelib_matches": [],
            "type_info": tinfo,
            "object_type": None,
            "properties": tinfo["properties"],
            "methods": tinfo["methods"],
            "value": None,
            "target_path": None,
            "saved_to_disk": False,
            "sha256": None,
            "worker_status": ctx.worker_status_dict(),
        }

    exempt_roots = None if allow_write else get_templates_exempt_roots(ctx)
    segments = validate_com_probe_policy(
        action=action,
        path=path,
        operation=operation,
        member_name=member_name,
        args=args,
        allow_write=allow_write,
        root=root_kind,
        allowed_roots=ctx.settings.allowed_roots or None,
        exempt_roots=exempt_roots,
    )

    if action == "inspect_object":
        if root_kind == "app":
            app = ctx.ensure_app()
            target_obj = _traverse_com_path(app, segments)
            obj_type, props, methods = _inspect_live_com_object(target_obj)
            return {
                "action": "inspect_object",
                "typelib_matches": [],
                "type_info": None,
                "object_type": obj_type,
                "properties": props,
                "methods": methods,
                "value": _normalize_com_value(target_obj),
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            target_obj = _traverse_com_path(doc, segments)
            obj_type, props, methods = _inspect_live_com_object(target_obj)
            return {
                "action": "inspect_object",
                "typelib_matches": [],
                "type_info": None,
                "object_type": obj_type,
                "properties": props,
                "methods": methods,
                "value": _normalize_com_value(target_obj),
                "target_path": str(getattr(doc, "FullFileName", "") or "") or None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    if action == "invoke_com":
        assert member_name is not None
        clean_member = member_name.strip()

        def _exec_on_target(
            app: Any,
            doc_obj: Any | None,
            root_obj: Any,
            target_segments: Sequence[ComPathSegment] | None = None,
        ) -> dict[str, Any]:
            segs = segments if target_segments is None else target_segments
            target_obj = _traverse_com_path(root_obj, segs)
            resolved_args = _resolve_probe_args(ctx, app, doc_obj, args)
            if operation == "get_property":
                raw_val = getattr(target_obj, clean_member)
            elif operation == "set_property":
                setattr(target_obj, clean_member, resolved_args[0])
                raw_val = getattr(target_obj, clean_member)
            elif operation == "call_method":
                fn = getattr(target_obj, clean_member)
                raw_val = fn(*resolved_args)
            else:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Unsupported operation '{operation}'.",
                )

            if allow_write and doc_obj is not None:
                with contextlib.suppress(Exception):
                    doc_obj.Update2(True)

            obj_type, _, _ = _inspect_live_com_object(target_obj)
            return {
                "object_type": obj_type,
                "value": _normalize_com_value(raw_val),
            }

        needs_doc_cow = allow_write and (
            root_kind in ("doc", "active_doc")
            or (
                root_kind == "app"
                and (
                    file_path is not None
                    or doc_name is not None
                    or output_path is not None
                    or in_place
                    or "activedocument" in path.lower()
                    or "documents" in path.lower()
                )
            )
        )

        if needs_doc_cow:
            def _cow_mutator(live_app: Any, doc: Any) -> dict[str, Any]:
                if (
                    root_kind == "app"
                    and segments
                    and segments[0].name.lower() == "activedocument"
                    and not segments[0].is_call
                ):
                    return _exec_on_target(live_app, doc, doc, target_segments=segments[1:])
                root_obj = doc if root_kind in ("doc", "active_doc") else live_app
                return _exec_on_target(live_app, doc, root_obj)

            res, cow_meta = execute_cow_mutation(
                ctx,
                file_path=file_path,
                doc_name=doc_name,
                output_path=output_path,
                in_place=in_place,
                mutator=_cow_mutator,
            )
            return {
                "action": "invoke_com",
                "typelib_matches": [],
                "type_info": None,
                "object_type": res["object_type"],
                "properties": [],
                "methods": [],
                "value": res["value"],
                "target_path": cow_meta["target_path"],
                "saved_to_disk": cow_meta["saved_to_disk"],
                "sha256": cow_meta["sha256"],
                "worker_status": ctx.worker_status_dict(),
            }

        if root_kind == "app":
            app = ctx.ensure_app()
            if allow_write:
                with session_lock_if_attached(ctx):
                    res = _exec_on_target(app, None, app)
            else:
                res = _exec_on_target(app, None, app)
            return {
                "action": "invoke_com",
                "typelib_matches": [],
                "type_info": None,
                "object_type": res["object_type"],
                "properties": [],
                "methods": [],
                "value": res["value"],
                "target_path": None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

        # Read-only doc/active_doc invocation
        with open_target_document(
            ctx,
            file_path,
            doc_name,
            read_only_open=True,
            verify_sha256_unchanged=True,
        ) as (doc, _opened_temp):
            res = _exec_on_target(ctx.app, doc, doc)
            return {
                "action": "invoke_com",
                "typelib_matches": [],
                "type_info": None,
                "object_type": res["object_type"],
                "properties": [],
                "methods": [],
                "value": res["value"],
                "target_path": str(getattr(doc, "FullFileName", "") or "") or None,
                "saved_to_disk": False,
                "sha256": None,
                "worker_status": ctx.worker_status_dict(),
            }

    raise InventorHandlerError(
        ErrorCode.INVALID_PARAMETER,
        f"Unsupported com_probe action '{action}'.",
    )


HANDLERS: dict[BridgeAction, HandlerFn] = {
    BridgeAction.MANAGE_ILOGIC: handle_manage_ilogic,
    BridgeAction.MANAGE_TRANSACTIONS: handle_manage_transactions,
    BridgeAction.MANAGE_CONTENT_CENTER: handle_manage_content_center,
    BridgeAction.MANAGE_PRESENTATION: handle_manage_presentation,
    BridgeAction.COM_PROBE: handle_com_probe,
}
