# Security Model, Policy Gate & HUD UX — `agy-desktop-use` (v0.2)

---

## 1. Human-Only Control Plane (IDE + CLI + Omarchy HUD)

Policy state, emergency stop, and approvals live in one canonical desktop-global control plane:
- **Persistent state:** `~/.local/share/agy-desktop-use/` (`state.json`, `STOP`, `audit.jsonl`, `captures/`)
- **Live runtime & IPC:** `$XDG_RUNTIME_DIR/agy-desktop-use/` (`status.json`, `control.sock`, `preview.jpg`)
- **HUD mirror:** `~/.local/share/agy-desktop-use/status.json` + Omarchy `ShellIpc` (`agyDesktop.sync()`)

### Three Synchronized Human Control Surfaces
1. **Omarchy Quickshell Top-Bar HUD (Primary — works while Antigravity is minimized):**
   - Hidden (`0 px`, zero timers/processes) when idle.
   - Pops up automatically when tools run; pulses `APPROVE` alongside a non-intrusive desktop notification when Level 1 intervention is needed.
   - PopupCard includes: Pending Approval card (summary, step batch list, cropped target crosshair, **Approve** / **Trust `<app>` (L2)** / **Deny**), Freedom Level `0–3`, Watch/Background mode toggle, Level 2 per-window allowlist toggles, live Background Sway preview + **Take Over** + **Stop Sway**, and **EMERGENCY STOP / Resume**.
   - Hardened QML: `Text.PlainText` on all text sinks, strict string & image-path sanitization, argv-only `Process` invocations (zero shell string interpolation).
2. **Antigravity MCP App ("Desktop Control" panel):**
   - Single-file HTML bundle (`ui://desktop-use/control.html`, `< 1 MiB`) via `@modelcontextprotocol/ext-apps` with live Antigravity theming and lightweight visibility-gated auto-sync.
3. **Global Hotkey & CLI:**
   - `Super + Shift + Escape` (`agy-desktop-stop`) and `agy-desktop` CLI (`status`, `level`, `mode`, `approve`, `trust-app`, `deny`, `stop`, `resume`, `preview`, `takeover`).

---

## 2. Tamper-Proof Enforcement Across Both Desktop & CLI

- **Antigravity Desktop (IDE):** Human-only tools (`app_get_state`, `app_set_policy`, `app_resolve_approval`, `app_emergency_stop`, `app_resume`, `app_stop_background`, `app_get_preview`) carry `_meta: {"ui": {"visibility": ["app"]}}`, hiding them from Gemini while allowing the human-operated MCP App iframe to call them.
- **Antigravity CLI:** Because CLI hosts do not render MCP Apps and do not filter `_meta.ui.visibility`, `server.py` detects `antigravity-cli` (or `--host cli` / `--no-app-tools`) and **does not register any `app_*` tools at all**. Policy mutations in CLI are strictly OS-owned via the Omarchy HUD and `agy-desktop` CLI.
- **Action-Bound Approvals:** Every Level 1 approval stores `action_hash = sha256(tool, window_id, canonical_params)` with a 180s TTL. An approved token cannot be replayed on a different tool, window, or parameter set.

---

## 3. In-Tool Blocking Level 1 Approval Flow

In Level 1 (`Approve Steps`, default):
1. Agent calls a mutating tool (or `execute_steps` batch).
2. The server generates a target crosshair crop (for clicks), sends a replaceable desktop notification, updates `status.json` + nudges `agyDesktop.sync()`, and **pauses inside the tool call** (default 60s timeout).
3. Human clicks **Approve**, **Trust `<app>` (L2)**, or **Deny** in the Omarchy HUD (or MCP App / CLI).
4. `control.sock` wakes the paused tool in <5 ms:
   - **Approve:** executes immediately in the same tool call (0 extra LLM turns).
   - **Trust `<app>`:** approves, scopes the target window/app, promotes Level 1 → Level 2, and executes immediately.
   - **Deny / Timeout:** cleanly aborts (`DENIED_BY_USER` / `APPROVAL_TIMED_OUT`) and returns control to the agent.

---

## 4. 4-Tier Freedom Policy Matrix

| Tool / Action Category | L0: Observe | L1: Approve Steps *(default)* | L2: Scoped Auto | L3: Full Auto |
| :--- | :---: | :---: | :---: | :---: |
| `list_windows`, `inspect_ui`, `capture_window`, `capture_screen`, `wait_for_*`, `notify_user` | ✅ Allowed | ✅ Allowed | ✅ Allowed | ✅ Allowed |
| `read_clipboard` *(configurable to L0)* | ❌ Blocked | ✅ Blocking Prompt | ✅ Allowed | ✅ Allowed |
| `start_background_session` / `stop_background_session` | ❌ Blocked | ✅ Blocking Prompt | ✅ Allowed | ✅ Allowed |
| `launch_app` (non-blocked) | ❌ Blocked | ✅ Blocking Prompt | ✅ Allowed *(auto-scopes in Watch)* | ✅ Allowed |
| `execute_steps`, `click`, `drag`, `scroll`, `type_text`, `press_keys`, `ui_do_action`, `focus_window` | ❌ Blocked | ✅ Blocking Prompt | ✅ Auto if window ∈ `scoped_windows` or Background Mode | ✅ Auto across desktop |
| **Hard-Blocked Safety Rails** | ❌ **HARD BLOCKED** | ❌ **HARD BLOCKED** | ❌ **HARD BLOCKED** | ❌ **HARD BLOCKED** |

---

## 5. Non-Overridable Hard Safety Rails (All Levels `0–3`)

1. **Privilege Escalation & Sensitive Windows:**
   - Permanently off-limits from capture, inspection, listing, and input: `polkit`, `omarchy.polkit`, `hyprpolkitagent`, `lxqt-policykit`, `gksudo`, `kdesudo`, `1password`, `bitwarden`, `keepassxc`, `kwallet`, and `hyprlock`.
   - `capture_screen` refuses to capture Watch Mode while a hard-blocked window is focused.
   - `launch_app` and terminal `type_text` reject `sudo`, `pkexec`, `doas`, `su`, `visudo`, `passwd`, and `chmod`/`chown` on system directories (`/etc`, `/usr`, `/bin`, `/sbin`, `/boot`, `/var`, `/lib`) — scoped strictly to terminals/launchers so prose in browsers and editors is never false-positived.
2. **File Deletion Prevention:**
   - Zero file-deletion tools exposed.
   - Terminal/launcher filter blocks `rm`, `rmdir`, `unlink`, `shred`, `srm`, `trash-put`, `gio trash`, `dd ... of=/dev/`, `mkfs`, `wipefs`, `pacman -R`, `omarchy remove`, `git clean -f`, and `find ... -delete`.
   - File manager guard (`folio`, `nautilus`, `dolphin`, `thunar`, `pcmanfm`, `nemo`, `caja`) blocks `Delete` keys, `ui_do_action`, and `click(element_id=...)` on elements matching `delete|trash|remove|erase`.
3. **Focus-Lock, Human Take Over & Dual Kill Switch:**
   - Every Watch Mode pointer/keyboard action asserts `activewindow.stableId == target_window_id` immediately before firing.
   - `human_takeover=true` pauses Background Mode agent input while you interact inside a Take Over window.
   - Every call is logged to `~/.local/share/agy-desktop-use/audit.jsonl`.
