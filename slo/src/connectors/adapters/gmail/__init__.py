"""Native Gmail connector with shared Google authentication and bounded MIME handling."""

from src.connectors.adapters.gmail.adapter import GmailConnectorAdapter
from src.connectors.adapters.gmail.client import GmailAPIClient
from src.connectors.adapters.gmail.mime import GmailMimeCodec

__all__ = ["GmailConnectorAdapter", "GmailAPIClient", "GmailMimeCodec"]
