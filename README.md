# `agy-desktop-use` — Antigravity OS & GUI Computer-Use Plugin

> **Status:** Design & Planning Phase (no runtime code written yet).  
> **Target Host:** Omarchy `4.6.1-1` (Arch Linux, kernel `7.3.6-17-omarchy`) · Hyprland `0.57.2` · Quickshell (`omarchy-shell`) · Antigravity MCP + MCP Apps.

`agy-desktop-use` is a local **Antigravity plugin** (Stdio MCP Server + MCP App UI + Skill + optional Subagent) that lets Gemini see, understand, and operate desktop GUI applications on this machine **on demand**, with **zero idle background daemons** and **hard, model-tamper-proof safety rails**.

---

## 1. Core Design Goals

| Requirement | How `agy-desktop-use` Satisfies It |
| :--- | :--- |
| **1. On-demand only** | Nothing runs persistently when idle. The Stdio MCP server is managed by Antigravity, event watchers subscribe only during active `wait_for_event` calls, and Background Mode (`sway`) spins up only for tasks that request it and tears down on completion. |
| **2. Watch Mode & Background Mode** | **Watch Mode** drives your live Hyprland desktop (`grim -T`, AT-SPI2, `wl-vptr`, `wtype`). **Background Mode** spawns an isolated `WLR_BACKENDS=headless sway` compositor with its own `WAYLAND_DISPLAY`, cursor, and clipboard so you keep working undisturbed. |
| **3. All Desktop GUI Apps (except games)** | Supports native GTK/Qt apps, Electron/Chromium apps, terminals/IDEs, media/system controls, and **both** Antigravity's built-in `browser` subagent and your real system browser (Brave/Chrome/Chromium) when a task requires your live profile/tabs. |
| **4. In-Chat Freedom Control & Hard Safety** | An Antigravity **MCP App** ("Desktop Control") lets *you* set Freedom Levels (`0–3`), Mode (`Watch` / `Background`), App Scope, and hit **EMERGENCY STOP** right in the chat or side pane. Enforced server-side via `visibility: ["app"]` tools; `sudo`/root and file deletion are hard-blocked at **all** levels. |

---

## 2. Verified Host Environment Snapshot

| Component | Verified Value / Status |
| :--- | :--- |
| **OS / Kernel** | Omarchy `4.6.1-1` (Arch Linux) · `7.3.6-17-omarchy` |
| **Hardware** | AMD Ryzen AI 7 350 w/ Radeon 860M · 30 GiB RAM |
| **Primary Compositor** | Hyprland `0.57.2` (`eDP-1`: `2880×1800` @ `1.6×` scale → `1800×1125` logical) |
| **Background Compositor** | `sway` (`/usr/bin/sway`) — supports `WLR_BACKENDS=headless`, `wlr_screencopy_manager_v1`, `wlr_virtual_pointer_manager_v1`, `wlr_virtual_keyboard_manager_v1` |
| **Capture & OCR** | `grim` (supports `grim -T <stableId>` per-window capture), `tesseract`, `python-pillow` |
| **Input & Clipboard** | `wtype` (`zwp_virtual_keyboard_v1`), `wl-copy` / `wl-paste`, `hyprctl dispatch sendshortcut` |
| **Accessibility** | `org.a11y.Bus` live, `QT_ACCESSIBILITY=1` set, `gi.Atspi 2.0` working (`ACCESSIBILITY_ENABLED=1` in `~/.config/uwsm/env.d/` is a **System Prep prerequisite** for Electron/Chromium apps) |
| **Build & Runtime Toolchain** | `python3` `3.14.10`, `uv` `0.13.14`, `node` `v24.24.0`, `gcc`, `clang`, `make`, `cmake`, `pkg-config`, `wayland-scanner`, `wayland-client` `1.26.0`, `wayland-protocols` `1.50`, `xkbcommon` `1.13.2` |

> **Note:** `wlr-protocols` is not packaged on this system, so `wlr-virtual-pointer-unstable-v1.xml` will be vendored in `protocols/` for hermetic builds of `wl-vptr`.

---

## 3. Planned Repository & Plugin Layout

```text
~/Projects/agy-desktop-use/
├── README.md                        # This overview
├── ARCHITECTURE.md                  # Dual-mode backends, wl-vptr, perception, escalation ladder
├── SECURITY_AND_UX.md               # MCP App UI, visibility:["app"], 4-tier policy, hard blocks
├── IMPLEMENTATION_PLAN.md           # Tool catalog, phased milestones, test matrix, risks
├── protocols/
│   └── wlr-virtual-pointer-unstable-v1.xml
├── src/
│   ├── wl_vptr/                     # Pure Wayland virtual pointer C99 helper
│   │   ├── Makefile
│   │   └── main.c
│   ├── mcp_server/                  # Python (FastMCP) Stdio MCP server
│   │   ├── pyproject.toml
│   │   ├── server.py
│   │   ├── policy.py                # Freedom levels, hard blocks, focus-lock, audit log
│   │   ├── perception.py            # grim -T, AT-SPI2 walker, Set-of-Mark, OCR, events
│   │   ├── backends/
│   │   │   ├── hyprland.py          # Watch Mode backend
│   │   │   └── sway_headless.py     # Background Mode backend
│   │   └── input/
│   │       ├── pointer.py           # wl-vptr wrapper + HiDPI coordinate normalization
│   │       └── keyboard.py          # wtype + wl-copy/paste + sendshortcut
│   └── ui/                          # Antigravity MCP App (@modelcontextprotocol/ext-apps)
│       ├── package.json
│       ├── vite.config.ts           # Single-file HTML bundle (vite-plugin-singlefile)
│       └── src/
├── plugin/                          # Linked/installed to ~/.gemini/config/plugins/desktop-use/
│   ├── plugin.json
│   ├── mcp_config.json
│   ├── skills/desktop-use/SKILL.md
│   └── agents/desktop-operator.md
└── tests/
```

---

## 4. Document Index

- [**ARCHITECTURE.md**](./ARCHITECTURE.md) — Dual-mode backends (Hyprland Watch Mode & Headless Sway Background Mode), `wl-vptr` C99 specification, 3-tier hybrid perception engine, HiDPI coordinate normalization, action escalation ladder (including built-in vs. system browser routing), and the **Desktop Operator Subagent & Orchestrator–Executor model delegation** design.
- [**SECURITY_AND_UX.md**](./SECURITY_AND_UX.md) — Antigravity MCP App ("Desktop Control") UI, `visibility: ["app"]` tamper-proof enforcement, 4-tier Freedom Level matrix, hard `sudo`/root & file-deletion blocks, focus-lock, kill switch, and audit logging.
- [**IMPLEMENTATION_PLAN.md**](./IMPLEMENTATION_PLAN.md) — Complete MCP tool & resource catalog, phased milestones (Stages 0–4), verification & testing matrix, and risk mitigations.
