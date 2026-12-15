"""Wayland virtual pointer driver wrapping bin/wl-vptr (with ActiveInputRegistry & safe release)."""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Callable

from .guard import ActiveInputRegistry

DEFAULT_VPTR = Path(__file__).resolve().parents[4] / "bin" / "wl-vptr"


class PointerDriver:
    def __init__(
        self,
        binary_path: Path | str | None = None,
        guard: ActiveInputRegistry | None = None,
    ) -> None:
        self.binary = str(binary_path or os.environ.get("AGY_WL_VPTR_BIN") or DEFAULT_VPTR)
        self.guard = guard
        if self.guard:
            self.guard.set_vptr_binary(self.binary)

    def _run(
        self,
        args: list[str],
        wayland_display: str | None = None,
        *,
        tracks_button: str | None = None,
    ) -> None:
        env = os.environ.copy()
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display

        proc = subprocess.Popen(
            [self.binary, *args],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        if self.guard:
            self.guard.register_proc(proc)
            if tracks_button:
                self.guard.mark_button_down(tracks_button, wayland_display)
        try:
            stdout, stderr = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise RuntimeError("wl-vptr timed out")
        finally:
            if self.guard:
                self.guard.unregister_proc(proc)
                if tracks_button:
                    self.guard.mark_button_up(tracks_button, wayland_display)

        if proc.returncode != 0:
            raise RuntimeError(f"wl-vptr failed ({proc.returncode}): {(stderr or stdout).strip()}")

    def move(self, x: int, y: int, extent_w: int, extent_h: int, wayland_display: str | None = None) -> None:
        self._run(["move", str(x), str(y), str(extent_w), str(extent_h)], wayland_display)

    def down(self, button: str, wayland_display: str | None = None) -> None:
        self._run(["down", button], wayland_display)
        if self.guard:
            self.guard.mark_button_down(button, wayland_display)

    def up(self, button: str, wayland_display: str | None = None) -> None:
        try:
            self._run(["up", button], wayland_display)
        finally:
            if self.guard:
                self.guard.mark_button_up(button, wayland_display)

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
        self._run(args, wayland_display, tracks_button=button)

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
            tracks_button="left",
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

    def hold_mouse(
        self,
        button: str,
        x: int,
        y: int,
        extent_w: int,
        extent_h: int,
        duration_ms: int,
        *,
        wayland_display: str | None = None,
        stop_check: Callable[[], bool] | None = None,
    ) -> bool:
        """Move to (x, y), press & hold mouse button on ONE persistent wl-vptr session, guaranteed release on STOP."""
        dur = max(20, min(10000, int(duration_ms)))
        aborted = False
        with self.open_batch(wayland_display=wayland_display) as batch:
            batch.move(x, y, extent_w, extent_h)
            batch.down(button)
            try:
                deadline = time.monotonic() + (dur / 1000.0)
                while time.monotonic() < deadline:
                    if (self.guard and self.guard.abort_event.is_set()) or (stop_check and stop_check()):
                        aborted = True
                        break
                    time.sleep(min(0.025, max(0.005, deadline - time.monotonic())))
            finally:
                batch.up(button)
        return not aborted

    def open_batch(self, wayland_display: str | None = None) -> "PointerBatchSession":
        return PointerBatchSession(self, wayland_display=wayland_display)


class PointerBatchSession:
    """Streams pointer commands over a single `wl-vptr --batch` Wayland connection (~1ms/step)."""

    def __init__(self, driver: PointerDriver, wayland_display: str | None = None) -> None:
        self.driver = driver
        self.wayland_display = wayland_display
        self._proc: subprocess.Popen[str] | None = None

    def __enter__(self) -> "PointerBatchSession":
        has_display = bool(self.wayland_display or os.environ.get("WAYLAND_DISPLAY"))
        if has_display and Path(self.driver.binary).exists():
            env = os.environ.copy()
            if self.wayland_display:
                env["WAYLAND_DISPLAY"] = self.wayland_display
            try:
                proc = subprocess.Popen(
                    [self.driver.binary, "--batch"],
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                self._proc = proc
                if self.driver.guard:
                    self.driver.guard.register_proc(proc)
            except Exception:
                self._proc = None
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin:
                try:
                    proc.stdin.write("quit\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.terminate()
                    proc.wait(timeout=0.3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        finally:
            if self.driver.guard:
                self.driver.guard.unregister_proc(proc)

    def _send(self, line: str) -> bool:
        proc = self._proc
        if proc is None or proc.poll() is not None or not proc.stdin or not proc.stdout:
            return False
        try:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()
            reply = proc.stdout.readline().strip()
            return reply == "ok"
        except Exception:
            self.close()
            return False

    def move(self, x: int, y: int, ew: int, eh: int) -> None:
        if not self._send(f"move {x} {y} {ew} {eh}"):
            self.driver.move(x, y, ew, eh, wayland_display=self.wayland_display)

    def down(self, button: str) -> None:
        if self._send(f"down {button}"):
            if self.driver.guard:
                self.driver.guard.mark_button_down(button, self.wayland_display)
            return
        self.driver.down(button, wayland_display=self.wayland_display)

    def up(self, button: str) -> None:
        try:
            if not self._send(f"up {button}"):
                self.driver.up(button, wayland_display=self.wayland_display)
        finally:
            if self.driver.guard:
                self.driver.guard.mark_button_up(button, self.wayland_display)

    def click(self, button: str, x: int, y: int, ew: int, eh: int, double: bool = False) -> None:
        cmd = f"click {button} {x} {y} {ew} {eh}" + (" --double" if double else "")
        if not self._send(cmd):
            self.driver.click(button, x, y, ew, eh, double=double, wayland_display=self.wayland_display)

    def drag(self, x1: int, y1: int, x2: int, y2: int, ew: int, eh: int, steps: int = 12) -> None:
        if not self._send(f"drag {x1} {y1} {x2} {y2} {ew} {eh} --steps {steps}"):
            self.driver.drag(x1, y1, x2, y2, ew, eh, steps=steps, wayland_display=self.wayland_display)

    def scroll(self, dx: float, dy: float, x: int, y: int, ew: int, eh: int) -> None:
        if not self._send(f"scroll {dx} {dy} {x} {y} {ew} {eh}"):
            self.driver.scroll(dx, dy, x, y, ew, eh, wayland_display=self.wayland_display)
