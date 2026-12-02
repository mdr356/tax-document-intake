"""Append-only audit log: one JSON line per decision, each chained to the one before it.

``prev_hash`` is the SHA-256 of the previous line, so an edited or removed line is
detectable. Every line is scrubbed for SSN-shaped strings before it is written.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from .redact import scrub

GENESIS = "0" * 64


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class AuditLog:
    def __init__(
        self, path: Path, *, run_id: str, firm_id: str, clock: Callable[[], str] = _utc_now
    ):
        self.path = Path(path)
        self.run_id = run_id
        self.firm_id = firm_id
        self._clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._prev = self._last_hash()

    def _last_hash(self) -> str:
        if not self.path.exists():
            return GENESIS
        last = b""
        with self.path.open("rb") as f:
            for line in f:
                if line.strip():
                    last = line
        return hashlib.sha256(last.rstrip(b"\n")).hexdigest() if last else GENESIS

    def write(
        self,
        *,
        stage: str,
        decision: str,
        client_id: str | None = None,
        sha256: str | None = None,
        reason: str | None = None,
        actor: str = "system",
        **extra: object,
    ) -> None:
        entry = {
            "ts": self._clock(),
            "run_id": self.run_id,
            "firm_id": self.firm_id,
            "client_id": client_id,
            "sha256": sha256,
            "stage": stage,
            "decision": decision,
            "reason": reason,
            "actor": actor,
            **extra,
            "prev_hash": self._prev,
        }
        line = scrub(json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str))
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        self._prev = hashlib.sha256(line.encode("utf-8")).hexdigest()


def verify_chain(path: Path) -> bool:
    """True when every line's prev_hash matches the line before it."""
    prev = GENESIS
    for raw in Path(path).read_bytes().splitlines():
        if not raw.strip():
            continue
        if json.loads(raw)["prev_hash"] != prev:
            return False
        prev = hashlib.sha256(raw).hexdigest()
    return True
