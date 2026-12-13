# Technical Architecture — `agy-desktop-use` (v0.2)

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
                                         │ control.sock + atomic JSON + ShellIpc
                                         ▼
┌──────────────────────────────────────────────────────────────────────────┐
│            Canonical Control Plane (Zero Idle Daemons)                   │
│  • ~/.local/share/agy-desktop-use/   (state.json, STOP, audit, captures) │
│  • $XDG_RUNTIME_DIR/agy-desktop-use/ (status.json, control.sock, preview)│
└────────────────────────────────────┬─────────────────────────────────────┘
                                     ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                  agy-desktop-use MCP Server (FastMCP)                    │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ Policy Gate (Freedom 0–3, Action-Bound Blocking Approvals, Hard    │  │
│  │ Blocks, Focus-Lock, Kill Switch, CLI app_* Tool Stripping)         │  │
│  └──────────────────────────┬─────────────────────────┬───────────────┘  │
│                             ▼                         ▼                  │
│  ┌────────────────────────────────┐  ┌────────────────────────────────┐  │
│  │ Token-Lean Perception Engine   │  │ Action Engine (Escalation)     │  │
│  │ • Window-scoped AT-SPI2 + D-Bus│  │ • CLI / Hyprland Lua hl.dsp.*  │  │
│  │ • Compact format + semantic    │  │ • AT-SPI2 live node actions    │  │
│  │   diff + dhash short-circuit   │  │ • execute_steps batching       │  │
│  │ • grim -T / output + SoM + OCR │  │ • wl-vptr + wtype + wl-copy    │  │
│  │ • Zero-token wait_for_ui/event │  │                                │  │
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

## 2. Dual-Mode Display Backends

### 2.1 Watch Mode (`backends/hyprland.py`)
- **Compositor IPC:** Queries `hyprctl clients -j`, `activewindow -j`, `monitors -j`.
- **Hyprland `0.57+` Lua Dispatchers:** Issues `hl.dsp.focus({ window = "address:..." })`, `hl.dsp.exec_cmd(...)` (with multi-toolkit accessibility env injection), and `hl.dsp.send_shortcut({ mods, key, window })`, falling back automatically to legacy `hyprctl dispatch` syntax on older Hyprland builds.
- **Capture:** `grim -T <stableId>` captures any window even if occluded or on another workspace; `capture_screen` uses `grim -o <monitor>` for dropdowns, tooltips, and context menus.
- **On-Demand Events:** Temporarily connects to `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock` only during `wait_for_event`.

### 2.2 Background Mode (`backends/sway_headless.py`)
- Spawns `WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 sway` on demand with its own isolated `WAYLAND_DISPLAY`, `SWAYSOCK`, cursor, and clipboard — zero cursor/focus interference on Hyprland.
- **Lifecycle Hygiene:** Reconnects cleanly to live sockets or reaps stale PIDs on startup; kills process groups on `stop()` / `atexit` / `SIGTERM`; runs an **idle-timeout reaper** (default `600s`, configurable via `AGY_DESKTOP_SWAY_IDLE_TIMEOUT`) that terminates Sway automatically when idle.
- **Zero-Idle-Overhead 1-Click Take Over:** Normally runs no VNC server (0% extra CPU). Clicking **Take Over** in the Omarchy HUD sets `human_takeover=true` (pausing agent input), spawns `wayvnc --unix-socket <runtime>/wayvnc.sock` inside Sway's `WAYLAND_DISPLAY`, opens `wlvncc`/`vncviewer` on Hyprland, and kills `wayvnc` the instant the viewer closes.

---

## 3. Input & Coordinate Architecture

- **`wl-vptr` (`src/wl_vptr/main.c`):** Pure C99 client binding `zwlr_virtual_pointer_manager_v1` (vendored protocol XML in `protocols/`). Supports `move`, `click [--double]`, `down`, `up`, `drag [--steps]`, and `scroll` with discrete wheel events (`axis_discrete`). Requires no root, no `/dev/uinput`, and no daemon.
- **Multi-Monitor & HiDPI Normalization (`input/coordinates.py`):**
  - Exposes `0..1000` window-relative coordinates to the model.
  - Translates logical coordinates across multi-monitor layouts (including negative `x`/`y` monitor offsets via `total_logical_bounds` → `logical_to_virtual_pointer`).
  - Calibrates AT-SPI2 extents against the matched window frame's own bounding box (`calibrate_atspi_bbox`), compensating for Wayland `(0, 0)` origins and fractional HiDPI scales (`1.6×`).
- **Keyboard & Clipboard (`input/keyboard.py`):**
  - Maps standard and XKB modifier aliases (`Ctrl`, `Control_L`, `Shift_R`, `Super`, `Meta_L`, etc.) consistently for both `wtype` and unfocused Hyprland `send_shortcut`.
  - Uses `wl-copy` + paste (`Ctrl+Shift+V` in terminals, `Ctrl+V` elsewhere) for multiline/Unicode text and **saves & restores** the user's previous clipboard afterward.

---

## 4. Token-Lean Hybrid Perception Engine (`perception.py`)

1. **Multi-Toolkit AT-SPI2 + Live D-Bus Activation:**
   - Calls `org.a11y.Status.IsEnabled = true` once per server lifetime so Firefox/Zen, GTK, and Qt immediately publish trees.
   - Scopes traversal to the exact matching window `frame` (by title/geometry) rather than walking all windows of a multi-window PID.
   - Filters passive container roles (`frame`, `section`, `panel`, `separator`, etc.), Gecko `clickAncestor`-only noise, hidden subtrees, and zero-area `(0,0,0,0)` ghost widgets.
   - Extracts high-signal `states` (`focused`, `checked`, `selected`, `editable`, `disabled`, etc.) and live `value` (entry text, slider values).
   - Caches an immutable `ElementSnapshot` with live AT-SPI2 node references so `ui_do_action` never suffers index drift or confuses OCR IDs with AT-SPI2 IDs.
2. **Compact Wire Format & Semantic Diff:**
   - Default `compact=True` serializes elements as single lines (e.g., `#23 btn "Pause (k)" 13,817,39,859 act=press`), cutting token payload by **~70%** vs. verbose JSON.
   - `inspect_ui(..., diff_only=True)` and `verify="semantic"` on mutating tools return only added/removed/modified elements (~30 tokens instead of re-capturing screenshots).
3. **Visual Fallback, SoM & No-Change Short-Circuit:**
   - `capture_window` computes a 64-bit perceptual `dhash`; unchanged frames return `{"unchanged": true, ...}` so the model skips re-reading identical PNGs.
   - Automatic Tesseract OCR fallback runs when AT-SPI2 yields `< 3` elements.
   - Supports zoomed `region=[x1, y1, x2, y2]` crops and auto-prunes captures to a 30-file ring buffer under `~/.local/share/agy-desktop-use/captures/`.
4. **Zero-Token Waiting & Multi-Step Batching:**
   - `wait_for_ui`, `wait_for_event`, and `wait_for_visual_change` wait locally in Python at 0 LLM tokens.
   - `execute_steps` executes 1–8 deterministic operations locally in one LLM turn and one Level 1 approval.

---

## 5. Orchestrator ↔ `desktop-operator` Subagent

- **1–2 atomic steps:** Run directly from the main chat.
- **3+ observe→act→verify cycles:** Delegate to `plugin/agents/desktop-operator.md` using the `subagent_model` (`"inherit"` | `"flash"` | `"pro"`) read from `get_policy_summary()`. Intermediate captures stay isolated in the subagent context; only a concise summary (and final screenshot path if captured) returns to the main chat.
