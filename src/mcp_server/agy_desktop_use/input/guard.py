"""Active input process & held-button registry for guaranteed safe release on EMERGENCY STOP."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
from pathlib import Path
from typing import Any


class ActiveInputRegistry:
    """Tracks live wtype/wl-vptr processes and held mouse buttons so STOP releases everything instantly."""

    def __init__(self, vptr_binary: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        self._procs: set[subprocess.Popen[Any]] = set()
        self._held_buttons: set[tuple[str, str | None]] = set()
        self.abort_event = threading.Event()
        self._vptr_binary = str(vptr_binary) if vptr_binary else None

    def set_vptr_binary(self, binary: Path | str) -> None:
        with self._lock:
            self._vptr_binary = str(binary)

    def clear_abort(self) -> None:
        self.abort_event.clear()

    def register_proc(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.add(proc)

    def unregister_proc(self, proc: subprocess.Popen[Any]) -> None:
        with self._lock:
            self._procs.discard(proc)

    def mark_button_down(self, button: str, wayland_display: str | None = None) -> None:
        with self._lock:
            self._held_buttons.add((button, wayland_display))

    def mark_button_up(self, button: str, wayland_display: str | None = None) -> None:
        with self._lock:
            self._held_buttons.discard((button, wayland_display))

    def active_counts(self) -> dict[str, int]:
        with self._lock:
            return {"procs": len(self._procs), "held_buttons": len(self._held_buttons)}

    def release_all(self, vptr_binary: Path | str | None = None) -> dict[str, int]:
        """Terminate all running input subprocesses (compositor auto-releases wtype keys) and release held mouse buttons."""
        self.abort_event.set()
        with self._lock:
            procs = list(self._procs)
            self._procs.clear()
            buttons = list(self._held_buttons)
            self._held_buttons.clear()
            binary = str(vptr_binary or self._vptr_binary or "")

        killed = 0
        for proc in procs:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except Exception:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                try:
                    proc.wait(timeout=0.3)
                except Exception:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                killed += 1

        released = 0
        if binary and Path(binary).exists():
            for btn, wdisp in buttons:
                env = os.environ.copy()
                if wdisp:
                    env["WAYLAND_DISPLAY"] = wdisp
                try:
                    subprocess.run([binary, "up", btn], env=env, capture_output=True, timeout=2)
                    released += 1
                except Exception:
                    pass

        return {"killed_procs": killed, "released_buttons": released}
