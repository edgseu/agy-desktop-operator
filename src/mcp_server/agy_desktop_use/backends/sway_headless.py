"""On-demand Headless Sway Background-Mode backend."""

from __future__ import annotations

import atexit
import json
import os
import shlex
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from PIL import Image, ImageChops

from ..models import MonitorInfo, WindowInfo


class SwayHeadlessBackend:
    def __init__(self, data_dir: Path | str) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = self.data_dir / "sway_headless.pid"
        self.conf_file = self.data_dir / "sway_headless.conf"
        self.ready_file = self.data_dir / "sway_headless.ready"
        self._proc: subprocess.Popen[str] | None = None
        self._wayland_display: str | None = None
        self._swaysock: str | None = None
        self._resolution: str = "1440x900"
        atexit.register(self.stop)

    @property
    def wayland_display(self) -> str | None:
        return self._wayland_display if self.is_running() else None

    @property
    def swaysock(self) -> str | None:
        return self._swaysock if self.is_running() else None

    def is_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self.pid_file.exists():
            try:
                pid = int(self.pid_file.read_text(encoding="utf-8").strip())
                os.kill(pid, 0)
                return True
            except Exception:
                self._cleanup_files()
        return False

    def status(self) -> dict:
        return {
            "running": self.is_running(),
            "pid": self._proc.pid if (self._proc and self._proc.poll() is None) else None,
            "wayland_display": self._wayland_display if self.is_running() else None,
            "swaysock": self._swaysock if self.is_running() else None,
            "resolution": self._resolution,
        }

    def _reap_stale(self) -> None:
        if self.pid_file.exists():
            try:
                pid = int(self.pid_file.read_text(encoding="utf-8").strip())
                os.killpg(pid, signal.SIGTERM)
                time.sleep(0.3)
            except Exception:
                pass
        self._cleanup_files()

    def _cleanup_files(self) -> None:
        for p in (self.pid_file, self.conf_file, self.ready_file):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass

    def start(self, resolution: str = "1440x900") -> dict:
        if self.is_running():
            return self.status()
        self._reap_stale()
        self._resolution = resolution

        w, h = resolution.lower().split("x", 1)
        self.conf_file.write_text(
            f"output HEADLESS-1 resolution {int(w)}x{int(h)} scale 1\n"
            "xwayland enable\n"
            "default_border none\n"
            f'exec sh -c \'printf "%s\\n%s\\n" "$WAYLAND_DISPLAY" "$SWAYSOCK" > "{self.ready_file}"\'\n',
            encoding="utf-8",
        )

        env = os.environ.copy()
        for k in ("WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE", "SWAYSOCK", "DISPLAY"):
            env.pop(k, None)
        env["WLR_BACKENDS"] = "headless"
        env["WLR_LIBINPUT_NO_DEVICES"] = "1"
        env["XDG_CURRENT_DESKTOP"] = "sway"

        self._proc = subprocess.Popen(
            ["sway", "-c", str(self.conf_file)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            start_new_session=True,
        )
        self.pid_file.write_text(str(self._proc.pid), encoding="utf-8")

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                self._cleanup_files()
                raise RuntimeError(f"Headless sway exited prematurely with code {self._proc.returncode}")
            if self.ready_file.exists():
                lines = self.ready_file.read_text(encoding="utf-8").splitlines()
                if len(lines) >= 2 and lines[0].strip() and lines[1].strip():
                    self._wayland_display = lines[0].strip()
                    self._swaysock = lines[1].strip()
                    return self.status()
            time.sleep(0.1)

        self.stop()
        raise RuntimeError("Timed out waiting for headless Sway WAYLAND_DISPLAY and SWAYSOCK")

    def stop(self) -> dict:
        if self._proc is not None and self._proc.poll() is None:
            try:
                os.killpg(self._proc.pid, signal.SIGTERM)
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        self._proc = None
        self._wayland_display = None
        self._swaysock = None
        self._cleanup_files()
        return {"stopped": True}

    def _swaymsg(self, args: list[str]) -> str:
        if not self.is_running() or not self._swaysock:
            raise RuntimeError("Background Sway session is not running. Call start_background_session first.")
        res = subprocess.run(
            ["swaymsg", "-s", self._swaysock, *args],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            raise RuntimeError(f"swaymsg {' '.join(args)} failed: {res.stderr.strip()}")
        return res.stdout

    def list_monitors(self) -> list[MonitorInfo]:
        raw = json.loads(self._swaymsg(["-t", "get_outputs"]))
        monitors: list[MonitorInfo] = []
        for o in raw:
            rect = o.get("rect", {})
            mode = o.get("current_mode", {})
            monitors.append(
                MonitorInfo(
                    name=o.get("name", "HEADLESS-1"),
                    width=int(mode.get("width", rect.get("width", 1440))),
                    height=int(mode.get("height", rect.get("height", 900))),
                    scale=float(o.get("scale", 1.0)),
                    x=int(rect.get("x", 0)),
                    y=int(rect.get("y", 0)),
                    focused=bool(o.get("focused", True)),
                )
            )
        return monitors

    def list_windows(self) -> list[WindowInfo]:
        tree = json.loads(self._swaymsg(["-t", "get_tree"]))
        windows: list[WindowInfo] = []

        def walk(node: dict, ws_id: int = 1) -> None:
            ntype = node.get("type")
            if ntype == "workspace":
                ws_id = int(node.get("num", 1) or 1)
            nodes = node.get("nodes", []) + node.get("floating_nodes", [])
            if ntype in ("con", "floating_con") and not nodes and node.get("pid"):
                rect = node.get("rect", {})
                wp = node.get("window_properties") or {}
                cls = node.get("app_id") or wp.get("class") or "unknown"
                cid = str(node.get("id", ""))
                windows.append(
                    WindowInfo(
                        stable_id=cid,
                        address=cid,
                        window_class=cls,
                        initial_class=cls,
                        title=node.get("name") or "",
                        pid=int(node.get("pid", 0)),
                        workspace_id=ws_id,
                        x=int(rect.get("x", 0)),
                        y=int(rect.get("y", 0)),
                        width=int(rect.get("width", 0)),
                        height=int(rect.get("height", 0)),
                        focused=bool(node.get("focused", False)),
                    )
                )
            for child in nodes:
                walk(child, ws_id)

        walk(tree)
        return windows

    def get_active_window(self) -> WindowInfo | None:
        for w in self.list_windows():
            if w.focused:
                return w
        return None

    def find_window(self, window_id: str) -> WindowInfo | None:
        for w in self.list_windows():
            if w.stable_id == window_id or w.address == window_id:
                return w
        return None

    def capture_window(self, window_id: str, out_path: Path | str) -> Path:
        if not self._wayland_display:
            raise RuntimeError("Background Sway session is not running")
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = self._wayland_display
        win = self.find_window(window_id)
        cmd = ["grim"]
        if win and win.width > 0 and win.height > 0:
            cmd.extend(["-g", f"{win.x},{win.y} {win.width}x{win.height}"])
        cmd.append(str(out))
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not out.exists():
            raise RuntimeError(f"grim in headless Sway failed: {res.stderr.strip()}")
        return out

    def capture_output(self, out_path: Path | str) -> Path:
        if not self._wayland_display:
            raise RuntimeError("Background Sway session is not running")
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = self._wayland_display
        res = subprocess.run(["grim", str(out)], env=env, capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not out.exists():
            raise RuntimeError(f"grim output in headless Sway failed: {res.stderr.strip()}")
        return out

    def focus_window(self, window_id: str) -> None:
        self._swaymsg([f"[con_id={window_id}]", "focus"])

    def launch_app(self, command: str, args: list[str] | None = None) -> None:
        if not self._wayland_display or not self._swaysock:
            raise RuntimeError("Background Sway session is not running")
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = self._wayland_display
        env["SWAYSOCK"] = self._swaysock
        env["ACCESSIBILITY_ENABLED"] = "1"
        env["QT_ACCESSIBILITY"] = "1"
        env["MOZ_ENABLE_WAYLAND"] = "1"
        env["ELECTRON_OZONE_PLATFORM_HINT"] = "auto"
        argv = [command, *args] if args else shlex.split(command)
        if not argv:
            raise ValueError("Empty launch_app command")
        subprocess.Popen(
            argv,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def wait_for_event(self, event_types: list[str] | None = None, timeout_ms: int = 5000) -> dict | None:
        if not self._swaysock:
            raise RuntimeError("Background Sway session is not running")
        try:
            res = subprocess.run(
                ["swaymsg", "-s", self._swaysock, "-t", "subscribe", '["window"]'],
                capture_output=True,
                text=True,
                timeout=max(0.2, timeout_ms / 1000.0),
            )
            if res.stdout.strip():
                return json.loads(res.stdout.strip().splitlines()[0])
        except subprocess.TimeoutExpired:
            return None
        return None

    def wait_for_visual_change(
        self, window_id: str, timeout_ms: int = 5000, poll_ms: int = 250, threshold: float = 0.01
    ) -> bool:
        with tempfile.TemporaryDirectory() as tmp:
            p0 = Path(tmp) / "base.png"
            p1 = Path(tmp) / "curr.png"
            self.capture_window(window_id, p0)
            base = Image.open(p0).convert("RGB").resize((320, 180))
            deadline = time.monotonic() + (timeout_ms / 1000.0)
            while time.monotonic() < deadline:
                time.sleep(poll_ms / 1000.0)
                self.capture_window(window_id, p1)
                curr = Image.open(p1).convert("RGB").resize((320, 180))
                diff = ImageChops.difference(base, curr)
                hist = diff.histogram()
                total = sum((i % 256) * c for i, c in enumerate(hist))
                norm = total / (320 * 180 * 3 * 255.0)
                if norm >= threshold:
                    return True
        return False
