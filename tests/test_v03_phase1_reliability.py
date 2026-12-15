"""v0.3 Phase 1 tests: safe release on STOP, independent watch/background task locks, observation_id & recovery."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

from agy_desktop_operator.input.guard import ActiveInputRegistry
from agy_desktop_operator.models import UIElement, WindowInfo
from agy_desktop_operator.perception import PerceptionEngine
from agy_desktop_operator.policy import PolicyGate
from agy_desktop_operator.recovery import make_recovery
from agy_desktop_operator.task_lock import TaskLockManager


def _win(stable_id: str = "w1", x: int = 0, y: int = 0, w: int = 1000, h: int = 700) -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address=f"0x{stable_id}",
        window_class="zen",
        initial_class="zen",
        title="YouTube",
        pid=1234,
        workspace_id=1,
        x=x,
        y=y,
        width=w,
        height=h,
        focused=True,
    )


def test_observation_id_strict_for_element_id_and_stale_detection(tmp_path: Path) -> None:
    eng = PerceptionEngine(captures_dir=tmp_path / "caps")
    w = _win()
    el = UIElement(element_id=1, role="button", name="Play", norm_bbox=(10, 10, 100, 50))
    snap1 = eng.issue_observation(w, elements=[el])
    assert snap1.observation_id == "obs-1"

    # Missing observation_id rejected when require_id=True (element_id actions)
    ok, reason, _ = eng.validate_and_consume_observation(w, None, require_id=True)
    assert not ok and reason == "MISSING_OBSERVATION_ID"

    # Missing observation_id allowed when require_id=False (raw coords)
    ok, reason, _ = eng.validate_and_consume_observation(w, None, require_id=False)
    assert ok and reason is None

    # Valid observation_id succeeds once and is consumed
    ok, reason, _ = eng.validate_and_consume_observation(w, snap1.observation_id, require_id=True, consume=True)
    assert ok and reason is None

    # Reusing a consumed observation_id fails with STALE_OBSERVATION
    ok, reason, _ = eng.validate_and_consume_observation(w, snap1.observation_id, require_id=True, consume=True)
    assert not ok and reason == "STALE_OBSERVATION"

    # Geometry shift invalidates observation_id
    snap2 = eng.issue_observation(w, elements=[el])
    assert snap2.observation_id == "obs-2"
    moved_win = _win(x=200, y=0)
    ok, reason, hint = eng.validate_and_consume_observation(moved_win, snap2.observation_id, require_id=True)
    assert not ok and reason == "STALE_OBSERVATION"
    assert "geometry" in (hint or "").lower()

    # Superseded observation_id fails
    snap3 = eng.issue_observation(w, elements=[el])
    ok, reason, _ = eng.validate_and_consume_observation(w, snap2.observation_id, require_id=True)
    assert not ok and reason == "STALE_OBSERVATION"
    ok, reason, _ = eng.validate_and_consume_observation(w, snap3.observation_id, require_id=True)
    assert ok and reason is None


def test_independent_watch_and_background_task_locks_and_crash_recovery(tmp_path: Path) -> None:
    mgr = TaskLockManager(tmp_path / "rt")
    my_pid = os.getpid()
    # Spawn a tiny alive child process to act as a second real PID
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"])
    try:
        r_watch = mgr.acquire("watch", owner_pid=my_pid, host_kind="desktop", label="Desktop task")
        assert r_watch["ok"] is True

        # Independent lock: second PID CAN acquire `background` while first holds `watch`!
        r_bg = mgr.acquire("background", owner_pid=other.pid, host_kind="cli", label="CLI sway task")
        assert r_bg["ok"] is True

        # Contention on same mode (`watch`) fails cleanly with TASK_OWNED + structured recovery
        r_conflict = mgr.acquire("watch", owner_pid=other.pid, host_kind="cli", wait_seconds=0.0)
        assert r_conflict["ok"] is False
        assert r_conflict["reason"] == "TASK_OWNED"
        assert r_conflict["recovery"]["actor"] == "agent"
        assert r_conflict["recovery"]["next_action"] == "wait_or_yield"

        # Same owner refreshing succeeds
        r_refresh = mgr.acquire("watch", owner_pid=my_pid, host_kind="desktop")
        assert r_refresh["ok"] is True

        # Crash recovery: kill `other`, then `my_pid` automatically reclaims `background` lock!
        other.terminate()
        other.wait(timeout=3)
        r_reclaim = mgr.acquire("background", owner_pid=my_pid, host_kind="desktop")
        assert r_reclaim["ok"] is True
        assert r_reclaim["lock"]["owner_pid"] == my_pid
    finally:
        if other.poll() is None:
            other.kill()
            other.wait()


def test_active_input_registry_releases_procs_and_buttons_on_emergency_stop(tmp_path: Path) -> None:
    fake_vptr = tmp_path / "wl-vptr"
    fake_vptr.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_vptr.chmod(0o755)

    guard = ActiveInputRegistry(vptr_binary=fake_vptr)
    gate = PolicyGate(data_dir=tmp_path / "d", runtime_dir=tmp_path / "r", on_emergency_stop=guard.release_all)

    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
    guard.register_proc(sleeper)
    guard.mark_button_down("left", "wayland-2")

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    with patch("subprocess.run", side_effect=fake_run):
        gate.emergency_stop()

    assert guard.abort_event.is_set()
    assert sleeper.poll() is not None  # subprocess terminated!
    assert guard.active_counts() == {"procs": 0, "held_buttons": 0}
    assert calls == [[str(fake_vptr), "up", "left"]]


def test_structured_recovery_payloads_on_policy_blocks(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    w = _win()

    gate.set_policy(freedom_level=0)
    d0 = gate.evaluate("click", win=w)
    assert d0.recovery and d0.recovery["actor"] == "human"
    assert d0.recovery["next_action"] == "raise_freedom_level_in_hud"

    gate.set_policy(freedom_level=2, scoped_windows=["other-app"])
    d2 = gate.evaluate("click", win=w)
    assert d2.recovery and d2.recovery["next_action"] == "scope_window_in_hud"

    polkit = _win(stable_id="pk")
    polkit.window_class = "omarchy.polkit"
    dh = gate.evaluate("click", win=polkit)
    assert dh.hard_blocked and dh.recovery and dh.recovery["safe_when"] == "never_automated"

    rec = make_recovery("FOCUS_LOCK_ABORT", window_id="w1")
    assert rec["tool"] == "focus_window" and rec["do_not_retry_blindly"] is True
