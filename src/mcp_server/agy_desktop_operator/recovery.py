"""Structured machine-readable recovery payloads for all blocked, stale, and error states."""

from __future__ import annotations

from typing import Any


def make_recovery(
    reason: str,
    *,
    window_id: str | None = None,
    approval_id: str | None = None,
    owner: dict[str, Any] | None = None,
    hint: str | None = None,
) -> dict[str, Any]:
    """Build a deterministic recovery object so agents never retry blindly or guess."""
    r = (reason or "").strip()
    upper = r.upper()

    if upper.startswith("HARD_BLOCK"):
        return {
            "actor": "human",
            "next_action": "perform_manually",
            "safe_when": "never_automated",
            "do_not_retry_blindly": True,
            "hint": hint or "This action violates a non-overridable safety rail. Ask the user to perform it manually.",
        }

    if upper == "EMERGENCY_STOP_ACTIVE":
        return {
            "actor": "human",
            "next_action": "resume_in_hud_or_cli",
            "safe_when": "after_human_resume",
            "do_not_retry_blindly": True,
            "hint": hint or "Emergency stop is active. Wait for the human to resume via the Omarchy HUD or `agy-desktop resume`.",
        }

    if upper == "HUMAN_TAKEOVER_ACTIVE":
        return {
            "actor": "human",
            "next_action": "release_takeover",
            "safe_when": "after_viewer_closed",
            "do_not_retry_blindly": True,
            "hint": hint or "Human Take Over is active in Background Mode. Wait until the human closes the viewer or releases hold.",
        }

    if upper == "APPROVAL_TIMED_OUT":
        out: dict[str, Any] = {
            "actor": "human",
            "next_action": "approve_or_deny_in_hud",
            "safe_when": "after_human_decision",
            "do_not_retry_blindly": True,
            "hint": hint or "Level 1 approval timed out. Notify the user and wait for them to approve or deny in the Omarchy HUD.",
        }
        if approval_id:
            out["approval_id"] = approval_id
        return out

    if upper == "NEEDS_APPROVAL":
        out = {
            "actor": "human",
            "next_action": "approve_or_deny_in_hud",
            "safe_when": "after_human_decision",
            "do_not_retry_blindly": True,
            "hint": hint or "Action requires human approval in the Omarchy HUD or Desktop Control panel.",
        }
        if approval_id:
            out["approval_id"] = approval_id
        return out

    if upper == "DENIED_BY_USER":
        return {
            "actor": "agent",
            "next_action": "stop_and_ask_user",
            "safe_when": "after_user_instruction",
            "do_not_retry_blindly": True,
            "hint": hint or "The user explicitly denied this action. Do not retry it; ask how they want to proceed.",
        }

    if upper == "BLOCKED_BY_LEVEL_0_OBSERVE":
        return {
            "actor": "human",
            "next_action": "raise_freedom_level_in_hud",
            "safe_when": "after_freedom_level_raised",
            "do_not_retry_blindly": True,
            "hint": hint or "Freedom Level is 0 (Observe only). Ask the user to raise it to Level 1+ in the Omarchy HUD or Desktop Control panel.",
        }

    if upper.startswith("OUT_OF_SCOPE"):
        return {
            "actor": "human",
            "next_action": "scope_window_in_hud",
            "safe_when": "after_window_scoped",
            "do_not_retry_blindly": True,
            "hint": hint or "Target window is outside the Level 2 allowlist. Ask the user to add it in the Omarchy HUD or switch mode.",
        }

    if upper.startswith("APPROVAL_MISMATCH"):
        return {
            "actor": "agent",
            "next_action": "request_fresh_approval",
            "safe_when": "immediately",
            "do_not_retry_blindly": True,
            "hint": hint or "approval_id does not match this action or parameters. Re-invoke without a stale approval_id.",
        }

    if upper == "STALE_OBSERVATION":
        out = {
            "actor": "agent",
            "next_action": "reobserve",
            "tool": "inspect_ui",
            "safe_when": "immediately",
            "do_not_retry_blindly": True,
            "hint": hint or "Observation was already consumed, superseded, or the window moved/resized. Call inspect_ui or capture_window first.",
        }
        if window_id:
            out["window_id"] = window_id
        return out

    if upper == "MISSING_OBSERVATION_ID":
        out = {
            "actor": "agent",
            "next_action": "reobserve_and_pass_observation_id",
            "tool": "inspect_ui",
            "safe_when": "immediately",
            "do_not_retry_blindly": True,
            "hint": hint or "Actions targeting element_id require the observation_id returned by your latest inspect_ui or capture_window call.",
        }
        if window_id:
            out["window_id"] = window_id
        return out

    if upper == "FOCUS_LOCK_ABORT":
        out = {
            "actor": "agent",
            "next_action": "refocus_and_reobserve",
            "tool": "focus_window",
            "safe_when": "immediately",
            "do_not_retry_blindly": True,
            "hint": hint or "Active window changed before input was sent. Refocus the target window and re-observe before retrying.",
        }
        if window_id:
            out["window_id"] = window_id
        return out

    if upper == "TASK_OWNED":
        out = {
            "actor": "agent",
            "next_action": "wait_or_yield",
            "safe_when": "after_owner_releases",
            "do_not_retry_blindly": True,
            "hint": hint or "Another agent session currently owns this display mode. Wait for it to finish or switch to Background Mode.",
        }
        if owner:
            out["owner"] = owner
        return out

    return {
        "actor": "agent",
        "next_action": "inspect_and_report",
        "safe_when": "after_diagnosis",
        "do_not_retry_blindly": True,
        "hint": hint or f"Action did not complete ({r or 'unknown_reason'}). Inspect current state before retrying.",
    }
