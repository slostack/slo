"""DesktopIdentityDAO: the one desktop channel and user that every desktop sender writes as (113.a.2.2 §5.1).

The prompt sender and the settings sender must appear as one identity. Both register it
through ``DesktopIdentityDAO.register``, so the naming rule and the stable ids live in one place.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from src.channels.dao import ChannelDAO, ChannelKind, ParticipantDAO
from src.channels.gateway import ChannelGateway

__all__ = ["DesktopIdentityDAO"]

_DESKTOP_CHANNEL_KIND: ChannelKind = "desktop"


class DesktopIdentityDAO(BaseModel):
    """This machine's desktop channel and this OS login's desktop user, as registered in the queue."""

    model_config = ConfigDict(frozen=True)

    channel: ChannelDAO = Field(description="The desktop channel of this machine, under its stable id.")
    user: ParticipantDAO = Field(description="The desktop user of this OS login on that channel.")

    @classmethod
    async def register(cls, *, gateway: ChannelGateway, host_name: str, os_user: str) -> DesktopIdentityDAO:
        """Register the desktop channel and user, or find the ones already registered.

        WHAT: Registers the channel ``desktop@<host_name>`` under its stable id, so every helper on
            this machine shares it, and the user by its OS login, so a restarted helper keeps the
            same identity. Registering twice yields the same rows.
        WHO: DesktopPromptSender.create and DesktopSettingsSender.create.
        WHEN: Once per sender, when the helper starts and before it serves its first request.

        Args:
            gateway (ChannelGateway): Open queue gateway.
            host_name (str): Name of this machine, as ``socket.gethostname()`` reports it.
            os_user (str): Login of the OS user running the helper, as ``getpass.getuser()`` reports it.

        Returns:
            DesktopIdentityDAO: The registered channel and user.
        """
        channel_name: str = f"desktop@{host_name}"
        channel: ChannelDAO = await gateway.register_channel(
            kind=_DESKTOP_CHANNEL_KIND,
            name=channel_name,
            channel_id=ChannelGateway.stable_channel_id(kind=_DESKTOP_CHANNEL_KIND, name=channel_name),
        )
        user: ParticipantDAO = await gateway.register_user(
            channel_id=channel.id,
            name=f"{os_user} (desktop)",
            external_ref=os_user,
        )
        return cls(channel=channel, user=user)
