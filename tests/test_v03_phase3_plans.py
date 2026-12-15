"""v0.3 Phase 3 tests: wl-vptr --batch protocol, execute_plan pre-flight, inline & auto-async jobs & cancellation."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

from agy_desktop_operator.input.guard import ActiveInputRegistry
from agy_desktop_operator.input.keyboard import KeyboardDriver
from agy_desktop_operator.input.pointer import PointerDriver
from agy_desktop_operator.models import MonitorInfo, WindowInfo
from agy_desktop_operator.perception import PerceptionEngine
from agy_desktop_operator.plan_runner import PlanRunner, load_plan_file, preflight_plan
from agy_desktop_operator.policy import PolicyGate


def _win(cls: str = "gimp") -> WindowInfo:
    return WindowInfo(
        stable_id="w-paint",
        address="0xpaint",
        window_class=cls,
        initial_class=cls,
        title="Canvas",
        pid=2222,
        workspace_id=1,
        x=0,
        y=0,
        width=1200,
        height=800,
        focused=True,
    )


def _mock_backend(win: WindowInfo):
    bk = MagicMock()
    bk.get_active_window.return_value = win
    bk.list_monitors.return_value = [MonitorInfo(name="eDP-1", width=2880, height=1800, scale=1.6)]
    return bk


def test_preflight_blocks_hard_blocked_step_before_step_zero(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path / "d", runtime_dir=tmp_path / "r")
    gate.set_policy(freedom_level=3)
    perc = PerceptionEngine(captures_dir=tmp_path / "caps")
    term = _win(cls="ghostty")

    steps = [{"op": "wait_ms", "ms": 10}] * 10 + [{"op": "type_text", "text": "sudo rm -rf /tmp/x"}]
    pf = preflight_plan(steps, win=term, gate=gate, perception=perc)
    assert pf["ok"] is False
    assert pf["failed_step"] == 10
    assert pf["decision"].hard_blocked is True
    assert pf["decision"].recovery["safe_when"] == "never_automated"


def test_execute_plan_inline_short_and_auto_async_long_with_cancel(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path / "d", runtime_dir=tmp_path / "r")
    gate.set_policy(freedom_level=3)
    perc = PerceptionEngine(captures_dir=tmp_path / "caps")
    guard = ActiveInputRegistry()
    ptr = PointerDriver(binary_path=tmp_path / "missing-vptr", guard=guard)
    kb = KeyboardDriver(guard=guard)
    runner = PlanRunner(gate=gate, perception=perc, pointer=ptr, keyboard=kb, input_guard=guard)

    win = _win()
    bk = _mock_backend(win)

    # 1. Short plan (<= 50 steps) runs INLINE and completes cleanly
    short_plan = tmp_path / "short.json"
    short_plan.write_text(
        json.dumps({"name": "Short test", "steps": [{"op": "wait_ms", "ms": 5} for _ in range(5)]}),
        encoding="utf-8",
    )
    name, defaults, steps = load_plan_file(short_plan)
    pf = preflight_plan(steps, win=win, gate=gate, perception=perc, defaults=defaults)
    assert pf["ok"] is True

    res_inline = runner.run_plan(
        name=name,
        win=win,
        bk=bk,
        wayland_display=None,
        mode="watch",
        steps=steps,
        defaults=defaults,
        verify_final="none",
        async_mode="auto",
        estimated_seconds=pf["estimated_seconds"],
    )
    assert res_inline["ok"] is True
    assert res_inline["status"] == "completed"
    assert res_inline["executed"] == 5
    assert res_inline["result"]["observation_id"].startswith("obs-")

    # 2. Long plan (> 50 steps) auto-switches to ASYNC job, updates HUD progress, and supports cancel + resume_from
    long_plan = tmp_path / "long.json"
    long_plan.write_text(
        json.dumps({"name": "Long Paint", "steps": [{"op": "wait_ms", "ms": 20} for _ in range(80)]}),
        encoding="utf-8",
    )
    lname, ldef, lsteps = load_plan_file(long_plan)
    lpf = preflight_plan(lsteps, win=win, gate=gate, perception=perc, defaults=ldef)
    res_async = runner.run_plan(
        name=lname,
        win=win,
        bk=bk,
        wayland_display=None,
        mode="watch",
        steps=lsteps,
        defaults=ldef,
        checkpoint_every=5,
        verify_final="none",
        async_mode="auto",
        estimated_seconds=lpf["estimated_seconds"],
    )
    assert res_async["ok"] is True
    assert res_async["async"] is True
    job_id = res_async["job_id"]

    # Wait briefly for a few steps to run, then cancel
    time.sleep(0.15)
    runner.cancel(job_id)
    deadline = time.monotonic() + 3.0
    st = runner.get_job(job_id)
    while st and st["status"] == "running" and time.monotonic() < deadline:
        time.sleep(0.05)
        st = runner.get_job(job_id)

    assert st is not None
    assert st["status"] == "cancelled"
    assert 0 < st["resume_from"] < 80
