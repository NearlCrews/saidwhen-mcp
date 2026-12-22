#!/usr/bin/env bash
set -euo pipefail
umask 077

# An exported CDPATH would make cd print the directory it finds.
PROJECT_DIR="$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/private-log.sh
. "$PROJECT_DIR/scripts/private-log.sh"
prepare_private_log saidwhen-sync
require_project_entry Sync saidwhen-sync

exec "$ENTRY" "$@"
