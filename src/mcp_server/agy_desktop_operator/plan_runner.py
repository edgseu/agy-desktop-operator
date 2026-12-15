"""Long unattended desktop plan runner (pre-flight scan, auto-async jobs, streaming wl-vptr & HUD progress)."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .input.coordinates import logical_to_virtual_pointer, norm_to_window_logical
from .input.guard import ActiveInputRegistry
from .input.keyboard import KeyboardDriver
from .input.pointer import PointerDriver
from .models import PolicyDecision, WindowInfo
from .notify import notify_user_event
from .perception import PerceptionEngine, compute_semantic_diff
from .policy import PolicyGate, is_file_manager_window, is_terminal_window
from .recovery import make_recovery

ALLOWED_PLAN_OPS = {
    "move",
    "click",
    "drag",
    "scroll",
    "hold_keys",
    "hold_mouse",
    "type_text",
    "press_keys",
    "ui_do_action",
    "wait_ms",
    "wait_visual",
    "wait_ui",
}

INLINE_STEP_THRESHOLD = 50
INLINE_SECONDS_THRESHOLD = 20.0
MAX_PLAN_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap on JSON plan files


@dataclass
class PlanJob:
    job_id: str
    name: str
    window_id: str
    window_class: str
    mode: str
    total_steps: int
    start_from: int = 0
    executed: int = 0
    status: str = "running"  # running | completed | cancelled | stopped | failed
    reason: str = ""
    recovery: dict[str, Any] | None = None
    result: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def to_status_dict(self) -> dict[str, Any]:
        done = self.start_from + self.executed
        pct = min(100, round((done / max(1, self.total_steps)) * 100))
        return {
            "job_id": self.job_id,
            "name": self.name,
            "window_id": self.window_id,
            "window_class": self.window_class,
            "mode": self.mode,
            "status": self.status,
            "executed": self.executed,
            "resume_from": done if self.status != "completed" else self.total_steps,
            "total_steps": self.total_steps,
            "pct": pct,
            "reason": self.reason,
            "recovery": self.recovery,
            "elapsed_seconds": round((self.finished_at or time.time()) - self.started_at, 2),
            "result": self.result,
        }


def load_plan_file(plan_path: str | Path, *, max_steps: int = 5000) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    p = Path(plan_path).expanduser()
    if not p.exists() or not p.is_file():
        raise ValueError(f"Plan file not found: {p}")
    size = p.stat().st_size
    if size > MAX_PLAN_FILE_BYTES:
        raise ValueError(f"Plan file too large ({size} bytes; max {MAX_PLAN_FILE_BYTES} bytes)")
    raw = json.loads(p.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        name = p.stem
        defaults: dict[str, Any] = {}
        steps = raw
    elif isinstance(raw, dict):
        name = str(raw.get("name") or p.stem)[:80]
        defaults = dict(raw.get("defaults") or {})
        steps = raw.get("steps")
    else:
        raise ValueError("Plan JSON must be a list of step objects or a dict containing 'steps'")

    if not isinstance(steps, list) or not steps:
        raise ValueError("Plan must contain at least 1 step")
    if len(steps) > max_steps:
        raise ValueError(f"Plan has {len(steps)} steps, exceeding max_steps={max_steps}")
    return name, defaults, steps


def preflight_plan(
    steps: list[dict[str, Any]],
    *,
    win: WindowInfo,
    gate: PolicyGate,
    perception: PerceptionEngine,
    defaults: dict[str, Any] | None = None,
    start_from: int = 0,
) -> dict[str, Any]:
    """Validate every step against hard safety blocks and compute op counts & estimated duration."""
    if start_from < 0 or start_from >= len(steps):
        raise ValueError(f"start_from={start_from} out of range for {len(steps)} steps")

    snap = perception.get_snapshot(win.stable_id)
    prev_els = list(snap.elements) if snap else []
    op_counts: Counter[str] = Counter()
    est_ms = 0.0
    step_delay_ms = max(0.0, float((defaults or {}).get("step_delay_ms", 0)))
    is_term = is_terminal_window(win)
    term_buf = gate.get_terminal_buffer(win.stable_id) if is_term else ""
    plan_buf = ""

    for idx in range(start_from, len(steps)):
        st = steps[idx]
        if not isinstance(st, dict):
            raise ValueError(f"Step {idx} is not an object")
        op = str(st.get("op") or "").strip().lower()
        if op not in ALLOWED_PLAN_OPS:
            raise ValueError(f"Unsupported op '{op}' at step {idx}")
        op_counts[op] += 1
        est_ms += step_delay_ms

        if op == "click":
            el_name = ""
            if st.get("element_id") is not None:
                el = next((e for e in prev_els if e.element_id == int(st["element_id"])), None)
                el_name = el.name if el else ""
            if reason := gate.check_hard_blocks("click", win=win, element_name=el_name or None):
                return {"ok": False, "failed_step": idx, "decision": PolicyDecision(allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason))}
            est_ms += 45.0
        elif op == "ui_do_action":
            eid = int(st["element_id"])
            el_name = next((e.name for e in prev_els if e.element_id == eid), "")
            if reason := gate.check_hard_blocks("ui_do_action", win=win, element_name=el_name or None):
                return {"ok": False, "failed_step": idx, "decision": PolicyDecision(allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason))}
            est_ms += 40.0
        elif op == "type_text":
            txt = str(st.get("text") or "")
            candidates = (txt, (plan_buf + txt)[-256:], (term_buf + txt)[-256:]) if is_term else (txt,)
            for scan_txt in candidates:
                if reason := gate.check_hard_blocks("type_text", win=win, text=scan_txt):
                    return {"ok": False, "failed_step": idx, "decision": PolicyDecision(allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason))}
            if is_term:
                if "\n" in txt or "\r" in txt:
                    tail = re.split(r"[\r\n]+", txt)[-1][-128:]
                    term_buf = tail
                    plan_buf = tail
                else:
                    term_buf = (term_buf + txt)[-128:]
                    plan_buf = (plan_buf + txt)[-128:]
            est_ms += 60.0 + len(txt) * 3.0
        elif op in ("press_keys", "hold_keys"):
            ks = [str(k) for k in (st.get("keys") or [])]
            if reason := gate.check_hard_blocks(op, win=win, keys=ks):
                return {"ok": False, "failed_step": idx, "decision": PolicyDecision(allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason))}
            if is_term:
                frag, clears = PolicyGate._keys_to_terminal_fragment(ks)
                if clears:
                    term_buf = ""
                    plan_buf = ""
                elif frag:
                    term_buf = (term_buf + frag)[-128:]
                    plan_buf = (plan_buf + frag)[-128:]
                    for scan_txt in (plan_buf, term_buf):
                        if reason := gate.check_hard_blocks("type_text", win=win, text=scan_txt):
                            return {"ok": False, "failed_step": idx, "decision": PolicyDecision(allowed=False, reason=reason, hard_blocked=True, recovery=make_recovery(reason))}
            est_ms += float(st.get("duration_ms", 300)) if op == "hold_keys" else 50.0
        elif op == "drag":
            est_ms += 40.0 + int(st.get("steps", 12)) * 9.0
        elif op == "hold_mouse":
            est_ms += float(st.get("duration_ms", 300)) + 30.0
        elif op == "wait_ms":
            est_ms += min(10000.0, max(0.0, float(st.get("ms", 100))))
        elif op in ("wait_visual", "wait_ui"):
            est_ms += min(5000.0, float(st.get("timeout_ms", 2000))) * 0.5
        else:
            est_ms += 25.0

    remaining = len(steps) - start_from
    breakdown = ", ".join(f"{cnt} {op}" for op, cnt in op_counts.most_common(4))
    return {
        "ok": True,
        "remaining_steps": remaining,
        "op_counts": dict(op_counts),
        "breakdown": breakdown,
        "estimated_seconds": round(est_ms / 1000.0, 1),
    }


class PlanRunner:
    def __init__(
        self,
        *,
        gate: PolicyGate,
        perception: PerceptionEngine,
        pointer: PointerDriver,
        keyboard: KeyboardDriver,
        input_guard: ActiveInputRegistry,
        on_job_finish: Callable[[PlanJob], None] | None = None,
    ) -> None:
        self.gate = gate
        self.perception = perception
        self.pointer = pointer
        self.keyboard = keyboard
        self.input_guard = input_guard
        self.on_job_finish = on_job_finish
        self._lock = threading.RLock()
        self._jobs: dict[str, PlanJob] = {}
        self._active_job_id: str | None = None

    def get_job(self, job_id: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            jid = job_id or self._active_job_id
            if not jid or jid not in self._jobs:
                return None
            return self._jobs[jid].to_status_dict()

    def cancel(self, job_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            jid = job_id or self._active_job_id
            if not jid or jid not in self._jobs:
                return {"ok": True, "cancelled": False, "reason": "no_active_plan"}
            job = self._jobs[jid]
            job.cancel_event.set()
            return {"ok": True, "cancelled": True, "job_id": jid}

    def cancel_all(self) -> None:
        with self._lock:
            for job in self._jobs.values():
                if job.status == "running":
                    job.cancel_event.set()

    def run_plan(
        self,
        *,
        name: str,
        win: WindowInfo,
        bk: Any,
        wayland_display: str | None,
        mode: str,
        steps: list[dict[str, Any]],
        defaults: dict[str, Any],
        start_from: int = 0,
        checkpoint_every: int = 50,
        verify_final: str = "semantic",
        stop_on_focus_loss: bool = True,
        async_mode: str = "auto",
        estimated_seconds: float = 0.0,
    ) -> dict[str, Any]:
        remaining = len(steps) - start_from
        run_async = (
            async_mode == "async"
            or (
                async_mode == "auto"
                and (remaining > INLINE_STEP_THRESHOLD or estimated_seconds > INLINE_SECONDS_THRESHOLD)
            )
        )

        job = PlanJob(
            job_id=f"plan-{uuid.uuid4().hex[:8]}",
            name=name,
            window_id=win.stable_id,
            window_class=win.window_class,
            mode=mode,
            total_steps=len(steps),
            start_from=start_from,
        )
        with self._lock:
            self._jobs[job.job_id] = job
            self._active_job_id = job.job_id

        def _execute() -> dict[str, Any]:
            self.input_guard.clear_abort()
            snap_before = self.perception.get_snapshot(win.stable_id)
            prev_els = list(snap_before.elements) if snap_before else []
            mons = bk.list_monitors()
            is_term = is_terminal_window(win)
            is_fm = is_file_manager_window(win)
            step_delay_s = max(0.0, float(defaults.get("step_delay_ms", 0)) / 1000.0)
            last_focus_check = 0.0
            last_hud_update = 0.0

            def _ensure_focus() -> bool:
                nonlocal last_focus_check
                now = time.monotonic()
                if (now - last_focus_check) < 0.12:
                    return True
                last_focus_check = now
                active = bk.get_active_window()
                if not active or active.stable_id != win.stable_id:
                    if stop_on_focus_loss and job.executed > 0:
                        job.status = "stopped"
                        job.reason = "FOCUS_LOCK_ABORT"
                        job.recovery = make_recovery("FOCUS_LOCK_ABORT", window_id=win.stable_id)
                        return False
                    bk.focus_window(win.address)
                    time.sleep(0.08)
                    active = bk.get_active_window()
                    if not active or active.stable_id != win.stable_id:
                        job.status = "stopped"
                        job.reason = "FOCUS_LOCK_ABORT"
                        job.recovery = make_recovery("FOCUS_LOCK_ABORT", window_id=win.stable_id)
                        return False
                return True

            def _push_hud(force: bool = False) -> None:
                nonlocal last_hud_update
                now = time.monotonic()
                if not force and (now - last_hud_update) < 0.8:
                    return
                last_hud_update = now
                done = job.start_from + job.executed
                pct = min(100, round((done / max(1, job.total_steps)) * 100))
                self.gate.update_runtime(
                    active_tool=f"plan:{pct}%",
                    ttl_seconds=30.0,
                    plan_progress={
                        "job_id": job.job_id,
                        "name": job.name[:40],
                        "current": done,
                        "total": job.total_steps,
                        "pct": pct,
                    },
                )

            _push_hud(force=True)
            try:
                with self.pointer.open_batch(wayland_display=wayland_display) as batch:
                    for idx in range(start_from, len(steps)):
                        if self.gate.is_stopped() or self.input_guard.abort_event.is_set():
                            job.status = "stopped"
                            job.reason = "EMERGENCY_STOP_ACTIVE"
                            job.recovery = make_recovery("EMERGENCY_STOP_ACTIVE")
                            break
                        if job.cancel_event.is_set():
                            job.status = "cancelled"
                            job.reason = "PLAN_CANCELLED"
                            job.recovery = make_recovery("PLAN_CANCELLED", hint=f"Plan cancelled at step {idx}.")
                            break
                        if mode == "background" and self.gate.refresh().human_takeover:
                            job.status = "stopped"
                            job.reason = "HUMAN_TAKEOVER_ACTIVE"
                            job.recovery = make_recovery("HUMAN_TAKEOVER_ACTIVE")
                            break

                        st = steps[idx]
                        op = str(st.get("op") or "").strip().lower()

                        if op in ("move", "click", "drag", "scroll", "hold_mouse", "type_text", "press_keys", "hold_keys"):
                            if not _ensure_focus():
                                break

                        if op == "move":
                            lx, ly = norm_to_window_logical(float(st["x"]), float(st["y"]), win)
                            vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, mons)
                            batch.move(vx, vy, ew, eh)
                        elif op == "click":
                            if st.get("element_id") is not None and (st.get("x") is None or st.get("y") is None):
                                snap_cur = self.perception.get_snapshot(win.stable_id)
                                els = snap_cur.elements if snap_cur else self.perception.inspect_ui(win)
                                match = next((e for e in els if e.element_id == int(st["element_id"])), None)
                                if not match:
                                    raise ValueError(f"Step {idx}: element_id {st['element_id']} not found")
                                if is_fm:
                                    if hb := self.gate.check_hard_blocks("click", win=win, element_name=match.name):
                                        job.status = "stopped"
                                        job.reason = hb
                                        job.recovery = make_recovery(hb)
                                        break
                                cx = (match.norm_bbox[0] + match.norm_bbox[2]) / 2.0
                                cy = (match.norm_bbox[1] + match.norm_bbox[3]) / 2.0
                            else:
                                cx, cy = float(st["x"]), float(st["y"])
                            lx, ly = norm_to_window_logical(cx, cy, win)
                            vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, mons)
                            batch.click(
                                str(st.get("button", "left")),
                                vx,
                                vy,
                                ew,
                                eh,
                                double=bool(st.get("double", False)),
                            )
                        elif op == "drag":
                            lx1, ly1 = norm_to_window_logical(float(st["x1"]), float(st["y1"]), win)
                            lx2, ly2 = norm_to_window_logical(float(st["x2"]), float(st["y2"]), win)
                            vx1, vy1, ew, eh = logical_to_virtual_pointer(lx1, ly1, mons)
                            vx2, vy2, _, _ = logical_to_virtual_pointer(lx2, ly2, mons)
                            batch.drag(vx1, vy1, vx2, vy2, ew, eh, steps=int(st.get("steps", 12)))
                        elif op == "scroll":
                            lx, ly = norm_to_window_logical(float(st.get("x", 500)), float(st.get("y", 500)), win)
                            vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, mons)
                            batch.scroll(float(st.get("dx", 0.0)), float(st.get("dy", 1.0)), vx, vy, ew, eh)
                        elif op == "hold_mouse":
                            lx, ly = norm_to_window_logical(float(st["x"]), float(st["y"]), win)
                            vx, vy, ew, eh = logical_to_virtual_pointer(lx, ly, mons)
                            ok = self.pointer.hold_mouse(
                                str(st.get("button", "left")),
                                vx,
                                vy,
                                ew,
                                eh,
                                int(st.get("duration_ms", 300)),
                                wayland_display=wayland_display,
                                stop_check=lambda: self.gate.is_stopped() or job.cancel_event.is_set(),
                            )
                            if not ok:
                                if job.cancel_event.is_set() and not self.gate.is_stopped():
                                    job.status = "cancelled"
                                    job.reason = "PLAN_CANCELLED"
                                    job.recovery = make_recovery("PLAN_CANCELLED", hint=f"Plan cancelled at step {idx}.")
                                else:
                                    job.status = "stopped"
                                    job.reason = "EMERGENCY_STOP_ACTIVE"
                                    job.recovery = make_recovery("EMERGENCY_STOP_ACTIVE")
                                break
                        elif op == "hold_keys":
                            ok = self.keyboard.hold_keys(
                                [str(k) for k in (st.get("keys") or [])],
                                int(st.get("duration_ms", 300)),
                                wayland_display=wayland_display,
                                stop_check=lambda: self.gate.is_stopped() or job.cancel_event.is_set(),
                            )
                            if not ok:
                                if job.cancel_event.is_set() and not self.gate.is_stopped():
                                    job.status = "cancelled"
                                    job.reason = "PLAN_CANCELLED"
                                    job.recovery = make_recovery("PLAN_CANCELLED", hint=f"Plan cancelled at step {idx}.")
                                else:
                                    job.status = "stopped"
                                    job.reason = "EMERGENCY_STOP_ACTIVE"
                                    job.recovery = make_recovery("EMERGENCY_STOP_ACTIVE")
                                break
                        elif op == "ui_do_action":
                            eid = int(st["element_id"])
                            if is_fm:
                                snap_cur = self.perception.get_snapshot(win.stable_id)
                                els = snap_cur.elements if snap_cur else self.perception.inspect_ui(win)
                                match = next((e for e in els if e.element_id == eid), None)
                                if match:
                                    if hb := self.gate.check_hard_blocks("ui_do_action", win=win, element_name=match.name):
                                        job.status = "stopped"
                                        job.reason = hb
                                        job.recovery = make_recovery(hb)
                                        break
                            self.perception.do_atspi_action(
                                win, eid, action_name=str(st.get("action", "click"))
                            )
                        elif op == "type_text":
                            txt = str(st.get("text") or "")
                            self.keyboard.type_text(
                                txt,
                                use_clipboard=bool(st.get("use_clipboard", False)),
                                is_terminal=is_term,
                                wayland_display=wayland_display,
                            )
                            if is_term:
                                self.gate.record_terminal_text(win.stable_id, txt)
                        elif op == "press_keys":
                            ks = [str(k) for k in (st.get("keys") or [])]
                            self.keyboard.press_keys(ks, wayland_display=wayland_display)
                            if is_term:
                                self.gate.record_terminal_keys(win.stable_id, ks)
                        elif op == "wait_ms":
                            ms = min(10000.0, max(1.0, float(st.get("ms", 100))))
                            deadline = time.monotonic() + (ms / 1000.0)
                            while time.monotonic() < deadline:
                                if self.gate.is_stopped() or job.cancel_event.is_set():
                                    break
                                time.sleep(min(0.05, max(0.005, deadline - time.monotonic())))
                        elif op == "wait_visual":
                            _sc = lambda: self.gate.is_stopped() or job.cancel_event.is_set()
                            try:
                                bk.wait_for_visual_change(
                                    win.stable_id, timeout_ms=int(st.get("timeout_ms", 3000)), stop_check=_sc
                                )
                            except TypeError:
                                bk.wait_for_visual_change(win.stable_id, timeout_ms=int(st.get("timeout_ms", 3000)))
                        elif op == "wait_ui":
                            self.perception.wait_for_ui(
                                win,
                                text=st.get("text"),
                                role=st.get("role"),
                                timeout_ms=int(st.get("timeout_ms", 3000)),
                                stop_check=lambda: self.gate.is_stopped() or job.cancel_event.is_set(),
                            )

                        job.executed += 1
                        if step_delay_s > 0:
                            time.sleep(step_delay_s)
                        if (job.executed % max(1, checkpoint_every)) == 0:
                            _push_hud(force=True)
                        else:
                            _push_hud(force=False)
                    else:
                        job.status = "completed"
                        job.reason = "completed"
            except Exception as exc:
                job.status = "failed"
                job.reason = str(exc)
                job.recovery = make_recovery("PLAN_FAILED", window_id=win.stable_id, hint=str(exc))
            finally:
                job.finished_at = time.time()
                self.gate.update_runtime(active_tool="", ttl_seconds=6.0, clear_plan_progress=True)

            # Post-plan verification
            if job.status == "completed":
                if verify_final == "semantic":
                    curr_els = self.perception.inspect_ui(win)
                    snap_after = self.perception.get_snapshot(win.stable_id)
                    job.result = {
                        "observation_id": snap_after.observation_id if snap_after else "",
                        "diff": compute_semantic_diff(prev_els, curr_els),
                    }
                elif verify_final == "visual":
                    ts = int(time.time() * 1000)
                    raw_path = self.gate.captures_dir / f"win_{win.stable_id}_{ts}.png"
                    bk.capture_window(win.stable_id, raw_path)
                    els = self.perception.inspect_ui(win)
                    som_path = self.gate.captures_dir / f"som_{win.stable_id}_{ts}.png"
                    out_path = self.perception.render_som(raw_path, els, som_path)
                    snap_after = self.perception.get_snapshot(win.stable_id)
                    job.result = {
                        "image_path": str(out_path),
                        "observation_id": snap_after.observation_id if snap_after else "",
                    }
                else:
                    snap_after = self.perception.issue_observation(win)
                    job.result = {"observation_id": snap_after.observation_id}

            if run_async:
                if job.status == "completed":
                    notify_user_event("completed", f"Plan Complete: {job.name}", f"Finished {job.executed}/{job.total_steps} steps in {win.window_class}.")
                else:
                    notify_user_event("blocked", f"Plan Stopped: {job.name}", f"Stopped at step {job.start_from + job.executed}/{job.total_steps} ({job.reason}).")

            if self.on_job_finish:
                try:
                    self.on_job_finish(job)
                except Exception:
                    pass

            summary = job.to_status_dict()
            summary["ok"] = job.status == "completed"
            return summary

        if run_async:
            threading.Thread(target=_execute, name=f"agy-{job.job_id}", daemon=True).start()
            return {
                "ok": True,
                "async": True,
                "status": "running",
                "job_id": job.job_id,
                "name": job.name,
                "total_steps": job.total_steps,
                "start_from": start_from,
                "estimated_seconds": estimated_seconds,
                "hint": f"Plan running in background. Poll get_plan_status('{job.job_id}') or watch Omarchy HUD progress.",
            }

        return _execute()
