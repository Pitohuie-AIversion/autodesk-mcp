"""Base64-encoded JSON-line IPC framing protocol for the COM STA worker bridge."""

from __future__ import annotations

import base64
import binascii
import json
import uuid
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class BridgeAction(StrEnum):
    """Canonical RPC action names dispatched between ``BridgeClient`` and ``worker``."""

    PING = "ping"
    SHUTDOWN = "shutdown"

    # Session & document lifecycle
    INSPECT_ENVIRONMENT = "inspect_environment"
    MANAGE_SESSION = "manage_session"
    LIST_OPEN_DOCUMENTS = "list_open_documents"
    CREATE_DOCUMENT = "create_document"
    OPEN_DOCUMENT = "open_document"
    SAVE_DOCUMENT = "save_document"
    CLOSE_DOCUMENT = "close_document"

    # Inspection & introspection
    INSPECT_MODEL = "inspect_model"
    GET_PARAMETERS = "get_parameters"
    GET_IPROPERTIES = "get_iproperties"
    GET_MASS_PROPERTIES = "get_mass_properties"
    GET_ASSEMBLY_BOM = "get_assembly_bom"

    # Mutations & iLogic
    UPDATE_PARAMETERS = "update_parameters"
    UPDATE_IPROPERTIES = "update_iproperties"
    CREATE_PART_FEATURE = "create_part_feature"
    RUN_ILOGIC_RULE = "run_ilogic_rule"

    # Export & rendering
    EXPORT_CAD = "export_cad"
    RENDER_VIEWPORT = "render_viewport"

    # R2: Sketch, topology & full 3D part modeling
    QUERY_TOPOLOGY = "query_topology"
    MANAGE_SKETCH = "manage_sketch"
    MANAGE_WORK_GEOMETRY = "manage_work_geometry"
    CREATE_ADVANCED_PART_FEATURE = "create_advanced_part_feature"
    MANAGE_PART_FEATURES_AND_STATES = "manage_part_features_and_states"

    # R3: Assembly editing, constraints, analysis & import
    MANAGE_ASSEMBLY_COMPONENTS = "manage_assembly_components"
    MANAGE_ASSEMBLY_RELATIONSHIPS = "manage_assembly_relationships"
    ANALYZE_ASSEMBLY = "analyze_assembly"
    MANAGE_ASSEMBLY_VIEWS_AND_IMPORT = "manage_assembly_views_and_import"

    # R4: Drawings & sheet metal
    MANAGE_DRAWING_SHEETS = "manage_drawing_sheets"
    CREATE_DRAWING_VIEWS = "create_drawing_views"
    ANNOTATE_DRAWING = "annotate_drawing"
    MANAGE_SHEET_METAL = "manage_sheet_metal"

    # R5: iLogic, transactions, content center, presentation & COM probe
    MANAGE_ILOGIC = "manage_ilogic"
    MANAGE_TRANSACTIONS = "manage_transactions"
    MANAGE_CONTENT_CENTER = "manage_content_center"
    MANAGE_PRESENTATION = "manage_presentation"
    COM_PROBE = "com_probe"


class BridgeRequest(BaseModel):
    """IPC request frame sent from async MCP server to COM STA worker."""

    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    action: BridgeAction
    params: dict[str, Any] = Field(default_factory=dict)


class BridgeErrorInfo(BaseModel):
    """Serialized error payload returned by the COM STA worker."""

    model_config = ConfigDict(extra="ignore")

    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)
    recovery_hint: str | None = None


class BridgeResponse(BaseModel):
    """IPC response frame returned from COM STA worker to async MCP server."""

    model_config = ConfigDict(extra="ignore")

    request_id: str
    ok: bool
    data: dict[str, Any] = Field(default_factory=dict)
    error: BridgeErrorInfo | None = None


def encode_frame(payload: BaseModel | dict[str, Any]) -> bytes:
    """Serialize a Pydantic model or dict as a single-line Base64 UTF-8 JSON frame."""
    if isinstance(payload, BaseModel):
        raw_obj = payload.model_dump(mode="json")
    elif isinstance(payload, dict):
        raw_obj = payload
    else:
        raise TypeError(f"Expected BaseModel or dict, got {type(payload).__name__}")

    json_bytes = json.dumps(
        raw_obj,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    b64_bytes = base64.b64encode(json_bytes)
    return b64_bytes + b"\n"


def decode_frame(line: bytes | str) -> dict[str, Any]:
    """Decode a single-line Base64 UTF-8 JSON frame into a Python dictionary."""
    raw_bytes = line.encode("ascii") if isinstance(line, str) else line
    stripped = raw_bytes.strip()
    if not stripped:
        raise ValueError("Cannot decode empty IPC frame.")

    try:
        json_bytes = base64.b64decode(stripped, validate=True)
        text = json_bytes.decode("utf-8")
        obj = json.loads(text)
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Malformed Base64 JSON IPC frame: {exc}") from exc

    if not isinstance(obj, dict):
        raise ValueError(f"IPC frame JSON payload must be an object, got {type(obj).__name__}")
    return obj
