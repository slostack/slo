"""Actionable Google Docs revision conflict."""

from src.connectors.errors import ConnectorTransportError


class GoogleDocsRevisionConflictError(ConnectorTransportError):
    """A guarded edit conflicted; reread via google_docs_read_document before preparing again."""

    def __init__(self, *, document_id: str, expected_revision_id: str) -> None:
        """Retain safe recovery context without quoting the provider error body."""
        self.document_id: str = document_id
        self.expected_revision_id: str = expected_revision_id
        super().__init__("revision_conflict")
