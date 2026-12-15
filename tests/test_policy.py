"""Tests for PolicyGate: Freedom Levels, Hard Blocks, Focus-Lock, and Kill Switch."""

from pathlib import Path
import pytest

from agy_desktop_operator.models import WindowInfo
from agy_desktop_operator.policy import PolicyGate


def make_win(cls: str = "foot", title: str = "terminal", stable_id: str = "win1") -> WindowInfo:
    return WindowInfo(
        stable_id=stable_id,
        address="0x123",
        window_class=cls,
        initial_class=cls,
        title=title,
        pid=1000,
        workspace_id=1,
        x=0,
        y=0,
        width=800,
        height=600,
        focused=True,
    )


def test_freedom_levels_and_subagent_model(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    win = make_win("easyeffects", "Easy Effects")

    # Default is Level 1
    assert gate.state.freedom_level == 1
    assert gate.state.subagent_model == "inherit"

    # Level 0: read-only allowed, click blocked
    gate.set_policy(freedom_level=0, subagent_model="flash")
    assert gate.state.subagent_model == "flash"
    assert gate.evaluate("capture_window", win=win).allowed is True
    d0 = gate.evaluate("click", win=win)
    assert d0.allowed is False
    assert d0.reason == "BLOCKED_BY_LEVEL_0_OBSERVE"

    # Level 1: needs approval, then succeeds once approved
    gate.set_policy(freedom_level=1)
    d1 = gate.evaluate("click", win=win, summary="Click preset")
    assert d1.allowed is False
    assert d1.needs_approval is True
    assert d1.approval_id is not None

    gate.resolve_approval(d1.approval_id, approved=True)
    d1_ok = gate.evaluate("click", win=win, approval_id=d1.approval_id)
    assert d1_ok.allowed is True

    # Level 2: scoped_windows enforced
    gate.set_policy(freedom_level=2, scoped_windows=["easyeffects"])
    assert gate.evaluate("click", win=win).allowed is True
    other = make_win("brave-origin", "Brave", stable_id="win2")
    assert gate.evaluate("click", win=other).allowed is False


def test_hard_blocks_at_level_3(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=3)

    # Sudo / root / polkit
    assert gate.evaluate("launch_app", command="sudo pacman -Syu").hard_blocked is True
    assert gate.evaluate("launch_app", command="pkexec bash").hard_blocked is True
    polkit_win = make_win("omarchy.polkit", "Authenticate")
    assert gate.evaluate("click", win=polkit_win).hard_blocked is True

    term = make_win("foot", "foot")
    assert gate.evaluate("type_text", win=term, text="sudo su -").hard_blocked is True
    assert gate.evaluate("type_text", win=term, text="rm -rf ~/Documents").hard_blocked is True
    assert gate.evaluate("type_text", win=term, text="gio trash file.txt").hard_blocked is True

    # Safe terminal command allowed at Level 3
    assert gate.evaluate("type_text", win=term, text="ls -la").allowed is True

    # File manager delete key & UI button
    fm = make_win("folio", "Folio")
    assert gate.evaluate("press_keys", win=fm, keys=["Delete"]).hard_blocked is True
    assert gate.evaluate("ui_do_action", win=fm, element_name="Move to Trash").hard_blocked is True

    # Password managers & lock screen
    pw = make_win("1password", "1Password")
    assert gate.evaluate("capture_window", win=pw).hard_blocked is True
    lock = make_win("hyprlock", "Lock")
    assert gate.evaluate("click", win=lock).hard_blocked is True


def test_kill_switch_and_focus_lock(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=3)
    win = make_win("easyeffects", "Easy Effects", stable_id="win1")

    gate.emergency_stop()
    assert gate.is_stopped() is True
    assert gate.evaluate("click", win=win).reason == "EMERGENCY_STOP_ACTIVE"

    gate.resume()
    gate.set_policy(freedom_level=3)
    assert gate.evaluate("click", win=win).allowed is True

    # Focus-lock
    other = make_win("brave-origin", "Brave", stable_id="win2")
    with pytest.raises(RuntimeError, match="FOCUS_LOCK_ABORT"):
        gate.assert_focus_lock("win1", other)
