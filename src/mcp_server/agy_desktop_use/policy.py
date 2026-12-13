"""Policy Gate: Freedom Levels (0-3), Hard Safety Blocks, Focus-Lock, Kill Switch & Audit Log."""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import AuditEntry, PendingApproval, PolicyDecision, PolicyState, WindowInfo

READ_ONLY_TOOLS = {
    "desktop_control_panel",
    "get_policy_summary",
    "list_windows",
    "capture_window",
    "inspect_ui",
    "wait_for_event",
    "wait_for_visual_change",
    "read_clipboard",
}

BLOCKED_WINDOW_PATTERNS = re.compile(
    r"(polkit|omarchy\.polkit|hyprpolkitagent|lxqt-policykit|gksudo|kdesudo|1password|bitwarden|keepassxc|kwallet|hyprlock)",
    re.IGNORECASE,
)

TERMINAL_CLASSES = re.compile(
    r"^(foot|ghostty|alacritty|kitty|org\.omarchy\.herdr|wezterm|konsole|gnome-terminal|codium|code)$",
    re.IGNORECASE,
)

FILE_MANAGER_CLASSES = re.compile(
    r"^(folio|org\.gnome\.nautilus|nautilus|dolphin|thunar|pcmanfm)$",
    re.IGNORECASE,
)

PRIV_ESC_CMD_PATTERN = re.compile(
    r"(?:^|[;&|\s])(sudo|pkexec|doas|su|visudo|passwd)(?:\s|$)|(?:chmod|chown)\s+.*\s+/(?:etc|usr|bin|sbin|boot|var|lib)",
    re.IGNORECASE,
)

FILE_DELETE_CMD_PATTERN = re.compile(
    r"(?:^|[;&|\s])(rm|rmdir|unlink|shred|srm|trash-put)(?:\s|$)|gio\s+trash|dd\s+.*of=/dev/|mkfs|wipefs|pacman\s+-R|omarchy\s+remove|git\s+clean\s+-[a-zA-Z]*f",
    re.IGNORECASE,
)

DELETE_UI_NAME_PATTERN = re.compile(r"\b(delete|trash|remove|erase)\b", re.IGNORECASE)


def default_data_dir() -> Path:
    env_dir = os.environ.get("AGY_DESKTOP_DATA_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "share" / "agy-desktop-use"


def global_stop_file() -> Path:
    return Path.home() / ".local" / "share" / "agy-desktop-use" / "STOP"


def global_status_file() -> Path:
    env_path = os.environ.get("AGY_DESKTOP_STATUS_FILE")
    if env_path:
        return Path(env_path)
    return Path.home() / ".local" / "share" / "agy-desktop-use" / "status.json"


class PolicyGate:
    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.data_dir / "state.json"
        self.stop_file = self.data_dir / "STOP"
        self.audit_path = self.data_dir / "audit.jsonl"
        self.captures_dir = self.data_dir / "captures"
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.state = self._load_state()

    def _load_state(self) -> PolicyState:
        if self.state_path.exists():
            try:
                return PolicyState.model_validate_json(self.state_path.read_text(encoding="utf-8"))
            except Exception:
                pass
        state = PolicyState()
        self._save_state(state)
        return state

    def _write_status_mirror(
        self,
        state: PolicyState,
        active_tool: str = "",
        active_until: float = 0.0,
        background_running: bool = False,
        server_pid: int | None = None,
        sway_pid: int = 0,
        clear_pending: bool = False,
    ) -> None:
        gstatus = global_status_file()
        gstatus.parent.mkdir(parents=True, exist_ok=True)
        has_pending = False if clear_pending else (state.pending_approval is not None)
        pid_val = os.getpid() if server_pid is None else int(server_pid)
        payload = {
            "freedom_level": state.freedom_level,
            "mode": state.mode,
            "stopped": state.stopped or self.stop_file.exists() or global_stop_file().exists(),
            "has_pending_approval": has_pending,
            "background_running": background_running,
            "active_tool": active_tool,
            "active_until": active_until,
            "server_pid": pid_val,
            "sway_pid": int(sway_pid) if background_running else 0,
            "last_updated": datetime.now(timezone.utc).isoformat(),
        }
        tmp = gstatus.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(gstatus)

    def mark_activity(
        self,
        tool: str,
        ttl_seconds: float = 15.0,
        background_running: bool = False,
        sway_pid: int = 0,
    ) -> None:
        self.refresh()
        until = time.time() + ttl_seconds if ttl_seconds > 0 else 0.0
        self._write_status_mirror(
            self.state,
            active_tool=tool if ttl_seconds > 0 else "",
            active_until=until,
            background_running=background_running,
            server_pid=os.getpid(),
            sway_pid=sway_pid,
        )

    def mark_shutdown(self) -> None:
        """Clear transient activity, pending approval, and background flags on server exit."""
        try:
            self.refresh()
        except Exception:
            pass
        if self.state.pending_approval is not None:
            self.state.pending_approval = None
            try:
                tmp = self.state_path.with_suffix(".json.tmp")
                tmp.write_text(self.state.model_dump_json(indent=2), encoding="utf-8")
                tmp.replace(self.state_path)
            except Exception:
                pass
        self._write_status_mirror(
            self.state,
            active_tool="",
            active_until=0.0,
            background_running=False,
            server_pid=0,
            sway_pid=0,
            clear_pending=True,
        )

    def _save_state(self, state: PolicyState) -> None:
        tmp = self.state_path.with_suffix(".json.tmp")
        tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
        tmp.replace(self.state_path)
        self._write_status_mirror(state)

    def refresh(self) -> PolicyState:
        self.state = self._load_state()
        return self.state

    def is_stopped(self) -> bool:
        self.refresh()
        return self.state.stopped or self.stop_file.exists() or global_stop_file().exists()

    def emergency_stop(self) -> PolicyState:
        self.stop_file.write_text("STOP\n", encoding="utf-8")
        gstop = global_stop_file()
        gstop.parent.mkdir(parents=True, exist_ok=True)
        gstop.write_text("STOP\n", encoding="utf-8")
        self.state.stopped = True
        self.state.freedom_level = 0
        self.state.pending_approval = None
        self._save_state(self.state)
        return self.state

    def resume(self) -> PolicyState:
        if self.stop_file.exists():
            self.stop_file.unlink()
        gstop = global_stop_file()
        if gstop.exists():
            gstop.unlink()
        self.state.stopped = False
        self._save_state(self.state)
        return self.state

    def set_policy(
        self,
        freedom_level: int | None = None,
        mode: str | None = None,
        subagent_model: str | None = None,
        scoped_windows: list[str] | None = None,
    ) -> PolicyState:
        self.refresh()
        if freedom_level is not None:
            self.state.freedom_level = max(0, min(3, int(freedom_level)))
        if mode in ("watch", "background"):
            self.state.mode = mode  # type: ignore[assignment]
        if subagent_model in ("inherit", "flash", "pro"):
            self.state.subagent_model = subagent_model  # type: ignore[assignment]
        if scoped_windows is not None:
            self.state.scoped_windows = list(scoped_windows)
        self._save_state(self.state)
        return self.state

    def resolve_approval(self, approval_id: str, approved: bool) -> PolicyState:
        self.refresh()
        if self.state.pending_approval and self.state.pending_approval.approval_id == approval_id:
            if approved and approval_id not in self.state.approved_ids:
                self.state.approved_ids.append(approval_id)
            self.state.pending_approval = None
            self._save_state(self.state)
        return self.state

    def is_window_hard_blocked(self, win: WindowInfo | None) -> str | None:
        if not win:
            return None
        for field in (win.window_class, win.initial_class, win.title):
            if field and BLOCKED_WINDOW_PATTERNS.search(field):
                return f"HARD_BLOCK: sensitive/privileged window '{field}' is permanently off-limits"
        return None

    def check_hard_blocks(
        self,
        tool: str,
        win: WindowInfo | None = None,
        command: str | None = None,
        text: str | None = None,
        keys: list[str] | None = None,
        element_name: str | None = None,
    ) -> str | None:
        if win_reason := self.is_window_hard_blocked(win):
            return win_reason

        if tool == "launch_app" and command:
            if PRIV_ESC_CMD_PATTERN.search(command):
                return "HARD_BLOCK: privilege escalation commands (sudo/pkexec/doas/su) are forbidden"
            if FILE_DELETE_CMD_PATTERN.search(command):
                return "HARD_BLOCK: file-deletion commands are forbidden"

        if tool == "type_text" and text:
            is_term = bool(win and TERMINAL_CLASSES.search(win.window_class))
            if is_term or PRIV_ESC_CMD_PATTERN.search(text) or FILE_DELETE_CMD_PATTERN.search(text):
                if PRIV_ESC_CMD_PATTERN.search(text):
                    return "HARD_BLOCK: typing privilege escalation commands is forbidden"
                if FILE_DELETE_CMD_PATTERN.search(text):
                    return "HARD_BLOCK: typing file-deletion commands is forbidden"

        if tool == "press_keys" and keys and win and FILE_MANAGER_CLASSES.search(win.window_class):
            if any(k.strip().lower() in ("delete", "del") for k in keys):
                return "HARD_BLOCK: Delete key is blocked inside file managers"

        if tool == "ui_do_action" and element_name and win and FILE_MANAGER_CLASSES.search(win.window_class):
            if DELETE_UI_NAME_PATTERN.search(element_name):
                return f"HARD_BLOCK: delete/trash UI action '{element_name}' is blocked in file managers"

        return None

    def evaluate(
        self,
        tool: str,
        win: WindowInfo | None = None,
        approval_id: str | None = None,
        summary: str = "",
        preview_path: str | None = None,
        command: str | None = None,
        text: str | None = None,
        keys: list[str] | None = None,
        element_name: str | None = None,
    ) -> PolicyDecision:
        self.refresh()

        if hard_reason := self.check_hard_blocks(
            tool=tool, win=win, command=command, text=text, keys=keys, element_name=element_name
        ):
            return PolicyDecision(allowed=False, reason=hard_reason, hard_blocked=True)

        if tool in READ_ONLY_TOOLS:
            return PolicyDecision(allowed=True, reason="read_only_allowed")

        if self.is_stopped():
            return PolicyDecision(allowed=False, reason="EMERGENCY_STOP_ACTIVE")

        level = self.state.freedom_level
        if level == 0:
            return PolicyDecision(allowed=False, reason="BLOCKED_BY_LEVEL_0_OBSERVE")

        if level == 1:
            if approval_id and approval_id in self.state.approved_ids:
                self.state.approved_ids.remove(approval_id)
                self._save_state(self.state)
                return PolicyDecision(allowed=True, reason="approved_by_user", approval_id=approval_id)

            new_id = str(uuid.uuid4())[:8]
            self.state.pending_approval = PendingApproval(
                approval_id=new_id,
                action=tool,
                window_id=win.stable_id if win else "",
                window_class=win.window_class if win else "",
                summary=summary or f"{tool} on {win.window_class if win else 'desktop'}",
                preview_path=preview_path,
                created_at=datetime.now(timezone.utc).isoformat(),
            )
            self._save_state(self.state)
            return PolicyDecision(
                allowed=False,
                reason="NEEDS_APPROVAL",
                needs_approval=True,
                approval_id=new_id,
            )

        if level == 2:
            if self.state.mode == "background":
                return PolicyDecision(allowed=True, reason="scoped_background_allowed")
            if win and (
                win.stable_id in self.state.scoped_windows
                or win.window_class in self.state.scoped_windows
                or win.address in self.state.scoped_windows
            ):
                return PolicyDecision(allowed=True, reason="scoped_window_allowed")
            return PolicyDecision(
                allowed=False,
                reason=f"OUT_OF_SCOPE: window '{win.window_class if win else 'unknown'}' not in scoped_windows",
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
