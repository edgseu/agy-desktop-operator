"""Read-only observation, task-lock, waiting, notification, and clipboard MCP tools."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP

from ..models import PolicyDecision
from ..notify import notify_user_event
from ..perception import compute_semantic_diff, image_dhash
from ..recovery import make_recovery
from ..runtime import DesktopRuntime, format_elements


def register_observe_tools(mcp: FastMCP, rt: DesktopRuntime) -> None:
    @mcp.tool()
    def get_policy_summary() -> dict[str, Any]:
        """Read-only summary of current Freedom Level, Mode, Subagent Model, Task Locks, and Stop state."""
        s = rt.gate.refresh()
        return {
            "freedom_level": s.freedom_level,
            "mode": s.mode,
            "subagent_model": s.subagent_model,
            "read_clipboard_level": s.read_clipboard_level,
            "scoped_windows": s.scoped_windows,
            "stopped": rt.gate.is_stopped(),
            "human_takeover": s.human_takeover,
            "host_kind": rt.host_kind,
            "background_session": rt.sway.status(),
            "task_locks": rt.task_locks.status() if rt.task_locks else {},
            "pending_approval": s.pending_approval.model_dump() if s.pending_approval else None,
        }

    @mcp.tool()
    def begin_task(label: str = "", mode: str | None = None, wait_seconds: float = 15.0) -> dict[str, Any]:
        """Acquire exclusive task ownership lock for watch (Hyprland) or background (Headless Sway) mode."""
        assert rt.task_locks is not None
        eff_mode = rt.active_mode(mode)
        res = rt.task_locks.acquire(
            eff_mode,
            owner_pid=os.getpid(),
            host_kind=rt.host_kind,
            label=label,
            ttl_seconds=90.0,
            wait_seconds=wait_seconds,
            explicit=True,
        )
        if res.get("ok"):
            rt.input_guard.clear_abort()
            rt.gate.update_runtime(active_tool="begin_task", ttl_seconds=25.0, task_locks=rt.task_locks.status())
        return res

    @mcp.tool()
    def end_task(mode: str | None = None) -> dict[str, Any]:
        """Release task ownership lock for watch or background mode (or both if mode is omitted)."""
        assert rt.task_locks is not None
        if mode in ("watch", "background"):
            res = rt.task_locks.release(mode, owner_pid=os.getpid())
        else:
            rt.task_locks.release_all_for_pid(os.getpid())
            res = {"ok": True, "released": True, "mode": "all"}
        rt.gate.update_runtime(task_locks=rt.task_locks.status())
        return res

    @mcp.tool()
    def list_windows(mode: str | None = None) -> list[dict[str, Any]]:
        """List open desktop windows in watch (Hyprland) or background (Headless Sway) mode (hard-blocked apps redacted)."""
        bk, _ = rt.backend(mode)
        out: list[dict[str, Any]] = []
        for w in bk.list_windows():
            if rt.gate.is_window_hard_blocked(w):
                continue
            out.append(w.model_dump())
        rt.gate.update_runtime(
            active_tool="list_windows",
            ttl_seconds=20.0,
            windows=[
                {
                    "stable_id": w["stable_id"],
                    "window_class": w["window_class"],
                    "title": w["title"][:50],
                    "focused": w["focused"],
                }
                for w in out
            ],
        )
        return out

    @mcp.tool()
    def inspect_ui(
        window_id: str,
        max_depth: int = 20,
        query: str | None = None,
        diff_only: bool = False,
        compact: bool = True,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Inspect window-scoped AT-SPI2 semantic UI tree (compact format by default for ~70% fewer tokens)."""
        win, _, _ = rt.require_window(window_id, mode)
        decision = rt.gate.evaluate("inspect_ui", win=win)
        rt.gate.audit("inspect_ui", decision, win=win)
        if not decision.allowed:
            return decision.model_dump()
        rt.mark_active("inspect_ui")

        prev_snap = rt.perception.get_snapshot(win.stable_id)
        prev_els = list(prev_snap.elements) if prev_snap else []
        elements = rt.perception.inspect_ui(win, max_depth=max_depth)
        snap = rt.perception.get_snapshot(win.stable_id)
        obs_id = snap.observation_id if snap else ""

        if diff_only and prev_els:
            return {
                "window_id": win.stable_id,
                "window_class": win.window_class,
                "title": win.title,
                "observation_id": obs_id,
                "snapshot_id": obs_id,
                "total_elements": len(elements),
                "diff": compute_semantic_diff(prev_els, elements),
            }

        return {
            "window_id": win.stable_id,
            "window_class": win.window_class,
            "title": win.title,
            "observation_id": obs_id,
            "snapshot_id": obs_id,
            "total_elements": len(elements),
            "elements": format_elements(elements, compact=compact, query=query, limit=80),
        }

    @mcp.tool()
    def capture_window(
        window_id: str,
        som: bool = True,
        ocr: bool = False,
        region: list[float] | None = None,
        query: str | None = None,
        compact: bool = True,
        skip_if_unchanged: bool = True,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Capture a window screenshot with Set-of-Mark overlays, optional region crop, OCR fallback & no-change short-circuit."""
        win, bk, _ = rt.require_window(window_id, mode)
        decision = rt.gate.evaluate("capture_window", win=win)
        rt.gate.audit("capture_window", decision, win=win)
        if not decision.allowed:
            return decision.model_dump()

        rt.mark_active("capture_window")
        ts = int(time.time() * 1000)
        raw_path = rt.gate.captures_dir / f"win_{win.stable_id}_{ts}.png"
        bk.capture_window(win.stable_id, raw_path)

        dhash = image_dhash(raw_path)
        prev_hash = rt.perception.last_capture_hash(win.stable_id)
        if skip_if_unchanged and region is None and prev_hash and prev_hash[0] == dhash and Path(prev_hash[1]).exists():
            raw_path.unlink(missing_ok=True)
            snap = rt.perception.get_snapshot(win.stable_id)
            curr_rect = (win.x, win.y, win.width, win.height)
            if snap and (snap.consumed or snap.window_rect != curr_rect):
                snap = rt.perception.issue_observation(win, elements=snap.elements, node_refs=snap.node_refs)
            obs_id = snap.observation_id if snap else ""
            return {
                "unchanged": True,
                "image_path": prev_hash[1],
                "window_id": win.stable_id,
                "observation_id": obs_id,
                "snapshot_id": obs_id,
                "element_count": len(snap.elements) if snap else 0,
            }

        elements = rt.perception.inspect_ui(win) if (som or ocr) else []
        if not (som or ocr):
            rt.perception.issue_observation(win)
        if ocr or (som and len(elements) < 3):
            ocr_els = rt.perception.ocr_elements(raw_path, start_id=len(elements) + 1)
            elements = rt.perception.append_ocr_to_snapshot(win, ocr_els)

        reg_tuple = (
            (float(region[0]), float(region[1]), float(region[2]), float(region[3]))
            if region and len(region) == 4
            else None
        )
        out_path = raw_path
        if som or reg_tuple is not None:
            som_path = rt.gate.captures_dir / f"som_{win.stable_id}_{ts}.png"
            out_path = rt.perception.render_som(
                raw_path, elements if som else [], som_path, region=reg_tuple
            )

        if reg_tuple is None:
            rt.perception.record_capture_hash(win.stable_id, dhash, str(out_path))

        snap = rt.perception.get_snapshot(win.stable_id)
        obs_id = snap.observation_id if snap else ""
        return {
            "unchanged": False,
            "image_path": str(out_path),
            "raw_path": str(raw_path),
            "window_id": win.stable_id,
            "observation_id": obs_id,
            "snapshot_id": obs_id,
            "element_count": len(elements),
            "elements": format_elements(elements, compact=compact, query=query, limit=80),
        }

    @mcp.tool()
    def capture_screen(
        monitor: str | None = None,
        region: list[float] | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Capture full monitor/output (useful for dropdowns, context menus, tooltips, or Background Sway overview)."""
        eff_mode = rt.active_mode(mode)
        bk, _ = rt.backend(eff_mode)
        if eff_mode == "watch":
            active = bk.get_active_window()
            if active and (reason := rt.gate.is_window_hard_blocked(active)):
                decision = PolicyDecision(
                    allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason)
                )
                rt.gate.audit("capture_screen", decision, win=active)
                return decision.model_dump()
            # On tiling WMs (Hyprland), a hard-blocked window (e.g. password manager) may be visible
            # alongside another focused window on the captured workspace/monitor.
            try:
                all_wins = bk.list_windows()
            except Exception:
                all_wins = []
            target_ws = active.workspace_id if active else None
            mon_bounds: tuple[int, int, int, int] | None = None
            if monitor:
                try:
                    mons = bk.list_monitors()
                    m = next((mm for mm in mons if mm.name == monitor), None)
                    if m:
                        mon_bounds = (m.x, m.y, m.x + m.logical_width, m.y + m.logical_height)
                except Exception:
                    mon_bounds = None
            for w in all_wins:
                reason = rt.gate.is_window_hard_blocked(w)
                if not reason:
                    continue
                same_ws = target_ws is not None and w.workspace_id == target_ws
                on_mon = (
                    mon_bounds is not None
                    and w.width > 0
                    and w.height > 0
                    and (w.x + w.width) > mon_bounds[0]
                    and w.x < mon_bounds[2]
                    and (w.y + w.height) > mon_bounds[1]
                    and w.y < mon_bounds[3]
                )
                if same_ws or on_mon or (target_ws is None and mon_bounds is None):
                    decision = PolicyDecision(
                        allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason)
                    )
                    rt.gate.audit("capture_screen", decision, win=w)
                    return decision.model_dump()

        decision = rt.gate.evaluate("capture_screen", mode_override=eff_mode)
        rt.gate.audit("capture_screen", decision, details={"monitor": monitor, "mode": eff_mode})
        if not decision.allowed:
            return decision.model_dump()

        rt.mark_active("capture_screen")
        ts = int(time.time() * 1000)
        raw_path = rt.gate.captures_dir / f"screen_{eff_mode}_{ts}.png"
        bk.capture_output(raw_path, monitor_name=monitor)

        out_path = raw_path
        if region and len(region) == 4:
            crop_path = rt.gate.captures_dir / f"screen_crop_{eff_mode}_{ts}.png"
            out_path = rt.perception.render_som(
                raw_path,
                [],
                crop_path,
                region=(float(region[0]), float(region[1]), float(region[2]), float(region[3])),
            )
        return {"image_path": str(out_path), "mode": eff_mode}

    @mcp.tool()
    def wait_for_event(
        event_types: list[str] | None = None, timeout_ms: int = 5000, mode: str | None = None
    ) -> dict[str, Any]:
        """Wait on-demand for a compositor IPC event (zero idle overhead, zero LLM tokens)."""
        bk, _ = rt.backend(mode)
        ev = bk.wait_for_event(event_types=event_types, timeout_ms=timeout_ms)
        return {"matched": ev is not None, "event": ev}

    @mcp.tool()
    def wait_for_visual_change(
        window_id: str, timeout_ms: int = 5000, mode: str | None = None
    ) -> dict[str, Any]:
        """Wait locally (zero LLM tokens) until a window's visual content changes."""
        win, bk, _ = rt.require_window(window_id, mode)
        decision = rt.gate.evaluate("wait_for_visual_change", win=win)
        rt.gate.audit("wait_for_visual_change", decision, win=win)
        if not decision.allowed:
            return decision.model_dump()
        changed = bk.wait_for_visual_change(win.stable_id, timeout_ms=timeout_ms)
        return {"changed": changed, "window_id": win.stable_id}

    @mcp.tool()
    def wait_for_ui(
        window_id: str,
        text: str | None = None,
        role: str | None = None,
        timeout_ms: int = 5000,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Poll AT-SPI2 locally (zero LLM tokens) until an element matching text/role appears."""
        win, _, _ = rt.require_window(window_id, mode)
        decision = rt.gate.evaluate("wait_for_ui", win=win)
        if not decision.allowed:
            return decision.model_dump()
        el = rt.perception.wait_for_ui(win, text=text, role=role, timeout_ms=timeout_ms)
        snap = rt.perception.get_snapshot(win.stable_id)
        return {
            "matched": el is not None,
            "element": el.to_compact_line() if el else None,
            "element_id": el.element_id if el else None,
            "observation_id": snap.observation_id if snap else "",
        }

    @mcp.tool()
    def notify_user(title: str, message: str, kind: str = "needs_input") -> dict[str, Any]:
        """Send a native Omarchy desktop notification & update the HUD banner (for blockers, CAPTCHAs, logins, or completion)."""
        clean_kind = kind if kind in ("needs_input", "completed", "blocked", "info") else "needs_input"
        sent = notify_user_event(clean_kind, title[:80], message[:240])
        rt.gate.update_runtime(
            banner_kind=clean_kind,
            banner_text=f"{title[:60]}: {message[:100]}",
            ttl_seconds=30.0 if clean_kind != "completed" else 12.0,
        )
        return {"ok": True, "notified": sent, "kind": clean_kind}

    @mcp.tool()
    async def read_clipboard(
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Read current Wayland clipboard text (Level 1 by default for privacy; configurable to Level 0)."""
        eff_mode = rt.active_mode(mode)
        decision = await rt.evaluate_and_gate_async(
            "read_clipboard",
            ctx=ctx,
            approval_id=approval_id,
            action_params={"mode": eff_mode},
            summary=f"Read clipboard ({eff_mode} mode)",
            mode=eff_mode,
            audit_details={"mode": eff_mode},
        )
        if not decision.allowed:
            return decision.model_dump()
        _, wdisp = rt.backend(mode)
        return {"ok": True, "text": rt.keyboard.read_clipboard(wayland_display=wdisp)}
