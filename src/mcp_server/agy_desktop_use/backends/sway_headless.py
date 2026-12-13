"""On-demand Headless Sway Background-Mode backend with idle reaper & zero-overhead Take Over."""

from __future__ import annotations

import atexit
import json
import os
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageChops

from ..models import MonitorInfo, WindowInfo


def _default_idle_timeout() -> float:
    raw = os.environ.get("AGY_DESKTOP_SWAY_IDLE_TIMEOUT")
    if raw is not None:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 600.0  # 10 minutes idle auto-reap


class SwayHeadlessBackend:
    def __init__(
        self,
        data_dir: Path | str,
        *,
        idle_timeout_seconds: float | None = None,
        on_idle_stop: Callable[[], None] | None = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.pid_file = self.data_dir / "sway_headless.pid"
        self.conf_file = self.data_dir / "sway_headless.conf"
        self.ready_file = self.data_dir / "sway_headless.ready"
        self.wayvnc_sock = self.data_dir / "wayvnc.sock"

        self._proc: subprocess.Popen[str] | None = None
        self._orphan_pid: int | None = None
        self._wayland_display: str | None = None
        self._swaysock: str | None = None
        self._resolution: str = "1440x900"
        self._last_activity: float = time.monotonic()
        self._idle_timeout: float = (
            _default_idle_timeout() if idle_timeout_seconds is None else max(0.0, float(idle_timeout_seconds))
        )
        self._on_idle_stop = on_idle_stop
        self._reaper_stop = threading.Event()
        self._reaper_thread: threading.Thread | None = None

        # Zero-overhead on-demand Take Over (wayvnc + viewer, spawned ONLY when requested)
        self._wayvnc_proc: subprocess.Popen[bytes] | None = None
        self._viewer_proc: subprocess.Popen[bytes] | None = None
        self._takeover_callback: Callable[[], None] | None = None

        atexit.register(self.stop)

    def touch(self) -> None:
        self._last_activity = time.monotonic()

    @property
    def wayland_display(self) -> str | None:
        return self._wayland_display if self.is_running() else None

    @property
    def swaysock(self) -> str | None:
        return self._swaysock if self.is_running() else None

    def _try_reconnect_from_files(self) -> bool:
        """Reconnect cleanly to a surviving Sway instance only if both PID and IPC sockets are live."""
        if not self.pid_file.exists() or not self.ready_file.exists():
            return False
        try:
            pid = int(self.pid_file.read_text(encoding="utf-8").strip())
            os.kill(pid, 0)
            lines = self.ready_file.read_text(encoding="utf-8").splitlines()
            if len(lines) < 2:
                return False
            wdisp = lines[0].strip()
            ssock = lines[1].strip()
            if not wdisp or not ssock or not Path(ssock).exists():
                return False
            self._orphan_pid = pid
            self._wayland_display = wdisp
            self._swaysock = ssock
            return True
        except Exception:
            return False

    def is_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._orphan_pid is not None:
            try:
                os.kill(self._orphan_pid, 0)
                if self._swaysock and Path(self._swaysock).exists():
                    return True
            except Exception:
                self._orphan_pid = None
                self._wayland_display = None
                self._swaysock = None
        if self._try_reconnect_from_files():
            return True
        return False

    def active_pid(self) -> int | None:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc.pid
        if self._orphan_pid is not None:
            try:
                os.kill(self._orphan_pid, 0)
                return self._orphan_pid
            except Exception:
                return None
        return None

    def is_takeover_running(self) -> bool:
        return (self._viewer_proc is not None and self._viewer_proc.poll() is None) or (
            self._wayvnc_proc is not None and self._wayvnc_proc.poll() is None
        )

    def status(self) -> dict[str, Any]:
        running = self.is_running()
        return {
            "running": running,
            "pid": self.active_pid() if running else None,
            "wayland_display": self._wayland_display if running else None,
            "swaysock": self._swaysock if running else None,
            "resolution": self._resolution,
            "takeover_running": self.is_takeover_running(),
        }

    def _start_idle_reaper(self) -> None:
        if self._idle_timeout <= 0:
            return
        if self._reaper_thread and self._reaper_thread.is_alive():
            return
        self._reaper_stop.clear()

        def _watch() -> None:
            while not self._reaper_stop.wait(timeout=min(5.0, max(0.2, self._idle_timeout / 4.0))):
                if not self.is_running():
                    break
                if self.is_takeover_running():
                    self.touch()
                    continue
                if (time.monotonic() - self._last_activity) >= self._idle_timeout:
                    self.stop()
                    if self._on_idle_stop:
                        try:
                            self._on_idle_stop()
                        except Exception:
                            pass
                    break

        self._reaper_thread = threading.Thread(target=_watch, name="agy-sway-reaper", daemon=True)
        self._reaper_thread.start()

    def _reap_stale(self) -> None:
        if self.pid_file.exists():
            try:
                pid = int(self.pid_file.read_text(encoding="utf-8").strip())
                try:
                    os.killpg(pid, signal.SIGTERM)
                except Exception:
                    os.kill(pid, signal.SIGTERM)
                time.sleep(0.25)
                try:
                    os.killpg(pid, signal.SIGKILL)
                except Exception:
                    pass
            except Exception:
                pass
        self._orphan_pid = None
        self._cleanup_files()

    def _cleanup_files(self) -> None:
        for p in (self.pid_file, self.conf_file, self.ready_file, self.wayvnc_sock):
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass

    def start(self, resolution: str = "1440x900") -> dict[str, Any]:
        if self.is_running():
            self.touch()
            return self.status()
        self._reap_stale()
        self._resolution = resolution
        self.touch()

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
                    self.touch()
                    self._start_idle_reaper()
                    return self.status()
            time.sleep(0.1)

        self.stop()
        raise RuntimeError("Timed out waiting for headless Sway WAYLAND_DISPLAY and SWAYSOCK")

    def stop(self) -> dict[str, Any]:
        self.stop_takeover()
        self._reaper_stop.set()

        pids_to_kill: list[int] = []
        if self._proc is not None and self._proc.poll() is None:
            pids_to_kill.append(self._proc.pid)
        if self._orphan_pid is not None and self._orphan_pid not in pids_to_kill:
            pids_to_kill.append(self._orphan_pid)
        if not pids_to_kill and self.pid_file.exists():
            try:
                pids_to_kill.append(int(self.pid_file.read_text(encoding="utf-8").strip()))
            except Exception:
                pass

        for pid in pids_to_kill:
            try:
                os.killpg(pid, signal.SIGTERM)
            except Exception:
                try:
                    os.kill(pid, signal.SIGTERM)
                except Exception:
                    pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=2.0)
            except Exception:
                try:
                    os.killpg(self._proc.pid, signal.SIGKILL)
                except Exception:
                    pass
        elif pids_to_kill:
            time.sleep(0.2)
            for pid in pids_to_kill:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except Exception:
                    pass

        self._proc = None
        self._orphan_pid = None
        self._wayland_display = None
        self._swaysock = None
        self._cleanup_files()
        return {"stopped": True}

    # ── Zero-Overhead On-Demand Take Over / Peek Window ──────────────────

    def start_takeover(self, on_exit: Callable[[], None] | None = None) -> dict[str, Any]:
        """Spawn wayvnc (private Unix socket) + viewer strictly on demand; kills wayvnc the instant viewer closes."""
        if not self.is_running() or not self._wayland_display:
            return {"ok": False, "error": "Background Sway session is not running"}
        if self.is_takeover_running():
            return {"ok": True, "already_running": True}

        wayvnc_bin = shutil.which("wayvnc")
        viewer_bin = shutil.which("wlvncc") or shutil.which("vncviewer")
        missing: list[str] = []
        if not wayvnc_bin:
            missing.append("wayvnc")
        if not viewer_bin:
            missing.append("tigervnc (vncviewer) or wlvncc")
        if missing:
            return {
                "ok": False,
                "missing": missing,
                "error": f"Install optional Take Over tools: {', '.join(missing)}",
                "install_hint": "sudo pacman -S wayvnc tigervnc",
            }

        self.wayvnc_sock.unlink(missing_ok=True)
        wenv = os.environ.copy()
        wenv["WAYLAND_DISPLAY"] = self._wayland_display
        if self._swaysock:
            wenv["SWAYSOCK"] = self._swaysock

        self._wayvnc_proc = subprocess.Popen(
            [wayvnc_bin, "--unix-socket", str(self.wayvnc_sock)],
            env=wenv,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        # Wait up to 2s for private Unix socket
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not self.wayvnc_sock.exists():
            if self._wayvnc_proc.poll() is not None:
                self.stop_takeover()
                return {"ok": False, "error": "wayvnc exited prematurely"}
            time.sleep(0.05)

        if not self.wayvnc_sock.exists():
            self.stop_takeover()
            return {"ok": False, "error": "Timed out waiting for wayvnc socket"}

        # Launch viewer on user's live Hyprland desktop
        viewer_name = Path(viewer_bin).name
        if viewer_name == "wlvncc":
            vcmd = [viewer_bin, str(self.wayvnc_sock)]
        else:
            vcmd = [viewer_bin, str(self.wayvnc_sock)]

        self._viewer_proc = subprocess.Popen(
            vcmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._takeover_callback = on_exit
        self.touch()

        def _watch_viewer() -> None:
            proc = self._viewer_proc
            if proc is not None:
                try:
                    proc.wait()
                except Exception:
                    pass
            self.stop_takeover()
            if self._takeover_callback:
                try:
                    self._takeover_callback()
                except Exception:
                    pass

        threading.Thread(target=_watch_viewer, name="agy-takeover-watch", daemon=True).start()
        return {"ok": True, "socket": str(self.wayvnc_sock), "viewer": viewer_name}

    def stop_takeover(self) -> dict[str, Any]:
        for proc_attr in ("_viewer_proc", "_wayvnc_proc"):
            proc = getattr(self, proc_attr, None)
            if proc is not None and proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
            setattr(self, proc_attr, None)
        try:
            self.wayvnc_sock.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": True, "stopped": True}

    def _swaymsg(self, args: list[str]) -> str:
        if not self.is_running() or not self._swaysock:
            raise RuntimeError("Background Sway session is not running. Call start_background_session first.")
        self.touch()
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
        self.touch()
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

    def capture_output(self, out_path: Path | str, monitor_name: str | None = None) -> Path:
        if not self._wayland_display:
            raise RuntimeError("Background Sway session is not running")
        self.touch()
        out = Path(out_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = self._wayland_display
        cmd = ["grim"]
        if monitor_name:
            cmd.extend(["-o", monitor_name])
        cmd.append(str(out))
        res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=10)
        if res.returncode != 0 or not out.exists():
            raise RuntimeError(f"grim output in headless Sway failed: {res.stderr.strip()}")
        return out

    def focus_window(self, window_id: str) -> None:
        self._swaymsg([f"[con_id={window_id}]", "focus"])

    def launch_app(self, command: str, args: list[str] | None = None) -> None:
        if not self._wayland_display or not self._swaysock:
            raise RuntimeError("Background Sway session is not running")
        self.touch()
        env = os.environ.copy()
        env["WAYLAND_DISPLAY"] = self._wayland_display
        env["SWAYSOCK"] = self._swaysock
        env["ACCESSIBILITY_ENABLED"] = "1"
        env["GNOME_ACCESSIBILITY"] = "1"
        env["QT_ACCESSIBILITY"] = "1"
        env["QT_LINUX_ACCESSIBILITY_ALWAYS_ON"] = "1"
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
        self.touch()
        wanted_changes: set[str] = set()
        channels: set[str] = {"window"}
        alias_map = {
            "openwindow": "new",
            "closewindow": "close",
            "activewindow": "focus",
            "windowtitle": "title",
        }
        for et in event_types or []:
            low = et.strip().lower()
            if low in ("workspace", "output"):
                channels.add(low)
            elif low in alias_map:
                wanted_changes.add(alias_map[low])
            elif low:
                wanted_changes.add(low)

        deadline = time.monotonic() + max(0.2, timeout_ms / 1000.0)
        proc = subprocess.Popen(
            ["swaymsg", "-m", "-s", self._swaysock, "-t", "subscribe", json.dumps(sorted(channels))],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        try:
            assert proc.stdout is not None
            import select

            while time.monotonic() < deadline:
                rem = max(0.05, deadline - time.monotonic())
                rlist, _, _ = select.select([proc.stdout], [], [], rem)
                if not rlist:
                    break
                line = proc.stdout.readline()
                if not line:
                    break
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                change = str(ev.get("change") or "").lower()
                if not wanted_changes or change in wanted_changes:
                    return ev
            return None
        finally:
            try:
                proc.terminate()
                proc.wait(timeout=0.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def wait_for_visual_change(
        self, window_id: str, timeout_ms: int = 5000, poll_ms: int = 250, threshold: float = 0.01
    ) -> bool:
        self.touch()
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
