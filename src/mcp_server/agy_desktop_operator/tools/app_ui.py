"""Antigravity MCP App resource, panel tool, and conditional human-only app_* tools."""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from ..control import notify_peer_sockets
from ..notify import notify_emergency_stop
from ..runtime import (
    APP_ONLY_META,
    APP_URI,
    PANEL_META,
    DesktopRuntime,
    load_app_html,
    read_recent_audit,
)


def register_app_ui_tools(mcp: FastMCP, rt: DesktopRuntime) -> None:
    @mcp.resource(
        APP_URI,
        name="Desktop Control",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def desktop_control_html() -> str:
        return load_app_html()

    def _current_plan_progress() -> dict[str, Any] | None:
        if rt.plan_runner:
            job = rt.plan_runner.get_job()
            if job and job.get("status") == "running":
                return {
                    "job_id": job["job_id"],
                    "name": job["name"],
                    "current": job.get("resume_from", job.get("executed", 0)),
                    "total": job["total_steps"],
                    "pct": job["pct"],
                }
        return rt.gate._runtime.get("plan_progress")

    @mcp.tool(name="desktop_control_panel", title="Desktop Control", meta=PANEL_META)
    def desktop_control_panel(note: str | None = None) -> dict[str, Any]:
        """Open or refresh the Desktop Control UI panel (or show HUD instructions in CLI)."""
        s = rt.gate.refresh()
        wins = rt.safe_window_summaries()
        rt.gate.update_runtime(active_tool="desktop_control_panel", ttl_seconds=30.0, windows=wins)
        return {
            **s.model_dump(),
            "host_kind": rt.host_kind,
            "app_tools_enabled": rt.allow_app_tools,
            "stopped": rt.gate.is_stopped(),
            "background_session": rt.sway.status(),
            "plan_progress": _current_plan_progress(),
            "task_locks": rt.task_locks.status() if rt.task_locks else {},
            "windows": wins,
            "audit_entries": read_recent_audit(rt.gate.audit_path),
            "approval_preview_uri": rt.encode_approval_preview(
                s.pending_approval.preview_path if s.pending_approval else None
            ),
            "note": note
            or (
                "CLI host detected: policy mutations are locked to the Omarchy bar HUD and `agy-desktop` CLI."
                if not rt.allow_app_tools
                else None
            ),
        }

    if not rt.allow_app_tools:
        return

    @mcp.tool(meta=APP_ONLY_META)
    def app_get_state(include_windows: bool = False) -> dict[str, Any]:
        """Human-only: get full Desktop Control state (avoids idle hyprctl polling unless include_windows=True or Level 2)."""
        s = rt.gate.refresh()
        should_query_wins = bool(include_windows or s.freedom_level == 2 or s.pending_approval is not None)
        if should_query_wins:
            wins = rt.safe_window_summaries()
            rt.gate._runtime["windows"] = wins
        else:
            wins = list(rt.gate._runtime.get("windows") or [])
        return {
            **s.model_dump(),
            "host_kind": rt.host_kind,
            "stopped": rt.gate.is_stopped(),
            "background_session": rt.sway.status(),
            "plan_progress": _current_plan_progress(),
            "task_locks": rt.task_locks.status() if rt.task_locks else {},
            "windows": wins,
            "audit_entries": read_recent_audit(rt.gate.audit_path),
            "approval_preview_uri": rt.encode_approval_preview(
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
        s = rt.gate.set_policy(
            freedom_level=freedom_level,
            mode=mode,
            subagent_model=subagent_model,
            scoped_windows=scoped_windows,
            read_clipboard_level=read_clipboard_level,
        )
        notify_peer_sockets(rt.gate.runtime_dir, "wakeup")
        return s.model_dump()

    @mcp.tool(meta=APP_ONLY_META)
    def app_resolve_approval(
        approval_id: str, approved: bool, trust_app: bool = False
    ) -> dict[str, Any]:
        """Human-only: approve, trust-app (promote to L2), or deny a pending Level 1 action."""
        res = rt.gate.resolve_approval(approval_id, approved=approved, trust_app=trust_app).model_dump()
        notify_peer_sockets(rt.gate.runtime_dir, "wakeup")
        return res

    @mcp.tool(meta=APP_ONLY_META)
    def app_emergency_stop() -> dict[str, Any]:
        """Human-only: trigger EMERGENCY STOP."""
        st = rt.gate.emergency_stop()
        notify_emergency_stop()
        notify_peer_sockets(rt.gate.runtime_dir, "abort_inputs")
        return st.model_dump()

    @mcp.tool(meta=APP_ONLY_META)
    def app_resume() -> dict[str, Any]:
        """Human-only: clear EMERGENCY STOP."""
        res = rt.gate.resume().model_dump()
        notify_peer_sockets(rt.gate.runtime_dir, "wakeup")
        return res

    @mcp.tool(meta=APP_ONLY_META)
    def app_stop_background() -> dict[str, Any]:
        """Human-only: stop the Headless Sway background session."""
        res = rt.sway.stop()
        rt.gate.set_policy(human_takeover=False)
        rt.gate.update_runtime(
            active_tool="", ttl_seconds=0.0, background_running=False, sway_pid=0, peek_running=False
        )
        return res

    @mcp.tool(meta=APP_ONLY_META)
    def app_get_preview() -> dict[str, Any]:
        """Human-only: return latest (or live Background Sway) screenshot as a compressed JPEG data URI."""
        return rt.generate_preview_file()

    @mcp.tool(meta=APP_ONLY_META)
    def app_toggle_scope(scope: str, alt_keys: list[str] | None = None) -> dict[str, Any]:
        """Human-only: toggle a single window/class in Level 2 scoped_windows without clobbering other scopes."""
        res = rt.gate.toggle_scope(scope, alt_keys=alt_keys).model_dump()
        notify_peer_sockets(rt.gate.runtime_dir, "wakeup")
        return res

    @mcp.tool(meta=APP_ONLY_META)
    def app_cancel_plan(job_id: str | None = None) -> dict[str, Any]:
        """Human-only: cancel a running execute_plan job."""
        return rt.plan_runner.cancel(job_id) if rt.plan_runner else {"ok": True, "cancelled": False}

    @mcp.tool(meta=APP_ONLY_META)
    def app_takeover_start() -> dict[str, Any]:
        """Human-only: open 1-click Take Over viewer for Background Sway."""
        return rt.start_takeover()

    @mcp.tool(meta=APP_ONLY_META)
    def app_takeover_stop() -> dict[str, Any]:
        """Human-only: close Take Over viewer and release human hold."""
        return rt.stop_takeover()
