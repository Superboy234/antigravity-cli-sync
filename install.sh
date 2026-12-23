#!/usr/bin/env bash
# Installs the `cli-conversation-sync` Antigravity Sidecar Plugin into ~/.gemini/config/plugins/
# Pass --plugin-dir <path> (or set AGY_SYNC_PLUGIN_DIR) to install into another directory instead.
# The sidecars run with the first usable Python 3.9+ among `python3`, `python` and `py -3` on PATH.
set -euo pipefail

PY_MIN_MAJOR=3
PY_MIN_MINOR=9
CR=$'\r'
LF=$'\n'

usage() {
  cat <<'USAGE'
Usage: ./install.sh [--plugin-dir <path>]

Installs the cli-conversation-sync Antigravity Sidecar Plugin.

  --plugin-dir <path>  Install into <path> instead of the default
                       ~/.gemini/config/plugins/cli-conversation-sync
                       (the AGY_SYNC_PLUGIN_DIR environment variable does the same).
  -h, --help           Show this help and exit.
USAGE
}

usage_error() {
  printf 'install.sh: %s\n' "$1" >&2
  usage >&2
  exit 2
}

die() {
  printf 'install.sh: %s\n' "$1" >&2
  exit 1
}

PLUGIN_DIR="${AGY_SYNC_PLUGIN_DIR:-}"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --plugin-dir)
      if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        usage_error "--plugin-dir requires a non-empty path"
      fi
      PLUGIN_DIR="$2"
      shift 2
      ;;
    --plugin-dir=*)
      PLUGIN_DIR="${1#--plugin-dir=}"
      if [ -z "$PLUGIN_DIR" ]; then
        usage_error "--plugin-dir requires a non-empty path"
      fi
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      usage_error "unknown argument: $1"
      ;;
  esac
done

REPO_ROOT="$(CDPATH="" cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [ -z "$PLUGIN_DIR" ]; then
  PLUGIN_DIR="${HOME}/.gemini/config/plugins/cli-conversation-sync"
fi
# The rendered sidecar.json needs absolute script paths.
case "$PLUGIN_DIR" in
  /*|[A-Za-z]:[\\/]*) ;;
  *) PLUGIN_DIR="$PWD/$PLUGIN_DIR" ;;
esac

# Every file that is copied as is, relative to both the repository and the plugin directory.
PAYLOAD=(
  scripts/decode_proto_wire.py
  scripts/cli_to_app_sync.py
  scripts/settings_ui.py
  scripts/settings_modal_bridge.py
  ui/index.html
  ui/app.js
  ui/styles.css
  ui/preload_fallback.js
  ui/settings_modal_injector.js
  assets/logo.svg
  skills/cli-conversation-sync/SKILL.md
  plugin.json
)
SYNC_TEMPLATE=sidecars/sync/sidecar.json.template
SETTINGS_TEMPLATE=sidecars/settings/sidecar.json.template

# Everything that can be refused is refused here, before the target is touched.
MISSING=""
for rel in "${PAYLOAD[@]}" "$SYNC_TEMPLATE" "$SETTINGS_TEMPLATE"; do
  [ -f "$REPO_ROOT/$rel" ] || MISSING="${MISSING}${LF}  ${rel}"
done
if [ -n "$MISSING" ]; then
  die "nothing was installed: the source tree is incomplete. Missing in ${REPO_ROOT}:${MISSING}"
fi
if [ "$REPO_ROOT" -ef "$PLUGIN_DIR" ]; then
  die "nothing was installed: the target is the source directory itself (${PLUGIN_DIR}). Choose another --plugin-dir."
fi

PY_CMD=()
PY_REJECTED=""

# check_python <command> [args...]
# Sets PY_CMD and returns 0 when the command runs a Python that is new enough;
# otherwise notes the reason in PY_REJECTED and returns 1.
check_python() {
  local label="$*" version major rest minor
  if ! command -v "$1" >/dev/null 2>&1; then
    PY_REJECTED="${PY_REJECTED}  ${label}: not found${LF}"
    return 1
  fi
  if ! version="$("$@" -c 'import sys; print(".".join(map(str, sys.version_info[:3])))' 2>/dev/null)"; then
    PY_REJECTED="${PY_REJECTED}  ${label}: could not be run (a stub that only offers to install Python?)${LF}"
    return 1
  fi
  version="${version%%"$LF"*}"
  version="${version%%"$CR"*}"
  case "$version" in
    *[!0-9.]*|.*|*.|*..*|"")
      PY_REJECTED="${PY_REJECTED}  ${label}: did not answer like a Python interpreter${LF}"
      return 1
      ;;
    *.*) ;;
    *)
      PY_REJECTED="${PY_REJECTED}  ${label}: did not answer like a Python interpreter${LF}"
      return 1
      ;;
  esac
  major="${version%%.*}"
  rest="${version#*.}"
  minor="${rest%%.*}"
  if [ "$major" -lt "$PY_MIN_MAJOR" ] || { [ "$major" -eq "$PY_MIN_MAJOR" ] && [ "$minor" -lt "$PY_MIN_MINOR" ]; }; then
    PY_REJECTED="${PY_REJECTED}  ${label}: is Python ${version}, but Python ${PY_MIN_MAJOR}.${PY_MIN_MINOR} or newer is required${LF}"
    return 1
  fi
  PY_CMD=("$@")
  return 0
}

check_python python3 || check_python python || check_python py -3 \
  || die "no usable Python ${PY_MIN_MAJOR}.${PY_MIN_MINOR}+ interpreter was found. Install Python ${PY_MIN_MAJOR}.${PY_MIN_MINOR} or newer and make sure it is on PATH.${LF}${PY_REJECTED%"$LF"}"

# The real interpreter behind the command (not a launcher, alias or shim) is what sidecar.json starts.
# It is written as raw filesystem bytes: no text-mode CR, no dependency on the stdout encoding.
PY_EXE="$("${PY_CMD[@]}" -c 'import os, sys; sys.stdout.buffer.write(os.fsencode(os.path.realpath(sys.executable)))')" \
  || die "could not determine the interpreter path of: ${PY_CMD[*]}"
if [ -z "$PY_EXE" ] || [ ! -f "$PY_EXE" ]; then
  die "${PY_CMD[*]} reported an interpreter path that does not exist: ${PY_EXE}"
fi

# Git Bash rewrites arguments that look like POSIX paths before a Windows program sees them, and gets
# paths containing e.g. ";" wrong. Hand Python exact native paths and switch that rewriting off.
native_path() {
  if command -v cygpath >/dev/null 2>&1; then
    cygpath -am -- "$1"
  else
    printf '%s\n' "$1"
  fi
}

SYNC_SIDECAR=sidecars/sync/sidecar.json
SETTINGS_SIDECAR=sidecars/settings/sidecar.json
SYNC_SCRIPT="$PLUGIN_DIR/scripts/cli_to_app_sync.py"
SETTINGS_SCRIPT="$PLUGIN_DIR/scripts/settings_ui.py"

# plugin.json comes last: on a first install the App must not find a plugin whose files are still missing.
INSTALL_FILES=()
for rel in "${PAYLOAD[@]}"; do
  [ "$rel" = plugin.json ] || INSTALL_FILES+=("$rel")
done
INSTALL_FILES+=("$SYNC_SIDECAR" "$SETTINGS_SIDECAR" plugin.json)

# All files are prepared in a staging directory first and then moved into place one by one. The staging
# directory lives inside the target, so that every move is a rename on one filesystem and the App, which
# looks at the direct children of its plugins directory, never sees it as a plugin of its own.
STAGE_DIR="$PLUGIN_DIR/.install-tmp-$$-$RANDOM"
CREATED_DIRS=()
SWAPPING=0
INSTALLED=0

# Creates a directory and its missing parents and remembers them for a rollback.
make_dir() {
  [ -d "$1" ] && return 0
  local parent
  parent="$(dirname -- "$1")"
  [ "$parent" != "$1" ] || die "cannot create directory: $1"
  make_dir "$parent"
  mkdir -- "$1" || die "cannot create directory: $1"
  CREATED_DIRS+=("$1")
}

# Runs on every exit. Unless the install completed, puts the target back into its previous state.
finish() {
  local status=$? failed="" rel i
  trap - EXIT
  trap '' HUP INT TERM
  set +e
  if [ "$SWAPPING" -eq 1 ] && [ "$INSTALLED" -eq 0 ]; then
    for rel in "${INSTALL_FILES[@]}"; do
      # Still staged means that this file was never swapped.
      [ -e "$STAGE_DIR/new/$rel" ] && continue
      if [ -e "$STAGE_DIR/old/$rel" ]; then
        mv -f -- "$STAGE_DIR/old/$rel" "$PLUGIN_DIR/$rel" || failed="${failed}${LF}  ${rel}"
      else
        rm -f -- "$PLUGIN_DIR/$rel" || failed="${failed}${LF}  ${rel}"
      fi
    done
  fi
  if [ -n "$failed" ]; then
    printf 'install.sh: the previous install could not be restored completely. The old files are kept in %s:%s\n' \
      "$STAGE_DIR/old" "$failed" >&2
  else
    rm -rf -- "$STAGE_DIR" || printf 'install.sh: could not remove the temporary directory %s\n' "$STAGE_DIR" >&2
    if [ "$INSTALLED" -eq 0 ]; then
      i=${#CREATED_DIRS[@]}
      while [ "$i" -gt 0 ]; do
        i=$((i - 1))
        rmdir -- "${CREATED_DIRS[$i]}" 2>/dev/null
      done
    fi
  fi
  exit "$status"
}
trap finish EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

for rel in "${INSTALL_FILES[@]}"; do
  staged="$STAGE_DIR/new/$rel"
  backup="$STAGE_DIR/old/$rel"
  make_dir "${staged%/*}"
  make_dir "${backup%/*}"
done
for rel in "${PAYLOAD[@]}"; do
  cp -- "$REPO_ROOT/$rel" "$STAGE_DIR/new/$rel"
done

MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*' "$PY_EXE" - \
  "$(native_path "$REPO_ROOT/$SYNC_TEMPLATE")" \
  "$(native_path "$STAGE_DIR/new/$SYNC_SIDECAR")" \
  "$(native_path "$REPO_ROOT/$SETTINGS_TEMPLATE")" \
  "$(native_path "$STAGE_DIR/new/$SETTINGS_SIDECAR")" \
  "$PY_EXE" \
  "$(native_path "$SYNC_SCRIPT")" \
  "$(native_path "$SETTINGS_SCRIPT")" <<'PY'
import json
import os
import sys
from pathlib import Path

sync_tmpl, sync_out, set_tmpl, set_out, py_exe, sync_script, settings_script = sys.argv[1:8]
# Native separators and no "." / ".." segments, whatever form the plugin dir was given in.
sync_script = os.path.abspath(sync_script)
settings_script = os.path.abspath(settings_script)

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

for rel in "${INSTALL_FILES[@]}"; do
  target="$PLUGIN_DIR/$rel"
  if [ -d "$target" ]; then
    die "a directory is in the way of a plugin file: $target"
  fi
  make_dir "${target%/*}"
  if [ -e "$target" ]; then
    cp -p -- "$target" "$STAGE_DIR/old/$rel"
  fi
done

SWAPPING=1
for rel in "${INSTALL_FILES[@]}"; do
  mv -f -- "$STAGE_DIR/new/$rel" "$PLUGIN_DIR/$rel"
done
INSTALLED=1

echo "Installed plugin to: $PLUGIN_DIR"
echo "Python executable:   $PY_EXE"
echo "Sidecars installed:  sync (background watcher), settings (native Settings Web UI)"
echo "Settings UI (App):   sidecar://cli-conversation-sync/settings/"
echo "Settings UI (Web):   python3 \"$SETTINGS_SCRIPT\" --open"
echo "Next step: Open Antigravity App -> Plugins -> ensure 'cli-conversation-sync' (both sync & settings sidecars) is enabled."
