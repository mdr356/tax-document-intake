"""The four edges of the pipeline. The core does no I/O; these do."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from .. import models as m


@dataclass(frozen=True)
class SourceDocument:
    client_id: str
    filename: str
    data: bytes


class ExtractorUnavailable(Exception):
    """The extractor could not be reached, timed out or returned an error."""


class StorageAdapter(Protocol):
    def list_documents(self) -> Iterable[SourceDocument]: ...


class ExtractorAdapter(Protocol):
    name: str

    def extract(self, data: bytes, sha256: str) -> m.Extraction:
        """Read one PDF. Raises ExtractorUnavailable when no answer can be had."""
        ...


@dataclass(frozen=True)
class DocumentRow:
    result: m.DocumentResult
    payer_name: str
    matched_item: str
    ai_suggestion: str = ""


class TrackerAdapter(Protocol):
    def write(
        self,
        documents: Sequence[DocumentRow],
        clients: Sequence[m.ClientSummary],
        draft_keys: Mapping[str, str],
        summary: Mapping[str, str],
    ) -> None: ...


class EmailAdapter(Protocol):
    """Drafts only. There is deliberately no send method anywhere in this project."""

    def create_draft(self, client: m.Client, subject: str, body: str, draft_key: str) -> bool:
        """Create a draft unless one with this key exists. True when a draft was created."""
        ...
