"""Async subprocess supervisor and IPC client for the Inventor COM STA worker."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from typing import Any

from inventor_mcp.bridge.protocol import (
    BridgeAction,
    BridgeRequest,
    BridgeResponse,
    decode_frame,
    encode_frame,
)
from inventor_mcp.config import Settings, load_settings
from inventor_mcp.schemas import ErrorCode, make_error_result


class BridgeError(Exception):
    """Structured error raised when a COM bridge operation fails or times out."""

    def __init__(
        self,
        code: ErrorCode | str,
        message: str,
        details: dict[str, Any] | None = None,
        recovery_hint: str | None = None,
    ) -> None:
        super().__init__(message)
        try:
            self.code = code if isinstance(code, ErrorCode) else ErrorCode(str(code))
        except ValueError:
            self.code = ErrorCode.COM_ERROR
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


def _kill_pid_windows(pid: int) -> None:
    """Force-terminate an owned OS process ID without raising on already-exited PIDs."""
    if pid <= 0:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/F"],
                capture_output=True,
                check=False,
                timeout=5,
            )
        else:  # pragma: no cover
            import signal

            os.kill(pid, signal.SIGKILL)
    except Exception:
        pass


class BridgeClient:
    """Async supervisor managing a persistent single-threaded COM STA worker subprocess."""

    def __init__(
        self,
        settings: Settings | None = None,
        worker_module: str = "inventor_mcp.bridge.worker",
    ) -> None:
        self._settings = settings or load_settings()
        self._worker_module = worker_module
        self._lock = asyncio.Lock()
        self._proc: asyncio.subprocess.Process | None = None
        self._stderr_task: asyncio.Task[None] | None = None

        self._inventor_ready: bool = False
        self._owned_process: bool = False
        self._inventor_pid: int | None = None
        self._active_mode: str = self._settings.mode

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def inventor_ready(self) -> bool:
        return self._inventor_ready

    @property
    def owned_process(self) -> bool:
        return self._owned_process

    @property
    def inventor_pid(self) -> int | None:
        return self._inventor_pid

    @property
    def is_worker_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def set_owned_inventor_pid(self, pid: int | None, owned: bool) -> None:
        """Update tracked Inventor PID ownership (used by status/handshake synchronization)."""
        self._inventor_pid = pid
        self._owned_process = bool(owned and pid)

    async def _pump_stderr(self, stream: asyncio.StreamReader) -> None:
        """Forward worker stderr strictly to parent ``sys.stderr`` (never ``sys.stdout``)."""
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                text = line.decode("utf-8", errors="replace")
                try:
                    sys.stderr.write(f"[inventor-worker] {text}")
                    sys.stderr.flush()
                except Exception:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _spawn_worker(self) -> asyncio.subprocess.Process:
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-u",
            "-m",
            self._worker_module,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            limit=16 * 1024 * 1024,
        )
        self._proc = proc
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._pump_stderr(proc.stderr))
        return proc

    async def _ensure_worker(self) -> asyncio.subprocess.Process:
        if self._proc is not None and self._proc.returncode is None:
            return self._proc
        await self._cleanup_dead_handles()
        return await self._spawn_worker()

    async def _cleanup_dead_handles(self) -> None:
        if self._stderr_task is not None:
            if not self._stderr_task.done():
                self._stderr_task.cancel()
            try:
                await self._stderr_task
            except (asyncio.CancelledError, Exception):
                pass
            self._stderr_task = None
        self._proc = None

    async def _force_kill_worker(self) -> None:
        proc = self._proc
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5.0)
            except Exception:
                pass

        if self._owned_process and self._inventor_pid is not None:
            _kill_pid_windows(self._inventor_pid)

        self._inventor_ready = False
        self._owned_process = False
        self._inventor_pid = None
        await self._cleanup_dead_handles()

    def _compute_deadline(
        self,
        action: BridgeAction,
        params: dict[str, Any],
        timeout_s: float | None,
        heavy: bool,
    ) -> float:
        base_timeout = (
            timeout_s
            if timeout_s is not None
            else (self._settings.heavy_timeout_s if heavy else self._settings.op_timeout_s)
        )
        is_no_launch = action in (BridgeAction.PING, BridgeAction.SHUTDOWN) or (
            action == BridgeAction.INSPECT_ENVIRONMENT
            and not params.get("launch_if_needed", False)
        ) or (
            action == BridgeAction.MANAGE_SESSION
            and params.get("action") in ("status", "close_worker")
        )
        is_connect = action == BridgeAction.MANAGE_SESSION and params.get("action") == "connect"
        is_mode_switch = is_connect and params.get("mode") and params.get("mode") != self._active_mode

        if (not self._inventor_ready and not is_no_launch) or (is_connect and (not self._inventor_ready or is_mode_switch)):
            return self._settings.startup_timeout_s + base_timeout
        return base_timeout

    def _update_state_from_response(
        self,
        action: BridgeAction,
        params: dict[str, Any],
        data: dict[str, Any],
    ) -> None:
        worker_status = data.get("worker_status")
        if isinstance(worker_status, dict):
            self._inventor_ready = worker_status.get("status") == "ready"
            self._owned_process = bool(worker_status.get("owned_process", False))
            pid_val = worker_status.get("pid")
            self._inventor_pid = int(pid_val) if pid_val is not None else None
            if worker_status.get("mode"):
                self._active_mode = str(worker_status["mode"])
            return

        if action == BridgeAction.MANAGE_SESSION and params.get("action") == "close_worker":
            self._inventor_ready = False
            self._owned_process = False
            self._inventor_pid = None
        elif action not in (
            BridgeAction.PING,
            BridgeAction.SHUTDOWN,
            BridgeAction.INSPECT_ENVIRONMENT,
        ):
            self._inventor_ready = True

    async def _roundtrip(
        self,
        proc: asyncio.subprocess.Process,
        req: BridgeRequest,
    ) -> BridgeResponse:
        if proc.stdin is None or proc.stdout is None:
            raise BridgeError(
                code=ErrorCode.INVENTOR_UNAVAILABLE,
                message="COM worker stdin/stdout pipes are unavailable.",
            )

        frame = encode_frame(req)
        proc.stdin.write(frame)
        await proc.stdin.drain()

        raw_line = await proc.stdout.readline()
        if not raw_line:
            rc = await proc.wait()
            raise BridgeError(
                code=ErrorCode.INVENTOR_UNAVAILABLE,
                message=f"COM worker exited unexpectedly before responding (exit code {rc}).",
                details={"exit_code": rc, "action": req.action.value},
            )

        decoded = decode_frame(raw_line)
        resp = BridgeResponse.model_validate(decoded)
        if resp.request_id != req.request_id:
            raise BridgeError(
                code=ErrorCode.COM_ERROR,
                message=(
                    f"IPC request_id mismatch: expected {req.request_id}, got {resp.request_id}."
                ),
            )
        return resp

    async def call(
        self,
        action: BridgeAction | str,
        params: dict[str, Any] | None = None,
        *,
        timeout_s: float | None = None,
        heavy: bool = False,
    ) -> dict[str, Any]:
        """Serialize and dispatch an action to the persistent COM STA worker."""
        bridge_action = action if isinstance(action, BridgeAction) else BridgeAction(str(action))
        payload_params = dict(params or {})
        req = BridgeRequest(action=bridge_action, params=payload_params)

        async with self._lock:
            deadline = self._compute_deadline(bridge_action, payload_params, timeout_s, heavy)
            proc = await self._ensure_worker()

            try:
                resp = await asyncio.wait_for(self._roundtrip(proc, req), timeout=deadline)
            except TimeoutError as exc:
                await self._force_kill_worker()
                raise BridgeError(
                    code=ErrorCode.TIMEOUT_EXCEEDED,
                    message=(
                        f"Inventor COM operation '{bridge_action.value}' exceeded {deadline:.1f}s "
                        "watchdog deadline; worker was terminated and will respawn on next call."
                    ),
                    details={"action": bridge_action.value, "timeout_s": deadline},
                ) from exc
            except BridgeError:
                if self._proc is not None and self._proc.returncode is not None:
                    self._inventor_ready = False
                    self._owned_process = False
                    self._inventor_pid = None
                    await self._cleanup_dead_handles()
                raise
            except Exception as exc:
                await self._force_kill_worker()
                raise BridgeError(
                    code=ErrorCode.COM_ERROR,
                    message=f"Unexpected IPC failure during '{bridge_action.value}': {exc}",
                    details={"action": bridge_action.value},
                ) from exc

            if not resp.ok:
                err = resp.error
                if err is None:
                    raise BridgeError(
                        code=ErrorCode.COM_ERROR,
                        message=f"COM worker returned failure for '{bridge_action.value}' without details.",
                    )
                raise BridgeError(
                    code=err.code,
                    message=err.message,
                    details=err.details,
                    recovery_hint=err.recovery_hint,
                )

            self._update_state_from_response(bridge_action, payload_params, resp.data)
            return resp.data

    async def close(self) -> None:
        """Gracefully shut down the COM worker and any worker-owned Inventor process."""
        async with self._lock:
            proc = self._proc
            if proc is None:
                await self._cleanup_dead_handles()
                return

            if proc.returncode is None:
                try:
                    req = BridgeRequest(action=BridgeAction.SHUTDOWN, params={})
                    await asyncio.wait_for(self._roundtrip(proc, req), timeout=15.0)
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except Exception:
                    await self._force_kill_worker()
                    return

            self._inventor_ready = False
            self._owned_process = False
            self._inventor_pid = None
            await self._cleanup_dead_handles()
