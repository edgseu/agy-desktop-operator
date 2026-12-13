---
name: desktop-use
description: >
  Operate desktop GUI applications on Omarchy/Hyprland (Watch Mode) or an isolated
  Headless Sway session (Background Mode) via the agy-desktop-use MCP server.
  Use when the user asks to inspect, click, type into, or automate desktop GUI apps,
  or use their real system browser (Brave/Chrome).
---

# Desktop Use Skill

## 1. Always Check Policy First
1. Call `get_policy_summary()` at the start of any desktop task to read `freedom_level`, `mode`, `subagent_model`, `scoped_windows`, and `stopped`.
2. If the user wants to adjust permissions, mode, or approve actions, call `desktop_control_panel()` to open/refresh the **Desktop Control** UI.
3. Never attempt to bypass `NEEDS_APPROVAL` or `EMERGENCY_STOP_ACTIVE`—ask the user to act in the **Desktop Control** panel.

## 2. Browser Routing Policy
* **General web tasks** (no personal session/profile needed): Use Antigravity's built-in `browser` subagent.
* **User's real browser** (*"in my Brave"*, *"check my open tab"*, *"use my logged-in profile"*): Use `desktop-use` on the system browser.

## 3. Action Escalation Ladder
Always prefer the lowest-friction, most deterministic rung:
1. **CLI / IPC / D-Bus:** `omarchy` CLI, `hyprctl`, `read_clipboard`.
2. **Semantic UI:** `inspect_ui()` + `ui_do_action()` (AT-SPI2 direct widget action, no cursor movement).
3. **Visual + Virtual Input:** `capture_window(som=True)` → `click` / `drag` / `scroll` / `type_text` / `press_keys` → re-capture to verify.

## 4. Delegation Rule (Orchestrator ↔ `desktop-operator`)
* **1–2 step inspections or atomic actions:** Call `desktop-use` MCP tools directly from this chat.
* **Multi-step interactive GUI workflows (3+ observe→act→verify cycles):** Delegate to `desktop-operator` via `invoke_subagent(TypeName="desktop-operator", Model=<subagent_model>, ...)` using the exact `subagent_model` from `get_policy_summary()` (`"inherit"`, `"flash"`, or `"pro"`).
* When `desktop-operator` pauses for Level 1 approval or a blocker, coordinate with the user and resume the **same** subagent via `send_message(conversationId, ...)`.
