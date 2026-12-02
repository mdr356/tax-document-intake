"""Small local reads of a PDF: its page count, and the first page's text for AI triage."""

from __future__ import annotations

import io


def first_page_text(data: bytes) -> str:
    """Empty for scans, unreadable files, or when pypdf is not installed."""
    try:
        from pypdf import PdfReader

        return PdfReader(io.BytesIO(data)).pages[0].extract_text() or ""
    except Exception:
        return ""


def page_count(data: bytes) -> int | None:
    """Number of pages, or None when the file cannot be parsed (or pypdf is missing).

    Reads the page tree only; page contents are not decompressed.
    """
    try:
        from pypdf import PdfReader

        return len(PdfReader(io.BytesIO(data)).pages)
    except Exception:
        return None
