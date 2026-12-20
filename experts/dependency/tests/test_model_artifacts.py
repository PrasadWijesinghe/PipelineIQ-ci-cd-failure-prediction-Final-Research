from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from dependency_expert.model.artifacts import (
    ModelBundle,
    build_bundle,
    load_bundle,
    save_bundle,
)
from dependency_expert.model.predict import map_risk_level, predict_batch, predict_single
from dependency_expert.model.splits import ALL_FEATURES
from dependency_expert.model.train import build_model, make_feature_matrix


def _fit_dummy_bundle(model_name: str = "logreg") -> ModelBundle:
    rng = np.random.default_rng(42)
    n = 24
    data = {col: rng.normal(size=n) for col in ALL_FEATURES}
    df = pd.DataFrame(data)
    y = np.array([0] * 12 + [1] * 12, dtype=int)
    X = make_feature_matrix(df, ALL_FEATURES)
    model = build_model(model_name, y)
    model.fit(X, y)
    return build_bundle(
        pipeline=model,
        model_name=model_name,
        model_version="d5-test-v0",
        dataset_version="synthetic",
        threshold=0.5,
        metrics={"f1": 0.5},
    )


def test_bundle_save_load_round_trip(tmp_path: Path) -> None:
    bundle = _fit_dummy_bundle()
    out = save_bundle(bundle, tmp_path / "dep_model.joblib")
    loaded = load_bundle(out)

    assert loaded.model_name == "logreg"
    assert loaded.model_version == "d5-test-v0"
    assert loaded.feature_names == ALL_FEATURES
    assert loaded.threshold == 0.5

    sample = {col: 0.0 for col in ALL_FEATURES}
    r1 = predict_single(bundle, sample)
    r2 = predict_single(loaded, sample)
    assert r1 == r2


def test_predict_single_handles_missing_features() -> None:
    bundle = _fit_dummy_bundle()
    res = predict_single(bundle, {"patch_version_bumps": 2.0})
    assert 0.0 <= res["probability"] <= 1.0
    assert res["prediction"] in (0, 1)
    assert res["risk_level"] in ("low", "medium", "high")
    assert len(res["missing_features"]) == len(ALL_FEATURES) - 1


def test_predict_batch_preserves_index_and_shape() -> None:
    bundle = _fit_dummy_bundle()
    df = pd.DataFrame([{col: 0.1 for col in ALL_FEATURES}, {col: -0.5 for col in ALL_FEATURES}])
    df.index = [10, 20]
    out = predict_batch(bundle, df)
    assert list(out.index) == [10, 20]
    assert list(out.columns) == ["probability", "prediction", "risk_level"]
    assert len(out) == 2


def test_map_risk_level_boundaries() -> None:
    assert map_risk_level(0.1) == "low"
    assert map_risk_level(0.35) == "medium"
    assert map_risk_level(0.7) == "high"


def test_load_bundle_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_bundle(tmp_path / "nope.joblib")
