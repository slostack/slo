"""Linux exec shim that arms a death signal without subprocess preexec_fn."""

from __future__ import annotations

import argparse
import ctypes
import os
import signal
from typing import Final, NoReturn

_PR_SET_PDEATHSIG: Final[int] = 1


def main() -> NoReturn:
    """Arm SIGKILL on owner death, check the expected parent, and replace this process."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    arguments = parser.parse_args()
    command: list[str] = arguments.command
    if command[:1] == ["--"]:
        command = command[1:]
    if not command:
        parser.error("a command is required")

    libc = ctypes.CDLL(None, use_errno=True)
    # prctl is variadic; its trailing arguments are unsigned long, not int.
    if libc.prctl(_PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGKILL), *([ctypes.c_ulong(0)] * 3)) != 0:
        error_number = ctypes.get_errno()
        parser.exit(1, f"prctl(PR_SET_PDEATHSIG): {os.strerror(error_number)}\n")
    # Check after arming so the owner cannot die unnoticed between the two operations.
    if os.getppid() != arguments.parent_pid:
        parser.exit(1)
    try:
        os.execv(command[0], command)
    except OSError as error:
        parser.exit(1, f"exec: {error}\n")


if __name__ == "__main__":
    main()
