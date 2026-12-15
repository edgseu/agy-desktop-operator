"""Tests for HiDPI coordinate normalization."""

from agy_desktop_operator.input.coordinates import (
    logical_to_physical,
    norm_to_window_logical,
    physical_to_logical,
    screen_bbox_to_window_norm,
    total_logical_extent,
)
from agy_desktop_operator.models import MonitorInfo, WindowInfo


def test_edp1_hidpi_conversions() -> None:
    mon = MonitorInfo(name="eDP-1", width=2880, height=1800, scale=1.6, x=0, y=0, focused=True)
    assert mon.logical_width == 1800
    assert mon.logical_height == 1125
    assert total_logical_extent([mon]) == (1800, 1125)

    assert physical_to_logical(1440, 900, mon) == (900, 562)
    assert logical_to_physical(900, 562, mon) == (1440, 899)


def test_window_norm_conversions() -> None:
    win = WindowInfo(
        stable_id="w1",
        address="0x1",
        window_class="easyeffects",
        title="Easy Effects",
        pid=1,
        workspace_id=1,
        x=100,
        y=50,
        width=1000,
        height=800,
    )
    assert norm_to_window_logical(500, 500, win) == (600, 450)
    assert screen_bbox_to_window_norm(350, 250, 500, 400, win) == (250, 250, 750, 750)
