"""Session host: one Slo session served with no screen, owned by the desktop (113.a.2.4).

``SessionHost`` builds the session, holds its ``owner.json`` lease as a desktop owner, and runs
its channel queue. ``HostTurnRunner`` runs each prompt row. ``protocol`` holds the stdio frames
the Electron supervisor reads.
"""

from src.agents.slo_agent.session_host.host import SessionHost
from src.agents.slo_agent.session_host.runner import HostTurnRunner

__all__ = ["HostTurnRunner", "SessionHost"]
