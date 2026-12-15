"""Shared DisplayBackend Protocol and common visual-change waiter."""

from __future__ import annotations

import tempfile
import time
from pathlib import Path
from typing import Callable, Protocol, runtime_checkable

from PIL import Image, ImageChops

from ..models import MonitorInfo, WindowInfo


@runtime_checkable
class DisplayBackend(Protocol):
    def list_monitors(self) -> list[MonitorInfo]: ...
    def list_windows(self) -> list[WindowInfo]: ...
    def get_active_window(self) -> WindowInfo | None: ...
    def find_window(self, window_id: str) -> WindowInfo | None: ...
    def capture_window(self, window_id: str, out_path: Path | str) -> Path: ...
    def capture_output(self, out_path: Path | str, monitor_name: str | None = None) -> Path: ...
    def focus_window(self, target: str) -> None: ...
    def launch_app(self, command: str, args: list[str] | None = None) -> None: ...
    def wait_for_event(self, event_types: list[str] | None = None, timeout_ms: int = 5000) -> dict | None: ...
    def wait_for_visual_change(
        self, window_id: str, timeout_ms: int = 5000, poll_ms: int = 250, threshold: float = 0.01
    ) -> bool: ...


def wait_for_visual_change_via_capture(
    capture_fn: Callable[[Path], Path],
    *,
    timeout_ms: int = 5000,
    poll_ms: int = 250,
    threshold: float = 0.01,
    stop_check: Callable[[], bool] | None = None,
) -> bool:
    """Poll a window capture locally (0 LLM tokens) until normalized pixel diff >= threshold."""
    with tempfile.TemporaryDirectory() as tmp:
        p0 = Path(tmp) / "base.png"
        p1 = Path(tmp) / "curr.png"
        capture_fn(p0)
        with Image.open(p0) as im0:
            base = im0.convert("RGB").resize((320, 180))
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        while time.monotonic() < deadline:
            if stop_check and stop_check():
                return False
            time.sleep(min(poll_ms / 1000.0, max(0.02, deadline - time.monotonic())))
            if stop_check and stop_check():
                return False
            capture_fn(p1)
            with Image.open(p1) as im1:
                curr = im1.convert("RGB").resize((320, 180))
            diff = ImageChops.difference(base, curr)
            hist = diff.histogram()
            total = sum((i % 256) * c for i, c in enumerate(hist))
            norm = total / (320 * 180 * 3 * 255.0)
            if norm >= threshold:
                return True
    return False
