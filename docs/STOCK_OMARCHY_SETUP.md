# Stock Omarchy Setup & Configuration Guide

This guide documents **every package and system configuration change** required to run `agy-desktop-operator` cleanly on a stock Omarchy installation with **Antigravity Desktop** (and **Antigravity CLI**).

If you prefer automation, `./install.sh` performs all non-root steps below idempotently. This document explains every change in detail so you can inspect or apply them manually.

---

## 1. System Packages (Arch / Omarchy)

### Required Packages

```bash
sudo pacman -S --needed \
  base-devel \
  wayland wayland-protocols libxkbcommon \
  grim wtype wl-clipboard \
  sway \
  tesseract tesseract-data-eng \
  python-gobject at-spi2-core \
  libnotify \
  uv nodejs npm
```

| Package(s) | Purpose |
| :--- | :--- |
| `base-devel`, `wayland`, `wayland-protocols`, `libxkbcommon` | Compiles `bin/wl-vptr` (pure Wayland `zwlr_virtual_pointer_manager_v1` helper — no root, no `/dev/uinput`, no `ydotoold`). |
| `grim` | Per-window (`grim -T <stableId>`) and full-output screenshot capture on Hyprland & Sway. |
| `wtype`, `wl-clipboard` | Wayland virtual keyboard (`zwp_virtual_keyboard_v1`) and clipboard read/paste with preservation. |
| `sway` | On-demand `WLR_BACKENDS=headless sway` compositor for isolated Background Mode. |
| `tesseract`, `tesseract-data-eng` | Automatic OCR fallback when an app exposes sparse AT-SPI2 nodes (e.g., custom canvases). |
| `python-gobject`, `at-spi2-core` | Python `gi.Atspi 2.0` accessibility tree walker & `org.a11y.Bus` D-Bus service. |
| `libnotify` | `notify-send` for non-intrusive Omarchy system notifications (approvals, blockers, completion, STOP). |
| `uv`, `nodejs`, `npm` (or `pnpm`) | Python MCP server environment and Vite single-file MCP App UI build. |

### Optional Packages (1-Click Background Mode "Take Over")

```bash
sudo pacman -S --needed wayvnc tigervnc
```

Used **strictly on demand** when you click **Take Over** in the Omarchy HUD to solve a CAPTCHA or log in manually inside Headless Sway (`wayvnc` spawns on a private Unix socket and exits immediately when the viewer window closes — zero idle overhead).

---

## 2. Config Changes on Stock Omarchy

### 2.1 Multi-Toolkit Accessibility (`~/.config/uwsm/env.d/70-accessibility`)

Stock Omarchy starts Hyprland via UWSM (`uwsm`), which sources every file in `~/.config/uwsm/env.d/` at login. Create `~/.config/uwsm/env.d/70-accessibility` (shipped in [`config/uwsm/70-accessibility`](../config/uwsm/70-accessibility)):

```bash
# Enable full AT-SPI2 accessibility trees across all Linux GUI toolkits
# Chromium / Electron (Brave, VSCodium, Antigravity, Discord, etc.)
export ACCESSIBILITY_ENABLED=1
# Firefox / Zen / Gecko & GTK apps
export GNOME_ACCESSIBILITY=1
# Qt5 / Qt6 / QML apps (Omarchy native apps, Folio, EasyEffects, etc.)
export QT_ACCESSIBILITY=1
export QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1
```

Also enable toolkit accessibility in GSettings and on the live AT-SPI2 bus (no reboot needed for GTK/Qt/Firefox/Zen):

```bash
gsettings set org.gnome.desktop.interface toolkit-accessibility true
gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus \
  --method org.freedesktop.DBus.Properties.Set org.a11y.Status IsEnabled '<true>'
```

> **Note:** `PerceptionEngine.ensure_a11y_bus_enabled()` automatically sets `org.a11y.Status.IsEnabled = true` on the first inspect call, and `launch_app` injects all 4 env vars into every app it launches. Re-logging in once ensures already-running Chromium/Electron apps (Brave, VSCodium, Antigravity) also pick up `ACCESSIBILITY_ENABLED=1`.

### 2.2 Local Launcher Binaries on `PATH` (`~/.local/bin/`)

Stock Omarchy includes `~/.local/bin` on `PATH` via `~/.config/uwsm/env.d/10-local-bin`. Symlink the repo's launchers (all scripts use `readlink -f` to locate the repo automatically):

```bash
mkdir -p ~/.local/bin
ln -sf ~/Projects/agy-desktop-operator/bin/agy-desktop        ~/.local/bin/agy-desktop
ln -sf ~/Projects/agy-desktop-operator/bin/agy-desktop-mcp    ~/.local/bin/agy-desktop-mcp
ln -sf ~/Projects/agy-desktop-operator/bin/agy-desktop-stop   ~/.local/bin/agy-desktop-stop
ln -sf ~/Projects/agy-desktop-operator/bin/agy-desktop-resume ~/.local/bin/agy-desktop-resume
```

### 2.3 Hyprland Global Emergency-Stop Keybind (`~/.config/hypr/bindings.lua`)

Append [`config/hypr/bindings.snippet.lua`](../config/hypr/bindings.snippet.lua) to `~/.config/hypr/bindings.lua`:

```lua
-- Emergency stop for agy-desktop-operator agent (SUPER + SHIFT + ESCAPE)
o.bind("SUPER + SHIFT + ESCAPE", "Emergency stop desktop-operator agent", "agy-desktop-stop")
```

This latches `~/.local/share/agy-desktop-operator/STOP` in `<1 ms`, drops Freedom Level to `0`, aborts any pending approval/plan, releases held inputs across all live MCP servers, notifies you, and updates the Omarchy bar HUD within <50 ms.

### 2.4 Antigravity Plugin Discovery (`~/.gemini/config/plugins/desktop-use`)

Antigravity Desktop and Antigravity CLI both load local plugins from `~/.gemini/config/plugins/`:

```bash
mkdir -p ~/.gemini/config/plugins
ln -sfn ~/Projects/agy-desktop-operator/plugin ~/.gemini/config/plugins/desktop-use
```

The plugin bundle provides:
- `plugin.json` — Plugin metadata & suggested prompts
- `mcp_config.json` — Launches `agy-desktop-mcp --data-dir=${PLUGIN_DATA}`
- `skills/desktop-use/SKILL.md` — Token-lean escalation ladder, browser routing, blocking approvals & delegation rules
- `agents/desktop-operator.md` — Isolated multi-step GUI execution subagent

### 2.5 Omarchy Quickshell Top-Bar HUD (`~/.config/omarchy/plugins/edgseu.agy-desktop-status`)

Copy the Quickshell widget into Omarchy's user plugin folder, validate it, place it on the right section of the bar, and reload the shell:

```bash
mkdir -p ~/.config/omarchy/plugins/edgseu.agy-desktop-status/i18n
cp ~/Projects/agy-desktop-operator/omarchy-plugin/edgseu.agy-desktop-status/manifest.json \
   ~/Projects/agy-desktop-operator/omarchy-plugin/edgseu.agy-desktop-status/BarWidget.qml \
   ~/.config/omarchy/plugins/edgseu.agy-desktop-status/
cp ~/Projects/agy-desktop-operator/omarchy-plugin/edgseu.agy-desktop-status/i18n/en.json \
   ~/.config/omarchy/plugins/edgseu.agy-desktop-status/i18n/

omarchy plugin validate ~/.config/omarchy/plugins/edgseu.agy-desktop-status
omarchy bar put edgseu.agy-desktop-status --section right
omarchy-restart-shell
```

*(Developers can also run `./install.sh --link-bar` to symlink the HUD directory directly to this repo.)*

This adds `"id": "edgseu.agy-desktop-status"` to `~/.config/omarchy/shell.json` under `bar.layout.right`. When idle, the widget collapses to `0 px` width with zero active timers.

---

## 3. Building From Source Manually

If you don't run `./install.sh`:

```bash
# 1. Pure Wayland virtual pointer binary
make -C src/wl_vptr

# 2. Python MCP server venv (MUST include system site-packages for gi.Atspi!)
uv venv --system-site-packages src/mcp_server/.venv
uv sync --project src/mcp_server --extra dev

# 3. Single-file Antigravity MCP App UI bundle (< 1 MiB)
(cd src/ui && pnpm install --frozen-lockfile && pnpm build)
```

---

## 4. Verification Checklist

Run these checks after installation and restarting Antigravity Desktop + `omarchy-restart-shell`:

```bash
# 1. All hermetic tests pass
uv run --project src/mcp_server pytest -v

# 2. CLI resolves cleanly via ~/.local/bin
agy-desktop status

# 3. Quickshell IPC target is registered on the live bar
omarchy-shell agyDesktop sync

# 4. AT-SPI2 is accessible inside the MCP server's venv
src/mcp_server/.venv/bin/python -c "import gi; gi.require_version('Atspi','2.0'); from gi.repository import Atspi; print('AT-SPI2 apps:', Atspi.get_desktop(0).get_child_count())"

# 5. wl-vptr binary built cleanly
./bin/wl-vptr --help
```

In **Antigravity Desktop**, ask:
> *"Open the Desktop Control panel and list my open windows."*

You should see:
1. The **Desktop Control** MCP App card render inline / in the side pane.
2. The **Omarchy top-bar pill** (`L1`) appear immediately on the right side of the bar (and disappear automatically ~20–30s after activity stops).

---

## 5. Troubleshooting

| Symptom | Fix |
| :--- | :--- |
| **`ModuleNotFoundError: No module named 'gi'`** | Ensure `python-gobject` is installed and recreate the venv with `--system-site-packages`: `rm -rf src/mcp_server/.venv && uv venv --system-site-packages src/mcp_server/.venv && uv sync --project src/mcp_server --extra dev`. |
| **Top-bar HUD doesn't appear after upgrading QML** | Run `omarchy-restart-shell` (Qt 6 QML caches component URLs across hot reloads). Verify `omarchy-shell agyDesktop sync` exits `0`. |
| **Chromium/Brave/Electron returns 0 AT-SPI2 elements** | Ensure `~/.config/uwsm/env.d/70-accessibility` exists and re-login once (or launch the browser via `launch_app`). Until then, `capture_window` falls back to Tesseract OCR automatically. |
| **Hyprland `dispatch` fails on Hyprland `< 0.57` or `>= 0.57`** | `HyprlandBackend._dispatch` tries Lua `hl.dsp.*` syntax first (Hyprland `0.57+` on Omarchy) and falls back to legacy `hyprctl dispatch` automatically. |
| **Antigravity doesn't see `desktop-use` tools** | Verify `~/.gemini/config/plugins/desktop-use` symlinks to `<repo>/plugin`, `which agy-desktop-mcp` resolves to `~/.local/bin/agy-desktop-mcp`, and restart Antigravity Desktop. |
