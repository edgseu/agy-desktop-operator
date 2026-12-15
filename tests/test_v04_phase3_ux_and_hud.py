"""v0.4 Phase 3 regression tests: Resume UX, L3 escalation wakeup, trust-app un-scoping, HUD hardening & MCP App parity."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from agy_desktop_operator.models import WindowInfo
from agy_desktop_operator.policy import PolicyGate, compute_action_hash
from agy_desktop_operator.server import create_server


def _win(stable_id: str = "win-1", cls: str = "brave-browser") -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address=f"0x{stable_id}",
        window_class=cls,
        initial_class=cls,
        title="Browser",
        pid=1234,
        workspace_id=1,
        x=0,
        y=0,
        width=1200,
        height=800,
        focused=True,
    )


def _tool_json(res: Any) -> dict[str, Any]:
    if res.structured_content is not None:
        return res.structured_content
    txt = next((c.text for c in res.content if getattr(c, "type", "") == "text"), "{}")
    return json.loads(txt)


def test_resume_restores_level_1_and_brief_hud_ttl(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path / "d", runtime_dir=tmp_path / "r")
    gate.set_policy(freedom_level=2)
    gate.emergency_stop()
    assert gate.refresh().freedom_level == 0
    assert gate.is_stopped() is True

    resumed = gate.resume()
    assert resumed.stopped is False
    assert resumed.freedom_level == 1
    st = json.loads(gate.status_path.read_text(encoding="utf-8"))
    assert st["freedom_level"] == 1
    assert st["active_until"] > time.time()


def test_raising_freedom_level_to_3_unblocks_waiting_approval(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path / "d", runtime_dir=tmp_path / "r")
    gate.set_policy(freedom_level=1)
    w = _win()
    params = {"x": 500.0, "y": 500.0}
    dec = gate.evaluate("click", win=w, action_params=params, summary="Click button")
    assert dec.needs_approval and dec.approval_id
    ahash = compute_action_hash("click", w.stable_id, params)

    result_box: dict[str, Any] = {}

    def _waiter() -> None:
        result_box["dec"] = gate.wait_for_approval(dec.approval_id or "", ahash, timeout_seconds=3.0)

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()
    time.sleep(0.1)
    gate.set_policy(freedom_level=3)
    t.join(timeout=2.0)

    assert result_box["dec"].allowed is True
    assert result_box["dec"].reason == "escalated_by_user"
    assert gate.refresh().pending_approval is None


def test_trust_app_can_be_unscoped_cleanly_in_one_toggle(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path / "d", runtime_dir=tmp_path / "r")
    gate.set_policy(freedom_level=1)
    w = _win(stable_id="brave-42", cls="brave-browser")
    dec = gate.evaluate("click", win=w, action_params={"x": 10, "y": 10})
    assert dec.approval_id

    gate.resolve_approval(dec.approval_id, approved=True, trust_app=True)
    assert gate.refresh().scoped_windows == ["brave-browser"]

    # Single toggle removes it completely (even if legacy state had both stable_id and window_class)
    gate.set_policy(scoped_windows=["brave-42", "brave-browser", "firefox"])
    st = gate.toggle_scope("brave-browser", alt_keys=["brave-42"])
    assert st.scoped_windows == ["firefox"]


def test_app_get_state_includes_plan_progress_and_skips_hyprctl_when_idle(tmp_path: Path) -> None:
    list_calls = 0

    class _CountingBackend:
        def list_windows(self) -> list[WindowInfo]:
            nonlocal list_calls
            list_calls += 1
            return [_win()]

    srv = create_server(data_dir=tmp_path, host_kind="desktop", watch_backend=_CountingBackend())
    srv._agy_gate.set_policy(freedom_level=1, mode="watch")

    async def _run() -> None:
        # Idle poll (include_windows=False at Level 1 with no pending approval) must NOT call hyprctl
        st1 = _tool_json(await srv.call_tool("app_get_state", {"include_windows": False}))
        assert list_calls == 0
        assert "plan_progress" in st1
        assert "task_locks" in st1

        # Explicit refresh queries live windows
        st2 = _tool_json(await srv.call_tool("app_get_state", {"include_windows": True}))
        assert list_calls == 1
        assert len(st2["windows"]) == 1

        # v0.4 app_* parity tools are registered for desktop host
        names = {t.name for t in await srv.list_tools()}
        assert {"app_cancel_plan", "app_takeover_start", "app_takeover_stop", "app_toggle_scope"} <= names

    asyncio.run(_run())


def test_bar_widget_qml_queues_ctl_and_clears_has_plan_on_dead_server() -> None:
    repo = Path(__file__).resolve().parents[1]
    qml = (repo / "omarchy-plugin" / "edgseu.agy-desktop-status" / "BarWidget.qml").read_text(encoding="utf-8")
    assert "property var ctlQueue: []" in qml
    assert "function drainCtlQueue()" in qml
    assert "root.hasPlan" in qml
    assert 'path: root.dataDir + "/hud"' in qml
    # Liveness probe resets hasPlan on dead serverPid
    assert "root.hasPlan = false" in qml

    html = (repo / "src" / "ui" / "dist" / "index.html").read_text(encoding="utf-8")
    assert "app_cancel_plan" in html
    assert "app_takeover_start" in html
    assert "app_toggle_scope" in html
    assert "Active Task Locks" in html
