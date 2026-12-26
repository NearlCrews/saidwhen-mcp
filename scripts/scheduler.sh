#!/usr/bin/env bash
set -euo pipefail
umask 077

# An exported CDPATH would make cd print the directory it finds.
PROJECT_DIR="$(CDPATH='' cd -- "$(dirname "$0")/.." && pwd)"
# shellcheck source=scripts/private-log.sh
. "$PROJECT_DIR/scripts/private-log.sh"

usage() {
    echo "Usage: $0 {install|status|uninstall} [sync|actions]" >&2
    exit 2
}

if [ "$#" -gt 2 ]; then
    usage
fi
case "${HOME:-}" in
    /*) ;;
    *)
        echo "HOME must be an absolute path." >&2
        exit 1
        ;;
esac

# bootout returns before a running job has exited, and launchd refuses to load
# the new job while the old one is still listed. Wait for it to leave, then try
# a few times: at most 14 pauses of one second. Tests set the pause to zero.
RETRY_SECONDS="${IMSG_SCHEDULER_RETRY_SECONDS:-1}"

wait_until_unloaded() {
    local checks=0
    while [ "$checks" -lt 10 ] && launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1; do
        sleep "$RETRY_SECONDS" || true
        checks=$((checks + 1))
    done
}

load_agent() {
    local attempts=1 load_error
    until load_error=$(launchctl bootstrap "$DOMAIN" "$TARGET" 2>&1); do
        if [ "$attempts" -ge 5 ]; then
            echo "launchd did not load $LABEL after $attempts attempts: $load_error" >&2
            echo "Its plist is installed, so it loads at your next login. To load it now," >&2
            echo "run ./setup.sh $INSTALL_OPTION again in a minute." >&2
            return 1
        fi
        sleep "$RETRY_SECONDS" || true
        attempts=$((attempts + 1))
    done
}

KIND="${2:-sync}"
case "$KIND" in
    sync)
        LABEL="local.saidwhen-sync"
        RUNNER="$PROJECT_DIR/scripts/saidwhen-sync-runner.sh"
        LOG_NAME="saidwhen-sync.log"
        INSTALL_NOTE="15-minute sync, daily-due contact refresh"
        INSTALL_OPTION="--install-scheduler"
        ;;
    actions)
        LABEL="local.saidwhen-actions"
        RUNNER="$PROJECT_DIR/scripts/saidwhen-actions-runner.sh"
        LOG_NAME="saidwhen-actions.log"
        INSTALL_NOTE="hourly live action extraction; inert unless IMSG_ACTIONS_ENABLED=1"
        INSTALL_OPTION="--install-action-scheduler"
        ;;
    *)
        usage
        ;;
esac
TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
TEMPLATE="$PROJECT_DIR/launchd/$LABEL.plist.template"
DOMAIN="gui/$(id -u)"

case "${1:-status}" in
    install)
        if [ ! -f "$TEMPLATE" ]; then
            echo "LaunchAgent template not found: $TEMPLATE" >&2
            exit 1
        fi
        LOG_DIR="$(resolve_private_log_dir)"
        case "$LOG_DIR" in
            /*) ;;
            *)
                echo "IMSG_LOG_DIR must resolve to an absolute path." >&2
                exit 1
                ;;
        esac
        LOG_FILE="$LOG_DIR/$LOG_NAME"
        LOG_OLD="$LOG_FILE.old"
        reject_symlink_components "$RUNNER"
        ensure_owned_directory "$HOME/Library/LaunchAgents"
        ensure_owned_directory "$LOG_DIR"
        reject_symlink_components "$LOG_FILE"
        reject_symlink_components "$LOG_OLD"
        reject_symlink_components "$TARGET"
        if [ -e "$LOG_FILE" ] && [ ! -f "$LOG_FILE" ]; then
            echo "Refusing non-regular private scheduler log." >&2
            exit 1
        fi
        if [ -e "$LOG_OLD" ] && [ ! -f "$LOG_OLD" ]; then
            echo "Refusing non-regular rotated scheduler log." >&2
            exit 1
        fi
        if [ -e "$TARGET" ] && [ ! -f "$TARGET" ]; then
            echo "Refusing non-regular LaunchAgent target." >&2
            exit 1
        fi
        if [ ! -e "$LOG_FILE" ]; then
            # noclobber prevents following a path that appears between the
            # checks and creation; launchd then opens this pre-created inode.
            ( set -C; : > "$LOG_FILE" ) 2>/dev/null || {
                echo "Unable to create private scheduler log safely." >&2
                exit 1
            }
        fi
        chmod 600 "$LOG_FILE"
        # The runner keeps the mode a checkout gives it (0755): only its
        # owner may change what launchd runs, and a stricter mode would be
        # undone by the next update of the file.
        chmod u+x,go-w "$RUNNER"
        target_tmp=$(mktemp "$HOME/Library/LaunchAgents/.$LABEL.plist.XXXXXX")
        cleanup() {
            rm -f "$target_tmp"
        }
        trap cleanup EXIT
        cp "$TEMPLATE" "$target_tmp"
        # Replacing ProgramArguments.0 with plutil can insert a new element
        # while retaining the template value on some macOS releases. Reset
        # the array first so launchd receives exactly one executable argument.
        plutil -replace ProgramArguments -json '[]' "$target_tmp"
        plutil -insert ProgramArguments.0 \
            -string "$RUNNER" "$target_tmp"
        plutil -replace WorkingDirectory -string "$PROJECT_DIR" "$target_tmp"
        plutil -replace EnvironmentVariables.HOME -string "$HOME" "$target_tmp"
        plutil -replace EnvironmentVariables.IMSG_LOG_DIR -string "$LOG_DIR" "$target_tmp"
        plutil -replace StandardErrorPath \
            -string "$LOG_FILE" "$target_tmp"
        plutil -replace StandardOutPath \
            -string "$LOG_FILE" "$target_tmp"
        plutil -lint "$target_tmp" >/dev/null
        chmod 600 "$target_tmp"
        mv "$target_tmp" "$TARGET"
        trap - EXIT
        launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
        wait_until_unloaded
        load_agent
        echo "Installed $LABEL ($INSTALL_NOTE)."
        if [ "$KIND" = "sync" ]; then
            echo "Verify the background run (terminal Full Disk Access does not prove"
            echo "LaunchAgent access):"
            echo "  tail -n 50 \"$LOG_FILE\""
        else
            echo "The hourly job does not run at load and stays inert unless IMSG_ACTIONS_ENABLED=1."
            echo "Check status or inspect the log after the first hourly run:"
            echo "  ./setup.sh --action-scheduler-status"
            echo "  tail -n 50 \"$LOG_FILE\""
        fi
        ;;
    status)
        if ! launchctl print "$DOMAIN/$LABEL"; then
            echo "$LABEL is not loaded in $DOMAIN." >&2
            exit 1
        fi
        ;;
    uninstall)
        ensure_owned_directory "$HOME/.Trash"
        reject_symlink_components "$TARGET"
        if [ -e "$TARGET" ] && [ ! -f "$TARGET" ]; then
            echo "Refusing non-regular LaunchAgent target." >&2
            exit 1
        fi
        if [ -f "$TARGET" ]; then
            trash_target="$HOME/.Trash/$LABEL.plist.$(date +%Y%m%d-%H%M%S)"
            if [ -e "$trash_target" ] || [ -L "$trash_target" ]; then
                trash_target="$trash_target.$$"
            fi
            if [ -e "$trash_target" ] || [ -L "$trash_target" ]; then
                echo "Refusing to overwrite an existing Trash item." >&2
                exit 1
            fi
        else
            trash_target=""
        fi
        # Only unload after every filesystem destination is validated.
        launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
        if [ -n "$trash_target" ]; then
            mv "$TARGET" "$trash_target"
            echo "Uninstalled $LABEL; plist moved to $trash_target."
        else
            echo "Uninstalled $LABEL; no installed plist was present."
        fi
        ;;
    *)
        usage
        ;;
esac
