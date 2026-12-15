"""Batched step execution (execute_steps) and long unattended plan tools (execute_plan, get_plan_status, cancel_plan)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

from fastmcp import Context, FastMCP

from ..plan_runner import load_plan_file, preflight_plan
from ..runtime import DesktopRuntime, format_elements


def register_plan_tools(mcp: FastMCP, rt: DesktopRuntime) -> None:
    """Register batched and long-running plan tools."""

    @mcp.tool()
    async def execute_steps(
        window_id: str,
        steps: list[dict[str, Any]],
        observation_id: str | None = None,
        verify: str = "semantic",
        mode: str | None = None,
        approval_id: str | None = None,
        ctx: Context | None = None,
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
        eff_mode = rt.active_mode(mode)
        win, bk, wdisp = rt.require_window(window_id, eff_mode)
        uses_element_id = any(
            str(s.get("op") or "").lower() in ("ui_do_action", "click") and s.get("element_id") is not None
            for s in steps
        )
        if obs_err := rt.check_observation(win, observation_id, require_id=uses_element_id, consume=False):
            return obs_err

        # Pre-validate hard safety blocks for EVERY step via shared preflight_plan.
        pf = preflight_plan(
            steps,
            win=win,
            gate=rt.gate,
            perception=rt.perception,
            defaults={},
            start_from=0,
        )
        if not pf["ok"]:
            dec = pf["decision"]
            rt.gate.audit("execute_steps", dec, win=win, details={"failed_step": pf["failed_step"]})
            return dec.model_dump()

        # Build concise human-readable summaries + optional first-click preview for Level 1 approval.
        snap = rt.perception.get_snapshot(win.stable_id)
        prev_els = list(snap.elements) if snap else []
        step_summaries: list[str] = []
        first_click_xy: tuple[float, float] | None = None
        for st in steps:
            op = str(st.get("op") or "").strip().lower()
            if op == "click":
                el_name = ""
                if st.get("element_id") is not None and (st.get("x") is None or st.get("y") is None):
                    el = rt.resolve_element(win, int(st["element_id"]))
                    el_name = el.name
                    cx = (el.norm_bbox[0] + el.norm_bbox[2]) / 2.0
                    cy = (el.norm_bbox[1] + el.norm_bbox[3]) / 2.0
                else:
                    cx, cy = float(st["x"]), float(st["y"])
                if first_click_xy is None:
                    first_click_xy = (cx, cy)
                step_summaries.append(f"click {el_name or f'({cx:.0f},{cy:.0f})'}")
            elif op == "ui_do_action":
                eid = int(st["element_id"])
                el_name = next((e.name for e in prev_els if e.element_id == eid), "")
                step_summaries.append(f"atspi {st.get('action', 'click')} #{eid} ({el_name})")
            elif op == "type_text":
                txt = str(st.get("text") or "")
                step_summaries.append(f"type {len(txt)} chars")
            elif op == "press_keys":
                ks = [str(k) for k in (st.get("keys") or [])]
                step_summaries.append(f"keys {'+'.join(ks)}")
            elif op == "scroll":
                step_summaries.append(f"scroll ({st.get('dx', 0)},{st.get('dy', 1)})")
            else:
                step_summaries.append(op)

        preview = (
            rt.make_approval_crop(win, bk, first_click_xy[0], first_click_xy[1])
            if (first_click_xy and rt.gate.refresh().freedom_level == 1 and approval_id is None)
            else None
        )
        decision = await rt.evaluate_and_gate_async(
            "execute_steps",
            ctx=ctx,
            win=win,
            approval_id=approval_id,
            action_params={"steps": steps},
            steps=step_summaries,
            preview_path=preview,
            summary=f"Run {len(steps)} steps in {win.window_class}",
            mode=eff_mode,
            audit_details={"step_count": len(steps), "steps": step_summaries},
        )
        if not decision.allowed:
            return decision.model_dump()
        if lock_err := rt.acquire_mode_lock(eff_mode, label=f"execute_steps:{win.window_class}"):
            return lock_err
        try:
            if obs_err := rt.check_observation(win, observation_id, require_id=uses_element_id, consume=True):
                return obs_err

            assert rt.plan_runner is not None
            res = await asyncio.to_thread(
                rt.plan_runner.run_plan,
                name=f"steps:{win.window_class}",
                win=win,
                bk=bk,
                wayland_display=wdisp,
                mode=eff_mode,
                steps=steps,
                defaults={},
                start_from=0,
                checkpoint_every=max(1, len(steps)),
                verify_final=verify,
                stop_on_focus_loss=True,
                async_mode="inline",
                estimated_seconds=float(pf["estimated_seconds"]),
            )
            out: dict[str, Any] = {
                "ok": bool(res.get("ok")),
                "executed": int(res.get("executed", 0)),
            }
            if not out["ok"]:
                out["reason"] = res.get("reason", "PLAN_FAILED")
                if res.get("recovery"):
                    out["recovery"] = res["recovery"]
                return out
            nested = res.get("result") or {}
            out.update(nested)
            if verify == "visual":
                snap_after = rt.perception.get_snapshot(win.stable_id)
                if snap_after:
                    out["elements"] = format_elements(snap_after.elements, compact=True, limit=40)
            return out
        finally:
            rt.release_transient_lock(eff_mode)

    @mcp.tool()
    async def execute_plan(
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
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Run a long scripted JSON plan (up to 5000 steps) at 0 LLM tokens with pre-flight scan & auto-async jobs.

        Auto-async: plans <= 50 steps (and <= 20s estimated) run inline; longer plans automatically run as a background
        job returning `job_id`, live Omarchy HUD `%` progress, and a desktop notification on completion/stop.
        Pass `start_from=<resume_from>` to resume an interrupted plan without replaying completed steps.
        """
        eff_mode = rt.active_mode(mode)
        win, bk, wdisp = rt.require_window(window_id, eff_mode)
        name, defaults, steps = load_plan_file(plan_path, max_steps=max_steps)

        pf = preflight_plan(
            steps,
            win=win,
            gate=rt.gate,
            perception=rt.perception,
            defaults=defaults,
            start_from=start_from,
        )
        if not pf["ok"]:
            dec = pf["decision"]
            rt.gate.audit("execute_plan", dec, win=win, details={"plan": name, "failed_step": pf["failed_step"]})
            return {**dec.model_dump(), "failed_step": pf["failed_step"]}

        step_preview = [
            f"Plan: {name} ({pf['remaining_steps']} steps, ~{pf['estimated_seconds']}s)",
            f"Ops: {pf['breakdown']}",
        ]
        if start_from > 0:
            step_preview.append(f"Resuming from step {start_from}/{len(steps)}")

        plan_sha256 = hashlib.sha256(
            json.dumps(steps[start_from:], sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()

        decision = await rt.evaluate_and_gate_async(
            "execute_plan",
            ctx=ctx,
            win=win,
            approval_id=approval_id,
            action_params={
                "plan_path": str(Path(plan_path).expanduser().resolve()),
                "plan_sha256": plan_sha256,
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
        if lock_err := rt.acquire_mode_lock(eff_mode, label=f"plan:{name}"):
            return lock_err

        assert rt.plan_runner is not None
        return await asyncio.to_thread(
            rt.plan_runner.run_plan,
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
        assert rt.plan_runner is not None
        info = rt.plan_runner.get_job(job_id)
        if not info:
            return {"ok": False, "found": False, "reason": "PLAN_NOT_FOUND"}
        return {"ok": True, "found": True, **info}

    @mcp.tool()
    def cancel_plan(job_id: str | None = None) -> dict[str, Any]:
        """Cancel a running execute_plan job cleanly and release held inputs."""
        assert rt.plan_runner is not None
        return rt.plan_runner.cancel(job_id)
