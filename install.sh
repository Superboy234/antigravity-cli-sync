#!/usr/bin/env bash
# Installs the `cli-conversation-sync` Antigravity Sidecar Plugin into ~/.gemini/config/plugins/
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="${HOME}/.gemini/config/plugins/cli-conversation-sync"
PY_BIN="$(command -v python3 || command -v python)"
PY_EXE="$("$PY_BIN" -c 'import os, sys; print(os.path.realpath(sys.executable))')"

mkdir -p \
  "$PLUGIN_DIR/assets" \
  "$PLUGIN_DIR/scripts" \
  "$PLUGIN_DIR/ui" \
  "$PLUGIN_DIR/sidecars/sync" \
  "$PLUGIN_DIR/sidecars/settings" \
  "$PLUGIN_DIR/skills/cli-conversation-sync"

cp "$REPO_ROOT/plugin.json" "$PLUGIN_DIR/plugin.json"
cp "$REPO_ROOT/assets/logo.svg" "$PLUGIN_DIR/assets/logo.svg"
cp "$REPO_ROOT/scripts/decode_proto_wire.py" "$PLUGIN_DIR/scripts/decode_proto_wire.py"
cp "$REPO_ROOT/scripts/cli_to_app_sync.py" "$PLUGIN_DIR/scripts/cli_to_app_sync.py"
cp "$REPO_ROOT/scripts/settings_ui.py" "$PLUGIN_DIR/scripts/settings_ui.py"
cp "$REPO_ROOT/scripts/settings_modal_bridge.py" "$PLUGIN_DIR/scripts/settings_modal_bridge.py"
cp "$REPO_ROOT/skills/cli-conversation-sync/SKILL.md" "$PLUGIN_DIR/skills/cli-conversation-sync/SKILL.md"

for ui_file in index.html app.js styles.css preload_fallback.js settings_modal_injector.js; do
  cp "$REPO_ROOT/ui/$ui_file" "$PLUGIN_DIR/ui/$ui_file"
done

SYNC_SCRIPT="$PLUGIN_DIR/scripts/cli_to_app_sync.py"
SETTINGS_SCRIPT="$PLUGIN_DIR/scripts/settings_ui.py"

"$PY_EXE" - \
  "$REPO_ROOT/sidecars/sync/sidecar.json.template" \
  "$PLUGIN_DIR/sidecars/sync/sidecar.json" \
  "$REPO_ROOT/sidecars/settings/sidecar.json.template" \
  "$PLUGIN_DIR/sidecars/settings/sidecar.json" \
  "$PY_EXE" \
  "$SYNC_SCRIPT" \
  "$SETTINGS_SCRIPT" <<'PY'
import json
import sys
from pathlib import Path

sync_tmpl, sync_out, set_tmpl, set_out, py_exe, sync_script, settings_script = sys.argv[1:8]

def render(tmpl_path: str, out_path: str, mapping: dict[str, str]) -> None:
    text = Path(tmpl_path).read_text(encoding="utf-8")
    for k, v in mapping.items():
        escaped = json.dumps(v)[1:-1]
        text = text.replace(k, escaped)
    json.loads(text)
    Path(out_path).write_text(text, encoding="utf-8")

render(sync_tmpl, sync_out, {"__PYTHON_EXE__": py_exe, "__SYNC_SCRIPT__": sync_script})
render(set_tmpl, set_out, {"__PYTHON_EXE__": py_exe, "__SETTINGS_UI_SCRIPT__": settings_script})
PY

echo "Installed plugin to: $PLUGIN_DIR"
echo "Python executable:   $PY_EXE"
echo "Sidecars installed:  sync (background watcher), settings (native Settings Web UI)"
echo "Settings UI (App):   sidecar://cli-conversation-sync/settings/"
echo "Settings UI (Web):   python3 \"$SETTINGS_SCRIPT\" --open"
echo "Next step: Open Antigravity App -> Plugins -> ensure 'cli-conversation-sync' (both sync & settings sidecars) is enabled."
