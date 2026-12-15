"""Mutating desktop action tools (policy-gated, async with MCP progress heartbeats)."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP

from ..input.coordinates import logical_to_virtual_pointer, norm_to_window_logical
from ..input.keyboard import HYPR_MODIFIER_MAP, KEY_ALIASES, MODIFIER_MAP
from ..policy import is_terminal_window
from ..recovery import make_recovery
from ..runtime import DesktopRuntime


def register_act_tools(mcp: FastMCP, rt: DesktopRuntime) -> None:
    """Register all mutating desktop and background-session lifecycle tools."""

    # ── Background Session Lifecycle (Level 1+ / Level 2 Allowed) ─────────

    @mcp.tool()
    async def start_background_session(
        resolution: str = "1440x900",
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Start an isolated on-demand Headless Sway session for Background Mode (auto-reaps when idle)."""
        decision = await rt.evaluate_and_gate_async(
            "start_background_session",
            ctx=ctx,
            approval_id=approval_id,
            action_params={"resolution": resolution},
            summary=f"Start Background Sway ({resolution})",
            audit_details={"resolution": resolution},
        )
        if not decision.allowed:
            return decision.model_dump()
        res = rt.sway.start(resolution=resolution)
        rt.gate.update_runtime(
            active_tool="start_background_session",
            ttl_seconds=15.0,
            background_running=True,
            sway_pid=int(res.get("pid") or 0),
        )
        return res

    @mcp.tool()
    async def stop_background_session(
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Stop the on-demand Headless Sway Background session."""
        decision = await rt.evaluate_and_gate_async(
            "stop_background_session",
            ctx=ctx,
            approval_id=approval_id,
            action_params={},
            summary="Stop Background Sway session",
        )
        if not decision.allowed:
            return decision.model_dump()
        res = rt.sway.stop()
        rt.gate.set_policy(human_takeover=False)
        rt.gate.update_runtime(
            active_tool="", ttl_seconds=0.0, background_running=False, sway_pid=0, peek_running=False
        )
        return res

    # ── Mutating Model-Visible Tools (Policy-Gated) ───────────────────────

    @mcp.tool()
    async def launch_app(
        command: str,
        args: list[str] | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Launch a desktop application in watch or background mode."""
        eff_mode = rt.active_mode(mode)
        display_cmd = " ".join([command, *(args or [])]).strip()
        decision = await rt.evaluate_and_gate_async(
            "launch_app",
            ctx=ctx,
            command=command,
            args=args,
            approval_id=approval_id,
            action_params={"command": command, "args": args or [], "mode": eff_mode},
            summary=f"Launch: {display_cmd}",
            mode=eff_mode,
            audit_details={"command": command, "args": args or [], "mode": eff_mode},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(eff_mode, label=f"launch_app:{command}"):
            return lock_err
        try:
            rt.mark_active("launch_app")
            bk, _ = rt.backend(mode)
            await asyncio.to_thread(bk.launch_app, command, args=args)
            return {"ok": True, "command": command, "args": args or [], "mode": eff_mode}
        finally:
            rt.release_transient_lock(eff_mode)

    @mcp.tool()
    async def focus_window(
        window_id: str,
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Focus a desktop window."""
        win, bk, _ = rt.require_window(window_id, mode)
        decision = await rt.evaluate_and_gate_async(
            "focus_window",
            ctx=ctx,
            win=win,
            approval_id=approval_id,
            action_params={"window_id": win.stable_id},
            summary=f"Focus {win.window_class}",
            mode=mode,
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"focus_window:{win.window_class}"):
            return lock_err
        try:
            rt.mark_active("focus_window")
            await asyncio.to_thread(bk.focus_window, win.address)
            return {"ok": True, "window_id": win.stable_id}
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def ui_do_action(
        window_id: str,
        element_id: int,
        action: str = "click",
        observation_id: str | None = None,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Invoke an AT-SPI2 widget action directly (requires observation_id for element_id)."""
        win, _, _ = rt.require_window(window_id, mode)
        if obs_err := rt.check_observation(win, observation_id, require_id=True, consume=False):
            return obs_err
        snap = rt.perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else rt.perception.inspect_ui(win)
        el_name = next((e.name for e in prev_els if e.element_id == element_id), "")
        decision = await rt.evaluate_and_gate_async(
            "ui_do_action",
            ctx=ctx,
            win=win,
            element_name=el_name,
            approval_id=approval_id,
            action_params={"element_id": element_id, "action": action, "element_name": el_name},
            summary=f"AT-SPI {action} on #{element_id} ({el_name}) in {win.window_class}",
            mode=mode,
            audit_details={"element_id": element_id, "action": action, "element_name": el_name},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"ui_do_action:{win.window_class}"):
            return lock_err
        try:
            if obs_err := rt.check_observation(win, observation_id, require_id=True, consume=True):
                return obs_err
            rt.input_guard.clear_abort()
            rt.mark_active("ui_do_action")
            target_name = await asyncio.to_thread(rt.perception.do_atspi_action, win, element_id, action_name=action)
            out: dict[str, Any] = {"ok": True, "target": target_name}
            out.update(await asyncio.to_thread(rt.refresh_post_action_obs, win, prev_els, verify))
            return out
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def click(
        window_id: str,
        x: float | None = None,
        y: float | None = None,
        element_id: int | None = None,
        button: str = "left",
        double: bool = False,
        observation_id: str | None = None,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Click at 0..1000 window-relative coordinates OR by element_id (observation_id required for element_id, validated whenever passed)."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        require_obs = element_id is not None and (x is None or y is None)
        if obs_err := rt.check_observation(win, observation_id, require_id=require_obs, consume=False):
            return obs_err
        snap = rt.perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
        el_name = ""
        if element_id is not None and (x is None or y is None):
            match = rt.resolve_element(win, element_id)
            x = (match.norm_bbox[0] + match.norm_bbox[2]) / 2.0
            y = (match.norm_bbox[1] + match.norm_bbox[3]) / 2.0
            el_name = match.name
        if x is None or y is None:
            raise ValueError("Provide either (x, y) or element_id")

        preview = (
            rt.make_approval_crop(win, bk, x, y)
            if (rt.gate.refresh().freedom_level == 1 and approval_id is None)
            else None
        )
        label = f"'{el_name}' " if el_name else ""
        decision = await rt.evaluate_and_gate_async(
            "click",
            ctx=ctx,
            win=win,
            element_name=el_name or None,
            approval_id=approval_id,
            action_params={
                "x": round(x, 1),
                "y": round(y, 1),
                "element_id": element_id,
                "button": button,
                "double": double,
            },
            preview_path=preview,
            summary=f"{'Double-' if double else ''}{button} click {label}({x:.0f}, {y:.0f}) in {win.window_class}",
            mode=mode,
            audit_details={"x": x, "y": y, "element_id": element_id, "element_name": el_name, "button": button},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"click:{win.window_class}"):
            return lock_err
        try:
            if obs_err := rt.check_observation(win, observation_id, require_id=require_obs, consume=True):
                return obs_err
            rt.input_guard.clear_abort()
            rt.mark_active("click")

            def _do_click() -> dict[str, Any]:
                if focus_err := rt.ensure_focused_and_assert(win, bk):
                    return focus_err
                lx, ly = norm_to_window_logical(x, y, win)  # type: ignore[arg-type]
                vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, bk.list_monitors())
                rt.pointer.click(button, vx, vy, ew, eh, double=double, wayland_display=wdisp)
                out: dict[str, Any] = {"ok": True, "logical": [lx, ly]}
                out.update(rt.refresh_post_action_obs(win, prev_els, verify))
                return out

            return await asyncio.to_thread(_do_click)
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def drag(
        window_id: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        observation_id: str | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Drag between 0..1000 window-relative coordinates."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        if obs_err := rt.check_observation(win, observation_id, require_id=False, consume=False):
            return obs_err
        decision = await rt.evaluate_and_gate_async(
            "drag",
            ctx=ctx,
            win=win,
            approval_id=approval_id,
            action_params={"x1": round(x1, 1), "y1": round(y1, 1), "x2": round(x2, 1), "y2": round(y2, 1)},
            summary=f"Drag ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f}) in {win.window_class}",
            mode=mode,
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"drag:{win.window_class}"):
            return lock_err
        try:
            if obs_err := rt.check_observation(win, observation_id, require_id=False, consume=True):
                return obs_err
            rt.input_guard.clear_abort()
            rt.mark_active("drag")

            def _do_drag() -> dict[str, Any]:
                if focus_err := rt.ensure_focused_and_assert(win, bk):
                    return focus_err
                mons = bk.list_monitors()
                lx1, ly1 = norm_to_window_logical(x1, y1, win)
                lx2, ly2 = norm_to_window_logical(x2, y2, win)
                vx1, vy1, ew, eh = logical_to_virtual_pointer(lx1, ly1, mons)
                vx2, vy2, _, _ = logical_to_virtual_pointer(lx2, ly2, mons)
                rt.pointer.drag(vx1, vy1, vx2, vy2, ew, eh, wayland_display=wdisp)
                snap = rt.perception.issue_observation(win)
                return {"ok": True, "observation_id": snap.observation_id}

            return await asyncio.to_thread(_do_drag)
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def scroll(
        window_id: str,
        x: float,
        y: float,
        dx: float = 0.0,
        dy: float = 1.0,
        observation_id: str | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Scroll at 0..1000 window-relative coordinates."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        if obs_err := rt.check_observation(win, observation_id, require_id=False, consume=False):
            return obs_err
        decision = await rt.evaluate_and_gate_async(
            "scroll",
            ctx=ctx,
            win=win,
            approval_id=approval_id,
            action_params={"x": round(x, 1), "y": round(y, 1), "dx": dx, "dy": dy},
            summary=f"Scroll ({dx},{dy}) in {win.window_class}",
            mode=mode,
            audit_details={"dx": dx, "dy": dy},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"scroll:{win.window_class}"):
            return lock_err
        try:
            if obs_err := rt.check_observation(win, observation_id, require_id=False, consume=True):
                return obs_err
            rt.input_guard.clear_abort()
            rt.mark_active("scroll")

            def _do_scroll() -> dict[str, Any]:
                if focus_err := rt.ensure_focused_and_assert(win, bk):
                    return focus_err
                lx, ly = norm_to_window_logical(x, y, win)
                vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, bk.list_monitors())
                rt.pointer.scroll(dx, dy, vx, vy, ew, eh, wayland_display=wdisp)
                snap = rt.perception.issue_observation(win)
                return {"ok": True, "observation_id": snap.observation_id}

            return await asyncio.to_thread(_do_scroll)
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def type_text(
        window_id: str,
        text: str,
        use_clipboard: bool = False,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Type text into the target window (preserves clipboard on paste; terminal sudo/rm hard-blocked)."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        snap = rt.perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
        decision = await rt.evaluate_and_gate_async(
            "type_text",
            ctx=ctx,
            win=win,
            text=text,
            approval_id=approval_id,
            action_params={"text": text, "use_clipboard": use_clipboard},
            summary=f"Type {len(text)} chars into {win.window_class}",
            mode=mode,
            audit_details={"length": len(text)},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"type_text:{win.window_class}"):
            return lock_err
        try:
            rt.input_guard.clear_abort()
            rt.mark_active("type_text")

            def _do_type() -> dict[str, Any]:
                if focus_err := rt.ensure_focused_and_assert(win, bk):
                    return focus_err
                is_term = is_terminal_window(win)
                rt.keyboard.type_text(text, use_clipboard=use_clipboard, is_terminal=is_term, wayland_display=wdisp)
                if is_term and hasattr(rt.gate, "record_terminal_text"):
                    rt.gate.record_terminal_text(win.stable_id, text)
                out: dict[str, Any] = {"ok": True}
                out.update(rt.refresh_post_action_obs(win, prev_els, verify))
                return out

            return await asyncio.to_thread(_do_type)
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def press_keys(
        window_id: str,
        keys: list[str],
        unfocused: bool = False,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Press a key or key combination (e.g. ['Ctrl', 'l']). Use unfocused=True in Watch Mode to send without stealing focus."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        snap = rt.perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
        decision = await rt.evaluate_and_gate_async(
            "press_keys",
            ctx=ctx,
            win=win,
            keys=keys,
            approval_id=approval_id,
            action_params={"keys": keys, "unfocused": unfocused},
            summary=f"Press {'+'.join(keys)} in {win.window_class}",
            mode=mode,
            audit_details={"keys": keys, "unfocused": unfocused},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"press_keys:{win.window_class}"):
            return lock_err
        try:
            rt.input_guard.clear_abort()
            rt.mark_active("press_keys")

            def _do_press() -> dict[str, Any]:
                if unfocused and rt.active_mode(mode) == "watch" and hasattr(bk, "send_shortcut"):
                    mods = " ".join(
                        HYPR_MODIFIER_MAP[MODIFIER_MAP[k.strip().lower()]]
                        for k in keys
                        if k.strip().lower() in MODIFIER_MAP
                    )
                    raw_key = next((k for k in reversed(keys) if k.strip().lower() not in MODIFIER_MAP), "")
                    key = KEY_ALIASES.get(raw_key.strip().lower(), raw_key.strip())
                    bk.send_shortcut(mods, key, win.address)
                    out: dict[str, Any] = {"ok": True, "unfocused": True}
                else:
                    if focus_err := rt.ensure_focused_and_assert(win, bk):
                        return focus_err
                    rt.keyboard.press_keys(keys, wayland_display=wdisp)
                    out = {"ok": True}
                if is_terminal_window(win) and hasattr(rt.gate, "record_terminal_keys"):
                    rt.gate.record_terminal_keys(win.stable_id, keys)
                out.update(rt.refresh_post_action_obs(win, prev_els, verify))
                return out

            return await asyncio.to_thread(_do_press)
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def hold_keys(
        window_id: str,
        keys: list[str],
        duration_ms: int = 300,
        burst_frames: int = 0,
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Hold key(s)/modifier(s) for exact duration_ms (20..10000 ms), optionally capturing a single burst contact sheet."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        dur = max(20, min(10000, int(duration_ms)))
        bf = max(0, min(6, int(burst_frames)))
        decision = await rt.evaluate_and_gate_async(
            "hold_keys",
            ctx=ctx,
            win=win,
            keys=keys,
            approval_id=approval_id,
            action_params={"keys": keys, "duration_ms": dur, "burst_frames": bf},
            summary=f"Hold {'+'.join(keys)} for {dur}ms in {win.window_class}",
            mode=mode,
            audit_details={"keys": keys, "duration_ms": dur, "burst_frames": bf},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"hold_keys:{win.window_class}"):
            return lock_err
        try:
            rt.input_guard.clear_abort()
            rt.mark_active("hold_keys", ttl_seconds=max(15.0, (dur / 1000.0) + 10.0))

            def _do_hold_keys() -> dict[str, Any]:
                if focus_err := rt.ensure_focused_and_assert(win, bk):
                    return focus_err

                done_ev = threading.Event()
                burst_result: dict[str, Any] = {"path": None, "timestamps": []}
                burst_thread: threading.Thread | None = None
                if bf > 0:
                    def _run_burst() -> None:
                        p, ts_list = rt.capture_burst_frames(win, bk, dur, bf, done_ev)
                        burst_result["path"] = p
                        burst_result["timestamps"] = ts_list

                    burst_thread = threading.Thread(target=_run_burst, daemon=True)
                    burst_thread.start()

                completed = rt.keyboard.hold_keys(
                    keys,
                    dur,
                    wayland_display=wdisp,
                    stop_check=rt.gate.is_stopped,
                )
                if is_terminal_window(win) and hasattr(rt.gate, "record_terminal_keys"):
                    rt.gate.record_terminal_keys(win.stable_id, keys)
                done_ev.set()
                if burst_thread:
                    burst_thread.join(timeout=5.0)

                snap = rt.perception.issue_observation(win)
                out: dict[str, Any] = {
                    "ok": completed,
                    "completed": completed,
                    "duration_ms": dur,
                    "observation_id": snap.observation_id,
                }
                if not completed:
                    out["reason"] = "EMERGENCY_STOP_ACTIVE"
                    out["recovery"] = make_recovery("EMERGENCY_STOP_ACTIVE")
                if burst_result["path"]:
                    out["burst_sheet_path"] = burst_result["path"]
                    out["frame_timestamps_ms"] = burst_result["timestamps"]
                return out

            return await asyncio.to_thread(_do_hold_keys)
        finally:
            rt.release_transient_lock(mode)

    @mcp.tool()
    async def hold_mouse(
        window_id: str,
        x: float,
        y: float,
        button: str = "left",
        duration_ms: int = 300,
        burst_frames: int = 0,
        observation_id: str | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Hold a mouse button at 0..1000 window coordinates for exact duration_ms (20..10000 ms) with optional burst contact sheet."""
        win, bk, wdisp = rt.require_window(window_id, mode)
        if obs_err := rt.check_observation(win, observation_id, require_id=False, consume=False):
            return obs_err
        dur = max(20, min(10000, int(duration_ms)))
        bf = max(0, min(6, int(burst_frames)))
        decision = await rt.evaluate_and_gate_async(
            "hold_mouse",
            ctx=ctx,
            win=win,
            approval_id=approval_id,
            action_params={"x": round(x, 1), "y": round(y, 1), "button": button, "duration_ms": dur, "burst_frames": bf},
            summary=f"Hold {button} mouse ({x:.0f},{y:.0f}) for {dur}ms in {win.window_class}",
            mode=mode,
            audit_details={"x": x, "y": y, "button": button, "duration_ms": dur, "burst_frames": bf},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(mode, label=f"hold_mouse:{win.window_class}"):
            return lock_err
        try:
            if obs_err := rt.check_observation(win, observation_id, require_id=False, consume=True):
                return obs_err
            rt.input_guard.clear_abort()
            rt.mark_active("hold_mouse", ttl_seconds=max(15.0, (dur / 1000.0) + 10.0))

            def _do_hold_mouse() -> dict[str, Any]:
                if focus_err := rt.ensure_focused_and_assert(win, bk):
                    return focus_err

                lx, ly = norm_to_window_logical(x, y, win)
                vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, bk.list_monitors())

                done_ev = threading.Event()
                burst_result: dict[str, Any] = {"path": None, "timestamps": []}
                burst_thread: threading.Thread | None = None
                if bf > 0:
                    def _run_burst() -> None:
                        p, ts_list = rt.capture_burst_frames(win, bk, dur, bf, done_ev)
                        burst_result["path"] = p
                        burst_result["timestamps"] = ts_list

                    burst_thread = threading.Thread(target=_run_burst, daemon=True)
                    burst_thread.start()

                completed = rt.pointer.hold_mouse(
                    button,
                    vx,
                    vy,
                    ew,
                    eh,
                    dur,
                    wayland_display=wdisp,
                    stop_check=rt.gate.is_stopped,
                )
                done_ev.set()
                if burst_thread:
                    burst_thread.join(timeout=5.0)

                snap = rt.perception.issue_observation(win)
                out: dict[str, Any] = {
                    "ok": completed,
                    "completed": completed,
                    "duration_ms": dur,
                    "observation_id": snap.observation_id,
                }
                if not completed:
                    out["reason"] = "EMERGENCY_STOP_ACTIVE"
                    out["recovery"] = make_recovery("EMERGENCY_STOP_ACTIVE")
                if burst_result["path"]:
                    out["burst_sheet_path"] = burst_result["path"]
                    out["frame_timestamps_ms"] = burst_result["timestamps"]
                return out

            return await asyncio.to_thread(_do_hold_mouse)
        finally:
            rt.release_transient_lock(mode)
