"""Command line: ``python -m taxdoc_intake run --firm demo-firm``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import ai, pipeline, report
from .adapters.local import CsvTracker, EmlOutbox, LocalStorage, load_checklist, load_clients
from .adapters.textract import RecordedExtractor, TextractExtractor
from .config import ConfigError, load_config
from .mapping import TEXTRACT_LENDING


def _run(args: argparse.Namespace) -> int:
    try:
        cfg = load_config(Path(args.firms_dir) / args.firm)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if cfg.mode != "offline":
        print(f"Mode '{cfg.mode}' is not built yet; only offline runs.", file=sys.stderr)
        return 2

    out_dir = Path(args.out) / cfg.firm_id
    fixtures = Path(args.fixtures)
    provider = args.extractor or cfg.extractor_provider
    if provider == "textract":
        bucket = args.staging_bucket or cfg.staging_bucket
        if not bucket:
            print("Textract needs a staging bucket (--staging-bucket).", file=sys.stderr)
            return 2
        extractor = TextractExtractor(bucket, record_dir=fixtures if args.record else None)
    else:
        extractor = RecordedExtractor(fixtures)

    clients = load_clients(cfg.clients)
    assist = None if args.no_ai else ai.from_env()
    result = pipeline.run(
        cfg,
        storage=LocalStorage(cfg.inbox, clients),
        extractor=extractor,
        tracker=CsvTracker(out_dir / "tracker"),
        email=EmlOutbox(out_dir / "outbox", cfg.firm_name),
        clients=clients,
        checklist=load_checklist(cfg.checklist),
        tables=TEXTRACT_LENDING,
        out_dir=out_dir,
        triage=assist.triage if assist else None,
        wording=assist.wording if assist else None,
    )
    print(f"AI assist: {'on (' + assist.model + ')' if assist else 'off'}")
    print(f"{cfg.firm_name}: run complete. Output in {out_dir}/\n")
    print(report.console(dict(result.summary)))
    # Flagged documents are the normal output, so the exit code stays 0.
    return 0


def _serve(args: argparse.Namespace) -> int:
    from .hosted.local_server import serve

    if not (Path(args.web) / "index.html").is_file():
        print(f"No index.html under {args.web}/. Run from the project root.", file=sys.stderr)
        return 2
    serve(Path(args.web), args.port, args.staging_bucket)
    return 0


def _purge(args: argparse.Namespace) -> int:
    """Delete every uploaded and staged file in the trial bucket, now."""
    from .hosted.store import S3Store

    store = S3Store(args.bucket)
    counts = {prefix: store.delete(prefix) for prefix in ("sessions/", "staging/")}
    print(f"s3://{args.bucket}: deleted {counts['sessions/']} session files and "
          f"{counts['staging/']} staged files.")
    left = len(store.list("sessions/")) + len(store.list("staging/"))
    print("Nothing is left." if not left else f"WARNING: {left} files remain.")
    return 0 if not left else 1


def _fields(args: argparse.Namespace) -> int:
    """List what the reader returned in recorded responses, to write the mapping tables."""
    import json
    from collections import defaultdict

    from .adapters.textract import parse_lending_response

    seen: dict[str, dict[str, str]] = defaultdict(dict)
    files = sorted(Path(args.fixtures).glob("*.json"))
    for path in files:
        for page in parse_lending_response(json.loads(path.read_text())).pages:
            for f in page.fields:
                seen[page.page_type or "(no type)"].setdefault(f.name, f.text[:40])
    for page_type, names in sorted(seen.items()):
        print(f"\n{page_type}  (mapped: {'yes' if page_type in TEXTRACT_LENDING else 'NO'})")
        for name, example in sorted(names.items()):
            print(f"  {name:<48} e.g. {example}")
    print(f"\n{len(files)} recorded responses under {args.fixtures}/")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="taxdoc_intake", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="process one firm's inbox")
    run.add_argument("--firm", required=True, help="folder name under the firms directory")
    run.add_argument("--firms-dir", default="firms")
    run.add_argument("--out", default="out")
    run.add_argument("--fixtures", default="fixtures/extractor")
    run.add_argument("--extractor", choices=["recorded", "textract"], help="override firm.toml")
    run.add_argument("--staging-bucket", help="S3 bucket for the Textract extractor")
    run.add_argument(
        "--record",
        action="store_true",
        help="save live extractor responses as fixtures (synthetic documents only)",
    )
    run.add_argument("--no-ai", action="store_true", help="skip the two Claude steps")
    run.set_defaults(func=_run)

    serve = sub.add_parser("serve", help="run the trial page on this machine (simulated reader)")
    serve.add_argument("--web", default="web", help="folder holding index.html and samples/")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument("--staging-bucket", help="read with Amazon Textract through this bucket")
    serve.set_defaults(func=_serve)

    purge = sub.add_parser("purge", help="delete all uploaded and staged files in a trial bucket")
    purge.add_argument("--bucket", required=True)
    purge.set_defaults(func=_purge)

    fields = sub.add_parser("fields", help="list page types and field names in recorded responses")
    fields.add_argument("--fixtures", default="fixtures/extractor")
    fields.set_defaults(func=_fields)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
