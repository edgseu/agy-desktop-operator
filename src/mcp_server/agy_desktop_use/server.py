"""FastMCP Stdio Server for agy-desktop-use v0.2 (Unified Control Plane, Blocking Approvals, Dual-Mode)."""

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
from .control import ControlPlaneServer
from .input.coordinates import norm_to_window_logical, total_logical_extent
from .input.keyboard import KEY_ALIASES, KeyboardDriver
from .input.pointer import PointerDriver
from .models import PolicyDecision, UIElement, WindowInfo
from .notify import notify_approval_needed, notify_emergency_stop, notify_user_event
from .perception import PerceptionEngine
from .policy import (
    TERMINAL_CLASSES,
    PolicyGate,
    canonical_data_dir,
    canonical_runtime_dir,
    compute_action_hash,
    detect_host_kind,
)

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


def _default_approval_timeout() -> float:
    raw = os.environ.get("AGY_DESKTOP_APPROVAL_TIMEOUT")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 60.0


def create_server(
    data_dir: Path | str | None = None,
    runtime_dir: Path | str | None = None,
    host_kind: str = "desktop",
    enable_app_tools: bool | None = None,
    start_control_socket: bool = False,
    approval_timeout: float | None = None,
) -> FastMCP:
    mcp = FastMCP("agy-desktop-use")
    allow_app_tools = (host_kind != "cli") if enable_app_tools is None else bool(enable_app_tools)
    timeout_sec = _default_approval_timeout() if approval_timeout is None else max(0.0, float(approval_timeout))

    gate = PolicyGate(data_dir=data_dir, runtime_dir=runtime_dir, host_kind=host_kind)
    hypr = HyprlandBackend()
    sway = SwayHeadlessBackend(data_dir=gate.runtime_dir)
    perception = PerceptionEngine(captures_dir=gate.captures_dir)
    pointer = PointerDriver()
    keyboard = KeyboardDriver()
    last_elements: dict[str, list[UIElement]] = {}

    def _active_mode(mode: str | None = None) -> str:
        if mode in ("watch", "background"):
            return mode
        return gate.refresh().mode

    def _backend(mode: str | None = None):
        m = _active_mode(mode)
        return (sway, sway.wayland_display) if m == "background" else (hypr, None)

    def _safe_window_summaries(mode: str | None = None) -> list[dict[str, Any]]:
        try:
            bk, _ = _backend(mode)
            return [
                {
                    "stable_id": w.stable_id,
                    "window_class": w.window_class,
                    "title": w.title[:50],
                    "focused": w.focused,
                }
                for w in bk.list_windows()
                if not gate.is_window_hard_blocked(w)
            ]
        except Exception:
            return []

    def _mark_active(tool: str, ttl_seconds: float = 15.0) -> None:
        bg_status = sway.status()
        gate.update_runtime(
            active_tool=tool if ttl_seconds > 0 else "",
            ttl_seconds=ttl_seconds,
            background_running=bool(bg_status.get("running")),
            sway_pid=int(bg_status.get("pid") or 0),
        )

    def _generate_preview_file() -> dict[str, Any]:
        """Generate a compressed JPEG thumbnail (live from Sway if running, else latest capture)."""
        preview_out = gate.runtime_dir / "preview.jpg"
        src_png: Path | None = None
        live = False
        if sway.is_running():
            try:
                tmp_png = gate.runtime_dir / "preview_live.png"
                sway.capture_output(tmp_png)
                src_png = tmp_png
                live = True
            except Exception:
                src_png = None
        if src_png is None:
            files = sorted(gate.captures_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
            if files:
                src_png = files[0]
        if src_png is None or not src_png.exists():
            return {"data_uri": None, "preview_path": None, "live": False}

        with Image.open(src_png) as im:
            im = im.convert("RGB")
            im.thumbnail((720, 450))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=75)
            jpg_bytes = buf.getvalue()
        tmp_jpg = preview_out.with_suffix(".jpg.tmp")
        tmp_jpg.write_bytes(jpg_bytes)
        tmp_jpg.replace(preview_out)
        b64 = base64.b64encode(jpg_bytes).decode("ascii")
        return {
            "data_uri": f"data:image/jpeg;base64,{b64}",
            "preview_path": str(preview_out),
            "filename": src_png.name,
            "live": live,
        }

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

    def _evaluate_and_gate(
        tool: str,
        *,
        win: WindowInfo | None = None,
        approval_id: str | None = None,
        action_params: dict[str, Any] | None = None,
        summary: str = "",
        preview_path: str | None = None,
        steps: list[str] | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        text: str | None = None,
        keys: list[str] | None = None,
        element_name: str | None = None,
        mode: str | None = None,
        audit_details: dict[str, Any] | None = None,
    ) -> PolicyDecision:
        """Single authoritative policy gate with optional in-tool blocking Level 1 approval."""
        decision = gate.evaluate(
            tool,
            win=win,
            approval_id=approval_id,
            action_params=action_params,
            summary=summary,
            preview_path=preview_path,
            steps=steps,
            command=command,
            args=args,
            text=text,
            keys=keys,
            element_name=element_name,
            mode_override=mode,
        )

        if decision.needs_approval and approval_id is None and timeout_sec > 0 and decision.approval_id:
            # Surface non-intrusive system notification + live status update for Omarchy HUD.
            gate.update_runtime(
                active_tool=f"awaiting:{tool}",
                ttl_seconds=timeout_sec + 5.0,
                windows=_safe_window_summaries(mode),
            )
            notify_approval_needed(
                summary=summary or f"{tool} on {win.window_class if win else 'desktop'}",
                window_class=win.window_class if win else "",
                steps_count=len(steps or []),
            )
            action_hash = compute_action_hash(
                tool=tool,
                window_id=win.stable_id if win else "",
                params=action_params
                if action_params is not None
                else {
                    "command": command,
                    "args": args,
                    "text": text,
                    "keys": keys,
                    "element_name": element_name,
                    "steps": steps,
                },
            )
            decision = gate.wait_for_approval(
                approval_id=decision.approval_id,
                action_hash=action_hash,
                timeout_seconds=timeout_sec,
            )

        gate.audit(tool, decision, win=win, details=audit_details)
        return decision

    control_server = ControlPlaneServer(
        gate,
        on_stop_background=sway.stop,
        on_refresh_preview=_generate_preview_file,
        on_list_windows=lambda: _safe_window_summaries(),
    )
    if start_control_socket:
        control_server.start()

    def _cleanup_on_exit() -> None:
        try:
            control_server.stop()
        except Exception:
            pass
        try:
            sway.stop()
        except Exception:
            pass
        try:
            gate.mark_shutdown()
        except Exception:
            pass

    mcp._agy_cleanup = _cleanup_on_exit  # type: ignore[attr-defined]
    mcp._agy_gate = gate  # type: ignore[attr-defined]
    mcp._agy_control = control_server  # type: ignore[attr-defined]

    # ── MCP App Resource & Panel ──────────────────────────────────────────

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
        """Open or refresh the Desktop Control UI panel (or show HUD instructions in CLI)."""
        s = gate.refresh()
        wins = _safe_window_summaries()
        gate.update_runtime(windows=wins)
        return {
            **s.model_dump(),
            "host_kind": host_kind,
            "app_tools_enabled": allow_app_tools,
            "stopped": gate.is_stopped(),
            "background_session": sway.status(),
            "windows": wins,
            "audit_entries": _read_recent_audit(gate.audit_path),
            "approval_preview_uri": _encode_approval_preview(
                s.pending_approval.preview_path if s.pending_approval else None
            ),
            "note": note
            or (
                "CLI host detected: policy mutations are locked to the Omarchy bar HUD and `agy-desktop` CLI."
                if not allow_app_tools
                else None
            ),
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
            "read_clipboard_level": s.read_clipboard_level,
            "scoped_windows": s.scoped_windows,
            "stopped": gate.is_stopped(),
            "human_takeover": s.human_takeover,
            "host_kind": host_kind,
            "background_session": sway.status(),
            "pending_approval": s.pending_approval.model_dump() if s.pending_approval else None,
        }

    @mcp.tool()
    def list_windows(mode: str | None = None) -> list[dict[str, Any]]:
        """List open desktop windows in watch (Hyprland) or background (Headless Sway) mode (hard-blocked apps redacted)."""
        bk, _ = _backend(mode)
        out: list[dict[str, Any]] = []
        for w in bk.list_windows():
            if gate.is_window_hard_blocked(w):
                continue
            out.append(w.model_dump())
        gate.update_runtime(
            windows=[
                {
                    "stable_id": w["stable_id"],
                    "window_class": w["window_class"],
                    "title": w["title"][:50],
                    "focused": w["focused"],
                }
                for w in out
            ]
        )
        return out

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
    def notify_user(
        title: str,
        message: str,
        kind: str = "needs_input",
    ) -> dict[str, Any]:
        """Send a native Omarchy desktop notification & update the HUD banner (for blockers, CAPTCHAs, logins, or completion)."""
        clean_kind = kind if kind in ("needs_input", "completed", "blocked", "info") else "needs_input"
        sent = notify_user_event(clean_kind, title[:80], message[:240])
        gate.update_runtime(
            banner_kind=clean_kind,
            banner_text=f"{title[:60]}: {message[:100]}",
            ttl_seconds=30.0 if clean_kind != "completed" else 12.0,
        )
        return {"ok": True, "notified": sent, "kind": clean_kind}

    @mcp.tool()
    def read_clipboard(mode: str | None = None, approval_id: str | None = None) -> dict[str, Any]:
        """Read current Wayland clipboard text (Level 1 by default for privacy; configurable to Level 0)."""
        eff_mode = _active_mode(mode)
        decision = _evaluate_and_gate(
            "read_clipboard",
            approval_id=approval_id,
            action_params={"mode": eff_mode},
            summary=f"Read clipboard ({eff_mode} mode)",
            mode=eff_mode,
            audit_details={"mode": eff_mode},
        )
        if not decision.allowed:
            return decision.model_dump()
        _, wdisp = _backend(mode)
        return {"ok": True, "text": keyboard.read_clipboard(wayland_display=wdisp)}

    # ── Background Session Lifecycle (Level 1+ / Level 2 Allowed) ─────────

    @mcp.tool()
    def start_background_session(
        resolution: str = "1440x900", approval_id: str | None = None
    ) -> dict[str, Any]:
        """Start an isolated on-demand Headless Sway session for Background Mode."""
        decision = _evaluate_and_gate(
            "start_background_session",
            approval_id=approval_id,
            action_params={"resolution": resolution},
            summary=f"Start Background Sway ({resolution})",
            audit_details={"resolution": resolution},
        )
        if not decision.allowed:
            return decision.model_dump()
        res = sway.start(resolution=resolution)
        gate.update_runtime(
            active_tool="start_background_session",
            ttl_seconds=15.0,
            background_running=True,
            sway_pid=int(res.get("pid") or 0),
        )
        return res

    @mcp.tool()
    def stop_background_session(approval_id: str | None = None) -> dict[str, Any]:
        """Stop the on-demand Headless Sway Background session."""
        decision = _evaluate_and_gate(
            "stop_background_session",
            approval_id=approval_id,
            action_params={},
            summary="Stop Background Sway session",
        )
        if not decision.allowed:
            return decision.model_dump()
        res = sway.stop()
        gate.update_runtime(active_tool="", ttl_seconds=0.0, background_running=False, sway_pid=0, peek_running=False)
        return res

    # ── Mutating Model-Visible Tools (Policy-Gated) ───────────────────────

    @mcp.tool()
    def launch_app(
        command: str,
        args: list[str] | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Launch a desktop application in watch or background mode."""
        eff_mode = _active_mode(mode)
        display_cmd = " ".join([command, *(args or [])]).strip()
        decision = _evaluate_and_gate(
            "launch_app",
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
        _mark_active("launch_app")
        bk, _ = _backend(mode)
        bk.launch_app(command, args=args)
        # In Level 2 Watch Mode, auto-add launched app binary basename to scoped_windows
        if eff_mode == "watch" and gate.refresh().freedom_level == 2:
            base = Path(command.split()[0]).name
            if base:
                gate.add_scope(base)
        return {"ok": True, "command": command, "args": args or [], "mode": eff_mode}

    @mcp.tool()
    def focus_window(
        window_id: str, mode: str | None = None, approval_id: str | None = None
    ) -> dict[str, Any]:
        """Focus a desktop window."""
        win, bk, _ = _require_window(window_id, mode)
        decision = _evaluate_and_gate(
            "focus_window",
            win=win,
            approval_id=approval_id,
            action_params={"window_id": win.stable_id},
            summary=f"Focus {win.window_class}",
            mode=mode,
        )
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
        elements = last_elements.get(win.stable_id) or perception.inspect_ui(win)
        el_name = next((e.name for e in elements if e.element_id == element_id), "")
        decision = _evaluate_and_gate(
            "ui_do_action",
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
        el_name = ""
        if element_id is not None and (x is None or y is None):
            els = last_elements.get(win.stable_id) or perception.inspect_ui(win)
            last_elements[win.stable_id] = els
            match = next((e for e in els if e.element_id == element_id), None)
            if not match:
                raise ValueError(f"element_id {element_id} not found in {win.window_class}")
            x = (match.norm_bbox[0] + match.norm_bbox[2]) / 2.0
            y = (match.norm_bbox[1] + match.norm_bbox[3]) / 2.0
            el_name = match.name
        if x is None or y is None:
            raise ValueError("Provide either (x, y) or element_id")

        preview = (
            _make_approval_crop(win, bk, x, y)
            if (gate.refresh().freedom_level == 1 and approval_id is None)
            else None
        )
        label = f"'{el_name}' " if el_name else ""
        decision = _evaluate_and_gate(
            "click",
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
        decision = _evaluate_and_gate(
            "drag",
            win=win,
            approval_id=approval_id,
            action_params={"x1": round(x1, 1), "y1": round(y1, 1), "x2": round(x2, 1), "y2": round(y2, 1)},
            summary=f"Drag ({x1:.0f},{y1:.0f})->({x2:.0f},{y2:.0f}) in {win.window_class}",
            mode=mode,
        )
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
        decision = _evaluate_and_gate(
            "scroll",
            win=win,
            approval_id=approval_id,
            action_params={"x": round(x, 1), "y": round(y, 1), "dx": dx, "dy": dy},
            summary=f"Scroll ({dx},{dy}) in {win.window_class}",
            mode=mode,
            audit_details={"dx": dx, "dy": dy},
        )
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
        """Type text into the target window (subject to terminal sudo/root and file-deletion hard blocks)."""
        win, bk, wdisp = _require_window(window_id, mode)
        decision = _evaluate_and_gate(
            "type_text",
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
        decision = _evaluate_and_gate(
            "press_keys",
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
        _mark_active("press_keys")
        if unfocused and _active_mode(mode) == "watch" and hasattr(bk, "send_shortcut"):
            mod_names = {"ctrl", "control", "alt", "shift", "super", "meta", "win", "logo"}
            mods = " ".join(k.upper() for k in keys if k.strip().lower() in mod_names)
            raw_key = next((k for k in reversed(keys) if k.strip().lower() not in mod_names), "")
            key = KEY_ALIASES.get(raw_key.strip().lower(), raw_key.strip())
            bk.send_shortcut(mods, key, win.address)
            return {"ok": True, "unfocused": True}
        _ensure_focused_and_assert(win, bk)
        keyboard.press_keys(keys, wayland_display=wdisp)
        return {"ok": True}

    # ── App-Only Tools (Registered ONLY on hosts enforcing visibility: ["app"]) ──

    if allow_app_tools:

        @mcp.tool(meta=APP_ONLY_META)
        def app_get_state() -> dict[str, Any]:
            """Human-only: get full Desktop Control state."""
            s = gate.refresh()
            wins = _safe_window_summaries()
            return {
                **s.model_dump(),
                "host_kind": host_kind,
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
            read_clipboard_level: int | None = None,
        ) -> dict[str, Any]:
            """Human-only: update Freedom Level, Mode, Subagent Model, Clipboard Level, or Scoped Windows."""
            s = gate.set_policy(
                freedom_level=freedom_level,
                mode=mode,
                subagent_model=subagent_model,
                scoped_windows=scoped_windows,
                read_clipboard_level=read_clipboard_level,
            )
            return s.model_dump()

        @mcp.tool(meta=APP_ONLY_META)
        def app_resolve_approval(
            approval_id: str, approved: bool, trust_app: bool = False
        ) -> dict[str, Any]:
            """Human-only: approve, trust-app (promote to L2), or deny a pending Level 1 action."""
            return gate.resolve_approval(approval_id, approved=approved, trust_app=trust_app).model_dump()

        @mcp.tool(meta=APP_ONLY_META)
        def app_emergency_stop() -> dict[str, Any]:
            """Human-only: trigger EMERGENCY STOP."""
            st = gate.emergency_stop()
            notify_emergency_stop()
            return st.model_dump()

        @mcp.tool(meta=APP_ONLY_META)
        def app_resume() -> dict[str, Any]:
            """Human-only: clear EMERGENCY STOP."""
            return gate.resume().model_dump()

        @mcp.tool(meta=APP_ONLY_META)
        def app_stop_background() -> dict[str, Any]:
            """Human-only: stop the Headless Sway background session."""
            res = sway.stop()
            gate.update_runtime(active_tool="", ttl_seconds=0.0, background_running=False, sway_pid=0, peek_running=False)
            return res

        @mcp.tool(meta=APP_ONLY_META)
        def app_get_preview() -> dict[str, Any]:
            """Human-only: return latest (or live Background Sway) screenshot as a compressed JPEG data URI."""
            return _generate_preview_file()

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="agy-desktop-use MCP server")
    parser.add_argument(
        "--data-dir",
        default=None,
        help="Optional plugin data hint (used for host detection; canonical state stays unified unless --isolated)",
    )
    parser.add_argument(
        "--isolated",
        action="store_true",
        help="Use --data-dir directly instead of the canonical desktop-global state directory",
    )
    parser.add_argument(
        "--host",
        choices=["auto", "desktop", "cli"],
        default="auto",
        help="Host environment (cli disables app_* policy-mutation tools)",
    )
    parser.add_argument("--no-app-tools", action="store_true", help="Disable app_* tools regardless of host")
    args = parser.parse_args()

    host_kind = detect_host_kind(args.data_dir) if args.host == "auto" else args.host
    enable_app_tools = False if args.no_app_tools else (host_kind != "cli")

    if args.isolated and args.data_dir:
        data_dir: Path | None = Path(args.data_dir)
        runtime_dir: Path | None = Path(args.data_dir) / "runtime"
    else:
        data_dir = canonical_data_dir()
        runtime_dir = canonical_runtime_dir()

    server = create_server(
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        host_kind=host_kind,
        enable_app_tools=enable_app_tools,
        start_control_socket=True,
    )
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
