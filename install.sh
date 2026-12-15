#!/usr/bin/env bash
# Installs the `cli-conversation-sync` Antigravity Sidecar Plugin into ~/.gemini/config/plugins/
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_DIR="${HOME}/.gemini/config/plugins/cli-conversation-sync"
PY_BIN="$(command -v python3 || command -v python)"
PY_EXE="$("$PY_BIN" -c 'import os, sys; print(os.path.realpath(sys.executable))')"

mkdir -p "$PLUGIN_DIR/scripts" "$PLUGIN_DIR/sidecars/sync" "$PLUGIN_DIR/skills/cli-conversation-sync"

cp "$REPO_ROOT/plugin.json" "$PLUGIN_DIR/plugin.json"
cp "$REPO_ROOT/scripts/decode_proto_wire.py" "$PLUGIN_DIR/scripts/decode_proto_wire.py"
cp "$REPO_ROOT/scripts/cli_to_app_sync.py" "$PLUGIN_DIR/scripts/cli_to_app_sync.py"
cp "$REPO_ROOT/skills/cli-conversation-sync/SKILL.md" "$PLUGIN_DIR/skills/cli-conversation-sync/SKILL.md"

SYNC_SCRIPT="$PLUGIN_DIR/scripts/cli_to_app_sync.py"
"$PY_EXE" - "$REPO_ROOT/sidecars/sync/sidecar.json.template" "$PLUGIN_DIR/sidecars/sync/sidecar.json" "$PY_EXE" "$SYNC_SCRIPT" <<'PY'
import sys
from pathlib import Path

tmpl_path, out_path, py_exe, sync_script = sys.argv[1:5]
text = Path(tmpl_path).read_text(encoding="utf-8")
text = text.replace("__PYTHON_EXE__", py_exe).replace("__SYNC_SCRIPT__", sync_script)
Path(out_path).write_text(text, encoding="utf-8")
PY

echo "Installed plugin to: $PLUGIN_DIR"
echo "Python executable:   $PY_EXE"
echo "Next step: Open Antigravity App -> Plugins -> ensure 'cli-conversation-sync' is enabled."
