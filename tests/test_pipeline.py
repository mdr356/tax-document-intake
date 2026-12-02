"""End-to-end runs of the pipeline with a stand-in extractor.

These tests use their own tiny mapping table and extractor, so they exercise the
pipeline's rules without depending on any vendor's field names.
"""

import csv
import json
from decimal import Decimal
from pathlib import Path

import pytest

from taxdoc_intake import models as m
from taxdoc_intake import pipeline
from taxdoc_intake.adapters.base import ExtractorUnavailable, SourceDocument
from taxdoc_intake.adapters.local import CsvTracker, EmlOutbox
from taxdoc_intake.audit import verify_chain
from taxdoc_intake.config import load_config
from taxdoc_intake.mapping import FormMap

TABLES = {
    "W2": FormMap(
        "W-2",
        "w2/test",
        {
            "EIN": "employer_ein",
            "EMPLOYER": "employer_name",
            "B1": "box1_wages",
            "B2": "box2_federal_withheld",
            "B3": "box3_ss_wages",
            "B4": "box4_ss_tax",
        },
        recipient_tin=("SSN",),
        tax_year=("YEAR",),
    ),
    "INT": FormMap(
        "1099-INT",
        "int/test",
        {"TIN": "payer_tin", "PAYER": "payer_name", "B1": "box1_interest"},
        recipient_tin=("SSN",),
        tax_year=("YEAR",),
    ),
}


def pdf(marker: str) -> bytes:
    return b"%PDF-1.7\n" + marker.encode()


def page(page_type, confidence="0.99", **fields):
    return m.ExtractedPage(
        1,
        page_type,
        Decimal(confidence),
        tuple(
            m.ExtractedField(k, v, Decimal("0.98"), 1, ("0.1", "0.1", "0.2", "0.05"))
            for k, v in fields.items()
        ),
    )


W2_OK = dict(
    EIN="00-1234567", EMPLOYER="Northwind Logistics LLC", B1="52,340.00", B2="5757.40",
    B3="52340.00", B4="3245.08", SSN="000-11-0001", YEAR="2026",
)
INT_OK = dict(
    TIN="00-5678901", PAYER="First Harbor Bank", B1="318.42", SSN="000-11-0001", YEAR="2026"
)


class FakeStorage:
    def __init__(self, docs):
        self.docs = docs

    def list_documents(self):
        return [SourceDocument(c, name, data) for c, name, data in self.docs]


class FakeExtractor:
    name = "fake"

    def __init__(self, answers):
        self.answers = answers
        self.calls = 0

    def extract(self, data, sha256):
        self.calls += 1
        answer = self.answers[data]
        if isinstance(answer, Exception):
            raise answer
        return m.Extraction(
            "fake", tuple(answer), model_version="t1",
            first_page_text="County Treasurer statement, SSN 000-12-3456, due 1,482.16",
        )


@pytest.fixture
def firm(tmp_path):
    firm_dir = tmp_path / "firms" / "test-firm"
    firm_dir.mkdir(parents=True)
    (firm_dir / "firm.toml").write_text(
        'firm_id = "test-firm"\nfirm_name = "Test Firm"\nengagement_year = 2026\n'
    )
    (firm_dir / "reminder.txt").write_text(
        "Subject: Documents needed for $year\n\nHi $client_name,\n\n$items\n\n$firm_name\n"
    )
    return load_config(firm_dir), tmp_path / "out"


CLIENTS = [
    m.Client("C1", "Avery Stone", "avery.stone@example.com", "prep-01", "C1"),
    m.Client("C2", "Jordan Reyes", "jordan.reyes@example.com", "prep-01", "C2"),
]
CHECKLIST = [
    m.ChecklistItem("C1", "W-2", "Northwind Logistics LLC", "00-1234567"),
    m.ChecklistItem("C1", "1099-INT", "First Harbor Bank", "00-5678901"),
    m.ChecklistItem("C2", "W-2", "Northwind Logistics LLC", "00-1234567"),
]


def run(firm, docs, answers, **kwargs):
    cfg, out = firm
    extractor = FakeExtractor(answers)
    result = pipeline.run(
        cfg,
        storage=FakeStorage(docs),
        extractor=extractor,
        tracker=kwargs.pop("tracker", CsvTracker(out / "tracker")),
        email=EmlOutbox(out / "outbox", cfg.firm_name),
        clients=CLIENTS,
        checklist=CHECKLIST,
        tables=TABLES,
        out_dir=out,
        **kwargs,
    )
    return result, extractor, out


def by_name(result):
    return {d.filename: d for d in result.documents}


def test_happy_path_writes_documents_tracker_draft_and_audit(firm):
    w2, w2b = pdf("w2-c1"), pdf("w2-c2")
    docs = [("C1", "w2 for 000-11-0001.pdf", w2), ("C2", "w2.pdf", w2b)]
    result, _, out = run(firm, docs, {w2: [page("W2", **W2_OK)], w2b: [page("W2", **W2_OK)]})

    assert [d.status for d in result.documents] == [m.ACCEPTED, m.ACCEPTED]
    status = {s.client.client_id: s.status for s in result.clients}
    assert status == {"C1": m.CLIENT_WAITING, "C2": m.CLIENT_COMPLETE}

    # Document JSON: amount normalized, recipient TIN masked, provenance kept.
    doc_path = next((out / "documents" / "C1").glob("*.json"))
    doc = json.loads(doc_path.read_text())
    assert doc["fields"]["box1_wages"]["value"] == "52340.00"
    assert doc["fields"]["recipient_tin"]["value"] == "***-**-0001"
    assert doc["fields"]["box1_wages"]["provenance"]["vendor_field"] == "B1"
    assert doc["filename"] == "w2 for ***-**-0001.pdf"

    # One draft, for the client with a missing item, naming that item.
    drafts = list((out / "outbox").glob("*.eml"))
    assert len(drafts) == 1 and drafts[0].name.startswith("C1-")
    text = drafts[0].read_text()
    assert "Form 1099-INT from First Harbor Bank" in text and "Hi Avery" in text

    # Nothing anywhere under out/ carries the full SSN.
    for path in out.rglob("*"):
        if path.is_file():
            assert "000-11-0001" not in path.read_text(), path

    with (out / "tracker" / "Clients.csv").open() as f:
        rows = {r["client_id"]: r for r in csv.DictReader(f)}
    assert rows["C1"]["missing_items"] == "1099-INT from First Harbor Bank"
    assert rows["C1"]["draft_key"] and not rows["C2"]["draft_key"]
    assert verify_chain(out / "audit.jsonl")


def test_fail_closed_cases(firm):
    good, wrong_year, tie, unknown, multi, down, junk = (
        pdf(x) for x in ("good", "year", "tie", "unknown", "multi", "down", "junk")
    )
    docs = [
        ("C1", "good.pdf", good),
        ("C1", "good copy.pdf", good),
        ("C1", "year.pdf", wrong_year),
        ("C1", "tie.pdf", tie),
        ("C1", "unknown.pdf", unknown),
        ("C1", "multi.pdf", multi),
        ("C1", "down.pdf", down),
        ("C1", "junk.pdf", b"not a pdf"),
        ("C1", "empty.pdf", b""),
    ]
    answers = {
        good: [page("INT", **INT_OK)],
        wrong_year: [page("W2", **(W2_OK | {"YEAR": "2025"}))],
        tie: [page("W2", **(W2_OK | {"B4": "3845.08"}))],
        unknown: [page("UNCLASSIFIED")],
        multi: [page("W2", **W2_OK), page("INT", **INT_OK)],
        down: ExtractorUnavailable("timeout"),
        junk: [],
    }
    result, extractor, out = run(firm, docs, answers)
    got = {name: (d.status, d.reasons) for name, d in by_name(result).items()}
    assert got == {
        "good.pdf": (m.ACCEPTED, ()),
        "good copy.pdf": (m.DUPLICATE, ()),
        "year.pdf": (m.NEEDS_REVIEW, (m.TAX_YEAR_MISMATCH,)),
        "tie.pdf": (m.NEEDS_REVIEW, (m.CROSS_CHECK_FAILED,)),
        "unknown.pdf": (m.NEEDS_REVIEW, (m.UNKNOWN_FORM,)),
        "multi.pdf": (m.NEEDS_REVIEW, (m.MULTIPLE_FORMS,)),
        "down.pdf": (m.NEEDS_REVIEW, (m.EXTRACTOR_UNAVAILABLE,)),
        "junk.pdf": (m.NEEDS_REVIEW, (m.UNREADABLE_PDF,)),
        "empty.pdf": (m.NEEDS_REVIEW, (m.UNREADABLE_PDF,)),
    }
    # Duplicates and unreadable files are never sent to the extractor.
    assert extractor.calls == 6
    # A client with flagged documents gets no draft until a person has looked.
    # (C2 sent nothing at all, so C2 is simply chased.)
    assert [p.name[:2] for p in (out / "outbox").glob("*.eml")] == ["C2"]
    assert {s.client.client_id: s.status for s in result.clients}["C1"] == m.CLIENT_NEEDS_REVIEW


def test_same_file_under_two_clients_is_flagged_for_both(firm):
    shared = pdf("shared")
    result, extractor, _ = run(
        firm, [("C1", "a.pdf", shared), ("C2", "b.pdf", shared)], {shared: [page("W2", **W2_OK)]}
    )
    assert [d.reasons for d in result.documents] == [(m.DUPLICATE_CROSS_CLIENT,)] * 2
    assert extractor.calls == 0


def test_low_confidence_field_is_flagged(firm):
    doc = pdf("blurry")
    blurry = m.ExtractedPage(
        1,
        "INT",
        Decimal("0.99"),
        tuple(
            m.ExtractedField(k, v, Decimal("0.52" if k == "B1" else "0.98"), 1)
            for k, v in INT_OK.items()
        ),
    )
    result, _, _ = run(firm, [("C1", "blurry.pdf", doc)], {doc: [blurry]})
    assert result.documents[0].reasons == (m.LOW_CONFIDENCE,)


def test_rerun_is_byte_identical_and_creates_no_second_draft(firm):
    w2 = pdf("w2")
    docs, answers = [("C1", "w2.pdf", w2)], {w2: [page("W2", **W2_OK)]}
    _, _, out = run(firm, docs, answers)

    def snapshot():
        return {
            p.relative_to(out).as_posix(): p.read_bytes()
            for p in sorted(out.rglob("*"))
            if p.is_file() and p.name not in ("audit.jsonl", "kpis.json", "Summary.csv")
        }

    first = snapshot()
    assert sum(1 for name in first if name.endswith(".eml")) == 2  # one per chased client
    run(firm, docs, answers)
    assert snapshot() == first


def test_tracker_failure_means_no_drafts(firm):
    class BrokenTracker:
        def write(self, *args, **kwargs):
            raise OSError("disk full")

    w2 = pdf("w2")
    with pytest.raises(OSError):
        run(firm, [("C1", "w2.pdf", w2)], {w2: [page("W2", **W2_OK)]}, tracker=BrokenTracker())
    _, out = firm
    assert not (out / "outbox").exists()


def test_triage_suggestion_reaches_tracker_but_changes_nothing(firm):
    unknown = pdf("mystery")
    docs, answers = [("C1", "mystery.pdf", unknown)], {unknown: [page("UNCLASSIFIED")]}
    plain, _, out = run(firm, docs, answers)
    plain_bytes = next((out / "documents" / "C1").glob("*.json")).read_bytes()

    seen = []

    def triage(text):
        seen.append(text)
        return "Looks like a Form 1098"

    result, _, out = run(firm, docs, answers, triage=triage)
    assert seen == ["County Treasurer statement, SSN ***-**-####, due #,###.##"]  # no digits leave
    assert result.documents == plain.documents
    assert next((out / "documents" / "C1").glob("*.json")).read_bytes() == plain_bytes
    with (out / "tracker" / "Documents.csv").open() as f:
        assert next(csv.DictReader(f))["ai_suggestion"] == "Looks like a Form 1098"


def test_config_rejects_paths_outside_the_firm(tmp_path):
    from taxdoc_intake.config import ConfigError

    firm_dir = tmp_path / "evil"
    firm_dir.mkdir()
    (firm_dir / "firm.toml").write_text(
        'firm_id = "evil"\nengagement_year = 2026\n[storage]\ninbox = "../other-firm/inbox"\n'
    )
    with pytest.raises(ConfigError, match="outside the firm directory"):
        load_config(Path(firm_dir))


def test_ai_draft_is_used_only_when_it_says_exactly_what_the_rules_found(firm):
    w2 = pdf("w2")
    docs, answers = [("C1", "w2.pdf", w2)], {w2: [page("W2", **W2_OK)]}
    asked = []

    def write(missing, year, firm_name, extra="", skip=0):
        lines = "\n".join(f"  - Form {f} from {p}" for f, p in missing[skip:])
        return (
            f"Documents still needed for your {year} return",
            "Hi {first_name},\n\nThanks for what you have sent so far. We still need:\n\n"
            f"{lines}\n\nPlease upload them to your usual client folder.{extra}\n\n{firm_name}\n",
        )

    def good(missing, year, firm_name):
        asked.append(missing)
        return write(missing, year, firm_name)

    result, _, out = run(firm, docs, answers, wording=good)
    assert set(result.wording.values()) == {"ai"}
    ai_clients = result.clients
    body = "".join(p.read_text() for p in (out / "outbox").iterdir())
    assert "Thanks for what you have sent so far" in body and "{first_name}" not in body
    # The model is given (form, payer) pairs only: no client names.
    names = {c.client.display_name.split()[0] for c in result.clients}
    assert asked and not any(n in str(asked) for n in names)

    def down(missing, year, firm_name):
        raise RuntimeError("down")

    for bad in (
        lambda m_, y, f: write(m_, y, f, extra=" Call 555-123-4567."),  # invented number
        lambda m_, y, f: write(m_, y, f, skip=1),  # leaves an item out
        down,
    ):
        result, _, _ = run(firm, docs, answers, wording=bad)
        assert set(result.wording.values()) == {"template"}
        assert result.clients == ai_clients  # who wrote the draft changes no decision


def test_claude_assist_parses_the_reply_and_sends_no_pii():
    import json
    from types import SimpleNamespace

    from taxdoc_intake.ai import ClaudeAssist

    sent = []

    class Messages:
        def create(self, **kwargs):
            sent.append(kwargs)
            schema = kwargs["output_config"]["format"]["schema"]
            reply = {k: f"text for {k}" for k in schema["required"]}
            return SimpleNamespace(
                stop_reason="end_turn",
                content=[SimpleNamespace(type="thinking"),
                         SimpleNamespace(type="text", text=json.dumps(reply))],
            )

    assist = ClaudeAssist(client=SimpleNamespace(messages=Messages()), model="m")
    subject, body = assist.wording([("1099-NEC", "Orchard Media Co")], 2026, "Test Firm")
    assert (subject, body) == ("text for subject", "text for body\n")
    assert assist.triage("masked page") == "text for suggestion"
    assert sent[0]["messages"][0]["content"] == (
        "Firm: Test Firm\nTax year: 2026\nStill missing:\n- Form 1099-NEC from Orchard Media Co"
    )


def test_ai_is_off_unless_switched_on(monkeypatch, tmp_path):
    from taxdoc_intake import ai

    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("TAXDOC_AI", raising=False)
    assert ai.from_env() is None
    monkeypatch.setenv("TAXDOC_AI", "bedrock")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    assist = ai.from_env()  # builds a client; nothing is called until a run asks
    assert assist is not None and assist.model == "anthropic.claude-haiku-5-5"


def test_recorded_textract_responses_map_to_the_generator_ground_truth():
    """Every value we accept from the real reader equals what the generator printed."""
    import json

    from taxdoc_intake.adapters.textract import RecordedExtractor
    from taxdoc_intake.mapping import TEXTRACT_LENDING, map_extraction
    from taxdoc_intake.validate import validate

    root = Path(__file__).resolve().parent.parent
    fixtures, manifest = root / "fixtures" / "extractor", root / "firms/demo-firm/manifest.json"
    if not fixtures.is_dir() or not manifest.is_file():
        pytest.skip("no recorded Textract responses")
    reader, accepted, flagged = RecordedExtractor(fixtures), 0, {}
    for doc in json.loads(manifest.read_text())["documents"]:
        if not (fixtures / f"{doc['sha256']}.json").is_file():
            continue
        mapped = map_extraction(reader.extract(b"", doc["sha256"]), TEXTRACT_LENDING)
        reasons = list(mapped.reasons)
        if mapped.form_type:
            reasons, _ = validate(
                mapped.form_type, mapped.fields, mapped.tax_year, engagement_year=2026,
                min_confidence=Decimal("0.80"), tolerance=Decimal("1.00"),
                page_type_confidence=mapped.page_type_confidence,
            )
        if reasons:
            flagged[doc["case"]] = sorted(reasons)
            continue
        accepted += 1
        assert mapped.form_type == doc["form_type"]
        for name, value in mapped.fields.items():
            truth = doc["fields"].get(name)
            if name == "recipient_tin":
                assert value.value.startswith("***-**-")
            elif name in ("payer_name", "employer_name"):
                assert value.value.startswith(truth), (doc["path"], name)
            elif truth is not None and value.value is not None:
                assert str(value.value) == str(truth), (doc["path"], name, value.value, truth)
    assert accepted >= 8
    print(flagged)
