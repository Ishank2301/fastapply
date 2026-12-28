from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from fastapply.models import AppConfig, CareerLedger, CompanySlug


def _read_yaml(path: Path) -> dict[str, Any]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path}")
    return raw


def load_config(path: Path) -> AppConfig:
    return AppConfig.model_validate(_read_yaml(path))


def load_ledger(path: Path) -> CareerLedger:
    return CareerLedger.model_validate(_read_yaml(path))


def load_slugs(path: Path) -> list[CompanySlug]:
    data = _read_yaml(path)
    entries = data.get("companies", [])
    if not isinstance(entries, list):
        raise ValueError(f"Expected 'companies' list in {path}")
    return [CompanySlug.model_validate(item) for item in entries]
