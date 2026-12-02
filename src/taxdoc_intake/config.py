"""Firm configuration: ``firms/<firm_id>/firm.toml``.

Loading fails before any document is touched if a field is missing or invalid, or if a
configured path would escape the firm's own directory.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Kpi:
    manual_minutes_per_client: Decimal
    review_minutes_per_client: Decimal
    review_minutes_per_flagged_doc: Decimal
    extractor_price_per_page: Decimal


@dataclass(frozen=True)
class FirmConfig:
    firm_id: str
    firm_name: str
    firm_dir: Path
    engagement_year: int
    mode: str  # offline | google
    inbox: Path
    clients: Path
    checklist: Path
    email_template: Path
    extractor_provider: str  # recorded | textract
    staging_bucket: str
    min_field_confidence: Decimal
    cross_check_tolerance: Decimal
    ai_email_wording: bool
    ai_triage: bool
    kpi: Kpi


def _decimal(table: dict, key: str, default: str) -> Decimal:
    raw = table.get(key, default)
    if isinstance(raw, bool):
        raise ConfigError(f"{key} must be a number")
    try:
        return Decimal(str(raw))
    except InvalidOperation as exc:
        raise ConfigError(f"{key} must be a number, got {raw!r}") from exc


def _inside(firm_dir: Path, raw: str, what: str) -> Path:
    """Resolve a path relative to the firm directory and refuse anything outside it."""
    path = (firm_dir / raw).resolve()
    if firm_dir.resolve() not in (path, *path.parents):
        raise ConfigError(f"{what} resolves outside the firm directory: {raw}")
    return path


def load_config(firm_dir: Path) -> FirmConfig:
    firm_dir = Path(firm_dir)
    toml_path = firm_dir / "firm.toml"
    if not toml_path.is_file():
        raise ConfigError(f"missing {toml_path}")
    try:
        data = tomllib.loads(toml_path.read_text())
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{toml_path} is not valid TOML: {exc}") from exc

    def need(key: str, kind: type):
        if key not in data:
            raise ConfigError(f"firm.toml is missing '{key}'")
        if not isinstance(data[key], kind) or isinstance(data[key], bool) and kind is int:
            raise ConfigError(f"'{key}' must be {kind.__name__}")
        return data[key]

    firm_id = need("firm_id", str)
    if firm_id != firm_dir.name:
        raise ConfigError(f"firm_id '{firm_id}' does not match its folder '{firm_dir.name}'")
    year = need("engagement_year", int)
    if not 2000 <= year <= 2100:
        raise ConfigError(f"engagement_year {year} is not plausible")
    mode = data.get("mode", "offline")
    if mode not in ("offline", "google"):
        raise ConfigError(f"mode must be offline or google, got {mode!r}")

    storage = data.get("storage", {})
    extractor = data.get("extractor", {})
    ai = data.get("ai", {})
    kpi = data.get("kpi", {})

    provider = extractor.get("provider", "recorded")
    if provider not in ("recorded", "textract"):
        raise ConfigError(f"extractor.provider must be recorded or textract, got {provider!r}")
    bucket = extractor.get("staging_bucket", "")
    if provider == "textract" and not bucket:
        raise ConfigError("extractor.staging_bucket is required when provider is textract")

    threshold = _decimal(extractor, "min_field_confidence", "0.80")
    if not Decimal(0) <= threshold <= Decimal(1):
        raise ConfigError("extractor.min_field_confidence must be between 0 and 1")

    return FirmConfig(
        firm_id=firm_id,
        firm_name=str(data.get("firm_name", firm_id)),
        firm_dir=firm_dir,
        engagement_year=year,
        mode=mode,
        inbox=_inside(firm_dir, storage.get("inbox", "inbox"), "storage.inbox"),
        clients=_inside(firm_dir, data.get("clients", "clients.csv"), "clients"),
        checklist=_inside(firm_dir, data.get("checklist", "checklist.csv"), "checklist"),
        email_template=_inside(
            firm_dir, data.get("email", {}).get("template", "reminder.txt"), "email.template"
        ),
        extractor_provider=provider,
        staging_bucket=bucket,
        min_field_confidence=threshold,
        cross_check_tolerance=_decimal(extractor, "cross_check_tolerance", "1.00"),
        ai_email_wording=bool(ai.get("email_wording", True)),
        ai_triage=bool(ai.get("triage", True)),
        kpi=Kpi(
            manual_minutes_per_client=_decimal(kpi, "manual_minutes_per_client", "15"),
            review_minutes_per_client=_decimal(kpi, "review_minutes_per_client", "2"),
            review_minutes_per_flagged_doc=_decimal(kpi, "review_minutes_per_flagged_doc", "3"),
            extractor_price_per_page=_decimal(kpi, "extractor_price_per_page", "0"),
        ),
    )
