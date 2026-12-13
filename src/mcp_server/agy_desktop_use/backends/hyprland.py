"""Hyprland Watch-Mode backend using hyprctl, grim -T, and on-demand .socket2.sock."""

from __future__ import annotations

import json
import os
import shlex
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageChops

from ..models import MonitorInfo, WindowInfo


def _lua_quote(value: str) -> str:
    """Escape a Python string into a safe Lua double-quoted string literal."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\0", "")
    )
    return f'"{escaped}"'


class HyprlandBackend:
    def _hyprctl(self, args: list[str]) -> str:
        res = subprocess.run(["hyprctl", *args], capture_output=True, text=True, timeout=5)
        out = res.stdout.strip()
        err = res.stderr.strip()
        if res.returncode != 0 or out.lower().startswith("error:"):
            detail = err or out or f"exit code {res.returncode}"
            raise RuntimeError(f"hyprctl {' '.join(args)} failed: {detail}")
        return res.stdout

    def _dispatch(self, lua_expr: str, legacy_args: list[str]) -> str:
        """Issue a Hyprland dispatcher using Lua hl.dsp.* (Hyprland >= 0.57), falling back to legacy syntax."""
        try:
            return self._hyprctl(["dispatch", lua_expr])
        except RuntimeError as lua_err:
            # Older non-Lua Hyprland rejects `hl.dsp.*` as an invalid dispatcher; fall back cleanly.
            msg = str(lua_err).lower()
            if "invalid dispatcher" in msg or "unknown dispatcher" in msg:
                return self._hyprctl(["dispatch", *legacy_args])
            raise

    def list_monitors(self) -> list[MonitorInfo]:
        raw = json.loads(self._hyprctl(["monitors", "-j"]))
        return [
            MonitorInfo(
                name=m["name"],
                width=m["width"],
                height=m["height"],
                scale=float(m.get("scale", 1.0)),
                x=int(m.get("x", 0)),
                y=int(m.get("y", 0)),
                focused=bool(m.get("focused", False)),
            )
            for m in raw
        ]

    def _parse_window(self, c: dict, active_addr: str | None = None) -> WindowInfo:
        addr = c.get("address", "")
        at = c.get("at", [0, 0])
        size = c.get("size", [0, 0])
        ws = c.get("workspace", {})
        return WindowInfo(
            stable_id=c.get("stableId", ""),
            address=addr,
            window_class=c.get("class", ""),
            initial_class=c.get("initialClass", ""),
            title=c.get("title", ""),
            pid=int(c.get("pid", 0)),
            workspace_id=int(ws.get("id", -1)) if isinstance(ws, dict) else -1,
            x=int(at[0]),
            y=int(at[1]),
            width=int(size[0]),
            height=int(size[1]),
            focused=(addr == active_addr) if active_addr else False,
        )

    def get_active_window(self) -> WindowInfo | None:
        raw = json.loads(self._hyprctl(["activewindow", "-j"]))
        if not raw or not raw.get("address"):
            return None
        return self._parse_window(raw, active_addr=raw.get("address"))

    def list_windows(self) -> list[WindowInfo]:
        active = self.get_active_window()
        active_addr = active.address if active else None
        raw = json.loads(self._hyprctl(["clients", "-j"]))
        return [self._parse_window(c, active_addr=active_addr) for c in raw]

    def find_window(self, window_id: str) -> WindowInfo | None:
        for w in self.list_windows():
            if w.stable_id == window_id or w.address == window_id:
                return w
        return None

    def capture_window(self, stable_id: str, out_path: Path | str) -> Path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(["grim", "-T", stable_id, str(out)], capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not out.exists():
            raise RuntimeError(f"grim -T {stable_id} failed: {res.stderr.strip()}")
        return out

    def capture_output(self, monitor_name: str, out_path: Path | str) -> Path:
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        res = subprocess.run(["grim", "-o", monitor_name, str(out)], capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not out.exists():
            raise RuntimeError(f"grim -o {monitor_name} failed: {res.stderr.strip()}")
        return out

    def focus_window(self, address: str) -> None:
        target = address if address.startswith("address:") else f"address:{address}"
        self._dispatch(
            f"hl.dsp.focus({{ window = {_lua_quote(target)} }})",
            ["focuswindow", target],
        )

    def send_shortcut(self, mods: str, key: str, address: str) -> None:
        target = address if address.startswith("address:") else f"address:{address}"
        self._dispatch(
            f"hl.dsp.send_shortcut({{ mods = {_lua_quote(mods)}, key = {_lua_quote(key)}, window = {_lua_quote(target)} }})",
            ["sendshortcut", f"{mods},{key},{target}"],
        )

    def launch_app(self, command: str, args: list[str] | None = None) -> None:
        base_cmd = shlex.join([command, *args]) if args else command
        a11y_prefix = (
            "env ACCESSIBILITY_ENABLED=1 GNOME_ACCESSIBILITY=1 "
            "QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 "
        )
        full = base_cmd if base_cmd.lstrip().startswith("env ") else f"{a11y_prefix}{base_cmd}"
        self._dispatch(
            f"hl.dsp.exec_cmd({_lua_quote(full)})",
            ["exec", full],
        )

    def wait_for_event(self, event_types: list[str] | None = None, timeout_ms: int = 5000) -> dict | None:
        sig = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
        sock_path = Path(xdg) / "hypr" / sig / ".socket2.sock"
        if not sock_path.exists():
            raise RuntimeError(f"Hyprland socket2 not found: {sock_path}")

        deadline = time.monotonic() + (timeout_ms / 1000.0)
        wanted = set(event_types or [])
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.connect(str(sock_path))
            buf = ""
            while time.monotonic() < deadline:
                sock.settimeout(max(0.05, deadline - time.monotonic()))
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    break
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    if ">>" in line:
                        ev, payload = line.split(">>", 1)
                        if not wanted or ev in wanted:
                            return {"event": ev, "payload": payload}
        return None

    def wait_for_visual_change(
        self, stable_id: str, timeout_ms: int = 5000, poll_ms: int = 250, threshold: float = 0.01
    ) -> bool:
        with tempfile.TemporaryDirectory() as tmp:
            p0 = Path(tmp) / "base.png"
            p1 = Path(tmp) / "curr.png"
            self.capture_window(stable_id, p0)
            base = Image.open(p0).convert("RGB").resize((320, 180))
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while time.monotonic() < deadline:
                time.sleep(poll_ms / 1000.0)
                self.capture_window(stable_id, p1)
                curr = Image.open(p1).convert("RGB").resize((320, 180))
                diff = ImageChops.difference(base, curr)
                hist = diff.histogram()
                # Normalized mean channel difference
                total = sum((i % 256) * c for i, c in enumerate(hist))
                norm = total / (320 * 180 * 3 * 255.0)
                if norm >= threshold:
                    return True
        return False
