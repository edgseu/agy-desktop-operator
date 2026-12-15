# Technical Architecture — `agy-desktop-operator` (v0.4)

---

## 1. System Overview

Antigravity's built-in shell runs inside a sandbox, whereas a local **Stdio MCP server** (`agy-desktop-mcp`) is spawned inside your live desktop session — inheriting `WAYLAND_DISPLAY`, `HYPRLAND_INSTANCE_SIGNATURE`, `DBUS_SESSION_BUS_ADDRESS`, and `org.a11y.Bus`.

```text
                    ┌──────────────────────────────────────────┐
                    │       Human-Only Control Surfaces        │
                    │  1. Omarchy Quickshell Bar HUD (Primary) │
                    │  2. Antigravity MCP App Panel (IDE setup)│
                    │  3. Super+Shift+Esc + `agy-desktop` CLI  │
                    └────────────────────┬─────────────────────┘
                                         │ ctrl-<pid>.sock + flock JSON + ShellIpc
                                         ▼
┌──────────────────────────────────────────────────────────────────────────┐
│            Canonical Control Plane (Zero Idle Daemons)                   │
│  • ~/.local/share/agy-desktop-operator/ (state.json, STOP, hud/, audit)  │
│  • $XDG_RUNTIME_DIR/agy-desktop-operator/ (status.json, ctrl-<pid>.sock) │
└────────────────────────────────────┬─────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                agy-desktop-operator MCP Server (FastMCP)                 │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ Policy Gate (Freedom 0–3, Action-Bound Blocking Approvals + MCP    │  │
│  │ Heartbeats, Hard Blocks, Rolling Terminal Guard, Task Locks)       │  │
│  └──────────────────────────┬─────────────────────────┬───────────────┘  │
│                             ▼                         ▼                  │
│  ┌────────────────────────────────┐  ┌────────────────────────────────┐  │
│  │ Token-Lean Perception Engine   │  │ Action & Plan Engine           │  │
│  │ • Window-scoped AT-SPI2 + D-Bus│  │ • Hyprland Lua hl.dsp.*        │  │
│  │ • Monotonic observation_id     │  │ • AT-SPI2 live node actions    │  │
│  │ • Compact format + semantic    │  │ • execute_steps & execute_plan │  │
│  │   diff + dhash short-circuit   │  │ • wl-vptr --batch + wtype      │  │
│  │ • grim -T / output + SoM + OCR │  │ • Timed holds + burst sheets   │  │
│  │ • Zero-token wait_for_ui/event │  │ • asyncio.to_thread non-block  │  │
│  └───────────────┬────────────────┘  └────────────────┬───────────────┘  │
│                  └─────────────────┬──────────────────┘                  │
│                                    ▼                                     │
│  ┌────────────────────────────────┐  ┌────────────────────────────────┐  │
│  │ Watch Mode (Live Hyprland)     │  │ Background Mode (Headless Sway)│  │
│  │ Lua hl.dsp.* + legacy fallback │  │ Isolated WAYLAND_DISPLAY, idle │  │
│  │ Multi-monitor HiDPI normalized │  │ reaper + on-demand wayvnc peek │  │
│  └────────────────────────────────┘  └────────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Modular MCP Server & Multi-Server Control Plane

- **Modular layout (`src/mcp_server/agy_desktop_operator/`):**
  - `server.py` wires `DesktopRuntime` (`runtime.py`) and registers four focused tool groups: `tools/app_ui.py`, `tools/observe.py`, `tools/act.py`, and `tools/plans.py`.
  - Post-approval blocking input/plan calls execute via `asyncio.to_thread(...)` so the MCP event loop stays responsive to `app_emergency_stop`, `app_get_state`, and `cancel_plan`.
- **Multi-Server Coordination (`control.py`, `policy.py`, `task_lock.py`):**
  - Each live MCP server binds a per-PID Unix socket (`ctrl-<pid>.sock`) and uses a process-reentrant `flock` (`state.lock`) around full read-modify-write transitions on `state.json`.
  - Mutating human commands (`set_policy`, `toggle_scope`, `approve`, `trust_app`, `deny`, `resume`) execute **once** on the preferred server, then send a read-only `wakeup` to peer sockets (avoiding double-toggles or idle status clobbering). `stop` latches `STOP` once and broadcasts `abort_inputs` so every live server immediately cancels plans and releases held inputs.
  - Independent crash-safe locks (`watch` vs `background`) differentiate explicit (`begin_task`/`end_task`) from transient per-call locks so single actions release immediately on completion while explicit workflow locks persist across batched calls.
  - On shutdown, servers only stop Headless Sway if they spawned it (`only_if_owned=True`) and only clear shared `status.json` if they own `server_pid`.

---

## 3. Dual-Mode Display Backends

### 3.1 Watch Mode (`backends/hyprland.py`)
- **Compositor IPC:** Queries `hyprctl clients -j`, `activewindow -j`, `monitors -j`.
- **Hyprland `0.57+` Lua Dispatchers:** Issues `hl.dsp.focus`, `hl.dsp.exec_cmd` (with multi-toolkit accessibility env injection), and `hl.dsp.send_shortcut`, falling back automatically to legacy `hyprctl dispatch` syntax on older Hyprland builds.
- **Capture:** `grim -T <stableId>` captures any window even if occluded or on another workspace; `capture_screen` uses `grim -o <monitor>` for dropdowns, tooltips, and context menus (blocking whenever any window on the target workspace/monitor is hard-blocked).
- **On-Demand Events:** Temporarily connects to `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock` only during `wait_for_event`.

### 3.2 Background Mode (`backends/sway_headless.py`)
- Spawns `WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 sway` on demand with its own isolated `WAYLAND_DISPLAY`, `SWAYSOCK`, cursor, and clipboard — stripping `HYPRLAND_INSTANCE_SIGNATURE` and `DISPLAY` from launched apps so XWayland clients never leak onto Hyprland.
- **Lifecycle Hygiene:** Reconnects transparently to live sockets across methods (`is_running()`), kills process groups on explicit `stop()`, reaps stale PIDs on startup, and runs an **idle-timeout reaper** (default `600s`, configurable via `AGY_DESKTOP_SWAY_IDLE_TIMEOUT`).
- **Zero-Idle-Overhead 1-Click Take Over:** Normally runs no VNC server (0% extra CPU). Clicking **Take Over** in the Omarchy HUD or MCP App sets `human_takeover=true`, spawns `wayvnc --unix-socket <runtime>/wayvnc.sock` inside Sway's `WAYLAND_DISPLAY`, opens `wlvncc`/`vncviewer` on Hyprland, and terminates `wayvnc` the instant the viewer closes.

---

## 4. Input, Timed Holds & Plan Execution

- **`wl-vptr` (`src/wl_vptr/main.c`):** Pure C99 client binding `zwlr_virtual_pointer_manager_v1` (vendored protocol XML in `protocols/`). Supports single-shot commands (`move`, `click [--double]`, `down`, `up`, `drag [--steps <= 200]`, `scroll`) and persistent `--batch` stdin streaming (~1 ms/step). Requires no root, no `/dev/uinput`, and no daemon.
- **Timed Holds (`hold_keys` / `hold_mouse`):**
  - `hold_keys` uses `wtype -M/-P/-s/-p/-m` tracked by `ActiveInputRegistry`.
  - `hold_mouse` streams `move` → `down` → poll `stop_check` → `up` → `quit` over a **single persistent `wl-vptr --batch` session** so the button remains held on one `zwlr_virtual_pointer_v1` device and auto-releases cleanly if killed on `STOP`.
  - Optional `burst_frames` (1–6) stitches concurrent window captures into one labeled contact-sheet PNG.
- **Long Unattended Plans (`plan_runner.py`):**
  - `execute_steps` (1–8 steps) and `execute_plan` (up to 5,000 steps, 2 MiB file cap) share `preflight_plan` hard-block scanning and `PlanRunner` streaming execution.
  - Plans exceeding 50 steps or 20s estimated runtime switch automatically to background jobs with live `%` HUD/IDE progress bars, `get_plan_status`, `cancel_plan`, and exact `resume_from` indices.
- **Multi-Monitor & HiDPI Normalization (`input/coordinates.py`):**
  - Exposes `0..1000` window-relative coordinates, handles negative multi-monitor offsets, and calibrates AT-SPI2 extents against each window frame's own bounding box.
- **Keyboard & Clipboard (`input/keyboard.py`):**
  - Maps standard and XKB modifier aliases consistently for `wtype` and unfocused `send_shortcut`.
  - Uses `wl-copy` + paste (`Ctrl+Shift+V` in terminals, `Ctrl+V` elsewhere) for multiline/Unicode text while reading `wl-paste --type text/plain` so non-text (e.g. image) clipboards are never overwritten.

---

## 5. Token-Lean Hybrid Perception Engine (`perception.py`)

1. **Multi-Toolkit AT-SPI2 + Deadlines:** Calls `org.a11y.Status.IsEnabled = true` once per server lifetime, configures `Atspi.set_timeout(800, 2000)`, enforces a traversal deadline (`max_seconds=2.5`), scopes traversal to the matching window frame, filters container/Gecko noise, and extracts `states`/`value`.
2. **Monotonic `observation_id` & Structured `recovery` (`recovery.py`):** Required for `element_id` targets and validated against consumption, superseding snapshots, and window geometry shifts whenever passed.
3. **Compact Wire Format & Semantic Diff:** Default `compact=True` cuts payloads by ~70%; `diff_only=True` and `verify="semantic"` return concise element diffs (~30 tokens).
4. **Visual Fallback, SoM & No-Change Short-Circuit:** `capture_window` computes a 64-bit `dhash` to skip identical frames (while refreshing `window_rect` if the window moved), runs automatic Tesseract OCR fallback when AT-SPI2 yields `< 3` elements, and prunes both `*.png` and `approval_*.jpg` captures.

---

## 6. Orchestrator ↔ `desktop-operator` Subagent

- **1–2 atomic steps:** Run directly from the main chat.
- **3+ observe→act→verify cycles:** Delegate to `plugin/agents/desktop-operator.md` using `subagent_model` (`"inherit"` | `"flash"` | `"pro"`) read from `get_policy_summary()`. Intermediate captures stay isolated in the subagent context; only a concise summary (and final screenshot path if captured) returns to the main chat.
