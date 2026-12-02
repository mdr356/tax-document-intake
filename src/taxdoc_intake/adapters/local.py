"""Offline adapters: a local folder in, CSV and .eml files out."""

from __future__ import annotations

import csv
from collections.abc import Iterable, Mapping, Sequence
from email.message import EmailMessage
from pathlib import Path

from .. import models as m
from ..redact import scrub
from .base import DocumentRow, SourceDocument


def load_clients(path: Path) -> list[m.Client]:
    with Path(path).open(newline="") as f:
        return [
            m.Client(
                r["client_id"], r["display_name"], r["email"], r["preparer_id"], r["folder"]
            )
            for r in csv.DictReader(f)
        ]


def load_checklist(path: Path) -> list[m.ChecklistItem]:
    with Path(path).open(newline="") as f:
        return [
            m.ChecklistItem(
                client_id=r["client_id"],
                form_type=r["form_type"],
                payer_name=r["payer_name"],
                payer_ein=r.get("payer_ein") or None,
                required=(r.get("required") or "true").strip().lower() != "false",
            )
            for r in csv.DictReader(f)
        ]


class LocalStorage:
    """One folder per client under the inbox. Folders not in the roster are ignored."""

    def __init__(self, inbox: Path, clients: Sequence[m.Client]):
        self.inbox = Path(inbox)
        self.clients = clients

    def list_documents(self) -> Iterable[SourceDocument]:
        for client in sorted(self.clients, key=lambda c: c.client_id):
            folder = self.inbox / client.folder
            if not folder.is_dir():
                continue
            for path in sorted(folder.iterdir()):
                if path.is_file() and path.suffix.lower() == ".pdf":
                    yield SourceDocument(client.client_id, path.name, path.read_bytes())


def _write_csv(path: Path, header: Sequence[str], rows: Iterable[Sequence[object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(header)
        for row in rows:
            out.writerow([scrub(str(cell)) for cell in row])


def _item_label(item: m.ChecklistItem) -> str:
    return f"{item.form_type} from {item.payer_name}"


class CsvTracker:
    """Status only: no amounts and no TINs ever reach the tracker."""

    def __init__(self, out_dir: Path):
        self.out_dir = Path(out_dir)

    def write(
        self,
        documents: Sequence[DocumentRow],
        clients: Sequence[m.ClientSummary],
        draft_keys: Mapping[str, str],
        summary: Mapping[str, str],
    ) -> None:
        _write_csv(
            self.out_dir / "Documents.csv",
            ["client_id", "sha256", "filename", "form_type", "payer_name", "status", "reasons",
             "matched_item", "ai_suggestion"],
            (
                [
                    d.result.client_id,
                    d.result.sha256[:12],
                    d.result.filename,
                    d.result.form_type or "",
                    d.payer_name,
                    d.result.status,
                    "; ".join(d.result.reasons),
                    d.matched_item,
                    d.ai_suggestion,
                ]
                for d in documents
            ),
        )
        _write_csv(
            self.out_dir / "Clients.csv",
            ["client_id", "display_name", "preparer_id", "expected", "received", "in_review",
             "missing", "flagged_documents", "status", "missing_items", "draft_key"],
            (
                [
                    c.client.client_id,
                    c.client.display_name,
                    c.client.preparer_id,
                    len(c.matches),
                    sum(1 for x in c.matches if x.state == "received"),
                    sum(1 for x in c.matches if x.state == "in_review"),
                    len(c.missing),
                    len(c.needs_review),
                    c.status,
                    "; ".join(_item_label(i) for i in c.missing),
                    draft_keys.get(c.client.client_id, ""),
                ]
                for c in clients
            ),
        )
        _write_csv(self.out_dir / "Summary.csv", ["metric", "value"], summary.items())


class EmlOutbox:
    """Writes each reminder as an unsent .eml file for a person to open, read and send."""

    def __init__(self, out_dir: Path, from_name: str):
        self.out_dir = Path(out_dir)
        self.from_name = from_name

    def create_draft(self, client: m.Client, subject: str, body: str, draft_key: str) -> bool:
        path = self.out_dir / f"{client.client_id}-{draft_key[:12]}.eml"
        if path.exists():
            return False
        msg = EmailMessage()
        msg["To"] = client.email
        msg["Subject"] = subject
        msg["X-Unsent"] = "1"  # mail clients open this as an editable draft
        msg["X-Taxdoc-Draft-Key"] = draft_key
        msg.set_content(scrub(body))
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes(msg))
        return True
