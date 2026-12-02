"""KPIs. Timings live here and in the audit log, never in document output."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from statistics import median

from . import models as m
from .config import Kpi


def compute(
    docs: Sequence[m.DocumentResult],
    summaries: Sequence[m.ClientSummary],
    kpi: Kpi,
    *,
    seconds_per_doc: Sequence[float] = (),
    pages_sent: int = 0,
    drafts_created: int = 0,
) -> dict[str, str]:
    processed = [d for d in docs if d.status != m.DUPLICATE]
    accepted = sum(1 for d in processed if d.status == m.ACCEPTED)
    flagged = sum(1 for d in processed if d.status == m.NEEDS_REVIEW)
    reasons = Counter(r for d in processed for r in d.reasons)
    clients = len(summaries)

    manual = clients * kpi.manual_minutes_per_client
    review = clients * kpi.review_minutes_per_client + flagged * kpi.review_minutes_per_flagged_doc
    saved = max(Decimal(0), manual - review)

    out = {
        "documents_processed": str(len(processed)),
        "duplicates": str(len(docs) - len(processed)),
        "auto_accepted": str(accepted),
        "needs_review": str(flagged),
        "auto_accept_rate": f"{(100 * accepted / len(processed)) if processed else 0:.0f}%",
        "clients": str(clients),
        "clients_complete": str(sum(1 for s in summaries if s.status == m.CLIENT_COMPLETE)),
        "clients_waiting_on_client": str(
            sum(1 for s in summaries if s.status == m.CLIENT_WAITING)
        ),
        "clients_needs_review": str(
            sum(1 for s in summaries if s.status == m.CLIENT_NEEDS_REVIEW)
        ),
        "missing_items": str(sum(len(s.missing) for s in summaries)),
        "drafts_created": str(drafts_created),
        "estimated_minutes_saved": format(saved, "f"),
        "estimated_minutes_saved_basis": (
            f"{clients} clients x {kpi.manual_minutes_per_client} min manual, less "
            f"{kpi.review_minutes_per_client} min review per client and "
            f"{kpi.review_minutes_per_flagged_doc} min per flagged document; "
            "an estimate from stated assumptions, not a measurement"
        ),
        "extractor_pages": str(pages_sent),
        "extractor_estimated_cost": format(pages_sent * kpi.extractor_price_per_page, "f"),
    }
    for code in sorted(reasons):
        out[f"needs_review_reason.{code}"] = str(reasons[code])
    if seconds_per_doc:
        out["seconds_per_document_median"] = f"{median(seconds_per_doc):.2f}"
        out["seconds_per_document_max"] = f"{max(seconds_per_doc):.2f}"
    return out


def console(summary: dict[str, str]) -> str:
    width = max(len(k) for k in summary)
    return "\n".join(f"  {k.ljust(width)}  {v}" for k, v in summary.items())
