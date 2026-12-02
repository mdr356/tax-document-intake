from dataclasses import dataclass
from decimal import Decimal

import pytest

from taxdoc_intake.redact import contains_ssn, mask_tin, scrub
from taxdoc_intake.serialize import canonical_bytes, canonical_json


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("000-12-0042", "***-**-0042"),
        ("000120042", "***-**-0042"),
        ("XXX-XX-0042", "***-**-0042"),
        ("000 12 0042", "***-**-0042"),
        ("42", None),
        ("", None),
        (None, None),
    ],
)
def test_mask_tin(raw, expected):
    assert mask_tin(raw) == expected


def test_scrub_masks_ssn_in_free_text_and_filenames():
    assert scrub("w2 for 000-12-0042 final.pdf") == "w2 for ***-**-0042 final.pdf"
    assert scrub("SSN 000 12 0042") == "SSN ***-**-0042"
    assert not contains_ssn(scrub("000-12-0042 and 000-98-7654"))


def test_scrub_leaves_eins_unless_asked():
    assert scrub("EIN 00-1234567") == "EIN 00-1234567"
    assert scrub("EIN 00-1234567", eins=True) == "EIN **-***4567"


def test_scrub_ignores_longer_digit_runs():
    # A 10-digit phone-like run is not an SSN.
    assert scrub("1000-12-00421") == "1000-12-00421"


@dataclass(frozen=True)
class _Sample:
    b: Decimal
    a: tuple[str, ...]


def test_canonical_json_is_stable_and_sorted():
    one = canonical_bytes({"z": 1, "a": _Sample(b=Decimal("52340.00"), a=("x", "y"))})
    two = canonical_bytes({"a": _Sample(b=Decimal("52340.00"), a=("x", "y")), "z": 1})
    assert one == two
    text = canonical_json(_Sample(b=Decimal("52340.00"), a=()))
    assert '"b": "52340.00"' in text
    assert text.index('"a"') < text.index('"b"')
    assert text.endswith("\n")


def test_canonical_json_rejects_floats():
    with pytest.raises(TypeError):
        canonical_json({"amount": 1.5})
