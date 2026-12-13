---
name: desktop-use
description: >
  Operate desktop GUI applications on Omarchy/Hyprland (Watch Mode) or an isolated
  Headless Sway session (Background Mode) via the agy-desktop-use MCP server.
  Use when the user asks to inspect, click, type into, or automate desktop GUI apps,
  or use their real system browser (Brave/Chrome).
---

# Desktop Use Skill (v0.2)

## 1. Always Check Policy Once at Start
1. Call `get_policy_summary()` once at the start of a desktop task to read `freedom_level`, `mode`, `subagent_model`, `scoped_windows`, `stopped`, and `human_takeover`.
2. If the user wants to configure permissions inside Antigravity Desktop, call `desktop_control_panel()`. Note that the **Omarchy Bar HUD** and `agy-desktop` CLI are the primary human control surfaces (especially when Antigravity is minimized or running in CLI).
3. **Level 1 approvals block automatically in-tool (up to 60s)** while notifying the user in the Omarchy HUD — do NOT pre-ask in chat before calling a tool. Only pause and message the user if a tool returns `APPROVAL_TIMED_OUT`, `DENIED_BY_USER`, `EMERGENCY_STOP_ACTIVE`, `HUMAN_TAKEOVER_ACTIVE`, or `HARD_BLOCK`.

## 2. Browser Routing Policy
* **General web tasks** (no personal session/profile needed): Use Antigravity's built-in `browser` subagent.
* **User's real browser** (*"in my Brave"*, *"check my open tab"*, *"use my logged-in profile"*): Use `desktop-use` on the system browser.

## 3. Token-Lean Action Escalation Ladder
Minimize LLM turns and vision tokens — always prefer the lowest-cost rung:
1. **CLI / IPC / D-Bus:** `omarchy` CLI, `hyprctl`, `read_clipboard` (Level 1 by default).
2. **Semantic UI (Zero Images):** `inspect_ui(window_id, query=..., compact=True)` → `ui_do_action(..., verify="semantic")`. Use `diff_only=True` to verify state changes in ~30 tokens instead of re-reading full trees or screenshots.
3. **Batched Deterministic Steps:** Prefer `execute_steps(window_id, steps=[...], verify="semantic")` to combine 2–8 predictable actions (e.g., click input → type → Return → wait) into **1 LLM turn & 1 Level 1 approval**.
4. **Visual + Virtual Input (Only when AT-SPI2 is sparse or visual proof is needed):** `capture_window(som=True, compact=True, skip_if_unchanged=True)` (or `region=[x1,y1,x2,y2]` for zoomed crops, or `capture_screen()` for dropdowns/context menus/popups) → `click` / `drag` / `scroll` / `type_text` / `press_keys`.
5. **Zero-Token Waiting:** Use `wait_for_ui()`, `wait_for_event()`, or `wait_for_visual_change()` instead of polling in LLM turns.

## 4. User Notifications & Minimized Workflow
* Call `notify_user(title, message, kind="needs_input"|"blocked"|"completed")` whenever human action is needed (CAPTCHA, login/2FA, ambiguity, approval timeout) or when a Background Mode task finishes, since the user may have minimized Antigravity.

## 5. Delegation Rule (Orchestrator ↔ `desktop-operator`)
* **1–2 step inspections or atomic actions:** Call `desktop-use` MCP tools directly from this chat.
* **Multi-step interactive GUI workflows (3+ observe→act→verify cycles):** Delegate to `desktop-operator` via `invoke_subagent(TypeName="desktop-operator", Model=<subagent_model>, ...)` using the exact `subagent_model` from `get_policy_summary()` (`"inherit"`, `"flash"`, or `"pro"`).
* When `desktop-operator` pauses on a timeout/blocker, coordinate with the user and resume the **same** subagent via `send_message(conversationId, ...)`.
