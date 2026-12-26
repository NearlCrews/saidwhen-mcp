#!/usr/bin/env bash
set -euo pipefail
umask 077

# An exported CDPATH would make cd print the directory it finds.
PROJECT_DIR="$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/private-log.sh
. "$PROJECT_DIR/scripts/private-log.sh"
prepare_private_log saidwhen-actions
require_project_entry Scanner saidwhen-actions

# Stay inert while actions are disabled: ``--live`` without
# IMSG_ACTIONS_ENABLED=1 is a hard error by design, and a scheduled run must
# not turn that safety gate into hourly log spam or provider calls. Only exit
# status 3 means "disabled"; a gate that cannot load the configuration (for
# example a broken virtual environment) is a failure, not a quiet skip.
gate_status=0
(cd "$PROJECT_DIR" && "$PYTHON" -c \
    'import sys; from saidwhen import config; sys.exit(0 if config.ACTIONS_ENABLED else 3)') || gate_status=$?
case "$gate_status" in
    0) ;;
    3)
        echo "IMSG_ACTIONS_ENABLED is not 1; skipping scheduled action extraction."
        exit 0
        ;;
    *)
        echo "Could not load the action configuration (exit $gate_status); not scanning." >&2
        exit 1
        ;;
esac

if [ "$#" -eq 0 ]; then
    export IMSG_SCHEDULED_RUN=1
fi
exec "$ENTRY" --live "$@"
