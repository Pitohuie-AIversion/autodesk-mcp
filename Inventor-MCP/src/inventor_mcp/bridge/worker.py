"""Persistent single-threaded COM STA worker subprocess for Autodesk Inventor 2025."""

from __future__ import annotations

import contextlib
import ctypes
from ctypes import wintypes
import sys
import time
from typing import Any, Callable, Literal

import pythoncom
import pywintypes
import win32com.client
import win32process

from inventor_mcp.bridge.handlers import (
    InventorHandlerError,
    WorkerContext,
    format_com_error,
    iter_com_collection,
)
from inventor_mcp.bridge.handlers.assembly import HANDLERS as _ASSEMBLY_HANDLERS
from inventor_mcp.bridge.handlers.automation import HANDLERS as _AUTOMATION_HANDLERS
from inventor_mcp.bridge.handlers.drawing import HANDLERS as _DRAWING_HANDLERS
from inventor_mcp.bridge.handlers.export import (
    handle_export_cad,
    handle_render_viewport,
)
from inventor_mcp.bridge.handlers.inspect import (
    handle_get_assembly_bom,
    handle_get_iproperties,
    handle_get_mass_properties,
    handle_get_parameters,
    handle_inspect_model,
)
from inventor_mcp.bridge.handlers.modeling import HANDLERS as _MODELING_HANDLERS
from inventor_mcp.bridge.handlers.mutate import (
    handle_create_part_feature,
    handle_run_ilogic_rule,
    handle_update_iproperties,
    handle_update_parameters,
)
from inventor_mcp.bridge.handlers.session import (
    handle_close_document,
    handle_create_document,
    handle_inspect_environment,
    handle_list_open_documents,
    handle_manage_session,
    handle_open_document,
    handle_save_document,
)
from inventor_mcp.bridge.handlers.sheetmetal import HANDLERS as _SHEETMETAL_HANDLERS
from inventor_mcp.bridge.handlers.sketch import HANDLERS as _SKETCH_HANDLERS
from inventor_mcp.bridge.protocol import (
    BridgeAction,
    BridgeErrorInfo,
    BridgeRequest,
    BridgeResponse,
    decode_frame,
    encode_frame,
)
from inventor_mcp.config import INVENTOR_PROGID, load_settings
from inventor_mcp.schemas import ErrorCode

_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_PROCESS_TERMINATE = 0x0001
_SYNCHRONIZE = 0x00100000
_STILL_ACTIVE = 259


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _log(msg: str) -> None:
    """Write worker diagnostic messages strictly to ``sys.stderr``."""
    try:
        sys.stderr.write(f"{msg}\n")
        sys.stderr.flush()
    except Exception:
        pass


def get_inventor_pids() -> set[int]:
    """Snapshot all running ``Inventor.exe`` process IDs using Win32 Toolhelp32."""
    pids: set[int] = set()
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap == _INVALID_HANDLE_VALUE:
        return pids
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if str(entry.szExeFile).lower() == "inventor.exe":
                pids.add(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return pids


def is_pid_running(pid: int) -> bool:
    """Check whether a Windows PID is still alive."""
    if pid <= 0:
        return False
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def terminate_pid(pid: int) -> None:
    """Terminate an owned Windows PID cleanly without raising."""
    if pid <= 0:
        return
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_TERMINATE, False, int(pid))
    if not handle:
        return
    try:
        kernel32.TerminateProcess(handle, 1)
    finally:
        kernel32.CloseHandle(handle)


def _wait_until_ready(app: Any, timeout_s: float) -> None:
    """Pump Windows STA messages until ``app.Ready == True`` or raise ``INVENTOR_UNAVAILABLE``."""
    deadline = time.monotonic() + max(timeout_s, 1.0)
    while True:
        with contextlib.suppress(Exception):
            pythoncom.PumpWaitingMessages()
        try:
            if bool(app.Ready):
                return
        except Exception:
            pass
        if time.monotonic() >= deadline:
            raise InventorHandlerError(
                ErrorCode.INVENTOR_UNAVAILABLE,
                f"Inventor COM Application did not become Ready within {timeout_s:.1f}s.",
            )
        time.sleep(0.05)


def _resolve_app_pid(app: Any, pre_pids: set[int]) -> int | None:
    """Resolve ``Inventor.Application`` OS PID safely via MainFrameHWND or PID diff."""
    try:
        hwnd = int(getattr(app, "MainFrameHWND", 0) or 0)
        if hwnd != 0:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid and int(pid) > 0:
                return int(pid)
    except Exception:
        pass

    post_pids = get_inventor_pids()
    new_pids = post_pids - pre_pids
    if len(new_pids) == 1:
        return next(iter(new_pids))
    if len(post_pids) == 1:
        return next(iter(post_pids))
    return None


def _cleanup_failed_launch(app: Any | None, pre_pids: set[int]) -> None:
    """Cleanly quit and terminate ONLY newly spawned Inventor PIDs after a failed cold start."""
    resolved_pid: int | None = None
    if app is not None:
        with contextlib.suppress(Exception):
            resolved_pid = _resolve_app_pid(app, pre_pids)

    new_pids = get_inventor_pids() - pre_pids
    if resolved_pid is not None and resolved_pid not in pre_pids:
        new_pids.add(resolved_pid)

    # Never call app.Quit() if the COM proxy bound to a pre-existing PID
    if app is not None and new_pids and (resolved_pid is None or resolved_pid not in pre_pids):
        with contextlib.suppress(Exception):
            app.Quit()

    app = None
    with contextlib.suppress(Exception):
        pythoncom.PumpWaitingMessages()

    if new_pids:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and any(is_pid_running(p) for p in new_pids):
            with contextlib.suppress(Exception):
                pythoncom.PumpWaitingMessages()
            time.sleep(0.1)
        for pid in new_pids:
            if is_pid_running(pid):
                _log(f"Terminating orphaned Inventor PID {pid} from failed cold start.")
                terminate_pid(pid)


class InventorSessionManager:
    """Manages STA COM attachment/launch, PID ownership, and teardown."""

    def __init__(self, ctx: WorkerContext) -> None:
        self.ctx = ctx
        self.ctx.ensure_app_fn = self.ensure_app
        self.ctx.close_worker_fn = self.close_worker

    def ensure_app(
        self,
        *,
        mode: Literal["attach_or_launch", "isolated"] | None = None,
        visible: bool | None = None,
        silent: bool = True,
    ) -> Any:
        requested_mode: Literal["attach_or_launch", "isolated"] = mode or self.ctx.mode

        if self.ctx.is_app_alive() and requested_mode == self.ctx.mode:
            return self.ctx.app

        if self.ctx.is_app_alive() and requested_mode != self.ctx.mode:
            self.close_worker()

        self.ctx.mode = requested_mode
        startup_timeout = float(self.ctx.settings.startup_timeout_s)

        if requested_mode == "attach_or_launch":
            # 1. Try attaching to an already-running user Inventor session
            try:
                app = win32com.client.GetActiveObject(INVENTOR_PROGID)
                _wait_until_ready(app, startup_timeout)
                pid = _resolve_app_pid(app, set())
                self.ctx.app = app
                self.ctx.owned_process = False
                self.ctx.inventor_pid = pid
                _log(f"Attached to existing Inventor.Application (pid={pid}, owned=False).")
                return app
            except InventorHandlerError:
                raise
            except Exception:
                pass

            # 2. Launch a new background Inventor instance and verify PID ownership
            pre_pids = get_inventor_pids()
            app = None
            try:
                try:
                    app = win32com.client.DispatchEx(INVENTOR_PROGID)
                except Exception:
                    app = win32com.client.Dispatch(INVENTOR_PROGID)
                _wait_until_ready(app, startup_timeout)
            except InventorHandlerError:
                _cleanup_failed_launch(app, pre_pids)
                raise
            except Exception as exc:
                _cleanup_failed_launch(app, pre_pids)
                hr, msg = format_com_error(exc)
                raise InventorHandlerError(
                    ErrorCode.INVENTOR_UNAVAILABLE,
                    f"Failed to launch Inventor.Application: {msg}",
                    details={"hresult": hr, "com_message": msg},
                ) from exc

            pid = _resolve_app_pid(app, pre_pids)
            owned = bool(pid is not None and pid not in pre_pids)
            if owned:
                with contextlib.suppress(Exception):
                    app.Visible = bool(visible) if visible is not None else False
                with contextlib.suppress(Exception):
                    app.SilentOperation = bool(silent)
            self.ctx.app = app
            self.ctx.owned_process = owned
            self.ctx.inventor_pid = pid
            _log(f"Launched Inventor.Application in attach_or_launch (pid={pid}, owned={owned}).")
            return app

        # ------------------------------------------------------------------
        # Isolated mode: strict PID ownership verification
        # ------------------------------------------------------------------
        pre_pids = get_inventor_pids()
        app = None
        try:
            try:
                app = win32com.client.DispatchEx(INVENTOR_PROGID)
            except Exception:
                app = win32com.client.Dispatch(INVENTOR_PROGID)
            _wait_until_ready(app, startup_timeout)
        except InventorHandlerError:
            _cleanup_failed_launch(app, pre_pids)
            raise
        except Exception as exc:
            _cleanup_failed_launch(app, pre_pids)
            hr, msg = format_com_error(exc)
            raise InventorHandlerError(
                ErrorCode.INVENTOR_UNAVAILABLE,
                f"Failed to launch isolated Inventor.Application: {msg}",
                details={"hresult": hr, "com_message": msg},
            ) from exc
        pid = _resolve_app_pid(app, pre_pids)

        if pid is None or pid in pre_pids:
            # CRITICAL SAFETY RULE: Never hide or quit a pre-existing user Inventor session
            app = None
            self.ctx.app = None
            self.ctx.owned_process = False
            self.ctx.inventor_pid = None
            raise InventorHandlerError(
                ErrorCode.INVENTOR_UNAVAILABLE,
                "Isolated mode bound to an existing Inventor.exe PID; refusing to hide or terminate user session",
                details={"resolved_pid": pid, "pre_pids": sorted(pre_pids)},
            )

        with contextlib.suppress(Exception):
            app.Visible = bool(visible) if visible is not None else False
        with contextlib.suppress(Exception):
            app.SilentOperation = bool(silent)

        self.ctx.app = app
        self.ctx.owned_process = True
        self.ctx.inventor_pid = pid
        _log(f"Launched isolated Inventor.Application (pid={pid}, owned=True).")
        return app

    def close_worker(self) -> dict[str, Any]:
        """Close worker-opened docs (SkipSave=True) and quit only owned Inventor PIDs."""
        app = self.ctx.app
        owned = self.ctx.owned_process
        pid = self.ctx.inventor_pid

        if app is not None:
            # Close only documents opened/created by this worker
            with contextlib.suppress(Exception):
                docs = list(iter_com_collection(app.Documents))
                for doc in docs:
                    if self.ctx.is_worker_opened(doc):
                        with contextlib.suppress(Exception):
                            doc.Close(True)

            if owned:
                with contextlib.suppress(Exception):
                    app.Quit()
                self.ctx.app = None
                app = None
                with contextlib.suppress(Exception):
                    pythoncom.PumpWaitingMessages()

                if pid is not None:
                    deadline = time.monotonic() + 10.0
                    while time.monotonic() < deadline and is_pid_running(pid):
                        with contextlib.suppress(Exception):
                            pythoncom.PumpWaitingMessages()
                        time.sleep(0.1)
                    if is_pid_running(pid):
                        _log(f"Owned Inventor PID {pid} did not exit within 10s; terminating.")
                        terminate_pid(pid)
            else:
                # Never call app.Quit() or terminate unowned user GUI session
                self.ctx.app = None
                app = None

        self.ctx.app = None
        self.ctx.owned_process = False
        self.ctx.inventor_pid = None
        self.ctx.worker_opened_internal_names.clear()
        self.ctx.worker_opened_paths.clear()
        self.ctx.read_only_keys.clear()
        self.ctx.clear_tracked_transactions()
        return self.ctx.worker_status_dict()


HandlerFn = Callable[[WorkerContext, dict[str, Any]], dict[str, Any]]

_ACTION_TABLE: dict[BridgeAction, HandlerFn] = {
    BridgeAction.INSPECT_ENVIRONMENT: handle_inspect_environment,
    BridgeAction.MANAGE_SESSION: handle_manage_session,
    BridgeAction.LIST_OPEN_DOCUMENTS: handle_list_open_documents,
    BridgeAction.CREATE_DOCUMENT: handle_create_document,
    BridgeAction.OPEN_DOCUMENT: handle_open_document,
    BridgeAction.SAVE_DOCUMENT: handle_save_document,
    BridgeAction.CLOSE_DOCUMENT: handle_close_document,
    BridgeAction.INSPECT_MODEL: handle_inspect_model,
    BridgeAction.GET_PARAMETERS: handle_get_parameters,
    BridgeAction.GET_IPROPERTIES: handle_get_iproperties,
    BridgeAction.GET_MASS_PROPERTIES: handle_get_mass_properties,
    BridgeAction.GET_ASSEMBLY_BOM: handle_get_assembly_bom,
    BridgeAction.UPDATE_PARAMETERS: handle_update_parameters,
    BridgeAction.UPDATE_IPROPERTIES: handle_update_iproperties,
    BridgeAction.CREATE_PART_FEATURE: handle_create_part_feature,
    BridgeAction.RUN_ILOGIC_RULE: handle_run_ilogic_rule,
    BridgeAction.EXPORT_CAD: handle_export_cad,
    BridgeAction.RENDER_VIEWPORT: handle_render_viewport,
    **_SKETCH_HANDLERS,
    **_MODELING_HANDLERS,
    **_ASSEMBLY_HANDLERS,
    **_DRAWING_HANDLERS,
    **_SHEETMETAL_HANDLERS,
    **_AUTOMATION_HANDLERS,
}


def _write_response(resp: BridgeResponse) -> None:
    frame = encode_frame(resp)
    sys.stdout.buffer.write(frame)
    sys.stdout.buffer.flush()


def _dispatch_request(ctx: WorkerContext, manager: InventorSessionManager, req: BridgeRequest) -> tuple[BridgeResponse, bool]:
    """Execute one ``BridgeRequest`` and return ``(BridgeResponse, should_exit)``."""
    action = req.action
    if action == BridgeAction.PING:
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=True,
                data={"pong": True, "worker_status": ctx.worker_status_dict()},
            ),
            False,
        )

    if action == BridgeAction.SHUTDOWN:
        status = manager.close_worker()
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=True,
                data={"shutdown": True, "worker_status": status},
            ),
            True,
        )

    handler = _ACTION_TABLE.get(action)
    if handler is None:
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=False,
                error=BridgeErrorInfo(
                    code=ErrorCode.INVALID_PARAMETER.value,
                    message=f"Unknown BridgeAction '{action}'.",
                ),
            ),
            False,
        )

    try:
        data = handler(ctx, req.params)
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=True,
                data=data,
            ),
            False,
        )
    except InventorHandlerError as exc:
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=False,
                error=exc.to_bridge_error(),
            ),
            False,
        )
    except pywintypes.com_error as exc:
        hr, msg = format_com_error(exc)
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=False,
                error=BridgeErrorInfo(
                    code=ErrorCode.COM_ERROR.value,
                    message=f"Inventor COM error during '{action.value}': {msg}",
                    details={"action": action.value, "hresult": hr, "com_message": msg},
                ),
            ),
            False,
        )
    except Exception as exc:
        return (
            BridgeResponse(
                request_id=req.request_id,
                ok=False,
                error=BridgeErrorInfo(
                    code=ErrorCode.COM_ERROR.value,
                    message=f"Unhandled error during '{action.value}': {exc}",
                    details={"action": action.value, "exception_type": type(exc).__name__},
                ),
            ),
            False,
        )


def main() -> int:
    """STA COM worker main loop."""
    pythoncom.CoInitialize()
    settings = load_settings()
    ctx = WorkerContext(settings=settings)
    manager = InventorSessionManager(ctx)
    _log(f"Inventor COM STA worker started (mode={ctx.mode}).")

    try:
        while True:
            try:
                raw_line = sys.stdin.buffer.readline()
            except (BrokenPipeError, OSError):
                _log("stdin pipe closed; executing parent-death teardown.")
                break

            if not raw_line:
                # EOF on stdin -> parent exited or died; clean up immediately
                _log("stdin EOF received; executing clean teardown.")
                break

            if not raw_line.strip():
                continue

            req_id = "unknown"
            try:
                payload = decode_frame(raw_line)
                req_id = str(payload.get("request_id", "unknown"))
                req = BridgeRequest.model_validate(payload)
            except Exception as exc:
                _write_response(
                    BridgeResponse(
                        request_id=req_id,
                        ok=False,
                        error=BridgeErrorInfo(
                            code=ErrorCode.INVALID_PARAMETER.value,
                            message=f"Invalid IPC request frame: {exc}",
                        ),
                    )
                )
                continue

            resp, should_exit = _dispatch_request(ctx, manager, req)
            _write_response(resp)
            if should_exit:
                break
    finally:
        with contextlib.suppress(Exception):
            manager.close_worker()
        with contextlib.suppress(Exception):
            pythoncom.CoUninitialize()
        _log("Inventor COM STA worker exited cleanly.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
