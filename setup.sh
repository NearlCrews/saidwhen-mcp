#!/usr/bin/env bash
# Setup for SaidWhen: creates the project-local .venv, installs
# dependencies, hardens permissions, and prints an MCP host registration
# entry.

set -euo pipefail
umask 077

# An exported CDPATH would make cd print the directory it finds.
SCRIPT_DIR="$(CDPATH='' cd -- "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

POSTINSTALL_MODE=1
SCHEDULER_ACTION=""
SCHEDULER_KIND="sync"
INSTALL_DEV=0

usage() {
    cat <<'USAGE'
Usage: ./setup.sh [options]
  --dev                       install test/lint dependencies too
  --[no-]postinstall-snippet  show or hide MCP host registration help
  --install-scheduler         install/update the sync LaunchAgent after setup
  --scheduler-status          show sync LaunchAgent status and exit
  --uninstall-scheduler       unload the sync LaunchAgent, move plist to Trash
  --install-action-scheduler  install/update the hourly action-scanner agent
  --action-scheduler-status   show action-scanner LaunchAgent status and exit
  --uninstall-action-scheduler
                              unload the action-scanner LaunchAgent, move plist to Trash
  -h, --help                  show this help
USAGE
}

set_scheduler_action() {
    if [ -n "$SCHEDULER_ACTION" ] \
        && { [ "$SCHEDULER_ACTION" != "$1" ] || [ "$SCHEDULER_KIND" != "$2" ]; }; then
        echo "Error: scheduler actions are mutually exclusive." >&2
        exit 2
    fi
    SCHEDULER_ACTION="$1"
    SCHEDULER_KIND="$2"
}

for arg in "$@"; do
    case "$arg" in
        --dev) INSTALL_DEV=1 ;;
        --no-postinstall-snippet) POSTINSTALL_MODE=0 ;;
        --postinstall-snippet) POSTINSTALL_MODE=1 ;;
        --install-scheduler) set_scheduler_action install sync ;;
        --scheduler-status) set_scheduler_action status sync ;;
        --uninstall-scheduler) set_scheduler_action uninstall sync ;;
        --install-action-scheduler) set_scheduler_action install actions ;;
        --action-scheduler-status) set_scheduler_action status actions ;;
        --uninstall-action-scheduler) set_scheduler_action uninstall actions ;;
        -h|--help) usage; exit 0 ;;
        *) echo "Error: unknown option: $arg" >&2; usage >&2; exit 2 ;;
    esac
done

if [ "$SCHEDULER_ACTION" = "status" ] || [ "$SCHEDULER_ACTION" = "uninstall" ]; then
    exec "$SCRIPT_DIR/scripts/scheduler.sh" "$SCHEDULER_ACTION" "$SCHEDULER_KIND"
fi

# ---------------------------------------------------------------------------
# Find a supported Python 3.11-3.15, preferring Homebrew's current default.
# ---------------------------------------------------------------------------

# Print "MAJOR.MINOR" for an interpreter; fail if it cannot run.
python_minor_version() {
    "$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null
}

python_is_supported() {
    case "$(python_minor_version "$1")" in
        3.11 | 3.12 | 3.13 | 3.14 | 3.15) return 0 ;;
        *) return 1 ;;
    esac
}

find_python() {
    local brew_prefix cmd
    if command -v brew >/dev/null 2>&1; then
        brew_prefix="$(brew --prefix python 2>/dev/null || true)"
        if [ -n "$brew_prefix" ] && [ -x "$brew_prefix/bin/python3" ] \
            && python_is_supported "$brew_prefix/bin/python3"; then
            echo "$brew_prefix/bin/python3"
            return 0
        fi
    fi
    # Homebrew is missing, or its default Python is outside the supported
    # range (for example a release newer than the pinned wheels cover).
    for cmd in python3.15 python3.14 python3.13 python3.12 python3.11 python3; do
        if command -v "$cmd" >/dev/null 2>&1 && python_is_supported "$cmd"; then
            command -v "$cmd"
            return 0
        fi
    done
    return 1
}

PYTHON=$(find_python || true)
if [ -z "$PYTHON" ]; then
    echo "ERROR: Python 3.11-3.15 is required but not found." >&2
    echo "Install Homebrew from https://brew.sh, then run: brew install python@3.15" >&2
    exit 1
fi

echo "Using Python: $PYTHON ($("$PYTHON" --version))"

# ---------------------------------------------------------------------------
# Virtual environment
# ---------------------------------------------------------------------------

# The LaunchAgent runners and the MCP host registration both expect the
# project-local .venv.
VENV="$SCRIPT_DIR/.venv"

if [ -L "$VENV" ]; then
    echo "Error: refusing symlinked virtual environment: $VENV" >&2
    exit 1
elif [ -e "$VENV" ] && [ ! -d "$VENV" ]; then
    echo "Error: refusing non-directory virtual environment path: $VENV" >&2
    exit 1
fi
if [ ! -d "$VENV" ]; then
    echo "Creating virtual environment at $VENV..."
    "$PYTHON" -m venv "$VENV"
else
    echo "Virtual environment already exists at $VENV."
fi

VENV_PY="$VENV/bin/python"
if [ ! -x "$VENV_PY" ]; then
    echo "Error: $VENV exists but does not contain an executable Python." >&2
    echo "Move the incomplete environment aside, then rerun setup." >&2
    exit 1
fi
if ! python_is_supported "$VENV_PY"; then
    echo "Error: existing .venv does not run a supported Python (3.11-3.15)." >&2
    echo "Move $VENV aside and rerun setup to recreate it with $PYTHON." >&2
    exit 1
fi
VENV_VERSION="$(python_minor_version "$VENV_PY")"
if [ "$VENV_VERSION" != "$(python_minor_version "$PYTHON")" ]; then
    # A working, supported environment keeps serving the scheduler and MCP
    # registration; recreating it is the operator's choice, not a hard stop.
    echo "Note: .venv uses Python $VENV_VERSION; $PYTHON is $("$PYTHON" --version)."
    echo "      To switch, move $VENV aside and rerun setup."
fi

# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

echo "Installing dependencies..."
REQ_FILE="requirements.txt"
if [ "$INSTALL_DEV" = "1" ]; then
    REQ_FILE="requirements-dev.txt"
fi
if [ ! -f "$REQ_FILE" ]; then
    echo "Error: $REQ_FILE missing from $SCRIPT_DIR — repo checkout is incomplete." >&2
    exit 1
fi
"$VENV_PY" -m pip install --upgrade pip -q
"$VENV_PY" -m pip install \
    --upgrade --upgrade-strategy eager -r "$REQ_FILE" -q
# Install the project itself in place: this puts the saidwhen-* commands in
# .venv/bin and keeps them running the code in this checkout. The pinned
# requirement files above stay the only source of dependency versions.
"$VENV_PY" -m pip install --no-deps -e . -q

echo "Dependencies installed."

# ---------------------------------------------------------------------------
# Pre-validate any existing .env before importing saidwhen.config
# ---------------------------------------------------------------------------
# config.py ignores a .env whose permissions are looser than 0600, which would
# fall back to the default IMSG_DATA_DIR if we resolved DATA_DIR_PATH first.
EXISTING_DOTENV_HARDENED=0
if [ -L .env ]; then
    echo "Error: refusing symlinked .env; use an owner-only regular file." >&2
    exit 1
elif [ -e .env ] && [ ! -f .env ]; then
    echo "Error: refusing non-regular .env; move it aside and rerun setup." >&2
    exit 1
elif [ -f .env ]; then
    chmod 600 .env
    EXISTING_DOTENV_HARDENED=1
fi

# ---------------------------------------------------------------------------
# Data directories — owner-only, excluded from Time Machine & cloud backup
# ---------------------------------------------------------------------------

# config.py is the single source of truth for the location: an explicit
# IMSG_DATA_DIR, else ~/Library/Application Support/saidwhen.
DATA_DIR_PATH="$("$VENV_PY" -c 'from saidwhen import config; print(config.DATA_DIR)')"
case "$DATA_DIR_PATH" in
    /*) ;;
    *) echo "Error: could not resolve the data directory." >&2; exit 1 ;;
esac
# shellcheck source=scripts/private-log.sh
. "$SCRIPT_DIR/scripts/private-log.sh"
# Called bare, not inside "if": a tested call would switch off errexit within
# the function and let it create the directory after a failed symlink check.
ensure_owned_directory "$DATA_DIR_PATH"
# The vector store is not created here. saidwhen-sync creates it on the first
# opt-in semantic run; an empty folder would make a local-only install look
# like it holds vectors to maintain. An existing store is only re-hardened.
if [ -L "$DATA_DIR_PATH/lancedb" ]; then
    echo "Error: refusing symlinked private data directory." >&2
    exit 1
elif [ -d "$DATA_DIR_PATH/lancedb" ]; then
    chmod 700 "$DATA_DIR_PATH/lancedb"
fi

# Exclude from Time Machine (and honored by some cloud-backup tools).
if command -v tmutil >/dev/null 2>&1; then
    tmutil addexclusion "$DATA_DIR_PATH" 2>/dev/null || true
fi
if command -v xattr >/dev/null 2>&1; then
    # Heuristic backup-exclude xattr used by Dropbox, etc.
    xattr -w com.apple.metadata:com_apple_backup_excludeItem \
        com.apple.backupd "$DATA_DIR_PATH" 2>/dev/null || true
fi
echo "Data directory: $DATA_DIR_PATH"
echo "Backup exclusion was requested where macOS tools support it; verify your backup policy."

# ---------------------------------------------------------------------------
# .env template
# ---------------------------------------------------------------------------

if [ "$EXISTING_DOTENV_HARDENED" = "1" ]; then
    echo ".env already exists (rechecked 0600)."
elif [ ! -f .env ]; then
    if [ -L .env.example ] || [ ! -f .env.example ]; then
        echo "Error: .env.example must be a regular non-symlink file." >&2
        exit 1
    fi
    cp .env.example .env
    chmod 600 .env
    echo "Created .env from .env.example (0600); semantic indexing remains off."
fi

# ---------------------------------------------------------------------------
# Full Disk Access probe — the #1 support issue
# ---------------------------------------------------------------------------

CHAT_DB_CONFIGURED=$("$VENV_PY" -c 'from saidwhen import config; print(config.CHAT_DB)')
if [ -f "$CHAT_DB_CONFIGURED" ]; then
    if "$VENV_PY" - "$CHAT_DB_CONFIGURED" 2>/dev/null <<'PY'
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

uri = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
try:
    # sqlite3's own context manager only ends a transaction; close explicitly.
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("SELECT 1 FROM message LIMIT 1").fetchone()
except sqlite3.OperationalError:
    raise SystemExit(2)
PY
    then
        echo "Full Disk Access: OK (can read chat.db)."
    else
        cat <<EOM

WARNING: Cannot read the configured Messages database — Full Disk Access may
not be granted to this process.
    System Settings → Privacy & Security → Full Disk Access
    Add your terminal app (Terminal.app, iTerm2, or equivalent), quit and
    reopen it, then re-run this script. A LaunchAgent may separately require
    access for the virtual-environment Python executable.
EOM
    fi
else
    echo "Note: the configured Messages database is not present."
fi

# ---------------------------------------------------------------------------
# Verify imports
# ---------------------------------------------------------------------------

echo "Verifying imports..."
"$VENV_PY" -c "
import importlib.util

import dotenv, google.auth, google_auth_httplib2, google_auth_oauthlib, httpx2
import googleapiclient, httplib2, mcp, openai, phonenumbers, pyarrow, pydantic

if importlib.util.find_spec('lancedb') is None:
    print('  lancedb unavailable (local SQLite FTS remains supported)')
else:
    import lancedb
    print(f'  lancedb {lancedb.__version__}')
print(f'  pyarrow {pyarrow.__version__}')
print(f'  openai  {openai.__version__}')
print(f'  httpx2  {httpx2.__version__}')
print('  mcp     OK')
print(f'  pydantic {pydantic.__version__}')
print('  dotenv  OK')
print('  Google API stack OK')
print('All direct runtime imports verified.')
"
"$VENV_PY" -m pip check

echo ""
echo "Setup complete! Next steps:"
echo "  1. Grant Full Disk Access if not already (see warning above)"
echo "  2. Run: \"$VENV/bin/saidwhen-sync\""
echo "  3. Search locally: \"$VENV/bin/saidwhen-search\" \"your query\" --mode local"

# ---------------------------------------------------------------------------
# MCP host registration
# ---------------------------------------------------------------------------

if [ "$POSTINSTALL_MODE" = "1" ]; then
    echo ""
    echo "----- MCP host registration -----"
    echo "Add this stdio server entry to your MCP host's configuration:"
    echo ""
    # Python writes the JSON so a path containing quotes or backslashes stays
    # valid; the paths are passed as arguments, never interpolated into code.
    "$VENV_PY" -c 'import json, sys
entry = {
    "command": sys.argv[1],
    "env": {"IMSG_ENABLE_SEMANTIC_INDEX": "0"},
}
print(json.dumps({"mcpServers": {"saidwhen": entry}}, indent=2))' \
        "$VENV/bin/saidwhen-mcp"
    cat <<SNIPPET

Hosts that do not show MCP server instructions to the model can also load the
agent skill in $SCRIPT_DIR/skills (see README.md).

Smoke-test the server (lists registered tools without starting stdio):
  "$VENV_PY" -c "import asyncio; from saidwhen.mcp_server import mcp; \\
    print(sorted(t.name for t in asyncio.run(mcp.list_tools())))"
SNIPPET
fi

if [ -n "$SCHEDULER_ACTION" ]; then
    "$SCRIPT_DIR/scripts/scheduler.sh" "$SCHEDULER_ACTION" "$SCHEDULER_KIND"
fi
