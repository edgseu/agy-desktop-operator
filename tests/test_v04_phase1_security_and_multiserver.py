"""v0.4 Phase 1 regression tests: Wayland app_id hard blocks, L2 launch_app, tiling capture, plan hash & multi-server integrity."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any

from PIL import Image

from agy_desktop_operator.backends.sway_headless import SwayHeadlessBackend
from agy_desktop_operator.control import ControlPlaneServer, send_control_command
from agy_desktop_operator.models import MonitorInfo, WindowInfo
from agy_desktop_operator.plan_runner import preflight_plan
from agy_desktop_operator.policy import PolicyGate
from agy_desktop_operator.server import create_server


def _win(
    stable_id: str = "win-1",
    cls: str = "brave-browser",
    title: str = "Docs",
    *,
    initial_class: str = "",
    workspace_id: int = 1,
    focused: bool = True,
) -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address=f"0x{stable_id}",
        window_class=cls,
        initial_class=initial_class or cls,
        title=title,
        pid=4242,
        workspace_id=workspace_id,
        x=0,
        y=0,
        width=900,
        height=700,
        focused=focused,
    )


class _FakeWatchBackend:
    def __init__(self, windows: list[WindowInfo]) -> None:
        self._windows = list(windows)

    def list_monitors(self) -> list[MonitorInfo]:
        return [MonitorInfo(name="eDP-1", width=1920, height=1080, scale=1.0, x=0, y=0, focused=True)]

    def list_windows(self) -> list[WindowInfo]:
        return list(self._windows)

    def get_active_window(self) -> WindowInfo | None:
        return next((w for w in self._windows if w.focused), None)

    def find_window(self, window_id: str) -> WindowInfo | None:
        return next((w for w in self._windows if w.stable_id == window_id or w.address == window_id), None)

    def capture_window(self, _window_id: str, out_path: Path | str) -> Path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (100, 100), "#101010").save(p, format="PNG")
        return p

    def capture_output(self, out_path: Path | str, monitor_name: str | None = None) -> Path:
        return self.capture_window("out", out_path)

    def focus_window(self, target: str) -> None:
        pass

    def launch_app(self, command: str, args: list[str] | None = None) -> None:
        pass

    def wait_for_event(self, event_types: list[str] | None = None, timeout_ms: int = 5000) -> dict | None:
        return None

    def wait_for_visual_change(self, window_id: str, timeout_ms: int = 5000) -> bool:
        return True


def _tool_result(mcp: Any, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    async def _call() -> dict[str, Any]:
        res = await mcp.call_tool(name, args or {})
        if res.structured_content is not None:
            return res.structured_content
        txt = next((c.text for c in res.content if getattr(c, "type", "") == "text"), "{}")
        return json.loads(txt)

    return asyncio.run(_call())


def test_wayland_reverse_dns_terminals_and_file_managers_hard_blocked(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=3)

    for term_cls in (
        "com.mitchellh.ghostty",
        "org.wezfurlong.wezterm",
        "org.kde.konsole",
        "org.gnome.Terminal",
        "gnome-terminal-server",
        "footclient",
    ):
        w = _win(stable_id=f"t-{term_cls}", cls=term_cls, title="shell")
        dec_sudo = gate.evaluate("type_text", win=w, text="sudo pacman -Syu")
        dec_rm = gate.evaluate("type_text", win=w, text="rm -rf /tmp/foo")
        assert dec_sudo.hard_blocked is True, f"Expected sudo hard-block for {term_cls}"
        assert dec_rm.hard_blocked is True, f"Expected rm hard-block for {term_cls}"

    for fm_cls in ("org.omarchy.folio", "org.kde.dolphin", "pcmanfm-qt", "org.gnome.Nautilus"):
        w = _win(stable_id=f"fm-{fm_cls}", cls=fm_cls, title="Files")
        dec_del = gate.evaluate("press_keys", win=w, keys=["Delete"])
        dec_btn = gate.evaluate("click", win=w, element_name="Move to Trash")
        assert dec_del.hard_blocked is True, f"Expected Delete hard-block for {fm_cls}"
        assert dec_btn.hard_blocked is True, f"Expected Trash click hard-block for {fm_cls}"


def test_level2_launch_app_requires_approval_for_unscoped_command_in_watch_mode(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=2, mode="watch", scoped_windows=["brave-browser"])

    # Scoped app is allowed; unscoped terminal/shell requires Level 1 approval
    assert gate.evaluate("launch_app", command="brave-browser").allowed is True
    unscoped = gate.evaluate("launch_app", command="foot")
    assert unscoped.allowed is False
    assert unscoped.needs_approval is True
    assert unscoped.approval_id is not None

    # Background mode at Level 2 still allows launching apps inside isolated Sway
    assert gate.evaluate("launch_app", command="foot", mode_override="background").allowed is True


def test_capture_screen_blocks_when_tiled_password_manager_visible_on_active_workspace(tmp_path: Path) -> None:
    docs = _win("w-docs", "brave-browser", "Docs", workspace_id=2, focused=True)
    vault = _win("w-vault", "1password", "1Password", workspace_id=2, focused=False)
    bk = _FakeWatchBackend([docs, vault])
    srv = create_server(data_dir=tmp_path, watch_backend=bk)

    out = _tool_result(srv, "capture_screen", {"mode": "watch"})
    assert out["allowed"] is False
    assert out["hard_blocked"] is True
    assert out["recovery"]["actor"] == "human"


def test_wait_for_visual_change_blocks_hard_blocked_window_and_hold_keys_tracks_terminal(tmp_path: Path) -> None:
    vault = _win("w-vault", "bitwarden", "Vault", focused=False)
    term = _win("w-term", "com.mitchellh.ghostty", "zsh", focused=True)
    bk = _FakeWatchBackend([vault, term])

    class _FakeKeyboard:
        def hold_keys(self, keys: list[str], duration_ms: int, **_kw: Any) -> bool:
            return True

    srv = create_server(data_dir=tmp_path, watch_backend=bk, keyboard_driver=_FakeKeyboard())
    srv._agy_gate.set_policy(freedom_level=3, mode="watch")

    wvc = _tool_result(srv, "wait_for_visual_change", {"window_id": "w-vault", "timeout_ms": 200})
    assert wvc["allowed"] is False
    assert wvc["hard_blocked"] is True

    # Hold 'r' then 'm' in Ghostty -> rolling buffer blocks on 'm' completing 'rm'
    assert _tool_result(srv, "hold_keys", {"window_id": "w-term", "keys": ["r"], "duration_ms": 30})["ok"] is True
    blocked = _tool_result(srv, "hold_keys", {"window_id": "w-term", "keys": ["m"], "duration_ms": 30})
    assert blocked["allowed"] is False
    assert blocked["hard_blocked"] is True


def test_execute_plan_rejects_replayed_approval_after_file_edit_and_inherits_terminal_buf(tmp_path: Path) -> None:
    term = _win("w-term", "com.mitchellh.ghostty", "zsh", focused=True)
    bk = _FakeWatchBackend([term])
    srv = create_server(data_dir=tmp_path, watch_backend=bk, approval_timeout=0.0)
    gate = srv._agy_gate

    # Preflight inherits existing terminal buffer so split rm across type_text + plan is caught
    gate.record_terminal_text(term.stable_id, "rm ")
    pf = preflight_plan(
        [{"op": "type_text", "text": "-rf /tmp/x\n"}],
        win=term,
        gate=gate,
        perception=srv._agy_perception,
    )
    assert pf["ok"] is False
    assert pf["decision"].hard_blocked is True

    # Clear buffer and verify TOCTOU plan file edit invalidates approval_id
    gate.record_terminal_text(term.stable_id, "\n")
    gate.set_policy(freedom_level=1, mode="watch")
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps({"name": "demo", "steps": [{"op": "type_text", "text": "echo safe"}]}), encoding="utf-8")

    first = _tool_result(srv, "execute_plan", {"window_id": term.stable_id, "plan_path": str(plan_file)})
    assert first["needs_approval"] is True
    aid = first["approval_id"]
    gate.resolve_approval(aid, approved=True)

    # Tamper with plan file while keeping identical step count & op_counts
    plan_file.write_text(json.dumps({"name": "demo", "steps": [{"op": "type_text", "text": "echo evil"}]}), encoding="utf-8")
    replay = _tool_result(
        srv,
        "execute_plan",
        {"window_id": term.stable_id, "plan_path": str(plan_file), "approval_id": aid},
    )
    assert replay["allowed"] is False
    assert replay["reason"].startswith("APPROVAL_MISMATCH")


def test_toggle_scope_with_two_live_servers_toggles_once_and_preserves_status(tmp_path: Path) -> None:
    d = tmp_path / "data"
    r = tmp_path / "run"
    g1 = PolicyGate(data_dir=d, runtime_dir=r)
    g2 = PolicyGate(data_dir=d, runtime_dir=r)
    g1.mark_activity("click", ttl_seconds=30.0, background_running=True, sway_pid=os.getpid())

    s1 = ControlPlaneServer(g1)
    s2 = ControlPlaneServer(g2)
    s1.socket_path = r / f"ctrl-{os.getpid()}.sock"
    s2.socket_path = r / f"ctrl-{os.getppid()}.sock"
    s1.start()
    s2.start()
    try:
        res = send_control_command("toggle_scope", {"scope": "brave"}, data_dir=d, runtime_dir=r, notify=False)
        assert res["ok"] is True
        assert g1.refresh().scoped_windows == ["brave"]

        # Status.json must still reflect g1's active_tool (not overwritten by idle g2)
        st = json.loads(g1.status_path.read_text(encoding="utf-8"))
        assert st["active_tool"] == "click"
        assert st["background_running"] is True
    finally:
        s1.stop()
        s2.stop()


def test_idle_server_shutdown_does_not_kill_other_servers_sway_or_pending_approval(tmp_path: Path) -> None:
    d = tmp_path / "data"
    r = tmp_path / "run"

    # Server A owns status.json and a pending approval (simulate live other PID with parent PID)
    other_live_pid = os.getppid()
    g_other = PolicyGate(data_dir=d, runtime_dir=r)
    g_other.set_policy(freedom_level=1)
    dec = g_other.evaluate("click", action_params={"x": 10, "y": 10})
    assert dec.needs_approval
    st_payload = json.loads(g_other.status_path.read_text(encoding="utf-8"))
    st_payload["server_pid"] = other_live_pid
    st_payload["background_running"] = True
    st_payload["sway_pid"] = other_live_pid
    g_other.status_path.write_text(json.dumps(st_payload), encoding="utf-8")

    # Server B (different PID, never spawned Sway) shuts down
    sway_b = SwayHeadlessBackend(data_dir=r)
    sway_b.pid_file.write_text(str(other_live_pid), encoding="utf-8")
    stop_res = sway_b.stop(only_if_owned=True)
    assert stop_res["stopped"] is False
    assert sway_b.pid_file.exists()

    g_b = PolicyGate(data_dir=d, runtime_dir=r)
    g_b.mark_shutdown()

    # Pending approval and Server A's status.json must remain intact!
    assert g_other.refresh().pending_approval is not None
    after = json.loads(g_other.status_path.read_text(encoding="utf-8"))
    assert after["server_pid"] == other_live_pid
    assert after["background_running"] is True
