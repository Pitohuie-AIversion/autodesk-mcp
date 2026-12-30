"""Shared COM worker context, document resolution, units, health, and CoW helpers."""

from __future__ import annotations

import contextlib
import fnmatch
import math
import os
import shutil
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pythoncom
import pywintypes
import win32com.client

from inventor_mcp.bridge.protocol import BridgeErrorInfo
from inventor_mcp.config import (
    DEFAULT_CATALOG_ROOT,
    DEFAULT_TEMPLATES_ROOT,
    DOCUMENT_TYPE_NAMES,
    HEALTH_STATUS_NAMES,
    DocumentTypeEnum,
    HealthStatusEnum,
    Settings,
    UnitsTypeEnum,
    probe_local_installation,
)
from inventor_mcp.safety import (
    CowPlan,
    CowStrategy,
    SafetyError,
    attach_session_lock,
    compute_sha256,
    normalize_and_validate_path,
    resolve_cow_plan,
    target_file_lock,
)
from inventor_mcp.schemas import ErrorCode

# Health statuses considered sick / in-error
SICK_HEALTH_STATUSES: frozenset[int] = frozenset(
    {
        int(HealthStatusEnum.kInErrorHealth),
        int(HealthStatusEnum.kDriverLostHealth),
        int(HealthStatusEnum.kCannotComputeHealth),
        int(HealthStatusEnum.kInconsistentHealth),
    }
)


class InventorHandlerError(Exception):
    """Structured domain or COM error mapped cleanly to ``BridgeErrorInfo``."""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str,
        details: dict[str, Any] | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code if isinstance(code, ErrorCode) else ErrorCode(str(code))
        self.message = message
        self.details = details or {}
        self.recovery_hint = recovery_hint

    def to_bridge_error(self) -> BridgeErrorInfo:
        return BridgeErrorInfo(
            code=self.code.value,
            message=self.message,
            details=self.details,
            recovery_hint=self.recovery_hint,
        )


def format_com_error(exc: Exception) -> tuple[int | None, str]:
    """Extract HRESULT and human-readable message from ``pywintypes.com_error``."""
    if isinstance(exc, pywintypes.com_error):
        hresult = exc.hresult if hasattr(exc, "hresult") else (exc.args[0] if exc.args else None)
        msg_parts: list[str] = []
        if len(exc.args) >= 2 and exc.args[1]:
            msg_parts.append(str(exc.args[1]))
        if len(exc.args) >= 3 and isinstance(exc.args[2], tuple) and len(exc.args[2]) >= 3:
            ex_desc = exc.args[2][2]
            if ex_desc:
                msg_parts.append(str(ex_desc))
        return hresult, " | ".join(msg_parts) if msg_parts else str(exc)
    return None, str(exc)


def normalize_path_key(path: str | Path) -> str:
    """Return canonical Windows case-normalized resolved path key."""
    return os.path.normcase(str(Path(path).expanduser().resolve(strict=False)))


@dataclass
class WorkerContext:
    """Stateful COM STA worker context shared across handler modules."""

    settings: Settings
    app: Any | None = None
    mode: Literal["attach_or_launch", "isolated"] = "attach_or_launch"
    owned_process: bool = False
    inventor_pid: int | None = None
    worker_opened_internal_names: set[str] = field(default_factory=set)
    worker_opened_paths: set[str] = field(default_factory=set)
    read_only_keys: set[str] = field(default_factory=set)
    tracked_transactions: list[dict[str, Any]] = field(default_factory=list)
    tracked_checkpoints: dict[int, dict[str, Any]] = field(default_factory=dict)
    next_checkpoint_id: int = 1
    ensure_app_fn: Callable[..., Any] | None = None
    close_worker_fn: Callable[[], dict[str, Any]] | None = None

    def __post_init__(self) -> None:
        self.mode = self.settings.mode

    def clear_tracked_transactions(self) -> None:
        """Clear worker-tracked TransactionManager transaction and checkpoint records."""
        self.tracked_transactions.clear()
        self.tracked_checkpoints.clear()
        self.next_checkpoint_id = 1

    def is_app_alive(self) -> bool:
        """Check whether the cached ``Inventor.Application`` COM proxy is still responsive."""
        if self.app is None:
            return False
        try:
            _ = self.app.Ready
            return True
        except Exception:
            self.app = None
            self.owned_process = False
            self.inventor_pid = None
            self.worker_opened_internal_names.clear()
            self.worker_opened_paths.clear()
            self.read_only_keys.clear()
            self.clear_tracked_transactions()
            return False

    def ensure_app(
        self,
        *,
        mode: Literal["attach_or_launch", "isolated"] | None = None,
        visible: bool | None = None,
        silent: bool = True,
    ) -> Any:
        if self.ensure_app_fn is None:
            raise InventorHandlerError(
                ErrorCode.INVENTOR_UNAVAILABLE,
                "Worker lifecycle hook ensure_app_fn is not initialized.",
            )
        return self.ensure_app_fn(mode=mode, visible=visible, silent=silent)

    def close_worker(self) -> dict[str, Any]:
        if self.close_worker_fn is None:
            return self.worker_status_dict()
        return self.close_worker_fn()

    def worker_status_dict(self) -> dict[str, Any]:
        alive = self.is_app_alive()
        return {
            "status": "ready" if alive else "not_started",
            "mode": self.mode,
            "owned_process": bool(self.owned_process and alive),
            "pid": self.inventor_pid if alive else None,
        }

    def mark_worker_opened(self, doc: Any) -> None:
        try:
            internal = str(getattr(doc, "InternalName", "") or "")
            if internal:
                self.worker_opened_internal_names.add(internal)
        except Exception:
            pass
        try:
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name:
                self.worker_opened_paths.add(normalize_path_key(full_name))
        except Exception:
            pass

    def unmark_worker_opened(self, doc: Any) -> None:
        try:
            internal = str(getattr(doc, "InternalName", "") or "")
            self.worker_opened_internal_names.discard(internal)
        except Exception:
            pass
        try:
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name:
                self.worker_opened_paths.discard(normalize_path_key(full_name))
        except Exception:
            pass

    def is_worker_opened(self, doc: Any) -> bool:
        try:
            internal = str(getattr(doc, "InternalName", "") or "")
            if internal and internal in self.worker_opened_internal_names:
                return True
        except Exception:
            pass
        try:
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name and normalize_path_key(full_name) in self.worker_opened_paths:
                return True
        except Exception:
            pass
        return False

    def mark_read_only(self, doc: Any) -> None:
        try:
            internal = str(getattr(doc, "InternalName", "") or "")
            if internal:
                self.read_only_keys.add(f"id:{internal}")
        except Exception:
            pass
        try:
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name:
                self.read_only_keys.add(f"path:{normalize_path_key(full_name)}")
        except Exception:
            pass

    def clear_read_only(self, doc: Any) -> None:
        try:
            internal = str(getattr(doc, "InternalName", "") or "")
            if internal:
                self.read_only_keys.discard(f"id:{internal}")
        except Exception:
            pass
        try:
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name:
                self.read_only_keys.discard(f"path:{normalize_path_key(full_name)}")
        except Exception:
            pass

    def is_read_only_doc(self, doc: Any) -> bool:
        try:
            internal = str(getattr(doc, "InternalName", "") or "")
            if internal and f"id:{internal}" in self.read_only_keys:
                return True
        except Exception:
            pass
        try:
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name and f"path:{normalize_path_key(full_name)}" in self.read_only_keys:
                return True
        except Exception:
            pass
        return False


def get_templates_exempt_roots(ctx: WorkerContext) -> list[Path]:
    """Return Inventor Templates and Catalog roots exempted from ``INVENTOR_MCP_ALLOWED_ROOTS``."""
    roots: list[Path] = [DEFAULT_TEMPLATES_ROOT]
    if DEFAULT_CATALOG_ROOT.is_dir():
        roots.append(DEFAULT_CATALOG_ROOT)
    try:
        probe = probe_local_installation(
            bin_dir=ctx.settings.bin_dir,
            include_templates=False,
            include_translators=False,
        )
        tpath = probe.get("templates_path")
        if tpath:
            roots.append(Path(str(tpath)))
    except Exception:
        pass
    if ctx.app is not None:
        try:
            live_tpath = ctx.app.DesignProjectManager.ActiveDesignProject.TemplatesPath
            if live_tpath:
                roots.append(Path(str(live_tpath)))
        except Exception:
            pass
    return roots


def validate_user_path(
    path_str: str,
    ctx: WorkerContext,
    *,
    allow_templates: bool = False,
) -> Path:
    """Validate and resolve a user-supplied path against ``INVENTOR_MCP_ALLOWED_ROOTS``."""
    exempt = get_templates_exempt_roots(ctx) if allow_templates else None
    try:
        return normalize_and_validate_path(
            path_str,
            allowed_roots=ctx.settings.allowed_roots,
            exempt_roots=exempt,
        )
    except SafetyError as exc:
        raise InventorHandlerError(
            code=exc.code,
            message=exc.message,
            details=exc.details,
            recovery_hint=exc.recovery_hint,
        ) from exc


@contextmanager
def session_lock_if_attached(ctx: WorkerContext) -> Iterator[None]:
    """Acquire shared ``attach_session.lock`` when operating in ``attach_or_launch`` mode."""
    if ctx.mode == "attach_or_launch":
        try:
            with attach_session_lock(lock_dir=ctx.settings.lock_dir):
                yield
        except SafetyError as exc:
            raise InventorHandlerError(
                code=exc.code,
                message=exc.message,
                details=exc.details,
                recovery_hint=exc.recovery_hint,
            ) from exc
    else:
        yield


@contextmanager
def file_write_lock(path: Path, ctx: WorkerContext) -> Iterator[Path]:
    """Acquire per-target-file write lock."""
    try:
        with target_file_lock(path, lock_dir=ctx.settings.lock_dir) as lock_path:
            yield lock_path
    except SafetyError as exc:
        raise InventorHandlerError(
            code=exc.code,
            message=exc.message,
            details=exc.details,
            recovery_hint=exc.recovery_hint,
        ) from exc


def get_doc_type_name(doc: Any) -> str:
    try:
        doc_type = int(doc.DocumentType)
    except Exception:
        return "unknown"
    return DOCUMENT_TYPE_NAMES.get(doc_type, "unknown")


def require_doc_type(doc: Any, allowed_types: tuple[int, ...], expected_desc: str) -> None:
    doc_type = int(doc.DocumentType)
    if doc_type not in allowed_types:
        actual = DOCUMENT_TYPE_NAMES.get(doc_type, str(doc_type))
        raise InventorHandlerError(
            ErrorCode.UNSUPPORTED_DOCUMENT_TYPE,
            f"Operation requires {expected_desc} document, got '{actual}' ({getattr(doc, 'DisplayName', '')}).",
            details={"actual_document_type": actual, "expected": expected_desc},
        )


def get_doc_units_str(doc: Any) -> str:
    """Return document display length unit string (e.g. 'mm', 'in')."""
    try:
        uom = doc.UnitsOfMeasure
        return str(uom.GetStringFromType(int(uom.LengthUnits)))
    except Exception:
        return "mm"


def iter_com_collection(coll: Any) -> Iterator[Any]:
    """Safely iterate 1-based Inventor COM collections."""
    if coll is None:
        return
    try:
        count = int(coll.Count)
    except Exception:
        for item in coll:
            yield item
        return
    for idx in range(1, count + 1):
        yield coll.Item(idx)


def find_open_document(
    app: Any,
    *,
    file_path: Path | None = None,
    doc_name: str | None = None,
) -> Any | None:
    """Locate an already-open document by resolved ``file_path`` or ``doc_name``."""
    docs = app.Documents
    if file_path is not None:
        target_key = normalize_path_key(file_path)
        for doc in iter_com_collection(docs):
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name and normalize_path_key(full_name) == target_key:
                return doc
        return None

    if doc_name is not None:
        # 1. Exact path match if doc_name looks like a path
        candidate_key = normalize_path_key(doc_name)
        for doc in iter_com_collection(docs):
            full_name = str(getattr(doc, "FullFileName", "") or "")
            if full_name and normalize_path_key(full_name) == candidate_key:
                return doc

        # 2. Exact DisplayName match
        for doc in iter_com_collection(docs):
            if str(getattr(doc, "DisplayName", "")) == doc_name:
                return doc

        # 3. Case-insensitive DisplayName or filename match
        lowered = doc_name.strip().lower()
        for doc in iter_com_collection(docs):
            disp = str(getattr(doc, "DisplayName", "")).lower()
            full_name = str(getattr(doc, "FullFileName", "") or "")
            fname = Path(full_name).name.lower() if full_name else ""
            if disp == lowered or (fname and fname == lowered):
                return doc

    return None


def open_document_with_options(
    app: Any,
    file_path: Path,
    *,
    visible: bool = False,
    skip_unresolved: bool = True,
) -> Any:
    """Open an Inventor document using ``OpenWithOptions`` with fallback to ``Open``."""
    try:
        opts = app.TransientObjects.CreateNameValueMap()
        if skip_unresolved:
            opts.Add("SkipAllUnresolvedFiles", True)
        return app.Documents.OpenWithOptions(str(file_path), opts, bool(visible))
    except Exception:
        return app.Documents.Open(str(file_path), bool(visible))


@contextmanager
def open_target_document(
    ctx: WorkerContext,
    file_path: str | None,
    doc_name: str | None,
    *,
    read_only_open: bool = True,
    verify_sha256_unchanged: bool = False,
) -> Iterator[tuple[Any, bool]]:
    """Resolve or temporarily open a target document, guaranteeing clean close on exit."""
    app = ctx.ensure_app()

    if file_path is not None:
        resolved = validate_user_path(file_path, ctx)
        if not resolved.is_file():
            raise InventorHandlerError(
                ErrorCode.MODEL_NOT_FOUND,
                f"Document file does not exist on disk: '{resolved}'.",
                details={"file_path": str(resolved)},
            )

        baseline_sha = compute_sha256(resolved) if verify_sha256_unchanged else None
        existing = find_open_document(app, file_path=resolved)
        if existing is not None:
            yield existing, False
            if verify_sha256_unchanged and baseline_sha is not None:
                after_sha = compute_sha256(resolved)
                if after_sha != baseline_sha:
                    raise InventorHandlerError(
                        ErrorCode.COW_VIOLATION,
                        f"Read-only operation modified source file SHA-256: '{resolved}'.",
                    )
            return

        doc = open_document_with_options(
            app,
            resolved,
            visible=False,
            skip_unresolved=read_only_open,
        )
        try:
            yield doc, True
        finally:
            try:
                doc.Close(True)
            except Exception:
                pass
            if verify_sha256_unchanged and baseline_sha is not None and resolved.is_file():
                after_sha = compute_sha256(resolved)
                if after_sha != baseline_sha:
                    raise InventorHandlerError(
                        ErrorCode.COW_VIOLATION,
                        f"Read-only operation modified source file SHA-256: '{resolved}'.",
                    )
        return

    if doc_name is not None:
        doc = find_open_document(app, doc_name=doc_name)
        if doc is None:
            raise InventorHandlerError(
                ErrorCode.DOCUMENT_NOT_OPEN,
                f"Open document '{doc_name}' was not found.",
                details={"doc_name": doc_name},
            )
        yield doc, False
        return

    active = app.ActiveDocument
    if active is None:
        raise InventorHandlerError(
            ErrorCode.DOCUMENT_NOT_OPEN,
            "No active document is currently open in Inventor.",
        )
    yield active, False


def get_unhealthy_features(doc: Any) -> list[str]:
    """Return names of sick/in-error features in a Part or Assembly document."""
    doc_type = int(doc.DocumentType)
    if doc_type not in (
        int(DocumentTypeEnum.kPartDocumentObject),
        int(DocumentTypeEnum.kAssemblyDocumentObject),
    ):
        return []

    unhealthy: list[str] = []
    try:
        features = doc.ComponentDefinition.Features
        for feat in iter_com_collection(features):
            try:
                status = int(feat.HealthStatus)
                if status in SICK_HEALTH_STATUSES:
                    unhealthy.append(str(feat.Name))
            except Exception:
                continue
    except Exception:
        pass
    return unhealthy


def feature_health_name(feat: Any) -> str:
    try:
        return HEALTH_STATUS_NAMES.get(int(feat.HealthStatus), "unknown")
    except Exception:
        return "unknown"


def compute_bounding_box_mm(comp_def: Any, uom: Any) -> dict[str, Any] | None:
    """Compute axis-aligned bounding box in millimeters from ``RangeBox``."""
    box = None
    for attr in ("PreciseRangeBox", "RangeBox"):
        try:
            candidate = getattr(comp_def, attr, None)
            if candidate is not None:
                min_pt = candidate.MinPoint
                max_pt = candidate.MaxPoint
                if float(min_pt.X) <= float(max_pt.X):
                    box = candidate
                    break
        except Exception:
            continue

    if box is None:
        return None

    min_pt = box.MinPoint
    max_pt = box.MaxPoint
    min_xyz = [round(float(min_pt.X) * 10.0, 6), round(float(min_pt.Y) * 10.0, 6), round(float(min_pt.Z) * 10.0, 6)]
    max_xyz = [round(float(max_pt.X) * 10.0, 6), round(float(max_pt.Y) * 10.0, 6), round(float(max_pt.Z) * 10.0, 6)]
    if min_xyz[0] > max_xyz[0] or min_xyz[1] > max_xyz[1] or min_xyz[2] > max_xyz[2]:
        return None
    size_xyz = [
        round(max_xyz[0] - min_xyz[0], 6),
        round(max_xyz[1] - min_xyz[1], 6),
        round(max_xyz[2] - min_xyz[2], 6),
    ]
    return {
        "min_xyz": min_xyz,
        "max_xyz": max_xyz,
        "size_xyz": size_xyz,
    }


def _read_principal_moments_kg_mm2(mp: Any) -> list[float]:
    """Read ``MassProperties.PrincipalMomentsOfInertia`` across early/late COM bindings."""
    # Early-bound makepy returns (I1, I2, I3) with 0 args
    try:
        res = mp.PrincipalMomentsOfInertia()
        if isinstance(res, tuple) and len(res) == 3:
            return [round(float(x) * 100.0, 6) for x in res]
    except Exception:
        pass

    # Late-bound IDispatch requires VT_BYREF | VT_R8 VARIANTs
    try:
        v1 = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
        v2 = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
        v3 = win32com.client.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0)
        mp.PrincipalMomentsOfInertia(v1, v2, v3)
        return [round(float(v1.value) * 100.0, 6), round(float(v2.value) * 100.0, 6), round(float(v3.value) * 100.0, 6)]
    except Exception:
        return [0.0, 0.0, 0.0]


def compute_mass_properties_dict(doc: Any) -> dict[str, Any]:
    """Compute mass properties dictionary matching ``MassPropertiesSummary``."""
    require_doc_type(
        doc,
        (int(DocumentTypeEnum.kPartDocumentObject), int(DocumentTypeEnum.kAssemblyDocumentObject)),
        "part or assembly",
    )
    comp_def = doc.ComponentDefinition
    mp = comp_def.MassProperties
    try:
        mp.CacheResultsOnCompute = True
    except Exception:
        pass

    mass_kg = float(mp.Mass)
    volume_cm3 = float(mp.Volume)
    area_cm2 = float(mp.Area)
    volume_mm3 = volume_cm3 * 1000.0
    area_mm2 = area_cm2 * 100.0
    density_g_cm3 = (mass_kg * 1000.0 / volume_cm3) if volume_cm3 > 1e-12 else 0.0

    com = mp.CenterOfMass
    com_mm = [round(float(com.X) * 10.0, 6), round(float(com.Y) * 10.0, 6), round(float(com.Z) * 10.0, 6)]
    moments = _read_principal_moments_kg_mm2(mp)

    material_name = ""
    if int(doc.DocumentType) == int(DocumentTypeEnum.kPartDocumentObject):
        try:
            active_mat = getattr(doc, "ActiveMaterial", None)
            if active_mat is not None:
                material_name = str(getattr(active_mat, "DisplayName", "") or getattr(active_mat, "Name", ""))
        except Exception:
            pass
        if not material_name:
            try:
                material_name = str(comp_def.Material.Name)
            except Exception:
                material_name = ""

    return {
        "mass_kg": round(mass_kg, 8),
        "volume_cm3": round(volume_cm3, 8),
        "volume_mm3": round(volume_mm3, 6),
        "surface_area_cm2": round(area_cm2, 8),
        "surface_area_mm2": round(area_mm2, 6),
        "density_g_cm3": round(density_g_cm3, 6),
        "center_of_mass_mm": com_mm,
        "principal_moments_kg_mm2": moments,
        "material_name": material_name,
    }


def convert_parameter_value_to_units(uom: Any, raw_val: Any, expr: str, units: str) -> Any:
    """Convert raw Inventor internal parameter value into parameter's display units."""
    if not isinstance(raw_val, (int, float)):
        return raw_val
    u = (units or "").strip()
    if not u or u.lower() in ("ul", "unitless", "text", "boolean"):
        return float(raw_val)
    try:
        db_units = str(uom.GetDatabaseUnitsFromExpression(expr, u))
        if db_units and db_units != u:
            return round(float(uom.ConvertUnits(float(raw_val), db_units, u)), 8)
    except Exception:
        pass
    return round(float(raw_val), 8)


def pattern_matches(name: str, pattern: str | None) -> bool:
    """Match a parameter name against a case-insensitive glob or substring pattern."""
    if not pattern:
        return True
    p = pattern.strip().lower()
    n = name.lower()
    if any(ch in p for ch in ("*", "?", "[")):
        return fnmatch.fnmatchcase(n, p)
    return p in n


def parse_length_cm(uom: Any, value: Any, default_units: str = "mm", *, positive: bool = False, name: str = "value") -> float:
    """Convert a numeric value (in ``default_units``) or unit expression string into database cm."""
    if value is None:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Missing required parameter '{name}'.",
        )
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            num_val = float(value)
            if not math.isfinite(num_val):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Parameter '{name}' must be a finite number, got {value!r}.",
                )
            val_cm = float(uom.ConvertUnits(num_val, default_units, int(UnitsTypeEnum.kDatabaseLengthUnits)))
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Parameter '{name}' must not be empty.",
                )
            try:
                parsed_num = float(stripped)
            except ValueError:
                parsed_num = None
            if parsed_num is not None and not math.isfinite(parsed_num):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Parameter '{name}' must be a finite number, got {value!r}.",
                )
            val_cm = float(uom.GetValueFromExpression(stripped, default_units))
        else:
            raise TypeError(f"Unsupported type {type(value).__name__}")
    except InventorHandlerError:
        raise
    except Exception as exc:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid length value for '{name}': {value!r} ({exc}).",
        ) from exc

    if not math.isfinite(val_cm):
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Parameter '{name}' evaluated to a non-finite number ({val_cm!r}).",
        )
    if positive and val_cm <= 0.0:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Parameter '{name}' must be > 0, got {value!r}.",
        )
    return val_cm


def parse_angle_rad(
    uom: Any,
    value: Any,
    default_units: str = "deg",
    *,
    positive: bool = False,
    name: str = "angle",
) -> float:
    """Convert a numeric value (in ``default_units``) or angle expression string into database radians."""
    if value is None:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Missing required parameter '{name}'.",
        )
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            num_val = float(value)
            if not math.isfinite(num_val):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Parameter '{name}' must be a finite number, got {value!r}.",
                )
            val_rad = float(
                uom.ConvertUnits(num_val, default_units, int(UnitsTypeEnum.kDatabaseAngleUnits))
            )
        elif isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Parameter '{name}' must not be empty.",
                )
            try:
                parsed_num = float(stripped)
            except ValueError:
                parsed_num = None
            if parsed_num is not None and not math.isfinite(parsed_num):
                raise InventorHandlerError(
                    ErrorCode.INVALID_PARAMETER,
                    f"Parameter '{name}' must be a finite number, got {value!r}.",
                )
            val_rad = float(uom.GetValueFromExpression(stripped, default_units))
        else:
            raise TypeError(f"Unsupported type {type(value).__name__}")
    except InventorHandlerError:
        raise
    except Exception as exc:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Invalid angle value for '{name}': {value!r} ({exc}).",
        ) from exc

    if not math.isfinite(val_rad):
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Parameter '{name}' evaluated to a non-finite number ({val_rad!r}).",
        )
    if positive and val_rad <= 0.0:
        raise InventorHandlerError(
            ErrorCode.INVALID_PARAMETER,
            f"Parameter '{name}' must be > 0, got {value!r}.",
        )
    return val_rad


def create_matrix_mm_deg(
    tg: Any,
    position_mm: list[float] | tuple[float, float, float] | None = None,
    rotation_deg: list[float] | tuple[float, float, float] | None = None,
) -> Any:
    """Create an Inventor 4x4 ``Matrix`` from ``position_mm`` and intrinsic XYZ ``rotation_deg``."""
    tx_cm, ty_cm, tz_cm = 0.0, 0.0, 0.0
    if position_mm is not None:
        if len(position_mm) != 3:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"position_mm must have 3 elements [x, y, z], got {position_mm!r}.",
            )
        vals = [float(v) for v in position_mm]
        if not all(math.isfinite(v) for v in vals):
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"position_mm values must be finite, got {position_mm!r}.",
            )
        tx_cm, ty_cm, tz_cm = vals[0] * 0.1, vals[1] * 0.1, vals[2] * 0.1

    rx, ry, rz = 0.0, 0.0, 0.0
    if rotation_deg is not None:
        if len(rotation_deg) != 3:
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"rotation_deg must have 3 elements [rx, ry, rz], got {rotation_deg!r}.",
            )
        rvals = [float(v) for v in rotation_deg]
        if not all(math.isfinite(v) for v in rvals):
            raise InventorHandlerError(
                ErrorCode.INVALID_PARAMETER,
                f"rotation_deg values must be finite, got {rotation_deg!r}.",
            )
        rx, ry, rz = (math.radians(v) for v in rvals)

    cx, sx = math.cos(rx), math.sin(rx)
    cy, sy = math.cos(ry), math.sin(ry)
    cz, sz = math.cos(rz), math.sin(rz)

    # R = Rx(rx) * Ry(ry) * Rz(rz)
    r00 = cy * cz
    r01 = -cy * sz
    r02 = sy
    r10 = sx * sy * cz + cx * sz
    r11 = -sx * sy * sz + cx * cz
    r12 = -sx * cy
    r20 = -cx * sy * cz + sx * sz
    r21 = cx * sy * sz + sx * cz
    r22 = cx * cy

    mat = tg.CreateMatrix()
    origin = tg.CreatePoint(tx_cm, ty_cm, tz_cm)
    x_axis = tg.CreateVector(r00, r10, r20)
    y_axis = tg.CreateVector(r01, r11, r21)
    z_axis = tg.CreateVector(r02, r12, r22)
    mat.SetCoordinateSystem(origin, x_axis, y_axis, z_axis)
    return mat


def _save_doc_no_dependents(doc: Any) -> None:
    """Save ``doc`` without saving dirty referenced child documents outside the CoW boundary."""
    try:
        doc.Save2(False)
    except AttributeError:
        doc.Save()


def _create_backup_if_exists(dst_path: Path) -> Path | None:
    """Create a temporary backup of ``dst_path`` if it already exists on disk."""
    if not dst_path.exists():
        return None
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{dst_path.name}.bak.",
        dir=str(dst_path.parent),
    )
    os.close(fd)
    backup_path = Path(tmp_name)
    try:
        shutil.copy2(dst_path, backup_path)
    except Exception:
        with contextlib.suppress(Exception):
            backup_path.unlink()
        raise
    return backup_path


def execute_cow_mutation(
    ctx: WorkerContext,
    *,
    file_path: str | None,
    doc_name: str | None,
    output_path: str | None,
    in_place: bool,
    mutator: Callable[[Any, Any], Any],
) -> tuple[Any, dict[str, Any]]:
    """Execute a Copy-on-Write protected mutation implementing all 5 SPEC.md Section 3.3 #4 cases.

    Returns ``(mutation_callback_result, cow_meta_dict)`` where ``cow_meta_dict`` has
    ``display_name``, ``target_path``, ``saved_to_disk``, ``sha256``.
    """
    app = ctx.ensure_app()

    # First-pass validation (for file_path cases and basic COW checks)
    # Read-only template/catalog directories must never be writable CoW targets.
    try:
        plan: CowPlan = resolve_cow_plan(
            file_path=file_path,
            doc_name=doc_name,
            output_path=output_path,
            in_place=in_place,
            allowed_roots=ctx.settings.allowed_roots,
            exempt_roots=None,
        )
    except SafetyError as exc:
        raise InventorHandlerError(
            code=exc.code,
            message=exc.message,
            details=exc.details,
            recovery_hint=exc.recovery_hint,
        ) from exc

    with session_lock_if_attached(ctx):
        # ------------------------------------------------------------------
        # Case 1: COPY_ON_WRITE_FROM_FILE
        # ------------------------------------------------------------------
        if plan.strategy == CowStrategy.COPY_ON_WRITE_FROM_FILE:
            assert plan.source_path is not None and plan.target_path is not None
            src_path = plan.source_path
            dst_path = plan.target_path
            if not src_path.is_file():
                raise InventorHandlerError(
                    ErrorCode.MODEL_NOT_FOUND,
                    f"Source file does not exist on disk: '{src_path}'.",
                    details={"file_path": str(src_path)},
                )
            if find_open_document(app, file_path=dst_path) is not None:
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"Copy-on-Write output_path '{dst_path}' is currently open in Inventor; close it or choose a new output_path.",
                )
            open_src = find_open_document(app, file_path=src_path)
            if open_src is not None and bool(getattr(open_src, "Dirty", False)):
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"Source file '{src_path}' is open with unsaved edits; save it or target it via doc_name.",
                )

            with file_write_lock(dst_path, ctx):
                baseline_src_sha = compute_sha256(src_path)
                existed_before = dst_path.exists()
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                backup_path = _create_backup_if_exists(dst_path) if existed_before else None

                cow_doc = None
                closed = False
                try:
                    shutil.copy2(src_path, dst_path)
                    cow_doc = open_document_with_options(
                        app, dst_path, visible=False, skip_unresolved=False
                    )
                    result = mutator(app, cow_doc)
                    _save_doc_no_dependents(cow_doc)
                    disp_name = str(cow_doc.DisplayName)
                except Exception:
                    if cow_doc is not None and not closed:
                        with contextlib.suppress(Exception):
                            cow_doc.Close(True)
                        closed = True
                    if backup_path is not None and backup_path.exists():
                        with contextlib.suppress(Exception):
                            shutil.copy2(backup_path, dst_path)
                    elif not existed_before and dst_path.exists():
                        with contextlib.suppress(Exception):
                            dst_path.unlink()
                    raise
                finally:
                    if cow_doc is not None and not closed:
                        with contextlib.suppress(Exception):
                            cow_doc.Close(True)
                    if backup_path is not None and backup_path.exists():
                        with contextlib.suppress(Exception):
                            backup_path.unlink()

                after_src_sha = compute_sha256(src_path)
                if after_src_sha != baseline_src_sha:
                    raise InventorHandlerError(
                        ErrorCode.COW_VIOLATION,
                        f"Source file '{src_path}' SHA-256 changed unexpectedly during Copy-on-Write!",
                    )
                dst_sha = compute_sha256(dst_path)
                return result, {
                    "display_name": disp_name,
                    "target_path": str(dst_path),
                    "saved_to_disk": True,
                    "sha256": dst_sha,
                }

        # ------------------------------------------------------------------
        # Case 4: IN_PLACE_FILE
        # ------------------------------------------------------------------
        if plan.strategy == CowStrategy.IN_PLACE_FILE:
            assert plan.source_path is not None
            src_path = plan.source_path
            if not src_path.is_file():
                raise InventorHandlerError(
                    ErrorCode.MODEL_NOT_FOUND,
                    f"Target file does not exist on disk: '{src_path}'.",
                    details={"file_path": str(src_path)},
                )
            with file_write_lock(src_path, ctx):
                existing = find_open_document(app, file_path=src_path)
                if existing is not None and ctx.is_read_only_doc(existing):
                    raise InventorHandlerError(
                        ErrorCode.COW_VIOLATION,
                        f"Document '{src_path}' was opened read-only; specify output_path instead of in_place=True.",
                    )
                opened_temp = existing is None
                doc = (
                    existing
                    if existing is not None
                    else open_document_with_options(app, src_path, visible=False, skip_unresolved=False)
                )
                try:
                    result = mutator(app, doc)
                    _save_doc_no_dependents(doc)
                    disp_name = str(doc.DisplayName)
                finally:
                    if opened_temp:
                        with contextlib.suppress(Exception):
                            doc.Close(True)
                sha = compute_sha256(src_path)
                return result, {
                    "display_name": disp_name,
                    "target_path": str(src_path),
                    "saved_to_disk": True,
                    "sha256": sha,
                }

        # ------------------------------------------------------------------
        # Case 5: Open doc_name or ActiveDocument
        # ------------------------------------------------------------------
        doc = (
            find_open_document(app, doc_name=doc_name)
            if doc_name is not None
            else app.ActiveDocument
        )
        if doc is None:
            raise InventorHandlerError(
                ErrorCode.DOCUMENT_NOT_OPEN,
                f"Open document '{doc_name}' was not found."
                if doc_name is not None
                else "No active document is currently open in Inventor.",
            )

        open_full_path = str(getattr(doc, "FullFileName", "") or "")
        try:
            plan = resolve_cow_plan(
                file_path=None,
                doc_name=doc_name,
                output_path=output_path,
                in_place=in_place,
                open_doc_full_path=open_full_path,
                allowed_roots=ctx.settings.allowed_roots,
                exempt_roots=None,
            )
        except SafetyError as exc:
            raise InventorHandlerError(
                code=exc.code,
                message=exc.message,
                details=exc.details,
                recovery_hint=exc.recovery_hint,
            ) from exc

        if plan.strategy == CowStrategy.COPY_ON_WRITE_FROM_OPEN_DOC:
            assert plan.target_path is not None
            dst_path = plan.target_path
            if find_open_document(app, file_path=dst_path) is not None:
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"output_path '{dst_path}' is already open in Inventor; close it or choose a different output_path.",
                )
            with file_write_lock(dst_path, ctx):
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                existed_before = dst_path.exists()
                backup_path = _create_backup_if_exists(dst_path) if existed_before else None

                is_clean_on_disk = bool(open_full_path) and not bool(getattr(doc, "Dirty", False)) and Path(open_full_path).is_file()
                if is_clean_on_disk:
                    src_disk = Path(open_full_path)
                    baseline_sha = compute_sha256(src_disk)
                    cow_doc = None
                    closed = False
                    try:
                        shutil.copy2(src_disk, dst_path)
                        cow_doc = open_document_with_options(
                            app, dst_path, visible=False, skip_unresolved=False
                        )
                        result = mutator(app, cow_doc)
                        _save_doc_no_dependents(cow_doc)
                        disp_name = str(cow_doc.DisplayName)
                    except Exception:
                        if cow_doc is not None and not closed:
                            with contextlib.suppress(Exception):
                                cow_doc.Close(True)
                            closed = True
                        if backup_path is not None and backup_path.exists():
                            with contextlib.suppress(Exception):
                                shutil.copy2(backup_path, dst_path)
                        elif not existed_before and dst_path.exists():
                            with contextlib.suppress(Exception):
                                dst_path.unlink()
                        raise
                    finally:
                        if cow_doc is not None and not closed:
                            with contextlib.suppress(Exception):
                                cow_doc.Close(True)
                        if backup_path is not None and backup_path.exists():
                            with contextlib.suppress(Exception):
                                backup_path.unlink()
                    if compute_sha256(src_disk) != baseline_sha:
                        raise InventorHandlerError(
                            ErrorCode.COW_VIOLATION,
                            f"Open source file '{src_disk}' changed on disk during Copy-on-Write!",
                        )
                else:
                    # Unsaved buffer or dirty open doc: mutate and SaveAs(..., True) (SaveCopyAs=True)
                    # so original open doc identity is preserved!
                    baseline_sha = compute_sha256(Path(open_full_path)) if open_full_path and Path(open_full_path).is_file() else None
                    try:
                        result = mutator(app, doc)
                        doc.SaveAs(str(dst_path), True)
                        disp_name = str(doc.DisplayName)
                    except Exception:
                        if backup_path is not None and backup_path.exists():
                            with contextlib.suppress(Exception):
                                shutil.copy2(backup_path, dst_path)
                        elif not existed_before and dst_path.exists():
                            with contextlib.suppress(Exception):
                                dst_path.unlink()
                        raise
                    finally:
                        if backup_path is not None and backup_path.exists():
                            with contextlib.suppress(Exception):
                                backup_path.unlink()
                    if baseline_sha is not None and compute_sha256(Path(open_full_path)) != baseline_sha:
                        raise InventorHandlerError(
                            ErrorCode.COW_VIOLATION,
                            f"Open source file '{open_full_path}' changed on disk during Copy-on-Write!",
                        )

                dst_sha = compute_sha256(dst_path)
                return result, {
                    "display_name": disp_name,
                    "target_path": str(dst_path),
                    "saved_to_disk": True,
                    "sha256": dst_sha,
                }

        if plan.strategy == CowStrategy.IN_PLACE_OPEN_DOC:
            if ctx.is_read_only_doc(doc):
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    f"Document '{doc.DisplayName}' was opened read-only; specify output_path instead of in_place=True.",
                )
            if not open_full_path:
                raise InventorHandlerError(
                    ErrorCode.COW_VIOLATION,
                    "Cannot save an unsaved in-memory document in place without output_path.",
                )
            target = Path(open_full_path).resolve(strict=False)
            with file_write_lock(target, ctx):
                result = mutator(app, doc)
                _save_doc_no_dependents(doc)
                sha = compute_sha256(target)
                return result, {
                    "display_name": str(doc.DisplayName),
                    "target_path": str(target),
                    "saved_to_disk": True,
                    "sha256": sha,
                }

        # IN_MEMORY_ONLY
        result = mutator(app, doc)
        return result, {
            "display_name": str(doc.DisplayName),
            "target_path": open_full_path or None,
            "saved_to_disk": False,
            "sha256": None,
        }
