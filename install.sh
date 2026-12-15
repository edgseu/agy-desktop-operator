#!/usr/bin/env bash
# Idempotent installer for agy-desktop-operator on a stock Omarchy (Arch + Hyprland + Quickshell) system.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ID="edgseu.agy-desktop-status"
AGY_PLUGIN_LINK="${HOME}/.gemini/config/plugins/desktop-use"
OMARCHY_PLUGIN_DIR="${HOME}/.config/omarchy/plugins/${PLUGIN_ID}"
UWSM_A11Y_FILE="${HOME}/.config/uwsm/env.d/70-accessibility"
HYPR_BINDINGS_FILE="${HOME}/.config/hypr/bindings.lua"

SKIP_BAR=0
LINK_BAR=0
SKIP_BINDING=0
SKIP_A11Y=0

for arg in "$@"; do
  case "$arg" in
    --skip-bar) SKIP_BAR=1 ;;
    --link-bar) LINK_BAR=1 ;;
    --skip-binding) SKIP_BINDING=1 ;;
    --skip-a11y) SKIP_A11Y=1 ;;
    -h|--help)
      cat <<'EOF'
Usage: ./install.sh [--skip-bar] [--link-bar] [--skip-binding] [--skip-a11y]

Builds and installs agy-desktop-operator for Antigravity Desktop & CLI on Omarchy:
  1. Checks system dependencies (does NOT run sudo automatically)
  2. Compiles pure-Wayland bin/wl-vptr (C99)
  3. Sets up Python venv (--system-site-packages for gi.Atspi) via uv
  4. Builds single-file MCP App UI bundle (src/ui/dist/index.html)
  5. Symlinks launchers into ~/.local/bin/
  6. Links Antigravity plugin (~/.gemini/config/plugins/desktop-use)
  7. Installs Omarchy Quickshell bar HUD (~/.config/omarchy/plugins/edgseu.agy-desktop-status)
     (--link-bar symlinks the HUD folder directly to this repo for live dev updates)
  8. Configures UWSM accessibility env + D-Bus AT-SPI2 + Hyprland Super+Shift+Escape kill switch
EOF
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 2
      ;;
  esac
done

echo "==> [1/8] Checking required host dependencies..."
missing_cmds=()
for cmd in gcc make pkg-config wayland-scanner uv hyprctl grim wtype wl-copy wl-paste tesseract notify-send sway swaymsg; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    missing_cmds+=("$cmd")
  fi
done
if ! command -v pnpm >/dev/null 2>&1 && ! command -v npm >/dev/null 2>&1; then
  missing_cmds+=("node/npm (or pnpm)")
fi
if ! pkg-config --exists wayland-client >/dev/null 2>&1; then
  missing_cmds+=("wayland (wayland-client pkg-config)")
fi
if ! python3 -c "import gi; gi.require_version('Atspi', '2.0'); from gi.repository import Atspi" >/dev/null 2>&1; then
  missing_cmds+=("python-gobject / at-spi2-core")
fi

if (( ${#missing_cmds[@]} > 0 )); then
  echo "ERROR: Missing required dependencies: ${missing_cmds[*]}" >&2
  echo "Install on Arch / Omarchy with:" >&2
  echo "  sudo pacman -S --needed base-devel wayland wayland-protocols libxkbcommon grim wtype wl-clipboard sway tesseract tesseract-data-eng python-gobject at-spi2-core libnotify uv nodejs npm" >&2
  exit 1
fi

echo "==> [2/8] Compiling bin/wl-vptr (pure Wayland virtual pointer)..."
make -C "${ROOT}/src/wl_vptr"

echo "==> [3/8] Syncing Python MCP server environment (with system gi.Atspi access)..."
if [[ ! -d "${ROOT}/src/mcp_server/.venv" ]]; then
  uv venv --system-site-packages "${ROOT}/src/mcp_server/.venv"
elif ! grep -q "include-system-site-packages = true" "${ROOT}/src/mcp_server/.venv/pyvenv.cfg" 2>/dev/null; then
  rm -rf "${ROOT}/src/mcp_server/.venv"
  uv venv --system-site-packages "${ROOT}/src/mcp_server/.venv"
fi
uv sync --project "${ROOT}/src/mcp_server" --extra dev

echo "==> [4/8] Building Antigravity MCP App UI (single-file HTML bundle)..."
if command -v pnpm >/dev/null 2>&1; then
  (cd "${ROOT}/src/ui" && pnpm install --frozen-lockfile && pnpm build)
else
  (cd "${ROOT}/src/ui" && npm install && npm run build)
fi

echo "==> [5/8] Symlinking launchers into ~/.local/bin/..."
mkdir -p "${HOME}/.local/bin"
chmod +x "${ROOT}"/bin/agy-desktop "${ROOT}"/bin/agy-desktop-mcp "${ROOT}"/bin/agy-desktop-stop "${ROOT}"/bin/agy-desktop-resume
ln -sf "${ROOT}/bin/agy-desktop" "${HOME}/.local/bin/agy-desktop"
ln -sf "${ROOT}/bin/agy-desktop-mcp" "${HOME}/.local/bin/agy-desktop-mcp"
ln -sf "${ROOT}/bin/agy-desktop-stop" "${HOME}/.local/bin/agy-desktop-stop"
ln -sf "${ROOT}/bin/agy-desktop-resume" "${HOME}/.local/bin/agy-desktop-resume"

echo "==> [6/8] Linking Antigravity plugin (${AGY_PLUGIN_LINK})..."
mkdir -p "$(dirname "${AGY_PLUGIN_LINK}")"
ln -sfn "${ROOT}/plugin" "${AGY_PLUGIN_LINK}"

if (( SKIP_BAR == 0 )); then
  echo "==> [7/8] Installing Omarchy Quickshell bar HUD (${OMARCHY_PLUGIN_DIR})..."
  if (( LINK_BAR == 1 )); then
    mkdir -p "$(dirname "${OMARCHY_PLUGIN_DIR}")"
    rm -rf "${OMARCHY_PLUGIN_DIR}"
    ln -sfn "${ROOT}/omarchy-plugin/${PLUGIN_ID}" "${OMARCHY_PLUGIN_DIR}"
  else
    if [[ -L "${OMARCHY_PLUGIN_DIR}" ]]; then
      rm -f "${OMARCHY_PLUGIN_DIR}"
    fi
    mkdir -p "${OMARCHY_PLUGIN_DIR}/i18n"
    cp "${ROOT}/omarchy-plugin/${PLUGIN_ID}/manifest.json" "${OMARCHY_PLUGIN_DIR}/"
    cp "${ROOT}/omarchy-plugin/${PLUGIN_ID}/BarWidget.qml" "${OMARCHY_PLUGIN_DIR}/"
    cp "${ROOT}/omarchy-plugin/${PLUGIN_ID}/i18n/en.json" "${OMARCHY_PLUGIN_DIR}/i18n/"
  fi
  if command -v omarchy >/dev/null 2>&1; then
    omarchy plugin validate "${OMARCHY_PLUGIN_DIR}" || true
    if [[ -f "${HOME}/.config/omarchy/shell.json" ]] && ! grep -q "\"${PLUGIN_ID}\"" "${HOME}/.config/omarchy/shell.json"; then
      omarchy bar put "${PLUGIN_ID}" --section right || true
    fi
  fi
fi

echo "==> [8/8] Applying Omarchy accessibility & emergency-stop config..."
if (( SKIP_A11Y == 0 )); then
  mkdir -p "$(dirname "${UWSM_A11Y_FILE}")"
  cp "${ROOT}/config/uwsm/70-accessibility" "${UWSM_A11Y_FILE}"
  if command -v gsettings >/dev/null 2>&1; then
    gsettings set org.gnome.desktop.interface toolkit-accessibility true 2>/dev/null || true
  fi
  if command -v gdbus >/dev/null 2>&1; then
    gdbus call --session --dest org.a11y.Bus --object-path /org/a11y/bus \
      --method org.freedesktop.DBus.Properties.Set org.a11y.Status IsEnabled '<true>' >/dev/null 2>&1 || true
  fi
fi

if (( SKIP_BINDING == 0 )) && [[ -f "${HYPR_BINDINGS_FILE}" ]]; then
  if ! grep -q "agy-desktop-stop" "${HYPR_BINDINGS_FILE}"; then
    printf '\n' >> "${HYPR_BINDINGS_FILE}"
    cat "${ROOT}/config/hypr/bindings.snippet.lua" >> "${HYPR_BINDINGS_FILE}"
    echo "    Added Super+Shift+Escape kill switch to ${HYPR_BINDINGS_FILE}"
  else
    echo "    Kill switch binding already present in ${HYPR_BINDINGS_FILE}"
  fi
fi

cat <<'EOF'

Installation complete!

Next steps:
  1. Reload Omarchy shell so the top-bar HUD loads cleanly:
       omarchy-restart-shell
  2. Reload Hyprland bindings (if a new binding was added) or re-login once
     so Chromium/Electron apps inherit ~/.config/uwsm/env.d/70-accessibility.
  3. Restart Antigravity Desktop (and/or CLI) to discover the `desktop-use` plugin.
  4. Optional (for 1-click Background Mode "Take Over" peek window):
       sudo pacman -S --needed wayvnc tigervnc

Quick test:
  agy-desktop status
  uv run --project src/mcp_server pytest -q
EOF
