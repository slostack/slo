#!/usr/bin/env bash
# The shell holds a pipe open while the foreground check runs. The check and
# its descendants don't inherit the writer, so cancellation also delivers EOF.
report_progress() {
    exec python3 -c '
import select
import sys

interval = float(sys.argv[1])
# Nothing writes to this pipe: readability means EOF, not a heartbeat.
while interval > 0 and not select.select([sys.stdin], [], [], interval)[0]:
    print("Installer verification still running.", file=sys.stderr, flush=True)
' "${INSTALLER_HEARTBEAT_SECONDS:-60}"
}

exec 3> >(report_progress)
"$@" 3>&-
