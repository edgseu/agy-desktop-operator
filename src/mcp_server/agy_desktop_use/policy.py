"""Policy Gate: Unified Control State, Freedom Levels (0-3), Hard Safety Blocks, Action-Bound Approvals & Audit."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from .models import (
    ApprovalResolution,
    ApprovedToken,
    AuditEntry,
    PendingApproval,
    PolicyDecision,
    PolicyState,
    WindowInfo,
)
from .recovery import make_recovery

READ_ONLY_TOOLS = {
    "desktop_control_panel",
    "get_policy_summary",
    "list_windows",
    "capture_window",
    "capture_screen",
    "inspect_ui",
    "wait_for_event",
    "wait_for_visual_change",
    "wait_for_ui",
    "notify_user",
    "get_plan_status",
    "begin_task",
    "end_task",
}

SESSION_LIFECYCLE_TOOLS = {
    "start_background_session",
    "stop_background_session",
}

BLOCKED_WINDOW_PATTERNS = re.compile(
    r"(polkit|omarchy\.polkit|hyprpolkitagent|lxqt-policykit|gksudo|kdesudo|1password|bitwarden|keepassxc|kwallet|hyprlock)",
    re.IGNORECASE,
)

# Actual terminal emulators & command launchers (NOT general code editors where users write prose/docs).
TERMINAL_CLASSES = re.compile(
    r"^(foot|ghostty|alacritty|kitty|org\.omarchy\.herdr|wezterm|konsole|gnome-terminal|xterm|urxvt|st|walker|wofi|rofi|fuzzel|krunner)$",
    re.IGNORECASE,
)

FILE_MANAGER_CLASSES = re.compile(
    r"^(folio|org\.gnome\.nautilus|nautilus|dolphin|thunar|pcmanfm|nemo|caja)$",
    re.IGNORECASE,
)

PRIV_ESC_CMD_PATTERN = re.compile(
    r"(?:^|[;&|(\s])(?:/[\w/.-]+/)?(sudo|pkexec|doas|su|visudo|passwd)(?:\s|$)|(?:chmod|chown)\s+.*\s+/(?:etc|usr|bin|sbin|boot|var|lib)",
    re.IGNORECASE,
)

FILE_DELETE_CMD_PATTERN = re.compile(
    r"(?:^|[;&|(\s])(?:/[\w/.-]+/)?(rm|rmdir|unlink|shred|srm|trash-put)(?:\s|$)|gio\s+trash|dd\s+.*of=/dev/|mkfs|wipefs|pacman\s+-R|omarchy\s+remove|git\s+clean\s+-[a-zA-Z]*f|find\s+.*-delete",
    re.IGNORECASE,
)

DELETE_UI_NAME_PATTERN = re.compile(r"\b(delete|trash|remove|erase)\b", re.IGNORECASE)

APPROVAL_TTL_SECONDS = 180.0


def canonical_data_dir() -> Path:
    env_dir = os.environ.get("AGY_DESKTOP_DATA_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "share" / "agy-desktop-use"


def default_data_dir() -> Path:
    return canonical_data_dir()


def canonical_runtime_dir() -> Path:
    env_dir = os.environ.get("AGY_DESKTOP_RUNTIME_DIR")
    if env_dir:
        return Path(env_dir)
    xdg = os.environ.get("XDG_RUNTIME_DIR")
    if xdg:
        return Path(xdg) / "agy-desktop-use"
    return canonical_data_dir() / "runtime"


def global_stop_file(data_dir: Path | None = None) -> Path:
    base = data_dir if data_dir is not None else canonical_data_dir()
    return base / "STOP"


def global_status_file(runtime_dir: Path | None = None) -> Path:
    env_path = os.environ.get("AGY_DESKTOP_STATUS_FILE")
    if env_path:
        return Path(env_path)
    base = runtime_dir if runtime_dir is not None else canonical_runtime_dir()
    return base / "status.json"


def legacy_status_file() -> Path:
    return Path.home() / ".local" / "share" / "agy-desktop-use" / "status.json"


def detect_host_kind(plugin_data_hint: str | Path | None = None) -> str:
    """Detect whether we're running inside Antigravity CLI (no MCP App visibility enforcement) or Desktop."""
    env_host = (os.environ.get("AGY_DESKTOP_HOST") or "").strip().lower()
    if env_host in ("cli", "desktop"):
        return env_host
    hint = str(plugin_data_hint or "").lower()
    if "antigravity-cli" in hint:
        return "cli"
    return "desktop"


def compute_action_hash(tool: str, window_id: str = "", params: dict[str, Any] | None = None) -> str:
    """Compute a deterministic hash binding an approval to the exact tool, window, and parameters."""
    canonical = json.dumps(
        {"tool": tool, "window_id": window_id, "params": params or {}},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


class PolicyGate:
    def __init__(
        self,
        data_dir: Path | str | None = None,
        runtime_dir: Path | str | None = None,
        host_kind: str = "desktop",
        mirror_legacy_status: bool | None = None,
        on_emergency_stop: Callable[[], None] | None = None,
    ) -> None:
        self._isolated = data_dir is not None
        self._on_emergency_stop = on_emergency_stop
        self.data_dir = Path(data_dir) if data_dir else canonical_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if runtime_dir is not None:
            self.runtime_dir = Path(runtime_dir)
        elif self._isolated:
            self.runtime_dir = self.data_dir / "runtime"
        else:
            self.runtime_dir = canonical_runtime_dir()
        self.runtime_dir.mkdir(parents=True, exist_ok=True)

        self.host_kind = host_kind
        self._mirror_legacy_status = (not self._isolated) if mirror_legacy_status is None else mirror_legacy_status
        self.state_path = self.data_dir / "state.json"
        self.stop_file = self.data_dir / "STOP"
        self.audit_path = self.data_dir / "audit.jsonl"
        self.captures_dir = self.data_dir / "captures"
        self.captures_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._approval_event = threading.Event()
        self._runtime: dict[str, Any] = {
            "active_tool": "",
            "active_until": 0.0,
            "background_running": False,
            "sway_pid": 0,
            "peek_running": False,
            "server_pid": os.getpid(),
            "host_kind": host_kind,
            "banner_kind": "",
            "banner_text": "",
            "windows": [],
            "plan_progress": None,
            "task_locks": {},
        }
        self._last_ipc_nudge = 0.0
        self._term_buffers: dict[str, str] = {}
        self.state = self._load_state()

    @property
    def status_path(self) -> Path:
        if os.environ.get("AGY_DESKTOP_STATUS_FILE"):
            return Path(os.environ["AGY_DESKTOP_STATUS_FILE"])
        return self.runtime_dir / "status.json"

    @property
    def control_socket_path(self) -> Path:
        return self.runtime_dir / f"ctrl-{os.getpid()}.sock"

    @property
    def _state_lock_path(self) -> Path:
        return self.data_dir / "state.lock"

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        self._state_lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self._state_lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _load_state(self) -> PolicyState:
        if self.state_path.exists():
            try:
                st = PolicyState.model_validate_json(self.state_path.read_text(encoding="utf-8"))
                now = time.time()
                st.approved_tokens = [t for t in st.approved_tokens if t.expires_at > now]
                if st.pending_approval and st.pending_approval.expires_at and st.pending_approval.expires_at < now:
                    st.pending_approval = None
                return st
            except Exception:
                pass
        state = PolicyState()
        self._save_state(state)
        return state

    def _write_json_atomic(self, target: Path, payload: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + f".{os.getpid()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(target)

    def _build_status_payload(self, state: PolicyState, clear_pending: bool = False) -> dict[str, Any]:
        pending = None if clear_pending else state.pending_approval
        stopped = state.stopped or self.stop_file.exists() or global_stop_file().exists()
        # Keep active_until coherent with clock
        active_until = float(self._runtime.get("active_until") or 0.0)
        active_tool = str(self._runtime.get("active_tool") or "")
        bg_running = bool(self._runtime.get("background_running"))
        sway_pid = int(self._runtime.get("sway_pid") or 0) if bg_running else 0
        # Preserve live background session info written by another active MCP server process
        if not bg_running and self.status_path.exists():
            try:
                existing = json.loads(self.status_path.read_text(encoding="utf-8"))
                other_pid = int(existing.get("server_pid") or 0)
                other_sway = int(existing.get("sway_pid") or 0)
                if existing.get("background_running") and other_pid != os.getpid() and other_sway > 1:
                    try:
                        os.kill(other_sway, 0)
                        bg_running = True
                        sway_pid = other_sway
                        if active_until <= 0 and float(existing.get("active_until") or 0) > time.time():
                            active_until = float(existing["active_until"])
                            active_tool = str(existing.get("active_tool") or "")
                    except OSError:
                        pass
            except Exception:
                pass
        return {
            "freedom_level": state.freedom_level,
            "mode": state.mode,
            "subagent_model": state.subagent_model,
            "read_clipboard_level": state.read_clipboard_level,
            "scoped_windows": list(state.scoped_windows),
            "stopped": stopped,
            "human_takeover": state.human_takeover,
            "has_pending_approval": pending is not None,
            "pending_approval": pending.model_dump() if pending else None,
            "background_running": bg_running,
            "peek_running": bool(self._runtime.get("peek_running")),
            "active_tool": active_tool,
            "active_until": active_until,
            "server_pid": int(self._runtime.get("server_pid") or 0),
            "sway_pid": sway_pid,
            "host_kind": str(self._runtime.get("host_kind") or self.host_kind),
            "banner_kind": str(self._runtime.get("banner_kind") or ""),
            "banner_text": str(self._runtime.get("banner_text") or ""),
            "windows": list(self._runtime.get("windows") or []),
            "plan_progress": self._runtime.get("plan_progress"),
            "task_locks": dict(self._runtime.get("task_locks") or {}),
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }

    def _nudge_omarchy_shell(self) -> None:
        """Fire a non-blocking ShellIpc nudge so BarWidget.qml reloads immediately even across atomic renames."""
        if self._isolated or os.environ.get("AGY_DESKTOP_NO_NOTIFY") == "1":
            return
        now = time.monotonic()
        if (now - self._last_ipc_nudge) < 0.15:
            return
        self._last_ipc_nudge = now
        exe = shutil.which("omarchy-shell")
        if not exe:
            return
        try:
            subprocess.Popen(
                [exe, "agyDesktop", "sync"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            pass

    def _write_status_mirror(self, state: PolicyState, clear_pending: bool = False) -> None:
        payload_str = json.dumps(self._build_status_payload(state, clear_pending=clear_pending))
        primary = self.status_path
        self._write_json_atomic(primary, payload_str)
        if self._mirror_legacy_status:
            legacy = legacy_status_file()
            if legacy.resolve() != primary.resolve():
                try:
                    self._write_json_atomic(legacy, payload_str)
                except Exception:
                    pass
        self._nudge_omarchy_shell()

    def update_runtime(
        self,
        *,
        active_tool: str | None = None,
        ttl_seconds: float | None = None,
        background_running: bool | None = None,
        sway_pid: int | None = None,
        peek_running: bool | None = None,
        banner_kind: str | None = None,
        banner_text: str | None = None,
        windows: list[dict[str, Any]] | None = None,
        plan_progress: dict[str, Any] | None = None,
        clear_plan_progress: bool = False,
        task_locks: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self.refresh()
            if ttl_seconds is not None:
                self._runtime["active_until"] = time.time() + ttl_seconds if ttl_seconds > 0 else 0.0
                if ttl_seconds <= 0 and active_tool is None:
                    self._runtime["active_tool"] = ""
            if active_tool is not None:
                self._runtime["active_tool"] = active_tool
            if background_running is not None:
                self._runtime["background_running"] = bool(background_running)
                if not background_running:
                    self._runtime["sway_pid"] = 0
            if sway_pid is not None:
                self._runtime["sway_pid"] = int(sway_pid)
            if peek_running is not None:
                self._runtime["peek_running"] = bool(peek_running)
            if banner_kind is not None:
                self._runtime["banner_kind"] = banner_kind
            if banner_text is not None:
                self._runtime["banner_text"] = banner_text
            if windows is not None:
                self._runtime["windows"] = windows
            if clear_plan_progress:
                self._runtime["plan_progress"] = None
            elif plan_progress is not None:
                self._runtime["plan_progress"] = plan_progress
            if task_locks is not None:
                self._runtime["task_locks"] = task_locks
            self._runtime["server_pid"] = os.getpid()
            self._write_status_mirror(self.state)

    def mark_activity(
        self,
        tool: str,
        ttl_seconds: float = 15.0,
        background_running: bool | None = None,
        sway_pid: int | None = None,
    ) -> None:
        self.update_runtime(
            active_tool=tool if ttl_seconds > 0 else "",
            ttl_seconds=ttl_seconds,
            background_running=background_running,
            sway_pid=sway_pid,
        )

    def mark_shutdown(self) -> None:
        """Clear transient activity, pending approval, and background flags on server exit."""
        with self._lock:
            try:
                self.refresh()
            except Exception:
                pass
            if self.state.pending_approval is not None or self.state.human_takeover:
                self.state.pending_approval = None
                self.state.human_takeover = False
                try:
                    self._write_json_atomic(self.state_path, self.state.model_dump_json(indent=2))
                except Exception:
                    pass
            self._runtime.update(
                {
                    "active_tool": "",
                    "active_until": 0.0,
                    "background_running": False,
                    "sway_pid": 0,
                    "peek_running": False,
                    "server_pid": 0,
                    "banner_kind": "",
                    "banner_text": "",
                }
            )
            self._write_status_mirror(self.state, clear_pending=True)

    def _save_state(self, state: PolicyState) -> None:
        with self._file_lock():
            self._write_json_atomic(self.state_path, state.model_dump_json(indent=2))
            self._write_status_mirror(state)

    def refresh(self) -> PolicyState:
        with self._lock:
            self.state = self._load_state()
            return self.state

    def is_stopped(self) -> bool:
        with self._lock:
            self.refresh()
            return self.state.stopped or self.stop_file.exists() or global_stop_file().exists()

    def emergency_stop(self) -> PolicyState:
        with self._lock:
            self.refresh()
            self.stop_file.write_text("STOP\n", encoding="utf-8")
            if not self._isolated:
                gstop = global_stop_file()
                gstop.parent.mkdir(parents=True, exist_ok=True)
                gstop.write_text("STOP\n", encoding="utf-8")
            if self.state.pending_approval:
                self.state.last_resolution = ApprovalResolution(
                    approval_id=self.state.pending_approval.approval_id,
                    decision="denied",
                    resolved_at=time.time(),
                )
            self.state.stopped = True
            self.state.freedom_level = 0
            self.state.pending_approval = None
            self.state.approved_tokens.clear()
            self.state.approved_ids.clear()
            self._runtime["active_tool"] = ""
            self._runtime["active_until"] = 0.0
            self._runtime["plan_progress"] = None
            self._save_state(self.state)
            self._approval_event.set()
            if self._on_emergency_stop:
                try:
                    self._on_emergency_stop()
                except Exception:
                    pass
            return self.state

    def resume(self) -> PolicyState:
        with self._lock:
            self.refresh()
            if self.stop_file.exists():
                self.stop_file.unlink()
            gstop = global_stop_file()
            if gstop.exists():
                gstop.unlink()
            self.state.stopped = False
            self.state.human_takeover = False
            self._save_state(self.state)
            self._approval_event.set()
            return self.state

    def set_policy(
        self,
        freedom_level: int | None = None,
        mode: str | None = None,
        subagent_model: str | None = None,
        scoped_windows: list[str] | None = None,
        read_clipboard_level: int | None = None,
        human_takeover: bool | None = None,
    ) -> PolicyState:
        with self._lock:
            self.refresh()
            if freedom_level is not None:
                self.state.freedom_level = max(0, min(3, int(freedom_level)))
            if mode in ("watch", "background"):
                self.state.mode = mode  # type: ignore[assignment]
            if subagent_model in ("inherit", "flash", "pro"):
                self.state.subagent_model = subagent_model  # type: ignore[assignment]
            if scoped_windows is not None:
                self.state.scoped_windows = list(dict.fromkeys(w for w in scoped_windows if w))
            if read_clipboard_level is not None:
                self.state.read_clipboard_level = max(0, min(1, int(read_clipboard_level)))
            if human_takeover is not None:
                self.state.human_takeover = bool(human_takeover)
            self._save_state(self.state)
            self._approval_event.set()
            return self.state

    def toggle_scope(self, scope_key: str) -> PolicyState:
        with self._lock:
            self.refresh()
            if scope_key in self.state.scoped_windows:
                self.state.scoped_windows = [w for w in self.state.scoped_windows if w != scope_key]
            elif scope_key:
                self.state.scoped_windows.append(scope_key)
            self._save_state(self.state)
            return self.state

    def add_scope(self, scope_key: str) -> PolicyState:
        with self._lock:
            self.refresh()
            if scope_key and scope_key not in self.state.scoped_windows:
                self.state.scoped_windows.append(scope_key)
                self._save_state(self.state)
            return self.state

    def resolve_approval(
        self,
        approval_id: str | None = None,
        approved: bool = False,
        trust_app: bool = False,
    ) -> PolicyState:
        """Resolve a pending Level 1 approval (Approve, Trust App -> L2, or Deny)."""
        with self._lock:
            self.refresh()
            pending = self.state.pending_approval
            if not pending:
                return self.state
            if approval_id and pending.approval_id != approval_id:
                return self.state

            now = time.time()
            decision: str = "denied"
            if approved or trust_app:
                self.state.approved_tokens.append(
                    ApprovedToken(
                        approval_id=pending.approval_id,
                        action_hash=pending.action_hash,
                        expires_at=now + APPROVAL_TTL_SECONDS,
                    )
                )
                decision = "trusted_app" if trust_app else "approved"
                if trust_app:
                    scope_target = pending.window_id or pending.window_class
                    if scope_target and scope_target not in self.state.scoped_windows:
                        self.state.scoped_windows.append(scope_target)
                    if pending.window_class and pending.window_class not in self.state.scoped_windows:
                        self.state.scoped_windows.append(pending.window_class)
                    if self.state.freedom_level == 1:
                        self.state.freedom_level = 2

            self.state.last_resolution = ApprovalResolution(
                approval_id=pending.approval_id,
                decision=decision,  # type: ignore[arg-type]
                resolved_at=now,
            )
            self.state.pending_approval = None
            self._save_state(self.state)
            self._approval_event.set()
            return self.state

    def notify_wakeup(self) -> None:
        self._approval_event.set()

    def wait_for_approval(
        self,
        approval_id: str,
        action_hash: str,
        timeout_seconds: float = 60.0,
        on_heartbeat: Callable[[float], None] | None = None,
    ) -> PolicyDecision:
        """Block in-tool waiting for human resolution via HUD, CLI, or MCP App."""
        deadline = time.monotonic() + max(0.1, timeout_seconds)
        last_hb = time.monotonic()
        while True:
            with self._lock:
                self.refresh()
                if self.is_stopped():
                    return PolicyDecision(
                        allowed=False,
                        reason="EMERGENCY_STOP_ACTIVE",
                        recovery=make_recovery("EMERGENCY_STOP_ACTIVE"),
                    )

                # Check if approved token was issued for this exact approval + action_hash
                now = time.time()
                for idx, tok in enumerate(self.state.approved_tokens):
                    if tok.approval_id == approval_id and tok.action_hash == action_hash and tok.expires_at > now:
                        self.state.approved_tokens.pop(idx)
                        self._save_state(self.state)
                        reason = (
                            "trusted_app_by_user"
                            if (
                                self.state.last_resolution
                                and self.state.last_resolution.approval_id == approval_id
                                and self.state.last_resolution.decision == "trusted_app"
                            )
                            else "approved_by_user"
                        )
                        return PolicyDecision(allowed=True, reason=reason, approval_id=approval_id)

                # Check if explicitly denied
                if (
                    self.state.last_resolution
                    and self.state.last_resolution.approval_id == approval_id
                    and self.state.last_resolution.decision == "denied"
                ):
                    return PolicyDecision(
                        allowed=False,
                        reason="DENIED_BY_USER",
                        approval_id=approval_id,
                        recovery=make_recovery("DENIED_BY_USER"),
                    )

                # Check if user bumped freedom level to 3 (or 2 with window now scoped)
                if self.state.pending_approval is None and self.state.freedom_level >= 3:
                    return PolicyDecision(allowed=True, reason="escalated_by_user", approval_id=approval_id)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return PolicyDecision(
                    allowed=False,
                    reason="APPROVAL_TIMED_OUT",
                    needs_approval=True,
                    approval_id=approval_id,
                    recovery=make_recovery("APPROVAL_TIMED_OUT", approval_id=approval_id),
                )

            if on_heartbeat and (time.monotonic() - last_hb) >= 4.0:
                last_hb = time.monotonic()
                try:
                    on_heartbeat(remaining)
                except Exception:
                    pass

            # Wait briefly on in-process event (woken immediately by control.sock / MCP App)
            # AND poll file every 0.35s so external CLI/HUD edits without socket also wake fast.
            self._approval_event.clear()
            self._approval_event.wait(timeout=min(0.35, remaining))

    def is_window_hard_blocked(self, win: WindowInfo | None) -> str | None:
        if not win:
            return None
        for field in (win.window_class, win.initial_class, win.title):
            if field and BLOCKED_WINDOW_PATTERNS.search(field):
                return f"HARD_BLOCK: sensitive/privileged window '{field}' is permanently off-limits"
        return None

    @staticmethod
    def _keys_to_terminal_fragment(keys: list[str]) -> tuple[str, bool]:
        """Convert a key combo into (typed_fragment, clears_line_buffer) for terminal safety scanning."""
        low = [k.strip().lower() for k in keys if k and k.strip()]
        if not low:
            return "", False
        mods = {k for k in low if k in ("ctrl", "control", "alt", "super", "meta", "shift")}
        non_mods = [k for k in low if k not in mods]
        if any(k in ("return", "enter", "kp_enter") for k in non_mods):
            return "", True
        if ("ctrl" in mods or "control" in mods) and any(k in ("c", "u", "d", "l") for k in non_mods):
            return "", True
        if mods - {"shift"}:
            return "", False
        if len(non_mods) == 1:
            k = non_mods[0]
            if k == "space":
                return " ", False
            if len(k) == 1 and k.isprintable():
                return k, False
        return "", False

    def record_terminal_text(self, window_id: str, text: str) -> None:
        """Update the rolling 128-char per-terminal-window keystroke buffer."""
        if not window_id or not text:
            return
        with self._lock:
            buf = self._term_buffers.get(window_id, "")
            if "\n" in text or "\r" in text:
                tail = re.split(r"[\r\n]+", text)[-1]
                self._term_buffers[window_id] = tail[-128:]
            else:
                self._term_buffers[window_id] = (buf + text)[-128:]

    def record_terminal_keys(self, window_id: str, keys: list[str]) -> None:
        """Update or clear the rolling per-terminal-window keystroke buffer for key presses."""
        if not window_id:
            return
        frag, clears = self._keys_to_terminal_fragment(keys)
        with self._lock:
            if clears:
                self._term_buffers.pop(window_id, None)
            elif frag:
                buf = self._term_buffers.get(window_id, "")
                self._term_buffers[window_id] = (buf + frag)[-128:]

    def check_hard_blocks(
        self,
        tool: str,
        win: WindowInfo | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        text: str | None = None,
        keys: list[str] | None = None,
        element_name: str | None = None,
    ) -> str | None:
        if win_reason := self.is_window_hard_blocked(win):
            return win_reason

        if tool == "launch_app" and command:
            full_cmd = " ".join([command, *(args or [])]).strip()
            if PRIV_ESC_CMD_PATTERN.search(full_cmd):
                return "HARD_BLOCK: privilege escalation commands (sudo/pkexec/doas/su) are forbidden"
            if FILE_DELETE_CMD_PATTERN.search(full_cmd):
                return "HARD_BLOCK: file-deletion commands are forbidden"

        if tool == "type_text" and text:
            is_term = bool(win and TERMINAL_CLASSES.search(win.window_class))
            if is_term:
                prev = self._term_buffers.get(win.stable_id, "") if win else ""
                for candidate in (text, (prev + text)[-256:]):
                    if PRIV_ESC_CMD_PATTERN.search(candidate):
                        return "HARD_BLOCK: typing privilege escalation commands is forbidden in terminals"
                    if FILE_DELETE_CMD_PATTERN.search(candidate):
                        return "HARD_BLOCK: typing file-deletion commands is forbidden in terminals"

        if tool in ("press_keys", "hold_keys") and keys and win:
            if TERMINAL_CLASSES.search(win.window_class):
                frag, _ = self._keys_to_terminal_fragment(keys)
                if frag:
                    prev = self._term_buffers.get(win.stable_id, "")
                    combined = (prev + frag)[-256:]
                    if PRIV_ESC_CMD_PATTERN.search(combined):
                        return "HARD_BLOCK: typing privilege escalation commands is forbidden in terminals"
                    if FILE_DELETE_CMD_PATTERN.search(combined):
                        return "HARD_BLOCK: typing file-deletion commands is forbidden in terminals"
            if FILE_MANAGER_CLASSES.search(win.window_class):
                if any(k.strip().lower() in ("delete", "del") for k in keys):
                    return "HARD_BLOCK: Delete key is blocked inside file managers"

        if (
            tool in ("ui_do_action", "click")
            and element_name
            and win
            and FILE_MANAGER_CLASSES.search(win.window_class)
        ):
            if DELETE_UI_NAME_PATTERN.search(element_name):
                return f"HARD_BLOCK: delete/trash UI action '{element_name}' is blocked in file managers"

        return None

    def _window_in_scope(self, win: WindowInfo | None) -> bool:
        if not win:
            return False
        return (
            win.stable_id in self.state.scoped_windows
            or win.window_class in self.state.scoped_windows
            or win.address in self.state.scoped_windows
        )

    def evaluate(
        self,
        tool: str,
        win: WindowInfo | None = None,
        approval_id: str | None = None,
        action_params: dict[str, Any] | None = None,
        summary: str = "",
        preview_path: str | None = None,
        steps: list[str] | None = None,
        command: str | None = None,
        args: list[str] | None = None,
        text: str | None = None,
        keys: list[str] | None = None,
        element_name: str | None = None,
        mode_override: str | None = None,
    ) -> PolicyDecision:
        with self._lock:
            self.refresh()

            if hard_reason := self.check_hard_blocks(
                tool=tool,
                win=win,
                command=command,
                args=args,
                text=text,
                keys=keys,
                element_name=element_name,
            ):
                return PolicyDecision(
                    allowed=False,
                    reason=hard_reason,
                    hard_blocked=True,
                    recovery=make_recovery(hard_reason),
                )

            if tool in READ_ONLY_TOOLS:
                return PolicyDecision(allowed=True, reason="read_only_allowed")

            if tool == "read_clipboard" and self.state.read_clipboard_level == 0:
                return PolicyDecision(allowed=True, reason="read_clipboard_level_0_allowed")

            if self.is_stopped():
                return PolicyDecision(
                    allowed=False,
                    reason="EMERGENCY_STOP_ACTIVE",
                    recovery=make_recovery("EMERGENCY_STOP_ACTIVE"),
                )

            effective_mode = mode_override if mode_override in ("watch", "background") else self.state.mode
            if effective_mode == "background" and self.state.human_takeover and tool not in SESSION_LIFECYCLE_TOOLS:
                return PolicyDecision(
                    allowed=False,
                    reason="HUMAN_TAKEOVER_ACTIVE",
                    recovery=make_recovery("HUMAN_TAKEOVER_ACTIVE"),
                )

            level = self.state.freedom_level
            if level == 0:
                return PolicyDecision(
                    allowed=False,
                    reason="BLOCKED_BY_LEVEL_0_OBSERVE",
                    recovery=make_recovery("BLOCKED_BY_LEVEL_0_OBSERVE"),
                )

            action_hash = compute_action_hash(
                tool=tool,
                window_id=win.stable_id if win else "",
                params=action_params
                if action_params is not None
                else {
                    "command": command,
                    "args": args,
                    "text": text,
                    "keys": keys,
                    "element_name": element_name,
                    "steps": steps,
                },
            )

            if level == 1:
                now = time.time()
                if approval_id:
                    for idx, tok in enumerate(self.state.approved_tokens):
                        if tok.approval_id == approval_id and tok.expires_at > now:
                            if tok.action_hash != action_hash:
                                return PolicyDecision(
                                    allowed=False,
                                    reason="APPROVAL_MISMATCH: approval_id does not match this action/target",
                                    recovery=make_recovery("APPROVAL_MISMATCH"),
                                )
                            self.state.approved_tokens.pop(idx)
                            self._save_state(self.state)
                            return PolicyDecision(
                                allowed=True, reason="approved_by_user", approval_id=approval_id
                            )

                new_id = str(uuid.uuid4())[:8]
                self.state.pending_approval = PendingApproval(
                    approval_id=new_id,
                    action=tool,
                    window_id=win.stable_id if win else "",
                    window_class=win.window_class if win else "",
                    window_title=win.title[:60] if win else "",
                    summary=summary or f"{tool} on {win.window_class if win else 'desktop'}",
                    action_hash=action_hash,
                    preview_path=preview_path,
                    steps=list(steps or []),
                    created_at=datetime.now(timezone.utc).isoformat(),
                    expires_at=now + APPROVAL_TTL_SECONDS,
                )
                self._save_state(self.state)
                return PolicyDecision(
                    allowed=False,
                    reason="NEEDS_APPROVAL",
                    needs_approval=True,
                    approval_id=new_id,
                    recovery=make_recovery("NEEDS_APPROVAL", approval_id=new_id),
                )

            if level == 2:
                if effective_mode == "background":
                    return PolicyDecision(allowed=True, reason="scoped_background_allowed")
                if tool in SESSION_LIFECYCLE_TOOLS:
                    return PolicyDecision(allowed=True, reason="level_2_session_lifecycle_allowed")
                if tool == "launch_app":
                    return PolicyDecision(allowed=True, reason="level_2_launch_allowed")
                if tool == "read_clipboard":
                    return PolicyDecision(allowed=True, reason="level_2_clipboard_allowed")
                if self._window_in_scope(win):
                    return PolicyDecision(allowed=True, reason="scoped_window_allowed")
                reason = f"OUT_OF_SCOPE: window '{win.window_class if win else 'unknown'}' not in scoped_windows"
                return PolicyDecision(
                    allowed=False,
                    reason=reason,
                    recovery=make_recovery(reason, window_id=win.stable_id if win else None),
                )

            return PolicyDecision(allowed=True, reason="level_3_autonomous_allowed")

    def assert_focus_lock(self, expected_window_id: str, active_window: WindowInfo | None) -> None:
        if not active_window or active_window.stable_id != expected_window_id:
            actual = active_window.stable_id if active_window else "none"
            raise RuntimeError(
                f"FOCUS_LOCK_ABORT: expected active window {expected_window_id}, got {actual}"
            )

    def audit(
        self,
        tool: str,
        decision: PolicyDecision,
        win: WindowInfo | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        entry = AuditEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            tool=tool,
            freedom_level=self.state.freedom_level,
            mode=self.state.mode,
            window_id=win.stable_id if win else None,
            window_class=win.window_class if win else None,
            allowed=decision.allowed,
            reason=decision.reason,
            details=details or {},
        )
        with self.audit_path.open("a", encoding="utf-8") as f:
            f.write(entry.model_dump_json() + "\n")
