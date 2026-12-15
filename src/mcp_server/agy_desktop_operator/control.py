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
        on_refresh_windows: Callable[[], list[dict[str, Any]]] | None = None,
        on_takeover_start: Callable[[], dict[str, Any]] | None = None,
        on_takeover_stop: Callable[[], dict[str, Any]] | None = None,
        on_cancel_plan: Callable[[str | None], dict[str, Any]] | None = None,
    ) -> None:
        self.gate = gate
        self.socket_path = gate.control_socket_path
        self._on_stop_background = on_stop_background
        self._on_refresh_preview = on_refresh_preview
        self._on_refresh_windows = on_refresh_windows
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
            # Read-only status query: never overwrite another active server's status.json with empty idle fields.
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
            raw_alts = args.get("alt_keys")
            alts = [str(k) for k in raw_alts] if isinstance(raw_alts, list) else None
            st = self.gate.toggle_scope(str(args.get("scope") or ""), alt_keys=alts)
            return {"ok": True, "state": st.model_dump()}

        if cmd == "refresh_windows":
            wins = self._on_refresh_windows() if self._on_refresh_windows else []
            self.gate.update_runtime(windows=wins)
            return {"ok": True, "windows": wins}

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

        if cmd == "wakeup":
            self.gate.refresh()
            self.gate.notify_wakeup()
            return {"ok": True, "woken": True}

        if cmd == "abort_inputs":
            self.gate.trigger_emergency_stop_callbacks()
            return {"ok": True, "aborted": True}

        if cmd == "cancel_plan":
            res = self._on_cancel_plan(args.get("job_id")) if self._on_cancel_plan else {"ok": True, "cancelled": False}
            return res

        return {"ok": False, "error": f"Unknown control command: {cmd}"}


# Commands that mutate shared state.json ONCE on the preferred server, then wake peer servers without re-mutating.
SINGLE_WRITER_WAKEUP_CMDS = {
    "resume",
    "set_policy",
    "toggle_scope",
    "approve",
    "trust_app",
    "deny",
}

BROADCAST_CMDS = {
    "cancel_plan",
}


def _pid_is_alive(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _discover_live_sockets(runtime_dir: Path) -> list[tuple[int, Path]]:
    """Find all live per-PID control sockets (`ctrl-<pid>.sock`) and reap dead ones."""
    live: list[tuple[int, Path]] = []
    if not runtime_dir.exists():
        return live
    for p in sorted(runtime_dir.glob("ctrl-*.sock")):
        stem = p.stem  # ctrl-<pid>
        try:
            pid = int(stem.split("-", 1)[1])
        except Exception:
            continue
        if _pid_is_alive(pid):
            live.append((pid, p))
        else:
            try:
                p.unlink(missing_ok=True)
            except Exception:
                pass
    legacy = runtime_dir / "control.sock"
    if legacy.exists():
        live.append((0, legacy))
    return live


def _query_socket(sock_path: Path, payload_bytes: bytes, timeout: float) -> dict[str, Any] | None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            s.connect(str(sock_path))
            s.sendall(payload_bytes)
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
        return None
    return None


def notify_peer_sockets(
    runtime_dir: Path,
    cmd: str = "wakeup",
    *,
    exclude_pid: int | None = None,
    timeout: float = 1.0,
) -> int:
    """Notify peer MCP server sockets (e.g. wakeup or abort_inputs) without mutating shared state."""
    ex = os.getpid() if exclude_pid is None else exclude_pid
    payload_bytes = (json.dumps({"cmd": cmd, "args": {}, "notify": False}) + "\n").encode("utf-8")
    notified = 0
    for pid, spath in _discover_live_sockets(runtime_dir):
        if pid == ex:
            continue
        if _query_socket(spath, payload_bytes, timeout) is not None:
            notified += 1
    return notified


def send_control_command(
    cmd: str,
    args: dict[str, Any] | None = None,
    *,
    data_dir: Path | str | None = None,
    runtime_dir: Path | str | None = None,
    notify: bool = True,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """Route control commands to per-PID MCP server sockets (single-writer mutation + peer wakeup/abort)."""
    gate = PolicyGate(data_dir=data_dir, runtime_dir=runtime_dir)
    live = _discover_live_sockets(gate.runtime_dir)
    payload_bytes = (json.dumps({"cmd": cmd, "args": args or {}, "notify": notify}) + "\n").encode("utf-8")

    # Determine preferred active server PID from status.json (the server running Sway or most recent tool)
    preferred_pid = 0
    if gate.status_path.exists():
        try:
            st_data = json.loads(gate.status_path.read_text(encoding="utf-8"))
            preferred_pid = int(st_data.get("server_pid") or 0)
        except Exception:
            preferred_pid = 0

    # Order sockets with preferred_pid first
    live.sort(key=lambda item: (0 if item[0] == preferred_pid and preferred_pid > 0 else 1, -item[0]))

    if cmd == "stop" and live:
        first_resp: dict[str, Any] | None = None
        handled_pid: int | None = None
        for pid, spath in live:
            resp = _query_socket(spath, payload_bytes, timeout)
            if resp is not None:
                first_resp = resp
                handled_pid = pid
                break
        if first_resp is not None:
            abort_bytes = (json.dumps({"cmd": "abort_inputs", "args": {}, "notify": False}) + "\n").encode("utf-8")
            for pid, spath in live:
                if pid != handled_pid:
                    _query_socket(spath, abort_bytes, min(timeout, 1.5))
            return first_resp
    elif cmd in SINGLE_WRITER_WAKEUP_CMDS and live:
        first_resp = None
        handled_pid = None
        for pid, spath in live:
            resp = _query_socket(spath, payload_bytes, timeout)
            if resp is not None:
                first_resp = resp
                handled_pid = pid
                break
        if first_resp is not None:
            wake_bytes = (json.dumps({"cmd": "wakeup", "args": {}, "notify": False}) + "\n").encode("utf-8")
            for pid, spath in live:
                if pid != handled_pid:
                    _query_socket(spath, wake_bytes, min(timeout, 1.0))
            return first_resp
    elif cmd in BROADCAST_CMDS and live:
        first_resp = None
        for idx, (_pid, spath) in enumerate(live):
            pbytes = (
                payload_bytes
                if idx == 0
                else (json.dumps({"cmd": cmd, "args": args or {}, "notify": False}) + "\n").encode("utf-8")
            )
            resp = _query_socket(spath, pbytes, timeout)
            if resp is not None:
                if resp.get("cancelled") or first_resp is None:
                    first_resp = resp
        if first_resp is not None:
            return first_resp
    elif live:
        for _pid, spath in live:
            resp = _query_socket(spath, payload_bytes, timeout)
            if resp is not None:
                return resp

    # Fallback: operate directly on canonical state files (zero idle daemons required).
    srv = ControlPlaneServer(gate)
    return srv.dispatch({"cmd": cmd, "args": args or {}, "notify": notify})
