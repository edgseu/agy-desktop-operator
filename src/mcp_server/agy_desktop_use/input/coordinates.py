"""HiDPI & multi-monitor coordinate normalization between 0..1000, logical layout, and physical pixels."""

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
    """Convert a screen-space logical point to 0..1000 window-relative coordinates."""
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


def calibrate_atspi_bbox(
    sx: float,
    sy: float,
    sw: float,
    sh: float,
    win: WindowInfo,
    *,
    frame_rect: tuple[float, float, float, float] | None = None,
) -> tuple[int, int, int, int]:
    """Normalize AT-SPI2 extents into 0..1000 window coordinates, compensating for Wayland zero-origin or HiDPI scaling."""
    if win.width <= 0 or win.height <= 0:
        return (0, 0, 0, 0)

    if frame_rect is not None:
        fx, fy, fw, fh = frame_rect
        if fw > 0 and fh > 0:
            # Map relative to the AT-SPI2 frame's own coordinate space (handles Wayland (0,0) origins AND HiDPI scaling!).
            x1 = round(clamp_norm(((sx - fx) / fw) * 1000.0))
            y1 = round(clamp_norm(((sy - fy) / fh) * 1000.0))
            x2 = round(clamp_norm((((sx + sw) - fx) / fw) * 1000.0))
            y2 = round(clamp_norm((((sy + sh) - fy) / fh) * 1000.0))
            return (x1, y1, max(x1, x2), max(y1, y2))

    return screen_bbox_to_window_norm(sx, sy, sw, sh, win)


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


def total_logical_bounds(monitors: list[MonitorInfo]) -> tuple[int, int, int, int]:
    """Return (min_x, min_y, extent_w, extent_h) spanning all active monitors (handles negative offsets)."""
    if not monitors:
        return (0, 0, 1800, 1125)
    min_x = min(m.x for m in monitors)
    min_y = min(m.y for m in monitors)
    max_x = max(m.x + m.logical_width for m in monitors)
    max_y = max(m.y + m.logical_height for m in monitors)
    return (min_x, min_y, max(1, max_x - min_x), max(1, max_y - min_y))


def total_logical_extent(monitors: list[MonitorInfo]) -> tuple[int, int]:
    """Compute the bounding logical extent (w, h) across all active monitors."""
    _, _, ew, eh = total_logical_bounds(monitors)
    return (ew, eh)


def logical_to_virtual_pointer(
    lx: int, ly: int, monitors: list[MonitorInfo]
) -> tuple[int, int, int, int]:
    """Translate compositor logical (lx, ly) into non-negative wl-vptr (vx, vy, extent_w, extent_h)."""
    min_x, min_y, ew, eh = total_logical_bounds(monitors)
    vx = max(0, min(ew, lx - min_x))
    vy = max(0, min(eh, ly - min_y))
    return (vx, vy, ew, eh)
