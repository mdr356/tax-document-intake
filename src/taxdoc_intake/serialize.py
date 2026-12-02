"""Canonical JSON: the same value always serializes to the same bytes.

Sorted keys, fixed separators, Decimal as a string, no timestamps added. This is what
makes ``documents/`` byte-comparable between runs.
"""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any


def to_plain(value: Any) -> Any:
    """Convert dataclasses, Decimals, tuples and mappings to JSON-ready plain values."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_plain(getattr(value, f.name)) for f in dataclasses.fields(value)}
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, Mapping):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [to_plain(v) for v in value]
        return sorted(items) if isinstance(value, (set, frozenset)) else items
    if isinstance(value, float):
        raise TypeError("floats are not allowed in canonical output; use Decimal")
    return value


def canonical_json(value: Any) -> str:
    """Serialize to canonical JSON text, ending with a newline."""
    return (
        json.dumps(
            to_plain(value),
            sort_keys=True,
            ensure_ascii=False,
            indent=2,
            separators=(",", ": "),
        )
        + "\n"
    )


def canonical_bytes(value: Any) -> bytes:
    return canonical_json(value).encode("utf-8")
