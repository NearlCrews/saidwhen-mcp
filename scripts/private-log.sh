# shellcheck shell=bash
# Owner-only path checks and start-up checks shared by the LaunchAgent runners
# and scheduler.sh. Sourced, never executed: callers set ``set -euo pipefail``,
# ``umask 077``, and PROJECT_DIR.

reject_symlink_components() {
    local component=$1
    case "$component" in
        /*) ;;
        *)
            echo "Refusing non-absolute private path: $component" >&2
            return 1
            ;;
    esac
    while [ "$component" != "/" ] && [ "$component" != "." ] && [ -n "$component" ]; do
        if [ -L "$component" ]; then
            echo "Refusing symlink component in private path: $component" >&2
            return 1
        fi
        component=$(dirname "$component")
    done
}

ensure_owned_directory() {
    local private_dir=$1
    reject_symlink_components "$private_dir" || return 1
    if [ -e "$private_dir" ] && [ ! -d "$private_dir" ]; then
        echo "Refusing non-directory private path: $private_dir" >&2
        return 1
    fi
    mkdir -p "$private_dir" || return 1
    if [ "$(/usr/bin/stat -f '%u' "$private_dir")" != "$(id -u)" ]; then
        echo "Refusing private directory owned by another user: $private_dir" >&2
        return 1
    fi
    chmod 700 "$private_dir" || return 1
}

# resolve_private_log_dir: print the scheduler log directory. config.py owns
# IMSG_LOG_DIR (project .env included); without the project Python, use the
# process environment and the built-in default.
resolve_private_log_dir() {
    local project_python="$PROJECT_DIR/.venv/bin/python"
    if [ -x "$project_python" ] && [ -f "$PROJECT_DIR/src/saidwhen/config.py" ]; then
        (cd "$PROJECT_DIR" && "$project_python" -c 'from saidwhen import config; print(config.LOG_DIR)')
    else
        environment_private_log_dir
    fi
}

# environment_private_log_dir: print IMSG_LOG_DIR from the process
# environment, else the built-in default.
environment_private_log_dir() {
    printf '%s\n' "${IMSG_LOG_DIR:-$HOME/Library/Logs/saidwhen}"
}

# require_project_entry LABEL COMMAND: set PYTHON to the project interpreter
# and ENTRY to the installed COMMAND; fail unless both exist.
require_project_entry() {
    PYTHON="$PROJECT_DIR/.venv/bin/python"
    ENTRY="$PROJECT_DIR/.venv/bin/$2"
    if [ ! -x "$PYTHON" ]; then
        echo "Project Python not found at $PYTHON; rerun setup.sh." >&2
        return 1
    fi
    if [ ! -x "$ENTRY" ]; then
        echo "$1 command not found at $ENTRY; rerun setup.sh." >&2
        return 1
    fi
}

# prepare_private_log NAME: validate, harden, and size-rotate NAME.log before a
# runner writes to it. The installed LaunchAgent exports IMSG_LOG_DIR, the same
# directory launchd opened the log in.
prepare_private_log() {
    local private_log_dir private_log private_log_size rotation_tmp
    private_log_dir=$(environment_private_log_dir)
    case "$private_log_dir" in
        /*) ;;
        *)
            echo "Refusing non-absolute private log directory." >&2
            return 1
            ;;
    esac
    private_log="$private_log_dir/$1.log"
    ensure_owned_directory "$private_log_dir" || return 1
    reject_symlink_components "$private_log" || return 1
    reject_symlink_components "$private_log.old" || return 1
    if [ -e "$private_log" ] && [ ! -f "$private_log" ]; then
        echo "Refusing non-regular private $1 log." >&2
        return 1
    fi
    if [ -e "$private_log.old" ] && [ ! -f "$private_log.old" ]; then
        echo "Refusing non-regular rotated $1 log." >&2
        return 1
    fi
    if [ ! -f "$private_log" ]; then
        return 0
    fi
    chmod 600 "$private_log" || return 1

    # launchd opens the log before the runner starts, so rotate by copying and
    # truncating the existing inode. Renaming would leave this run writing to
    # the renamed file descriptor.
    private_log_size=$(/usr/bin/stat -f '%z' "$private_log" 2>/dev/null || echo 0)
    if [ "$private_log_size" -gt 10485760 ]; then
        rotation_tmp=$(mktemp "$private_log_dir/.$1.XXXXXX") || return 1
        if ! {
            cp "$private_log" "$rotation_tmp" \
                && chmod 600 "$rotation_tmp" \
                && mv -f "$rotation_tmp" "$private_log.old"
        }; then
            rm -f "$rotation_tmp"
            return 1
        fi
        : > "$private_log" || return 1
        chmod 600 "$private_log" || return 1
    fi
}
