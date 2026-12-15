#!/usr/bin/env bash
# Cleanly removes agy-desktop-operator symlinks and installed Omarchy/Antigravity plugin files.
set -euo pipefail

PLUGIN_ID="edgseu.agy-desktop-status"
SHELL_JSON="${HOME}/.config/omarchy/shell.json"

PURGE=0
for arg in "$@"; do
  case "$arg" in
    --purge) PURGE=1 ;;
    -h|--help)
      echo "Usage: ./uninstall.sh [--purge]"
      echo "  --purge  Also delete ~/.local/share/agy-desktop-operator and ~/.config/uwsm/env.d/70-accessibility"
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

echo "==> Removing Omarchy bar HUD plugin & shell.json bar entry..."
if command -v omarchy >/dev/null 2>&1; then
  omarchy bar remove "${PLUGIN_ID}" >/dev/null 2>&1 || true
fi
if [[ -f "${SHELL_JSON}" ]] && grep -q "\"${PLUGIN_ID}\"" "${SHELL_JSON}" 2>/dev/null; then
  python3 - "${SHELL_JSON}" "${PLUGIN_ID}" <<'PY' || true
import json, pathlib, sys
p = pathlib.Path(sys.argv[1])
pid = sys.argv[2]
data = json.loads(p.read_text(encoding="utf-8"))
def strip_id(obj):
    if isinstance(obj, list):
        return [strip_id(x) for x in obj if x != pid and not (isinstance(x, dict) and x.get("id") == pid)]
    if isinstance(obj, dict):
        return {k: strip_id(v) for k, v in obj.items()}
    return obj
cleaned = strip_id(data)
if cleaned != data:
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cleaned, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)
PY
fi
rm -rf "${HOME}/.config/omarchy/plugins/${PLUGIN_ID}"

if (( PURGE == 1 )); then
  echo "==> Purging state, captures, audit log & UWSM accessibility env..."
  rm -rf "${HOME}/.local/share/agy-desktop-operator" \
         "${XDG_RUNTIME_DIR:-/tmp}/agy-desktop-operator" \
         "${HOME}/.local/share/agy-desktop-use" \
         "${XDG_RUNTIME_DIR:-/tmp}/agy-desktop-use"
  rm -f "${HOME}/.config/uwsm/env.d/70-accessibility"
fi

cat <<'EOF'

Uninstall complete.
Note: If you added the emergency-stop keybind to ~/.config/hypr/bindings.lua,
remove the `agy-desktop-stop` line manually if desired, then run `omarchy-restart-shell`.
EOF
