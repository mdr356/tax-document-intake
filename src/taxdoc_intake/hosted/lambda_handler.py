"""The trial API on AWS Lambda, behind a function URL.

Environment (set by Terraform):
    TRIAL_BUCKET          bucket for uploads, status and Textract staging
    ACCESS_CODE_PARAM     SSM parameter holding the access code
    TAXDOC_AI             "bedrock" switches the two Claude steps on (through Amazon Bedrock)
    TAXDOC_AI_MODEL       Bedrock model id for those steps
    CLOSES_AT             ISO date-time after which the trial refuses new work (optional)

A request to start a run returns at once: the function invokes itself asynchronously and
the page polls the status file that run writes.
"""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime
from functools import cache
from typing import Any

from .. import ai
from ..adapters.textract import TextractExtractor
from ..mapping import TEXTRACT_LENDING
from .app import MAX_BYTES, TrialApp
from .store import S3Store

RUN_KEY = "taxdoc_run"  # top-level event key; an HTTP caller can only set the body


@cache
def _app() -> TrialApp:
    import boto3

    bucket = os.environ["TRIAL_BUCKET"]
    s3, ssm, lam = boto3.client("s3"), boto3.client("ssm"), boto3.client("lambda")

    def secret(name: str) -> str:
        return ssm.get_parameter(Name=name, WithDecryption=True)["Parameter"]["Value"]

    assist = ai.from_env()

    def start(session: str) -> None:
        lam.invoke(
            FunctionName=os.environ["AWS_LAMBDA_FUNCTION_NAME"],
            InvocationType="Event",
            Payload=json.dumps({RUN_KEY: session}).encode(),
        )

    def upload_target(session: str, name: str) -> dict:
        # The browser sends the file straight to S3. The size limit is enforced by S3.
        fields = {"Content-Type": "application/pdf", "x-amz-server-side-encryption": "AES256"}
        post = s3.generate_presigned_post(
            Bucket=bucket,
            Key=f"sessions/{session}/uploads/{name}",
            Fields=fields,
            Conditions=[
                ["content-length-range", 1, MAX_BYTES],
                *({k: v} for k, v in fields.items()),
            ],
            ExpiresIn=300,
        )
        return {"method": "POST", "url": post["url"], "fields": post["fields"]}

    closes = os.environ.get("CLOSES_AT")
    return TrialApp(
        store=S3Store(bucket, s3),
        extractor=TextractExtractor(bucket),
        tables=TEXTRACT_LENDING,
        access_code=secret(os.environ["ACCESS_CODE_PARAM"]),
        start_run=start,
        upload_target=upload_target,
        closes_at=datetime.fromisoformat(closes) if closes else None,
        triage=assist.triage if assist else None,
        wording=assist.wording if assist else None,
        ai_model=assist.model if assist else None,
    )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any] | None:
    app = _app()
    if RUN_KEY in event:
        app.run_session(str(event[RUN_KEY]))
        return None
    http = event.get("requestContext", {}).get("http", {})
    body = event.get("body") or ""
    raw = base64.b64decode(body) if event.get("isBase64Encoded") else body.encode()
    response = app.handle(
        http.get("method", "GET"),
        event.get("rawPath", "/"),
        event.get("queryStringParameters") or {},
        raw,
        http.get("sourceIp", ""),
    )
    return {
        "statusCode": response.status,
        "headers": dict(response.headers),
        "body": response.body.decode(),
    }


if os.environ.get("TRIAL_BUCKET"):
    # Build the app while the function is starting, not during a visitor's first request.
    _app()
