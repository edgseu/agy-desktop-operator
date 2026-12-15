"""v0.4 Phase 2 regression tests: wl-vptr --batch hold_mouse, non-blocking event loop, task lock lifecycle, Sway env & clipboard."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

from PIL import Image

from agy_desktop_operator.backends.sway_headless import SwayHeadlessBackend
from agy_desktop_operator.input.guard import ActiveInputRegistry
from agy_desktop_operator.input.keyboard import KeyboardDriver
from agy_desktop_operator.input.pointer import PointerDriver
from agy_desktop_operator.models import MonitorInfo, WindowInfo
from agy_desktop_operator.server import create_server


def _win(stable_id: str = "w1", cls: str = "brave-browser", x: int = 0, y: int = 0, focused: bool = True) -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address=f"0x{stable_id}",
        window_class=cls,
        initial_class=cls,
        title="App",
        pid=4242,
        workspace_id=1,
        x=x,
        y=y,
        width=1000,
        height=700,
        focused=focused,
    )


class _FakeBackend:
    def __init__(self, win: WindowInfo) -> None:
        self.win = win

    def list_monitors(self) -> list[MonitorInfo]:
        return [MonitorInfo(name="eDP-1", width=1920, height=1080, scale=1.0, x=0, y=0, focused=True)]

    def list_windows(self) -> list[WindowInfo]:
        return [self.win]

    def get_active_window(self) -> WindowInfo | None:
        return self.win if self.win.focused else None

    def find_window(self, window_id: str) -> WindowInfo | None:
        return self.win if window_id in (self.win.stable_id, self.win.address) else None

    def capture_window(self, _wid: str, out_path: Path | str) -> Path:
        p = Path(out_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (120, 90), "#112233").save(p, format="PNG")
        return p

    def capture_output(self, out_path: Path | str, monitor_name: str | None = None) -> Path:
        return self.capture_window("out", out_path)

    def focus_window(self, _target: str) -> None:
        self.win.focused = True

    def launch_app(self, command: str, args: list[str] | None = None) -> None:
        pass

    def wait_for_event(self, event_types: list[str] | None = None, timeout_ms: int = 5000) -> dict | None:
        return None

    def wait_for_visual_change(self, window_id: str, timeout_ms: int = 5000, stop_check=None) -> bool:
        return False


def _tool_json(res: Any) -> dict[str, Any]:
    if res.structured_content is not None:
        return res.structured_content
    txt = next((c.text for c in res.content if getattr(c, "type", "") == "text"), "{}")
    return json.loads(txt)


def test_hold_mouse_uses_single_batch_session_and_releases_on_abort(tmp_path: Path) -> None:
    fake_bin = tmp_path / "wl-vptr"
    fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_bin.chmod(0o755)

    guard = ActiveInputRegistry(vptr_binary=fake_bin)
    ptr = PointerDriver(binary_path=fake_bin, guard=guard)

    written_lines: list[str] = []
    popen_calls: list[list[str]] = []

    class _FakeStdin:
        def write(self, s: str) -> int:
            written_lines.append(s.strip())
            return len(s)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeStdout:
        def readline(self) -> str:
            return "ok\n"

    def fake_popen(cmd, **_kw):
        popen_calls.append(cmd)
        proc = MagicMock()
        proc.pid = 77777
        proc.poll.return_value = None
        proc.stdin = _FakeStdin()
        proc.stdout = _FakeStdout()
        proc.wait.return_value = 0
        return proc

    with patch("subprocess.Popen", side_effect=fake_popen):
        ok = ptr.hold_mouse("left", 100, 200, 1920, 1080, 40, wayland_display="wayland-9")

    assert ok is True
    assert popen_calls == [[str(fake_bin), "--batch"]]
    assert written_lines == ["move 100 200 1920 1080", "down left", "up left", "quit"]
    assert guard.active_counts() == {"procs": 0, "held_buttons": 0}


def test_async_hold_does_not_block_event_loop(tmp_path: Path) -> None:
    w = _win()
    bk = _FakeBackend(w)

    class _SlowKeyboard:
        def hold_keys(self, keys: list[str], duration_ms: int, **_kw: Any) -> bool:
            time.sleep(0.25)
            return True

    srv = create_server(data_dir=tmp_path, watch_backend=bk, keyboard_driver=_SlowKeyboard())
    srv._agy_gate.set_policy(freedom_level=3, mode="watch")

    async def _run() -> None:
        ticks = 0

        async def _ticker() -> None:
            nonlocal ticks
            for _ in range(5):
                await asyncio.sleep(0.03)
                ticks += 1

        res, _ = await asyncio.gather(
            srv.call_tool("hold_keys", {"window_id": w.stable_id, "keys": ["w"], "duration_ms": 250}),
            _ticker(),
        )
        assert _tool_json(res)["ok"] is True
        # If hold_keys blocked the asyncio loop, _ticker wouldn't advance concurrently during the 250ms hold
        assert ticks == 5

    asyncio.run(_run())


def test_transient_lock_released_after_single_click_and_explicit_lock_preserved_across_execute_steps(
    tmp_path: Path,
) -> None:
    w = _win()
    bk = _FakeBackend(w)

    class _NoopPtr:
        def click(self, *_a: Any, **_kw: Any) -> None:
            pass

        def open_batch(self, wayland_display: str | None = None):
            class _B:
                def __enter__(self):
                    return self

                def __exit__(self, *_a):
                    pass

                def click(self, *_a: Any, **_kw: Any) -> None:
                    pass

            return _B()

    srv = create_server(data_dir=tmp_path, watch_backend=bk, pointer_driver=_NoopPtr())
    srv._agy_gate.set_policy(freedom_level=3, mode="watch")

    async def _run() -> None:
        # 1. Single click without begin_task acquires transient lock and releases it on return
        r1 = _tool_json(await srv.call_tool("click", {"window_id": w.stable_id, "x": 500, "y": 500}))
        assert r1["ok"] is True
        assert srv._agy_task_locks.status()["watch"] is None

        # 2. Explicit begin_task lock MUST stay held after execute_steps finishes
        bt = _tool_json(await srv.call_tool("begin_task", {"label": "Long workflow", "mode": "watch"}))
        assert bt["ok"] is True
        assert srv._agy_task_locks.status()["watch"]["explicit"] is True

        st = _tool_json(
            await srv.call_tool(
                "execute_steps",
                {"window_id": w.stable_id, "verify": "none", "steps": [{"op": "click", "x": 100, "y": 100}]},
            )
        )
        assert st["ok"] is True
        assert srv._agy_task_locks.status()["watch"] is not None
        assert srv._agy_task_locks.status()["watch"]["explicit"] is True

        # 3. end_task releases the explicit lock cleanly
        et = _tool_json(await srv.call_tool("end_task", {"mode": "watch"}))
        assert et["released"] is True
        assert srv._agy_task_locks.status()["watch"] is None

    asyncio.run(_run())


def test_plan_cancel_during_hold_reports_plan_cancelled_not_emergency_stop(tmp_path: Path) -> None:
    w = _win()
    bk = _FakeBackend(w)

    class _CancelAwareKeyboard:
        def hold_keys(self, keys: list[str], duration_ms: int, *, stop_check=None, **_kw: Any) -> bool:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if stop_check and stop_check():
                    return False
                time.sleep(0.01)
            return True

    srv = create_server(data_dir=tmp_path, watch_backend=bk, keyboard_driver=_CancelAwareKeyboard())
    srv._agy_gate.set_policy(freedom_level=3, mode="watch")

    plan_file = tmp_path / "hold_plan.json"
    plan_file.write_text(
        json.dumps({"name": "long-hold", "steps": [{"op": "hold_keys", "keys": ["w"], "duration_ms": 2000}]}),
        encoding="utf-8",
    )

    async def _run() -> None:
        started = _tool_json(
            await srv.call_tool(
                "execute_plan",
                {"window_id": w.stable_id, "plan_path": str(plan_file), "async_mode": "async"},
            )
        )
        assert started["ok"] is True
        jid = started["job_id"]
        await asyncio.sleep(0.08)
        _tool_json(await srv.call_tool("cancel_plan", {"job_id": jid}))
        for _ in range(40):
            st = _tool_json(await srv.call_tool("get_plan_status", {"job_id": jid}))
            if st["status"] != "running":
                assert st["status"] == "cancelled"
                assert st["reason"] == "PLAN_CANCELLED"
                return
            await asyncio.sleep(0.03)
        raise AssertionError("Plan did not cancel in time")

    asyncio.run(_run())


def test_sway_launch_app_strips_hyprland_and_display_env_and_reconnects(tmp_path: Path, monkeypatch) -> None:
    rt_dir = tmp_path / "sway_rt"
    rt_dir.mkdir()
    fake_sock = rt_dir / "sway.sock"
    fake_sock.write_text("", encoding="utf-8")
    (rt_dir / "sway_headless.pid").write_text(str(os.getpid()), encoding="utf-8")
    (rt_dir / "sway_headless.ready").write_text(f"wayland-77\n{fake_sock}\n", encoding="utf-8")

    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "hypr-sig-live")
    monkeypatch.setenv("DISPLAY", ":0")

    sway = SwayHeadlessBackend(data_dir=rt_dir)
    captured_env: dict[str, str] = {}

    def fake_popen(argv, env=None, **_kw):
        captured_env.update(env or {})
        return MagicMock()

    with patch("subprocess.Popen", side_effect=fake_popen):
        # Must auto-reconnect via is_running() without needing prior list_windows()
        sway.launch_app("foot")

    assert captured_env.get("WAYLAND_DISPLAY") == "wayland-77"
    assert "HYPRLAND_INSTANCE_SIGNATURE" not in captured_env
    assert "DISPLAY" not in captured_env


def test_keyboard_paste_does_not_wipe_non_text_clipboard() -> None:
    kb = KeyboardDriver()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(list(cmd))
        if cmd[0] == "wl-paste":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="No matching MIME type (image/png)")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        kb.type_text("line1\nline2", preserve_clipboard=True)

    # wl-copy should be called ONLY once (to paste), never a second time to restore ""
    wl_copy_calls = [c for c in calls if c[0] == "wl-copy"]
    assert len(wl_copy_calls) == 1


def test_capture_skip_if_unchanged_refreshes_rect_and_approval_raw_cleaned(tmp_path: Path) -> None:
    w = _win(x=0, y=0)
    bk = _FakeBackend(w)
    srv = create_server(data_dir=tmp_path, watch_backend=bk)
    rt = srv._agy_runtime

    # 1. Approval crop deletes raw_approval_*.png so it never pollutes captures/preview
    crop = rt.make_approval_crop(w, bk, 500, 500)
    assert crop is not None and Path(crop).exists()
    assert list(rt.gate.captures_dir.glob("raw_approval_*.png")) == []

    # 2. capture_window(skip_if_unchanged=True) updates window_rect when window moved without pixel change
    async def _run() -> None:
        c1 = _tool_json(await srv.call_tool("capture_window", {"window_id": w.stable_id, "som": False}))
        assert c1["unchanged"] is False
        # Move window without changing image pixels
        w.x = 240
        c2 = _tool_json(
            await srv.call_tool("capture_window", {"window_id": w.stable_id, "som": False, "skip_if_unchanged": True})
        )
        assert c2["unchanged"] is True
        # Returned observation_id must validate cleanly against the moved window!
        err = rt.check_observation(w, c2["observation_id"], require_id=True, consume=False)
        assert err is None

    asyncio.run(_run())
