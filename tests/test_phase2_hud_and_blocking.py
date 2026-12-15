"""Phase 2 tests: blocking approvals through MCP tools, notify_user HUD banner, QML HUD safety & UI bundle."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from unittest.mock import patch

from agy_desktop_operator.control import send_control_command
from agy_desktop_operator.input.keyboard import KeyboardDriver
from agy_desktop_operator.server import create_server


def test_blocking_approval_through_mcp_tool_approve_and_deny(tmp_path: Path) -> None:
    srv = create_server(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "rt",
        host_kind="cli",
        start_control_socket=True,
        approval_timeout=4.0,
    )
    gate = srv._agy_gate  # type: ignore[attr-defined]
    gate.set_policy(freedom_level=1, read_clipboard_level=1)

    try:
        # 1. Approve flow via control.sock while MCP tool blocks
        def _approve_later() -> None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                st = gate.refresh()
                if st.pending_approval:
                    send_control_command(
                        "approve",
                        {"approval_id": st.pending_approval.approval_id},
                        data_dir=tmp_path / "data",
                        runtime_dir=tmp_path / "rt",
                        notify=False,
                    )
                    return
                time.sleep(0.05)

        t = threading.Thread(target=_approve_later, daemon=True)
        t.start()
        with patch.object(KeyboardDriver, "read_clipboard", return_value="mock-clip"):
            res = asyncio.run(srv.call_tool("read_clipboard", {}))
        t.join(timeout=2.0)
        payload = res.structured_content or json.loads(res.content[0].text)
        assert payload.get("ok") is True
        assert payload.get("text") == "mock-clip"

        # 2. Deny flow via control.sock
        def _deny_later() -> None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                st = gate.refresh()
                if st.pending_approval:
                    send_control_command(
                        "deny",
                        {"approval_id": st.pending_approval.approval_id},
                        data_dir=tmp_path / "data",
                        runtime_dir=tmp_path / "rt",
                        notify=False,
                    )
                    return
                time.sleep(0.05)

        t2 = threading.Thread(target=_deny_later, daemon=True)
        t2.start()
        res2 = asyncio.run(srv.call_tool("read_clipboard", {}))
        t2.join(timeout=2.0)
        payload2 = res2.structured_content or json.loads(res2.content[0].text)
        assert payload2.get("allowed") is False
        assert payload2.get("reason") == "DENIED_BY_USER"
    finally:
        srv._agy_cleanup()  # type: ignore[attr-defined]


def test_blocking_approval_timeout_fallback(tmp_path: Path) -> None:
    srv = create_server(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "rt",
        host_kind="cli",
        start_control_socket=False,
        approval_timeout=0.35,
    )
    gate = srv._agy_gate  # type: ignore[attr-defined]
    gate.set_policy(freedom_level=1, read_clipboard_level=1)
    try:
        res = asyncio.run(srv.call_tool("read_clipboard", {}))
        payload = res.structured_content or json.loads(res.content[0].text)
        assert payload.get("allowed") is False
        assert payload.get("reason") == "APPROVAL_TIMED_OUT"
        assert payload.get("needs_approval") is True
        assert payload.get("approval_id")
    finally:
        srv._agy_cleanup()  # type: ignore[attr-defined]


def test_notify_user_updates_hud_banner(tmp_path: Path) -> None:
    srv = create_server(data_dir=tmp_path / "data", runtime_dir=tmp_path / "rt")
    gate = srv._agy_gate  # type: ignore[attr-defined]
    try:
        res = asyncio.run(
            srv.call_tool(
                "notify_user",
                {"title": "CAPTCHA", "message": "Please solve CAPTCHA in Brave", "kind": "needs_input"},
            )
        )
        payload = res.structured_content or json.loads(res.content[0].text)
        assert payload["ok"] is True
        status = json.loads(gate.status_path.read_text(encoding="utf-8"))
        assert status["banner_kind"] == "needs_input"
        assert "CAPTCHA" in status["banner_text"]
    finally:
        srv._agy_cleanup()  # type: ignore[attr-defined]


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_hud_qml_v02_security_and_features() -> None:
    qml = (REPO_ROOT / "omarchy-plugin" / "edgseu.agy-desktop-status" / "BarWidget.qml").read_text(
        encoding="utf-8"
    )
    # Zero hardcoded home/repo paths
    assert "/home/" not in qml
    # Safe image path confinement & argv process invocation
    assert "function safeImageUrl(" in qml
    assert "function runCtl(" in qml
    # Approval controls, level switcher, mode switcher, takeover
    assert 'root.runCtl(["approve"' in qml
    assert 'root.runCtl(["trust-app"' in qml
    assert 'root.runCtl(["deny"' in qml
    assert 'root.runCtl(["level"' in qml
    assert "Style.duration(" in qml


def test_ui_bundle_has_v02_controls() -> None:
    html = (REPO_ROOT / "src" / "ui" / "dist" / "index.html").read_text(encoding="utf-8")
    assert "trust_app" in html
    assert "read_clipboard_level" in html
    assert "visibilityState" in html
