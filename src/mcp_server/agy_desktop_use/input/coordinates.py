"""HiDPI coordinate normalization between 0..1000, logical layout, and physical pixels."""

from __future__ import annotations

from ..models import MonitorInfo, WindowInfo


def clamp_norm(val: float) -> float:
    return max(0.0, min(1000.0, float(val)))


def norm_to_window_logical(nx: float, ny: float, win: WindowInfo) -> tuple[int, int]:
    """Convert 0..1000 window-relative coordinates to compositor logical coordinates."""
    cx = clamp_norm(nx)
    cy = clamp_norm(ny)
    lx = win.x + round((cx / 1000.0) * win.width)
    ly = win.y + round((cy / 1000.0) * win.height)
    return lx, ly


def logical_to_window_norm(lx: float, ly: float, win: WindowInfo) -> tuple[int, int, int, int] | None:
    """Convert a screen-space logical box? Helper for point -> 0..1000 window-relative."""
    if win.width <= 0 or win.height <= 0:
        return None
    nx = round(clamp_norm(((lx - win.x) / win.width) * 1000.0))
    ny = round(clamp_norm(((ly - win.y) / win.height) * 1000.0))
    return nx, ny, nx, ny


def screen_bbox_to_window_norm(
    sx: float, sy: float, sw: float, sh: float, win: WindowInfo
) -> tuple[int, int, int, int]:
    """Convert a logical screen-space bounding box (x, y, w, h) to 0..1000 window-relative (x1, y1, x2, y2)."""
    if win.width <= 0 or win.height <= 0:
        return (0, 0, 0, 0)
    x1 = round(clamp_norm(((sx - win.x) / win.width) * 1000.0))
    y1 = round(clamp_norm(((sy - win.y) / win.height) * 1000.0))
    x2 = round(clamp_norm((((sx + sw) - win.x) / win.width) * 1000.0))
    y2 = round(clamp_norm((((sy + sh) - win.y) / win.height) * 1000.0))
    return (x1, y1, max(x1, x2), max(y1, y2))


def physical_to_logical(px: float, py: float, monitor: MonitorInfo) -> tuple[int, int]:
    """Convert physical capture pixels on a monitor to compositor logical coordinates."""
    lx = monitor.x + round(px / monitor.scale)
    ly = monitor.y + round(py / monitor.scale)
    return lx, ly


def logical_to_physical(lx: float, ly: float, monitor: MonitorInfo) -> tuple[int, int]:
    """Convert compositor logical coordinates to physical capture pixels on a monitor."""
    px = round((lx - monitor.x) * monitor.scale)
    py = round((ly - monitor.y) * monitor.scale)
    return px, py


def total_logical_extent(monitors: list[MonitorInfo]) -> tuple[int, int]:
    """Compute the bounding logical extent across all active monitors."""
    if not monitors:
        return (1800, 1125)
    max_x = max(m.x + m.logical_width for m in monitors)
    max_y = max(m.y + m.logical_height for m in monitors)
    return (max(1, max_x), max(1, max_y))
