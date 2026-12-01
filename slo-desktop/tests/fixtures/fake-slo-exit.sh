#!/bin/sh
# Stand-in for a `slo` whose desktop helper refuses to start (113.a.2.11 §3). It writes FAKE_SLO_STDERR to
# stderr when that is set, writes nothing to stdout, and exits with FAKE_SLO_EXIT_CODE (0 when unset).
if [ -n "$FAKE_SLO_STDERR" ]; then
  echo "$FAKE_SLO_STDERR" >&2
fi
exit "${FAKE_SLO_EXIT_CODE:-0}"
