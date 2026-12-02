"""Generate the synthetic demo set by filling the official IRS form PDFs.

Everything here is fictional. Identifiers use ranges the SSA and IRS never issue
(SSN area 000, EIN prefix 00) and e-mail addresses use example.com.

Usage:  python tools/generate_synthetic.py [--firm-dir firms/demo-firm]

Output, all under the firm directory:
  inbox/<client folder>/*.pdf   the messy client uploads
  clients.csv, checklist.csv    roster and expected documents
  manifest.json                 ground truth for every file (test use only)

The output is byte-stable: running twice produces identical files.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import random
import shutil
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageFilter
from pypdf import PdfReader, PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parent.parent
IRS = ROOT / "assets" / "irs"
ENGAGEMENT_YEAR = 2026
CROP_Y = 396  # IRS pages carry two copies; keep the top one


# --- Form sources: which widget holds which value --------------------------------------


@dataclass(frozen=True)
class Source:
    file: str
    page: int
    fields: dict[str, str]  # our key -> widget name without the "[0]" suffix


_W2_COMMON = {
    "employee_ssn": "f2_01",
    "employer_ein": "f2_02",
    "employer_block": "f2_03",
    "employee_first": "f2_05",
    "employee_last": "f2_06",
    "employee_address": "f2_08",
    "box1_wages": "f2_09",
    "box2_federal_withheld": "f2_10",
    "box3_ss_wages": "f2_11",
    "box4_ss_tax": "f2_12",
    "box5_medicare_wages": "f2_13",
    "box6_medicare_tax": "f2_14",
}

SOURCES: dict[str, Source] = {
    "W-2": Source(
        "fw2.pdf",
        3,
        _W2_COMMON
        | {
            "state": "f2_31",
            "state_id": "f2_32",
            "box16_state_wages": "f2_35",
            "box17_state_tax": "f2_37",
        },
    ),
    # Prior-year layout, used for the wrong-year case. Box 14 was one box in 2025,
    # so the state row sits two widgets earlier.
    "W-2@2025": Source(
        "fw2-2025.pdf",
        3,
        _W2_COMMON
        | {
            "state": "f2_29",
            "state_id": "f2_30",
            "box16_state_wages": "f2_33",
            "box17_state_tax": "f2_35",
        },
    ),
    "1099-INT": Source(
        "f1099int.pdf",
        3,
        {
            "payer_block": "f2_1",
            "payer_tin": "f2_2",
            "recipient_tin": "f2_3",
            "recipient_name": "f2_4",
            "recipient_street": "f2_5",
            "recipient_city": "f2_6",
            "account": "f2_7",
            "box1_interest": "f2_9",
            "box3_us_treasury_interest": "f2_11",
            "box4_federal_withheld": "f2_12",
            "box8_tax_exempt_interest": "f2_16",
            "calendar_year": "CalendarYear2_1",
        },
    ),
    "1099-DIV": Source(
        "f1099div.pdf",
        3,
        {
            "calendar_year": "f2_1",
            "payer_block": "f2_2",
            "payer_tin": "f2_3",
            "recipient_tin": "f2_4",
            "recipient_name": "f2_5",
            "recipient_street": "f2_6",
            "recipient_city": "f2_7",
            "account": "f2_8",
            "box1a_ordinary_dividends": "f2_9",
            "box1b_qualified_dividends": "f2_10",
            "box2a_capital_gain_distributions": "f2_11",
            "box4_federal_withheld": "f2_18",
        },
    ),
    "1099-NEC": Source(
        "f1099nec.pdf",
        3,
        {
            "calendar_year": "f2_1",
            "payer_name": "f2_2",
            "payer_street": "f2_3",
            "payer_city": "f2_5",
            "payer_state": "f2_7",
            "payer_zip": "f2_9",
            "payer_tin": "f2_10",
            "recipient_tin": "f2_11",
            "recipient_name": "f2_12",
            "recipient_street": "f2_13",
            "recipient_city": "f2_15",
            "recipient_state": "f2_16",
            "recipient_zip": "f2_18",
            "box1_nonemployee_compensation": "f2_20",
            "box4_federal_withheld": "f2_26",
        },
    ),
    "1098": Source(
        "f1098.pdf",
        2,
        {
            "calendar_year": "f2_1",
            "payer_block": "f2_2",
            "payer_tin": "f2_3",
            "recipient_tin": "f2_4",
            "recipient_name": "f2_5",
            "recipient_street": "f2_6",
            "recipient_city": "f2_7",
            "box1_mortgage_interest": "f2_11",
            "box2_outstanding_principal": "f2_12",
        },
    ),
}


# --- Rendering -------------------------------------------------------------------------


def _widget_rects(page) -> dict[str, tuple[float, float, float, float]]:
    rects = {}
    for annot in page.get("/Annots") or []:
        widget = annot.get_object()
        if widget.get("/Subtype") != "/Widget" or widget.get("/T") is None:
            continue
        name = str(widget["/T"]).removesuffix("[0]")
        rects[name] = tuple(float(v) for v in widget["/Rect"])
    return rects


def fill_form(form: str, values: dict[str, str]) -> bytes:
    """Return a one-page, flattened PDF of the form's Copy B with the values printed on it."""
    source = SOURCES[form]
    reader = PdfReader(IRS / source.file)
    writer = PdfWriter()
    page = writer.add_page(reader.pages[source.page])
    rects = _widget_rects(page)

    buf = io.BytesIO()
    overlay = canvas.Canvas(buf, pagesize=(612, 792), invariant=1)
    overlay.setFont("Courier", 9.5)
    for key, text in values.items():
        x0, y0, _x1, y1 = rects[source.fields[key]]
        lines = text.split("\n")
        if len(lines) == 1:
            overlay.drawString(x0 + 5, y0 + 2.5, text)
        else:
            for i, line in enumerate(lines):
                overlay.drawString(x0 + 5, y1 - 10 - i * 10.5, line)
    overlay.save()
    page.merge_page(PdfReader(io.BytesIO(buf.getvalue())).pages[0])

    if "/Annots" in page:
        del page["/Annots"]  # flatten: values are now page content, not form fields
    page.mediabox.lower_left = (0, CROP_Y)
    page.cropbox.lower_left = (0, CROP_Y)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def letter_pdf(lines: list[str]) -> bytes:
    """A plain, non-IRS document: the 'unrecognizable' case."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(612, 792), invariant=1)
    y = 730.0
    for i, line in enumerate(lines):
        c.setFont("Helvetica-Bold" if i == 0 else "Helvetica", 14 if i == 0 else 10.5)
        c.drawString(72, y, line)
        y -= 26 if i == 0 else 16
    c.save()
    return buf.getvalue()


def scan(pdf: bytes, *, seed: int, noisy: bool) -> bytes:
    """Turn a digital page into an image-only PDF, as a phone or flatbed scan would.

    ``noisy`` lowers resolution and contrast and adds blur, skew and speckle, to
    provoke low extractor confidence.
    """
    dpi = 110 if noisy else 200
    page = pdfium.PdfDocument(pdf)[0]
    img = page.render(scale=dpi / 72).to_pil().convert("L")
    rng = random.Random(seed)

    angle = rng.uniform(1.2, 1.8) if noisy else rng.uniform(-0.4, 0.4)
    img = img.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=255)
    if noisy:
        img = img.filter(ImageFilter.GaussianBlur(1.1))
        img = img.point(lambda p: int(70 + p * 0.62))  # washed-out contrast
    speckle = Image.frombytes("L", img.size, rng.randbytes(img.size[0] * img.size[1]))
    img = Image.blend(img, speckle, 0.22 if noisy else 0.04)

    width_pt, height_pt = img.size[0] * 72 / dpi, img.size[1] * 72 / dpi
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(width_pt, height_pt), invariant=1)
    c.drawImage(ImageReader(img), 0, 0, width_pt, height_pt)
    c.save()
    return buf.getvalue()


# --- The cast --------------------------------------------------------------------------


def money(value: str | Decimal) -> str:
    return format(Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


@dataclass(frozen=True)
class Payer:
    name: str
    ein: str
    street: str
    city: str
    state: str
    zip: str

    @property
    def block(self) -> str:
        return f"{self.name}\n{self.street}\n{self.city}, {self.state} {self.zip}"


@dataclass(frozen=True)
class Person:
    client_id: str
    first: str
    last: str
    ssn: str
    street: str
    city: str
    state: str
    zip: str
    preparer_id: str

    @property
    def name(self) -> str:
        return f"{self.first} {self.last}"

    @property
    def folder(self) -> str:
        return f"{self.client_id}_{self.last}_{self.first}"

    @property
    def email(self) -> str:
        return f"{self.first}.{self.last}@example.com".lower()


PAYERS = {
    "northwind": Payer(
        "Northwind Logistics LLC", "00-1234567", "400 Example Pkwy", "Columbus", "OH", "43004"
    ),
    "cedar": Payer(
        "Cedar Ridge Medical Group", "00-2345678", "18 Sample Ave", "Dayton", "OH", "45401"
    ),
    "bluepeak": Payer(
        "Bluepeak Software Inc", "00-3456789", "77 Placeholder Blvd", "Cleveland", "OH", "44101"
    ),
    "maple": Payer("Maple Street Bakery", "00-4567890", "9 Maple St", "Akron", "OH", "44301"),
    "harbor": Payer("First Harbor Bank", "00-5678901", "1 Harbor Plaza", "Toledo", "OH", "43601"),
    "granite": Payer(
        "Granite Credit Union", "00-6789012", "250 Granite Way", "Columbus", "OH", "43004"
    ),
    "summit": Payer(
        "Summit Brokerage Services", "00-7890123", "600 Summit Dr", "Cincinnati", "OH", "45201"
    ),
    "larkspur": Payer(
        "Larkspur Design Studio", "00-8901234", "31 Larkspur Ln", "Dayton", "OH", "45401"
    ),
    "orchard": Payer("Orchard Media Co", "00-9012345", "12 Orchard Rd", "Akron", "OH", "44301"),
}

PEOPLE = {
    p.client_id: p
    for p in [
        Person(
            "C001", "Avery", "Stone", "000-11-0001", "14 Test Ct", "Columbus", "OH", "43004",
            "prep-01",
        ),
        Person(
            "C002", "Jordan", "Reyes", "000-22-0002", "220 Demo St", "Dayton", "OH", "45401",
            "prep-01",
        ),
        Person(
            "C003", "Priya", "Nair", "000-33-0003", "5 Sample Rd", "Cleveland", "OH", "44101",
            "prep-01",
        ),
        Person(
            "C004", "Marcus", "Bell", "000-44-0004", "81 Mock Ave", "Columbus", "OH", "43004",
            "prep-02",
        ),
        Person(
            "C005", "Elena", "Petrova", "000-55-0005", "3 Fixture Ln", "Akron", "OH", "44301",
            "prep-02",
        ),
        Person(
            "C006", "Samuel", "Okafor", "000-66-0006", "47 Example Way", "Cleveland", "OH",
            "44101", "prep-02",
        ),
        Person(
            "C007", "Hannah", "Cole", "000-77-0007", "9 Placeholder Pl", "Akron", "OH", "44301",
            "prep-01",
        ),
        Person(
            "C008", "Diego", "Alvarez", "000-88-0008", "62 Dummy Dr", "Dayton", "OH", "45401",
            "prep-02",
        ),
    ]
}


# --- Document builders: return (pdf bytes, ground-truth fields) ------------------------


def w2(person: Person, payer: Payer, wages: str, *, year: int = ENGAGEMENT_YEAR,
       ss_tax_override: str | None = None) -> tuple[bytes, dict]:
    w = Decimal(wages)
    truth = {
        "employer_ein": payer.ein,
        "employer_name": payer.name,
        "box1_wages": money(w),
        "box2_federal_withheld": money(w * Decimal("0.11")),
        "box3_ss_wages": money(w),
        "box4_ss_tax": ss_tax_override or money(w * Decimal("0.062")),
        "box5_medicare_wages": money(w),
        "box6_medicare_tax": money(w * Decimal("0.0145")),
        "box16_state_wages": money(w),
        "box17_state_tax": money(w * Decimal("0.03")),
        "tax_year": year,
    }
    values = {
        "employee_ssn": person.ssn,
        "employer_ein": payer.ein,
        "employer_block": payer.block,
        "employee_first": person.first,
        "employee_last": person.last,
        "employee_address": f"{person.street}\n{person.city}, {person.state} {person.zip}",
        "state": payer.state,
        "state_id": payer.ein.replace("-", ""),
    } | {k: v for k, v in truth.items() if k.startswith("box")}
    form = "W-2" if year == ENGAGEMENT_YEAR else f"W-2@{year}"
    return fill_form(form, values), truth


def _recipient(person: Person) -> dict[str, str]:
    return {
        "recipient_tin": person.ssn,
        "recipient_name": person.name,
        "recipient_street": person.street,
        "recipient_city": f"{person.city}, {person.state} {person.zip}",
    }


def f1099_int(person: Person, payer: Payer, interest: str) -> tuple[bytes, dict]:
    truth = {
        "payer_tin": payer.ein,
        "payer_name": payer.name,
        "box1_interest": money(interest),
        "tax_year": ENGAGEMENT_YEAR,
    }
    values = _recipient(person) | {
        "payer_block": payer.block,
        "payer_tin": payer.ein,
        "box1_interest": truth["box1_interest"],
        "calendar_year": str(ENGAGEMENT_YEAR),
    }
    return fill_form("1099-INT", values), truth


def f1099_div(person: Person, payer: Payer, ordinary: str, qualified: str) -> tuple[bytes, dict]:
    truth = {
        "payer_tin": payer.ein,
        "payer_name": payer.name,
        "box1a_ordinary_dividends": money(ordinary),
        "box1b_qualified_dividends": money(qualified),
        "tax_year": ENGAGEMENT_YEAR,
    }
    values = _recipient(person) | {
        "payer_block": payer.block,
        "payer_tin": payer.ein,
        "box1a_ordinary_dividends": truth["box1a_ordinary_dividends"],
        "box1b_qualified_dividends": truth["box1b_qualified_dividends"],
        "calendar_year": str(ENGAGEMENT_YEAR),
    }
    return fill_form("1099-DIV", values), truth


def f1099_nec(person: Person, payer: Payer, amount: str) -> tuple[bytes, dict]:
    truth = {
        "payer_tin": payer.ein,
        "payer_name": payer.name,
        "box1_nonemployee_compensation": money(amount),
        "tax_year": ENGAGEMENT_YEAR,
    }
    values = {
        "calendar_year": str(ENGAGEMENT_YEAR),
        "payer_name": payer.name,
        "payer_street": payer.street,
        "payer_city": payer.city,
        "payer_state": payer.state,
        "payer_zip": payer.zip,
        "payer_tin": payer.ein,
        "recipient_tin": person.ssn,
        "recipient_name": person.name,
        "recipient_street": person.street,
        "recipient_city": person.city,
        "recipient_state": person.state,
        "recipient_zip": person.zip,
        "box1_nonemployee_compensation": truth["box1_nonemployee_compensation"],
    }
    return fill_form("1099-NEC", values), truth


def f1098(person: Person, payer: Payer, interest: str, principal: str) -> tuple[bytes, dict]:
    truth = {
        "lender_tin": payer.ein,
        "lender_name": payer.name,
        "box1_mortgage_interest": money(interest),
        "tax_year": ENGAGEMENT_YEAR,
    }
    values = _recipient(person) | {
        "payer_block": payer.block,
        "payer_tin": payer.ein,
        "box1_mortgage_interest": truth["box1_mortgage_interest"],
        "box2_outstanding_principal": money(principal),
        "calendar_year": str(ENGAGEMENT_YEAR),
    }
    return fill_form("1098", values), truth


def property_tax_letter(person: Person) -> tuple[bytes, dict]:
    pdf = letter_pdf(
        [
            "Example County Treasurer",
            "Real Property Tax Statement - Second Half 2026",
            "",
            f"Owner: {person.name}",
            f"Property: {person.street}, {person.city}, {person.state} {person.zip}",
            "Parcel: 000-000000-00",
            "",
            "Amount due: 1,482.16",
            "Due date: January 31, 2027",
            "",
            "This statement is not a federal tax form.",
        ]
    )
    return pdf, {}


# --- The demo set ----------------------------------------------------------------------


@dataclass(frozen=True)
class Doc:
    client_id: str
    filename: str
    form_type: str  # ground truth; "other" for non-tax documents
    case: str  # what this file is meant to exercise
    pdf: bytes
    truth: dict


def build_docs() -> list[Doc]:
    p, y = PEOPLE, PAYERS
    docs: list[Doc] = []

    def add(client_id, filename, form_type, case, built):
        docs.append(Doc(client_id, filename, form_type, case, built[0], built[1]))

    # C001: everything arrived, clean.
    add("C001", "W2_2026_Northwind.pdf", "W-2", "clean", w2(p["C001"], y["northwind"], "52340"))
    add("C001", "1099-INT First Harbor.pdf", "1099-INT", "clean",
        f1099_int(p["C001"], y["harbor"], "318.42"))

    # C002: sent the W-2 only; two forms missing.
    add("C002", "w2 final FINAL.pdf", "W-2", "clean", w2(p["C002"], y["cedar"], "88150"))

    # C003: a poor phone scan of the W-2.
    c003 = w2(p["C003"], y["bluepeak"], "121400")
    add("C003", "scan0001.pdf", "W-2", "noisy_scan", (scan(c003[0], seed=3, noisy=True), c003[1]))
    add("C003", "1099nec_larkspur.pdf", "1099-NEC", "clean",
        f1099_nec(p["C003"], y["larkspur"], "7200"))

    # C004: uploaded last year's W-2.
    add("C004", "IMG_2231.pdf", "W-2", "wrong_year",
        w2(p["C004"], y["northwind"], "61020", year=2025))
    add("C004", "granite 1099int.pdf", "1099-INT", "clean",
        f1099_int(p["C004"], y["granite"], "96.10"))

    # C005: a W-2 whose Social Security tax does not tie to its wages (digits transposed).
    add("C005", "W-2 Maple Street.pdf", "W-2", "tie_out_failure",
        w2(p["C005"], y["maple"], "43800", ss_tax_override="2175.60"))
    add("C005", "FirstHarbor_1099INT_2026.pdf", "1099-INT", "clean",
        f1099_int(p["C005"], y["harbor"], "41.07"))

    # C006: uploaded the same W-2 twice.
    c006 = w2(p["C006"], y["bluepeak"], "97500")
    add("C006", "bluepeak_w2.pdf", "W-2", "clean", c006)
    add("C006", "bluepeak_w2 (1).pdf", "W-2", "duplicate", c006)
    add("C006", "Orchard 1099-NEC.pdf", "1099-NEC", "clean",
        f1099_nec(p["C006"], y["orchard"], "15300"))

    # C007: a non-tax document and a form the extractor has no model for.
    add("C007", "orchard nec.pdf", "1099-NEC", "clean",
        f1099_nec(p["C007"], y["orchard"], "28750"))
    add("C007", "Document_20270114.pdf", "other", "not_a_tax_form",
        property_tax_letter(p["C007"]))
    add("C007", "mortgage 1098.pdf", "1098", "unsupported_form",
        f1098(p["C007"], y["granite"], "8412.77", "214300"))

    # C008: a good flatbed scan; should be read without trouble.
    c008 = w2(p["C008"], y["cedar"], "73900")
    add("C008", "scan0002.pdf", "W-2", "clean_scan",
        (scan(c008[0], seed=8, noisy=False), c008[1]))
    add("C008", "Summit 1099-DIV.pdf", "1099-DIV", "clean",
        f1099_div(p["C008"], y["summit"], "1240.55", "980.20"))
    return docs


CHECKLIST = [
    ("C001", "W-2", "northwind"), ("C001", "1099-INT", "harbor"),
    ("C002", "W-2", "cedar"), ("C002", "1099-DIV", "summit"), ("C002", "1099-INT", "harbor"),
    ("C003", "W-2", "bluepeak"), ("C003", "1099-NEC", "larkspur"),
    ("C004", "W-2", "northwind"), ("C004", "1099-INT", "granite"),
    ("C005", "W-2", "maple"), ("C005", "1099-INT", "harbor"),
    ("C006", "W-2", "bluepeak"), ("C006", "1099-NEC", "orchard"),
    ("C007", "1099-NEC", "orchard"), ("C007", "1098", "granite"),
    ("C008", "W-2", "cedar"), ("C008", "1099-DIV", "summit"),
]


def write_all(firm_dir: Path) -> list[Doc]:
    inbox = firm_dir / "inbox"
    if inbox.exists():
        shutil.rmtree(inbox)
    docs = build_docs()
    for doc in docs:
        target = inbox / PEOPLE[doc.client_id].folder / doc.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(doc.pdf)

    with (firm_dir / "clients.csv").open("w", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["client_id", "display_name", "email", "preparer_id", "folder"])
        for person in PEOPLE.values():
            out.writerow(
                [person.client_id, person.name, person.email, person.preparer_id, person.folder]
            )

    with (firm_dir / "checklist.csv").open("w", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["client_id", "form_type", "payer_name", "payer_ein", "required"])
        for client_id, form_type, payer_key in CHECKLIST:
            payer = PAYERS[payer_key]
            out.writerow([client_id, form_type, payer.name, payer.ein, "true"])

    manifest = {
        "engagement_year": ENGAGEMENT_YEAR,
        "note": "Synthetic ground truth for tests. Contains full fake identifiers.",
        "recipient_tins": sorted(person.ssn for person in PEOPLE.values()),
        "documents": [
            {
                "client_id": doc.client_id,
                "path": f"inbox/{PEOPLE[doc.client_id].folder}/{doc.filename}",
                "sha256": hashlib.sha256(doc.pdf).hexdigest(),
                "form_type": doc.form_type,
                "case": doc.case,
                "fields": doc.truth,
            }
            for doc in docs
        ],
    }
    (firm_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return docs


# --- The hosted trial's sample pack ----------------------------------------------------

WEB = ROOT / "web"
HOSTED = ROOT / "src" / "taxdoc_intake" / "hosted"
TRIAL_PERSON = Person(
    "S001", "Taylor", "Morgan", "000-99-0009", "100 Sample Pack Ln", "Columbus", "OH", "43004",
    "prep-01",
)
TRIAL_CHECKLIST = [
    ("W-2", "northwind"), ("1099-INT", "harbor"), ("1099-DIV", "summit"), ("1099-NEC", "orchard"),
]


def write_trial_pack() -> int:
    """Sample documents for one fixed client, for a reviewer to upload on the trial page."""
    person, y = TRIAL_PERSON, PAYERS
    pack = [
        ("1-w2-northwind.pdf", "W-2", "W-2 from Northwind Logistics",
         w2(person, y["northwind"], "64250")),
        ("2-1099-int-first-harbor.pdf", "1099-INT", "1099-INT from First Harbor Bank",
         f1099_int(person, y["harbor"], "212.38")),
        ("3-1099-div-summit.pdf", "1099-DIV", "1099-DIV from Summit Brokerage",
         f1099_div(person, y["summit"], "905.10", "640.00")),
        ("4-1099-nec-orchard.pdf", "1099-NEC", "1099-NEC from Orchard Media",
         f1099_nec(person, y["orchard"], "9800")),
        ("5-w2-last-year.pdf", "W-2", "Last year's W-2, uploaded by mistake",
         w2(person, y["northwind"], "61900", year=2025)),
        ("6-w2-does-not-tie.pdf", "W-2", "A W-2 whose Social Security tax does not match its wages",
         w2(person, y["cedar"], "38400", ss_tax_override="2830.80")),
        ("7-property-tax-statement.pdf", "other", "A county property tax statement, not a tax form",
         property_tax_letter(person)),
    ]
    samples = WEB / "samples"
    if samples.exists():
        shutil.rmtree(samples)
    samples.mkdir(parents=True)
    truth = {}
    for name, form_type, _label, (pdf, fields) in pack:
        (samples / name).write_bytes(pdf)
        truth[hashlib.sha256(pdf).hexdigest()] = {
            "form_type": form_type,
            "fields": fields | ({"recipient_tin": person.ssn} if fields else {}),
        }
    index = [{"name": name, "label": label} for name, _f, label, _b in pack]
    (samples / "index.json").write_text(json.dumps(index, indent=2) + "\n")

    firm = HOSTED / "trial-firm"
    firm.mkdir(parents=True, exist_ok=True)
    with (firm / "clients.csv").open("w", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["client_id", "display_name", "email", "preparer_id", "folder"])
        out.writerow([person.client_id, person.name, person.email, person.preparer_id, "S001"])
    with (firm / "checklist.csv").open("w", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(["client_id", "form_type", "payer_name", "payer_ein", "required"])
        for form_type, payer_key in TRIAL_CHECKLIST:
            out.writerow(
                [person.client_id, form_type, PAYERS[payer_key].name, PAYERS[payer_key].ein, "true"]
            )
    # Ground truth for the local preview's simulated reader. Never served to a browser.
    (HOSTED / "preview_truth.json").write_text(json.dumps(truth, indent=2, sort_keys=True) + "\n")
    return len(pack)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--firm-dir", default=str(ROOT / "firms" / "demo-firm"))
    args = parser.parse_args()
    firm_dir = Path(args.firm_dir)
    firm_dir.mkdir(parents=True, exist_ok=True)
    docs = write_all(firm_dir)
    print(f"Wrote {len(docs)} documents for {len(PEOPLE)} clients under {firm_dir}")
    print(f"Wrote {write_trial_pack()} sample documents for the hosted trial under {WEB}")


if __name__ == "__main__":
    main()
