"""Data models. All frozen; amounts are Decimal and serialize as strings."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType

SCHEMA_VERSION = "1"

# Document statuses
ACCEPTED = "accepted"
NEEDS_REVIEW = "needs_review"
DUPLICATE = "duplicate"

# Reason codes
UNKNOWN_FORM = "unknown_form"
MULTIPLE_FORMS = "multiple_forms"
LOW_CONFIDENCE = "low_confidence"
REQUIRED_FIELD_MISSING = "required_field_missing"
AMOUNT_UNPARSEABLE = "amount_unparseable"
EIN_INVALID = "ein_invalid"
TAX_YEAR_MISMATCH = "tax_year_mismatch"
CROSS_CHECK_FAILED = "cross_check_failed"
EXTRACTOR_UNAVAILABLE = "extractor_unavailable"
DUPLICATE_CROSS_CLIENT = "duplicate_cross_client"
UNREADABLE_PDF = "unreadable_pdf"
TOO_MANY_PAGES = "too_many_pages"
EXCEPTION = "exception"

# Client statuses
CLIENT_NEEDS_REVIEW = "needs_review"
CLIENT_WAITING = "waiting_on_client"
CLIENT_COMPLETE = "complete"


# --- What an extractor returns, normalized so the vendor can be swapped ---------------


@dataclass(frozen=True)
class ExtractedField:
    """One value the extractor read, under the vendor's own field name."""

    name: str
    text: str
    confidence: Decimal  # 0-1
    page: int  # 1-based
    bbox: tuple[str, str, str, str] | None = None  # left, top, width, height as ratios


@dataclass(frozen=True)
class ExtractedPage:
    page: int
    page_type: str  # the vendor's label, e.g. "W_2"
    page_type_confidence: Decimal  # 0-1
    fields: tuple[ExtractedField, ...] = ()


@dataclass(frozen=True)
class Extraction:
    """An extractor's whole answer for one file."""

    extractor: str
    pages: tuple[ExtractedPage, ...]
    model_version: str | None = None
    first_page_text: str = ""  # for AI triage only; never persisted


# --- What the pipeline writes ---------------------------------------------------------


@dataclass(frozen=True)
class Provenance:
    page: int
    bbox: tuple[str, str, str, str] | None
    vendor_field: str
    confidence: Decimal


@dataclass(frozen=True)
class FieldValue:
    value: str | None
    provenance: Provenance | None = None


@dataclass(frozen=True)
class DocumentResult:
    firm_id: str
    client_id: str
    sha256: str
    filename: str
    status: str
    form_type: str | None = None
    reasons: tuple[str, ...] = ()
    extractor: str | None = None
    page_type: str | None = None
    page_type_confidence: Decimal | None = None
    mapping_version: str | None = None
    tax_year: int | None = None
    duplicate_of: str | None = None
    fields: Mapping[str, FieldValue] = field(default_factory=lambda: MappingProxyType({}))
    schema_version: str = SCHEMA_VERSION


@dataclass(frozen=True)
class ChecklistItem:
    client_id: str
    form_type: str
    payer_name: str
    payer_ein: str | None = None
    required: bool = True


@dataclass(frozen=True)
class Client:
    client_id: str
    display_name: str
    email: str
    preparer_id: str
    folder: str


@dataclass(frozen=True)
class ItemMatch:
    item: ChecklistItem
    state: str  # "received" | "in_review" | "missing"
    sha256: str | None = None


@dataclass(frozen=True)
class ClientSummary:
    client: Client
    status: str
    matches: tuple[ItemMatch, ...]
    unexpected: tuple[str, ...] = ()  # sha256 of accepted docs matching no checklist item
    needs_review: tuple[str, ...] = ()  # sha256 of flagged docs

    @property
    def missing(self) -> tuple[ChecklistItem, ...]:
        return tuple(m.item for m in self.matches if m.state == "missing" and m.item.required)
