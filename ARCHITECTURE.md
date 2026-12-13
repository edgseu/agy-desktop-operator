# Technical Architecture — `agy-desktop-use`

---

## 1. System Architecture

Antigravity's `run_command` executes inside a sandbox, whereas a **local Stdio MCP server** is spawned by Antigravity inside your active desktop session—inheriting `WAYLAND_DISPLAY`, `HYPRLAND_INSTANCE_SIGNATURE`, `DBUS_SESSION_BUS_ADDRESS`, and `org.a11y.Bus`.

```text
┌──────────────────────────────────────────────────────────────────────────┐
│                        Antigravity Chat & Side Pane                      │
│  • Gemini Model (reads compact state + Set-of-Mark images)               │
│  • MCP App UI ("Desktop Control" — visibility:["app"] human-only tools)  │
└───────────────────────────────┬──────────────────────────────────────────┘
                                │ Stdio JSON-RPC (MCP + SEP-1865 MCP Apps)
                                ▼
┌──────────────────────────────────────────────────────────────────────────┐
│                     agy-desktop-use MCP Server (Python)                  │
│  ┌────────────────────────────────────────────────────────────────────┐  │
│  │ Policy & Safety Gate                                               │  │
│  │ • Freedom Levels (0–3) • Hard Blocks (sudo/root, file delete)      │  │
│  │ • Focus-Lock Assertion • Kill-Switch Check • Audit Logger          │  │
│  └────────────────────────────┬───────────────────────┬───────────────┘  │
│                               ▼                       ▼                  │
│  ┌──────────────────────────────────┐  ┌──────────────────────────────┐  │
│  │ Perception Engine (3-Tier)       │  │ Action Engine (Escalation)   │  │
│  │ 1. Hyprland/Sway IPC + AT-SPI2   │  │ 1. CLI / hyprctl / D-Bus     │  │
│  │ 2. grim -T + SoM + Tesseract OCR │  │ 2. AT-SPI2 Action / Shortcut │  │
│  │ 3. On-demand socket2 event wait  │  │ 3. wl-vptr + wtype + wl-copy │  │
│  └────────────────┬─────────────────┘  └──────────────┬───────────────┘  │
│                   └──────────────────┬────────────────┘                  │
│                                      ▼                                   │
│  ┌──────────────────────────────────┐  ┌──────────────────────────────┐  │
│  │ Watch Mode Backend               │  │ Background Mode Backend      │  │
│  │ Live Hyprland (eDP-1, 1.6x)      │  │ On-demand Headless Sway     │  │
│  │ Shares your visible desktop      │  │ Isolated WAYLAND_DISPLAY     │  │
│  └──────────────────────────────────┘  └──────────────────────────────┘  │
└──────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Dual-Mode Display & Session Backends

### 2.1 Watch Mode (Live Hyprland Desktop)
* **Purpose:** Operate directly on your visible desktop and already-open apps (e.g., Brave, VSCodium, EasyEffects, terminals) so you can watch and collaborate.
* **State & Control:**
  * `hyprctl clients -j`, `hyprctl activewindow -j`, `hyprctl monitors -j`, `hyprctl cursorpos -j`.
  * `hyprctl dispatch focuswindow address:<addr>`, `hyprctl dispatch sendshortcut <mod>,<key>,address:<addr>` (sends shortcuts without stealing focus).
  * Temporary subscription to `$XDG_RUNTIME_DIR/hypr/$HYPRLAND_INSTANCE_SIGNATURE/.socket2.sock` during `wait_for_event` calls only.
* **Capture:** `grim -T <stableId> <out.png>` captures any individual window directly—even if occluded or on another workspace. `grim -o eDP-1 <out.png>` captures the full output.
* **HiDPI Coordinate Normalization (`1.6×`):**
  * `eDP-1` is `2880×1800` physical pixels at `1.6` scale → `1800×1125` logical layout coordinates.
  * `grim` outputs physical pixels (`2880×1800` for full screen, or `w * 1.6 × h * 1.6` for a window).
  * **Rule:** The MCP server normalizes all coordinates exposed to Gemini to a **`0..1000` relative coordinate space** (per-window or per-output). Internally, the server maps `0..1000` → logical compositor coordinates (`x_logical = win_x + (nx / 1000.0) * win_w`) before passing extents to `wl-vptr`.

### 2.2 Background Mode (On-Demand Headless Sway)
* **Why Sway instead of a Hyprland headless output:** Hyprland is single-seat—moving a virtual pointer on a headless Hyprland output still hijacks your real laptop cursor. `sway` (`/usr/bin/sway`) is already installed and supports `WLR_BACKENDS=headless` with its own isolated `WAYLAND_DISPLAY`, `SWAYSOCK`, seat, cursor, and clipboard.
* **Lifecycle (Strictly On-Demand):**
  1. `start_background_session(resolution="1440x900")` writes a minimal temporary Sway config (headless output at `1440×900` scale `1.0`, no bar, no idle lock) and spawns `WLR_BACKENDS=headless WLR_LIBINPUT_NO_DEVICES=1 sway -c <tmp_conf>`.
  2. Polls until `SWAYSOCK` and `WAYLAND_DISPLAY` (e.g., `wayland-2`) are ready.
  3. Apps launched into this session inherit `WAYLAND_DISPLAY=wayland-2`, `SWAYSOCK=<sock>`, `ACCESSIBILITY_ENABLED=1`, and `QT_ACCESSIBILITY=1`.
  4. `grim`, `wl-vptr`, `wtype`, and `wl-copy`/`wl-paste` are invoked with `WAYLAND_DISPLAY=wayland-2`, giving **zero cursor or focus interference** on your Hyprland desktop.
  5. `stop_background_session()` (plus `atexit` / `SIGTERM` / idle-timeout reaper) cleanly terminates Sway and child processes.
* **Quiet Hyprland Operations (No Sway Needed):** Even without Sway, `grim -T <stableId>`, AT-SPI2 `do_action()`, and `hyprctl dispatch sendshortcut` can read and partially control already-open Hyprland windows without moving your cursor.

---

## 3. Pure Wayland Virtual Pointer (`wl-vptr`) & Keyboard

### 3.1 `wl-vptr` C99 Helper (`src/wl_vptr/`)
* **Why Pure Wayland:** Uses Hyprland's and Sway's native `zwlr_virtual_pointer_manager_v1` protocol—requires **no root, no `/dev/uinput`, and no `ydotoold` daemon**.
* **Build Inputs:**
  * Vendored `protocols/wlr-virtual-pointer-unstable-v1.xml` (since `wlr-protocols` is not packaged on this host).
  * `wayland-scanner client-header` & `private-code` → compiled with `gcc -O2 -Wall $(pkg-config --cflags --libs wayland-client)`.
* **CLI Interface:**
  * `wl-vptr move <x> <y> <extent_w> <extent_h>`
  * `wl-vptr click <left|right|middle> <x> <y> <extent_w> <extent_h> [--double]`
  * `wl-vptr down <left|right|middle>` / `wl-vptr up <left|right|middle>`
  * `wl-vptr drag <x1> <y1> <x2> <y2> <extent_w> <extent_h> [--steps 12]`
  * `wl-vptr scroll <dx> <dy> <x> <y> <extent_w> <extent_h>`
* **Protocol Details:**
  * Binds `zwlr_virtual_pointer_manager_v1` → `create_virtual_pointer(NULL)`.
  * Uses `motion_absolute(time_ms, x, y, extent_w, extent_h)` (compositor-agnostic, handles `1.6×` HiDPI cleanly).
  * Linux evdev button codes: `BTN_LEFT = 0x110`, `BTN_RIGHT = 0x111`, `BTN_MIDDLE = 0x112`.
  * Calls `zwlr_virtual_pointer_v1_frame()` after each logical event and `wl_display_roundtrip()` before exit.

### 3.2 Keyboard & Clipboard
* **Typing & Shortcuts:** `wtype` (`zwp_virtual_keyboard_v1`) for ASCII/key combos (`wtype -M ctrl -k v -m ctrl`).
* **Unicode / Multiline Text:** `wl-copy` + `wtype -M ctrl -k v -m ctrl` (or `Ctrl+Shift+V` in terminals), preserving/restoring prior clipboard content when appropriate.
* **Unfocused Shortcuts (Hyprland):** `hyprctl dispatch sendshortcut` when targeting a specific window without changing focus.

---

## 4. Hybrid 3-Tier Perception Engine

1. **Tier 1 — Structured OS & Semantic UI Tree (Fast, Zero-Image):**
   * Compositor window list (`hyprctl clients -j` or `swaymsg -t get_tree`).
   * **AT-SPI2 Walker (`gi.Atspi 2.0`):** Walks the target application's accessibility tree with bounded depth (e.g., max depth `12`, max `400` nodes), pruning invisible/zero-size containers, returning compact JSON: `{id, role, name, states, actions, norm_bbox, value}`.
2. **Tier 2 — Visual Capture + Set-of-Mark (SoM) + OCR:**
   * Captures target window (`grim -T <stableId>`) or output (`grim`).
   * **Set-of-Mark (SoM):** `Pillow` draws high-contrast numbered badges (`[1]`, `[2]`, …) over interactive AT-SPI2 bounding boxes so Gemini can reference `element_id` instead of guessing raw pixels.
   * **OCR Fallback:** If AT-SPI2 returns sparse nodes (e.g., custom-drawn canvases or apps that ignore `ACCESSIBILITY_ENABLED=1`), `tesseract --tsv` extracts clickable text bounding boxes and adds them to the SoM map.
   * **Trajectory Size Guard:** Full images are saved to `${PLUGIN_DATA}/captures/` (auto-pruned ring buffer of last 30 captures) and inspected via `read_file` or returned as compressed thumbnails—keeping MCP `CallToolResult` well below Antigravity's **1 MiB** trajectory limit.
3. **Tier 3 — On-Demand Event Waiting:**
   * `wait_for_event(timeout_ms, filter)` temporarily connects to Hyprland `.socket2.sock` or Sway IPC `subscribe` to wait for `openwindow`, `closewindow`, `activewindow`, or `windowtitle` changes, then disconnects immediately.

---

## 5. Action Escalation Ladder & Browser Routing

### 5.1 Escalation Ladder
Gemini is instructed (via `skills/desktop-use/SKILL.md`) to always prefer the lowest-friction, most deterministic rung:
1. **Rung 1 — Native / CLI / D-Bus:** `omarchy` CLI, `hyprctl dispatch`, `wl-copy`, or Antigravity's built-in `browser` subagent.
2. **Rung 2 — Semantic UI:** AT-SPI2 `do_action(element_id, "click" | "activate")` or `hyprctl dispatch sendshortcut`.
3. **Rung 3 — Visual + Virtual Input:** Capture SoM image → `wl-vptr` click/drag/scroll + `wtype` → re-capture to verify state change.

### 5.2 Browser Routing Policy (Built-in vs. System Browser)
| Scenario | Which Browser to Use |
| :--- | :--- |
| General web lookup, form filling, or testing where no personal session is needed | **Antigravity built-in `browser` subagent** (faster, DOM-native, isolated). |
| User explicitly asks to use **their** browser (e.g., *"in my Brave"*, *"check my open tab"*, *"use my logged-in profile"*) | **System Browser via `agy-desktop-use`** (Watch Mode on existing Brave/Chrome, or Background Sway with copied/requested profile). |

---

## 6. Desktop Operator Subagent & Orchestrator–Executor Model Delegation

Multi-step GUI automation generates many intermediate screenshots and AT-SPI2 dumps that would quickly bloat the main chat context. To keep the main conversation fast and clean while respecting Antigravity's Model Selector, `agy-desktop-use` ships a plugin subagent (`plugin/agents/desktop-operator.md`) built around a three-layer split:

### 6.1 Three-Layer Split
| Layer | Role & Model | Responsibilities |
| :--- | :--- | :--- |
| **Orchestrator** *(Main Chat — User-selected model in Antigravity)* | **Strategy, Routing & Recovery** | Decides whether each step uses CLI/D-Bus, built-in `browser`, or desktop GUI; reads `get_policy_summary()`; writes a bounded GUI brief with completion criteria & hand-back triggers; resolves blockers or coordinates with the user. Stays clean and text-focused. |
| **Executor** *(`desktop-operator` Subagent)* | **Isolated Multimodal GUI Loop** | Executes the tight `capture (SoM) → inspect AT-SPI → act (wl-vptr/wtype/do_action) → verify` loop inside its own separate context window so intermediate screenshots never pollute the main chat. |
| **Zero-Token Local Layer** *(Python MCP Server)* | **Deterministic Waiting & Guardrails** | Handles `wait_for_event` (Hyprland/Sway IPC), local `Pillow` pixel-diff waiting (*"wait until progress bar/region changes"*), `1.6×` HiDPI normalization, focus-lock, and hard safety blocks at **zero LLM token cost**. |

### 6.2 Delegation Threshold (Direct vs. Subagent)
* **1–2 step inspections or atomic actions** (e.g., *"screenshot VSCodium and read the error"* or *"click Play in Spotify"*): Call `agy-desktop-use` MCP tools directly from the main chat to avoid subagent startup latency.
* **Multi-step interactive GUI workflows (3+ observe→act→verify cycles):** Delegate to `desktop-operator` via `invoke_subagent`.

### 6.3 Configurable Model Delegation (Not Hardcoded)
`invoke_subagent` accepts symbolic `Model` tiers (`"inherit"`, `"flash"`, `"flash_lite"`, `"pro"`). Rather than hardcoding `"flash"` (which would silently downgrade a user who intentionally selected a model like Gemini 4 Neon Medium or High in the Model Selector):
* **Default:** `subagent_model = "inherit"` — `desktop-operator` runs on the exact model the user picked in Antigravity's Model Selector while still providing full context isolation.
* **User-Configurable Override:** The **"Desktop Control" MCP App** exposes a `Subagent Model` control (`Inherit` | `Fast (flash)` | `High (pro)`). Before invoking `desktop-operator`, the Orchestrator reads `subagent_model` from `get_policy_summary()` and passes it to `invoke_subagent(TypeName="desktop-operator", Model=<subagent_model>, ...)`.
  * *Example:* Run main coding/planning on **High** with `Subagent Model = Fast (flash)` → High orchestrates, Flash drives rapid GUI clicks.
  * *Example:* Select **Gemini Neon Medium** with `Subagent Model = Inherit` → Neon Medium both orchestrates and operates the desktop without surprise downgrades.

### 6.4 Hand-Back, Pause & Resume Protocol
Mirrors Antigravity's executor hand-back pattern using persistent subagent conversations (`send_message(conversationId, ...)`):
1. **Explicit Escalation Triggers:** `desktop-operator` immediately pauses (stays alive, not killed) and messages the Orchestrator whenever:
   * The Policy Gate returns `NEEDS_APPROVAL` (Level 1) or `BLOCKED` (out-of-scope, hard-blocked, or `STOP` active).
   * The same UI step fails **twice** (e.g., element unresponsive or unexpected layout shift).
   * An unexpected dialog, login prompt, CAPTCHA, or task ambiguity appears.
2. **Compact Escalation Payload:** Reports only the current step, blocker reason, and the **single** latest screenshot path so the Orchestrator can reason over just that frame.
3. **Resume Without Lost State:** After resolving the plan or waiting for the user's approval/policy update in the Desktop Control panel, the Orchestrator calls `send_message(conversationId, ...)` to resume the *same* `desktop-operator` instance right where it paused.
4. **Completion Return Contract:** On success, `desktop-operator` returns a concise summary (actions taken, final window state, final verification screenshot path) and remains idle at zero token cost.

