"""Native desktop notifications via notify-send (non-intrusive, replaceable IDs)."""

from __future__ import annotations

import os
import shutil
import subprocess

# Fixed replaceable notification IDs so repeated events update cleanly instead of spamming.
REPLACE_ID_APPROVAL = 948101
REPLACE_ID_STATUS = 948102
REPLACE_ID_STOP = 948103


def send_notification(
    title: str,
    body: str,
    *,
    urgency: str = "normal",
    replace_id: int | None = REPLACE_ID_STATUS,
    timeout_ms: int | None = None,
    icon: str | None = None,
) -> bool:
    """Send a desktop notification if notify-send is available and notifications aren't disabled."""
    if os.environ.get("AGY_DESKTOP_NO_NOTIFY") == "1":
        return False
    if not shutil.which("notify-send"):
        return False

    cmd = ["notify-send", "-a", "Desktop Use", "-u", urgency]
    if replace_id is not None:
        cmd.extend(["-r", str(replace_id)])
    if timeout_ms is not None:
        cmd.extend(["-t", str(timeout_ms)])
    if icon:
        cmd.extend(["-i", icon])
    cmd.extend([title, body])

    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


def notify_approval_needed(summary: str, window_class: str = "", steps_count: int = 0) -> bool:
    header = "Desktop Use — Approval Needed"
    if steps_count > 1:
        body = f"{steps_count} steps in {window_class or 'desktop'}: {summary}\nOpen the Omarchy bar pill to Approve, Trust App, or Deny."
    else:
        body = f"{summary}\nOpen the Omarchy bar pill to Approve, Trust App, or Deny."
    return send_notification(
        header,
        body,
        urgency="normal",
        replace_id=REPLACE_ID_APPROVAL,
        timeout_ms=15000,
    )


def notify_emergency_stop() -> bool:
    return send_notification(
        "Desktop Use — EMERGENCY STOP",
        "Agent desktop input is immediately blocked. Use Omarchy bar pill or `agy-desktop resume` to clear.",
        urgency="critical",
        replace_id=REPLACE_ID_STOP,
        timeout_ms=8000,
    )


def notify_user_event(kind: str, title: str, message: str) -> bool:
    urgency = "critical" if kind in ("blocked", "error") else "normal"
    return send_notification(
        f"Desktop Use — {title}",
        message,
        urgency=urgency,
        replace_id=REPLACE_ID_STATUS,
        timeout_ms=12000,
    )
