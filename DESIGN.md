# taxdoc-intake — Technical Design

Status: **build in progress.** Built and tested offline: the pipeline, the two Claude steps (email draft and triage), the trial page and API with delete on command, the Lambda handler, and the Terraform module (validated, never applied). Not yet run against AWS or the Claude API. Still to do once AWS access is given: record real Textract responses and write the field mapping tables from them. Google adapters are not built.

A reference implementation showing how a small CPA firm can automate tax-season document intake by assembling Google Drive, Amazon Textract, Google Sheets, Gmail and the Claude API with thin glue code and deterministic checks. Synthetic data only. Not tax or legal advice.

---

## 1. Problem statement and baseline

A small firm receives client tax documents by email and upload. Staff rename and sort PDFs by hand, compare them against what the client sent last year, track gaps in a spreadsheet, and write chase emails one at a time. The work is repetitive, error-prone, and peaks exactly when staff time is scarcest.

### Current-state process map

Times are **illustrative assumptions per client, per intake touch**, not measurements. They are the defaults for the "minutes saved" KPI and are configurable per firm.

| # | Step | Who | Est. min | Failure mode |
|---|------|-----|---------:|--------------|
| 1 | Download attachments / open upload folder | Admin | 2 | Missed email, wrong client folder |
| 2 | Open each PDF, rename, file by type | Admin | 3 | Inconsistent names, misfiled docs |
| 3 | Compare against last year's document list | Admin / preparer | 4 | Missed gap, wrong-year doc accepted |
| 4 | Update tracking spreadsheet | Admin | 2 | Stale or contradictory status |
| 5 | Write and send chase email | Admin / preparer | 4 | Vague ask, duplicate or forgotten chase |
| | **Total** | | **15** | |

### Target state

| Step | Automated | Human |
|------|-----------|-------|
| Classify and extract | Yes, by an off-the-shelf document-intelligence model | — |
| Validate | Yes, deterministic rules | Reviews only `needs_review` items |
| Reconcile against checklist | Yes | — |
| Update tracker | Yes | Reads it |
| Triage of flagged documents | AI suggests what the document is | Reviewer decides; the suggestion changes nothing |
| Chase email | Drafted, AI-worded with a fixed-template fallback | **Approves and sends** |
| Audit trail | Every decision logged | — |

Assumed review time after automation: 2 min per client plus 3 min per flagged document (configurable).

---

## 2. Architecture

There are four run modes over one pipeline. The pipeline core does no I/O; adapters do. The two AI calls (§5) run after the core, on its results, and cannot change them.

| Mode | Storage | Extraction | Tracker | Email | Auth |
|------|---------|------------|---------|-------|------|
| `offline` (default) | Local folders | Recorded extractor responses | CSV + JSON | `.eml` files in an outbox folder | None |
| `google` | Drive | Amazon Textract, live | Sheets | Gmail drafts | Google OAuth desktop flow, run from a staff machine; a named local AWS profile for Textract |
| `hosted` trial | Browser upload to S3 through a presigned link | Amazon Textract, live | Live status and results web page | No email. The drafted reminder is shown on the page as the last step | Private link plus access code; closes after 7 days |
| production (design only) | n8n Drive node | Amazon Textract, called from Lambda | n8n Sheets node | n8n Gmail node | n8n-held Google credentials; Lambda's IAM role reaches only Textract and the firm's bucket |

### (a) Local / offline

```mermaid
flowchart LR
    subgraph Inputs
        F["firms/demo-firm/inbox/<br/>one folder per client"]
        C["checklist.csv<br/>clients.csv<br/>firm.toml"]
    end

    DI["Amazon Textract (Analyze Lending)<br/>reads from an S3 staging bucket"]

    subgraph Core["Pipeline core (pure, deterministic)"]
        H["hash + dedupe"]
        M["map vendor fields<br/>to our schema"] --> V["validator<br/>+ cross-checks"]
        V --> R["reconciler"]
    end

    H -->|"new files, via ExtractorAdapter"| DI
    DI -->|"form type, fields, confidence"| M

    subgraph Outputs["out/demo-firm/"]
        D["documents/*.json"]
        TR["tracker/*.csv"]
        E["outbox/*.eml (drafts)"]
        A["audit.jsonl"]
        KP["kpis.json + console"]
    end

    F -->|StorageAdapter| H
    C --> R
    V --> D
    R -->|TrackerAdapter| TR
    R -->|EmailAdapter| E
    V -.->|"flagged docs, masked text"| AI["Claude API<br/>triage note + email wording"]
    AI -.->|"suggestion"| TR
    AI -.->|"wording"| E
    Core -.every decision.-> A
    R --> KP
```

`google` mode is the same diagram with the three adapters swapped for Drive, Sheets and Gmail-draft implementations. In offline mode the extractor adapter replays recorded responses, so no cloud account is needed.

### (b) Production (per firm)

```mermaid
flowchart TB
    subgraph Firm["One deployment per firm — own credentials, own data"]
        DR["Google Drive<br/>client folders"] -->|upload trigger| N["n8n workflow<br/>(self-hosted)"]
        N -->|"1. PDF bytes + client_id"| L["AWS Lambda<br/>taxdoc_intake core"]
        L -->|"staged PDF"| DI["Amazon Textract<br/>same AWS account"]
        L -->|"document result"| N
        L --> S3[("S3 bucket, SSE-KMS<br/>staged PDFs, results, audit log")]
        N -->|"2. reconcile(client_id, checklist)"| L
        L -->|"tracker rows + draft payload"| N
        N --> SH["Google Sheets tracker"]
        N --> GM["Gmail DRAFT"]
        GM --> HU["Staff member<br/>reviews and sends"]
    end
    L -.->|"email wording: form-type names only<br/>triage: masked text of flagged docs"| CL["Claude API"]
```

Design points:

- **Lambda is a function of its inputs.** It receives bytes and returns JSON. It holds no Google credentials, so a compromise of the function does not expose the firm's mailbox or Drive. Its IAM role reaches only Textract and the firm's bucket.
- **n8n over Make** as the default: n8n can be self-hosted, so client documents transit only firm-controlled infrastructure. A hosted orchestrator is an additional service provider handling tax return information (see §7). Make would work with the same Lambda contract.
- **Per-firm isolation is by deployment**, not by tenant ID: separate stack, bucket, KMS key, n8n instance and Google credentials. Ideally a separate AWS account. The hosted trial's Terraform module (§2c) is the starting point for that per-firm stack: one variables file per firm.
- **S3 is a staging step, not the intake.** Clients and staff still use Drive. Textract's Analyze Lending reads from S3, so each new PDF is copied to a private, encrypted bucket, deleted after its job, and covered by a lifecycle rule as backstop.
- Synchronous Lambda payloads are capped at 6 MB; larger files would go through S3 and are out of scope for v1.
- **Production is designed here but not built in the one-day plan** (§10).

### (c) Hosted trial

A private link a reviewer can open for one week to try the pipeline without a Google or AWS account: read the design, upload a few PDFs, and watch each one move through the system.

```mermaid
flowchart LR
    B["Reviewer's browser"] -->|"access code"| L["Lambda behind a function URL<br/>serves the page and the API"]
    B -->|"presigned upload"| S[("S3 trial bucket, SSE-KMS<br/>everything deleted after 24 h")]
    L -->|"start job, poll"| TX["Amazon Textract"]
    TX -->|"reads staged PDF"| S
    L -.->|"triage + wording"| CL["Claude API"]
    L -->|"results JSON per session"| S
    L -->|"stage status as it runs, then masked fields,<br/>flags, missing items, draft text"| B
```

- **Same core, different edges.** The upload replaces Drive and the results page replaces Sheets and Gmail. Mapping, validation and reconciliation are the code the other modes run.
- **A fixed sample client.** The page offers a pack of synthetic documents and reconciles uploads against that client's checklist. Leaving one document out shows the missing item and the drafted reminder.
- **The page shows the design.** The architecture diagram sits above the upload control, so a reviewer sees what the system is before using it.
- **Live status in place of email.** Each uploaded document gets a row of stages matching the diagram: uploaded, staged in S3, read by Textract, fields mapped, checks run, reconciled, then accepted or flagged with its reason. The Lambda writes a status file after every stage and the page polls it every two seconds. The last step shows the reminder the system would draft. No email is sent and no mailbox is connected.
- **Synthetic documents only.** The page says so above the upload control and links the sample pack. This cannot be enforced technically, which is why retention is short: uploads, results and logs of a session are deleted after 24 hours by a bucket lifecycle rule.
- **Open for one week.** The stack takes a closing date as a parameter. After it, every endpoint answers "this trial has closed" and accepts no uploads; the teardown command then removes the stack.
- **Not open to the internet at large.** The page needs an access code. Sessions are random, unguessable ids, and results are readable only with the session id.
- **Bounded cost.** PDF only, 5 MB per file, 10 files per session, a daily page cap checked before any Textract call, and an AWS budget alarm.
- **Nothing deployment-specific in the repository.** The Terraform module takes variables and hard-codes no account id, region or bucket name. Terraform generates the access code and stores it in SSM Parameter Store. The deployed URL, `terraform.tfvars` and the state files are never committed (§7).
- **Deployable in anyone's AWS account.** One folder holds the code and the infrastructure. The steps are: copy `terraform.tfvars.example` to `terraform.tfvars` and set a region, closing date and alert email; run `make deploy`, which builds the Lambda zip and applies the module; read the trial URL and access code from the outputs. `make destroy` removes everything. Requirements: Terraform, Python, AWS credentials, Amazon Bedrock access to the Claude model, and a region where Textract's Analyze Lending is available. `make purge` deletes every uploaded and staged file on command.
- **Lambda packaging.** The zip is built for Lambda's Linux runtime, not the deployer's machine, because the Claude SDK pulls in compiled dependencies. `make build` handles this, so a deploy from macOS works.

---

## 3. Components and module layout

```
taxdoc-intake/
├── src/taxdoc_intake/
│   ├── __main__.py            # CLI: run, generate-demo
│   ├── pipeline.py            # orchestrates stages for one firm; no I/O of its own
│   ├── config.py              # firm.toml loading + validation (stdlib tomllib)
│   ├── models.py              # frozen dataclasses (§4)
│   ├── serialize.py           # canonical JSON: sorted keys, Decimal as string
│   ├── redact.py              # SSN/TIN masking, applied at every output sink
│   ├── mapping.py             # vendor field names -> our schema, one table per form type
│   ├── validate.py            # confidence, format checks, arithmetic cross-checks
│   ├── reconcile.py
│   ├── report.py              # KPIs
│   ├── audit.py               # append-only JSONL, hash-chained
│   ├── email/
│   │   ├── fixed.py           # string.Template, the fallback
│   │   └── llm.py             # AI wording, on by default
│   ├── triage.py              # AI suggestion for flagged documents; never changes a status
│   ├── adapters/
│   │   ├── base.py            # Storage, Extractor, Tracker and Email adapter protocols
│   │   ├── local.py
│   │   ├── google.py          # Drive, Sheets, Gmail drafts
│   │   ├── textract.py        # extractor: Amazon Textract Analyze Lending, via an S3 staging bucket
│   │   └── recorded.py        # extractor: replays saved responses (offline, tests, CI)
│   ├── lambda_handler.py      # thin wrapper, production only
│   └── hosted/
│       ├── handler.py         # hosted trial: page, session, upload links, run, results
│       └── page.html          # design diagram, upload control, sample pack link, live stage status, results
├── infra/terraform/
│   ├── main.tf                # Lambda + function URL, trial bucket + lifecycle rule, IAM, budget alarm
│   ├── variables.tf           # region, name prefix, closing date, limits, alert email
│   ├── outputs.tf             # trial URL, access code (sensitive)
│   └── terraform.tfvars.example
├── Makefile                   # build (Lambda zip), deploy, destroy
├── tools/generate_synthetic.py
├── firms/demo-firm/           # firm.toml, clients.csv, checklist.csv, email template
├── fixtures/extractor/        # recorded responses for the synthetic demo set, keyed by SHA-256
├── tests/
├── .github/workflows/ci.yml
├── .env.example  .gitignore  LICENSE  README.md  DESIGN.md
```

| Component | Responsibility | Key rule |
|-----------|----------------|----------|
| **Adapters** | List/fetch documents; write tracker; create draft | `EmailAdapter` exposes `create_draft` only. No send method exists anywhere; a test asserts it. |
| **Extractor** | Copies each new PDF to a private S3 staging bucket and runs Amazon Textract's Analyze Lending on it. Textract reads digital and scanned pages, classifies each page by form type and returns named fields with a confidence score and page location. | Behind `ExtractorAdapter`, so the vendor can be swapped. The raw response is held in memory only, and the staged PDF is deleted after its job. |
| **Mapping** | One table per supported form type, from the vendor's field names to ours. Parses amounts as strict decimals and masks the recipient TIN at this point. | A form type with no table → `unknown_form`. More than one form in a file (e.g. a consolidated brokerage 1099) → `multiple_forms`. A missing value is `null`, never guessed. |
| **Validator** | Field confidence against the firm's threshold, EIN format, masked TIN, required fields, tax year = engagement year, duplicate by SHA-256. Arithmetic cross-checks where a form allows one: on a W-2, box 4 must equal 6.2% of box 3, and box 6 must equal 1.45% of box 5 when box 5 is $200,000 or less, each within $1. | Any failure → `needs_review` with a reason code. Nothing is accepted on the model's word alone. |
| **Reconciler** | Match accepted documents to checklist items by form type + payer EIN, falling back to normalized payer name (exact match after normalization, no fuzzy matching). | A `needs_review` document never satisfies an item, and its item is **not** chased as missing. |
| **Reporter** | KPIs (§8). | Timings live here, never in document output. |
| **Audit log** | One JSONL line per decision. | Written before the tracker or any draft. |
| **AI assist** | Words the reminder email. Suggests a form type and a one-line note for documents the rules could not place. | Runs after the core. Its output goes to the tracker and the draft only. It never sets a status, fills a field or satisfies a checklist item. |

Versioning: each document result records the extractor used and the page type it reported, plus a `mapping_version` for our own field table. The model version Textract reports for the job is written to the audit log.

---

## 4. Data models

All models are frozen dataclasses. Amounts are `Decimal`, serialized as strings.

### Firm config — `firms/<firm_id>/firm.toml`

```toml
firm_id = "demo-firm"
engagement_year = 2026
mode = "offline"                      # offline | google

[storage]
inbox = "firms/demo-firm/inbox"       # or drive_folder_id
[checklist]
source = "firms/demo-firm/checklist.csv"   # or sheet tab
[tracker]
output = "out/demo-firm/tracker"      # or sheet_id
split_by_role = false
[email]
template = "firms/demo-firm/reminder.txt"
[ai]
email_wording = true                  # false = fixed template only
triage = true                         # false = no suggestions for flagged documents
[extractor]
provider = "recorded"                 # recorded | textract
staging_bucket = ""                   # required when provider = "textract"
min_field_confidence = 0.80           # Textract's 0-100 score is normalized to 0-1
[kpi]
manual_minutes_per_client = 15
review_minutes_per_client = 2
review_minutes_per_flagged_doc = 3
extractor_price_per_page = 0.00       # set from the vendor's current price list

[[staff]]
id = "prep-01"
role = "preparer"                     # preparer | manager | partner
```

### Client roster and checklist

| File | Columns |
|------|---------|
| `clients.csv` | `client_id, display_name, email, preparer_id, folder` |
| `checklist.csv` | `client_id, form_type, payer_name, payer_ein (optional), required` |

The checklist is derived from the prior year's received documents. Building it from prior-year data is out of scope; the demo ships one.

### Extracted document

```json
{
  "schema_version": "1",
  "firm_id": "demo-firm",
  "client_id": "C003",
  "sha256": "9f2c…",
  "form_type": "W-2",
  "status": "accepted",
  "reasons": [],
  "extractor": "textract-analyze-lending",
  "page_type": "W_2",
  "page_type_confidence": "0.99",
  "mapping_version": "w2/1",
  "tax_year": 2026,
  "fields": {
    "employer_ein": {
      "value": "00-1234567",
      "provenance": {"page": 1, "bbox": ["36.00","96.00","140.00","108.00"],
                     "vendor_field": "EMPLOYER_EIN", "confidence": "0.98"}
    },
    "employee_ssn": { "value": "***-**-0042", "provenance": { "…": "…" } },
    "box1_wages":   { "value": "52340.00",   "provenance": { "…": "…" } }
  }
}
```

No timestamps, durations or host details appear in this file, which is what makes it byte-comparable (§6, determinism). AI output never appears in it either: triage suggestions are written to `triage/<sha256>.json` and the tracker.

`status`: `accepted | needs_review | duplicate`.
Reason codes: `unknown_form`, `multiple_forms`, `low_confidence`, `required_field_missing`, `amount_unparseable`, `ein_invalid`, `tax_year_mismatch`, `cross_check_failed`, `extractor_unavailable`, `duplicate_cross_client`, `unreadable_pdf`, `exception`.

The page type and vendor field name shown above are illustrative; the mapping tables are written against Textract's actual response at build time.

### Fields per form type

`*` = required. Every type also has `tax_year*` and a masked recipient TIN.

| Form | Fields |
|------|--------|
| W-2 | employer_ein\*, employer_name\*, box1_wages\*, box2_federal_withheld\*, box3_ss_wages, box4_ss_tax, box5_medicare_wages, box6_medicare_tax, box16_state_wages, box17_state_tax |
| 1099-INT | payer_tin\*, payer_name\*, box1_interest\*, box3_us_treasury_interest, box4_federal_withheld, box8_tax_exempt_interest |
| 1099-DIV | payer_tin\*, payer_name\*, box1a_ordinary_dividends\*, box1b_qualified_dividends, box2a_capital_gain_distributions, box4_federal_withheld |
| 1099-NEC | payer_tin\*, payer_name\*, box1_nonemployee_compensation\*, box4_federal_withheld |
| 1098, 1098-T, Schedule K-1 | **Not supported in v1.** Analyze Lending does not appear to cover them (to verify at task 4). Flagged `unknown_form`, with an AI triage suggestion for the reviewer. |

Each field is filled from the extractor's result through `mapping.py`. A field the model does not return is treated as blank.

### Tracker

The tracker carries **status only — no amounts and no TINs.**

| Tab / file | Audience | Row | Columns |
|------------|----------|-----|---------|
| `Documents` | manager | per document | client_id, sha256 (short), form_type, payer_name, status, reasons, matched_item, ai_suggestion |
| `Clients` | manager | per client | client_id, preparer_id, expected, received, missing, needs_review, status, missing_items, draft_key |
| `Preparer-<id>` | preparer | per assigned client | same as `Clients`, filtered |
| `Summary` | partner | per firm | clients by status, docs processed, auto-accept rate, minutes saved |

Client status: `needs_review` if any document is flagged, else `waiting_on_client` if anything is missing, else `complete`.

**Tabs are a convenience, not access control** — anyone who can open the spreadsheet sees every tab. `split_by_role = true` writes one file per preparer plus a manager file and a partner file, to be shared separately. Offline mode always writes separate CSVs.

### Audit log entry — `audit.jsonl`

```json
{"ts":"2027-02-03T15:04:05Z","run_id":"…","firm_id":"demo-firm","client_id":"C003",
 "sha256":"9f2c…","stage":"validate","page_type":"W_2","mapping_version":"w2/1",
 "decision":"needs_review","reason":"tax_year_mismatch","actor":"system","prev_hash":"…"}
```

Append-only. `prev_hash` chains each entry to the one before it, so edits are detectable. AI calls are logged with `"actor":"ai"` and the model id.

---

## 5. Which tool reads the document, and why

The design buys the reading and owns the checking.

| | Prebuilt document model (this project) | General LLM | Hand-written rules |
|---|---|---|---|
| Fit for standard IRS forms | Built for them; returns named fields | Works, but the output shape has to be enforced | Works only on layouts someone has coded |
| Evidence per value | Page, location and a confidence score | None unless asked for, and then generated | Page, box and rule id |
| Wrong amounts | Possible; caught by the confidence threshold and cross-checks | Possible, with no signal | Fails visibly, but only on known layouts |
| Layout coverage | Broad across payroll and bank vendors | Broadest | Narrow |
| Build and upkeep | Configure, then map fields | Prompt and evaluation upkeep | A template per form and per layout |
| Data leaves the firm | Yes, to the firm's own AWS account | Yes, to the LLM vendor | No |
| Repeatable output | Expected for a fixed model version; not ours to guarantee | Can vary run to run | Byte-identical |

- **Why not hand-written rules.** Every payroll vendor lays out a W-2 differently. A template per layout is weeks of upkeep per firm and the opposite of a playbook that deploys at the next firm in days.
- **Why not a general LLM for the amounts.** It gives no per-field confidence or location, so a reviewer has less to check against, and a plausible wrong number arrives with no signal.
- **What stays deterministic.** The extractor proposes; plain code decides whether to believe it: the confidence threshold, format checks, the tax-year check and arithmetic cross-checks (§3). A wrong dollar figure flows into a tax return, so nothing is accepted on the model's word alone.

**Where an LLM would be appropriate:** non-standard layouts with no stable anchors — consolidated brokerage statements, K-1 footnotes and supplemental statements, handwritten notes, foreign documents. Even there: every value goes to human review, the vendor relationship is covered by the firm's security plan and §7216 analysis, and deterministic checks (totals, formats) still run on the output.

**Where AI is used here.** Two places. Both run on Claude through Amazon Bedrock (Haiku 5.5, the cheapest current model, by default), both sit outside the extraction path, and both end at a person. They are on in the deployed trial and switched on locally with `TAXDOC_AI=bedrock` in `.env`; `--no-ai` turns them off for a run. With them off, the reminder uses the fixed template and the offline quickstart needs no AWS access.

1. **Reminder wording.**
   - The model receives **form-type names and a count only** (e.g. `["W-2", "1099-INT"]`). No client name, payer name, amount or identifier.
   - It returns wording containing placeholders (`{client_name}`, `{items}`), filled locally.
   - Output is checked (placeholders present, no digits, length cap). Any failure or API error falls back to the fixed template.
2. **Triage of flagged documents.** This applies to documents flagged `unknown_form` or `multiple_forms`: the extractor read the text but found no single supported form.
   - The model receives the first page's text from the extractor's response, capped at 2,000 characters, after `redact.py` has masked SSN- and EIN-shaped strings. Names, addresses and amounts can still be present (§7).
   - It returns a suggested form type from a fixed list (or `other`) and a note of at most 200 characters, e.g. "Consolidated brokerage 1099: several forms in one PDF."
   - The note is rejected if it contains a dollar sign or a decimal or comma-grouped number, so no amount reaches the tracker.
   - The suggestion is written to the tracker's `ai_suggestion` column for the reviewer. It never changes a status, fills a field or satisfies a checklist item.
   - Any failure means no suggestion; the document stays `needs_review` as before.

Both paths are outside the determinism guarantee. `documents/` is byte-identical with AI on or off, and a test asserts it. The audit log records each AI call.

---

## 6. Error handling — fail closed at every stage

| Stage | Failure | Result |
|-------|---------|--------|
| Config | Missing or invalid field; path escapes the firm root | Run aborts before touching any document. Non-zero exit. |
| Fetch | Unreadable, encrypted or zero-byte file | `needs_review: unreadable_pdf` |
| Hash | Same SHA-256 already seen for this client | `duplicate`, points to the first copy, not reprocessed |
| Hash | Same SHA-256 under a different client of the same firm | Both `needs_review: duplicate_cross_client` (possible misfiling) |
| Extract | Extractor unreachable, times out or returns an error | `needs_review: extractor_unavailable` — the run still completes; retried next run |
| Map | No supported form type detected | `needs_review: unknown_form` |
| Map | More than one form detected in one file | `needs_review: multiple_forms` |
| Validate | Any mapped field below the confidence threshold | `needs_review: low_confidence` |
| Validate | An arithmetic cross-check fails | `needs_review: cross_check_failed` |
| Validate | Any other validator fails | `needs_review` with reason code |
| Any stage | Unhandled exception for one document | Caught per document → `needs_review: exception`. Exception class is logged, never raw document text. |
| Reconcile | Checklist missing for a client | Client `needs_review`; no draft |
| Tracker | Write fails | Run fails; **no drafts are created** |
| Email | Draft creation fails | Logged; tracker shows no `draft_key`; retried next run |
| AI wording | API error, missing key, or output fails its checks | Fixed template is used; logged |
| AI triage | API error, missing key, or output fails its checks | No suggestion; the document stays `needs_review` |

Supporting rules:

- **Order of writes:** audit log and document JSON first, then tracker, then drafts.
- **Re-runs are safe.** Each run recomputes from the folder state. Drafts are keyed by a hash of (client, missing items, template version); an unchanged key creates no second draft.
- **Determinism scope.** Everything after the extractor is deterministic: given the same extractor response, mapping, validation and reconciliation produce byte-identical output. The extractor is a vendor model and is not ours to guarantee, so its model version is recorded for each job. Timestamps and durations are confined to `audit.jsonl` and `kpis.json`. The test runs the pipeline twice over the demo set with recorded responses and compares the bytes of `documents/`.
- **Exit code** is 0 when documents are flagged — flags are the normal output. Non-zero means the run itself failed.

---

## 7. Security and compliance notes

**These are items for the firm to verify with qualified counsel. This is not legal advice.**

### PII handling

- Recipient SSNs/TINs are masked to the last 4 at the moment of capture; the full value is never stored in a model, file or log.
- `redact.py` scrubs SSN-shaped strings at every output sink (JSON, tracker, audit, console, exceptions) as a second layer — this also catches SSNs in client-supplied filenames.
- The extractor's raw response contains full identifiers. It is held in memory, mapped and discarded; it is never persisted or logged. Recorded responses exist only for the synthetic demo set.
- Two things leave the process: every new PDF goes in full to the firm's S3 staging bucket and Textract, and masked first-page text of flagged documents goes to AI triage (§5).
- A test scans every file under `out/` for each full fake SSN in the generator's manifest and fails if one appears.
- Synthetic identifiers use never-issued ranges: SSN area `000`, EIN prefix `00`. (`9xx` is avoided because it overlaps the ITIN range.) Emails use `example.com`.

### Data flow

| Data | Offline | `google` mode | Production |
|------|---------|---------------|------------|
| Source PDFs | Local disk; sent nowhere (recorded responses) | Drive → staff machine memory → firm S3 staging bucket → Amazon Textract | Drive → n8n → Lambda memory → firm S3 staging bucket → Amazon Textract |
| Extracted fields (amounts, masked TIN) | `out/<firm>/documents/` | Local disk | Firm S3 bucket, SSE-KMS |
| Tracker (status only) | CSV | Sheets | Sheets |
| Reminder draft (client name, missing items) | `.eml` | Gmail drafts | Gmail drafts |
| Audit log | Local JSONL | Local JSONL | Firm S3 bucket |
| Claude API, email wording | Form-type names and a count | Same | Same |
| Claude API, triage | Masked first-page text of flagged documents; names, addresses and amounts may remain | Same | Same |

### Google scopes

| API | Scope | Note |
|-----|-------|------|
| Drive | `drive.readonly` | `drive.file` cannot see files clients upload. This scope is broader than one folder. A service account shared on only the intake folder is the tighter production option. |
| Sheets | `drive.file` | Works if the tool creates the tracker spreadsheet itself, avoiding the all-spreadsheets scope. |
| Gmail | `gmail.compose` | **Google offers no drafts-only scope; this one also permits sending.** The guarantee that nothing is auto-sent is enforced in code (no send call exists) and by a test, not by the scope. |

### Multi-firm isolation

One firm per process. All paths resolve under the firm's root and are rejected otherwise. Token files, staging bucket and outputs are per firm. A test runs two firms and asserts neither firm's identifiers appear in the other's outputs. Production isolates by deployment (§2b).

### Secrets

`.env` only (`AWS_PROFILE`, `AWS_REGION`, `TAXDOC_AI`, `TAXDOC_AI_MODEL`); it holds no secrets. Claude is called through Amazon Bedrock with the same AWS access as Textract, so there is no Anthropic API key. AWS access uses a named local profile, never keys in the repository.

### Hosted trial

- **What stays out of the repository:** the deployed URL, the access code, the AWS account id, bucket names, `terraform.tfvars` and the Terraform state files (state is local and holds the generated access code). All are gitignored or held in SSM Parameter Store, and a test greps the tracked files for a 12-digit account id and the function-URL domain.
- **Who gets the link:** it is sent privately with the access code. Rotating the code in Parameter Store cuts off access without a redeploy, and the trial closes itself seven days after it opens.
- **What a reviewer can see:** only their own session's results, with recipient TINs masked as in every other mode.
- **Real documents:** the trial is for synthetic documents. If a reviewer uploads a real one, it is processed in the author's personal AWS account and sent to Textract and, if flagged, in masked form to the Claude API. That is a disclosure the reviewer's firm has not assessed, so the page states the rule plainly and everything is deleted after 24 hours.
- **Teardown:** one command removes the stack and empties the bucket once the review is over. `.env.example` is committed; `.env`, `credentials.json`, `token*.json`, `out/` and generated PDFs are gitignored.

### Regulatory items to verify

- **FTC Safeguards Rule (16 CFR Part 314).** Tax preparers are treated as financial institutions under GLBA. The rule calls for a written information security program (WISP), a designated qualified individual, risk assessment, access controls, encryption at rest and in transit, MFA, service-provider oversight, logging, disposal and incident response. Some requirements are relaxed for firms holding data on fewer than 5,000 consumers. Adopting this tool means adding Google Workspace, AWS, the orchestrator and (if enabled) the LLM vendor to the WISP's system inventory and vendor list. IRS Publications 4557 and 5708 are the usual starting points.
- **IRC §7216 and Treas. Reg. §301.7216.** Restricts a preparer's disclosure or use of tax return information without taxpayer consent, with exceptions including certain contractors and auxiliary service providers. Points to verify: whether each service provider falls within an exception; whether any processing occurs outside the United States (stricter consent rules); and whether a list of a client's missing forms is itself tax return information — the design assumes it may be, which is why the email-wording call receives no client-identifying data. AI triage is different: masked text of a flagged document is still tax return information, so a firm must confirm the vendor falls within an exception, or set `triage = false`.
- **Extractor data handling.** Whole documents, including SSNs, are staged in the firm's S3 bucket and read by Amazon Textract in the same account. Before real use, verify the region, how long Textract keeps job results, whether the account has opted out of AWS using its content to improve AI services, and the bucket's encryption, access policy and lifecycle rule.
- **Retention and disposal** of `out/` and the S3 bucket should follow the firm's record-retention policy. The tool does not delete anything.
- **State law** (breach notification, state preparer rules) is not addressed.

---

## 8. KPI definitions

Printed at the end of each run and written to `kpis.json`.

| KPI | Definition | Measured from |
|-----|------------|---------------|
| Documents processed | Files seen, excluding `duplicate` (duplicates reported separately) | Document results |
| Auto-accepted / needs_review | Count and percentage by status | Document results |
| Needs-review by reason | Count per reason code | Document results |
| Missing items by client | Required checklist items with no accepted match | Reconciler |
| Estimated staff minutes saved | `clients × manual − (clients × review + flagged_docs × review_per_flagged)`, floored at 0 | Config assumptions; printed alongside the result |
| Processing time per document | Median and max wall-clock seconds, including the extractor call | Monotonic timer around each document |
| Extractor pages and estimated cost | Pages sent × `extractor_price_per_page` | Extractor adapter; config |
| Field accuracy (demo only) | Extracted values equal to the generator's ground truth | `manifest.json` |

"Minutes saved" is an **estimate from stated assumptions**, never presented as a measurement. A firm should replace the defaults with its own timed baseline.

With demo defaults and 8 clients: `8 × 15 − (8 × 2 + flagged × 3)`.

---

## 9. Demo walkthrough (5 minutes)

| Time | Shot | Say |
|------|------|-----|
| 0:00–0:35 | A messy inbox folder: `scan0001.pdf`, `IMG_2231.pdf`, `w2 final FINAL.pdf`. A hand-kept spreadsheet. | The before state: 15 minutes per client of renaming, comparing and chasing. |
| 0:35–1:05 | README architecture diagram. | Off-the-shelf tools plus thin glue. A prebuilt model reads the forms, rules decide whether to believe it, and an LLM helps with triage and wording. |
| 1:05–1:50 | Terminal: `python -m taxdoc_intake run --firm demo-firm`. Output scrolls. | Live run on 8 fictional clients, all synthetic. |
| 1:50–2:50 | Open five flagged results: the noisy scan (low confidence), the wrong-year W-2, the W-2 whose Social Security tax does not tie to its wages, the duplicate, the unrecognizable document. Show a provenance block and the matching audit line. | It fails closed. Nothing is silently accepted, and every value traces to a box on a page. |
| 2:50–3:35 | Tracker: `Clients` tab, a preparer tab, the partner `Summary`. Point at the client missing two forms, then at the AI suggestion beside the unrecognized document. | Status at a glance; no amounts or SSNs in the tracker. AI tells the reviewer what the messy one probably is; it never accepts anything. |
| 3:35–4:05 | Gmail drafts folder: the reminder for that client. | An AI-worded draft. A person reads it and presses send. |
| 4:05–4:30 | KPI summary in the terminal. | The numbers, and the assumption behind "minutes saved." |
| 4:30–5:00 | Production diagram. | Per-firm deployment: Drive upload triggers n8n, extraction in Lambda, firm-owned credentials and data. |

---

## 10. Build plan

Each task ends with something runnable or a passing test.

| # | Task | Verify by | Est. |
|---|------|-----------|-----:|
| 1 | Scaffold: `pyproject.toml`, ruff, pytest, CI workflow, LICENSE, `.gitignore`, `.env.example` | CI green on an empty test | 30 m |
| 2 | Models, canonical serializer, `redact.py` | Unit tests: Decimal round-trip, masking | 40 m |
| 3 | Synthetic generator: fills the official IRS form PDFs for 8 clients, all messy cases, `manifest.json`, seeded and byte-stable | Run twice, identical hashes | 75 m |
| 4 | Extractor adapter: S3 staging, Textract Analyze Lending job and polling, plus record and replay of responses | One digital and one scanned form return a form type and fields; the same run replays offline | 60 m |
| 5 | Field mapping for W-2 and 1099-INT/DIV/NEC | One test per form type against manifest; unknown and multi-form cases | 45 m |
| 6 | Validators, including confidence threshold and W-2 cross-checks | Test per validator and reason code | 40 m |
| 7 | Reconciler | Tests: received, missing, needs_review, unexpected | 30 m |
| 8 | Audit log, local adapters, CLI, KPI report | `run --firm demo-firm` produces `out/` end to end | 45 m |
| 9 | Determinism, firm-isolation and no-SSN-in-output tests | All three pass | 20 m |
| 10 | AI email wording with fixed-template fallback | Draft `.eml` files; fallback test with the API mocked | 25 m |
| 11 | AI triage for flagged documents | With the API mocked: suggestion appears in the tracker; `documents/` bytes identical with AI on and off | 60 m |
| 12 | Google adapters: Drive, Sheets, Gmail drafts | Manual run against a test Google account | 60 m |
| 13 | README with diagram and screenshot placeholders | Fresh-clone quickstart timed under 5 minutes | 30 m |
| 14 | Hosted trial backend: Terraform module, Lambda packaging, access code, presigned uploads, run and results endpoints, a status write after every stage, limits | Deployed stack processes the sample pack end to end; a wrong access code and an oversized file are both refused | 90 m |
| 15 | Hosted trial page: design diagram, upload, live stage status per document, results view, sample pack download | A fresh browser session uploads three sample documents, watches each stage light up in turn, and sees fields, flags, the missing item and the draft | 75 m |
| 16 | Hosted trial hardening: seven-day closing date, lifecycle rule, budget alarm, repository leak test, teardown command | A past closing date refuses uploads; objects expire as configured; leak test passes; teardown leaves nothing behind | 30 m |
| | **Total** | | **≈ 12 h 35 m** |

This is two sessions. Cut line if it runs long: tasks 10–12 can move later without affecting the offline demo (tasks 1–9 and 13 ≈ 6 h 55 m). The AI shots in the demo depend on tasks 10 and 11; the Gmail-draft and Sheets shots depend on task 12. The hosted trial (tasks 14–16, 3 h 15 m) depends on tasks 1–11 and is independent of the Google adapters.

Not in the plan: the n8n workflow and the per-firm production deployment (design only), and a human-override mechanism for clearing `needs_review` items.

Prerequisites: an AWS account with Textract access and an S3 bucket for task 4; Amazon Bedrock access to the Claude model (Haiku 5.5 by default) for tasks 10 and 11; a Google Cloud project with an OAuth desktop client and a test Google account for task 12.

Known limitations to state in the README: accuracy is measured only on synthetic forms built from the official IRS PDFs, so real-world accuracy is the vendor model's and is unproven here. Real W-2s vary by payroll vendor, and substitute forms are common. Task 4 is also the main schedule risk: if the prebuilt models read the synthetic forms poorly, the generator has to change.

---

## 11. Open questions

Each has the default this design assumes. None blocks approval; say so if a default is wrong.

1. **Engagement year.** Assumed 2026 (the coming filing season), with the checklist based on 2025 and a 2025 W-2 as the wrong-year case.
2. **Form coverage on day one.** Assumed W-2, 1099-INT, 1099-DIV and 1099-NEC through Textract's Analyze Lending. 1098, 1098-T and Schedule K-1 are unsupported and go to review with an AI suggestion. Textract's Queries feature is the follow-up for 1098 and 1098-T.
3. **Production scope.** Assumed design-only: diagram and README section, no n8n workflow export or Lambda deploy files. Want a workflow JSON and a Dockerfile as a follow-up?
4. **n8n vs Make.** Assumed n8n, self-hosted, for the data-custody reason in §2. Is a hosted orchestrator preferred for the story you want to tell?
5. **Clearing `needs_review`.** Assumed out of scope for v1: a person fixes the cause (re-upload, correct file) and re-runs. The alternative is a reviewer-override column read back from the tracker and logged as a human decision.
6. **Role views.** Assumed tabs in one spreadsheet by default, with `split_by_role` for real separation. Is separate-files-by-default the better message for a security-minded audience?
7. **Wrong-year documents.** Assumed the checklist item stays `missing` and the draft asks for the correct year's form.
8. **Synthetic PDFs in git.** Assumed committed, together with the recorded extractor responses keyed by their SHA-256, so the quickstart is one step and the hashes always match.
9. **Extractor in the quickstart.** Assumed the quickstart replays recorded responses, so it needs no AWS account. The recordings are made once from a live Textract run on the synthetic set. The under-5-minutes claim depends on this.
10. **Repository name.** The spec says `taxdoc-intake`; the working folder is `deterministic-tax-intake`. Assumed `taxdoc-intake` for the repo and `taxdoc_intake` for the package.
11. **Google account for the demo.** Is there a test account and Cloud project available for task 12, or should the recording use offline outputs only?
12. **AI triage input.** Assumed the masked first page of a flagged document, capped at 2,000 characters, is acceptable to send for a synthetic-data demo, with `triage = false` as the per-firm off switch. The stricter alternative sends only the filename and the extractor's detected document type.
13. **Hosted trial and real documents.** Assumed synthetic documents only, stated on the page, with 24-hour deletion. Is that acceptable, or should the reviewer be told in the email as well?
14. **Repository visibility.** Assumed a public repository containing code and a parameterized template, with every deployment detail kept out. The alternative is a private repository shared by invitation.
15. **Extractor vendor.** Assumed Amazon Textract's Analyze Lending, because the author knows AWS well and it covers W-2 and the common 1099s. The trade is coverage: Azure AI Document Intelligence also has prebuilt 1098 and 1098-T models and is the alternative behind the same adapter. To verify at task 4: the exact page-type and field names in the response, that Analyze Lending has no 1098 model, price per page and data retention.
