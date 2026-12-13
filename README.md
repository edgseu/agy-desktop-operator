# `agy-desktop-use` — Antigravity OS & GUI Computer-Use Plugin (v0.2)

> **Status:** v0.2 Implemented & Verified (Stages 0–4 + Unified Control Plane, Omarchy HUD, Blocking Approvals & Token-Lean Perception).  
> **Target Host:** Omarchy (Arch Linux) · Hyprland · Quickshell (`omarchy-shell`) · Antigravity Desktop & CLI (MCP + MCP Apps).

`agy-desktop-use` is a local **Antigravity plugin** (Stdio MCP Server + MCP App UI + Omarchy Bar HUD + Skill + `desktop-operator` Subagent) that lets Gemini see, understand, and operate desktop GUI applications **on demand**, with **zero idle background daemons**, **token-lean perception**, and **hard, model-tamper-proof safety rails**.

---

## 1. Core Capabilities (v0.2)

| Requirement | How `agy-desktop-use` v0.2 Satisfies It |
| :--- | :--- |
| **1. Zero Idle Daemons** | Nothing runs persistently when idle. The Stdio MCP server is managed by Antigravity, the Omarchy bar pill is hidden (`visible: false`, zero timers/processes) when idle, event watchers subscribe on demand, and Headless Sway auto-reaps after idle timeout (`10m` default). |
| **2. Configure → Minimize → Omarchy HUD** | Configure in Antigravity Desktop (or CLI) and minimize it. Native Omarchy notifications + the **Omarchy Quickshell Bar HUD** handle Level 1 **in-tool blocking approvals** (60s timeout + crosshair crop + `Approve` / `Trust App (L2)` / `Deny`), Freedom Level `0–3`, Watch/Background mode, Level 2 window scoping, live Background preview, 1-click **Take Over**, and **EMERGENCY STOP**. |
| **3. Watch Mode & Background Mode** | **Watch Mode** drives live Hyprland (`grim -T`, AT-SPI2, `wl-vptr`, `wtype`). **Background Mode** spawns an isolated `WLR_BACKENDS=headless sway` compositor with its own `WAYLAND_DISPLAY`, seat, and clipboard — plus optional zero-idle-overhead 1-click **Take Over** via on-demand `wayvnc` on a private Unix socket. |
| **4. Token & Cycle Optimization** | Window-scoped AT-SPI2 w/ `states` & `value`, ~70% smaller compact element format, `diff_only` / inline `verify="semantic"`, `execute_steps` multi-step batching (1 turn + 1 approval), perceptual dhash no-change short-circuit, and zero-token `wait_for_ui` / `wait_for_event` / `wait_for_visual_change`. |
| **5. Tamper-Proof Safety (IDE + CLI)** | Single canonical control plane (`~/.local/share/agy-desktop-use/` + `$XDG_RUNTIME_DIR/agy-desktop-use/`). `app_*` mutation tools are hidden via `visibility: ["app"]` in Antigravity Desktop and **not registered at all** in Antigravity CLI. Action-bound approvals, focus-lock, clipboard privacy gate (Level 1 default), and non-overridable `sudo`/root & file-deletion hard blocks. |

---

## 2. Human Control CLI (`agy-desktop`)

Symlinked into `~/.local/bin/agy-desktop` (used by the Omarchy HUD, Hyprland `Super+Shift+Escape` keybind, and terminal users):

```bash
agy-desktop status                 # Live policy, stop state, pending approval, windows
agy-desktop level <0|1|2|3>        # Set Freedom Level (0=Observe, 1=Approve, 2=Scoped, 3=Auto)
agy-desktop mode <watch|background>
agy-desktop approve [id]           # Approve pending Level 1 action (wakes blocked tool immediately)
agy-desktop trust-app [id]         # Approve & promote target app to Level 2 scope
agy-desktop deny [id]              # Deny pending Level 1 action
agy-desktop preview                # Generate fresh live Background Sway / latest thumbnail
agy-desktop takeover               # 1-click on-demand Take Over window (requires wayvnc + tigervnc)
agy-desktop stop                   # Instant EMERGENCY STOP across IDE & CLI
agy-desktop resume                 # Clear STOP & takeover hold
```

---

## 3. Repository Layout

```text
~/Projects/agy-desktop-use/
├── README.md                        # Overview & v0.2 reference
├── ARCHITECTURE.md                  # Dual-mode backends, wl-vptr, perception, subagent design
├── SECURITY_AND_UX.md               # MCP App UI, Omarchy HUD, 4-tier policy, hard blocks
├── IMPLEMENTATION_PLAN.md           # Tool catalog & phased milestones
├── bin/
│   ├── agy-desktop                  # Unified human control CLI (symlinked to ~/.local/bin/)
│   ├── agy-desktop-mcp              # Stdio MCP launcher (symlinked to ~/.local/bin/)
│   ├── agy-desktop-stop             # Global emergency stop (Hyprland Super+Shift+Escape)
│   ├── agy-desktop-resume           # Global resume
│   └── wl-vptr                      # Compiled C99 pure Wayland virtual pointer binary
├── protocols/
│   └── wlr-virtual-pointer-unstable-v1.xml
├── src/
│   ├── wl_vptr/                     # Pure Wayland virtual pointer C99 helper (w/ discrete scroll)
│   ├── mcp_server/agy_desktop_use/  # FastMCP server, unified control plane, policy, perception, backends
│   └── ui/                          # Antigravity MCP App (@modelcontextprotocol/ext-apps, single-file HTML)
├── omarchy-plugin/
│   └── edgseu.agy-desktop-status/   # Omarchy Quickshell Bar HUD (installed to ~/.config/omarchy/plugins/)
├── plugin/                          # Symlinked to ~/.gemini/config/plugins/desktop-use/
│   ├── plugin.json
│   ├── mcp_config.json
│   ├── skills/desktop-use/SKILL.md
│   └── agents/desktop-operator.md
└── tests/                           # Hermetic pytest suite (policy, HUD, blocking approvals, perception, coords)
```

---

## 4. Running Tests & Validation

```bash
# Unit & integration tests (hermetic — never touches live desktop state)
uv run --project src/mcp_server pytest -v

# Rebuild C99 virtual pointer helper
make -C src/wl_vptr

# Rebuild MCP App single-file bundle
(cd src/ui && pnpm build)

# Validate & preview Omarchy HUD widget
omarchy plugin validate ~/.config/omarchy/plugins/edgseu.agy-desktop-status
omarchy agent look plugin ~/.config/omarchy/plugins/edgseu.agy-desktop-status --set previewVisible=true --set hasPending=true
```
