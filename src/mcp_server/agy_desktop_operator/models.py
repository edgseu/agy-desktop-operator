"""Data models for agy-desktop-operator."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


class MonitorInfo(BaseModel):
    name: str
    width: int  # physical pixels
    height: int  # physical pixels
    scale: float
    x: int = 0  # logical layout x
    y: int = 0  # logical layout y
    focused: bool = False

    @property
    def logical_width(self) -> int:
        return max(1, round(self.width / self.scale))

    @property
    def logical_height(self) -> int:
        return max(1, round(self.height / self.scale))


class WindowInfo(BaseModel):
    stable_id: str
    address: str
    window_class: str
    initial_class: str = ""
    title: str
    pid: int
    workspace_id: int
    x: int  # logical layout x
    y: int  # logical layout y
    width: int  # logical layout width
    height: int  # logical layout height
    focused: bool = False


_ROLE_SHORT = {
    "push button": "btn",
    "button": "btn",
    "toggle button": "toggle",
    "check box": "chk",
    "radio button": "radio",
    "combo box": "combo",
    "menu item": "menu",
    "check menu item": "menu",
    "radio menu item": "menu",
    "spin button": "spin",
    "page tab": "tab",
    "list item": "item",
    "tree item": "tree",
    "password text": "pwd",
}


class UIElement(BaseModel):
    element_id: int
    role: str
    name: str
    states: list[str] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list)
    norm_bbox: tuple[int, int, int, int]  # (x1, y1, x2, y2) in 0..1000 relative to window
    value: str = ""
    source: Literal["atspi", "ocr"] = "atspi"

    def to_compact_line(self) -> str:
        """Compact single-line representation (~70% fewer tokens than full JSON)."""
        x1, y1, x2, y2 = self.norm_bbox
        rshort = _ROLE_SHORT.get(self.role, self.role)
        parts = [f"#{self.element_id}", rshort]
        if self.name:
            clean = self.name.replace("\n", " ").replace('"', "'")[:80]
            parts.append(f'"{clean}"')
        if self.value:
            vclean = self.value.replace("\n", " ").replace('"', "'")[:60]
            parts.append(f'v="{vclean}"')
        parts.append(f"{x1},{y1},{x2},{y2}")
        non_default_acts = [a for a in self.actions[:3] if a.lower() != "click"]
        if non_default_acts:
            parts.append(f"act={','.join(non_default_acts)}")
        if self.states:
            parts.append(f"st={','.join(self.states[:4])}")
        if self.source == "ocr":
            parts.append("ocr")
        return " ".join(parts)


class PendingApproval(BaseModel):
    approval_id: str
    action: str
    window_id: str
    window_class: str
    window_title: str = ""
    summary: str
    action_hash: str = ""
    preview_path: str | None = None
    steps: list[str] = Field(default_factory=list)
    created_at: str
    expires_at: float = 0.0


class ApprovedToken(BaseModel):
    approval_id: str
    action_hash: str
    expires_at: float


class ApprovalResolution(BaseModel):
    approval_id: str
    decision: Literal["approved", "trusted_app", "denied"]
    resolved_at: float


class PolicyState(BaseModel):
    freedom_level: int = Field(default=1, ge=0, le=3)
    mode: Literal["watch", "background"] = "watch"
    subagent_model: Literal["inherit", "flash", "pro"] = "inherit"
    scoped_windows: list[str] = Field(default_factory=list)
    read_clipboard_level: int = Field(default=1, ge=0, le=1)
    stopped: bool = False
    human_takeover: bool = False
    pending_approval: PendingApproval | None = None
    approved_tokens: list[ApprovedToken] = Field(default_factory=list)
    # Backward-compatible field retained only for migration of old state.json files.
    approved_ids: list[str] = Field(default_factory=list)
    last_resolution: ApprovalResolution | None = None


class PolicyDecision(BaseModel):
    allowed: bool
    reason: str
    needs_approval: bool = False
    approval_id: str | None = None
    hard_blocked: bool = False
    recovery: dict[str, Any] | None = None


class AuditEntry(BaseModel):
    timestamp: str
    tool: str
    freedom_level: int
    mode: str
    window_id: str | None = None
    window_class: str | None = None
    allowed: bool
    reason: str
    details: dict[str, Any] = Field(default_factory=dict)
