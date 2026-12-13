"""Wayland keyboard and clipboard driver (wtype + wl-copy/wl-paste with clipboard preservation)."""

from __future__ import annotations

import os
import subprocess
import time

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
    def _env(self, wayland_display: str | None = None) -> dict[str, str]:
        env = os.environ.copy()
        if wayland_display:
            env["WAYLAND_DISPLAY"] = wayland_display
        return env

    def read_clipboard(self, wayland_display: str | None = None) -> str:
        res = subprocess.run(
            ["wl-paste", "--no-newline"],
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

    def type_text(
        self,
        text: str,
        use_clipboard: bool = False,
        is_terminal: bool = False,
        preserve_clipboard: bool = True,
        wayland_display: str | None = None,
    ) -> None:
        env = self._env(wayland_display)
        if use_clipboard or "\n" in text or not text.isascii():
            previous: str | None = None
            if preserve_clipboard:
                try:
                    previous = self.read_clipboard(wayland_display=wayland_display)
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

        res = subprocess.run(["wtype", "--", text], env=env, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"wtype failed: {res.stderr.strip()}")

    def press_keys(self, keys: list[str], wayland_display: str | None = None) -> None:
        if not keys:
            return
        mods: list[str] = []
        regular: list[str] = []
        for k in keys:
            low = k.strip().lower()
            if low in MODIFIER_MAP:
                mods.append(MODIFIER_MAP[low])
            else:
                regular.append(KEY_ALIASES.get(low, k.strip()))

        args: list[str] = ["wtype"]
        for m in mods:
            args.extend(["-M", m])
        for rk in regular:
            args.extend(["-k", rk])
        for m in reversed(mods):
            args.extend(["-m", m])

        res = subprocess.run(args, env=self._env(wayland_display), capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"wtype press_keys failed: {res.stderr.strip()}")
