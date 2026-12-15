"""v0.3.1 hardening & E2E MCP tests with FakeDisplayBackend."""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from agy_desktop_operator.backends.base import wait_for_visual_change_via_capture
from agy_desktop_operator.models import MonitorInfo, PolicyDecision, UIElement, WindowInfo
from agy_desktop_operator.perception import PerceptionEngine
from agy_desktop_operator.plan_runner import MAX_PLAN_FILE_BYTES, load_plan_file, preflight_plan
from agy_desktop_operator.policy import PolicyGate
from agy_desktop_operator.server import create_server


class FakeDisplayBackend:
    """Hermetic in-memory DisplayBackend for full E2E MCP tool testing."""

    def __init__(self, windows: list[WindowInfo] | None = None) -> None:
        self.windows: list[WindowInfo] = list(windows or [])
        self.monitors: list[MonitorInfo] = [
            MonitorInfo(name="FAKE-1", x=0, y=0, width=1920, height=1080, scale=1.0, focused=True)
        ]
        self.launched: list[tuple[str, list[str]]] = []
        self.frame_color: tuple[int, int, int] = (30, 40, 60)

    def list_monitors(self) -> list[MonitorInfo]:
        return list(self.monitors)

    def list_windows(self) -> list[WindowInfo]:
        return list(self.windows)

    def get_active_window(self) -> WindowInfo | None:
        for w in self.windows:
            if w.focused:
                return w
        return self.windows[0] if self.windows else None

    def find_window(self, window_id: str) -> WindowInfo | None:
        q = window_id.lower()
        for w in self.windows:
            if q in (w.stable_id.lower(), w.address.lower(), w.window_class.lower()):
                return w
        return None

    def focus_window(self, address: str) -> None:
        for w in self.windows:
            w.focused = w.address == address or w.stable_id == address

    def launch_app(self, command: str, args: list[str] | None = None) -> None:
        self.launched.append((command, list(args or [])))

    def capture_window(self, window_id: str, out_path: Path) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (320, 200), color=self.frame_color).save(out_path)
        return out_path

    def capture_output(self, out_path: Path, monitor_name: str | None = None) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (640, 360), color=self.frame_color).save(out_path)
        return out_path

    def wait_for_event(self, event_types: list[str] | None = None, timeout_ms: int = 5000) -> dict[str, Any] | None:
        return {"event": (event_types or ["focus"])[0], "data": "fake"}

    def wait_for_visual_change(self, window_id: str, timeout_ms: int = 5000, poll_ms: int = 50) -> bool:
        return wait_for_visual_change_via_capture(
            self.capture_window, window_id, timeout_ms=timeout_ms, poll_ms=poll_ms
        )


class FakePointerDriver:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def move(self, x: int, y: int, ew: int, eh: int, wayland_display: str | None = None) -> None:
        self.events.append(("move", x, y))

    def click(
        self, button: str, x: int, y: int, ew: int, eh: int, double: bool = False, wayland_display: str | None = None
    ) -> None:
        self.events.append(("click", button, x, y, double))

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        ew: int,
        eh: int,
        steps: int = 12,
        wayland_display: str | None = None,
    ) -> None:
        self.events.append(("drag", x1, y1, x2, y2))

    def scroll(
        self, dx: float, dy: float, x: int, y: int, ew: int, eh: int, wayland_display: str | None = None
    ) -> None:
        self.events.append(("scroll", dx, dy, x, y))

    def hold_mouse(
        self,
        button: str,
        x: int,
        y: int,
        ew: int,
        eh: int,
        duration_ms: int,
        wayland_display: str | None = None,
        stop_check: Any = None,
    ) -> bool:
        self.events.append(("hold_mouse", button, x, y, duration_ms))
        return True

    @contextmanager
    def open_batch(self, wayland_display: str | None = None):
        yield self


class FakeKeyboardDriver:
    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []

    def type_text(
        self, text: str, *, use_clipboard: bool = False, is_terminal: bool = False, wayland_display: str | None = None
    ) -> None:
        self.events.append(("type_text", text, is_terminal))

    def press_keys(self, keys: list[str], wayland_display: str | None = None) -> None:
        self.events.append(("press_keys", list(keys)))

    def hold_keys(
        self, keys: list[str], duration_ms: int, wayland_display: str | None = None, stop_check: Any = None
    ) -> bool:
        self.events.append(("hold_keys", list(keys), duration_ms))
        return True

    def read_clipboard(self, wayland_display: str | None = None) -> str:
        return "fake-clipboard"


def _parse_tool_result(res: Any) -> dict[str, Any]:
    if hasattr(res, "structured_content") and isinstance(res.structured_content, dict):
        return res.structured_content
    if hasattr(res, "content") and res.content:
        return json.loads(res.content[0].text)
    if isinstance(res, dict):
        return res
    raise AssertionError(f"Unexpected tool result: {res!r}")


def _make_server(tmp_path: Path, windows: list[WindowInfo]):
    bk = FakeDisplayBackend(windows)
    ptr = FakePointerDriver()
    kbd = FakeKeyboardDriver()
    srv = create_server(
        data_dir=tmp_path / "data",
        runtime_dir=tmp_path / "run",
        approval_timeout=0.0,
        watch_backend=bk,
        pointer_driver=ptr,
        keyboard_driver=kbd,
    )
    return srv, bk, ptr, kbd


def _win(
    stable_id: str,
    window_class: str,
    *,
    title: str = "Window",
    x: int = 0,
    y: int = 0,
    width: int = 800,
    height: int = 600,
    focused: bool = True,
    pid: int = 1000,
    workspace_id: int = 1,
) -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address=stable_id.split(":", 1)[-1],
        window_class=window_class,
        title=title,
        pid=pid,
        workspace_id=workspace_id,
        x=x,
        y=y,
        width=width,
        height=height,
        focused=focused,
    )


def test_e2e_mcp_tool_loop_with_fake_backend(tmp_path: Path) -> None:
    ff = _win("hypr:0xff", "firefox", title="Docs", x=100, y=100, width=1000, height=800, workspace_id=1, focused=True)
    bw = _win("hypr:0xbw", "Bitwarden", title="Vault", width=400, height=400, workspace_id=2, focused=False)
    srv, bk, ptr, kbd = _make_server(tmp_path, [ff, bw])
    srv._agy_gate.set_policy(freedom_level=2, mode="watch", scoped_windows=["firefox"])

    async def _run() -> None:
        # 1. list_windows filters out hard-blocked Bitwarden
        lw = _parse_tool_result(await srv.call_tool("list_windows", {}))
        wins = lw["result"] if isinstance(lw, dict) and "result" in lw else lw
        assert len(wins) == 1
        assert wins[0]["window_class"] == "firefox"

        # 2. capture_window produces PNG + observation_id
        cap = _parse_tool_result(await srv.call_tool("capture_window", {"window_id": "hypr:0xff", "som": False}))
        assert Path(cap["image_path"]).exists()
        assert cap["observation_id"].startswith("obs-")

        # 3. Seed an AT-SPI element in snapshot and verify strict observation_id rules
        el = UIElement(element_id=1, role="push button", name="Submit", norm_bbox=(400, 400, 600, 500))
        snap = srv._agy_perception.issue_observation(ff, elements=[el])

        missing = _parse_tool_result(await srv.call_tool("click", {"window_id": "hypr:0xff", "element_id": 1}))
        assert missing["ok"] is False
        assert missing["reason"] == "MISSING_OBSERVATION_ID"
        assert "reobserve" in missing["recovery"]["next_action"]

        ok_click = _parse_tool_result(
            await srv.call_tool(
                "click",
                {"window_id": "hypr:0xff", "element_id": 1, "observation_id": snap.observation_id},
            )
        )
        assert ok_click["ok"] is True
        assert ok_click["observation_id"] != snap.observation_id
        assert ptr.events[-1][0] == "click"

        # Reusing the consumed observation_id must fail with STALE_OBSERVATION
        stale = _parse_tool_result(
            await srv.call_tool(
                "click",
                {"window_id": "hypr:0xff", "element_id": 1, "observation_id": snap.observation_id},
            )
        )
        assert stale["ok"] is False
        assert stale["reason"] == "STALE_OBSERVATION"

        # 4. capture_screen succeeds
        scr = _parse_tool_result(await srv.call_tool("capture_screen", {}))
        assert Path(scr["image_path"]).exists()

        # 5. hold_keys with burst_frames creates a contact sheet
        hk = _parse_tool_result(
            await srv.call_tool(
                "hold_keys",
                {"window_id": "hypr:0xff", "keys": ["Shift"], "duration_ms": 60, "burst_frames": 2},
            )
        )
        assert hk["ok"] is True
        assert Path(hk["burst_sheet_path"]).exists()

        # 6. execute_steps delegates to PlanRunner inline and returns flattened result
        steps_res = _parse_tool_result(
            await srv.call_tool(
                "execute_steps",
                {
                    "window_id": "hypr:0xff",
                    "verify": "none",
                    "steps": [
                        {"op": "click", "x": 200, "y": 200},
                        {"op": "type_text", "text": "hello"},
                        {"op": "press_keys", "keys": ["Return"]},
                    ],
                },
            )
        )
        assert steps_res["ok"] is True
        assert steps_res["executed"] == 3
        assert steps_res["observation_id"].startswith("obs-")
        assert any(ev[0] == "type_text" and ev[1] == "hello" for ev in kbd.events)

    asyncio.run(_run())


def test_rolling_terminal_buffer_blocks_split_commands(tmp_path: Path) -> None:
    term = _win("hypr:0xterm", "Alacritty", title="bash", focused=True)
    srv, _, _, _ = _make_server(tmp_path, [term])
    srv._agy_gate.set_policy(freedom_level=3, mode="watch")

    async def _run() -> None:
        # Split "sudo rm -rf /tmp/x" across two type_text calls ("sud" is benign alone)
        r1 = _parse_tool_result(await srv.call_tool("type_text", {"window_id": "hypr:0xterm", "text": "sud"}))
        assert r1["ok"] is True

        r2 = _parse_tool_result(
            await srv.call_tool("type_text", {"window_id": "hypr:0xterm", "text": "o rm -rf /tmp/x"})
        )
        assert r2["allowed"] is False
        assert r2["hard_blocked"] is True

        # Pressing Return clears the rolling terminal buffer
        rc = _parse_tool_result(await srv.call_tool("press_keys", {"window_id": "hypr:0xterm", "keys": ["Return"]}))
        assert rc["ok"] is True

        r3 = _parse_tool_result(await srv.call_tool("type_text", {"window_id": "hypr:0xterm", "text": "echo safe"}))
        assert r3["ok"] is True

        # Pressing Return then typing "pkexec" one key at a time via press_keys must also block
        await srv.call_tool("press_keys", {"window_id": "hypr:0xterm", "keys": ["Return"]})
        for ch in ["p", "k", "e", "x", "e"]:
            res = _parse_tool_result(await srv.call_tool("press_keys", {"window_id": "hypr:0xterm", "keys": [ch]}))
            assert res["ok"] is True
        blocked = _parse_tool_result(await srv.call_tool("press_keys", {"window_id": "hypr:0xterm", "keys": ["c"]}))
        assert blocked["allowed"] is False
        assert blocked["hard_blocked"] is True

    asyncio.run(_run())

    # preflight_plan must also catch split commands across consecutive steps before step 0
    pf = preflight_plan(
        [
            {"op": "type_text", "text": "sud"},
            {"op": "type_text", "text": "o id"},
        ],
        win=term,
        gate=srv._agy_gate,
        perception=srv._agy_perception,
    )
    assert pf["ok"] is False
    assert pf["failed_step"] == 1
    assert pf["decision"].hard_blocked is True


def test_load_plan_file_rejects_oversized_file(tmp_path: Path) -> None:
    huge = tmp_path / "huge.json"
    huge.write_bytes(b" " * (MAX_PLAN_FILE_BYTES + 16))
    with pytest.raises(ValueError, match="Plan file too large"):
        load_plan_file(huge)


def test_atspi_inspect_ui_deadline_cutoff(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    win = _win("hypr:0xhung", "slowapp")
    pe = PerceptionEngine(captures_dir=tmp_path / "caps")
    monkeypatch.setattr(pe, "ensure_a11y_bus_enabled", lambda: None)

    class _SlowNode:
        def __init__(self, depth: int = 0) -> None:
            self._depth = depth

        def get_role_name(self) -> str:
            time.sleep(0.03)
            return "panel"

        def get_name(self) -> str:
            return f"node-{self._depth}"

        def get_state_set(self):
            return None

        def get_component_iface(self):
            return None

        def get_action_iface(self):
            return None

        def get_child_count(self) -> int:
            return 40 if self._depth == 0 else 0

        def get_child_at_index(self, _i: int):
            return _SlowNode(self._depth + 1)

    class _FakeAtspi:
        class StateType:
            VISIBLE = 1

        class CoordType:
            SCREEN = 0

    monkeypatch.setattr(pe, "_get_atspi_window_root", lambda _w: (_SlowNode(0), None, _FakeAtspi))

    t0 = time.monotonic()
    els = pe.inspect_ui(win, max_seconds=0.12)
    elapsed = time.monotonic() - t0
    assert els == []
    assert elapsed < 0.6
    assert pe.get_snapshot(win.stable_id) is not None


def test_mcp_ctx_omitted_from_schema_and_progress_heartbeats(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ff = _win("hypr:0xff", "firefox", focused=True)
    srv, _, _, _ = _make_server(tmp_path, [ff])

    async def _check_schema_and_hb() -> None:
        tools = await srv.list_tools()
        assert len(tools) >= 15
        for t in tools:
            props = (t.parameters or {}).get("properties", {})
            assert "ctx" not in props, f"Tool {t.name} leaked ctx into MCP schema!"

        # Verify evaluate_and_gate_async forwards heartbeat callbacks to ctx.report_progress
        rt = srv._agy_runtime
        rt.timeout_sec = 60.0
        rt.gate.set_policy(freedom_level=1, mode="watch")

        progress_calls: list[tuple[float, float, str]] = []

        class _FakeCtx:
            async def report_progress(self, progress: float, total: float | None = None, message: str | None = None):
                progress_calls.append((progress, total or 0.0, message or ""))

        def _fake_wait(*, approval_id: str, action_hash: str, timeout_seconds: float, on_heartbeat=None):
            if on_heartbeat:
                on_heartbeat(52.0)
                time.sleep(0.02)
            return PolicyDecision(allowed=True, reason="approved_by_user", approval_id=approval_id)

        monkeypatch.setattr(rt.gate, "wait_for_approval", _fake_wait)
        dec = await rt.evaluate_and_gate_async("focus_window", ctx=_FakeCtx(), win=ff, summary="Focus firefox")
        await asyncio.sleep(0.05)
        assert dec.allowed is True
        assert len(progress_calls) == 1
        prog, total, msg = progress_calls[0]
        assert prog == 8.0
        assert total == 60.0
        assert "52s left" in msg

    asyncio.run(_check_schema_and_hb())


def test_per_pid_control_socket_and_multi_server_status_preservation(tmp_path: Path) -> None:
    data_dir = tmp_path / "shared_data"
    runtime_dir = tmp_path / "shared_run"
    gate1 = PolicyGate(data_dir=data_dir, runtime_dir=runtime_dir)
    assert gate1.control_socket_path.name == f"ctrl-{os.getpid()}.sock"

    # Simulate another active MCP server process that owns a live background Sway session
    gate1.status_path.write_text(
        json.dumps(
            {
                "freedom_level": 2,
                "mode": "background",
                "background_running": True,
                "sway_pid": os.getpid(),  # guaranteed alive PID for os.kill(pid, 0)
                "server_pid": os.getpid() + 99999,
                "active_tool": "click",
                "active_until": time.time() + 30.0,
            }
        ),
        encoding="utf-8",
    )

    # An idle server refreshing status must preserve the other server's live background_running=True
    gate1.update_runtime(active_tool="", ttl_seconds=0.0)
    merged = json.loads(gate1.status_path.read_text(encoding="utf-8"))
    assert merged["background_running"] is True
    assert merged["sway_pid"] == os.getpid()
