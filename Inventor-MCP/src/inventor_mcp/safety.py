"""Safety guardrails: SHA-256 verification, path allowlisting, CoW planning, and FileLocks."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from enum import StrEnum
from pathlib import Path
from typing import Any

from filelock import FileLock, Timeout as FileLockTimeout
from pydantic import BaseModel

from inventor_mcp.schemas import ErrorCode, make_error_result


class SafetyError(Exception):
    """Domain safety violation carrying a structured MCP ``ErrorCode``."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        details: dict[str, Any] | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.recovery_hint = recovery_hint

    def to_error_result(self) -> Any:
        return make_error_result(
            code=self.code,
            message=self.message,
            details=self.details,
            recovery_hint=self.recovery_hint,
        )


def compute_sha256(path: Path) -> str:
    """Compute lowercase hexadecimal SHA-256 digest of ``path``."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _is_under_root(candidate: Path, root: Path) -> bool:
    """Check whether ``candidate`` is equal to or inside ``root`` (case-insensitive on Windows)."""
    norm_candidate = Path(os.path.normcase(str(candidate.resolve(strict=False))))
    norm_root = Path(os.path.normcase(str(root.resolve(strict=False))))
    try:
        return norm_candidate.is_relative_to(norm_root)
    except ValueError:
        return False


def _paths_equal(a: Path, b: Path) -> bool:
    return os.path.normcase(str(a.resolve(strict=False))) == os.path.normcase(
        str(b.resolve(strict=False))
    )


def normalize_and_validate_path(
    path_str: str,
    allowed_roots: Sequence[Path] | None = None,
    exempt_roots: Sequence[Path] | None = None,
) -> Path:
    """Normalize a user-supplied path and enforce ``INVENTOR_MCP_ALLOWED_ROOTS``."""
    if not isinstance(path_str, str) or not path_str.strip():
        raise SafetyError(
            code=ErrorCode.INVALID_PARAMETER,
            message="File path must be a non-empty string.",
        )
    if "\x00" in path_str:
        raise SafetyError(
            code=ErrorCode.INVALID_PARAMETER,
            message="File path contains illegal null byte (\\x00).",
        )

    try:
        resolved = Path(path_str.strip()).expanduser().resolve(strict=False)
    except (OSError, ValueError, RuntimeError) as exc:
        raise SafetyError(
            code=ErrorCode.INVALID_PARAMETER,
            message=f"Invalid file path {path_str!r}: {exc}",
        ) from exc

    if exempt_roots:
        for exempt in exempt_roots:
            if _is_under_root(resolved, exempt):
                return resolved

    if allowed_roots:
        if any(_is_under_root(resolved, root) for root in allowed_roots):
            return resolved
        raise SafetyError(
            code=ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS,
            message=f"Path '{resolved}' is outside INVENTOR_MCP_ALLOWED_ROOTS.",
            details={
                "path": str(resolved),
                "allowed_roots": [str(r) for r in allowed_roots],
            },
        )

    return resolved


class CowStrategy(StrEnum):
    """Resolved Copy-on-Write execution strategy."""

    COPY_ON_WRITE_FROM_FILE = "copy_on_write_from_file"
    IN_PLACE_FILE = "in_place_file"
    COPY_ON_WRITE_FROM_OPEN_DOC = "copy_on_write_from_open_doc"
    IN_PLACE_OPEN_DOC = "in_place_open_doc"
    IN_MEMORY_ONLY = "in_memory_only"


class CowPlan(BaseModel):
    """Validated mutation plan enforcing Copy-on-Write guarantees."""

    strategy: CowStrategy
    source_path: Path | None = None
    target_path: Path | None = None
    doc_name: str | None = None
    save_to_disk: bool
    in_place: bool


def resolve_cow_plan(
    file_path: str | None,
    doc_name: str | None,
    output_path: str | None,
    in_place: bool,
    *,
    open_doc_full_path: str | None = None,
    allowed_roots: Sequence[Path] | None = None,
    exempt_roots: Sequence[Path] | None = None,
) -> CowPlan:
    """Resolve and enforce the 5-case Copy-on-Write truth table (SPEC.md Section 3.3 #4)."""
    src_path: Path | None = (
        normalize_and_validate_path(
            file_path, allowed_roots=allowed_roots, exempt_roots=exempt_roots
        )
        if file_path is not None
        else None
    )
    dst_path: Path | None = (
        normalize_and_validate_path(
            output_path, allowed_roots=allowed_roots, exempt_roots=exempt_roots
        )
        if output_path is not None
        else None
    )

    # Cases 1 - 4: explicit file_path provided
    if src_path is not None:
        if dst_path is not None:
            if _paths_equal(src_path, dst_path):
                raise SafetyError(
                    code=ErrorCode.COW_VIOLATION,
                    message=(
                        f"output_path '{dst_path}' resolves to the same file as file_path '{src_path}'."
                    ),
                    details={"file_path": str(src_path), "output_path": str(dst_path)},
                    recovery_hint="Specify a distinct output_path or omit output_path with in_place=True.",
                )
            return CowPlan(
                strategy=CowStrategy.COPY_ON_WRITE_FROM_FILE,
                source_path=src_path,
                target_path=dst_path,
                doc_name=doc_name,
                save_to_disk=True,
                in_place=False,
            )

        # file_path given, output_path is None
        if not in_place:
            raise SafetyError(
                code=ErrorCode.COW_VIOLATION,
                message=(
                    "Mutating file_path requires either a distinct output_path (Copy-on-Write) "
                    "or explicit in_place=True."
                ),
                details={"file_path": str(src_path)},
            )

        return CowPlan(
            strategy=CowStrategy.IN_PLACE_FILE,
            source_path=src_path,
            target_path=src_path,
            doc_name=doc_name,
            save_to_disk=True,
            in_place=True,
        )

    # Case 5: file_path is None (targets open doc_name or ActiveDocument)
    if dst_path is not None:
        if open_doc_full_path:
            open_resolved = Path(open_doc_full_path).expanduser().resolve(strict=False)
            if _paths_equal(open_resolved, dst_path):
                raise SafetyError(
                    code=ErrorCode.COW_VIOLATION,
                    message=(
                        f"output_path '{dst_path}' matches the already-open document path '{open_resolved}'."
                    ),
                    details={"open_doc_path": str(open_resolved), "output_path": str(dst_path)},
                )
        return CowPlan(
            strategy=CowStrategy.COPY_ON_WRITE_FROM_OPEN_DOC,
            source_path=(
                Path(open_doc_full_path).expanduser().resolve(strict=False)
                if open_doc_full_path
                else None
            ),
            target_path=dst_path,
            doc_name=doc_name,
            save_to_disk=True,
            in_place=False,
        )

    if in_place:
        if open_doc_full_path == "":
            raise SafetyError(
                code=ErrorCode.COW_VIOLATION,
                message="Cannot save an unsaved in-memory document in place without output_path.",
                recovery_hint="Provide output_path to save the document to disk.",
            )
        return CowPlan(
            strategy=CowStrategy.IN_PLACE_OPEN_DOC,
            source_path=(
                Path(open_doc_full_path).expanduser().resolve(strict=False)
                if open_doc_full_path
                else None
            ),
            target_path=(
                Path(open_doc_full_path).expanduser().resolve(strict=False)
                if open_doc_full_path
                else None
            ),
            doc_name=doc_name,
            save_to_disk=True,
            in_place=True,
        )

    return CowPlan(
        strategy=CowStrategy.IN_MEMORY_ONLY,
        source_path=None,
        target_path=None,
        doc_name=doc_name,
        save_to_disk=False,
        in_place=False,
    )


def _ensure_lock_dir(lock_dir: Path | None) -> Path:
    resolved = (
        lock_dir
        if lock_dir is not None
        else Path(tempfile.gettempdir()) / "inventor_mcp_locks"
    )
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


@contextmanager
def target_file_lock(
    path: Path,
    lock_dir: Path | None = None,
    timeout: float = 30.0,
) -> Iterator[Path]:
    """Acquire a cross-process ``FileLock`` keyed by SHA-256 of the resolved target path."""
    base_dir = _ensure_lock_dir(lock_dir)
    normalized = os.path.normcase(str(path.resolve(strict=False)))
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    lock_file = base_dir / f"{digest}.lock"
    lock = FileLock(str(lock_file), timeout=timeout)
    try:
        lock.acquire(timeout=timeout)
    except FileLockTimeout as exc:
        raise SafetyError(
            code=ErrorCode.TIMEOUT_EXCEEDED,
            message=f"Timed out after {timeout:.1f}s waiting for file lock on '{path}'.",
            details={"lock_file": str(lock_file), "target_path": str(path), "timeout_s": timeout},
            recovery_hint="Another MCP process holds the write lock for this file; retry shortly.",
        ) from exc
    try:
        yield lock_file
    finally:
        lock.release()


@contextmanager
def attach_session_lock(
    lock_dir: Path | None = None,
    timeout: float = 120.0,
) -> Iterator[Path]:
    """Acquire a shared COM session lock when multiple processes use ``attach_or_launch``."""
    base_dir = _ensure_lock_dir(lock_dir)
    lock_file = base_dir / "attach_session.lock"
    lock = FileLock(str(lock_file), timeout=timeout)
    try:
        lock.acquire(timeout=timeout)
    except FileLockTimeout as exc:
        raise SafetyError(
            code=ErrorCode.TIMEOUT_EXCEEDED,
            message=(
                f"Timed out after {timeout:.1f}s waiting for shared Inventor session lock."
            ),
            details={"lock_file": str(lock_file), "timeout_s": timeout},
            recovery_hint=(
                "Another MCP server process is actively mutating the attached Inventor session; "
                "retry or use INVENTOR_MCP_MODE=isolated."
            ),
        ) from exc
    try:
        yield lock_file
    finally:
        lock.release()
