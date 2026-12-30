"""Fast pure-Python unit tests for safety guardrails, schemas, IPC framing, and probing."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from filelock import FileLock

from inventor_mcp.bridge import worker as bridge_worker
from inventor_mcp.bridge.handlers import InventorHandlerError, WorkerContext, parse_length_cm
from inventor_mcp.bridge.handlers.session import handle_save_document
from inventor_mcp.bridge.protocol import (
    BridgeAction,
    BridgeErrorInfo,
    BridgeRequest,
    BridgeResponse,
    decode_frame,
    encode_frame,
)
from inventor_mcp.config import (
    DEFAULT_TEMPLATES_ROOT,
    TRANSLATOR_ADDINS,
    Settings,
    load_settings,
    probe_local_installation,
)
from inventor_mcp.safety import (
    CowStrategy,
    SafetyError,
    attach_session_lock,
    compute_sha256,
    normalize_and_validate_path,
    resolve_cow_plan,
    target_file_lock,
)
from inventor_mcp.schemas import (
    CreatePartFeatureInput,
    ErrorCode,
    ParameterUpdate,
    UpdateParametersInput,
    make_error_result,
)


class TestCowTruthTableAndSha256:
    """Validate SPEC.md §3.3 #4 Copy-on-Write truth table and SHA-256 helpers."""

    def test_file_path_same_as_output_path_raises_cow_violation(self, tmp_path: Path) -> None:
        src = tmp_path / "base.ipt"
        with pytest.raises(SafetyError) as exc_info:
            resolve_cow_plan(
                file_path=str(src),
                doc_name=None,
                output_path=str(tmp_path / "." / "BASE.ipt"),
                in_place=False,
                allowed_roots=[tmp_path],
            )
        assert exc_info.value.code == ErrorCode.COW_VIOLATION

    def test_file_path_without_output_or_in_place_raises_cow_violation(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / "base.ipt"
        with pytest.raises(SafetyError) as exc_info:
            resolve_cow_plan(
                file_path=str(src),
                doc_name=None,
                output_path=None,
                in_place=False,
                allowed_roots=[tmp_path],
            )
        assert exc_info.value.code == ErrorCode.COW_VIOLATION

    def test_file_path_with_distinct_output_path_returns_cow_plan(self, tmp_path: Path) -> None:
        src = tmp_path / "base.ipt"
        dst = tmp_path / "out" / "modified.ipt"
        plan = resolve_cow_plan(
            file_path=str(src),
            doc_name=None,
            output_path=str(dst),
            in_place=False,
            allowed_roots=[tmp_path],
        )
        assert plan.strategy == CowStrategy.COPY_ON_WRITE_FROM_FILE
        assert plan.source_path == src.resolve()
        assert plan.target_path == dst.resolve()
        assert plan.save_to_disk is True
        assert plan.in_place is False

    def test_file_path_with_in_place_true_returns_in_place_plan(self, tmp_path: Path) -> None:
        src = tmp_path / "working.ipt"
        plan = resolve_cow_plan(
            file_path=str(src),
            doc_name=None,
            output_path=None,
            in_place=True,
            allowed_roots=[tmp_path],
        )
        assert plan.strategy == CowStrategy.IN_PLACE_FILE
        assert plan.source_path == src.resolve()
        assert plan.target_path == src.resolve()
        assert plan.save_to_disk is True
        assert plan.in_place is True

    def test_open_doc_cow_and_in_memory_cases(self, tmp_path: Path) -> None:
        open_file = tmp_path / "open.ipt"
        dst_file = tmp_path / "copy.ipt"

        # Open doc + distinct output_path -> CoW from open doc
        plan_cow = resolve_cow_plan(
            file_path=None,
            doc_name="open.ipt",
            output_path=str(dst_file),
            in_place=False,
            open_doc_full_path=str(open_file),
            allowed_roots=[tmp_path],
        )
        assert plan_cow.strategy == CowStrategy.COPY_ON_WRITE_FROM_OPEN_DOC
        assert plan_cow.save_to_disk is True
        assert plan_cow.in_place is False

        # Open doc + output_path matching open_doc_full_path -> COW_VIOLATION
        with pytest.raises(SafetyError) as same_err:
            resolve_cow_plan(
                file_path=None,
                doc_name="open.ipt",
                output_path=str(open_file),
                in_place=False,
                open_doc_full_path=str(open_file),
                allowed_roots=[tmp_path],
            )
        assert same_err.value.code == ErrorCode.COW_VIOLATION

        # Unsaved open doc + in_place=True without output_path -> COW_VIOLATION
        with pytest.raises(SafetyError) as unsaved_err:
            resolve_cow_plan(
                file_path=None,
                doc_name="Part1",
                output_path=None,
                in_place=True,
                open_doc_full_path="",
            )
        assert unsaved_err.value.code == ErrorCode.COW_VIOLATION

        # Saved open doc + in_place=True -> IN_PLACE_OPEN_DOC
        plan_in_place = resolve_cow_plan(
            file_path=None,
            doc_name="open.ipt",
            output_path=None,
            in_place=True,
            open_doc_full_path=str(open_file),
        )
        assert plan_in_place.strategy == CowStrategy.IN_PLACE_OPEN_DOC
        assert plan_in_place.save_to_disk is True

        # Open doc + output_path=None + in_place=False -> IN_MEMORY_ONLY
        plan_mem = resolve_cow_plan(
            file_path=None,
            doc_name="Part1",
            output_path=None,
            in_place=False,
        )
        assert plan_mem.strategy == CowStrategy.IN_MEMORY_ONLY
        assert plan_mem.save_to_disk is False

    def test_compute_sha256_matches_hashlib_and_detects_mutation(self, tmp_path: Path) -> None:
        target = tmp_path / "artifact.bin"
        payload = b"inventor-2025-cad-payload-" * 50000  # >1MB exercises chunked hashing
        target.write_bytes(payload)

        expected = hashlib.sha256(payload).hexdigest()
        assert compute_sha256(target) == expected

        target.write_bytes(payload + b"!")
        assert compute_sha256(target) != expected


class TestPathSecurity:
    """Validate path normalization, null-byte rejection, allowlists, and template exemptions."""

    @pytest.mark.parametrize("bad_path", ["", "   ", "C:\\temp\\bad\x00file.ipt", "\x00"])
    def test_rejects_empty_or_null_byte_paths(self, bad_path: str) -> None:
        with pytest.raises(SafetyError) as exc_info:
            normalize_and_validate_path(bad_path)
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    def test_allowed_roots_enforced_and_outside_blocked(self, tmp_path: Path) -> None:
        workspace = tmp_path / "allowed_ws"
        workspace.mkdir()
        outside = tmp_path / "outside" / "secret.ipt"

        inside_resolved = normalize_and_validate_path(
            str(workspace / "sub" / "part.ipt"),
            allowed_roots=[workspace],
        )
        assert inside_resolved == (workspace / "sub" / "part.ipt").resolve()

        with pytest.raises(SafetyError) as exc_info:
            normalize_and_validate_path(str(outside), allowed_roots=[workspace])
        assert exc_info.value.code == ErrorCode.PATH_OUTSIDE_ALLOWED_ROOTS
        assert "allowed_roots" in exc_info.value.details

    def test_templates_path_exempt_even_outside_allowed_roots(self, tmp_path: Path) -> None:
        workspace = tmp_path / "allowed_ws"
        workspace.mkdir()
        templates_root = DEFAULT_TEMPLATES_ROOT / "zh-CN"
        template_file = templates_root / "Metric" / "Standard (mm).ipt"

        resolved = normalize_and_validate_path(
            str(template_file),
            allowed_roots=[workspace],
            exempt_roots=[templates_root],
        )
        assert resolved == template_file.resolve(strict=False)


class TestFileLocks:
    """Validate cross-process/cross-handle FileLock acquisition and timeout mapping."""

    def test_target_file_lock_and_attach_session_lock_timeout(self, tmp_path: Path) -> None:
        lock_dir = tmp_path / "locks"
        target = tmp_path / "零件_测试.ipt"

        # Acquire target lock via context manager and verify a contending lock times out
        with target_file_lock(target, lock_dir=lock_dir, timeout=2.0) as lock_file:
            assert lock_file.exists()
            with pytest.raises(SafetyError) as exc_info:
                with target_file_lock(target, lock_dir=lock_dir, timeout=0.15):
                    pass
            assert exc_info.value.code == ErrorCode.TIMEOUT_EXCEEDED
            assert "lock" in exc_info.value.recovery_hint.lower()

        # Lock is released after context exits; re-acquisition succeeds
        with target_file_lock(target, lock_dir=lock_dir, timeout=1.0):
            pass

        # Verify attach_session_lock contention across threads
        held = threading.Event()
        release = threading.Event()

        def hold_session_lock() -> None:
            with attach_session_lock(lock_dir=lock_dir, timeout=2.0):
                held.set()
                release.wait(timeout=5.0)

        t = threading.Thread(target=hold_session_lock, daemon=True)
        t.start()
        assert held.wait(timeout=2.0)
        try:
            with pytest.raises(SafetyError) as sess_err:
                with attach_session_lock(lock_dir=lock_dir, timeout=0.15):
                    pass
            assert sess_err.value.code == ErrorCode.TIMEOUT_EXCEEDED
        finally:
            release.set()
            t.join(timeout=2.0)
            # Small yield on Windows before temp cleanup
            time.sleep(0.02)
        assert not FileLock(str(lock_dir / "attach_session.lock")).is_locked


class TestBase64IpcFraming:
    """Validate Base64 JSON-line IPC framing with Unicode, emojis, and unit expressions."""

    def test_roundtrip_chinese_emoji_and_unit_expressions(self) -> None:
        req = BridgeRequest(
            action=BridgeAction.UPDATE_PARAMETERS,
            params={
                "file_path": r"D:\工作区\🚀_项目\零件_测试.ipt",
                "updates": [
                    {"name": "d0", "expression": "50 mm * 2", "comment": "底座长度 (mm)"},
                    {"name": "angle", "expression": "45 deg + 15 deg"},
                ],
            },
        )
        frame = encode_frame(req)
        assert frame.endswith(b"\n")
        assert frame.count(b"\n") == 1
        # Pure ASCII base64 line on the pipe regardless of system ANSI codepage
        frame.decode("ascii")

        decoded = decode_frame(frame)
        parsed = BridgeRequest.model_validate(decoded)
        assert parsed.request_id == req.request_id
        assert parsed.action == BridgeAction.UPDATE_PARAMETERS
        assert parsed.params["file_path"] == r"D:\工作区\🚀_项目\零件_测试.ipt"
        assert parsed.params["updates"][0]["expression"] == "50 mm * 2"
        assert parsed.params["updates"][0]["comment"] == "底座长度 (mm)"

    def test_response_roundtrip_and_malformed_frames(self) -> None:
        resp = BridgeResponse(
            request_id="abc123",
            ok=False,
            error=BridgeErrorInfo(
                code=ErrorCode.INVALID_PARAMETER,
                message="无法解析表达式: ???",
                details={"expression": "???"},
                recovery_hint="Use '50 mm'",
            ),
        )
        frame = encode_frame(resp)
        decoded = BridgeResponse.model_validate(decode_frame(frame))
        assert decoded.ok is False
        assert decoded.error is not None
        assert decoded.error.code == ErrorCode.INVALID_PARAMETER
        assert "无法解析表达式" in decoded.error.message

        for bad_frame in (b"", b"   \n", b"not-valid-base64!!!\n", b"W10=\n"):  # W10= is JSON `[]`
            with pytest.raises(ValueError):
                decode_frame(bad_frame)


class TestErrorTaxonomyAndSchemas:
    """Validate structured MCP CallToolResult errors across all 12 ErrorCode values."""

    @pytest.mark.parametrize("code", list(ErrorCode))
    def test_make_error_result_for_all_12_error_codes(self, code: ErrorCode) -> None:
        res = make_error_result(
            code=code,
            message=f"Simulated failure for {code.value}",
            details={"key": "零件"},
        )
        assert res.is_error is True
        assert isinstance(res.structured_content, dict)
        assert res.structured_content["status"] == "ERROR"
        assert res.structured_content["code"] == code.value
        assert res.structured_content["details"] == {"key": "零件"}
        assert res.structured_content["recovery_hint"]

        assert len(res.content) == 1
        text_payload = json.loads(res.content[0].text)
        assert text_payload == res.structured_content

    def test_input_schema_validation_rejects_bad_inputs(self) -> None:
        # Empty updates list rejected
        with pytest.raises(Exception):
            UpdateParametersInput(updates=[])

        # Extra unknown field rejected by ConfigDict(extra="forbid")
        with pytest.raises(Exception):
            ParameterUpdate(name="d0", expression="10 mm", unexpected_field=123)  # type: ignore[call-arg]

        # Unsupported operation rejected
        with pytest.raises(Exception):
            CreatePartFeatureInput(operation="loft_magic", params={})  # type: ignore[arg-type]


class TestLocalProbeAndSettings:
    """Validate non-COM local Inventor 2025 probing and environment settings loading."""

    def test_probe_local_installation_detects_inventor_2025(self) -> None:
        info = probe_local_installation(include_templates=True, include_translators=True)
        assert info["installed"] is True
        assert info["inventor_exe_exists"] is True
        assert info["version"]["major"] == 29
        assert info["version"]["display"] == "2025"
        assert info["locale"] == "zh-CN"

        templates = info["templates"]
        assert "part" in templates and Path(templates["part"]).is_file()
        assert "assembly" in templates and Path(templates["assembly"]).is_file()
        assert "drawing" in templates and Path(templates["drawing"]).is_file()

        client_ids = {t["client_id"].upper() for t in info["translators"]}
        for required_fmt in ("step", "stl", "pdf"):
            assert TRANSLATOR_ADDINS[required_fmt]["client_id"].upper() in client_ids

    def test_load_settings_parses_env_vars(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        root_a = tmp_path / "a"
        root_b = tmp_path / "b"
        lock_dir = tmp_path / "locks"
        monkeypatch.setenv("INVENTOR_MCP_MODE", "isolated")
        monkeypatch.setenv("INVENTOR_MCP_ALLOWED_ROOTS", f"{root_a};{root_b}")
        monkeypatch.setenv("INVENTOR_MCP_LOCK_DIR", str(lock_dir))
        monkeypatch.setenv("INVENTOR_MCP_STARTUP_TIMEOUT_S", "120")
        monkeypatch.setenv("INVENTOR_MCP_OP_TIMEOUT_S", "45")
        monkeypatch.setenv("INVENTOR_MCP_HEAVY_TIMEOUT_S", "240")

        settings = load_settings()
        assert settings.mode == "isolated"
        assert settings.allowed_roots == [root_a.resolve(), root_b.resolve()]
        assert settings.lock_dir == lock_dir.resolve()
        assert settings.startup_timeout_s == 120.0
        assert settings.op_timeout_s == 45.0
        assert settings.heavy_timeout_s == 240.0


class TestGate2Regressions:
    """Permanent regression tests for issues identified during Gate 2 audit."""

    @pytest.mark.parametrize(
        "bad_float",
        [float("nan"), float("inf"), float("-inf")],
    )
    def test_encode_frame_rejects_non_finite_floats(self, bad_float: float) -> None:
        with pytest.raises(ValueError):
            encode_frame({"x": bad_float})

    @pytest.mark.parametrize(
        "bad_val",
        [float("nan"), float("inf"), float("-inf"), "nan", "inf", "-inf", "NaN", "Infinity"],
    )
    def test_parse_length_cm_rejects_non_finite_values(self, bad_val: object) -> None:
        fake_uom = MagicMock()
        fake_uom.ConvertUnits.return_value = 1.0
        fake_uom.GetValueFromExpression.return_value = 1.0
        with pytest.raises(InventorHandlerError) as exc_info:
            parse_length_cm(fake_uom, bad_val, name="width")
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    @pytest.mark.parametrize("eval_result", [float("nan"), float("inf"), float("-inf")])
    def test_parse_length_cm_rejects_non_finite_uom_result(self, eval_result: float) -> None:
        fake_uom = MagicMock()
        fake_uom.GetValueFromExpression.return_value = eval_result
        with pytest.raises(InventorHandlerError) as exc_info:
            parse_length_cm(fake_uom, "10 mm", name="width")
        assert exc_info.value.code == ErrorCode.INVALID_PARAMETER

    def test_handle_save_document_enforces_read_only_cow_protection(
        self, tmp_path: Path
    ) -> None:
        src_file = tmp_path / "PartRO.ipt"
        src_file.write_bytes(b"dummy")
        case_variant_out = tmp_path / "partro.ipt"

        fake_doc = SimpleNamespace(
            InternalName="internal-ro-1",
            DisplayName="PartRO.ipt",
            FullFileName=str(src_file),
            SaveAs=MagicMock(),
            Save=MagicMock(),
        )
        fake_docs = SimpleNamespace(Count=1, Item=lambda idx: fake_doc)
        fake_app = SimpleNamespace(Documents=fake_docs, ActiveDocument=fake_doc)

        ctx = WorkerContext(
            settings=Settings(
                mode="isolated",
                allowed_roots=[tmp_path],
                lock_dir=tmp_path / "locks",
            )
        )
        ctx.app = fake_app
        ctx.ensure_app_fn = lambda **_: fake_app
        ctx.mark_read_only(fake_doc)

        # Case-insensitive matching output_path with save_copy_as=False must be rejected
        with pytest.raises(InventorHandlerError) as exc_info:
            handle_save_document(
                ctx,
                {
                    "file_path": str(src_file),
                    "output_path": str(case_variant_out),
                    "save_copy_as": False,
                },
            )
        assert exc_info.value.code == ErrorCode.COW_VIOLATION
        fake_doc.SaveAs.assert_not_called()

        # In-place save without output_path must also be rejected
        with pytest.raises(InventorHandlerError) as inplace_err:
            handle_save_document(ctx, {"doc_name": "PartRO.ipt"})
        assert inplace_err.value.code == ErrorCode.COW_VIOLATION
        fake_doc.Save.assert_not_called()

    @pytest.mark.parametrize("mode", ["isolated", "attach_or_launch"])
    def test_ensure_app_timed_out_cold_start_cleans_only_new_pid(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        mode: str,
    ) -> None:
        pre_pids = {1111}
        spawned_pid = 2222
        pid_calls = 0

        def fake_get_pids() -> set[int]:
            nonlocal pid_calls
            pid_calls += 1
            return set(pre_pids) if pid_calls == 1 else (pre_pids | {spawned_pid})

        terminated: list[int] = []
        fake_app = SimpleNamespace(MainFrameHWND=0, Quit=MagicMock())

        ticks = {"t": 0.0}

        def fake_monotonic() -> float:
            ticks["t"] += 2.0
            return ticks["t"]

        monkeypatch.setattr(bridge_worker, "get_inventor_pids", fake_get_pids)
        monkeypatch.setattr(
            bridge_worker,
            "is_pid_running",
            lambda pid: pid == spawned_pid,
        )
        monkeypatch.setattr(bridge_worker, "terminate_pid", lambda pid: terminated.append(pid))
        monkeypatch.setattr(
            bridge_worker,
            "time",
            SimpleNamespace(monotonic=fake_monotonic, sleep=lambda _s: None),
        )
        monkeypatch.setattr(
            bridge_worker,
            "_wait_until_ready",
            MagicMock(
                side_effect=InventorHandlerError(
                    ErrorCode.INVENTOR_UNAVAILABLE, "Simulated startup timeout"
                )
            ),
        )
        monkeypatch.setattr(
            bridge_worker.win32com.client,
            "GetActiveObject",
            MagicMock(side_effect=RuntimeError("No running Inventor")),
        )
        monkeypatch.setattr(
            bridge_worker.win32com.client,
            "DispatchEx",
            MagicMock(return_value=fake_app),
        )

        ctx = WorkerContext(
            settings=Settings(
                mode=mode,  # type: ignore[arg-type]
                startup_timeout_s=5.0,
                lock_dir=tmp_path / "locks",
            )
        )
        manager = bridge_worker.InventorSessionManager(ctx)

        with pytest.raises(InventorHandlerError) as exc_info:
            manager.ensure_app(mode=mode)  # type: ignore[arg-type]

        assert exc_info.value.code == ErrorCode.INVENTOR_UNAVAILABLE
        assert terminated == [spawned_pid]
        assert 1111 not in terminated

    def test_client_configs_and_readme_use_uv_no_project_without_no_sync(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        config_path = repo_root / "examples" / "mcp_client_configs.json"
        readme_path = repo_root / "README.md"

        raw_cfg = config_path.read_text(encoding="utf-8")
        parsed_cfg = json.loads(raw_cfg)
        assert isinstance(parsed_cfg, dict)
        assert "--no-sync" not in raw_cfg
        uv_args = parsed_cfg["uv_no_project_stdio"]["mcpServers"]["inventor-2025"]["args"]
        assert "--no-project" in uv_args

        readme_text = readme_path.read_text(encoding="utf-8")
        assert "--no-project" in readme_text
        assert "--no-sync" not in readme_text
