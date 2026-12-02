"""A stand-in document reader for the local preview of the trial page.

It reads nothing. For the bundled sample documents it returns their known contents, and
for any other file it answers "unclassified". It exists so the page can be seen working
without an AWS account, and the page labels it as simulated wherever it is used.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path

from .. import models as m
from ..mapping import FormMap
from ..pdftext import first_page_text

NAME = "simulated reader (local preview)"
_TRUTH = Path(__file__).parent / "preview_truth.json"

_COMMON = {"recipient_tin": ("recipient_tin",), "tax_year": ("tax_year",)}


def _table(form_type: str, *names: str) -> FormMap:
    return FormMap(form_type, "preview/1", {n: n for n in names}, **_COMMON)


# The simulated reader uses our own field names, so these tables map each name to itself.
PREVIEW_TABLES = {
    "W-2": _table(
        "W-2", "employer_ein", "employer_name", "box1_wages", "box2_federal_withheld",
        "box3_ss_wages", "box4_ss_tax", "box5_medicare_wages", "box6_medicare_tax",
        "box16_state_wages", "box17_state_tax",
    ),
    "1099-INT": _table("1099-INT", "payer_tin", "payer_name", "box1_interest"),
    "1099-DIV": _table(
        "1099-DIV", "payer_tin", "payer_name", "box1a_ordinary_dividends",
        "box1b_qualified_dividends",
    ),
    "1099-NEC": _table("1099-NEC", "payer_tin", "payer_name", "box1_nonemployee_compensation"),
}


class SimulatedExtractor:
    name = NAME

    def __init__(self, delay_seconds: float = 1.2):
        self.delay_seconds = delay_seconds
        self.truth = json.loads(_TRUTH.read_text()) if _TRUTH.is_file() else {}

    def extract(self, data: bytes, sha256: str) -> m.Extraction:
        time.sleep(self.delay_seconds)  # a real extraction job takes a few seconds
        known = self.truth.get(sha256)
        if not known or known["form_type"] not in PREVIEW_TABLES:
            page = m.ExtractedPage(1, "UNCLASSIFIED", Decimal("0.9900"))
            return m.Extraction(
                NAME, (page,), model_version="preview", first_page_text=first_page_text(data)
            )
        else:
            page = m.ExtractedPage(
                1,
                known["form_type"],
                Decimal("0.9900"),
                tuple(
                    m.ExtractedField(name, str(value), Decimal("0.9900"), 1)
                    for name, value in sorted(known["fields"].items())
                ),
            )
        return m.Extraction(NAME, (page,), model_version="preview")
