"""Native Google Drive and Docs connector; tools require the separate permission foundation."""

from src.connectors.adapters.google_drive_docs.adapter import GoogleDriveDocsConnectorAdapter
from src.connectors.adapters.google_drive_docs.client import GoogleDriveDocsAPIClient
from src.connectors.adapters.google_drive_docs.document_parser import GoogleDocsContentExtractor
from src.connectors.adapters.google_drive_docs.errors import GoogleDocsRevisionConflictError

__all__ = [
    "GoogleDriveDocsConnectorAdapter",
    "GoogleDriveDocsAPIClient",
    "GoogleDocsContentExtractor",
    "GoogleDocsRevisionConflictError",
]
