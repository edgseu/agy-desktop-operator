"""On-demand Unix-domain Control Plane Server & Client for human-only HUD/CLI control."""

from __future__ import annotations

import json
import os
import socket
import threading
from pathlib import Path
from typing import Any, Callable

from .notify import notify_emergency_stop
from .policy import PolicyGate


class ControlPlaneServer:
    """Lightweight Unix socket server that runs ONLY while the MCP server process is alive."""

    def __init__(
        self,
        gate: PolicyGate,
        *,
        on_stop_background: Callable[[], dict[str, Any]] | None = None,
        on_refresh_preview: Callable[[], dict[str, Any]] | None = None,
        on_list_windows: Callable[[], list[dict[str, Any]]] | None = None,
        on_takeover_start: Callable[[], dict[str, Any]] | None = None,
        on_takeover_stop: Callable[[], dict[str, Any]] | None = None,
        on_cancel_plan: Callable[[str | None], dict[str, Any]] | None = None,
    ) -> None:
        self.gate = gate
        self.socket_path = gate.control_socket_path
        self._on_stop_background = on_stop_background
        self._on_refresh_preview = on_refresh_preview
        self._on_list_windows = on_list_windows
        self._on_takeover_start = on_takeover_start
        self._on_takeover_stop = on_takeover_stop
        self._on_cancel_plan = on_cancel_plan
        self._sock: socket.socket | None = None
        self._stop_flag = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.socket_path.unlink(missing_ok=True)
        except Exception:
            pass
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(self.socket_path))
        try:
            os.chmod(self.socket_path, 0o600)
        except Exception:
            pass
        sock.listen(16)
        sock.settimeout(0.5)
        self._sock = sock
        self._stop_flag.clear()
        self._thread = threading.Thread(target=self._serve, name="agy-control-sock", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_flag.set()
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        try:
            self.socket_path.unlink(missing_ok=True)
        except Exception:
            pass

    def _serve(self) -> None:
        while not self._stop_flag.is_set() and self._sock is not None:
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            try:
                self._handle_conn(conn)
            except Exception:
                pass
            finally:
                try:
                    conn.close()
                except Exception:
                    pass

    def _handle_conn(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        chunks: list[bytes] = []
        while True:
            data = conn.recv(8192)
            if not data:
                break
            chunks.append(data)
            if b"\n" in data:
                break
        raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if not raw:
            return
        try:
            req = json.loads(raw)
            resp = self.dispatch(req)
        except Exception as exc:
            resp = {"ok": False, "error": str(exc)}
        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

    def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        cmd = str(req.get("cmd") or "").strip().lower()
        args = req.get("args") or {}

        if cmd == "status":
            if self._on_list_windows:
                try:
                    self.gate.update_runtime(windows=self._on_list_windows())
                except Exception:
                    pass
            return {"ok": True, "status": self.gate._build_status_payload(self.gate.refresh())}

        if cmd == "stop":
            st = self.gate.emergency_stop()
            if req.get("notify", True):
                notify_emergency_stop()
            return {"ok": True, "state": st.model_dump()}

        if cmd == "resume":
            st = self.gate.resume()
            return {"ok": True, "state": st.model_dump()}

        if cmd == "set_policy":
            st = self.gate.set_policy(
                freedom_level=args.get("freedom_level"),
                mode=args.get("mode"),
                subagent_model=args.get("subagent_model"),
                scoped_windows=args.get("scoped_windows"),
                read_clipboard_level=args.get("read_clipboard_level"),
                human_takeover=args.get("human_takeover"),
            )
            return {"ok": True, "state": st.model_dump()}

        if cmd == "toggle_scope":
            st = self.gate.toggle_scope(str(args.get("scope") or ""))
            return {"ok": True, "state": st.model_dump()}

        if cmd == "approve":
            st = self.gate.resolve_approval(
                approval_id=args.get("approval_id"),
                approved=True,
                trust_app=False,
            )
            return {"ok": True, "state": st.model_dump()}

        if cmd == "trust_app":
            st = self.gate.resolve_approval(
                approval_id=args.get("approval_id"),
                approved=True,
                trust_app=True,
            )
            return {"ok": True, "state": st.model_dump()}

        if cmd == "deny":
            st = self.gate.resolve_approval(
                approval_id=args.get("approval_id"),
                approved=False,
                trust_app=False,
            )
            return {"ok": True, "state": st.model_dump()}

        if cmd == "stop_background":
            res = self._on_stop_background() if self._on_stop_background else {"stopped": True}
            self.gate.update_runtime(background_running=False, sway_pid=0, peek_running=False)
            return {"ok": True, **res}

        if cmd == "preview":
            res = self._on_refresh_preview() if self._on_refresh_preview else {"preview_path": None}
            return {"ok": True, **res}

        if cmd == "takeover_start":
            res = self._on_takeover_start() if self._on_takeover_start else {"ok": False, "error": "unsupported"}
            return res

        if cmd == "takeover_stop":
            res = self._on_takeover_stop() if self._on_takeover_stop else {"ok": True, "stopped": True}
            return res

        if cmd == "cancel_plan":
            res = self._on_cancel_plan(args.get("job_id")) if self._on_cancel_plan else {"ok": True, "cancelled": False}
            return res

        return {"ok": False, "error": f"Unknown control command: {cmd}"}


def send_control_command(
    cmd: str,
    args: dict[str, Any] | None = None,
    *,
    data_dir: Path | str | None = None,
    runtime_dir: Path | str | None = None,
    notify: bool = True,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Send a control command to the live MCP server over Unix socket, falling back to direct canonical state."""
    gate = PolicyGate(data_dir=data_dir, runtime_dir=runtime_dir)
    sock_path = gate.control_socket_path
    if sock_path.exists():
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(str(sock_path))
                payload = json.dumps({"cmd": cmd, "args": args or {}, "notify": notify}) + "\n"
                s.sendall(payload.encode("utf-8"))
                chunks: list[bytes] = []
                while True:
                    chunk = s.recv(8192)
                    if not chunk:
                        break
                    chunks.append(chunk)
                    if b"\n" in chunk:
                        break
                raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
                if raw:
                    return json.loads(raw)
        except Exception:
            # Stale socket or server shutting down; fall through to direct canonical state mutation.
            pass

    # Fallback: operate directly on canonical state files (zero idle daemons required).
    srv = ControlPlaneServer(gate)
    return srv.dispatch({"cmd": cmd, "args": args or {}, "notify": notify})
