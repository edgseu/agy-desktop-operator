"""Tests for Item List 2 improvements: approval crosshair crop, element_id click, unfocused shortcut, status.json mirror."""

import json
import os
import re
from pathlib import Path
import pytest
from PIL import Image

from agy_desktop_operator.perception import PerceptionEngine
from agy_desktop_operator.policy import PolicyGate, global_status_file


def test_render_approval_crop(tmp_path: Path) -> None:
    engine = PerceptionEngine(captures_dir=tmp_path)
    src = tmp_path / "win.png"
    out = tmp_path / "crop.jpg"
    Image.new("RGB", (1000, 800), color=(40, 40, 50)).save(src)

    res = engine.render_approval_crop(src, 500, 400, out, crop_size=320)
    assert res.exists()
    with Image.open(res) as im:
        assert im.format == "JPEG"
        assert im.size == (320, 320)


def test_global_status_mirror_updates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    status_path = tmp_path / "status.json"
    monkeypatch.setenv("AGY_DESKTOP_STATUS_FILE", str(status_path))

    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=2, mode="background", subagent_model="flash")
    gstatus = global_status_file()
    assert gstatus == status_path
    assert gstatus.exists()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["freedom_level"] == 2
    assert data["mode"] == "background"
    assert data["stopped"] is False
    assert data["server_pid"] == os.getpid()
    # Idle by default before any activity or stop/resume (active_until == 0)
    assert data["active_until"] == 0.0
    assert data["background_running"] is False

    gate.emergency_stop()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["stopped"] is True
    assert data["freedom_level"] == 0

    gate.resume()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["stopped"] is False
    # Resume restores Level 1 (Approve Steps) and briefly displays the HUD pill so user is not stranded at L0
    assert data["freedom_level"] == 1
    assert data["active_until"] > 0.0

    # Active tool sets active_until > 0, server_pid, sway_pid
    gate.mark_activity("click", ttl_seconds=15.0, background_running=True, sway_pid=4242)
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["active_tool"] == "click"
    assert data["active_until"] > 0
    assert data["background_running"] is True
    assert data["server_pid"] == os.getpid()
    assert data["sway_pid"] == 4242

    # Shutdown clears transient activity, background_running, pending approval, and PIDs
    gate.mark_shutdown()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["active_tool"] == ""
    assert data["active_until"] == 0.0
    assert data["background_running"] is False
    assert data["has_pending_approval"] is False
    assert data["server_pid"] == 0
    assert data["sway_pid"] == 0


def test_bar_widget_qml_safety_and_structure() -> None:
    qml = (
        Path(__file__).resolve().parents[1]
        / "omarchy-plugin"
        / "edgseu.agy-desktop-status"
        / "BarWidget.qml"
    ).read_text(encoding="utf-8")

    # Collapses completely when idle
    assert "visible: shouldShow" in qml
    assert "implicitWidth: shouldShow ? button.implicitWidth : 0" in qml

    # Uses native Omarchy Button inside PopupCard (not bar WidgetButton)
    popup_part = qml.split("PopupCard {", 1)[1]
    assert "Button {" in popup_part
    assert "WidgetButton {" not in popup_part

    # Does not duplicate omarchy.agents robot glyph (U+F06A9 / U+F16A3)
    assert "F06A9" not in qml
    assert "F16A3" not in qml

    # Every Text element sets Text.PlainText (Omarchy plugin UI safety)
    text_blocks = re.findall(r"\bText\s*\{([^}]*)\}", qml, flags=re.DOTALL)
    assert len(text_blocks) >= 8
    for block in text_blocks:
        assert "textFormat: Text.PlainText" in block

    # Dynamic tool names are sanitized before rendering or tooltips
    assert "function sanitizeText(" in qml
