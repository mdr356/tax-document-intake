"""Turn an extractor's answer into our schema.

One table per supported form type maps the vendor's field names to ours. Nothing is
inferred: a vendor field with no entry is ignored, a missing value stays ``None``, and a
file with no supported form, or with more than one, is flagged for a person.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType

from . import models as m
from .redact import mask_tin
from .validate import AMOUNT_PREFIX, PAYER_EIN_FIELD, parse_amount, parse_ein, parse_year


@dataclass(frozen=True)
class FormMap:
    form_type: str
    version: str
    fields: Mapping[str, str]  # vendor field name -> our field name
    recipient_tin: tuple[str, ...] = ()  # vendor fields holding the recipient's SSN/TIN
    tax_year: tuple[str, ...] = ()  # vendor fields holding the tax year


@dataclass(frozen=True)
class Mapped:
    form_type: str | None
    page_type: str | None
    page_type_confidence: Decimal | None
    mapping_version: str | None
    tax_year: int | None
    fields: Mapping[str, m.FieldValue] = field(default_factory=lambda: MappingProxyType({}))
    reasons: tuple[str, ...] = ()


# Vendor page type -> table. Written against recorded Textract Analyze Lending responses.
# Field names are exactly what the service returned for the synthetic set on 2026-11-27
# (see fixtures/extractor/ and `python -m taxdoc_intake fields`).
_V = "textract-lending/2026-11-27"
_1099 = {"recipient_tin": ("RECIPIENT_TIN",), "tax_year": ("FOR_CALENDAR_YEAR",)}
# On 1099s the payer's name, address and phone come back as one block of text.
_PAYER_BLOCK = "PAYER_NAME_AND_ADDRESS_AND_TELEPHONE_NUMBER"

TEXTRACT_LENDING: dict[str, FormMap] = {
    "W_2": FormMap(
        "W-2",
        _V,
        {
            "EMPLOYER_EIN": "employer_ein",
            "EMPLOYER_NAME": "employer_name",
            "WAGES": "box1_wages",
            "FEDERAL_INCOME_TAX_WITHHELD_AMOUNT": "box2_federal_withheld",
            "SOCIAL_SECURITY_WAGES_AMOUNT": "box3_ss_wages",
            "SOCIAL_SECURITY_TAXES_WITHHELD_AMOUNT": "box4_ss_tax",
            "MEDICARE_WAGES_AMOUNT": "box5_medicare_wages",
            "MEDICARE_TAX_WITHHELD_AMOUNT": "box6_medicare_tax",
            "STATE_INCOME_TAX_AMOUNT": "box17_state_tax",
        },
        recipient_tin=("EMPLOYEE_SSN",),
        tax_year=("FORM_YEAR",),
    ),
    "1099_INT": FormMap(
        "1099-INT",
        _V,
        {"PAYER_TIN": "payer_tin", _PAYER_BLOCK: "payer_name", "INTEREST_INCOME": "box1_interest"},
        **_1099,
    ),
    "1099_DIV": FormMap(
        "1099-DIV",
        _V,
        {
            "PAYER_TIN": "payer_tin",
            _PAYER_BLOCK: "payer_name",
            "TOTAL_ORDINARY_DIVIDENDS": "box1a_ordinary_dividends",
            "QUALIFIED_DIVIDENDS": "box1b_qualified_dividends",
        },
        **_1099,
    ),
    # The December 2026 revision of this form is classified correctly, but the service
    # returns the payer's name and the compensation amount only as unlabelled "OTHER"
    # text. We do not guess which is which, so these documents are flagged for a person.
    # The last two names are what the service is expected to use for older revisions;
    # they have not been observed.
    "1099_NEC": FormMap(
        "1099-NEC",
        _V,
        {
            "PAYER_TIN": "payer_tin",
            _PAYER_BLOCK: "payer_name",
            "NONEMPLOYEE_COMPENSATION": "box1_nonemployee_compensation",
        },
        **_1099,
    ),
}


def _best(fields: tuple[m.ExtractedField, ...]) -> dict[str, m.ExtractedField]:
    """When the vendor returns a field more than once, keep the most confident non-empty one."""
    best: dict[str, m.ExtractedField] = {}
    for f in fields:
        if not f.text.strip():
            continue
        if f.name not in best or f.confidence > best[f.name].confidence:
            best[f.name] = f
    return best


def map_extraction(extraction: m.Extraction, tables: Mapping[str, FormMap]) -> Mapped:
    supported = [p for p in extraction.pages if p.page_type in tables]
    if not supported:
        first = extraction.pages[0] if extraction.pages else None
        return Mapped(
            form_type=None,
            page_type=first.page_type if first else None,
            page_type_confidence=first.page_type_confidence if first else None,
            mapping_version=None,
            tax_year=None,
            reasons=(m.UNKNOWN_FORM,),
        )
    if len(supported) > 1:
        return Mapped(
            form_type=None,
            page_type=",".join(sorted({p.page_type for p in supported})),
            page_type_confidence=min(p.page_type_confidence for p in supported),
            mapping_version=None,
            tax_year=None,
            reasons=(m.MULTIPLE_FORMS,),
        )

    page = supported[0]
    table = tables[page.page_type]
    found = _best(page.fields)
    out: dict[str, m.FieldValue] = {}

    def provenance(f: m.ExtractedField) -> m.Provenance:
        return m.Provenance(f.page, f.bbox, f.name, f.confidence)

    ein_field = PAYER_EIN_FIELD.get(table.form_type)
    for vendor_name in sorted(table.fields):
        ours = table.fields[vendor_name]
        f = found.get(vendor_name)
        if f is None:
            out.setdefault(ours, m.FieldValue(None))
            continue
        text = f.text.strip()
        if ours.startswith(AMOUNT_PREFIX):
            parsed = parse_amount(text)
            # An unparseable amount is kept as read so the validator can flag it.
            text = format(parsed, "f") if parsed is not None else text
        elif ours == ein_field:
            text = parse_ein(text) or text
        out[ours] = m.FieldValue(text, provenance(f))

    for vendor_name in table.recipient_tin:
        f = found.get(vendor_name)
        if f is not None:
            # Masked here, at capture. The full value goes no further.
            out["recipient_tin"] = m.FieldValue(mask_tin(f.text), provenance(f))
            break

    tax_year = None
    for vendor_name in table.tax_year:
        f = found.get(vendor_name)
        if f is not None and (tax_year := parse_year(f.text)) is not None:
            out["tax_year"] = m.FieldValue(str(tax_year), provenance(f))
            break

    return Mapped(
        form_type=table.form_type,
        page_type=page.page_type,
        page_type_confidence=page.page_type_confidence,
        mapping_version=table.version,
        tax_year=tax_year,
        fields=MappingProxyType(dict(sorted(out.items()))),
    )
