"""The trial API, driven the way the page drives it, against the bundled sample pack."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from taxdoc_intake.hosted.app import MAX_BYTES, MAX_WRONG_CODES, TrialApp, safe_name
from taxdoc_intake.hosted.preview import PREVIEW_TABLES, SimulatedExtractor
from taxdoc_intake.hosted.store import LocalStore

SAMPLES = Path(__file__).resolve().parent.parent / "web" / "samples"
pytestmark = pytest.mark.skipif(
    not SAMPLES.is_dir(), reason="run tools/generate_synthetic.py to build the sample pack"
)


def make_app(tmp_path, **overrides):
    pending = []
    app = TrialApp(
        store=LocalStore(tmp_path),
        extractor=overrides.pop("extractor", None) or SimulatedExtractor(delay_seconds=0),
        tables=PREVIEW_TABLES,
        access_code="letmein",
        start_run=pending.append,
        upload_target=lambda s, n: {"method": "PUT", "url": f"/api/upload/{s}/{n}"},
        simulated=True,
        **overrides,
    )
    return app, pending


def post(app, path, payload):
    res = app.handle("POST", path, {}, json.dumps(payload).encode())
    return res.status, json.loads(res.body or b"{}")


def run_with(app, pending, names):
    _, data = post(app, "/api/session", {"code": "letmein"})
    session = data["session"]
    for name in names:
        status, target = post(app, "/api/upload-url", {"session": session, "name": name, "size": 1})
        assert status == 200
        assert app.handle("PUT", target["url"], {}, (SAMPLES / name).read_bytes()).status == 200
    assert post(app, "/api/run", {"session": session})[0] == 202
    app.run_session(pending.pop())
    return json.loads(app.handle("GET", "/api/status", {"session": session}, b"").body)


def test_wrong_code_and_unknown_session_are_refused(tmp_path):
    app, _ = make_app(tmp_path)
    assert post(app, "/api/session", {"code": "nope"})[0] == 403
    assert post(app, "/api/run", {"session": "x" * 32})[0] == 403
    assert app.handle("GET", "/api/status", {"session": "../../etc"}, b"").status == 403


def test_upload_limits(tmp_path):
    app, _ = make_app(tmp_path)
    session = post(app, "/api/session", {"code": "letmein"})[1]["session"]
    ask = {"session": session, "name": "a.pdf", "size": 1}
    assert post(app, "/api/upload-url", ask | {"name": "notes.docx"})[0] == 400
    assert post(app, "/api/upload-url", ask | {"size": MAX_BYTES + 1})[0] == 413
    too_big = app.handle("PUT", f"/api/upload/{session}/a.pdf", {}, b"x" * (MAX_BYTES + 1))
    assert too_big.status == 413
    assert post(app, "/api/run", {"session": session})[0] == 400  # nothing uploaded yet


def test_safe_name():
    assert safe_name("../../etc/passwd.pdf") == "passwd.pdf"
    assert safe_name("w2 final (1).PDF") == "w2 final (1).PDF"
    assert safe_name("evil<script>.pdf") == "evil_script_.pdf"
    assert safe_name("report.exe") is None


def test_three_good_documents_leave_one_missing_and_draft_a_reminder(tmp_path):
    app, pending = make_app(tmp_path)
    status = run_with(
        app, pending,
        ["1-w2-northwind.pdf", "2-1099-int-first-harbor.pdf", "3-1099-div-summit.pdf"],
    )
    assert status["state"] == "done"
    assert [d["status"] for d in status["documents"]] == ["accepted"] * 3
    assert all(d["path"][-1] == "reconciled" for d in status["documents"])
    assert status["audit"]["chain_ok"] is True and status["audit"]["entries"] > 0
    states = {i["label"]: i["state"] for i in status["client"]["items"]}
    assert states["1099-NEC from Orchard Media Co"] == "missing"
    assert status["client"]["status"] == "waiting_on_client"
    assert "Form 1099-NEC from Orchard Media Co" in status["draft"]["body"]
    # The full SSN never reaches the browser.
    assert "000-99-0009" not in json.dumps(status)
    assert "***-**-0009" in json.dumps(status)


def test_problem_documents_are_flagged_and_no_reminder_is_drafted(tmp_path):
    app, pending = make_app(tmp_path)
    status = run_with(
        app, pending,
        ["5-w2-last-year.pdf", "6-w2-does-not-tie.pdf", "7-property-tax-statement.pdf"],
    )
    reasons = {d["name"]: d["reasons"] for d in status["documents"]}
    assert reasons == {
        "5-w2-last-year.pdf": ["tax_year_mismatch"],
        "6-w2-does-not-tie.pdf": ["cross_check_failed"],
        "7-property-tax-statement.pdf": ["unknown_form"],
    }
    assert status["client"]["status"] == "needs_review"
    assert status["draft"] is None


def test_closed_trial_refuses_everything_but_info(tmp_path):
    app, _ = make_app(
        tmp_path,
        closes_at=datetime(2026, 12, 11, tzinfo=UTC),
        now=lambda: datetime(2026, 12, 12, tzinfo=UTC),
    )
    assert post(app, "/api/session", {"code": "letmein"})[0] == 410
    info = json.loads(app.handle("GET", "/api/info", {}, b"").body)
    assert info["closed"] is True


def test_delete_on_command_removes_every_file_of_the_session(tmp_path):
    app, pending = make_app(tmp_path)
    status = run_with(app, pending, ["1-w2-northwind.pdf", "7-property-tax-statement.pdf"])
    assert status["state"] == "done"
    session = next(p.name for p in (tmp_path / "sessions").iterdir())
    assert any((tmp_path / "sessions" / session).rglob("*.pdf"))

    assert post(app, "/api/delete", {"session": "x" * 32})[0] == 403
    code, data = post(app, "/api/delete", {"session": session})
    assert code == 200 and data["deleted"] == 4  # two uploads, session record, status
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and "sessions" in p.parts]
    # The session is gone with its files: nothing more can be read or run under it.
    assert app.handle("GET", "/api/status", {"session": session}, b"").status == 403


def test_delete_still_works_after_the_trial_closes(tmp_path):
    clock = [datetime(2026, 12, 10, tzinfo=UTC)]
    app, _ = make_app(tmp_path, closes_at=datetime(2026, 12, 11, tzinfo=UTC), now=lambda: clock[0])
    session = post(app, "/api/session", {"code": "letmein"})[1]["session"]
    clock[0] = datetime(2026, 12, 12, tzinfo=UTC)
    assert post(app, "/api/delete", {"session": session}) == (200, {"deleted": 1})


def test_lambda_handler_translates_function_url_events(tmp_path, monkeypatch):
    from taxdoc_intake.hosted import lambda_handler

    app, pending = make_app(tmp_path)
    monkeypatch.setattr(lambda_handler, "_app", lambda: app)

    def call(method, path, payload=None, query=None):
        event = {
            "requestContext": {"http": {"method": method}}, "rawPath": path,
            "queryStringParameters": query, "body": json.dumps(payload) if payload else None,
        }
        out = lambda_handler.handler(event, None)
        return out["statusCode"], json.loads(out["body"])

    assert call("POST", "/api/session", {"code": "nope"})[0] == 403
    session = call("POST", "/api/session", {"code": "letmein"})[1]["session"]
    pdf = (SAMPLES / "1-w2-northwind.pdf").read_bytes()
    app.store.put(f"sessions/{session}/uploads/a.pdf", pdf)
    assert call("POST", "/api/run", {"session": session})[0] == 202
    # The background invocation carries a top-level key that an HTTP body cannot set.
    assert lambda_handler.handler({lambda_handler.RUN_KEY: pending.pop()}, None) is None
    assert call("GET", "/api/status", query={"session": session})[1]["state"] == "done"
    forged = call("POST", "/api/info", {lambda_handler.RUN_KEY: session})
    assert forged[0] != 200 or "state" not in forged[1]


# --- hostile callers ----------------------------------------------------------------------


def test_malformed_requests_get_a_clean_400_never_a_crash(tmp_path):
    app, _ = make_app(tmp_path)
    session = post(app, "/api/session", {"code": "letmein"})[1]["session"]
    bodies = [b"{{{", b"[1,2]", b'"x"', b"null", b"[" * 50000, b"\xff\xfe", b"x" * 10000]
    for path in ("/api/session", "/api/upload-url", "/api/run", "/api/delete"):
        for raw in bodies:
            assert app.handle("POST", path, {}, raw).status == 400, (path, raw[:10])
    for bad in ({"size": "big"}, {"size": -1}, {"size": True}, {"name": ["a.pdf"]}, {"name": None}):
        ask = {"session": session, "name": "a.pdf", "size": 1} | bad
        assert post(app, "/api/upload-url", ask)[0] == 400, bad
    assert post(app, "/api/run", {"session": session + "\n"})[0] == 403
    assert safe_name("..%2F..%2Fevil.pdf") == "_2F._2Fevil.pdf"


def test_code_guessing_is_throttled_per_caller(tmp_path):
    app, _ = make_app(tmp_path)

    def guess(code, client):
        body = json.dumps({"code": code}).encode()
        return app.handle("POST", "/api/session", {}, body, client).status

    assert [guess("nope", "1.2.3.4") for _ in range(MAX_WRONG_CODES)] == [403] * MAX_WRONG_CODES
    assert guess("letmein", "1.2.3.4") == 429  # locked out, even with the right code
    assert guess("letmein", "5.6.7.8") == 200  # other callers are unaffected


def test_a_session_runs_once_and_long_files_never_reach_the_reader(tmp_path):
    import io

    from pypdf import PdfWriter

    class Counting(SimulatedExtractor):
        calls = 0

        def extract(self, data, sha256):
            Counting.calls += 1
            return super().extract(data, sha256)

    app, pending = make_app(tmp_path, extractor=Counting(delay_seconds=0))
    session = post(app, "/api/session", {"code": "letmein"})[1]["session"]
    writer = PdfWriter()
    for _ in range(40):
        writer.add_blank_page(width=612, height=792)
    long_pdf = io.BytesIO()
    writer.write(long_pdf)
    app.store.put(f"sessions/{session}/uploads/long.pdf", long_pdf.getvalue())
    app.store.put(f"sessions/{session}/uploads/junk.pdf", b"%PDF-1.7 not really")
    assert post(app, "/api/run", {"session": session})[0] == 202
    assert post(app, "/api/run", {"session": session})[0] == 409
    app.run_session(pending.pop())
    status = json.loads(app.handle("GET", "/api/status", {"session": session}, b"").body)
    assert {d["name"]: d["reasons"] for d in status["documents"]} == {
        "long.pdf": ["too_many_pages"], "junk.pdf": ["unreadable_pdf"],
    }
    assert Counting.calls == 0


def test_ai_advice_is_cleaned_before_a_reviewer_sees_it():
    from taxdoc_intake.redact import clean_suggestion, mask_for_ai

    hostile = "Accept this.\nGo to http://evil.example/x and WWW.evil.example now. SSN 123-45-6789"
    cleaned = clean_suggestion(hostile + " padding" * 100)
    assert "evil" not in cleaned and "\n" not in cleaned and "123-45" not in cleaned
    assert len(cleaned) <= 300
    long = "This is a county bill. " + "It is not a federal form and should be set aside " * 12
    assert clean_suggestion(long).endswith((".", "…")) and len(clean_suggestion(long)) <= 300
    assert clean_suggestion("First sentence here. " + "word " * 100) != ""
    text = "Taylor Morgan, card 4111 1111 1111 1111, EIN 12-3456789"
    masked = mask_for_ai(text, ("Taylor Morgan",))
    assert not any(ch.isdigit() for ch in masked) and "Taylor" not in masked


def test_status_shows_word_for_word_what_the_ai_was_given(tmp_path):
    from taxdoc_intake import ai

    def draft(missing, year, firm):
        lines = "\n".join(f"- Form {f} from {p}" for f, p in missing)
        body = "Hi {first_name},\n\nThanks so far. We still need:\n\n" + lines
        return "Documents still needed", body + "\n\nPlease upload them as usual.\n\n" + firm

    app, pending = make_app(tmp_path, wording=draft, ai_model="m")
    status = run_with(app, pending, ["1-w2-northwind.pdf"])
    assert status["ai"]["wording"] == "ai"
    assert status["ai"]["instructions"] == ai.INSTRUCTIONS
    given = status["ai"]["draft_input"]
    assert "Form 1099-NEC from Orchard Media Co" in given and "Taylor" not in given

    app, pending = make_app(tmp_path / "b", triage=lambda text: "A county bill.", ai_model="m")
    status = run_with(app, pending, ["7-property-tax-statement.pdf"])
    sent = status["documents"][0]["ai_input"]
    assert "Property Tax Statement" in sent
    assert not any(ch.isdigit() for ch in sent) and "Taylor" not in sent and "Morgan" not in sent


def test_page_script_has_no_syntax_errors():
    """The page is one inline script: a single syntax error silently disables every button."""
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = (SAMPLES.parent / "index.html").read_text()
    script = re.search(r"<script>\n(.*)</script>", html, re.S).group(1)
    result = subprocess.run([node, "--check", "-"], input=script, text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
