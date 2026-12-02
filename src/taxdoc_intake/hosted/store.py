"""Where the trial keeps a session's uploads and status: a folder locally, S3 when deployed."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, Protocol


class Store(Protocol):
    def get(self, key: str) -> bytes | None: ...
    def put(
        self, key: str, data: bytes, content_type: str = "application/octet-stream"
    ) -> None: ...
    def list(self, prefix: str) -> list[str]: ...
    def delete(self, prefix: str) -> int: ...


class LocalStore:
    def __init__(self, root: Path):
        self.root = Path(root)

    def get(self, key: str) -> bytes | None:
        path = self.root / key
        return path.read_bytes() if path.is_file() else None

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)  # readers never see a half-written status file

    def list(self, prefix: str) -> list[str]:
        base = self.root / prefix
        if not base.is_dir():
            return []
        return sorted(
            p.relative_to(self.root).as_posix()
            for p in base.rglob("*")
            if p.is_file() and not p.name.endswith(".tmp")
        )


    def delete(self, prefix: str) -> int:
        """Remove everything under a prefix. Returns how many files were removed."""
        keys = self.list(prefix)
        for key in keys:
            (self.root / key).unlink(missing_ok=True)
        return len(keys)


class S3Store:
    def __init__(self, bucket: str, client: Any = None):
        import boto3

        self.bucket = bucket
        self.s3 = client or boto3.client("s3")

    def get(self, key: str) -> bytes | None:
        try:
            return self.s3.get_object(Bucket=self.bucket, Key=key)["Body"].read()
        except self.s3.exceptions.NoSuchKey:
            return None

    def put(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self.s3.put_object(
            Bucket=self.bucket, Key=key, Body=data, ContentType=content_type,
            ServerSideEncryption="AES256",
        )

    def list(self, prefix: str) -> list[str]:
        keys: list[str] = []
        for page in self.s3.get_paginator("list_objects_v2").paginate(
            Bucket=self.bucket, Prefix=prefix
        ):
            keys.extend(item["Key"] for item in page.get("Contents", []))
        return sorted(keys)

    def delete(self, prefix: str) -> int:
        """Remove everything under a prefix. Returns how many objects were removed."""
        keys = self.list(prefix)
        for start in range(0, len(keys), 1000):
            self.s3.delete_objects(
                Bucket=self.bucket,
                Delete={"Objects": [{"Key": k} for k in keys[start : start + 1000]], "Quiet": True},
            )
        return len(keys)
