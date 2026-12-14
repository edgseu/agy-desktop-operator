"""FastMCP Stdio Server for agy-desktop-use v0.2 (Unified Control Plane, Token-Lean Perception & Dual-Mode)."""

from __future__ import annotations

import argparse
import atexit
import base64
import io
import json
import os
import signal
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from PIL import Image

from .backends.hyprland import HyprlandBackend
from .backends.sway_headless import SwayHeadlessBackend
from .control import ControlPlaneServer
from .input.coordinates import logical_to_virtual_pointer, norm_to_window_logical
from .input.guard import ActiveInputRegistry
from .input.keyboard import HYPR_MODIFIER_MAP, KEY_ALIASES, MODIFIER_MAP, KeyboardDriver
from .input.pointer import PointerDriver
from .models import PolicyDecision, UIElement, WindowInfo
from .notify import notify_approval_needed, notify_emergency_stop, notify_user_event
from .perception import (
    PerceptionEngine,
    compute_semantic_diff,
    filter_elements,
    image_dhash,
)
from .policy import (
    TERMINAL_CLASSES,
    PolicyGate,
    canonical_data_dir,
    canonical_runtime_dir,
    compute_action_hash,
    detect_host_kind,
)
from .plan_runner import PlanRunner, load_plan_file, preflight_plan
from .recovery import make_recovery
from .task_lock import TaskLockManager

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


def _format_elements(elements: list[UIElement], *, compact: bool, query: str | None = None, limit: int = 80) -> Any:
    subset = filter_elements(elements, query=query, limit=limit)
    if compact:
        return [e.to_compact_line() for e in subset]
    return [e.model_dump() for e in subset]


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

    input_guard = ActiveInputRegistry()
    task_locks_holder: list[TaskLockManager] = []
    plan_runner_holder: list[PlanRunner] = []

    def _on_emergency_stop() -> None:
        if plan_runner_holder:
            try:
                plan_runner_holder[0].cancel_all()
            except Exception:
                pass
        try:
            input_guard.release_all()
        except Exception:
            pass
        if task_locks_holder:
            try:
                task_locks_holder[0].release_all_for_pid(os.getpid())
            except Exception:
                pass

    gate = PolicyGate(
        data_dir=data_dir,
        runtime_dir=runtime_dir,
        host_kind=host_kind,
        on_emergency_stop=_on_emergency_stop,
    )
    task_locks = TaskLockManager(gate.runtime_dir)
    task_locks_holder.append(task_locks)
    hypr = HyprlandBackend()

    def _on_sway_idle_stop() -> None:
        gate.set_policy(human_takeover=False)
        gate.update_runtime(active_tool="", ttl_seconds=0.0, background_running=False, sway_pid=0, peek_running=False)

    sway = SwayHeadlessBackend(data_dir=gate.runtime_dir, on_idle_stop=_on_sway_idle_stop)
    perception = PerceptionEngine(captures_dir=gate.captures_dir)
    pointer = PointerDriver(guard=input_guard)
    keyboard = KeyboardDriver(guard=input_guard)

    def _on_plan_finish(job: Any) -> None:
        task_locks.release(job.mode, owner_pid=os.getpid())
        gate.update_runtime(task_locks=task_locks.status())

    plan_runner = PlanRunner(
        gate=gate,
        perception=perception,
        pointer=pointer,
        keyboard=keyboard,
        input_guard=input_guard,
        on_job_finish=_on_plan_finish,
    )
    plan_runner_holder.append(plan_runner)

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
            peek_running=bool(bg_status.get("takeover_running")),
        )

    def _start_takeover() -> dict[str, Any]:
        if not sway.is_running():
            return {"ok": False, "error": "Background Sway session is not running"}

        def _on_exit() -> None:
            gate.set_policy(human_takeover=False)
            gate.update_runtime(peek_running=False)

        res = sway.start_takeover(on_exit=_on_exit)
        if res.get("ok"):
            gate.set_policy(human_takeover=True)
            gate.update_runtime(peek_running=True, banner_kind="info", banner_text="Human Take Over active — close viewer to release")
        else:
            hint = res.get("install_hint") or res.get("error", "Take Over unavailable")
            notify_user_event("info", "Take Over Unavailable", f"{res.get('error', '')} ({hint})")
            gate.update_runtime(banner_kind="info", banner_text=str(hint)[:120], ttl_seconds=15.0)
        return res

    def _stop_takeover() -> dict[str, Any]:
        res = sway.stop_takeover()
        gate.set_policy(human_takeover=False)
        gate.update_runtime(peek_running=False, banner_kind="", banner_text="")
        return res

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

    def _ensure_focused_and_assert(win: WindowInfo, bk: Any) -> dict[str, Any] | None:
        active = bk.get_active_window()
        if not active or active.stable_id != win.stable_id:
            bk.focus_window(win.address)
            time.sleep(0.08)
            active = bk.get_active_window()
        try:
            gate.assert_focus_lock(win.stable_id, active)
            return None
        except RuntimeError as exc:
            return {
                "ok": False,
                "allowed": False,
                "reason": "FOCUS_LOCK_ABORT",
                "detail": str(exc),
                "recovery": make_recovery("FOCUS_LOCK_ABORT", window_id=win.stable_id, hint=str(exc)),
            }

    def _acquire_mode_lock(mode: str | None = None, label: str = "", wait_seconds: float = 10.0) -> dict[str, Any] | None:
        eff_mode = _active_mode(mode)
        res = task_locks.acquire(
            eff_mode,
            owner_pid=os.getpid(),
            host_kind=host_kind,
            label=label,
            ttl_seconds=90.0,
            wait_seconds=wait_seconds,
        )
        if not res.get("ok"):
            return res
        gate.update_runtime(task_locks=task_locks.status())
        return None

    def _check_observation(
        win: WindowInfo,
        observation_id: str | None,
        *,
        require_id: bool = False,
        consume: bool = True,
    ) -> dict[str, Any] | None:
        ok, err_reason, hint = perception.validate_and_consume_observation(
            win, observation_id, require_id=require_id, consume=consume
        )
        if ok:
            return None
        reason = err_reason or "STALE_OBSERVATION"
        return {
            "ok": False,
            "allowed": False,
            "reason": reason,
            "recovery": make_recovery(reason, window_id=win.stable_id, hint=hint),
        }

    def _refresh_post_action_obs(win: WindowInfo, prev_els: list[UIElement], verify: str) -> dict[str, Any]:
        """Always issue a fresh observation_id after a mutating action; attach semantic diff if requested."""
        if verify == "semantic":
            time.sleep(0.15)
            curr = perception.inspect_ui(win)
            snap = perception.get_snapshot(win.stable_id)
            return {
                "observation_id": snap.observation_id if snap else "",
                "diff": compute_semantic_diff(prev_els, curr),
            }
        snap = perception.issue_observation(win, elements=prev_els)
        return {"observation_id": snap.observation_id}

    def _resolve_element(win: WindowInfo, element_id: int) -> UIElement:
        snap = perception.get_snapshot(win.stable_id)
        els = snap.elements if snap else perception.inspect_ui(win)
        match = next((e for e in els if e.element_id == element_id), None)
        if not match:
            els = perception.inspect_ui(win)
            match = next((e for e in els if e.element_id == element_id), None)
        if not match:
            raise ValueError(f"element_id {element_id} not found in {win.window_class}")
        return match

    def _semantic_verify_diff(win: WindowInfo, prev_elements: list[UIElement]) -> dict[str, Any]:
        time.sleep(0.15)
        curr_elements = perception.inspect_ui(win)
        return compute_semantic_diff(prev_elements, curr_elements)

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
        """Single authoritative policy gate with in-tool blocking Level 1 approval."""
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
        on_takeover_start=_start_takeover,
        on_takeover_stop=_stop_takeover,
        on_cancel_plan=plan_runner.cancel,
    )
    if start_control_socket:
        control_server.start()

    def _cleanup_on_exit() -> None:
        try:
            plan_runner.cancel_all()
        except Exception:
            pass
        try:
            input_guard.release_all()
        except Exception:
            pass
        try:
            task_locks.release_all_for_pid(os.getpid())
        except Exception:
            pass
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
    mcp._agy_perception = perception  # type: ignore[attr-defined]
    mcp._agy_sway = sway  # type: ignore[attr-defined]
    mcp._agy_input_guard = input_guard  # type: ignore[attr-defined]
    mcp._agy_task_locks = task_locks  # type: ignore[attr-defined]
    mcp._agy_plan_runner = plan_runner  # type: ignore[attr-defined]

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
        gate.update_runtime(
            active_tool="desktop_control_panel",
            ttl_seconds=30.0,
            windows=wins,
        )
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
            "task_locks": task_locks.status(),
            "pending_approval": s.pending_approval.model_dump() if s.pending_approval else None,
        }

    @mcp.tool()
    def begin_task(label: str = "", mode: str | None = None, wait_seconds: float = 15.0) -> dict[str, Any]:
        """Acquire exclusive task ownership lock for watch (Hyprland) or background (Headless Sway) mode."""
        eff_mode = _active_mode(mode)
        res = task_locks.acquire(
            eff_mode,
            owner_pid=os.getpid(),
            host_kind=host_kind,
            label=label,
            ttl_seconds=90.0,
            wait_seconds=wait_seconds,
        )
        if res.get("ok"):
            input_guard.clear_abort()
            gate.update_runtime(active_tool="begin_task", ttl_seconds=25.0, task_locks=task_locks.status())
        return res

    @mcp.tool()
    def end_task(mode: str | None = None) -> dict[str, Any]:
        """Release task ownership lock for watch or background mode (or both if mode is omitted)."""
        if mode in ("watch", "background"):
            res = task_locks.release(mode, owner_pid=os.getpid())
        else:
            task_locks.release_all_for_pid(os.getpid())
            res = {"ok": True, "released": True, "mode": "all"}
        gate.update_runtime(task_locks=task_locks.status())
        return res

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
        """Inspect window-scoped AT-SPI2 semantic UI tree (compact format by default for ~75% fewer tokens)."""
        win, _, _ = _require_window(window_id, mode)
        decision = gate.evaluate("inspect_ui", win=win)
        gate.audit("inspect_ui", decision, win=win)
        if not decision.allowed:
            return {"allowed": False, "reason": decision.reason}
        _mark_active("inspect_ui")

        prev_snap = perception.get_snapshot(win.stable_id)
        prev_els = list(prev_snap.elements) if prev_snap else []
        elements = perception.inspect_ui(win, max_depth=max_depth)
        snap = perception.get_snapshot(win.stable_id)

        if diff_only and prev_els:
            obs_id = snap.observation_id if snap else ""
            return {
                "window_id": win.stable_id,
                "window_class": win.window_class,
                "title": win.title,
                "observation_id": obs_id,
                "snapshot_id": obs_id,
                "total_elements": len(elements),
                "diff": compute_semantic_diff(prev_els, elements),
            }

        obs_id = snap.observation_id if snap else ""
        return {
            "window_id": win.stable_id,
            "window_class": win.window_class,
            "title": win.title,
            "observation_id": obs_id,
            "snapshot_id": obs_id,
            "total_elements": len(elements),
            "elements": _format_elements(elements, compact=compact, query=query, limit=80),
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
        win, bk, _ = _require_window(window_id, mode)
        decision = gate.evaluate("capture_window", win=win)
        gate.audit("capture_window", decision, win=win)
        if not decision.allowed:
            return {"allowed": False, "reason": decision.reason}

        _mark_active("capture_window")
        ts = int(time.time() * 1000)
        raw_path = gate.captures_dir / f"win_{win.stable_id}_{ts}.png"
        bk.capture_window(win.stable_id, raw_path)

        dhash = image_dhash(raw_path)
        prev_hash = perception.last_capture_hash(win.stable_id)
        if skip_if_unchanged and region is None and prev_hash and prev_hash[0] == dhash and Path(prev_hash[1]).exists():
            raw_path.unlink(missing_ok=True)
            snap = perception.get_snapshot(win.stable_id)
            if snap and snap.consumed:
                snap = perception.issue_observation(win, elements=snap.elements, node_refs=snap.node_refs)
            obs_id = snap.observation_id if snap else ""
            return {
                "unchanged": True,
                "image_path": prev_hash[1],
                "window_id": win.stable_id,
                "observation_id": obs_id,
                "snapshot_id": obs_id,
                "element_count": len(snap.elements) if snap else 0,
            }

        elements = perception.inspect_ui(win) if (som or ocr) else []
        if not (som or ocr):
            perception.issue_observation(win)
        if ocr or (som and len(elements) < 3):
            ocr_els = perception.ocr_elements(raw_path, start_id=len(elements) + 1)
            elements = perception.append_ocr_to_snapshot(win, ocr_els)

        reg_tuple = (
            (float(region[0]), float(region[1]), float(region[2]), float(region[3]))
            if region and len(region) == 4
            else None
        )
        out_path = raw_path
        if som or reg_tuple is not None:
            som_path = gate.captures_dir / f"som_{win.stable_id}_{ts}.png"
            out_path = perception.render_som(
                raw_path,
                elements if som else [],
                som_path,
                region=reg_tuple,
            )

        if reg_tuple is None:
            perception.record_capture_hash(win.stable_id, dhash, str(out_path))

        snap = perception.get_snapshot(win.stable_id)
        obs_id = snap.observation_id if snap else ""
        return {
            "unchanged": False,
            "image_path": str(out_path),
            "raw_path": str(raw_path),
            "window_id": win.stable_id,
            "observation_id": obs_id,
            "snapshot_id": obs_id,
            "element_count": len(elements),
            "elements": _format_elements(elements, compact=compact, query=query, limit=80),
        }

    @mcp.tool()
    def capture_screen(
        monitor: str | None = None,
        region: list[float] | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Capture full monitor/output (useful for dropdowns, context menus, tooltips, or Background Sway overview)."""
        eff_mode = _active_mode(mode)
        bk, _ = _backend(eff_mode)
        # Refuse full-screen capture in Watch Mode if a hard-blocked window (polkit/1password/hyprlock) is currently focused
        if eff_mode == "watch":
            active = bk.get_active_window()
            if active and (reason := gate.is_window_hard_blocked(active)):
                decision = PolicyDecision(allowed=False, reason=reason, hard_blocked=True)
                gate.audit("capture_screen", decision, win=active)
                return decision.model_dump()

        decision = gate.evaluate("capture_screen", mode_override=eff_mode)
        gate.audit("capture_screen", decision, details={"monitor": monitor, "mode": eff_mode})
        if not decision.allowed:
            return decision.model_dump()

        _mark_active("capture_screen")
        ts = int(time.time() * 1000)
        raw_path = gate.captures_dir / f"screen_{eff_mode}_{ts}.png"
        if eff_mode == "background":
            bk.capture_output(raw_path, monitor_name=monitor)
        else:
            mons = bk.list_monitors()
            mon_name = monitor or next((m.name for m in mons if m.focused), mons[0].name if mons else "eDP-1")
            bk.capture_output(mon_name, raw_path)

        out_path = raw_path
        if region and len(region) == 4:
            crop_path = gate.captures_dir / f"screen_crop_{eff_mode}_{ts}.png"
            out_path = perception.render_som(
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
    def wait_for_ui(
        window_id: str,
        text: str | None = None,
        role: str | None = None,
        timeout_ms: int = 5000,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Poll AT-SPI2 locally (zero LLM tokens) until an element matching text/role appears."""
        win, _, _ = _require_window(window_id, mode)
        decision = gate.evaluate("wait_for_ui", win=win)
        if not decision.allowed:
            return {"allowed": False, "reason": decision.reason}
        el = perception.wait_for_ui(win, text=text, role=role, timeout_ms=timeout_ms)
        return {
            "matched": el is not None,
            "element": el.to_compact_line() if el else None,
            "element_id": el.element_id if el else None,
        }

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
        """Start an isolated on-demand Headless Sway session for Background Mode (auto-reaps when idle)."""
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
        gate.set_policy(human_takeover=False)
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
        observation_id: str | None = None,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke an AT-SPI2 widget action directly (requires observation_id for element_id)."""
        win, _, _ = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"ui_do_action:{win.window_class}"):
            return lock_err
        if obs_err := _check_observation(win, observation_id, require_id=True, consume=False):
            return obs_err
        snap = perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else perception.inspect_ui(win)
        el_name = next((e.name for e in prev_els if e.element_id == element_id), "")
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
        if obs_err := _check_observation(win, observation_id, require_id=True, consume=True):
            return obs_err
        input_guard.clear_abort()
        _mark_active("ui_do_action")
        target_name = perception.do_atspi_action(win, element_id, action_name=action)
        out: dict[str, Any] = {"ok": True, "target": target_name}
        out.update(_refresh_post_action_obs(win, prev_els, verify))
        return out

    @mcp.tool()
    def click(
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
    ) -> dict[str, Any]:
        """Click at 0..1000 window-relative coordinates OR by element_id (observation_id required for element_id, validated whenever passed)."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"click:{win.window_class}"):
            return lock_err
        require_obs = element_id is not None and (x is None or y is None)
        if obs_err := _check_observation(win, observation_id, require_id=require_obs, consume=False):
            return obs_err
        snap = perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
        el_name = ""
        if element_id is not None and (x is None or y is None):
            match = _resolve_element(win, element_id)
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
        if obs_err := _check_observation(win, observation_id, require_id=require_obs, consume=True):
            return obs_err
        input_guard.clear_abort()
        _mark_active("click")
        if focus_err := _ensure_focused_and_assert(win, bk):
            return focus_err
        lx, ly = norm_to_window_logical(x, y, win)
        vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, bk.list_monitors())
        pointer.click(button, vx, vy, ew, eh, double=double, wayland_display=wdisp)
        out: dict[str, Any] = {"ok": True, "logical": [lx, ly]}
        out.update(_refresh_post_action_obs(win, prev_els, verify))
        return out

    @mcp.tool()
    def drag(
        window_id: str,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        observation_id: str | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Drag between 0..1000 window-relative coordinates."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"drag:{win.window_class}"):
            return lock_err
        if obs_err := _check_observation(win, observation_id, require_id=False, consume=False):
            return obs_err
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
        if obs_err := _check_observation(win, observation_id, require_id=False, consume=True):
            return obs_err
        input_guard.clear_abort()
        _mark_active("drag")
        if focus_err := _ensure_focused_and_assert(win, bk):
            return focus_err
        mons = bk.list_monitors()
        lx1, ly1 = norm_to_window_logical(x1, y1, win)
        lx2, ly2 = norm_to_window_logical(x2, y2, win)
        vx1, vy1, ew, eh = logical_to_virtual_pointer(lx1, ly1, mons)
        vx2, vy2, _, _ = logical_to_virtual_pointer(lx2, ly2, mons)
        pointer.drag(vx1, vy1, vx2, vy2, ew, eh, wayland_display=wdisp)
        snap = perception.issue_observation(win)
        return {"ok": True, "observation_id": snap.observation_id}

    @mcp.tool()
    def scroll(
        window_id: str,
        x: float,
        y: float,
        dx: float = 0.0,
        dy: float = 1.0,
        observation_id: str | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Scroll at 0..1000 window-relative coordinates."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"scroll:{win.window_class}"):
            return lock_err
        if obs_err := _check_observation(win, observation_id, require_id=False, consume=False):
            return obs_err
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
        if obs_err := _check_observation(win, observation_id, require_id=False, consume=True):
            return obs_err
        input_guard.clear_abort()
        _mark_active("scroll")
        if focus_err := _ensure_focused_and_assert(win, bk):
            return focus_err
        lx, ly = norm_to_window_logical(x, y, win)
        vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, bk.list_monitors())
        pointer.scroll(dx, dy, vx, vy, ew, eh, wayland_display=wdisp)
        snap = perception.issue_observation(win)
        return {"ok": True, "observation_id": snap.observation_id}

    @mcp.tool()
    def type_text(
        window_id: str,
        text: str,
        use_clipboard: bool = False,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Type text into the target window (preserves clipboard on paste; terminal sudo/rm hard-blocked)."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"type_text:{win.window_class}"):
            return lock_err
        snap = perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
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
        input_guard.clear_abort()
        _mark_active("type_text")
        if focus_err := _ensure_focused_and_assert(win, bk):
            return focus_err
        is_term = bool(TERMINAL_CLASSES.search(win.window_class))
        keyboard.type_text(text, use_clipboard=use_clipboard, is_terminal=is_term, wayland_display=wdisp)
        out: dict[str, Any] = {"ok": True}
        out.update(_refresh_post_action_obs(win, prev_els, verify))
        return out

    @mcp.tool()
    def press_keys(
        window_id: str,
        keys: list[str],
        unfocused: bool = False,
        verify: str = "none",
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Press a key or key combination (e.g. ['Ctrl', 'l']). Use unfocused=True in Watch Mode to send without stealing focus."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"press_keys:{win.window_class}"):
            return lock_err
        snap = perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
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
        input_guard.clear_abort()
        _mark_active("press_keys")
        if unfocused and _active_mode(mode) == "watch" and hasattr(bk, "send_shortcut"):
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
            if focus_err := _ensure_focused_and_assert(win, bk):
                return focus_err
            keyboard.press_keys(keys, wayland_display=wdisp)
            out = {"ok": True}
        out.update(_refresh_post_action_obs(win, prev_els, verify))
        return out

    def _capture_burst_frames(
        win: WindowInfo,
        bk: Any,
        duration_ms: int,
        burst_frames: int,
        done_event: threading.Event,
    ) -> tuple[str | None, list[int]]:
        """Capture `burst_frames` (1..6) evenly spaced frames while an input is held and stitch into ONE PNG."""
        count = max(0, min(6, int(burst_frames)))
        if count <= 0:
            return None, []
        interval_s = max(0.04, (duration_ms / 1000.0) / max(1, count))
        captured: list[tuple[int, Path]] = []
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmpdir:
            tpath = Path(tmpdir)
            for idx in range(count):
                if gate.is_stopped() or input_guard.abort_event.is_set():
                    break
                offset_ms = round((time.monotonic() - t0) * 1000)
                fp = tpath / f"f_{idx}.png"
                try:
                    bk.capture_window(win.stable_id, fp)
                    captured.append((offset_ms, fp))
                except Exception:
                    pass
                if idx + 1 < count:
                    if done_event.wait(timeout=interval_s):
                        # Input ended; capture one final frame if room
                        if len(captured) < count:
                            final_ms = round((time.monotonic() - t0) * 1000)
                            fp_end = tpath / f"f_end.png"
                            try:
                                bk.capture_window(win.stable_id, fp_end)
                                captured.append((final_ms, fp_end))
                            except Exception:
                                pass
                        break
            if not captured:
                return None, []
            ts = int(time.time() * 1000)
            out_path = gate.captures_dir / f"burst_{win.stable_id}_{ts}.png"
            perception.render_burst_contact_sheet(captured, out_path)
            return str(out_path), [ms for ms, _ in captured]

    @mcp.tool()
    def hold_keys(
        window_id: str,
        keys: list[str],
        duration_ms: int = 300,
        burst_frames: int = 0,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Hold key(s)/modifier(s) for exact duration_ms (20..10000 ms), optionally capturing a single burst contact sheet."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"hold_keys:{win.window_class}"):
            return lock_err
        dur = max(20, min(10000, int(duration_ms)))
        bf = max(0, min(6, int(burst_frames)))
        decision = _evaluate_and_gate(
            "hold_keys",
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
        input_guard.clear_abort()
        _mark_active("hold_keys", ttl_seconds=max(15.0, (dur / 1000.0) + 10.0))
        if focus_err := _ensure_focused_and_assert(win, bk):
            return focus_err

        done_ev = threading.Event()
        burst_result: dict[str, Any] = {"path": None, "timestamps": []}
        burst_thread: threading.Thread | None = None
        if bf > 0:
            def _run_burst() -> None:
                p, ts_list = _capture_burst_frames(win, bk, dur, bf, done_ev)
                burst_result["path"] = p
                burst_result["timestamps"] = ts_list

            burst_thread = threading.Thread(target=_run_burst, daemon=True)
            burst_thread.start()

        completed = keyboard.hold_keys(
            keys,
            dur,
            wayland_display=wdisp,
            stop_check=gate.is_stopped,
        )
        done_ev.set()
        if burst_thread:
            burst_thread.join(timeout=5.0)

        snap = perception.issue_observation(win)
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

    @mcp.tool()
    def hold_mouse(
        window_id: str,
        x: float,
        y: float,
        button: str = "left",
        duration_ms: int = 300,
        burst_frames: int = 0,
        observation_id: str | None = None,
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Hold a mouse button at 0..1000 window coordinates for exact duration_ms (20..10000 ms) with optional burst contact sheet."""
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"hold_mouse:{win.window_class}"):
            return lock_err
        if obs_err := _check_observation(win, observation_id, require_id=False, consume=False):
            return obs_err
        dur = max(20, min(10000, int(duration_ms)))
        bf = max(0, min(6, int(burst_frames)))
        decision = _evaluate_and_gate(
            "hold_mouse",
            win=win,
            approval_id=approval_id,
            action_params={"x": round(x, 1), "y": round(y, 1), "button": button, "duration_ms": dur, "burst_frames": bf},
            summary=f"Hold {button} mouse ({x:.0f},{y:.0f}) for {dur}ms in {win.window_class}",
            mode=mode,
            audit_details={"x": x, "y": y, "button": button, "duration_ms": dur, "burst_frames": bf},
        )
        if not decision.allowed:
            return decision.model_dump()
        if obs_err := _check_observation(win, observation_id, require_id=False, consume=True):
            return obs_err
        input_guard.clear_abort()
        _mark_active("hold_mouse", ttl_seconds=max(15.0, (dur / 1000.0) + 10.0))
        if focus_err := _ensure_focused_and_assert(win, bk):
            return focus_err

        lx, ly = norm_to_window_logical(x, y, win)
        vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, bk.list_monitors())

        done_ev = threading.Event()
        burst_result: dict[str, Any] = {"path": None, "timestamps": []}
        burst_thread: threading.Thread | None = None
        if bf > 0:
            def _run_burst() -> None:
                p, ts_list = _capture_burst_frames(win, bk, dur, bf, done_ev)
                burst_result["path"] = p
                burst_result["timestamps"] = ts_list

            burst_thread = threading.Thread(target=_run_burst, daemon=True)
            burst_thread.start()

        completed = pointer.hold_mouse(
            button,
            vx,
            vy,
            ew,
            eh,
            dur,
            wayland_display=wdisp,
            stop_check=gate.is_stopped,
        )
        done_ev.set()
        if burst_thread:
            burst_thread.join(timeout=5.0)

        snap = perception.issue_observation(win)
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

    @mcp.tool()
    def execute_steps(
        window_id: str,
        steps: list[dict[str, Any]],
        observation_id: str | None = None,
        verify: str = "semantic",
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a short deterministic sequence (up to 8 steps) in ONE LLM turn & ONE Level 1 approval.

        Supported step dicts:
          {"op": "click", "element_id": 5} or {"op": "click", "x": 500, "y": 300, "button": "left", "double": false}
          {"op": "ui_do_action", "element_id": 5, "action": "click"}
          {"op": "type_text", "text": "hello", "use_clipboard": false}
          {"op": "press_keys", "keys": ["Return"]}
          {"op": "scroll", "x": 500, "y": 500, "dx": 0, "dy": 2}
          {"op": "wait_ms", "ms": 300}
          {"op": "wait_visual", "timeout_ms": 3000}
          {"op": "wait_ui", "text": "Done", "role": "button", "timeout_ms": 3000}
        """
        if not steps or len(steps) > 8:
            raise ValueError("steps must contain between 1 and 8 operations")
        win, bk, wdisp = _require_window(window_id, mode)
        if lock_err := _acquire_mode_lock(mode, label=f"execute_steps:{win.window_class}"):
            return lock_err
        uses_element_id = any(
            str(s.get("op") or "").lower() in ("ui_do_action", "click") and s.get("element_id") is not None
            for s in steps
        )
        if obs_err := _check_observation(win, observation_id, require_id=uses_element_id, consume=False):
            return obs_err
        snap = perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []

        # Pre-validate hard safety blocks for EVERY step before requesting approval or executing anything.
        step_summaries: list[str] = []
        first_click_xy: tuple[float, float] | None = None
        for idx, st in enumerate(steps):
            op = str(st.get("op") or "").strip().lower()
            if op == "click":
                el_name = ""
                if st.get("element_id") is not None and (st.get("x") is None or st.get("y") is None):
                    el = _resolve_element(win, int(st["element_id"]))
                    el_name = el.name
                    cx = (el.norm_bbox[0] + el.norm_bbox[2]) / 2.0
                    cy = (el.norm_bbox[1] + el.norm_bbox[3]) / 2.0
                else:
                    cx, cy = float(st["x"]), float(st["y"])
                if first_click_xy is None:
                    first_click_xy = (cx, cy)
                if reason := gate.check_hard_blocks("click", win=win, element_name=el_name or None):
                    dec = PolicyDecision(allowed=False, reason=reason, hard_blocked=True)
                    gate.audit("execute_steps", dec, win=win, details={"failed_step": idx})
                    return dec.model_dump()
                step_summaries.append(f"click {el_name or f'({cx:.0f},{cy:.0f})'}")
            elif op == "ui_do_action":
                eid = int(st["element_id"])
                el_name = next((e.name for e in prev_els if e.element_id == eid), "")
                if reason := gate.check_hard_blocks("ui_do_action", win=win, element_name=el_name or None):
                    dec = PolicyDecision(allowed=False, reason=reason, hard_blocked=True)
                    gate.audit("execute_steps", dec, win=win, details={"failed_step": idx})
                    return dec.model_dump()
                step_summaries.append(f"atspi {st.get('action', 'click')} #{eid} ({el_name})")
            elif op == "type_text":
                txt = str(st.get("text") or "")
                if reason := gate.check_hard_blocks("type_text", win=win, text=txt):
                    dec = PolicyDecision(allowed=False, reason=reason, hard_blocked=True)
                    gate.audit("execute_steps", dec, win=win, details={"failed_step": idx})
                    return dec.model_dump()
                step_summaries.append(f"type {len(txt)} chars")
            elif op == "press_keys":
                ks = [str(k) for k in (st.get("keys") or [])]
                if reason := gate.check_hard_blocks("press_keys", win=win, keys=ks):
                    dec = PolicyDecision(allowed=False, reason=reason, hard_blocked=True)
                    gate.audit("execute_steps", dec, win=win, details={"failed_step": idx})
                    return dec.model_dump()
                step_summaries.append(f"keys {'+'.join(ks)}")
            elif op == "scroll":
                step_summaries.append(f"scroll ({st.get('dx', 0)},{st.get('dy', 1)})")
            elif op in ("wait_ms", "wait_visual", "wait_ui"):
                step_summaries.append(op)
            else:
                raise ValueError(f"Unsupported step op at index {idx}: '{op}'")

        preview = (
            _make_approval_crop(win, bk, first_click_xy[0], first_click_xy[1])
            if (first_click_xy and gate.refresh().freedom_level == 1 and approval_id is None)
            else None
        )
        decision = _evaluate_and_gate(
            "execute_steps",
            win=win,
            approval_id=approval_id,
            action_params={"steps": steps},
            steps=step_summaries,
            preview_path=preview,
            summary=f"Run {len(steps)} steps in {win.window_class}",
            mode=mode,
            audit_details={"step_count": len(steps), "steps": step_summaries},
        )
        if not decision.allowed:
            return decision.model_dump()
        if obs_err := _check_observation(win, observation_id, require_id=uses_element_id, consume=True):
            return obs_err
        input_guard.clear_abort()
        _mark_active("execute_steps")
        executed = 0
        mons = bk.list_monitors()
        is_term = bool(TERMINAL_CLASSES.search(win.window_class))
        for st in steps:
            if gate.is_stopped() or input_guard.abort_event.is_set():
                return {
                    "ok": False,
                    "reason": "EMERGENCY_STOP_ACTIVE",
                    "executed": executed,
                    "recovery": make_recovery("EMERGENCY_STOP_ACTIVE"),
                }
            op = str(st.get("op") or "").strip().lower()
            if op == "click":
                if focus_err := _ensure_focused_and_assert(win, bk):
                    focus_err["executed"] = executed
                    return focus_err
                if st.get("element_id") is not None and (st.get("x") is None or st.get("y") is None):
                    el = _resolve_element(win, int(st["element_id"]))
                    cx = (el.norm_bbox[0] + el.norm_bbox[2]) / 2.0
                    cy = (el.norm_bbox[1] + el.norm_bbox[3]) / 2.0
                else:
                    cx, cy = float(st["x"]), float(st["y"])
                lx, ly = norm_to_window_logical(cx, cy, win)
                vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, mons)
                pointer.click(
                    str(st.get("button", "left")),
                    vx,
                    vy,
                    ew,
                    eh,
                    double=bool(st.get("double", False)),
                    wayland_display=wdisp,
                )
            elif op == "ui_do_action":
                perception.do_atspi_action(win, int(st["element_id"]), action_name=str(st.get("action", "click")))
            elif op == "type_text":
                if focus_err := _ensure_focused_and_assert(win, bk):
                    focus_err["executed"] = executed
                    return focus_err
                keyboard.type_text(
                    str(st.get("text") or ""),
                    use_clipboard=bool(st.get("use_clipboard", False)),
                    is_terminal=is_term,
                    wayland_display=wdisp,
                )
            elif op == "press_keys":
                if focus_err := _ensure_focused_and_assert(win, bk):
                    focus_err["executed"] = executed
                    return focus_err
                keyboard.press_keys([str(k) for k in (st.get("keys") or [])], wayland_display=wdisp)
            elif op == "scroll":
                if focus_err := _ensure_focused_and_assert(win, bk):
                    focus_err["executed"] = executed
                    return focus_err
                lx, ly = norm_to_window_logical(float(st.get("x", 500)), float(st.get("y", 500)), win)
                vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, mons)
                pointer.scroll(
                    float(st.get("dx", 0.0)),
                    float(st.get("dy", 1.0)),
                    vx,
                    vy,
                    ew,
                    eh,
                    wayland_display=wdisp,
                )
            elif op == "wait_ms":
                time.sleep(min(5.0, max(0.01, float(st.get("ms", 200)) / 1000.0)))
            elif op == "wait_visual":
                bk.wait_for_visual_change(win.stable_id, timeout_ms=int(st.get("timeout_ms", 3000)))
            elif op == "wait_ui":
                perception.wait_for_ui(
                    win,
                    text=st.get("text"),
                    role=st.get("role"),
                    timeout_ms=int(st.get("timeout_ms", 3000)),
                )
            executed += 1

        out: dict[str, Any] = {"ok": True, "executed": executed}
        if verify == "semantic":
            out.update(_refresh_post_action_obs(win, prev_els, "semantic"))
        elif verify == "visual":
            ts = int(time.time() * 1000)
            raw_path = gate.captures_dir / f"win_{win.stable_id}_{ts}.png"
            bk.capture_window(win.stable_id, raw_path)
            els = perception.inspect_ui(win)
            som_path = gate.captures_dir / f"som_{win.stable_id}_{ts}.png"
            out_path = perception.render_som(raw_path, els, som_path)
            snap_after = perception.get_snapshot(win.stable_id)
            out["image_path"] = str(out_path)
            out["observation_id"] = snap_after.observation_id if snap_after else ""
            out["elements"] = _format_elements(els, compact=True, limit=40)
        else:
            out.update(_refresh_post_action_obs(win, prev_els, "none"))
        return out

    @mcp.tool()
    def execute_plan(
        window_id: str,
        plan_path: str,
        start_from: int = 0,
        max_steps: int = 5000,
        checkpoint_every: int = 50,
        verify_final: str = "semantic",
        stop_on_focus_loss: bool = True,
        async_mode: str = "auto",
        mode: str | None = None,
        approval_id: str | None = None,
    ) -> dict[str, Any]:
        """Run a long scripted JSON plan (up to 5000 steps) at 0 LLM tokens with pre-flight scan & auto-async jobs.

        Auto-async: plans <= 50 steps (and <= 20s estimated) run inline; longer plans automatically run as a background
        job returning `job_id`, live Omarchy HUD `%` progress, and a desktop notification on completion/stop.
        Pass `start_from=<resume_from>` to resume an interrupted plan without replaying completed steps.
        """
        eff_mode = _active_mode(mode)
        win, bk, wdisp = _require_window(window_id, eff_mode)
        name, defaults, steps = load_plan_file(plan_path, max_steps=max_steps)

        pf = preflight_plan(
            steps,
            win=win,
            gate=gate,
            perception=perception,
            defaults=defaults,
            start_from=start_from,
        )
        if not pf["ok"]:
            dec = pf["decision"]
            gate.audit("execute_plan", dec, win=win, details={"plan": name, "failed_step": pf["failed_step"]})
            return {**dec.model_dump(), "failed_step": pf["failed_step"]}

        if lock_err := _acquire_mode_lock(eff_mode, label=f"plan:{name}"):
            return lock_err

        step_preview = [
            f"Plan: {name} ({pf['remaining_steps']} steps, ~{pf['estimated_seconds']}s)",
            f"Ops: {pf['breakdown']}",
        ]
        if start_from > 0:
            step_preview.append(f"Resuming from step {start_from}/{len(steps)}")

        decision = _evaluate_and_gate(
            "execute_plan",
            win=win,
            approval_id=approval_id,
            action_params={
                "plan_path": str(Path(plan_path).expanduser().resolve()),
                "start_from": start_from,
                "remaining_steps": pf["remaining_steps"],
                "op_counts": pf["op_counts"],
            },
            steps=step_preview,
            summary=f"Run plan '{name}' ({pf['remaining_steps']} steps, ~{pf['estimated_seconds']}s) in {win.window_class}",
            mode=eff_mode,
            audit_details={"plan": name, "steps": pf["remaining_steps"], "ops": pf["op_counts"]},
        )
        if not decision.allowed:
            return decision.model_dump()

        return plan_runner.run_plan(
            name=name,
            win=win,
            bk=bk,
            wayland_display=wdisp,
            mode=eff_mode,
            steps=steps,
            defaults=defaults,
            start_from=start_from,
            checkpoint_every=checkpoint_every,
            verify_final=verify_final,
            stop_on_focus_loss=stop_on_focus_loss,
            async_mode=async_mode,
            estimated_seconds=float(pf["estimated_seconds"]),
        )

    @mcp.tool()
    def get_plan_status(job_id: str | None = None) -> dict[str, Any]:
        """Check live progress or final result of an async execute_plan job (omit job_id for latest)."""
        info = plan_runner.get_job(job_id)
        if not info:
            return {"ok": False, "found": False, "reason": "PLAN_NOT_FOUND"}
        return {"ok": True, "found": True, **info}

    @mcp.tool()
    def cancel_plan(job_id: str | None = None) -> dict[str, Any]:
        """Cancel a running execute_plan job cleanly and release held inputs."""
        return plan_runner.cancel(job_id)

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
            gate.set_policy(human_takeover=False)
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
        data_dir = None
        runtime_dir = None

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
