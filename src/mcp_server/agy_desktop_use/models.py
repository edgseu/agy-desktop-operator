"""Data models for agy-desktop-use."""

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


class UIElement(BaseModel):
    element_id: int
    role: str
    name: str
    states: list[str] = Field(default_factory=list)
    actions: list[str] = Field(default_factory=list)
    norm_bbox: tuple[int, int, int, int]  # (x1, y1, x2, y2) in 0..1000 relative to window
    value: str = ""


class PendingApproval(BaseModel):
    approval_id: str
    action: str
    window_id: str
    window_class: str
    summary: str
    preview_path: str | None = None
    created_at: str


class PolicyState(BaseModel):
    freedom_level: int = Field(default=1, ge=0, le=3)
    mode: Literal["watch", "background"] = "watch"
    subagent_model: Literal["inherit", "flash", "pro"] = "inherit"
    scoped_windows: list[str] = Field(default_factory=list)
    stopped: bool = False
    pending_approval: PendingApproval | None = None
    approved_ids: list[str] = Field(default_factory=list)


class PolicyDecision(BaseModel):
    allowed: bool
    reason: str
    needs_approval: bool = False
    approval_id: str | None = None
    hard_blocked: bool = False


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
