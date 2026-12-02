"""The trial's API. Transport-neutral: the local server and the Lambda handler both call it.

    POST /api/session      {code}                  -> {session}
    POST /api/upload-url   {session, name, size}   -> where the browser should send the file
    PUT  /api/upload/<session>/<name>              (local preview only; deployed uploads go to S3)
    POST /api/run          {session}               -> starts processing
    GET  /api/status?session=...                   -> live stage status, then results
    POST /api/delete      {session}                -> delete that session's files now
    GET  /api/info                                 -> limits, closing date, reader name

A session id is a random secret handed out only for the right access code. Everything a
session stores sits under ``sessions/<id>/`` and is deleted by the bucket's lifecycle rule.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .. import ai, pipeline
from .. import models as m
from ..adapters.base import ExtractorAdapter, SourceDocument
from ..adapters.local import load_checklist, load_clients
from ..audit import verify_chain
from ..config import load_config
from ..mapping import FormMap
from .store import Store

TRIAL_FIRM = Path(__file__).parent / "trial-firm"
MAX_FILES = 10
MAX_BYTES = 5 * 1024 * 1024
DAILY_PAGE_CAP = 600  # the most pages the paid reader can be sent in a day

_SESSION = re.compile(r"[A-Za-z0-9_-]{20,40}")
MAX_PAGES = 3  # per file; no tax form this system reads is longer
MAX_BODY = 4096  # bytes of JSON in a request; real ones are under 200
MAX_WRONG_CODES = 10  # per caller, per ten minutes
_UNSAFE = re.compile(r"[^A-Za-z0-9._ ()-]")


@dataclass
class Response:
    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)


def _json(status: int, payload: object) -> Response:
    return Response(
        status,
        json.dumps(payload).encode(),
        {"Content-Type": "application/json", "Cache-Control": "no-store"},
    )


def _error(status: int, message: str) -> Response:
    return _json(status, {"error": message})


class _BadRequest(Exception):
    pass


def _body(raw: bytes) -> dict:
    """A request's JSON object. Anything else is the caller's mistake, not a crash."""
    if len(raw) > MAX_BODY:
        raise _BadRequest("Request body is too large.")
    try:
        data = json.loads(raw or b"{}")
    except (ValueError, RecursionError) as exc:
        raise _BadRequest("Request body must be JSON.") from exc
    if not isinstance(data, dict):
        raise _BadRequest("Request body must be a JSON object.")
    return data


def safe_name(name: str) -> str | None:
    """A filename we are willing to store, or None. Must be a .pdf."""
    name = _UNSAFE.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")[-80:]
    name = re.sub(r"\.{2,}", ".", name)  # no ".." anywhere, even though it is one path part
    return name if name.lower().endswith(".pdf") and len(name) > 4 else None


class _Collector:
    """Stands in for the tracker and the mailbox: keeps what the pipeline would have written."""

    def __init__(self) -> None:
        self.draft: dict[str, str] | None = None

    def write(self, documents, clients, draft_keys, summary) -> None:
        pass

    def create_draft(self, client: m.Client, subject: str, body: str, draft_key: str) -> bool:
        self.draft = {"to": client.display_name, "subject": subject, "body": body}
        return True


class _Uploads:
    def __init__(self, sources: list[SourceDocument]):
        self.sources = sources

    def list_documents(self) -> list[SourceDocument]:
        return self.sources


class TrialApp:
    def __init__(
        self,
        *,
        store: Store,
        extractor: ExtractorAdapter,
        tables: Mapping[str, FormMap],
        access_code: str,
        start_run: Callable[[str], None],
        upload_target: Callable[[str, str], dict],
        closes_at: datetime | None = None,
        simulated: bool = False,
        triage: pipeline.Triage | None = None,
        wording: pipeline.Wording | None = None,
        ai_model: str | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self.store = store
        self.extractor = extractor
        self.tables = tables
        self.access_code = access_code
        self.start_run = start_run
        self.upload_target = upload_target
        self.closes_at = closes_at
        self.simulated = simulated
        self.triage = triage
        self.wording = wording
        self.ai_model = ai_model
        self.now = now

    # --- routing -----------------------------------------------------------------------

    def handle(
        self, method: str, path: str, query: Mapping[str, str], body: bytes, client: str = ""
    ) -> Response:
        """Route one request. ``client`` is the caller's address, used only for throttling."""
        try:
            return self._route(method, path, query, body, client)
        except _BadRequest as exc:
            return _error(400, str(exc))
        except Exception:
            # Never a stack trace or a dropped connection: nothing about the failure leaks.
            return _error(500, "Something went wrong.")

    def _route(
        self, method: str, path: str, query: Mapping[str, str], body: bytes, client: str
    ) -> Response:
        if path == "/api/info" and method == "GET":
            return _json(200, self._info())
        if path == "/api/delete" and method == "POST":
            # Allowed after the trial closes: people can always remove what they uploaded.
            return self._delete(_body(body))
        if self._closed():
            return _error(410, "This trial has closed.")
        if path == "/api/session" and method == "POST":
            return self._session(_body(body), client)
        if path == "/api/upload-url" and method == "POST":
            return self._upload_url(_body(body))
        if path.startswith("/api/upload/") and method == "PUT":
            return self._upload(path, body)
        if path == "/api/run" and method == "POST":
            return self._run(_body(body))
        if path == "/api/status" and method == "GET":
            return self._status(str(query.get("session", "")))
        return _error(404, "Not found.")

    def _closed(self) -> bool:
        return self.closes_at is not None and self.now() >= self.closes_at

    def _info(self) -> dict:
        return {
            "closed": self._closed(),
            "closes_at": self.closes_at.isoformat() if self.closes_at else None,
            "reader": self.extractor.name,
            "simulated": self.simulated,
            "ai": self.ai_model,
            "max_files": MAX_FILES,
            "max_bytes": MAX_BYTES,
        }

    def _known(self, session: object) -> bool:
        return (
            isinstance(session, str)
            and bool(_SESSION.fullmatch(session))
            and self.store.get(f"sessions/{session}/session.json") is not None
        )

    # --- endpoints ---------------------------------------------------------------------

    def _session(self, data: dict, client: str = "") -> Response:
        # Guessing is slowed per caller: after a few wrong codes, that caller waits.
        window = int(self.now().timestamp()) // 600
        who = hashlib.sha256(client.encode()).hexdigest()[:16]
        key = f"throttle/{window}/{who}.json"
        wrong = json.loads(self.store.get(key) or b'{"wrong": 0}')["wrong"]
        if wrong >= MAX_WRONG_CODES:
            return _error(429, "Too many wrong codes. Please wait ten minutes.")
        code = data.get("code")
        if not isinstance(code, str) or not hmac.compare_digest(
            code.encode(), self.access_code.encode()
        ):
            self.store.put(key, json.dumps({"wrong": wrong + 1}).encode(), "application/json")
            return _error(403, "That access code is not right.")
        session = secrets.token_urlsafe(24)
        self.store.put(
            f"sessions/{session}/session.json",
            json.dumps({"created": self.now().isoformat()}).encode(),
            "application/json",
        )
        return _json(200, {"session": session})

    def _upload_url(self, data: dict) -> Response:
        session = data.get("session")
        if not self._known(session):
            return _error(403, "Unknown session.")
        name = safe_name(data["name"]) if isinstance(data.get("name"), str) else None
        if name is None:
            return _error(400, "Only PDF files can be uploaded.")
        size = data.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            return _error(400, "File size is missing.")
        if size > MAX_BYTES:
            return _error(413, "Files are limited to 5 MB.")
        existing = self.store.list(f"sessions/{session}/uploads/")
        if len(existing) >= MAX_FILES and f"sessions/{session}/uploads/{name}" not in existing:
            return _error(400, f"A session is limited to {MAX_FILES} files.")
        return _json(200, {"name": name, **self.upload_target(session, name)})

    def _upload(self, path: str, body: bytes) -> Response:
        parts = path.split("/")  # "", "api", "upload", session, name
        if len(parts) != 5 or not self._known(parts[3]):
            return _error(403, "Unknown session.")
        name = safe_name(parts[4])
        if name is None:
            return _error(400, "Only PDF files can be uploaded.")
        if len(body) > MAX_BYTES:
            return _error(413, "Files are limited to 5 MB.")
        if len(self.store.list(f"sessions/{parts[3]}/uploads/")) >= MAX_FILES:
            return _error(400, f"A session is limited to {MAX_FILES} files.")
        self.store.put(f"sessions/{parts[3]}/uploads/{name}", body, "application/pdf")
        return _json(200, {"name": name})

    def _run(self, data: dict) -> Response:
        session = data.get("session")
        if not self._known(session):
            return _error(403, "Unknown session.")
        uploads = self.store.list(f"sessions/{session}/uploads/")
        if not uploads:
            return _error(400, "Upload at least one PDF first.")
        if self.store.get(f"sessions/{session}/status.json") is not None:
            # One run per session, so the same files cannot be sent to the reader repeatedly.
            return _error(409, "This session has already run. Start a new one to run again.")
        if not self._within_daily_cap(min(len(uploads), MAX_FILES) * MAX_PAGES):
            return _error(429, "The trial has reached its daily limit. Please try tomorrow.")
        names = [k.rsplit("/", 1)[1] for k in uploads[:MAX_FILES]]
        self._publish(session, "running", [{"name": n, "path": ["uploaded"]} for n in names])
        self.start_run(session)
        return _json(202, {"started": True})

    def _delete(self, data: dict) -> Response:
        """Delete a session's uploads, status and results now, without waiting for expiry."""
        session = data.get("session") if isinstance(data, dict) else None
        if not self._known(session):
            return _error(403, "Unknown session.")
        return _json(200, {"deleted": self.store.delete(f"sessions/{session}/")})

    def _status(self, session: str) -> Response:
        if not self._known(session):
            return _error(403, "Unknown session.")
        raw = self.store.get(f"sessions/{session}/status.json")
        return Response(200, raw or b'{"state": "idle"}', {
            "Content-Type": "application/json", "Cache-Control": "no-store",
        })

    def _within_daily_cap(self, pages: int) -> bool:
        key = f"usage/{self.now():%Y-%m-%d}.json"
        used = json.loads(self.store.get(key) or b'{"pages": 0}')["pages"]
        if used + pages > DAILY_PAGE_CAP:
            return False
        self.store.put(key, json.dumps({"pages": used + pages}).encode(), "application/json")
        return True

    # --- processing --------------------------------------------------------------------

    def _publish(self, session: str, state: str, documents: list[dict], **extra: object) -> None:
        payload = {"state": state, "simulated": self.simulated, "reader": self.extractor.name,
                   "documents": documents, **extra}
        self.store.put(
            f"sessions/{session}/status.json", json.dumps(payload).encode(), "application/json"
        )

    def run_session(self, session: str) -> None:
        """Process a session's uploads, writing status after every stage of every document."""
        keys = self.store.list(f"sessions/{session}/uploads/")[:MAX_FILES]
        cfg = load_config(TRIAL_FIRM)
        clients = load_clients(cfg.clients)
        sources = []
        for key in keys:
            data = self.store.get(key) or b""
            if len(data) <= MAX_BYTES:
                sources.append(SourceDocument(clients[0].client_id, key.rsplit("/", 1)[1], data))
        progress = {s.filename: {"name": s.filename, "path": ["uploaded"]} for s in sources}

        def on_progress(stage: str, source: SourceDocument, sha: str) -> None:
            entry = progress[source.filename]
            if stage not in entry["path"]:
                entry["path"].append(stage)
                self._publish(session, "running", list(progress.values()))

        collector = _Collector()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                result = pipeline.run(
                    cfg,
                    storage=_Uploads(sources),
                    extractor=self.extractor,
                    tracker=collector,
                    email=collector,
                    clients=clients,
                    checklist=load_checklist(cfg.checklist),
                    tables=self.tables,
                    out_dir=Path(tmp),
                    triage=self.triage,
                    wording=self.wording,
                    max_pages=MAX_PAGES,
                    progress=on_progress,
                )
                log = Path(tmp) / "audit.jsonl"
                audit = {
                    "entries": sum(1 for line in log.read_bytes().splitlines() if line.strip()),
                    "chain_ok": verify_chain(log),
                }
        except Exception as exc:
            # The class name only: a message could carry document text.
            self._publish(session, "error", list(progress.values()), error=type(exc).__name__)
            return

        seen_triage = result.ai_seen["triage"]
        seen_wording = result.ai_seen["wording"].get(result.clients[0].client.client_id)
        documents = []
        for doc in result.documents:
            entry = progress[doc.filename]
            documents.append(
                entry
                | {
                    "path": [*entry["path"], "reconciled"],
                    "status": doc.status,
                    "reasons": list(doc.reasons),
                    "form_type": doc.form_type,
                    "suggestion": result.suggestions.get(doc.sha256, ""),
                    "ai_input": (
                        ai.triage_input(seen_triage[doc.sha256])
                        if doc.sha256 in seen_triage
                        else None
                    ),
                    "fields": [
                        {
                            "name": name,
                            "value": value.value,
                            "confidence": (
                                format(value.provenance.confidence, "f")
                                if value.provenance
                                else None
                            ),
                        }
                        for name, value in doc.fields.items()
                        if value.value is not None
                    ],
                }
            )
        summary = result.clients[0]
        self._publish(
            session,
            "done",
            documents,
            client={
                "name": summary.client.display_name,
                "status": summary.status,
                "items": [
                    {"label": f"{x.item.form_type} from {x.item.payer_name}", "state": x.state}
                    for x in summary.matches
                ],
            },
            draft=collector.draft,
            audit=audit,
            ai={
                "model": self.ai_model,
                "triage": len(result.suggestions),
                "wording": result.wording.get(summary.client.client_id),
                # Shown on the page word for word, so a visitor can see what the model saw.
                "instructions": ai.INSTRUCTIONS if self.ai_model else None,
                "draft_input": (
                    ai.wording_input(seen_wording, cfg.engagement_year, cfg.firm_name)
                    if seen_wording
                    else None
                ),
            },
            kpis=dict(result.summary),
        )
