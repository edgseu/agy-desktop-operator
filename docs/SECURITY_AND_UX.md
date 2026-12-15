# Security Model, Policy Gate & HUD UX — `agy-desktop-operator` (v0.4)

---

## 1. Human-Only Control Plane (IDE + CLI + Omarchy HUD)

Policy state, emergency stop, and approvals live in one canonical desktop-global control plane (with automatic one-time migration from legacy `~/.local/share/agy-desktop-use/state.json` if present):
- **Persistent state:** `~/.local/share/agy-desktop-operator/` (`state.json`, `state.lock`, `STOP`, `audit.jsonl`, `captures/`, `hud/status.json`)
- **Live runtime & IPC:** `$XDG_RUNTIME_DIR/agy-desktop-operator/` (`status.json`, `ctrl-<pid>.sock`, `task_lock_*.json`, `preview.jpg`)
- **HUD sync:** Dedicated `hud/status.json` directory watch (immune to atomic rename inode swaps and `audit.jsonl` write storms) + Omarchy `ShellIpc` (`agyDesktop.sync()`)

### Three Synchronized Human Control Surfaces
1. **Omarchy Quickshell Top-Bar HUD (Primary — works while Antigravity is minimized):**
   - Hidden (`0 px`, zero timers/processes) when idle.
   - Pops up automatically when tools run; pulses `APPROVE` alongside a non-intrusive desktop notification when Level 1 intervention is needed.
   - PopupCard includes: Running Plan Progress + **Cancel Plan**, Pending Approval card (summary, step batch list, cropped target crosshair, **Approve** / **Trust `<app>` (L2)** / **Deny**), Freedom Level `0–3` (auto-refreshing live windows on `L2`), Watch/Background mode toggle, Level 2 per-app allowlist toggles, live Background Sway preview + **Take Over / Release** + **Stop Sway**, and **EMERGENCY STOP / Resume**.
   - Hardened QML: `Text.PlainText` on all text sinks, strict string & image-path sanitization, argv-only FIFO-queued `Process` invocations (rapid clicks never cancel in-flight commands), and liveness cleanup including crashed plan jobs.
2. **Antigravity MCP App ("Desktop Control" panel):**
   - Single-file HTML bundle (`ui://desktop-use/control.html`, `< 1 MiB`) via `@modelcontextprotocol/ext-apps` with full `v0.4` parity: Running Plan progress + Cancel Plan, Active Task Locks, Background Take Over / Release, non-destructive Level 2 scope toggling, validated `data:image/` previews, inline error banners, and zero idle `hyprctl` polling.
3. **Global Hotkey & CLI:**
   - `Super + Shift + Escape` (`agy-desktop-stop`, latching `STOP` in `<1 ms` before Python startup) and `agy-desktop` CLI (`status`, `level`, `mode`, `model`, `clipboard-level`, `scope-toggle`, `scope-set`, `refresh-windows`, `approve`, `trust-app`, `deny`, `stop`, `resume`, `preview`, `takeover`, `takeover-stop`, `cancel-plan`, `stop-bg`).

---

## 2. Tamper-Proof Enforcement Across Both Desktop & CLI

- **Antigravity Desktop (IDE):** Human-only tools (`app_get_state`, `app_set_policy`, `app_toggle_scope`, `app_resolve_approval`, `app_emergency_stop`, `app_resume`, `app_stop_background`, `app_get_preview`, `app_cancel_plan`, `app_takeover_start`, `app_takeover_stop`) carry `_meta: {"ui": {"visibility": ["app"]}}`, hiding them from Gemini while allowing the human-operated MCP App iframe to call them.
- **Antigravity CLI:** Because CLI hosts do not render MCP Apps and do not filter `_meta.ui.visibility`, `server.py` detects `antigravity-cli` (or `--host cli` / `--no-app-tools`) and **does not register any `app_*` tools at all**. Policy mutations in CLI are strictly OS-owned via the Omarchy HUD and `agy-desktop` CLI.
- **Action-Bound Approvals:** Every Level 1 approval stores `action_hash = sha256(tool, window_id, canonical_params)` (including canonical `plan_sha256` of `steps` for `execute_plan`) with a 180s TTL. An approved token cannot be replayed on a different tool, window, parameter set, or edited plan file.

---

## 3. In-Tool Blocking Level 1 Approval Flow

In Level 1 (`Approve Steps`, default):
1. Agent calls a mutating tool (or `execute_steps` / `execute_plan`).
2. The server generates a target crosshair crop (for clicks, deleting temporary raw PNGs immediately), sends a replaceable desktop notification, updates `status.json` + nudges `agyDesktop.sync()`, and **pauses inside the tool call** (default 60s timeout) while emitting MCP progress heartbeats every 4s.
3. Human clicks **Approve**, **Trust `<app>` (L2)**, **Deny**, or raises Freedom Level to **L3** (or scopes the app in **L2**) in the Omarchy HUD / MCP App / CLI.
4. `ctrl-<pid>.sock` wakes the paused tool in <5 ms:
   - **Approve:** executes immediately in the same tool call (0 extra LLM turns).
   - **Trust `<app>`:** approves, scopes the target `window_class`, promotes Level 1 → Level 2, and executes immediately.
   - **Escalate to L3 / Scope in L2:** clears the pending prompt and unblocks immediately (`escalated_by_user`).
   - **Deny / Timeout:** cleanly aborts (`DENIED_BY_USER` / `APPROVAL_TIMED_OUT`) with a deterministic `recovery` payload.

---

## 4. 4-Tier Freedom Policy Matrix

| Tool / Action Category | L0: Observe | L1: Approve Steps *(default)* | L2: Scoped Auto | L3: Full Auto |
| :--- | :---: | :---: | :---: | :---: |
| `list_windows`, `inspect_ui`, `capture_window`, `capture_screen`, `wait_for_*`, `notify_user`, `begin_task`, `end_task`, `get_plan_status` | ✅ Allowed | ✅ Allowed | ✅ Allowed | ✅ Allowed |
| `read_clipboard` *(configurable to L0)* | ❌ Blocked | ✅ Blocking Prompt | ✅ Allowed | ✅ Allowed |
| `start_background_session` / `stop_background_session` | ❌ Blocked | ✅ Blocking Prompt | ✅ Allowed | ✅ Allowed |
| `launch_app` (non-blocked) | ❌ Blocked | ✅ Blocking Prompt | ✅ Auto if Background Mode or app ∈ `scoped_windows`; else Blocking Prompt | ✅ Allowed |
| `execute_steps`, `execute_plan`, `hold_keys`, `hold_mouse`, `click`, `drag`, `scroll`, `type_text`, `press_keys`, `ui_do_action`, `focus_window` | ❌ Blocked | ✅ Blocking Prompt | ✅ Auto if window ∈ `scoped_windows` or Background Mode | ✅ Auto across desktop |
| **Hard-Blocked Safety Rails** | ❌ **HARD BLOCKED** | ❌ **HARD BLOCKED** | ❌ **HARD BLOCKED** | ❌ **HARD BLOCKED** |

---

## 5. Non-Overridable Hard Safety Rails (All Levels `0–3`)

1. **Privilege Escalation & Sensitive Windows:**
   - Permanently off-limits from capture, inspection, visual-change waiting, listing, and input: `polkit`, `omarchy.polkit`, `hyprpolkitagent`, `lxqt-policykit`, `gksudo`, `kdesudo`, `1password`, `bitwarden`, `keepassxc`, `kwallet`, and `hyprlock`.
   - `capture_screen` refuses to capture Watch Mode if **any** hard-blocked window is focused OR visible on the target monitor/workspace (protecting tiled password managers on Hyprland).
   - `launch_app`, terminal `type_text`, `press_keys`, `hold_keys`, and `execute_plan` preflight reject `sudo`, `pkexec`, `doas`, `su`, `visudo`, `passwd`, and `chmod`/`chown` on system directories (`/etc`, `/usr`, `/bin`, `/sbin`, `/boot`, `/var`, `/lib`) — matching both bare names and reverse-DNS Wayland `app_id`s (`com.mitchellh.ghostty`, `org.wezfurlong.wezterm`, `org.kde.konsole`, `org.gnome.Terminal`, etc.) with a 128-char rolling per-window keystroke buffer so split commands cannot evade scanning.
2. **File Deletion Prevention:**
   - Zero file-deletion tools exposed.
   - Terminal/launcher filter blocks `rm`, `rmdir`, `unlink`, `shred`, `srm`, `trash-put`, `gio trash`, `dd ... of=/dev/`, `mkfs`, `wipefs`, `pacman -R`, `omarchy remove`, `git clean -f`, and `find ... -delete`.
   - File manager guard (`folio`, `org.omarchy.folio`, `nautilus`, `org.gnome.Nautilus`, `dolphin`, `org.kde.dolphin`, `thunar`, `pcmanfm`, `pcmanfm-qt`, `nemo`, `caja`) blocks `Delete` keys, `ui_do_action`, and `click(element_id=...)` (both preflight and runtime) on elements matching `delete|trash|remove|erase`.
3. **Focus-Lock, Human Take Over & Dual Kill Switch:**
   - Every Watch Mode pointer/keyboard action asserts `activewindow.stableId == target_window_id` immediately before firing.
   - `human_takeover=true` pauses Background Mode agent input while you interact inside a Take Over window.
   - Emergency STOP drops Freedom Level to `0` and aborts all active plans/inputs across all running MCP servers; clicking **Resume** restores safe `L1` (`Approve Steps`) with a 12s HUD visibility window so you are never stranded at `L0`.
   - Every call is logged to `~/.local/share/agy-desktop-operator/audit.jsonl`.
