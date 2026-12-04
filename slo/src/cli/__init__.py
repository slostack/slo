"""Console-script entry point for the ``slo`` command (sub-spec 02.a.4)."""

from __future__ import annotations

from src.cli.warnings import suppress_known_dependency_warnings

suppress_known_dependency_warnings()

# 114.b.S: the node's saved settings enter os.environ when config.cfg loads; load it before any command
# module can read a variable.
import config.cfg  # noqa: E402, F401
from src.cli.app import main

__all__ = ["main"]
