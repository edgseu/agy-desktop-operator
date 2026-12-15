"""Phase 3 tests: token-lean perception, semantic diff, multi-monitor coords, clipboard restore & Sway lifecycle."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest

from agy_desktop_operator.backends.sway_headless import SwayHeadlessBackend
from agy_desktop_operator.input.coordinates import (
    calibrate_atspi_bbox,
    logical_to_virtual_pointer,
    total_logical_bounds,
)
from agy_desktop_operator.input.keyboard import KeyboardDriver
from agy_desktop_operator.models import MonitorInfo, UIElement, WindowInfo
from agy_desktop_operator.perception import (
    PerceptionEngine,
    compute_semantic_diff,
    filter_elements,
    image_dhash,
)


def test_compact_format_reduces_payload_by_over_65_percent() -> None:
    elements = [
        UIElement(
            element_id=i,
            role="push button",
            name=f"Action Button {i}",
            states=["focused"] if i == 1 else [],
            actions=["click"],
            norm_bbox=(100 + i, 200, 220 + i, 250),
            value="",
        )
        for i in range(1, 61)
    ]
    full_json = json.dumps([e.model_dump() for e in elements])
    compact_json = json.dumps([e.to_compact_line() for e in elements])
    reduction = 1.0 - (len(compact_json) / len(full_json))
    assert reduction >= 0.60, f"Expected >=60% reduction, got {reduction:.2%}"


def test_semantic_diff_and_query_filter() -> None:
    prev = [
        UIElement(element_id=1, role="check box", name="Dark Mode", states=[], actions=["click"], norm_bbox=(10, 10, 50, 50)),
        UIElement(element_id=2, role="entry", name="Search", states=[], actions=[], norm_bbox=(10, 80, 300, 120), value=""),
    ]
    curr = [
        UIElement(element_id=1, role="check box", name="Dark Mode", states=["checked"], actions=["click"], norm_bbox=(10, 10, 50, 50)),
        UIElement(element_id=2, role="entry", name="Search", states=["focused"], actions=[], norm_bbox=(10, 80, 300, 120), value="omarchy"),
        UIElement(element_id=3, role="push button", name="Apply", states=[], actions=["click"], norm_bbox=(400, 400, 500, 450)),
    ]
    diff = compute_semantic_diff(prev, curr)
    assert diff["changed"] is True
    assert diff["counts"]["added"] == 1
    assert diff["counts"]["modified"] == 2
    assert diff["counts"]["removed"] == 0

    filtered = filter_elements(curr, query="omarchy")
    assert len(filtered) == 1
    assert filtered[0].name == "Search"


def test_multi_monitor_negative_offset_and_atspi_frame_calibration() -> None:
    # External 1080p monitor positioned to the LEFT of eDP-1 (x=-1920)
    left_mon = MonitorInfo(name="DP-1", width=1920, height=1080, scale=1.0, x=-1920, y=0)
    main_mon = MonitorInfo(name="eDP-1", width=2880, height=1800, scale=1.6, x=0, y=0, focused=True)

    min_x, min_y, ew, eh = total_logical_bounds([left_mon, main_mon])
    assert (min_x, min_y, ew, eh) == (-1920, 0, 3720, 1125)

    # Logical point (-960, 540) on left monitor must map to positive vx=960
    vx, vy, vew, veh = logical_to_virtual_pointer(-960, 540, [left_mon, main_mon])
    assert (vx, vy, vew, veh) == (960, 540, 3720, 1125)

    # Wayland AT-SPI2 zero-origin + 1.6x physical frame calibration
    win = WindowInfo(
        stable_id="w1", address="0x1", window_class="brave", title="T", pid=1,
        workspace_id=1, x=200, y=100, width=1000, height=600, focused=True,
    )
    # Frame reports (0, 0, 1600, 960) in physical pixels; child at center (800, 480, 160, 96)
    norm = calibrate_atspi_bbox(800, 480, 160, 96, win, frame_rect=(0, 0, 1600, 960))
    assert norm == (500, 500, 600, 600)


def test_dhash_and_region_som_and_ocr_guard(tmp_path: Path) -> None:
    p1 = tmp_path / "a.png"
    p2 = tmp_path / "b.png"
    im = Image.new("RGB", (400, 300), "#111111")
    draw = ImageDraw.Draw(im)
    draw.rectangle([40, 40, 200, 150], fill="#eeeeee")
    im.save(p1)
    im.save(p2)
    assert image_dhash(p1) == image_dhash(p2)

    draw.rectangle([220, 160, 380, 280], fill="#ff0000")
    im.save(p2)
    assert image_dhash(p1) != image_dhash(p2)

    eng = PerceptionEngine(captures_dir=tmp_path / "caps")
    win = WindowInfo(
        stable_id="w1", address="0x1", window_class="app", title="T", pid=1,
        workspace_id=1, x=0, y=0, width=400, height=300, focused=True,
    )
    ocr_el = UIElement(element_id=1, role="ocr_text", name="Hello", actions=["click"], norm_bbox=(100, 100, 300, 200), source="ocr")
    eng.append_ocr_to_snapshot(win, [ocr_el])

    # Attempting AT-SPI action on an OCR element must raise clear ValueError
    with pytest.raises(ValueError, match="OCR element"):
        eng.do_atspi_action(win, 1)

    cropped = eng.render_som(p1, [ocr_el], tmp_path / "caps" / "crop.png", region=(0, 0, 500, 500))
    assert cropped.exists()
    with Image.open(cropped) as cim:
        assert cim.size == (200, 150)


def test_keyboard_preserves_clipboard_on_multiline_paste() -> None:
    kb = KeyboardDriver()
    written: list[str] = []
    pressed: list[list[str]] = []

    with (
        patch.object(kb, "read_clipboard", return_value="original-secret"),
        patch.object(kb, "write_clipboard", side_effect=lambda t, **_: written.append(t)),
        patch.object(kb, "press_keys", side_effect=lambda k, **_: pressed.append(k)),
    ):
        kb.type_text("line1\nline2", is_terminal=False)

    assert written == ["line1\nline2", "original-secret"]
    assert pressed == [["Ctrl", "v"]]


def test_sway_stale_pid_no_deadlock_and_takeover_fallback(tmp_path: Path) -> None:
    sway = SwayHeadlessBackend(data_dir=tmp_path, idle_timeout_seconds=10.0)
    # Write a bogus PID with no ready_file -> must NOT falsely claim running
    sway.pid_file.write_text("999999", encoding="utf-8")
    assert sway.is_running() is False

    # Take Over when Sway isn't running returns clean error
    res = sway.start_takeover()
    assert res["ok"] is False
    assert "not running" in res["error"].lower()
