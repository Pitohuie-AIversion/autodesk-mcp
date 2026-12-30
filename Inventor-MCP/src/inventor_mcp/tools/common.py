"""Shared validation, Copy-on-Write preflight, progress, and bridge dispatch helpers."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context
from pydantic import BaseModel, ValidationError

from inventor_mcp.bridge.client import BridgeClient, BridgeError
from inventor_mcp.bridge.protocol import BridgeAction
from inventor_mcp.config import Settings
from inventor_mcp.safety import SafetyError, normalize_and_validate_path, resolve_cow_plan
from inventor_mcp.schemas import ErrorCode, make_error_result

logger = logging.getLogger("inventor_mcp.server")


async def safe_report_progress(
    ctx: Context | None,
    progress: float,
    total: float | None = None,
    message: str | None = None,
) -> None:
    """Best-effort MCP progress notification (no-op if client has no progress token)."""
    if ctx is None:
        return
    try:
        await ctx.report_progress(progress, total, message)
    except Exception:
        pass


def validate_optional_path(
    path_str: str | None,
    settings: Settings,
    *,
    exempt_roots: list[Path] | None = None,
) -> str | None:
    """Normalize and validate an optional filesystem path against ``allowed_roots``."""
    if path_str is None:
        return None
    resolved = normalize_and_validate_path(
        path_str,
        allowed_roots=settings.allowed_roots or None,
        exempt_roots=exempt_roots,
    )
    return str(resolved)


def validate_template_arg(
    template: str | None,
    settings: Settings,
    exempt_roots: list[Path],
) -> str | None:
    """Validate an absolute or relative Inventor template argument."""
    if template is None:
        return None
    if "\x00" in template:
        raise SafetyError(
            code=ErrorCode.INVALID_PARAMETER,
            message="Template path contains illegal null byte (\\x00).",
        )
    stripped = template.strip()
    if not stripped:
        raise SafetyError(
            code=ErrorCode.INVALID_PARAMETER,
            message="Template path cannot be empty.",
        )
    candidate = Path(stripped)
    if candidate.drive and not candidate.root:
        raise SafetyError(
            code=ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS,
            message=f"Drive-relative template path is not permitted: {template!r}",
        )
    if candidate.is_absolute() or candidate.drive or candidate.root:
        resolved = normalize_and_validate_path(
            stripped,
            allowed_roots=settings.allowed_roots or None,
            exempt_roots=exempt_roots,
        )
        return str(resolved)
    if ".." in candidate.parts:
        raise SafetyError(
            code=ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS,
            message=f"Relative template path cannot contain parent traversal ('..'): {template!r}",
        )
    return stripped


def validation_error_result(exc: ValidationError) -> Any:
    """Convert a Pydantic ``ValidationError`` into a structured MCP ``CallToolResult``."""
    return make_error_result(
        code=ErrorCode.INVALID_PARAMETER,
        message=f"Invalid tool input parameters: {exc}",
        details={"validation_errors": exc.errors()},
    )


def precheck_cow(
    file_path: str | None,
    doc_name: str | None,
    output_path: str | None,
    in_place: bool,
    settings: Settings,
    *,
    exempt_roots: list[Path] | None = None,
) -> tuple[str | None, str | None]:
    """Validate optional file/output paths and preflight CoW rules when ``file_path`` is provided."""
    validated_file = validate_optional_path(file_path, settings, exempt_roots=exempt_roots)
    validated_output = validate_optional_path(output_path, settings, exempt_roots=exempt_roots)
    if validated_file is not None:
        resolve_cow_plan(
            validated_file,
            doc_name,
            validated_output,
            in_place,
            allowed_roots=settings.allowed_roots or None,
            exempt_roots=exempt_roots,
        )
    return validated_file, validated_output


async def dispatch_bridge(
    client: BridgeClient,
    action: BridgeAction,
    payload: BaseModel,
    result_cls: type[Any],
    *,
    heavy: bool = False,
) -> Any:
    """Serialize ``payload`` across ``BridgeClient`` and validate response with ``result_cls``."""
    try:
        data = await client.call(
            action,
            payload.model_dump(mode="json"),
            heavy=heavy,
        )
        return result_cls.model_validate(data)
    except SafetyError as exc:
        return exc.to_error_result()
    except BridgeError as exc:
        return exc.to_error_result()
    except ValidationError as exc:
        return make_error_result(
            code=ErrorCode.COM_ERROR,
            message=f"Worker returned response failing schema validation for '{action.value}': {exc}",
            details={"validation_errors": exc.errors()},
        )
    except Exception as exc:
        logger.exception("Unhandled exception while executing bridge action %s", action.value)
        return make_error_result(
            code=ErrorCode.COM_ERROR,
            message=f"Unexpected error executing '{action.value}': {exc}",
            details={"action": action.value, "exception_type": type(exc).__name__},
        )
