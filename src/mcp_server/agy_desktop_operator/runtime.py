"""Shared DesktopRuntime holding backends, policy gate, perception, input drivers & helpers."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from PIL import Image

from .backends.hyprland import HyprlandBackend
from .backends.sway_headless import SwayHeadlessBackend
from .control import ControlPlaneServer
from .input.guard import ActiveInputRegistry
from .input.keyboard import KeyboardDriver
from .input.pointer import PointerDriver
from .models import PolicyDecision, UIElement, WindowInfo
from .notify import notify_approval_needed, notify_user_event
from .perception import PerceptionEngine, compute_semantic_diff, filter_elements
from .plan_runner import PlanRunner
from .policy import PolicyGate, compute_action_hash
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


def load_app_html() -> str:
    env_path = os.environ.get("AGY_DESKTOP_APP_HTML")
    p = Path(env_path) if env_path else DEFAULT_APP_HTML
    if p.exists():
        return p.read_text(encoding="utf-8")
    return "<!doctype html><html><body><h3>Desktop Control UI not built yet.</h3></body></html>"


def read_recent_audit(audit_path: Path, limit: int = 25) -> list[dict[str, Any]]:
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


def default_approval_timeout() -> float:
    raw = os.environ.get("AGY_DESKTOP_APPROVAL_TIMEOUT")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 60.0


def format_elements(
    elements: list[UIElement], *, compact: bool, query: str | None = None, limit: int = 80
) -> Any:
    subset = filter_elements(elements, query=query, limit=limit)
    if compact:
        return [e.to_compact_line() for e in subset]
    return [e.model_dump() for e in subset]


class DesktopRuntime:
    """Cohesive runtime context shared by all MCP tool modules."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        runtime_dir: Path | str | None = None,
        host_kind: str = "desktop",
        enable_app_tools: bool | None = None,
        start_control_socket: bool = False,
        approval_timeout: float | None = None,
        watch_backend: Any | None = None,
        background_backend: Any | None = None,
        pointer_driver: PointerDriver | None = None,
        keyboard_driver: KeyboardDriver | None = None,
    ) -> None:
        self.host_kind = host_kind
        self.allow_app_tools = (host_kind != "cli") if enable_app_tools is None else bool(enable_app_tools)
        self.timeout_sec = (
            default_approval_timeout() if approval_timeout is None else max(0.0, float(approval_timeout))
        )

        self.input_guard = ActiveInputRegistry()
        self.task_locks: TaskLockManager | None = None
        self.plan_runner: PlanRunner | None = None

        self.gate = PolicyGate(
            data_dir=data_dir,
            runtime_dir=runtime_dir,
            host_kind=host_kind,
            on_emergency_stop=self._on_emergency_stop,
        )
        self.task_locks = TaskLockManager(self.gate.runtime_dir)
        self.hypr = watch_backend if watch_backend is not None else HyprlandBackend()
        self.sway = (
            background_backend
            if background_backend is not None
            else SwayHeadlessBackend(data_dir=self.gate.runtime_dir, on_idle_stop=self._on_sway_idle_stop)
        )
        self.perception = PerceptionEngine(captures_dir=self.gate.captures_dir)
        self.pointer = pointer_driver if pointer_driver is not None else PointerDriver(guard=self.input_guard)
        self.keyboard = keyboard_driver if keyboard_driver is not None else KeyboardDriver(guard=self.input_guard)
        self.plan_runner = PlanRunner(
            gate=self.gate,
            perception=self.perception,
            pointer=self.pointer,
            keyboard=self.keyboard,
            input_guard=self.input_guard,
            on_job_finish=self._on_plan_finish,
        )
        self.control_server = ControlPlaneServer(
            self.gate,
            on_stop_background=self.sway.stop,
            on_refresh_preview=self.generate_preview_file,
            on_refresh_windows=self.safe_window_summaries,
            on_takeover_start=self.start_takeover,
            on_takeover_stop=self.stop_takeover,
            on_cancel_plan=self.plan_runner.cancel,
        )
        if start_control_socket:
            self.control_server.start()

    def _on_emergency_stop(self) -> None:
        if self.plan_runner:
            try:
                self.plan_runner.cancel_all()
            except Exception:
                pass
        try:
            self.input_guard.release_all()
        except Exception:
            pass
        if self.task_locks:
            try:
                self.task_locks.release_all_for_pid(os.getpid())
            except Exception:
                pass

    def _on_sway_idle_stop(self) -> None:
        self.gate.set_policy(human_takeover=False)
        self.gate.update_runtime(
            active_tool="", ttl_seconds=0.0, background_running=False, sway_pid=0, peek_running=False
        )

    def _on_plan_finish(self, job: Any) -> None:
        if self.task_locks:
            self.task_locks.release(job.mode, owner_pid=os.getpid(), only_if_transient=True)
            self.gate.update_runtime(task_locks=self.task_locks.status())

    def cleanup(self) -> None:
        for fn in (
            lambda: self.plan_runner.cancel_all() if self.plan_runner else None,
            lambda: self.input_guard.release_all(),
            lambda: self.task_locks.release_all_for_pid(os.getpid()) if self.task_locks else None,
            lambda: self.control_server.stop(),
            lambda: self.sway.stop(only_if_owned=True),
            lambda: self.gate.mark_shutdown(),
        ):
            try:
                fn()
            except Exception:
                pass

    def active_mode(self, mode: str | None = None) -> str:
        if mode in ("watch", "background"):
            return mode
        return self.gate.refresh().mode

    def backend(self, mode: str | None = None) -> tuple[Any, str | None]:
        m = self.active_mode(mode)
        return (self.sway, getattr(self.sway, "wayland_display", None)) if m == "background" else (self.hypr, None)

    def safe_window_summaries(self, mode: str | None = None) -> list[dict[str, Any]]:
        try:
            bk, _ = self.backend(mode)
            return [
                {
                    "stable_id": w.stable_id,
                    "window_class": w.window_class,
                    "title": w.title[:50],
                    "focused": w.focused,
                }
                for w in bk.list_windows()
                if not self.gate.is_window_hard_blocked(w)
            ]
        except Exception:
            return []

    def mark_active(self, tool: str, ttl_seconds: float = 15.0) -> None:
        bg_status = self.sway.status() if hasattr(self.sway, "status") else {"running": False}
        self.gate.update_runtime(
            active_tool=tool if ttl_seconds > 0 else "",
            ttl_seconds=ttl_seconds,
            background_running=bool(bg_status.get("running")),
            sway_pid=int(bg_status.get("pid") or 0),
            peek_running=bool(bg_status.get("takeover_running")),
        )

    def start_takeover(self) -> dict[str, Any]:
        if not self.sway.is_running():
            return {"ok": False, "error": "Background Sway session is not running"}

        def _on_exit() -> None:
            self.gate.set_policy(human_takeover=False)
            self.gate.update_runtime(peek_running=False)

        res = self.sway.start_takeover(on_exit=_on_exit)
        if res.get("ok"):
            self.gate.set_policy(human_takeover=True)
            self.gate.update_runtime(
                peek_running=True,
                banner_kind="info",
                banner_text="Human Take Over active — close viewer to release",
            )
        else:
            hint = res.get("install_hint") or res.get("error", "Take Over unavailable")
            notify_user_event("info", "Take Over Unavailable", f"{res.get('error', '')} ({hint})")
            self.gate.update_runtime(banner_kind="info", banner_text=str(hint)[:120], ttl_seconds=15.0)
        return res

    def stop_takeover(self) -> dict[str, Any]:
        res = self.sway.stop_takeover()
        self.gate.set_policy(human_takeover=False)
        self.gate.update_runtime(peek_running=False, banner_kind="", banner_text="")
        return res

    def generate_preview_file(self) -> dict[str, Any]:
        preview_out = self.gate.runtime_dir / "preview.jpg"
        src_png: Path | None = None
        live = False
        if hasattr(self.sway, "is_running") and self.sway.is_running():
            try:
                tmp_png = self.gate.runtime_dir / "preview_live.png"
                self.sway.capture_output(tmp_png)
                src_png = tmp_png
                live = True
            except Exception:
                src_png = None
        if src_png is None:
            files = sorted(self.gate.captures_dir.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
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

    def encode_approval_preview(self, preview_path: str | None) -> str | None:
        if not preview_path or not Path(preview_path).exists():
            return None
        data = Path(preview_path).read_bytes()
        return f"data:image/jpeg;base64,{base64.b64encode(data).decode('ascii')}"

    def make_approval_crop(self, win: WindowInfo, bk: Any, nx: float, ny: float) -> str | None:
        raw_path: Path | None = None
        try:
            ts = int(time.time() * 1000)
            raw_path = self.gate.captures_dir / f"raw_approval_{win.stable_id}_{ts}.png"
            crop_path = self.gate.captures_dir / f"approval_{win.stable_id}_{ts}.jpg"
            bk.capture_window(win.stable_id, raw_path)
            self.perception.render_approval_crop(raw_path, nx, ny, crop_path)
            return str(crop_path)
        except Exception:
            return None
        finally:
            if raw_path is not None:
                try:
                    raw_path.unlink(missing_ok=True)
                except Exception:
                    pass

    def require_window(self, window_id: str, mode: str | None = None) -> tuple[WindowInfo, Any, str | None]:
        bk, wdisp = self.backend(mode)
        win = bk.find_window(window_id)
        if not win:
            raise ValueError(f"Window '{window_id}' not found in {self.active_mode(mode)} mode")
        return win, bk, wdisp

    def ensure_focused_and_assert(self, win: WindowInfo, bk: Any) -> dict[str, Any] | None:
        active = bk.get_active_window()
        if not active or active.stable_id != win.stable_id:
            bk.focus_window(win.address)
            time.sleep(0.08)
            active = bk.get_active_window()
        try:
            self.gate.assert_focus_lock(win.stable_id, active)
            return None
        except RuntimeError as exc:
            return {
                "ok": False,
                "allowed": False,
                "reason": "FOCUS_LOCK_ABORT",
                "detail": str(exc),
                "recovery": make_recovery("FOCUS_LOCK_ABORT", window_id=win.stable_id, hint=str(exc)),
            }

    def acquire_mode_lock(
        self,
        mode: str | None = None,
        label: str = "",
        wait_seconds: float = 10.0,
        *,
        explicit: bool = False,
    ) -> dict[str, Any] | None:
        assert self.task_locks is not None
        eff_mode = self.active_mode(mode)
        res = self.task_locks.acquire(
            eff_mode,
            owner_pid=os.getpid(),
            host_kind=self.host_kind,
            label=label,
            ttl_seconds=90.0,
            wait_seconds=wait_seconds,
            explicit=explicit,
        )
        if not res.get("ok"):
            return res
        self.gate.update_runtime(task_locks=self.task_locks.status())
        return None

    def release_transient_lock(self, mode: str | None = None) -> None:
        if not self.task_locks:
            return
        eff_mode = self.active_mode(mode)
        res = self.task_locks.release(eff_mode, owner_pid=os.getpid(), only_if_transient=True)
        if res.get("released"):
            self.gate.update_runtime(task_locks=self.task_locks.status())

    def check_observation(
        self,
        win: WindowInfo,
        observation_id: str | None,
        *,
        require_id: bool = False,
        consume: bool = True,
    ) -> dict[str, Any] | None:
        ok, err_reason, hint = self.perception.validate_and_consume_observation(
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

    def resolve_element(self, win: WindowInfo, element_id: int) -> UIElement:
        snap = self.perception.get_snapshot(win.stable_id)
        els = snap.elements if snap else self.perception.inspect_ui(win)
        match = next((e for e in els if e.element_id == element_id), None)
        if not match:
            els = self.perception.inspect_ui(win)
            match = next((e for e in els if e.element_id == element_id), None)
        if not match:
            raise ValueError(f"element_id {element_id} not found in {win.window_class}")
        return match

    def refresh_post_action_obs(
        self, win: WindowInfo, prev_els: list[UIElement], verify: str
    ) -> dict[str, Any]:
        if verify == "semantic":
            time.sleep(0.15)
            curr = self.perception.inspect_ui(win)
            snap = self.perception.get_snapshot(win.stable_id)
            return {
                "observation_id": snap.observation_id if snap else "",
                "diff": compute_semantic_diff(prev_els, curr),
            }
        snap = self.perception.issue_observation(win, elements=prev_els)
        return {"observation_id": snap.observation_id}

    def capture_burst_frames(
        self,
        win: WindowInfo,
        bk: Any,
        duration_ms: int,
        burst_frames: int,
        done_event: threading.Event,
    ) -> tuple[str | None, list[int]]:
        count = max(0, min(6, int(burst_frames)))
        if count <= 0:
            return None, []
        interval_s = max(0.04, (duration_ms / 1000.0) / max(1, count))
        captured: list[tuple[int, Path]] = []
        t0 = time.monotonic()
        with tempfile.TemporaryDirectory() as tmpdir:
            tpath = Path(tmpdir)
            for idx in range(count):
                if self.gate.is_stopped() or self.input_guard.abort_event.is_set():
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
                        if len(captured) < count:
                            final_ms = round((time.monotonic() - t0) * 1000)
                            fp_end = tpath / "f_end.png"
                            try:
                                bk.capture_window(win.stable_id, fp_end)
                                captured.append((final_ms, fp_end))
                            except Exception:
                                pass
                        break
            if not captured:
                return None, []
            ts = int(time.time() * 1000)
            out_path = self.gate.captures_dir / f"burst_{win.stable_id}_{ts}.png"
            self.perception.render_burst_contact_sheet(captured, out_path)
            return str(out_path), [ms for ms, _ in captured]

    def evaluate_and_gate(
        self,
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
        on_heartbeat: Any | None = None,
    ) -> PolicyDecision:
        """Single authoritative policy gate with in-tool blocking Level 1 approval."""
        decision = self.gate.evaluate(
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

        if decision.needs_approval and approval_id is None and self.timeout_sec > 0 and decision.approval_id:
            self.gate.update_runtime(
                active_tool=f"awaiting:{tool}",
                ttl_seconds=self.timeout_sec + 5.0,
                windows=self.safe_window_summaries(mode),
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
            decision = self.gate.wait_for_approval(
                approval_id=decision.approval_id,
                action_hash=action_hash,
                timeout_seconds=self.timeout_sec,
                on_heartbeat=on_heartbeat,
            )

        self.gate.audit(tool, decision, win=win, details=audit_details)
        return decision

    async def evaluate_and_gate_async(
        self,
        tool: str,
        *,
        ctx: Any | None = None,
        **kwargs: Any,
    ) -> PolicyDecision:
        """Async wrapper around evaluate_and_gate that emits MCP progress heartbeats during blocking Level 1 waits."""
        loop = asyncio.get_running_loop()
        total = max(1.0, self.timeout_sec)

        def _hb(remaining: float) -> None:
            if ctx is None:
                return
            elapsed = max(0.0, total - remaining)
            try:
                asyncio.run_coroutine_threadsafe(
                    ctx.report_progress(
                        progress=round(elapsed, 1),
                        total=round(total, 1),
                        message=f"Waiting for Level 1 human approval ({round(remaining)}s left)...",
                    ),
                    loop,
                )
            except Exception:
                pass

        return await asyncio.to_thread(self.evaluate_and_gate, tool, on_heartbeat=_hb if ctx else None, **kwargs)
