from __future__ import annotations

import pytest
from dependency_expert.config import MODEL_BUNDLE_ENV, MODEL_VERSION
from dependency_expert.predict import (
    _build_top_factors,
    active_model_version,
    stub_probability,
)


def test_stub_probability_is_deterministic_and_bounded() -> None:
    p1 = stub_probability("a" * 40)
    p2 = stub_probability("a" * 40)
    assert p1 == p2
    assert 0.01 <= p1 < 0.2


def test_build_top_factors_below_threshold_returns_empty() -> None:
    assert _build_top_factors(None, {"changed_files": 5}, probability=0.4, threshold=0.5) == []


def test_build_top_factors_sorts_by_abs_and_caps_at_five() -> None:
    features = {
        "f1": 1,
        "f2": -10,
        "f3": 3,
        "f4": 0,
        "f5": True,
        "f6": 7.5,
        "f7": -2,
        "f8": 4,
    }
    factors = _build_top_factors(None, features, probability=0.8, threshold=0.5)
    assert len(factors) == 5
    assert [f.feature for f in factors] == ["f2", "f6", "f8", "f3", "f7"]


def test_build_top_factors_falls_back_when_no_active_numeric_features() -> None:
    factors = _build_top_factors(
        None, {"flag": False, "zero": 0}, probability=0.72, threshold=0.5
    )
    assert len(factors) == 1
    assert factors[0].feature == "model_probability"
    assert factors[0].value == 0.72
    assert factors[0].shap_value == pytest.approx(0.22)


def test_active_model_version_returns_stub_when_env_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(MODEL_BUNDLE_ENV, raising=False)
    assert active_model_version() == MODEL_VERSION