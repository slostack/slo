#!/usr/bin/env bash
# The shell holds a pipe open while the foreground check runs. The check and
# its descendants don't inherit the writer, so cancellation also delivers EOF.
report_progress() {
    until IFS= read -r -t "${INSTALLER_HEARTBEAT_SECONDS:-60}"; do
        # Bash read returns >128 on timeout, 1 on EOF.
        (( $? > 128 )) || return 0
        printf '%s\n' 'Installer verification still running.' >&2
    done
}

{ "$@" 3>&-; } 3> >(report_progress)
