# Implementation Plan — `agy-desktop-use`

---

## 1. Complete MCP Tool & Resource Catalog

### 1.1 Model-Visible Tools
| Tool Name | Key Parameters | Return Payload | Min Level |
| :--- | :--- | :--- | :---: |
| `desktop_control_panel` | *(all optional)* | Opens/updates the MCP App UI (`aux_pane` / inline) | `0` |
| `get_policy_summary` | *(none)* | Read-only `{freedom_level, mode, subagent_model, scoped_windows, stopped}` | `0` |
| `list_windows` | `mode?: "watch" \| "background"` | Windows (`stableId`, `class`, `title`, `workspace`, `norm_bounds`, `focused`) | `0` |
| `capture_window` | `window_id`, `som?: bool`, `ocr?: bool` | Saved PNG path(s) + SoM element index table | `0` |
| `inspect_ui` | `window_id`, `max_depth?: int` | Pruned AT-SPI2 semantic tree (`id`, `role`, `name`, `actions`, `norm_bbox`) | `0` |
| `wait_for_event` | `event_types`, `timeout_ms` | Matched Hyprland/Sway IPC event or timeout | `0` |
| `read_clipboard` | `mode?: "watch" \| "background"` | Current clipboard text (`wl-paste`) | `0` |
| `start_background_session` | `resolution?: "1440x900"` | `{session_id, wayland_display, pid}` | `1` |
| `stop_background_session` | *(none)* | `{stopped: true}` | `1` |
| `launch_app` | `command`, `args?`, `mode?` | `{pid, window_id?}` (subject to hard denylist) | `1` |
| `focus_window` | `window_id` | `{focused: true}` | `1` |
| `ui_do_action` | `window_id`, `element_id`, `action` | `{ok: true}` via AT-SPI2 | `1` |
| `click` | `window_id`, `x`, `y` (or `element_id`), `button?`, `double?` | `{ok: true}` via `wl-vptr` | `1` |
| `drag` | `window_id`, `x1`, `y1`, `x2`, `y2` | `{ok: true}` via `wl-vptr` | `1` |
| `scroll` | `window_id`, `x`, `y`, `dx`, `dy` | `{ok: true}` via `wl-vptr` | `1` |
| `type_text` | `window_id`, `text`, `use_clipboard?` | `{ok: true}` via `wtype` / `wl-copy` | `1` |
| `press_keys` | `window_id`, `keys` (e.g. `["Ctrl", "l"]`) | `{ok: true}` via `wtype` / `sendshortcut` | `1` |

### 1.2 App-Only Tools (`visibility: ["app"]`) & Resources
* **Resource:** `ui://desktop-use/control.html` (`text/html;profile=mcp-app`)
* **App-Only Tools:** `app_get_state`, `app_set_policy`, `app_resolve_approval`, `app_emergency_stop`, `app_resume`, `app_get_preview`.

---

## 2. Phased Milestones

### Prerequisites / System Preparation (Before Stage 0)
* Create `~/.config/uwsm/env.d/70-accessibility` containing `export ACCESSIBILITY_ENABLED=1` so Electron/Chromium apps (Brave, VSCodium, Antigravity, Discord, etc.) expose their full AT-SPI2 button/input trees instead of just a blank top-level frame.
* Re-login (or restart UWSM session / Electron apps) and verify with `gi.Atspi` that Electron/Chromium windows report child widget nodes.

### Stage 0 — Scaffold & `wl-vptr` C99 Helper
* Create directory structure under `~/Projects/agy-desktop-use/`.
* Vendor `protocols/wlr-virtual-pointer-unstable-v1.xml`.
* Implement `src/wl_vptr/main.c` + `Makefile` using `wayland-scanner` and `wayland-client`.
* Initialize `src/mcp_server/pyproject.toml` with `uv` (`fastmcp`, `pillow`).
* **Exit Criteria:** `wl-vptr` compiles cleanly with `gcc` and moves/clicks/scrolls accurately on `eDP-1` (`1.6×` scale).

### Stage 1 — Core Watch-Mode MCP Server & Policy Gate
* Implement `backends/hyprland.py` (`hyprctl` JSON, `grim -T`, `.socket2.sock` on-demand waiter).
* Implement `perception.py` (AT-SPI2 `gi.Atspi 2.0` walker, Set-of-Mark `Pillow` renderer, `tesseract` OCR fallback, capture ring buffer).
* Implement `input/pointer.py` (`wl-vptr` + `0..1000` HiDPI coordinate normalizer) and `input/keyboard.py` (`wtype` + `wl-copy` + `sendshortcut`).
* Implement `policy.py` (Levels `0–3`, hard `sudo`/root & file-deletion filters, focus-lock assertion, `STOP` file check, `audit.jsonl` logger).
* **Exit Criteria:** Unit tests pass for all policy/denylist/coordinate rules; read-only perception works on live Hyprland windows.

### Stage 2 — Antigravity MCP App UI & Plugin Bundle
* Build `src/ui/` using `@modelcontextprotocol/ext-apps` + `vite-plugin-singlefile` → single HTML bundle (including Freedom Level `0–3`, Watch/Background switcher, `Subagent Model` selector [`inherit` | `flash` | `pro`], scoped window picker, approval card, live preview, and STOP button).
* Author `plugin/plugin.json` and `plugin/mcp_config.json` (using `${PLUGIN_ROOT}` and `${PLUGIN_DATA}`).
* Author `plugin/skills/desktop-use/SKILL.md`: escalation ladder, built-in vs. system browser routing, 1–2 step direct vs. 3+ step `desktop-operator` delegation rule, and reading `subagent_model` from `get_policy_summary()` before calling `invoke_subagent`.
* Author `plugin/agents/desktop-operator.md`: isolated multimodal GUI loop (`capture → inspect → act → verify`), zero-token `wait_for_event`/pixel-diff usage, explicit hand-back/pause triggers (Level 1 approval, `BLOCKED`/`STOP`, 2 failed retries, unexpected dialogs/CAPTCHAs), `send_message` resume handling, and concise completion return contract.
* Symlink/install into `~/.gemini/config/plugins/desktop-use/` and verify live discovery in Antigravity.
* **Exit Criteria:** "Desktop Control" panel renders in Antigravity chat & side pane, switches Freedom Levels and `Subagent Model`, gates Level 1 actions, and delegates multi-step flows cleanly to `desktop-operator`.

### Stage 3 — Background Mode (On-Demand Headless Sway)
* Implement `backends/sway_headless.py` (`SwaySessionManager`: spawn `WLR_BACKENDS=headless sway`, `WAYLAND_DISPLAY` isolation, `atexit`/idle-timeout cleanup).
* Route `grim`, `wl-vptr`, `wtype`, and `wl-copy` to the isolated `WAYLAND_DISPLAY` when `mode == "background"`.
* Wire live preview thumbnails into the MCP App side pane.
* **Exit Criteria:** Agent launches a GUI app in headless Sway, operates it end-to-end, and tears down Sway with **zero** cursor/focus movement on Hyprland.

### Stage 4 — Optional Omarchy Desktop Polish
* Add Hyprland emergency-stop keybind (`Super+Escape` → touch `${PLUGIN_DATA}/STOP`) in `~/.config/hypr/bindings.lua`.
* Optional Quickshell Omarchy bar status pill (`~/.config/omarchy/plugins/edgseu.agy-desktop-status/`) shown only while a task is active.

---

## 3. Verification & Testing Matrix

| Stage | Test Case | Expected Result |
| :---: | :--- | :--- |
| **0** | `wl-vptr click left 900 562 1800 1125` | Clicks exact center of `eDP-1` despite `1.6×` HiDPI scaling. |
| **1** | Policy unit tests (`sudo rm -rf`, `pkexec`, `Delete` in `folio`, `1password` window) | 100% hard-blocked even when Freedom Level = `3`. |
| **1** | `capture_window` + `inspect_ui` on `easyeffects` | Returns pruned AT-SPI2 tree + SoM PNG under 1 MiB trajectory limit. |
| **2** | Level `1` approval flow in Antigravity side pane | Action pauses until human clicks **Approve**; **Deny** aborts cleanly. |
| **2** | Model attempts to call `app_set_policy` | Rejected/invisible (`visibility: ["app"]`). |
| **2** | Multi-step task delegated to `desktop-operator` with Level `1` pause & resume | Intermediate screenshots stay inside subagent context; pauses on approval/blocker and resumes same `conversationId` via `send_message`. |
| **2** | `Subagent Model` toggled (`inherit` vs. `flash`) in Desktop Control panel | `get_policy_summary()` reflects setting and Orchestrator passes matching `Model` tier to `invoke_subagent`. |
| **3** | Launch app in Background Sway & click/type | User's Hyprland cursor never moves; Sway exits cleanly on stop. |
| **4** | Trigger `Super+Escape` mid-action | Next input step aborts within <50 ms; `STOP` state reflected in UI. |

---

## 4. Risks, Edge Cases & Mitigations

| Risk / Edge Case | Mitigation |
| :--- | :--- |
| **Custom-drawn canvases / apps ignoring `ACCESSIBILITY_ENABLED=1`** | Automatic `tesseract` OCR + Set-of-Mark fallback when AT-SPI2 yields sparse nodes. |
| **XWayland apps** | `grim -T` captures XWayland windows; `wl-vptr` & `wtype` work via Hyprland's XWayland bridge. |
| **Wayland clipboard lost on process exit** | `wl-copy` forks a background holder by default; restore previous clipboard after paste. |
| **Orphaned Headless Sway on crash** | Register `atexit` + `SIGTERM`/`SIGINT` handlers + PID file cleanup on next server start. |
| **Antigravity 1 MiB trajectory cap** | Save full PNGs to `${PLUGIN_DATA}/captures/` (ring buffer); return paths + compact JSON. |
| **Visual prompt injection on screen** | `visibility: ["app"]` prevents model self-escalation; hard blocks cannot be overridden. |
