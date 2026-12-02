"""Extractor adapters backed by Amazon Textract's Analyze Lending.

``TextractExtractor`` calls the live service through an S3 staging bucket.
``RecordedExtractor`` replays responses saved from an earlier live run, so the offline
mode, the tests and CI need no AWS account. Both go through the same parser.
"""

from __future__ import annotations

import json
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import models as m
from .base import ExtractorUnavailable

NAME = "textract-analyze-lending"


def _ratio(confidence: Any) -> Decimal:
    """Textract scores are 0-100 floats; we keep 0-1 Decimals with four places."""
    return (Decimal(str(confidence or 0)) / Decimal(100)).quantize(Decimal("0.0001"))


def _bbox(geometry: dict | None) -> tuple[str, str, str, str] | None:
    box = (geometry or {}).get("BoundingBox")
    if not box:
        return None
    return tuple(  # type: ignore[return-value]
        format(Decimal(str(box[k])).quantize(Decimal("0.0001")), "f")
        for k in ("Left", "Top", "Width", "Height")
    )


def parse_lending_response(raw: dict) -> m.Extraction:
    """Convert a (merged) GetLendingAnalysis response into our vendor-neutral shape."""
    pages = []
    for result in raw.get("Results", []):
        page_no = int(result.get("Page", 1))
        types = (result.get("PageClassification") or {}).get("PageType") or []
        top = max(types, key=lambda t: t.get("Confidence", 0), default=None)
        fields = []
        for extraction in result.get("Extractions", []):
            lending = extraction.get("LendingDocument") or {}
            for lf in lending.get("LendingFields", []):
                for value in lf.get("ValueDetections", []):
                    fields.append(
                        m.ExtractedField(
                            name=lf.get("Type", ""),
                            text=value.get("Text", ""),
                            confidence=_ratio(value.get("Confidence")),
                            page=page_no,
                            bbox=_bbox(value.get("Geometry")),
                        )
                    )
        pages.append(
            m.ExtractedPage(
                page=page_no,
                page_type=top.get("Value", "") if top else "",
                page_type_confidence=_ratio(top.get("Confidence")) if top else Decimal(0),
                fields=tuple(fields),
            )
        )
    return m.Extraction(
        extractor=NAME,
        pages=tuple(sorted(pages, key=lambda p: p.page)),
        model_version=raw.get("AnalyzeLendingModelVersion"),
    )


class RecordedExtractor:
    name = NAME

    def __init__(self, fixtures_dir: Path):
        self.fixtures_dir = Path(fixtures_dir)

    def extract(self, data: bytes, sha256: str) -> m.Extraction:
        path = self.fixtures_dir / f"{sha256}.json"
        if not path.is_file():
            raise ExtractorUnavailable(f"no recorded response for {sha256[:12]}")
        return parse_lending_response(json.loads(path.read_text()))


class TextractExtractor:
    name = NAME

    def __init__(
        self,
        bucket: str,
        *,
        session: Any = None,
        record_dir: Path | None = None,
        poll_seconds: float = 2.0,
        timeout_seconds: float = 240.0,
    ):
        import boto3  # imported here so the offline path needs no AWS SDK

        session = session or boto3.Session()
        self.s3 = session.client("s3")
        self.textract = session.client("textract")
        self.bucket = bucket
        self.record_dir = Path(record_dir) if record_dir else None
        self.poll_seconds = poll_seconds
        self.timeout_seconds = timeout_seconds

    def extract(self, data: bytes, sha256: str) -> m.Extraction:
        key = f"staging/{sha256}.pdf"
        try:
            self.s3.put_object(
                Bucket=self.bucket, Key=key, Body=data, ServerSideEncryption="AES256"
            )
            try:
                raw = self._analyze(key)
            finally:
                self.s3.delete_object(Bucket=self.bucket, Key=key)
        except ExtractorUnavailable:
            raise
        except Exception as exc:  # boto errors, network errors
            raise ExtractorUnavailable(type(exc).__name__) from exc
        if self.record_dir:
            # Only ever used on the synthetic demo set: raw responses hold full identifiers.
            self.record_dir.mkdir(parents=True, exist_ok=True)
            (self.record_dir / f"{sha256}.json").write_text(
                json.dumps(raw, indent=1, sort_keys=True) + "\n"
            )
        return parse_lending_response(raw)

    def _analyze(self, key: str) -> dict:
        job = self.textract.start_lending_analysis(
            DocumentLocation={"S3Object": {"Bucket": self.bucket, "Name": key}}
        )
        deadline = time.monotonic() + self.timeout_seconds
        while True:
            page = self.textract.get_lending_analysis(JobId=job["JobId"])
            status = page.get("JobStatus")
            if status == "SUCCEEDED":
                break
            if status in ("FAILED", "PARTIAL_SUCCESS"):
                raise ExtractorUnavailable(f"job {status}: {page.get('StatusMessage', '')}")
            if time.monotonic() > deadline:
                raise ExtractorUnavailable("timed out waiting for Textract")
            time.sleep(self.poll_seconds)

        results = list(page.get("Results", []))
        token = page.get("NextToken")
        while token:
            page = self.textract.get_lending_analysis(JobId=job["JobId"], NextToken=token)
            results.extend(page.get("Results", []))
            token = page.get("NextToken")
        return {
            "AnalyzeLendingModelVersion": page.get("AnalyzeLendingModelVersion"),
            "Results": results,
        }
