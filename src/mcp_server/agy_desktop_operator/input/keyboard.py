"""Wayland keyboard and clipboard driver (wtype + wl-copy/wl-paste with clipboard preservation)."""

from __future__ import annotations

import os
import subprocess
import time
from typing import Callable

from .guard import ActiveInputRegistry

MODIFIER_MAP = {
    "ctrl": "ctrl",
    "ctrl_l": "ctrl",
    "ctrl_r": "ctrl",
    "control": "ctrl",
    "control_l": "ctrl",
    "control_r": "ctrl",
    "alt": "alt",
    "alt_l": "alt",
    "alt_r": "alt",
    "shift": "shift",
    "shift_l": "shift",
    "shift_r": "shift",
    "super": "logo",
    "super_l": "logo",
    "super_r": "logo",
    "meta": "logo",
    "meta_l": "logo",
    "meta_r": "logo",
    "win": "logo",
    "logo": "logo",
}

HYPR_MODIFIER_MAP = {
    "ctrl": "CTRL",
    "alt": "ALT",
    "shift": "SHIFT",
    "logo": "SUPER",
}

KEY_ALIASES = {
    "enter": "Return",
    "return": "Return",
    "esc": "Escape",
    "escape": "Escape",
    "tab": "Tab",
    "backspace": "BackSpace",
    "delete": "Delete",
    "del": "Delete",
    "space": "space",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
}


class KeyboardDriver:
    def __init__(self, guard: ActiveInputRegistry | None = None) -> None:
        self.guard = guard

    def _env(self, wayland_display: str | None = None) -> dict[str, str]:
        env = os.environ.copy()
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
        return env

    def read_clipboard(self, wayland_display: str | None = None) -> str:
        res = subprocess.run(
            ["wl-paste", "--no-newline", "--type", "text/plain"],
            env=self._env(wayland_display),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            return ""
        return res.stdout

    def write_clipboard(self, text: str, wayland_display: str | None = None) -> None:
        res = subprocess.run(
            ["wl-copy"],
            input=text,
            env=self._env(wayland_display),
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            raise RuntimeError(f"wl-copy failed: {res.stderr.strip()}")

    def _run_wtype(
        self,
        args: list[str],
        wayland_display: str | None = None,
        *,
        timeout: float = 12.0,
        stop_check: Callable[[], bool] | None = None,
    ) -> bool:
        """Run wtype tracked by ActiveInputRegistry; returns False if aborted early by STOP."""
        proc = subprocess.Popen(
            args,
            env=self._env(wayland_display),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        if self.guard:
            self.guard.register_proc(proc)
        aborted = False
        try:
            deadline = time.monotonic() + timeout
            while proc.poll() is None:
                if (self.guard and self.guard.abort_event.is_set()) or (stop_check and stop_check()):
                    aborted = True
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                if time.monotonic() >= deadline:
                    proc.kill()
                    proc.communicate()
                    raise RuntimeError("wtype timed out")
                time.sleep(0.03)
            stdout, stderr = proc.communicate(timeout=1.0)
        finally:
            if self.guard:
                self.guard.unregister_proc(proc)

        if aborted:
            return False
        if proc.returncode != 0:
            raise RuntimeError(f"wtype failed: {(stderr or stdout).strip()}")
        return True

    def type_text(
        self,
        text: str,
        use_clipboard: bool = False,
        is_terminal: bool = False,
        preserve_clipboard: bool = True,
        wayland_display: str | None = None,
    ) -> None:
        if use_clipboard or "\n" in text or not text.isascii():
            previous: str | None = None
            if preserve_clipboard:
                try:
                    previous = self.read_clipboard(wayland_display=wayland_display) or None
                except Exception:
                    previous = None
            self.write_clipboard(text, wayland_display=wayland_display)
            try:
                if is_terminal:
                    self.press_keys(["Ctrl", "Shift", "v"], wayland_display=wayland_display)
                else:
                    self.press_keys(["Ctrl", "v"], wayland_display=wayland_display)
            finally:
                if preserve_clipboard and previous is not None and previous != text:
                    time.sleep(0.12)
                    try:
                        self.write_clipboard(previous, wayland_display=wayland_display)
                    except Exception:
                        pass
            return

        if self.guard:
            self._run_wtype(["wtype", "--", text], wayland_display=wayland_display)
            return
        res = subprocess.run(
            ["wtype", "--", text], env=self._env(wayland_display), capture_output=True, text=True, timeout=10
        )
        if res.returncode != 0:
            raise RuntimeError(f"wtype failed: {res.stderr.strip()}")

    def _split_keys(self, keys: list[str]) -> tuple[list[str], list[str]]:
        mods: list[str] = []
        regular: list[str] = []
        for k in keys:
            low = k.strip().lower()
            if low in MODIFIER_MAP:
                mods.append(MODIFIER_MAP[low])
            elif k.strip():
                regular.append(KEY_ALIASES.get(low, k.strip()))
        return mods, regular

    def press_keys(self, keys: list[str], wayland_display: str | None = None) -> None:
        if not keys:
            return
        mods, regular = self._split_keys(keys)
        args: list[str] = ["wtype"]
        for m in mods:
            args.extend(["-M", m])
        for rk in regular:
            args.extend(["-k", rk])
        for m in reversed(mods):
            args.extend(["-m", m])

        if self.guard:
            self._run_wtype(args, wayland_display=wayland_display)
            return
        res = subprocess.run(args, env=self._env(wayland_display), capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"wtype press_keys failed: {res.stderr.strip()}")

    def hold_keys(
        self,
        keys: list[str],
        duration_ms: int,
        *,
        wayland_display: str | None = None,
        stop_check: Callable[[], bool] | None = None,
    ) -> bool:
        """Hold keys/modifiers for exact duration_ms via wtype -P/-M/-s/-p/-m. Returns False if aborted by STOP."""
        if not keys:
            return True
        dur = max(20, min(10000, int(duration_ms)))
        mods, regular = self._split_keys(keys)
        args: list[str] = ["wtype"]
        for m in mods:
            args.extend(["-M", m])
        for rk in regular:
            args.extend(["-P", rk])
        args.extend(["-s", str(dur)])
        for rk in reversed(regular):
            args.extend(["-p", rk])
        for m in reversed(mods):
            args.extend(["-m", m])
        return self._run_wtype(
            args,
            wayland_display=wayland_display,
            timeout=(dur / 1000.0) + 5.0,
            stop_check=stop_check,
        )
