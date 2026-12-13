"""FastMCP Stdio Server for agy-desktop-use (Dual-Mode Watch/Background + MCP App)."""

from __future__ import annotations

import argparse
import atexit
import base64
import io
import json
import os
import signal
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from PIL import Image

from .backends.hyprland import HyprlandBackend
from .backends.sway_headless import SwayHeadlessBackend
from .input.coordinates import norm_to_window_logical, total_logical_extent
from .input.keyboard import KeyboardDriver
from .input.pointer import PointerDriver
from .models import UIElement, WindowInfo
from .perception import PerceptionEngine
from .policy import TERMINAL_CLASSES, PolicyGate

APP_URI = "ui://desktop-use/control.html"
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
PANEL_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Desktop Control"},
            {"type": "global", "title": "Desktop Control"},
        ]
    },
}

DEFAULT_APP_HTML = Path(__file__).resolve().parents[3] / "ui" / "dist" / "index.html"


def _load_app_html() -> str:
    env_path = os.environ.get("AGY_DESKTOP_APP_HTML")
    p = Path(env_path) if env_path else DEFAULT_APP_HTML
    if p.exists():
        return p.read_text(encoding="utf-8")
    return "<!doctype html><html><body><h3>Desktop Control UI not built yet.</h3></body></html>"


def _read_recent_audit(audit_path: Path, limit: int = 25) -> list[dict[str, Any]]:
    if not audit_path.exists():
        return []
    lines = audit_path.read_text(encoding="utf-8").splitlines()[-limit:]
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def create_server(data_dir: Path | str | None = None) -> FastMCP:
    mcp = FastMCP("agy-desktop-use")
    gate = PolicyGate(data_dir=data_dir)
    hypr = HyprlandBackend()
    sway = SwayHeadlessBackend(data_dir=gate.data_dir)
    perception = PerceptionEngine(captures_dir=gate.captures_dir)
    pointer = PointerDriver()
    keyboard = KeyboardDriver()
    last_elements: dict[str, list[UIElement]] = {}

    def _mark_active(tool: str, ttl_seconds: float = 15.0) -> None:
        bg_status = sway.status()
        gate.mark_activity(
            tool,
            ttl_seconds=ttl_seconds,
            background_running=bool(bg_status.get("running")),
            sway_pid=int(bg_status.get("pid") or 0),
        )

    def _cleanup_on_exit() -> None:
        try:
            sway.stop()
        except Exception:
            pass
        try:
            gate.mark_shutdown()
        except Exception:
            pass

    mcp._agy_cleanup = _cleanup_on_exit  # type: ignore[attr-defined]

    def _encode_approval_preview(preview_path: str | None) -> str | None:
        if not preview_path or not Path(preview_path).exists():
            return None
        data = Path(preview_path).read_bytes()
        return f"data:image/jpeg;base64,{base64.b64encode(data).decode('ascii')}"

    def _make_approval_crop(win: WindowInfo, bk: Any, nx: float, ny: float) -> str | None:
        try:
            ts = int(time.time() * 1000)
            raw_path = gate.captures_dir / f"raw_approval_{win.stable_id}_{ts}.png"
            crop_path = gate.captures_dir / f"approval_{win.stable_id}_{ts}.jpg"
            bk.capture_window(win.stable_id, raw_path)
            perception.render_approval_crop(raw_path, nx, ny, crop_path)
            return str(crop_path)
        except Exception:
            return None

    def _active_mode(mode: str | None = None) -> str:
        if mode in ("watch", "background"):
            return mode
        return gate.refresh().mode

    def _backend(mode: str | None = None):
        m = _active_mode(mode)
        return (sway, sway.wayland_display) if m == "background" else (hypr, None)

    def _require_window(window_id: str, mode: str | None = None) -> tuple[WindowInfo, Any, str | None]:
        bk, wdisp = _backend(mode)
        win = bk.find_window(window_id)
        if not win:
            raise ValueError(f"Window '{window_id}' not found in {_active_mode(mode)} mode")
        return win, bk, wdisp

    def _ensure_focused_and_assert(win: WindowInfo, bk: Any) -> None:
        active = bk.get_active_window()
        if not active or active.stable_id != win.stable_id:
            bk.focus_window(win.address)
            time.sleep(0.08)
            active = bk.get_active_window()
        gate.assert_focus_lock(win.stable_id, active)

    # ── MCP App Resource ──────────────────────────────────────────────────

    @mcp.resource(
        APP_URI,
        name="Desktop Control",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def desktop_control_html() -> str:
        return _load_app_html()

    @mcp.tool(name="desktop_control_panel", title="Desktop Control", meta=PANEL_META)
    def desktop_control_panel(note: str | None = None) -> dict[str, Any]:
        """Open or refresh the Desktop Control UI panel (Freedom Level, Mode, Subagent Model, STOP)."""
        s = gate.refresh()
        bk, _ = _backend()
        try:
            wins = [w.model_dump() for w in bk.list_windows()]
        except Exception:
            wins = []
        return {
            **s.model_dump(),
            "stopped": gate.is_stopped(),
            "background_session": sway.status(),
            "windows": wins,
            "audit_entries": _read_recent_audit(gate.audit_path),
            "approval_preview_uri": _encode_approval_preview(
                s.pending_approval.preview_path if s.pending_approval else None
            ),
            "note": note,
        }

    # ── Read-Only Model-Visible Tools (Level 0+) ──────────────────────────

    @mcp.tool()
    def get_policy_summary() -> dict[str, Any]:
        """Read-only summary of current Freedom Level, Mode, Subagent Model, and Stop state."""
        s = gate.refresh()
        return {
            "freedom_level": s.freedom_level,
            "mode": s.mode,
            "subagent_model": s.subagent_model,
            "scoped_windows": s.scoped_windows,
            "stopped": gate.is_stopped(),
            "background_session": sway.status(),
            "pending_approval": s.pending_approval.model_dump() if s.pending_approval else None,
        }

    @mcp.tool()
    def list_windows(mode: str | None = None) -> list[dict[str, Any]]:
        """List open desktop windows in watch (Hyprland) or background (Headless Sway) mode."""
        bk, _ = _backend(mode)
        return [w.model_dump() for w in bk.list_windows()]

    @mcp.tool()
    def inspect_ui(window_id: str, max_depth: int = 12, mode: str | None = None) -> dict[str, Any]:
        """Inspect AT-SPI2 semantic UI tree for a window."""
        win, _, _ = _require_window(window_id, mode)
        decision = gate.evaluate("inspect_ui", win=win)
        gate.audit("inspect_ui", decision, win=win)
        if not decision.allowed:
            return {"allowed": False, "reason": decision.reason}
        _mark_active("inspect_ui")
        elements = perception.inspect_ui(win, max_depth=max_depth)
        last_elements[win.stable_id] = elements
        return {"window": win.model_dump(), "elements": [e.model_dump() for e in elements]}

    @mcp.tool()
    def capture_window(
        window_id: str, som: bool = True, ocr: bool = False, mode: str | None = None
    ) -> dict[str, Any]:
        """Capture a window screenshot, optionally with Set-of-Mark overlays and OCR."""
        win, bk, _ = _require_window(window_id, mode)
        decision = gate.evaluate("capture_window", win=win)
        gate.audit("capture_window", decision, win=win)
        if not decision.allowed:
            return {"allowed": False, "reason": decision.reason}

        _mark_active("capture_window")
        ts = int(time.time() * 1000)
        raw_path = gate.captures_dir / f"win_{win.stable_id}_{ts}.png"
        bk.capture_window(win.stable_id, raw_path)

        elements = perception.inspect_ui(win) if (som or ocr) else []
        if ocr or (som and len(elements) < 3):
            elements.extend(perception.ocr_elements(raw_path, start_id=len(elements) + 1))
        if elements:
            last_elements[win.stable_id] = elements

        out_path = raw_path
        if som:
            som_path = gate.captures_dir / f"som_{win.stable_id}_{ts}.png"
            out_path = perception.render_som(raw_path, elements, som_path)

        return {
            "image_path": str(out_path),
            "raw_path": str(raw_path),
            "window_id": win.stable_id,
            "element_count": len(elements),
            "elements": [e.model_dump() for e in elements[:80]],
        }

    @mcp.tool()
    def wait_for_event(
        event_types: list[str] | None = None, timeout_ms: int = 5000, mode: str | None = None
    ) -> dict[str, Any]:
        """Wait on-demand for a compositor IPC event (zero idle overhead)."""
        bk, _ = _backend(mode)
        ev = bk.wait_for_event(event_types=event_types, timeout_ms=timeout_ms)
        return {"matched": ev is not None, "event": ev}

    @mcp.tool()
    def wait_for_visual_change(
        window_id: str, timeout_ms: int = 5000, mode: str | None = None
    ) -> dict[str, Any]:
        """Wait locally (zero LLM tokens) until a window's visual content changes."""
        win, bk, _ = _require_window(window_id, mode)
        changed = bk.wait_for_visual_change(win.stable_id, timeout_ms=timeout_ms)
        return {"changed": changed, "window_id": win.stable_id}

    @mcp.tool()
    def read_clipboard(mode: str | None = None) -> dict[str, str]:
        """Read current Wayland clipboard text."""
        _, wdisp = _backend(mode)
        return {"text": keyboard.read_clipboard(wayland_display=wdisp)}

    # ── Background Session Lifecycle (Level 1+) ───────────────────────────

    @mcp.tool()
    def start_background_session(
        resolution: str = "1440x900", approval_id: str | None = None
    ) -> dict[str, Any]:
        """Start an isolated on-demand Headless Sway session for Background Mode."""
        decision = gate.evaluate(
            "start_background_session",
            approval_id=approval_id,
            summary=f"Start Background Sway ({resolution})",
        )
        gate.audit("start_background_session", decision, details={"resolution": resolution})
        if not decision.allowed:
            return decision.model_dump()
        res = sway.start(resolution=resolution)
        gate.mark_activity(
            "start_background_session",
            background_running=True,
            sway_pid=int(res.get("pid") or 0),
        )
        return res

    @mcp.tool()
    def stop_background_session(approval_id: str | None = None) -> dict[str, Any]:
        """Stop the on-demand Headless Sway Background session."""
        decision = gate.evaluate(
            "stop_background_session",
            approval_id=approval_id,
            summary="Stop Background Sway session",
        )
        gate.audit("stop_background_session", decision)
        if not decision.allowed:
            return decision.model_dump()
        res = sway.stop()
        gate.mark_activity("", ttl_seconds=0.0, background_running=False)
        return res

    # ── Mutating Model-Visible Tools (Policy-Gated) ───────────────────────

    @mcp.tool()
    def launch_app(
        command: str, mode: str | None = None, approval_id: str | None = None
    ) -> dict[str, Any]:
        """Launch a desktop application in watch or background mode."""
        decision = gate.evaluate(
            "launch_app", command=command, approval_id=approval_id, summary=f"Launch: {command}"
        )
        gate.audit("launch_app", decision, details={"command": command, "mode": _active_mode(mode)})
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("launch_app")
        bk, _ = _backend(mode)
        bk.launch_app(command)
        return {"ok": True, "command": command, "mode": _active_mode(mode)}

    @mcp.tool()
    def focus_window(
        window_id: str, mode: str | None = None, approval_id: str | None = None
    ) -> dict[str, Any]:
        """Focus a desktop window."""
        win, bk, _ = _require_window(window_id, mode)
        decision = gate.evaluate(
            "focus_window", win=win, approval_id=approval_id, summary=f"Focus {win.window_class}"
        )
        gate.audit("focus_window", decision, win=win)
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("focus_window")
        bk.focus_window(win.address)
        return {"ok": True, "window_id": win.stable_id}

    @mcp.tool()
    def ui_do_action(
        window_id: str,
        element_id: int,
        action: str = "click",
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke an AT-SPI2 widget action directly without moving the mouse."""
        win, _, _ = _require_window(window_id, mode)
        elements = perception.inspect_ui(win)
        el_name = next((e.name for e in elements if e.element_id == element_id), "")
        decision = gate.evaluate(
            "ui_do_action",
            win=win,
            element_name=el_name,
            approval_id=approval_id,
            summary=f"AT-SPI {action} on #{element_id} ({el_name}) in {win.window_class}",
        )
        gate.audit("ui_do_action", decision, win=win, details={"element_id": element_id, "action": action})
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("ui_do_action")
        target_name = perception.do_atspi_action(win, element_id, action_name=action)
        return {"ok": True, "target": target_name}

    @mcp.tool()
    def click(
        window_id: str,
        x: float | None = None,
        y: float | None = None,
        element_id: int | None = None,
        button: str = "left",
        double: bool = False,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Click at 0..1000 window-relative coordinates OR by Set-of-Mark element_id."""
        win, bk, wdisp = _require_window(window_id, mode)
        if element_id is not None and (x is None or y is None):
            els = last_elements.get(win.stable_id) or perception.inspect_ui(win)
            last_elements[win.stable_id] = els
            match = next((e for e in els if e.element_id == element_id), None)
            if not match:
                raise ValueError(f"element_id {element_id} not found in {win.window_class}")
            x = (match.norm_bbox[0] + match.norm_bbox[2]) / 2.0
            y = (match.norm_bbox[1] + match.norm_bbox[3]) / 2.0
        if x is None or y is None:
            raise ValueError("Provide either (x, y) or element_id")

        preview = (
            _make_approval_crop(win, bk, x, y)
            if (gate.refresh().freedom_level == 1 and approval_id is None)
            else None
        )
        decision = gate.evaluate(
            "click",
            win=win,
            approval_id=approval_id,
            preview_path=preview,
            summary=f"{'Double-' if double else ''}{button} click ({x:.0f}, {y:.0f}) in {win.window_class}",
        )
        gate.audit("click", decision, win=win, details={"x": x, "y": y, "element_id": element_id, "button": button})
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("click")
        _ensure_focused_and_assert(win, bk)
        lx, ly = norm_to_window_logical(x, y, win)
        ew, eh = total_logical_extent(bk.list_monitors())
        pointer.click(button, lx, ly, ew, eh, double=double, wayland_display=wdisp)
        return {"ok": True, "logical": [lx, ly]}

    @mcp.tool()
    def drag(
        window_id: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Drag between 0..1000 window-relative coordinates."""
        win, bk, wdisp = _require_window(window_id, mode)
        decision = gate.evaluate(
            "drag",
            win=win,
            approval_id=approval_id,
            summary=f"Drag ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f}) in {win.window_class}",
        )
        gate.audit("drag", decision, win=win)
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("drag")
        _ensure_focused_and_assert(win, bk)
        lx1, ly1 = norm_to_window_logical(x1, y1, win)
        lx2, ly2 = norm_to_window_logical(x2, y2, win)
        ew, eh = total_logical_extent(bk.list_monitors())
        pointer.drag(lx1, ly1, lx2, ly2, ew, eh, wayland_display=wdisp)
        return {"ok": True}

    @mcp.tool()
    def scroll(
        window_id: str,
        x: float,
        y: float,
        dx: float = 0.0,
        dy: float = 1.0,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Scroll at 0..1000 window-relative coordinates."""
        win, bk, wdisp = _require_window(window_id, mode)
        decision = gate.evaluate(
            "scroll", win=win, approval_id=approval_id, summary=f"Scroll in {win.window_class}"
        )
        gate.audit("scroll", decision, win=win, details={"dx": dx, "dy": dy})
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("scroll")
        _ensure_focused_and_assert(win, bk)
        lx, ly = norm_to_window_logical(x, y, win)
        ew, eh = total_logical_extent(bk.list_monitors())
        pointer.scroll(dx, dy, lx, ly, ew, eh, wayland_display=wdisp)
        return {"ok": True}

    @mcp.tool()
    def type_text(
        window_id: str,
        text: str,
        use_clipboard: bool = False,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Type text into the target window (subject to sudo/root and file-deletion hard blocks)."""
        win, bk, wdisp = _require_window(window_id, mode)
        decision = gate.evaluate(
            "type_text",
            win=win,
            text=text,
            approval_id=approval_id,
            summary=f"Type {len(text)} chars into {win.window_class}",
        )
        gate.audit("type_text", decision, win=win, details={"length": len(text)})
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("type_text")
        _ensure_focused_and_assert(win, bk)
        is_term = bool(TERMINAL_CLASSES.search(win.window_class))
        keyboard.type_text(text, use_clipboard=use_clipboard, is_terminal=is_term, wayland_display=wdisp)
        return {"ok": True}

    @mcp.tool()
    def press_keys(
        window_id: str,
        keys: list[str],
        unfocused: bool = False,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Press a key or key combination (e.g. ['Ctrl', 'l']). Use unfocused=True in Watch Mode to send without stealing focus."""
        win, bk, wdisp = _require_window(window_id, mode)
        decision = gate.evaluate(
            "press_keys",
            win=win,
            keys=keys,
            approval_id=approval_id,
            summary=f"Press {'+'.join(keys)} in {win.window_class}",
        )
        gate.audit("press_keys", decision, win=win, details={"keys": keys, "unfocused": unfocused})
        if not decision.allowed:
            return decision.model_dump()
        _mark_active("press_keys")
        if unfocused and _active_mode(mode) == "watch" and hasattr(bk, "send_shortcut"):
            mod_names = {"ctrl", "control", "alt", "shift", "super", "meta", "win", "logo"}
            mods = " ".join(k.upper() for k in keys if k.strip().lower() in mod_names)
            key = next((k for k in reversed(keys) if k.strip().lower() not in mod_names), "")
            bk.send_shortcut(mods, key, win.address)
            return {"ok": True, "unfocused": True}
        _ensure_focused_and_assert(win, bk)
        keyboard.press_keys(keys, wayland_display=wdisp)
        return {"ok": True}

    # ── App-Only Tools (visibility: ["app"] — hidden from Gemini) ─────────

    @mcp.tool(meta=APP_ONLY_META)
    def app_get_state() -> dict[str, Any]:
        """Human-only: get full Desktop Control state."""
        s = gate.refresh()
        bk, _ = _backend()
        try:
            wins = [w.model_dump() for w in bk.list_windows()]
        except Exception:
            wins = []
        return {
            **s.model_dump(),
            "stopped": gate.is_stopped(),
            "background_session": sway.status(),
            "windows": wins,
            "audit_entries": _read_recent_audit(gate.audit_path),
            "approval_preview_uri": _encode_approval_preview(
                s.pending_approval.preview_path if s.pending_approval else None
            ),
        }

    @mcp.tool(meta=APP_ONLY_META)
    def app_set_policy(
        freedom_level: int | None = None,
        mode: str | None = None,
        subagent_model: str | None = None,
        scoped_windows: list[str] | None = None,
    ) -> dict[str, Any]:
        """Human-only: update Freedom Level, Mode, Subagent Model, or Scoped Windows."""
        s = gate.set_policy(
            freedom_level=freedom_level,
            mode=mode,
            subagent_model=subagent_model,
            scoped_windows=scoped_windows,
        )
        return s.model_dump()

    @mcp.tool(meta=APP_ONLY_META)
    def app_resolve_approval(approval_id: str, approved: bool) -> dict[str, Any]:
        """Human-only: approve or deny a pending Level 1 action."""
        return gate.resolve_approval(approval_id, approved).model_dump()

    @mcp.tool(meta=APP_ONLY_META)
    def app_emergency_stop() -> dict[str, Any]:
        """Human-only: trigger EMERGENCY STOP."""
        return gate.emergency_stop().model_dump()

    @mcp.tool(meta=APP_ONLY_META)
    def app_resume() -> dict[str, Any]:
        """Human-only: clear EMERGENCY STOP."""
        return gate.resume().model_dump()

    @mcp.tool(meta=APP_ONLY_META)
    def app_stop_background() -> dict[str, Any]:
        """Human-only: stop the Headless Sway background session."""
        res = sway.stop()
        gate.mark_activity("", ttl_seconds=0.0, background_running=False)
        return res

    @mcp.tool(meta=APP_ONLY_META)
    def app_get_preview() -> dict[str, Any]:
        """Human-only: return latest captured screenshot as a compressed JPEG data URI."""
        files = sorted(gate.captures_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not files:
            return {"data_uri": None}
        with Image.open(files[0]) as im:
            im = im.convert("RGB")
            im.thumbnail((720, 450))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=75)
            b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return {"data_uri": f"data:image/jpeg;base64,{b64}", "filename": files[0].name}

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="agy-desktop-use MCP server")
    parser.add_argument("--data-dir", default=None, help="Persistent state/capture directory")
    args = parser.parse_args()
    server = create_server(data_dir=args.data_dir)
    cleanup = getattr(server, "_agy_cleanup", None)
    if callable(cleanup):
        atexit.register(cleanup)

        def _handle_signal(_signum: int, _frame: Any) -> None:
            cleanup()
            raise SystemExit(0)

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_signal)
            except Exception:
                pass
    try:
        server.run()
    finally:
        if callable(cleanup):
            cleanup()


if __name__ == "__main__":
    main()
