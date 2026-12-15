# Desktop Operator Plugin for Antigravity on Omarchy (`agy-desktop-operator`)

A local, zero-idle-daemon **Desktop Operator plugin** for **Google Antigravity** (Desktop App & CLI) tailored for **Omarchy** (Arch Linux + Hyprland + Quickshell).

Give Gemini eyes and hands across your Linux desktop GUI apps — native GTK/Qt, Electron/Chromium, Firefox/Zen, terminals, and your real logged-in browser — with **in-chat & Omarchy top-bar HUD controls**, **token-lean semantic perception**, **isolated Background Mode**, and **model-tamper-proof safety rails**.

---

## Daily Userflow (Built for Antigravity Desktop + Omarchy)

1. **Configure & prompt in Antigravity Desktop:** Open the inline/side-pane **Desktop Control** panel (or use the Omarchy top-bar HUD), choose your Freedom Level (`0–3`) and Mode (`Watch Live` or `Background Sway`), and tell Gemini what to accomplish.
2. **Minimize Antigravity & switch workspace:** Watch the target app directly in Watch Mode, or switch to another workspace while Background Mode runs undisturbed in an isolated Headless Sway compositor.
3. **Stay in control from the Omarchy HUD:**
   - When idle, the top-bar widget is **completely hidden** (0 timers, 0 background processes).
   - While active, a compact themed pill appears (`L1`, `L2`, `BG`, `APPROVE`, `STOP`).
   - Level 1 actions **block in-tool (60s)**, fire a native Omarchy notification, and pulse `APPROVE` — click the bar pill to see the target crosshair preview and click **Approve**, **Trust `<app>` (L2)**, or **Deny** without ever switching back to Antigravity.
   - Hit **`Super + Shift + Escape`** or right-click the bar pill at any instant for hardware-fast **EMERGENCY STOP**.

---

## Key Features (v0.4)

- **Zero Idle Daemons:** Stdio MCP server is spawned on demand by Antigravity, the Omarchy bar HUD stays hidden with zero timers when idle, IPC event watchers connect only during `wait_for_event`, and Headless Sway auto-reaps after 10 minutes of inactivity.
- **Dual Display Modes:**
  - **Watch Mode (Hyprland `0.57+` Lua `hl.dsp.*`):** Operates on your live desktop using `grim -T`, AT-SPI2, pure-Wayland `wl-vptr` (single-shot & `--batch` stdin streaming, no root, no `/dev/uinput`, no `ydotoold`), `wtype`, and non-destructive clipboard-preserving paste.
  - **Background Mode (Headless Sway):** Spawns an isolated `WLR_BACKENDS=headless sway` with its own `WAYLAND_DISPLAY`, seat, and clipboard — zero cursor/focus stealing — plus on-demand HUD/IDE live preview and optional 1-click **Take Over** via private-socket `wayvnc`.
- **Token & Cycle Optimization:**
  - Window-scoped AT-SPI2 across GTK, Qt, Firefox/Zen, and Chromium/Electron with live D-Bus activation, `states`/`value` extraction, deadline guards, and container-noise filtering (~70% smaller compact wire format).
  - `execute_steps` batches 2–8 deterministic steps into **1 LLM turn & 1 Level 1 approval** with compact semantic diff verification (`~30 tokens` vs. full screenshots).
  - **Long Unattended Plans (`execute_plan`):** Scripted JSON plans up to 5,000 steps over streaming `wl-vptr --batch` at 0 LLM tokens — pre-flight hard-block scan, canonical plan SHA-256 approval binding, auto-async above 50 steps (`job_id`, live `%` HUD & IDE progress bar, `cancel-plan`, completion notification, and exact `resume_from` index).
  - **Timed Holds & Burst Contact Sheets (`hold_keys` / `hold_mouse`):** Millisecond-accurate holds via `wtype -P/-s/-p` & persistent `wl-vptr --batch` sessions with optional concurrent frame capture stitched into **1 labeled contact-sheet PNG**.
  - Perceptual `dhash` no-change short-circuit on `capture_window`, zoomed `region` crops, `capture_screen` for popups/menus, and zero-token `wait_for_ui` / `wait_for_event` / `wait_for_visual_change`.
  - Isolated `desktop-operator` subagent keeps intermediate captures out of your main chat context.
- **Hard Safety Rails & Multi-Server Reliability (All Levels `0–3`):**
  - Single canonical control plane (`~/.local/share/agy-desktop-operator/` + `$XDG_RUNTIME_DIR/agy-desktop-operator/`) with re-entrant `flock` read-modify-write protection and per-PID `ctrl-<pid>.sock` single-writer mutation + peer `wakeup`/`abort_inputs`.
  - **Safe Input Release on `STOP`:** `agy-desktop-stop` latches `STOP` in `<1 ms`, terminates active `wtype`/`wl-vptr` processes across all live MCP servers (compositor auto-releases held keys & buttons), and `resume` restores `L1` safely with a brief HUD pill.
  - **Independent Multi-Agent Task Locks:** Separate crash-safe explicit (`begin_task`/`end_task`) vs transient (per-call) locks for `watch` and `background` modes with PID-liveness & TTL reclamation.
  - **Monotonic `observation_id` + Structured `recovery` Payloads:** Required on `element_id` targets and validated whenever passed (rejects consumed/stale/geometry-shifted observations); every blocked reply returns a deterministic `recovery` object.
  - `app_*` policy-mutation tools are hidden via `visibility: ["app"]` in Antigravity Desktop and **not registered at all** in Antigravity CLI.
  - Action-bound approval hashes (including plan content SHA-256), focus-lock before every input step, Level 1 clipboard-read privacy default, Level 2 scoped `launch_app` protection, tiling-WM `capture_screen` redaction, and non-overridable blocks on `polkit`/`sudo`/root, reverse-DNS Wayland terminals (`com.mitchellh.ghostty`, `org.wezfurlong.wezterm`, `org.kde.konsole`, etc.) with rolling keystroke buffer, file managers, password managers, and `hyprlock`.

---

## Quick Start on Stock Omarchy

### 1. Install Required System Packages

Most of these ship with Omarchy; install any missing ones with:

```bash
sudo pacman -S --needed \
  base-devel wayland wayland-protocols libxkbcommon \
  grim wtype wl-clipboard sway tesseract tesseract-data-eng \
  python-gobject at-spi2-core libnotify uv nodejs npm
```

Optional (for 1-click Background Mode **Take Over / Peek Window** with zero idle overhead):

```bash
sudo pacman -S --needed wayvnc tigervnc
```

### 2. Clone & Run the Installer

```bash
git clone https://github.com/edgseu/agy-desktop-operator.git ~/Projects/agy-desktop-operator
cd ~/Projects/agy-desktop-operator
./install.sh
```

`install.sh` is idempotent, never invokes `sudo`, and sets up everything automatically:
1. Compiles `bin/wl-vptr` (C99 pure Wayland virtual pointer).
2. Creates `src/mcp_server/.venv` with `--system-site-packages` (required for `gi.Atspi`) and syncs Python dependencies via `uv`.
3. Builds the single-file Antigravity MCP App bundle (`src/ui/dist/index.html`).
4. Symlinks `agy-desktop`, `agy-desktop-mcp`, `agy-desktop-stop`, and `agy-desktop-resume` into `~/.local/bin/`.
5. Links `plugin/` to `~/.gemini/config/plugins/desktop-use`.
6. Installs & validates the Omarchy bar HUD (`~/.config/omarchy/plugins/edgseu.agy-desktop-status`) and adds it to the right bar section.
7. Installs `~/.config/uwsm/env.d/70-accessibility`, enables `gsettings` + live D-Bus AT-SPI2, and adds the `Super + Shift + Escape` kill switch to `~/.config/hypr/bindings.lua`.

### 3. Activate

```bash
# Reload Omarchy Quickshell bar so the v2.0 HUD loads
omarchy-restart-shell
```

Then:
- **Restart Antigravity Desktop** (and CLI if open) to discover the `desktop-use` plugin.
- **Log out & back in once** so Chromium/Electron apps (Brave, VSCodium, etc.) inherit `~/.config/uwsm/env.d/70-accessibility`. *(GTK, Qt, and Firefox/Zen work immediately without logging out.)*

For a complete file-by-file breakdown of every config change on stock Omarchy (including manual installation and troubleshooting), see **[docs/STOCK_OMARCHY_SETUP.md](./docs/STOCK_OMARCHY_SETUP.md)**.

---

## Human Control CLI (`agy-desktop`)

Used by the Omarchy HUD, Hyprland keybindings, and terminal users:

```bash
agy-desktop status                  # Live policy, stop state, pending approval, open windows
agy-desktop level <0|1|2|3>         # 0=Observe, 1=Approve, 2=Scoped Auto, 3=Full Auto
agy-desktop mode <watch|background>
agy-desktop model <inherit|flash|pro>
agy-desktop clipboard-level <0|1>   # 1=Prompt before read_clipboard (default), 0=Instant
agy-desktop approve [id]            # Approve pending Level 1 step (wakes blocked tool instantly)
agy-desktop trust-app [id]          # Approve & promote target window/app to Level 2 scope
agy-desktop deny [id]               # Deny pending Level 1 step
agy-desktop preview                 # Capture live Background Sway (or latest) preview thumbnail
agy-desktop takeover                # Open on-demand Take Over viewer for Background Sway
agy-desktop cancel-plan [job_id]    # Cancel a running execute_plan job cleanly
agy-desktop stop                    # Instant EMERGENCY STOP across IDE & CLI
agy-desktop resume                  # Clear STOP & Take Over hold
```

---

## MCP Tool Catalog

| Category | Tools |
| :--- | :--- |
| **Control & Status (Level 0)** | `desktop_control_panel`, `get_policy_summary`, `notify_user`, `begin_task`, `end_task`, `get_plan_status`, `cancel_plan` |
| **Perception & Waiting (Level 0)** | `list_windows`, `inspect_ui`, `capture_window`, `capture_screen`, `wait_for_ui`, `wait_for_event`, `wait_for_visual_change` |
| **Clipboard (Level 1 default)** | `read_clipboard` |
| **Session Lifecycle (Level 1+ / L2 Auto)** | `start_background_session`, `stop_background_session` |
| **Actions (Policy-Gated)** | `execute_steps`, `execute_plan`, `hold_keys`, `hold_mouse`, `ui_do_action`, `click`, `drag`, `scroll`, `type_text`, `press_keys`, `focus_window`, `launch_app` |
| **Human-Only App Tools (Desktop IDE only)** | `app_get_state`, `app_set_policy`, `app_toggle_scope`, `app_resolve_approval`, `app_emergency_stop`, `app_resume`, `app_stop_background`, `app_get_preview`, `app_cancel_plan`, `app_takeover_start`, `app_takeover_stop` |

---

## Repository Layout

```text
agy-desktop-operator/
├── README.md                                 # Overview & quick start
├── LICENSE                                   # MIT License
├── install.sh / uninstall.sh                 # Idempotent stock Omarchy installer & uninstaller
├── config/
│   ├── uwsm/70-accessibility                 # Multi-toolkit AT-SPI2 UWSM env template
│   └── hypr/bindings.snippet.lua             # Hyprland Super+Shift+Escape kill-switch snippet
├── docs/
│   ├── STOCK_OMARCHY_SETUP.md                # Full stock Omarchy setup & config reference
│   ├── ARCHITECTURE.md                       # Backends, wl-vptr, perception, plans & subagent design
│   └── SECURITY_AND_UX.md                    # Policy tiers, HUD, blocking approvals & hard blocks
├── bin/
│   ├── agy-desktop                           # Human control CLI
│   ├── agy-desktop-mcp                       # Stdio MCP launcher
│   ├── agy-desktop-stop / agy-desktop-resume # Emergency stop (<1ms latch) & resume shims
│   └── wl-vptr                               # Built C99 pure-Wayland virtual pointer (gitignored)
├── protocols/
│   └── wlr-virtual-pointer-unstable-v1.xml   # Vendored wlroots virtual pointer protocol
├── src/
│   ├── wl_vptr/                              # C99 wl-vptr source & Makefile
│   ├── mcp_server/                           # Python FastMCP server, control plane, perception & backends
│   └── ui/                                   # Antigravity MCP App UI (Vite single-file HTML)
├── omarchy-plugin/
│   └── edgseu.agy-desktop-status/            # Omarchy Quickshell top-bar HUD plugin
├── plugin/                                   # Antigravity plugin bundle (mcp_config, skill, subagent)
└── tests/                                    # Hermetic pytest suite
```

---

## Development & Testing

```bash
# Run full hermetic test suite (never touches live desktop state or sends notifications)
uv run --project src/mcp_server pytest -v

# Rebuild C99 virtual pointer helper
make -C src/wl_vptr clean && make -C src/wl_vptr

# Rebuild Antigravity MCP App single-file bundle
(cd src/ui && pnpm build)

# Validate & preview Omarchy HUD widget without touching the running bar
omarchy plugin validate ~/.config/omarchy/plugins/edgseu.agy-desktop-status
omarchy agent look plugin ~/.config/omarchy/plugins/edgseu.agy-desktop-status --set previewVisible=true --set hasPending=true
```
