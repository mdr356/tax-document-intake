from decimal import Decimal
from types import MappingProxyType

import pytest

from taxdoc_intake import models as m
from taxdoc_intake.audit import AuditLog, verify_chain
from taxdoc_intake.reconcile import normalize_name, reconcile_client
from taxdoc_intake.validate import parse_amount, parse_ein, parse_year, validate

HIGH = Decimal("0.99")


def fv(value, confidence=HIGH):
    return m.FieldValue(value, m.Provenance(1, None, "X", confidence))


def w2_fields(**overrides):
    base = {
        "employer_ein": fv("00-1234567"),
        "employer_name": fv("Northwind Logistics LLC"),
        "box1_wages": fv("52340.00"),
        "box2_federal_withheld": fv("5757.40"),
        "box3_ss_wages": fv("52340.00"),
        "box4_ss_tax": fv("3245.08"),
        "box5_medicare_wages": fv("52340.00"),
        "box6_medicare_tax": fv("758.93"),
    }
    base.update(overrides)
    return base


def check(fields, year=2026, form="W-2"):
    reasons, _ = validate(
        form,
        fields,
        year,
        engagement_year=2026,
        min_confidence=Decimal("0.80"),
        tolerance=Decimal("1.00"),
    )
    return reasons


@pytest.mark.parametrize(
    "text,expected",
    [
        ("52340.00", Decimal("52340.00")),
        ("52,340.00", Decimal("52340.00")),
        ("$ 52340", Decimal("52340.00")),
        ("5234O.00", None),  # letter O is never read as zero
        ("52.340,00", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_amount(text, expected):
    assert parse_amount(text) == expected


def test_parse_ein_and_year():
    assert parse_ein("001234567") == "00-1234567"
    assert parse_ein("00-1234567") == "00-1234567"
    assert parse_ein("0-1234567") is None
    assert parse_year("For calendar year 2026") == 2026
    assert parse_year("26") is None


def test_clean_w2_is_accepted():
    assert check(w2_fields()) == ()


def test_each_failure_has_its_reason_code():
    assert check(w2_fields(box1_wages=fv("52340.00", Decimal("0.41")))) == (m.LOW_CONFIDENCE,)
    assert check(w2_fields(box1_wages=fv(None))) == (m.REQUIRED_FIELD_MISSING,)
    assert check(w2_fields(box1_wages=fv("5234O.00"))) == (m.AMOUNT_UNPARSEABLE,)
    assert check(w2_fields(employer_ein=fv("12345"))) == (m.EIN_INVALID,)
    assert check(w2_fields(), year=2025) == (m.TAX_YEAR_MISMATCH,)
    assert check(w2_fields(), year=None) == (m.REQUIRED_FIELD_MISSING,)


def test_w2_tie_out_catches_a_confident_misread():
    # 3245.08 misread as 3845.08: plausible, high confidence, wrong.
    assert check(w2_fields(box4_ss_tax=fv("3845.08"))) == (m.CROSS_CHECK_FAILED,)
    assert check(w2_fields(box6_medicare_tax=fv("958.93"))) == (m.CROSS_CHECK_FAILED,)
    # Within the one-dollar tolerance.
    assert check(w2_fields(box4_ss_tax=fv("3245.90"))) == ()


def test_medicare_tie_out_is_skipped_above_additional_medicare_threshold():
    fields = w2_fields(
        box5_medicare_wages=fv("250000.00"),
        box6_medicare_tax=fv("4075.00"),  # includes 0.9% on the excess
    )
    assert check(fields) == ()


# --- reconcile -------------------------------------------------------------------------

CLIENT = m.Client("C1", "Test Client", "test@example.com", "prep-01", "C1")
ITEMS = [
    m.ChecklistItem("C1", "W-2", "Northwind Logistics LLC", "00-1234567"),
    m.ChecklistItem("C1", "1099-INT", "First Harbor Bank", None),
]


def doc(sha, form, status, ein=None, name=None, reasons=()):
    fields = {}
    ein_key = "employer_ein" if form == "W-2" else "payer_tin"
    name_key = "employer_name" if form == "W-2" else "payer_name"
    if ein:
        fields[ein_key] = fv(ein)
    if name:
        fields[name_key] = fv(name)
    return m.DocumentResult(
        firm_id="f",
        client_id="C1",
        sha256=sha,
        filename=f"{sha}.pdf",
        status=status,
        form_type=form,
        reasons=tuple(reasons),
        fields=MappingProxyType(fields),
    )


def test_normalize_name():
    assert normalize_name("Northwind Logistics, L.L.C.") != normalize_name("Northwind Logistics")
    assert normalize_name("Northwind Logistics LLC") == "NORTHWIND LOGISTICS"
    assert normalize_name("First Harbor Bank") == normalize_name("FIRST  HARBOR BANK")


def test_received_by_ein_and_by_name():
    docs = [
        doc("a", "W-2", m.ACCEPTED, ein="00-1234567", name="Something Else"),
        doc("b", "1099-INT", m.ACCEPTED, ein="00-9999999", name="first harbor bank"),
    ]
    summary = reconcile_client(CLIENT, ITEMS, docs)
    assert [x.state for x in summary.matches] == ["received", "received"]
    assert summary.status == m.CLIENT_COMPLETE


def test_missing_item_means_waiting_on_client():
    summary = reconcile_client(CLIENT, ITEMS, [doc("a", "W-2", m.ACCEPTED, ein="00-1234567")])
    assert [x.state for x in summary.matches] == ["received", "missing"]
    assert summary.status == m.CLIENT_WAITING
    assert [i.form_type for i in summary.missing] == ["1099-INT"]


def test_flagged_document_holds_its_item_but_never_satisfies_it():
    docs = [doc("a", "W-2", m.NEEDS_REVIEW, ein="00-1234567", reasons=(m.TAX_YEAR_MISMATCH,))]
    summary = reconcile_client(CLIENT, ITEMS, docs)
    assert [x.state for x in summary.matches] == ["in_review", "missing"]
    assert summary.status == m.CLIENT_NEEDS_REVIEW
    assert [i.form_type for i in summary.missing] == ["1099-INT"]  # the W-2 is not chased


def test_unexpected_and_duplicate_documents():
    docs = [
        doc("a", "1099-NEC", m.ACCEPTED, ein="00-5555555"),
        doc("b", "W-2", m.DUPLICATE),
    ]
    summary = reconcile_client(CLIENT, ITEMS, docs)
    assert summary.unexpected == ("a",)
    assert [x.state for x in summary.matches] == ["missing", "missing"]


# --- audit -----------------------------------------------------------------------------


def test_audit_chain_detects_tampering_and_scrubs_ssns(tmp_path):
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path, run_id="r1", firm_id="f", clock=lambda: "2027-02-03T15:04:05Z")
    log.write(stage="validate", decision="accepted", client_id="C1", sha256="a")
    log.write(stage="fetch", decision="needs_review", reason="file 000-12-0042.pdf unreadable")
    # A second writer continues the same chain.
    AuditLog(path, run_id="r2", firm_id="f").write(stage="run", decision="done")
    assert verify_chain(path)
    text = path.read_text()
    assert "000-12-0042" not in text and "***-**-0042" in text

    lines = text.splitlines()
    lines[0] = lines[0].replace("accepted", "needs_review")
    path.write_text("\n".join(lines) + "\n")
    assert not verify_chain(path)
