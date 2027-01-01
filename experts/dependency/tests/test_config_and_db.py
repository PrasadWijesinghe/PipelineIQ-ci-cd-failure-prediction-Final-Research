from __future__ import annotations

import json
from pathlib import Path

import pytest
from dependency_expert.config import (
    DB_SCHEMA,
    DEFAULT_PORT,
    EXPERT,
    MODEL_BUNDLE_ENV,
    QUEUE_NAME,
    make_details,
    model_bundle_path,
    port,
)
from dependency_expert.db import metadata

from shared.contracts import DependencyDetails, RoutedFailure

FIXTURES = Path(__file__).parent / "fixtures"


def test_config_constants_and_db_schema() -> None:
    assert QUEUE_NAME == f"diagnose:{EXPERT.value}"
    assert metadata.schema == DB_SCHEMA


def test_model_bundle_path_handles_unset_blank_and_trimmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MODEL_BUNDLE_ENV, raising=False)
    assert model_bundle_path() is None

    monkeypatch.setenv(MODEL_BUNDLE_ENV, "   ")
    assert model_bundle_path() is None

    monkeypatch.setenv(MODEL_BUNDLE_ENV, "  models/dep_v1.joblib  ")
    assert model_bundle_path() == "models/dep_v1.joblib"


def test_port_uses_default_or_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EXPERT_PORT", raising=False)
    assert port() == DEFAULT_PORT

    monkeypatch.setenv("EXPERT_PORT", "8001")
    assert port() == 8001


def test_make_details_returns_dependency_details() -> None:
    raw = json.loads((FIXTURES / "routed_failure.json").read_text(encoding="utf-8"))
    failure = RoutedFailure.model_validate(raw)
    details = make_details(failure)
    assert isinstance(details, DependencyDetails)
    assert details.kind == "other"
