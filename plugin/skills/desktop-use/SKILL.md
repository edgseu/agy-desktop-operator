---
name: desktop-use
description: >
  Operate desktop GUI applications on Omarchy/Hyprland (Watch Mode) or an isolated
  Headless Sway session (Background Mode) via the agy-desktop-operator MCP server.
  Use when the user asks to inspect, click, type into, or automate desktop GUI apps,
  or use their real system browser (Brave/Chrome).
---

# Desktop Operator Skill (v0.4)

## 1. Policy, Locks & Recovery Rules
1. Call `get_policy_summary()` once at the start of a desktop task to read `freedom_level`, `mode`, `subagent_model`, `scoped_windows`, `stopped`, `human_takeover`, and `task_locks`.
2. **Independent Mode Locks:** `watch` (Hyprland) and `background` (Headless Sway) hold independent task locks (auto-acquired on mutating calls; use `begin_task(label, mode)` / `end_task(mode)` for long tasks).
3. **Follow `recovery` payloads:** Every blocked or failed tool reply includes a structured `recovery: {actor, next_action, safe_when, do_not_retry_blindly, hint}`. Follow it exactly — never guess or replay a failed input blindly.
4. **In-tool blocking approvals:** Level 1 tools block automatically (up to 60s) while notifying the user in the Omarchy HUD — call tools normally without pre-asking in chat. Only pause if a reply returns `APPROVAL_TIMED_OUT`, `DENIED_BY_USER`, `EMERGENCY_STOP_ACTIVE`, `HUMAN_TAKEOVER_ACTIVE`, `TASK_OWNED`, or `HARD_BLOCK`.

## 2. Browser Routing Policy
* **General web tasks** (no personal session/profile needed): Use Antigravity's built-in `browser` subagent.
* **User's real browser** (*"in my Brave"*, *"in my Zen"*, *"check my open tab"*): Use `desktop-use` on the system browser.

## 3. Token-Lean Action Escalation Ladder
Always prefer the lowest-cost, most deterministic rung:
1. **CLI / IPC / D-Bus:** `omarchy` CLI, `hyprctl`, `read_clipboard` (Level 1 by default).
2. **Semantic UI (Zero Images):** `inspect_ui(window_id, query=..., compact=True)` → pass its returned **`observation_id`** to `ui_do_action(..., observation_id=..., verify="semantic")` or `click(element_id=..., observation_id=...)`. (`observation_id` is **required** whenever targeting `element_id` and validated against staleness/window moves whenever passed.)
3. **Short Batches (2–8 steps):** `execute_steps(window_id, steps=[...], observation_id=..., verify="semantic")` — 1 LLM turn, 1 Level 1 approval.
4. **Long Unattended Jobs (10–5,000 steps):** Write a JSON plan file (`{name, defaults, steps}`) and call `execute_plan(window_id, plan_path)` — pre-flight scans all steps up front, runs inline if `<= 50` steps (and `<= 20s`), and auto-switches to a background job (`job_id` + live `%` in Omarchy HUD + completion notification) for longer plans. Track with `get_plan_status(job_id)` or cancel with `cancel_plan(job_id)`.
5. **Timed Holds & Motion:** Use `hold_keys(window_id, keys, duration_ms, burst_frames=0..6)` or `hold_mouse(...)` for timed holds; `burst_frames > 0` stitches frames into **one** contact-sheet PNG (1 vision call).
6. **Visual Fallback (Only when AT-SPI2 is sparse or visual proof is needed):** `capture_window(som=True, compact=True, skip_if_unchanged=True)` (or `region=[x1,y1,x2,y2]`, or `capture_screen()` for dropdowns/menus).
7. **Zero-Token Waiting:** Use `wait_for_ui()`, `wait_for_event()`, or `wait_for_visual_change()` instead of polling in LLM turns.

## 4. User Notifications & Delegation (`desktop-operator`)
* Call `notify_user(title, message, kind="needs_input"|"blocked"|"completed")` whenever human action is needed (CAPTCHA, login/2FA, ambiguity) or when a long/Background task finishes.
* **1–2 atomic steps:** Call MCP tools directly from this chat.
* **3+ observe→act→verify cycles:** Delegate to `desktop-operator` via `invoke_subagent(TypeName="desktop-operator", Model=<subagent_model>, ...)` and resume the same `conversationId` via `send_message` if paused.
