"""One run for one firm: fetch, dedupe, extract, map, validate, reconcile, write.

Order of writes: audit log and document JSON first, then the tracker, then drafts.
If the tracker cannot be written, no drafts are created.
"""

from __future__ import annotations

import hashlib
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType

from . import models as m
from . import reminder, report
from .adapters.base import (
    DocumentRow,
    EmailAdapter,
    ExtractorAdapter,
    ExtractorUnavailable,
    SourceDocument,
    StorageAdapter,
    TrackerAdapter,
)
from .audit import AuditLog
from .config import FirmConfig
from .mapping import FormMap, map_extraction
from .pdftext import first_page_text, page_count
from .reconcile import reconcile_client
from .redact import clean_suggestion, mask_for_ai, scrub
from .serialize import canonical_bytes
from .validate import PAYER_NAME_FIELD, validate

# Called with a flagged document and the extractor's answer; returns a short suggestion.
Triage = Callable[[str], str]  # masked first-page text -> one line for the reviewer
# (form type, payer) pairs still missing, tax year, firm name -> subject, body
Wording = Callable[[list[tuple[str, str]], int, str], tuple[str, str]]
# Called with (stage, document) so a caller can show live progress.
Progress = Callable[[str, SourceDocument, str], None]


@dataclass(frozen=True)
class RunResult:
    documents: tuple[m.DocumentResult, ...]
    clients: tuple[m.ClientSummary, ...]
    summary: Mapping[str, str]
    draft_keys: Mapping[str, str]
    suggestions: Mapping[str, str]
    wording: Mapping[str, str]  # client id -> "ai" or "template"
    # What each AI call was given: document sha -> masked text, client id -> missing items.
    ai_seen: Mapping[str, object]


def _looks_like_pdf(data: bytes) -> bool:
    return len(data) > 0 and data[:1024].lstrip().startswith(b"%PDF")


def run(
    cfg: FirmConfig,
    *,
    storage: StorageAdapter,
    extractor: ExtractorAdapter,
    tracker: TrackerAdapter,
    email: EmailAdapter,
    clients: list[m.Client],
    checklist: list[m.ChecklistItem],
    tables: Mapping[str, FormMap],
    out_dir: Path,
    triage: Triage | None = None,
    wording: Wording | None = None,
    max_pages: int | None = None,
    progress: Progress | None = None,
    run_id: str | None = None,
) -> RunResult:
    out_dir = Path(out_dir)
    audit = AuditLog(
        out_dir / "audit.jsonl", run_id=run_id or uuid.uuid4().hex, firm_id=cfg.firm_id
    )

    def step(stage: str, source: SourceDocument, sha: str) -> None:
        if progress:
            progress(stage, source, sha)

    sources = [(s, hashlib.sha256(s.data).hexdigest()) for s in storage.list_documents()]
    owners: dict[str, set[str]] = defaultdict(set)
    for source, sha in sources:
        owners[sha].add(source.client_id)

    results: list[m.DocumentResult] = []
    extractions: dict[str, m.Extraction] = {}
    texts: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    seconds: list[float] = []
    pages_sent = 0

    for source, sha in sources:
        started = time.monotonic()
        base = m.DocumentResult(
            firm_id=cfg.firm_id,
            client_id=source.client_id,
            sha256=sha,
            filename=scrub(source.filename),
            status=m.NEEDS_REVIEW,
        )
        step("uploaded", source, sha)
        try:
            if (source.client_id, sha) in seen:
                result = replace(base, status=m.DUPLICATE, duplicate_of=sha)
            elif len(owners[sha]) > 1:
                # The same file under two clients is more likely misfiled than shared.
                result = replace(base, reasons=(m.DUPLICATE_CROSS_CLIENT,))
            elif not _looks_like_pdf(source.data):
                result = replace(base, reasons=(m.UNREADABLE_PDF,))
            elif max_pages and (pages := page_count(source.data)) is None:
                # We could not count the pages, so it is not sent to the paid reader.
                result = replace(base, reasons=(m.UNREADABLE_PDF,))
            elif max_pages and pages > max_pages:
                result = replace(base, reasons=(m.TOO_MANY_PAGES,))
            else:
                step("reading", source, sha)
                extraction = extractor.extract(source.data, sha)
                extractions[sha] = extraction
                texts[sha] = extraction.first_page_text
                pages_sent += max(1, len(extraction.pages))
                step("mapping", source, sha)
                mapped = map_extraction(extraction, tables)
                reasons = mapped.reasons
                if triage and not mapped.form_type and not texts[sha]:
                    texts[sha] = first_page_text(source.data)  # read locally, masked below
                if mapped.form_type:
                    step("checking", source, sha)
                    reasons, _details = validate(
                        mapped.form_type,
                        mapped.fields,
                        mapped.tax_year,
                        engagement_year=cfg.engagement_year,
                        min_confidence=cfg.min_field_confidence,
                        tolerance=cfg.cross_check_tolerance,
                        page_type_confidence=mapped.page_type_confidence,
                    )
                result = replace(
                    base,
                    status=m.NEEDS_REVIEW if reasons else m.ACCEPTED,
                    reasons=tuple(reasons),
                    form_type=mapped.form_type,
                    extractor=extraction.extractor,
                    page_type=mapped.page_type,
                    page_type_confidence=mapped.page_type_confidence,
                    mapping_version=mapped.mapping_version,
                    tax_year=mapped.tax_year,
                    fields=mapped.fields,
                )
                audit.write(
                    stage="extract",
                    decision="read",
                    client_id=source.client_id,
                    sha256=sha,
                    model_version=extraction.model_version,
                    page_type=mapped.page_type,
                )
        except ExtractorUnavailable as exc:
            result = replace(base, reasons=(m.EXTRACTOR_UNAVAILABLE,))
            audit.write(
                stage="extract", decision="failed", client_id=source.client_id, sha256=sha,
                reason=str(exc),
            )
        except Exception as exc:  # one bad document must not stop the run
            result = replace(base, reasons=(m.EXCEPTION,))
            audit.write(
                stage="document", decision="failed", client_id=source.client_id, sha256=sha,
                reason=type(exc).__name__,  # the class only; never document text
            )
        seen.add((source.client_id, sha))
        results.append(result)
        seconds.append(time.monotonic() - started)

        audit.write(
            stage="validate",
            decision=result.status,
            client_id=result.client_id,
            sha256=sha,
            reason=";".join(result.reasons) or None,
            mapping_version=result.mapping_version,
        )
        if result.status != m.DUPLICATE:
            path = out_dir / "documents" / result.client_id / f"{sha}.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(canonical_bytes(result))
        step("flagged" if result.status == m.NEEDS_REVIEW else result.status, source, sha)

    # AI triage: a suggestion for the reviewer. It cannot change anything above.
    suggestions: dict[str, str] = {}
    seen_triage: dict[str, str] = {}
    seen_wording: dict[str, list[tuple[str, str]]] = {}
    if triage:
        names = tuple(c.display_name for c in clients)
        for result in results:
            text = mask_for_ai(texts.get(result.sha256, ""), names)
            if text.strip() and set(result.reasons) & {m.UNKNOWN_FORM, m.MULTIPLE_FORMS}:
                seen_triage[result.sha256] = text
                try:
                    note = clean_suggestion(triage(text))
                except Exception as exc:
                    audit.write(
                        stage="triage", decision="failed", sha256=result.sha256, actor="ai",
                        client_id=result.client_id, reason=type(exc).__name__,
                    )
                    continue
                if note:
                    suggestions[result.sha256] = note
                    audit.write(
                        stage="triage", decision="suggested", sha256=result.sha256, actor="ai",
                        client_id=result.client_id,
                    )

    summaries = [reconcile_client(c, checklist, results) for c in clients]
    for s in summaries:
        audit.write(stage="reconcile", decision=s.status, client_id=s.client.client_id)

    template_text = cfg.email_template.read_text()
    pending = {
        s.client.client_id: (s, reminder.draft_key(s.client.client_id, s.missing, template_text))
        for s in summaries
        if s.status == m.CLIENT_WAITING and s.missing
    }
    draft_keys = {client_id: key for client_id, (_s, key) in pending.items()}

    matched = {
        x.sha256: f"{x.item.form_type} from {x.item.payer_name}"
        for s in summaries
        for x in s.matches
        if x.sha256
    }
    rows = [
        DocumentRow(
            result=r,
            payer_name=_payer_name(r),
            matched_item=matched.get(r.sha256, "") if r.status != m.DUPLICATE else "",
            ai_suggestion=suggestions.get(r.sha256, ""),
        )
        for r in results
    ]

    summary = report.compute(
        results, summaries, cfg.kpi, seconds_per_doc=seconds, pages_sent=pages_sent,
        drafts_created=len(pending),
    )
    # Tracker before drafts: if this raises, nothing has been drafted.
    tracker.write(rows, summaries, draft_keys, summary)
    audit.write(stage="tracker", decision="written")

    worded: dict[str, str] = {}
    for client_id, (s, key) in pending.items():
        subject, body = reminder.render(
            template_text, client=s.client, missing=s.missing, year=cfg.engagement_year,
            firm_name=cfg.firm_name,
        )
        worded[client_id] = "template"
        if wording:
            # The rules above decided what is missing. Claude writes the draft from that
            # list alone; we check the draft says exactly that, or keep the template.
            seen_wording[client_id] = [(i.form_type, i.payer_name) for i in s.missing]
            try:
                ai_subject, ai_body = wording(
                    seen_wording[client_id],
                    cfg.engagement_year,
                    cfg.firm_name,
                )
                reason = reminder.check_draft(ai_subject, ai_body, s.missing, cfg.engagement_year)
            except Exception as exc:
                reason = type(exc).__name__
            ok = not reason
            if ok:
                subject, body = ai_subject, reminder.fill_name(ai_body, s.client)
                worded[client_id] = "ai"
            audit.write(
                stage="wording", decision="used" if ok else "template", actor="ai",
                client_id=client_id, reason=reason or None,
            )
        try:
            created = email.create_draft(s.client, subject, body, key)
            decision = "created" if created else "unchanged"
        except Exception as exc:
            decision = "failed"
            audit.write(
                stage="draft", decision=decision, client_id=client_id, reason=type(exc).__name__
            )
            continue
        audit.write(stage="draft", decision=decision, client_id=client_id, draft_key=key)

    (out_dir / "kpis.json").write_bytes(canonical_bytes(summary))
    return RunResult(
        documents=tuple(results),
        clients=tuple(summaries),
        summary=MappingProxyType(summary),
        draft_keys=MappingProxyType(draft_keys),
        suggestions=MappingProxyType(suggestions),
        wording=MappingProxyType(worded),
        ai_seen=MappingProxyType({"triage": seen_triage, "wording": seen_wording}),
    )


def _payer_name(result: m.DocumentResult) -> str:
    key = PAYER_NAME_FIELD.get(result.form_type or "")
    value = result.fields[key].value if key and key in result.fields else None
    return value or ""
