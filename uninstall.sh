#!/usr/bin/env bash
# Cleanly removes agy-desktop-use symlinks and installed Omarchy/Antigravity plugin files.
set -euo pipefail

PURGE=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--purge]"
      echo "  --purge  Also delete ~/.local/share/agy-desktop-use and ~/.config/uwsm/env.d/70-accessibility"
      exit 0
      ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

echo "==> Removing ~/.local/bin symlinks..."
rm -f "${HOME}/.local/bin/agy-desktop" \
      "${HOME}/.local/bin/agy-desktop-mcp" \
      "${HOME}/.local/bin/agy-desktop-stop" \
      "${HOME}/.local/bin/agy-desktop-resume"

echo "==> Removing Antigravity plugin symlink..."
rm -f "${HOME}/.gemini/config/plugins/desktop-use"

echo "==> Removing Omarchy bar HUD plugin..."
rm -rf "${HOME}/.config/omarchy/plugins/edgseu.agy-desktop-status"

if (( PURGE == 1 )); then
  echo "==> Purging state, captures, audit log & UWSM accessibility env..."
  rm -rf "${HOME}/.local/share/agy-desktop-use" \
         "${XDG_RUNTIME_DIR:-/tmp}/agy-desktop-use"
  rm -f "${HOME}/.config/uwsm/env.d/70-accessibility"
fi

cat <<'EOF'

Uninstall complete.
Note: If you added the emergency-stop keybind to ~/.config/hypr/bindings.lua,
remove the `agy-desktop-stop` line manually if desired, then run `omarchy-restart-shell`.
EOF
