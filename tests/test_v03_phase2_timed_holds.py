"""v0.3 Phase 2 tests: timed hold_keys, hold_mouse, burst contact-sheet stitching & STOP abort."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from PIL import Image

from agy_desktop_operator.input.guard import ActiveInputRegistry
from agy_desktop_operator.input.keyboard import KeyboardDriver
from agy_desktop_operator.input.pointer import PointerDriver
from agy_desktop_operator.models import WindowInfo
from agy_desktop_operator.perception import PerceptionEngine
from agy_desktop_operator.policy import PolicyGate


def test_hold_keys_wtype_command_and_abort() -> None:
    guard = ActiveInputRegistry()
    kb = KeyboardDriver(guard=guard)
    captured_cmds: list[list[str]] = []

    def fake_popen(cmd, **kwargs):
        captured_cmds.append(cmd)
        proc = MagicMock()
        proc.pid = 99999
        proc.poll.return_value = 0
        proc.returncode = 0
        proc.communicate.return_value = ("", "")
        return proc

    with patch("subprocess.Popen", side_effect=fake_popen):
        ok = kb.hold_keys(["Shift_L", "w"], 450)

    assert ok is True
    assert captured_cmds == [["wtype", "-M", "shift", "-P", "w", "-s", "450", "-p", "w", "-m", "shift"]]

    # Simulate STOP firing while key is held -> must terminate proc and return False
    terminated = []

    def fake_running_popen(cmd, **kwargs):
        proc = MagicMock()
        proc.pid = 99998
        proc.poll.return_value = None
        proc.returncode = -15
        proc.terminate.side_effect = lambda: terminated.append(True)
        proc.communicate.return_value = ("", "")
        return proc

    guard.abort_event.set()
    with patch("subprocess.Popen", side_effect=fake_running_popen):
        ok2 = kb.hold_keys(["w"], 2000)

    assert ok2 is False
    assert terminated == [True]


def test_hold_mouse_always_releases_on_abort() -> None:
    guard = ActiveInputRegistry()
    ptr = PointerDriver(guard=guard)
    events: list[str] = []

    with (
        patch.object(ptr, "move", side_effect=lambda *a, **kw: events.append("move")),
        patch.object(ptr, "down", side_effect=lambda b, **kw: events.append(f"down:{b}")),
        patch.object(ptr, "up", side_effect=lambda b, **kw: events.append(f"up:{b}")),
    ):
        guard.abort_event.set()
        completed = ptr.hold_mouse("left", 100, 200, 1800, 1125, 3000)

    assert completed is False
    assert events == ["move", "down:left", "up:left"]


def test_burst_contact_sheet_stitches_frames_under_1280px(tmp_path: Path) -> None:
    eng = PerceptionEngine(captures_dir=tmp_path / "caps")
    frames: list[tuple[int, Path]] = []
    colors = ["#223344", "#335544", "#553344", "#444422"]
    for idx, col in enumerate(colors):
        p = tmp_path / f"f{idx}.png"
        Image.new("RGB", (800, 500), col).save(p)
        frames.append((idx * 150, p))

    out = eng.render_burst_contact_sheet(frames, tmp_path / "caps" / "sheet.png", max_width=1280)
    assert out.exists()
    with Image.open(out) as im:
        assert im.format == "PNG"
        assert im.width <= 1280
        assert im.height > 200


def test_hold_keys_hard_blocks_delete_in_file_manager(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=3)
    fm = WindowInfo(
        stable_id="fm1", address="0x1", window_class="folio", title="Files",
        pid=1, workspace_id=1, x=0, y=0, width=900, height=600, focused=True,
    )
    dec = gate.evaluate("hold_keys", win=fm, keys=["Delete"])
    assert dec.hard_blocked is True
    assert dec.recovery and dec.recovery["safe_when"] == "never_automated"
