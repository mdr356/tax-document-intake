"""Run the trial on this machine: the static page from ``web/`` plus the API.

    python -m taxdoc_intake serve

Uploads go to a temporary folder on this machine. The document reader is simulated unless
a staging bucket is given, in which case files are read by Amazon Textract.
"""

from __future__ import annotations

import mimetypes
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit

from .. import ai
from .app import MAX_BYTES, Response, TrialApp
from .preview import PREVIEW_TABLES, SimulatedExtractor
from .store import LocalStore

PREVIEW_CODE = "preview"


def build_app(data_dir: Path, staging_bucket: str | None = None) -> TrialApp:
    app: TrialApp

    def start(session: str) -> None:
        threading.Thread(target=app.run_session, args=(session,), daemon=True).start()

    assist = ai.from_env()
    if staging_bucket:
        from ..adapters.textract import TextractExtractor
        from ..mapping import TEXTRACT_LENDING

        extractor, tables = TextractExtractor(staging_bucket), TEXTRACT_LENDING
    else:
        extractor, tables = SimulatedExtractor(), PREVIEW_TABLES
    app = TrialApp(
        store=LocalStore(data_dir),
        extractor=extractor,
        tables=tables,
        access_code=PREVIEW_CODE,
        start_run=start,
        upload_target=lambda session, name: {
            "method": "PUT",
            "url": f"/api/upload/{session}/{name}",
        },
        simulated=not staging_bucket,
        triage=assist.triage if assist else None,
        wording=assist.wording if assist else None,
        ai_model=assist.model if assist else None,
    )
    return app


def serve(web_dir: Path, port: int = 8000, staging_bucket: str | None = None) -> None:
    web_dir = Path(web_dir).resolve()
    data_dir = Path(tempfile.mkdtemp(prefix="taxdoc-trial-"))
    app = build_app(data_dir, staging_bucket)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, response: Response) -> None:
            self.send_response(response.status)
            for key, value in response.headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(response.body)))
            self.end_headers()
            self.wfile.write(response.body)

        def _static(self, path: str) -> Response:
            target = (web_dir / unquote(path).lstrip("/")).resolve()
            if target.is_dir():
                target = target / "index.html"
            if web_dir not in target.parents or not target.is_file():
                return Response(404, b"Not found")
            kind = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            return Response(200, target.read_bytes(), {"Content-Type": kind})

        def _dispatch(self, method: str) -> None:
            url = urlsplit(self.path)
            if not url.path.startswith("/api/"):
                self._send(self._static(url.path) if method == "GET" else Response(405))
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BYTES + 1024:
                self._send(Response(413, b'{"error": "Files are limited to 5 MB."}'))
                return
            body = self.rfile.read(length) if length else b""
            query = dict(parse_qsl(url.query))
            self._send(app.handle(method, unquote(url.path), query, body, self.client_address[0]))

        def do_GET(self) -> None:  # noqa: N802
            self._dispatch("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._dispatch("POST")

        def do_PUT(self) -> None:  # noqa: N802
            self._dispatch("PUT")

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"Trial page:   http://127.0.0.1:{port}/")
    print(f"Access code:  {PREVIEW_CODE}")
    print(
        f"AI assist:    on, Amazon Bedrock ({app.ai_model})"
        if app.ai_model
        else "AI assist:    OFF. Put TAXDOC_AI=bedrock in .env and restart."
    )
    print(
        f"Reader:       Amazon Textract, staging in s3://{staging_bucket}/staging/"
        if staging_bucket
        else "Reader:       SIMULATED (pass --staging-bucket to use Amazon Textract)"
    )
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
