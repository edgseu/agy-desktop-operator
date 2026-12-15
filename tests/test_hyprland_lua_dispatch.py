"""Tests for Hyprland 0.57+ Lua hl.dsp.* dispatchers, stdout error reporting, and XKB modifier aliases."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest

from agy_desktop_operator.backends.hyprland import HyprlandBackend, _lua_quote
from agy_desktop_operator.input.keyboard import KeyboardDriver


def test_lua_quote_escapes_quotes_and_backslashes() -> None:
    assert _lua_quote('zen-browser "https://example.com"') == '"zen-browser \\"https://example.com\\""'
    assert _lua_quote("a\\b\nc") == '"a\\\\b\\nc"'


def test_hyprland_lua_dispatch_commands_and_fallback() -> None:
    bk = HyprlandBackend()
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        bk.focus_window("0x55eca64b59a0")
        bk.launch_app("zen-browser", args=["https://www.youtube.com"])
        bk.send_shortcut("CTRL", "l", "0x55eca64b59a0")

    assert calls[0] == ["hyprctl", "dispatch", 'hl.dsp.focus({ window = "address:0x55eca64b59a0" })']
    assert calls[1] == [
        "hyprctl",
        "dispatch",
        'hl.dsp.exec_cmd("env ACCESSIBILITY_ENABLED=1 GNOME_ACCESSIBILITY=1 QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 zen-browser https://www.youtube.com")',
    ]
    assert calls[2] == [
        "hyprctl",
        "dispatch",
        'hl.dsp.send_shortcut({ mods = "CTRL", key = "l", window = "address:0x55eca64b59a0" })',
    ]

    # Verify fallback to legacy syntax on older non-Lua Hyprland
    fallback_calls: list[list[str]] = []

    def fake_legacy(cmd, **_kwargs):
        fallback_calls.append(cmd)
        if len(fallback_calls) == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="Invalid dispatcher", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    with patch("subprocess.run", side_effect=fake_legacy):
        bk.focus_window("0x123")

    assert len(fallback_calls) == 2
    assert fallback_calls[1] == ["hyprctl", "dispatch", "focuswindow", "address:0x123"]


def test_hyprctl_surfaces_stdout_error_message() -> None:
    bk = HyprlandBackend()
    with patch(
        "subprocess.run",
        return_value=subprocess.CompletedProcess(["hyprctl"], 7, stdout="error: lua syntax", stderr=""),
    ):
        with pytest.raises(RuntimeError, match="error: lua syntax"):
            bk._hyprctl(["dispatch", "bad"])


def test_keyboard_maps_xkb_modifier_names_like_control_l() -> None:
    kb = KeyboardDriver()
    captured: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        captured.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        kb.press_keys(["Control_L", "Shift_R", "l"])

    assert captured == [["wtype", "-M", "ctrl", "-M", "shift", "-k", "l", "-m", "shift", "-m", "ctrl"]]
