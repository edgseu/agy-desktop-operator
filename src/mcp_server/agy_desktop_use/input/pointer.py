"""Wayland virtual pointer driver wrapping bin/wl-vptr."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


DEFAULT_VPTR = Path(__file__).resolve().parents[4] / "bin" / "wl-vptr"


class PointerDriver:
    def __init__(self, binary_path: Path | str | None = None) -> None:
        self.binary = str(binary_path or os.environ.get("AGY_WL_VPTR_BIN") or DEFAULT_VPTR)

    def _run(self, args: list[str], wayland_display: str | None = None) -> None:
        env = os.environ.copy()
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
        res = subprocess.run([self.binary, *args], env=env, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"wl-vptr failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")

    def move(self, x: int, y: int, extent_w: int, extent_h: int, wayland_display: str | None = None) -> None:
        self._run(["move", str(x), str(y), str(extent_w), str(extent_h)], wayland_display)

    def click(
        self,
        button: str,
        x: int,
        y: int,
        extent_w: int,
        extent_h: int,
        double: bool = False,
        wayland_display: str | None = None,
    ) -> None:
        args = ["click", button, str(x), str(y), str(extent_w), str(extent_h)]
        if double:
            args.append("--double")
        self._run(args, wayland_display)

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        extent_w: int,
        extent_h: int,
        steps: int = 12,
        wayland_display: str | None = None,
    ) -> None:
        self._run(
            ["drag", str(x1), str(y1), str(x2), str(y2), str(extent_w), str(extent_h), "--steps", str(steps)],
            wayland_display,
        )

    def scroll(
        self,
        dx: float,
        dy: float,
        x: int,
        y: int,
        extent_w: int,
        extent_h: int,
        wayland_display: str | None = None,
    ) -> None:
        self._run(["scroll", str(dx), str(dy), str(x), str(y), str(extent_w), str(extent_h)], wayland_display)
