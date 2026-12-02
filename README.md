# Tax document intake

Every tax season, staff at an accounting firm chase clients for documents. Someone opens each upload, works out which form it is, checks it is for the right year, ticks it off a list, and emails the client about what is still missing.

This project automates that intake. A client's PDFs are read by a bought document model, checked by rules, reconciled against the client's checklist, and turned into a status and a drafted reminder for a staff member to send.

**The model reads. The rules decide. A person sends.**

![The pipeline after a run with two flagged documents](docs/screenshots/04-pipeline-with-flagged-documents.png)

*The trial page after a real run. Each box lights up as documents reach it. Two of the three documents were flagged, so the amber path is lit and no reminder was drafted.*

## How it works

| Step | Who does it | What happens |
|---|---|---|
| Read | Amazon Textract (Analyze Lending) | Classifies each page and returns named values with a confidence score |
| Map | Our rules | Translates Textract's field names to ours. Nothing is inferred |
| Validate | Our rules | Confidence threshold, EIN format, tax year, and arithmetic tie-outs on a W-2 |
| Reconcile | Our rules | Matches accepted documents against the client's checklist and lists what is missing |
| Draft the reminder | Claude on Amazon Bedrock | Writes the email from the missing list alone. Our rules check the draft before it is kept |
| Triage | Claude on Amazon Bedrock | For a document the reader could not identify, writes one line of advice for the reviewer |
| Send | A staff member | The system only ever creates a draft |

Three design choices run through all of it:

- **Buy the reading, own the checking.** The document reader and the language model are off-the-shelf services. The code in this repository is the part that decides whether to believe them.
- **Fail closed.** Anything a stage cannot read or verify is flagged `needs_review` with a reason. A flagged document never satisfies a checklist item, and while anything is flagged the client is not sent a reminder.
- **No model accepts a document.** The same input always produces the same decision, and every decision is written to a hash-chained audit log.

## What the AI sees

The trial page shows, word for word, what each Claude call was given.

For the reminder, Claude receives the firm's name, the tax year and the list of missing items. It never sees the client's name, any amount, or anything from the uploaded documents. Our code fills in the client's first name afterwards, and keeps the draft only if it names exactly the missing items and contains no links or stray numbers. Otherwise a fixed template is used.

![Checklist result and the reminder Claude drafted, with what Claude was given](docs/screenshots/02-result-and-claude-draft.png)

For triage, Claude receives the first page of the unidentified document with every digit and the client's name masked. Its answer is advice only: it is stripped of links, labelled as unverified, and cannot change the document's status.

![A flagged property tax statement with Claude's advice and the masked text it was shown](docs/screenshots/05-flagged-document-with-claude-triage.png)

## When the numbers do not add up

A W-2 whose Social Security tax is not 6.2% of its Social Security wages is flagged, with the reader's values and confidence shown so a reviewer can see why.

![A W-2 flagged because its numbers do not tie out](docs/screenshots/06-flagged-w2-does-not-tie-out.png)

## Results on the demo set

The repository includes 17 synthetic documents for 8 fictional clients, built from official IRS forms with made-up data. Read by Amazon Textract:

| Outcome | Documents |
|---|---|
| Accepted, every value matching the generator's ground truth | 8 |
| Flagged as intended: wrong year, numbers that do not tie out, a noisy scan, an unsupported form, a non-tax document | 5 |
| Duplicate upload caught | 1 |
| Flagged, not intended: every 1099-NEC | 3 |

The 1099-NEC result is a real limit. Textract recognises the form, but on the December 2026 revision it returns the payer's name and the compensation amount only as unlabelled text. The system does not guess which value is which, so those documents go to a person.

Textract's responses for the demo set are recorded under `fixtures/extractor/`, so the tests and the offline run use real reader output without an AWS account.

## Run it locally

Requires Python 3.12.

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev,ai,aws,generator]"

make test     # 57 tests
make serve    # the trial page at http://127.0.0.1:8000/, access code: preview
```

The local page uses a simulated reader that knows only the sample pack, and keeps the two Claude steps off. Everything else is the real code.

To run the 17-document demo set against the recorded Textract responses:

```bash
.venv/bin/python -m taxdoc_intake run --firm demo-firm --no-ai
```

Results are written to `out/demo-firm/`: a tracker as CSV files, reminder drafts as `.eml` files, one JSON file per document, and the audit log.

## Deploy it to your own AWS account

The hosted trial is one Terraform module: a static page on S3 behind CloudFront, one Lambda with a function URL, and a private bucket for uploads and Textract staging.

Requires Terraform, AWS credentials, and Amazon Bedrock access to a Claude Haiku model.

```bash
cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars   # then edit
make deploy     # builds the Lambda package, applies the module, prints the link and access code
make purge      # deletes every uploaded and staged file now
make destroy    # removes everything the module created
```

After the first deploy, record the reader's responses for your own sample documents with `run --extractor textract --record`, and list the field names it returned with `python -m taxdoc_intake fields`.

## Guarding an open link

The trial was tested with hostile requests and files before it was shared. What is in place:

- **Access:** an access code, with ten wrong guesses locking that caller out for ten minutes.
- **Limits:** 5 MB and 3 pages per file, 10 files per session, one run per session, and a daily cap on pages sent to the paid reader.
- **Files:** uploads go straight to a private, encrypted bucket. They are deleted by the visitor's delete button, by `make purge`, or automatically after one day. Textract's staged copy is deleted after each read.
- **Privacy:** the recipient's SSN is masked at capture and never stored or returned in full.
- **Hostile input:** path traversal, malformed requests, renamed executables and decompression bombs are refused or flagged, and covered by regression tests.

## Honest status

- All data is synthetic. This has not processed a real client's documents.
- Four forms are supported: W-2, 1099-INT, 1099-DIV and 1099-NEC, with the 1099-NEC limit described above.
- The hosted trial stands in for a firm's tools. In a firm, uploads would arrive in a shared client folder and results would go to the firm's tracker and email drafts. Those adapters are not built.
- [DESIGN.md](DESIGN.md) is the original design record. Where it differs from this page, this page describes what exists.

## Repository layout

| Path | Contents |
|---|---|
| `src/taxdoc_intake/` | The pipeline: `mapping`, `validate`, `reconcile`, `reminder`, `audit`, `redact`, `ai` |
| `src/taxdoc_intake/adapters/` | Textract (live and recorded), local storage, CSV tracker, `.eml` drafts |
| `src/taxdoc_intake/hosted/` | The trial API, its Lambda handler and the local server |
| `web/` | The trial page and its sample documents |
| `infra/terraform/` | Everything the hosted trial needs in AWS |
| `firms/demo-firm/` | The synthetic demo set and its ground truth |
| `fixtures/extractor/` | Recorded Textract responses for the demo set |
| `tools/generate_synthetic.py` | Builds the synthetic documents from the IRS forms in `assets/irs/` |
| `tests/` | 57 tests |
