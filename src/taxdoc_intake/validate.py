"""Deterministic checks on what the extractor returned.

The extractor proposes; this module decides whether to believe it. Any failure adds a
reason code, and a document with any reason is ``needs_review``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal

from . import models as m

_AMOUNT = re.compile(r"^\$?\s*(\d{1,3}(?:,\d{3})+|\d+)(\.\d{2})?$")
_EIN = re.compile(r"^(\d{2})-?(\d{7})$")
_YEAR = re.compile(r"(?<!\d)(20\d{2})(?!\d)")

AMOUNT_PREFIX = "box"

REQUIRED: dict[str, tuple[str, ...]] = {
    "W-2": ("employer_ein", "employer_name", "box1_wages", "box2_federal_withheld"),
    "1099-INT": ("payer_tin", "payer_name", "box1_interest"),
    "1099-DIV": ("payer_tin", "payer_name", "box1a_ordinary_dividends"),
    "1099-NEC": ("payer_tin", "payer_name", "box1_nonemployee_compensation"),
}

# Which field holds the payer's EIN on each form.
PAYER_EIN_FIELD = {
    "W-2": "employer_ein",
    "1099-INT": "payer_tin",
    "1099-DIV": "payer_tin",
    "1099-NEC": "payer_tin",
}
PAYER_NAME_FIELD = {
    "W-2": "employer_name",
    "1099-INT": "payer_name",
    "1099-DIV": "payer_name",
    "1099-NEC": "payer_name",
}

SS_RATE = Decimal("0.062")
MEDICARE_RATE = Decimal("0.0145")
# Above this, employers also withhold Additional Medicare Tax, so box 6 no longer ties.
MEDICARE_CHECK_CEILING = Decimal("200000")


def parse_amount(text: str | None) -> Decimal | None:
    """Strict money parse: ``52340.00``, ``52,340.00``, ``$ 52340``. Anything else is None.

    No character is ever 'corrected' (an O is not read as a zero).
    """
    if text is None:
        return None
    match = _AMOUNT.match(text.strip())
    if not match:
        return None
    return Decimal(match.group(1).replace(",", "") + (match.group(2) or ".00"))


def parse_ein(text: str | None) -> str | None:
    """Return ``NN-NNNNNNN`` or None."""
    if text is None:
        return None
    match = _EIN.match(text.strip())
    return f"{match.group(1)}-{match.group(2)}" if match else None


def parse_year(text: str | None) -> int | None:
    if text is None:
        return None
    match = _YEAR.search(text)
    return int(match.group(1)) if match else None


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def cross_check_w2(amounts: Mapping[str, Decimal], tolerance: Decimal) -> list[str]:
    """Arithmetic tie-outs a W-2 must satisfy. Returns a description of each failure."""
    failures = []
    ss_wages, ss_tax = amounts.get("box3_ss_wages"), amounts.get("box4_ss_tax")
    if ss_wages is not None and ss_tax is not None:
        expected = _cents(ss_wages * SS_RATE)
        if abs(expected - ss_tax) > tolerance:
            failures.append(f"box4_ss_tax {ss_tax} is not 6.2% of box3_ss_wages ({expected})")
    med_wages, med_tax = amounts.get("box5_medicare_wages"), amounts.get("box6_medicare_tax")
    if med_wages is not None and med_tax is not None and med_wages <= MEDICARE_CHECK_CEILING:
        expected = _cents(med_wages * MEDICARE_RATE)
        if abs(expected - med_tax) > tolerance:
            failures.append(
                f"box6_medicare_tax {med_tax} is not 1.45% of box5_medicare_wages ({expected})"
            )
    return failures


def validate(
    form_type: str,
    fields: Mapping[str, m.FieldValue],
    tax_year: int | None,
    *,
    engagement_year: int,
    min_confidence: Decimal,
    tolerance: Decimal,
    page_type_confidence: Decimal | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (reason codes, human-readable details). Empty reasons means accepted."""
    reasons: list[str] = []
    details: list[str] = []

    def flag(code: str, detail: str) -> None:
        if code not in reasons:
            reasons.append(code)
        details.append(detail)

    if page_type_confidence is not None and page_type_confidence < min_confidence:
        flag(m.LOW_CONFIDENCE, f"form type confidence {page_type_confidence}")
    for name in sorted(fields):
        prov = fields[name].provenance
        if fields[name].value is not None and prov is not None and prov.confidence < min_confidence:
            flag(m.LOW_CONFIDENCE, f"{name} confidence {prov.confidence}")

    for name in REQUIRED.get(form_type, ()):
        if name not in fields or fields[name].value in (None, ""):
            flag(m.REQUIRED_FIELD_MISSING, name)

    amounts: dict[str, Decimal] = {}
    for name in sorted(fields):
        value = fields[name].value
        if not name.startswith(AMOUNT_PREFIX) or value is None:
            continue
        parsed = parse_amount(value)
        if parsed is None:
            flag(m.AMOUNT_UNPARSEABLE, name)
        else:
            amounts[name] = parsed

    ein_field = PAYER_EIN_FIELD.get(form_type)
    if ein_field and fields.get(ein_field) and fields[ein_field].value:
        if parse_ein(fields[ein_field].value) is None:
            flag(m.EIN_INVALID, ein_field)

    if tax_year is None:
        flag(m.REQUIRED_FIELD_MISSING, "tax_year")
    elif tax_year != engagement_year:
        flag(m.TAX_YEAR_MISMATCH, f"document is for {tax_year}, engagement is {engagement_year}")

    if form_type == "W-2":
        for failure in cross_check_w2(amounts, tolerance):
            flag(m.CROSS_CHECK_FAILED, failure)

    return tuple(reasons), tuple(details)
