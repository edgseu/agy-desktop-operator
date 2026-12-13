"""Tests for Item List 2 improvements: approval crosshair crop, element_id click, unfocused shortcut, status.json mirror."""

import json
from pathlib import Path
from PIL import Image

from agy_desktop_use.perception import PerceptionEngine
from agy_desktop_use.policy import PolicyGate, global_status_file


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


def test_global_status_mirror_updates(tmp_path: Path) -> None:
    gate = PolicyGate(data_dir=tmp_path)
    gate.set_policy(freedom_level=2, mode="background", subagent_model="flash")
    gstatus = global_status_file()
    assert gstatus.exists()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["freedom_level"] == 2
    assert data["mode"] == "background"
    assert data["stopped"] is False

    gate.emergency_stop()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["stopped"] is True

    gate.resume()
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["stopped"] is False

    # Idle by default (active_until == 0)
    assert data["active_until"] == 0.0
    assert data["background_running"] is False

    # Active tool sets active_until > 0
    gate.mark_activity("click", ttl_seconds=15.0, background_running=True)
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["active_tool"] == "click"
    assert data["active_until"] > 0
    assert data["background_running"] is True

    # Clearing activity resets active_until to 0
    gate.mark_activity("", ttl_seconds=0.0, background_running=False)
    data = json.loads(gstatus.read_text(encoding="utf-8"))
    assert data["active_until"] == 0.0
    assert data["background_running"] is False
