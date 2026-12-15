"""Phase 1 tests: unified control plane, CLI tool isolation, action-bound approvals, and security fixes."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path

from agy_desktop_operator.control import ControlPlaneServer, send_control_command
from agy_desktop_operator.models import WindowInfo
from agy_desktop_operator.policy import PolicyGate, compute_action_hash, detect_host_kind
from agy_desktop_operator.server import create_server


def _win(stable_id: str = "win-1", cls: str = "brave-browser", title: str = "Docs") -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address=f"0x{stable_id}",
        window_class=cls,
        initial_class=cls,
        title=title,
        pid=4242,
        workspace_id=1,
        x=0,
        y=0,
        width=1200,
        height=800,
        focused=True,
    )


def test_cli_host_disables_app_mutation_tools(tmp_path: Path) -> None:
    assert detect_host_kind("/home/user/.gemini/antigravity-cli/plugin_data/desktop-use") == "cli"
    assert detect_host_kind("/home/user/.gemini/antigravity/plugin_data/desktop-use") == "desktop"

    cli_srv = create_server(data_dir=tmp_path / "cli", host_kind="cli")
    desk_srv = create_server(data_dir=tmp_path / "desk", host_kind="desktop")

    cli_names = {t.name for t in asyncio.run(cli_srv.list_tools())}
    desk_names = {t.name for t in asyncio.run(desk_srv.list_tools())}

    assert not any(n.startswith("app_") for n in cli_names)
    assert "get_policy_summary" in cli_names
    assert "notify_user" in cli_names

    assert "app_set_policy" in desk_names
    assert "app_resolve_approval" in desk_names
    assert "app_emergency_stop" in desk_names


def test_action_bound_approval_prevents_replay_on_other_tool(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=1)
    w = _win()

    params_click = {"x": 500.0, "y": 500.0, "button": "left", "double": False}
    d1 = gate.evaluate("click", win=w, action_params=params_click, summary="Click OK")
    assert d1.needs_approval and d1.approval_id

    gate.resolve_approval(d1.approval_id, approved=True)

    # Attempt to spend the click approval on a completely different action/window must fail!
    bad = gate.evaluate(
        "launch_app",
        command="kitty",
        approval_id=d1.approval_id,
        action_params={"command": "kitty", "args": [], "mode": "watch"},
    )
    assert bad.allowed is False
    assert bad.reason.startswith("APPROVAL_MISMATCH")

    # Spending it on the exact matching click succeeds.
    good = gate.evaluate("click", win=w, approval_id=d1.approval_id, action_params=params_click)
    assert good.allowed is True
    assert good.reason == "approved_by_user"


def test_blocking_approval_wakes_via_control_socket_and_trust_app(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path, runtime_dir=tmp_path / "rt")
    gate.set_policy(freedom_level=1)
    srv = ControlPlaneServer(gate)
    srv.start()
    try:
        w = _win(stable_id="brave-7", cls="brave-browser")
        params = {"x": 100.0, "y": 200.0}
        d0 = gate.evaluate("click", win=w, action_params=params, summary="Click Search")
        assert d0.needs_approval and d0.approval_id
        ahash = compute_action_hash("click", w.stable_id, params)

        def _approve_soon() -> None:
            time.sleep(0.15)
            res = send_control_command(
                "trust_app",
                {"approval_id": d0.approval_id},
                data_dir=tmp_path,
                runtime_dir=tmp_path / "rt",
                notify=False,
            )
            assert res["ok"] is True

        t = threading.Thread(target=_approve_soon, daemon=True)
        t.start()
        t0 = time.monotonic()
        res_dec = gate.wait_for_approval(d0.approval_id, ahash, timeout_seconds=5.0)
        elapsed = time.monotonic() - t0
        t.join(timeout=2.0)

        assert res_dec.allowed is True
        assert res_dec.reason == "trusted_app_by_user"
        assert elapsed < 2.0
        # Trust App should promote Level 1 -> Level 2 and scope cleanly by window_class
        st = gate.refresh()
        assert st.freedom_level == 2
        assert "brave-browser" in st.scoped_windows
        assert "brave-7" not in st.scoped_windows
    finally:
        srv.stop()


def test_status_mirror_not_clobbered_by_set_policy(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path, runtime_dir=tmp_path / "rt")
    gate.mark_activity("capture_window", ttl_seconds=20.0, background_running=True, sway_pid=9999)

    # Policy change must preserve background_running, sway_pid, and active_tool!
    gate.set_policy(freedom_level=2)
    status = json.loads(gate.status_path.read_text(encoding="utf-8"))
    assert status["freedom_level"] == 2
    assert status["background_running"] is True
    assert status["sway_pid"] == 9999
    assert status["active_tool"] == "capture_window"


def test_level2_lifecycle_and_smart_hard_blocks(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=2, mode="watch", scoped_windows=["brave-browser"])

    # Level 2 Watch Mode allows background session lifecycle and scoped launch_app,
    # while requiring Level 1 approval for unscoped apps.
    assert gate.evaluate("start_background_session").allowed is True
    assert gate.evaluate("stop_background_session").allowed is True
    assert gate.evaluate("launch_app", command="brave-browser").allowed is True
    unscoped_launch = gate.evaluate("launch_app", command="easyeffects")
    assert unscoped_launch.allowed is False
    assert unscoped_launch.needs_approval is True

    # Prose mentioning sudo or rm in browser/editor must NOT be blocked
    browser = _win(cls="brave-browser", title="Notes")
    editor = _win(cls="codium", title="README.md")
    gate.set_policy(freedom_level=3)
    assert gate.evaluate("type_text", win=browser, text="Run sudo pacman or rm carefully").allowed is True
    assert gate.evaluate("type_text", win=editor, text="Never run rm -rf /").allowed is True

    # Terminal still hard-blocks sudo & rm & /usr/bin/sudo
    term = _win(cls="ghostty", title="zsh")
    assert gate.evaluate("type_text", win=term, text="/usr/bin/sudo pacman -Syu").hard_blocked is True
    assert gate.evaluate("type_text", win=term, text="find . -name '*.tmp' -delete").hard_blocked is True

    # File manager hard-blocks click on Delete/Trash element too
    fm = _win(cls="folio", title="Files")
    assert gate.evaluate("click", win=fm, element_name="Move to Trash").hard_blocked is True
    assert gate.evaluate("click", win=fm, element_name="Open Folder").allowed is True

    # read_clipboard defaults to Level 1 (blocked at Level 0, prompted at Level 1)
    gate.set_policy(freedom_level=0)
    assert gate.evaluate("read_clipboard").allowed is False
    gate.set_policy(freedom_level=1)
    assert gate.evaluate("read_clipboard").needs_approval is True
    gate.set_policy(freedom_level=0, read_clipboard_level=0)
    assert gate.evaluate("read_clipboard").allowed is True
