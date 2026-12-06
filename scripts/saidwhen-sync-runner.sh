#!/usr/bin/env bash
set -euo pipefail
umask 077

PROJECT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/private-log.sh
. "$PROJECT_DIR/scripts/private-log.sh"
prepare_private_log saidwhen-sync
require_project_entry Sync saidwhen-sync

exec "$ENTRY" "$@"
