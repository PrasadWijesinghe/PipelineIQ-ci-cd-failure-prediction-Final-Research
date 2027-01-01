from __future__ import annotations

import numpy as np
import pandas as pd
from dependency_expert.model.artifacts import ModelBundle, build_bundle
from dependency_expert.model.predict import map_risk_level, predict_batch, predict_single
from dependency_expert.model.splits import ALL_FEATURES
from dependency_expert.model.train import build_model, make_feature_matrix


def _fit_bundle(threshold: float = 0.5) -> ModelBundle:
    rng = np.random.default_rng(5)
    n = 24
    df = pd.DataFrame({col: rng.normal(size=n) for col in ALL_FEATURES})
    y = np.array([0] * 12 + [1] * 12, dtype=int)
    X = make_feature_matrix(df, ALL_FEATURES)
    model = build_model("logreg", y)
    model.fit(X, y)
    return build_bundle(
        pipeline=model,
        model_name="logreg",
        model_version="d5-pred-test",
        dataset_version="synthetic",
        threshold=threshold,
        metrics={"f1": 0.5},
    )


def test_map_risk_level_boundaries() -> None:
    assert map_risk_level(0.0) == "low"
    assert map_risk_level(0.349) == "low"
    assert map_risk_level(0.35) == "medium"
    assert map_risk_level(0.699) == "medium"
    assert map_risk_level(0.7) == "high"
    assert map_risk_level(1.0) == "high"


def test_predict_single_handles_missing_features_and_metadata() -> None:
    bundle = _fit_bundle(threshold=0.5)
    partial = {ALL_FEATURES[0]: 1.5, ALL_FEATURES[1]: 0.0}
    out = predict_single(bundle, partial)

    assert 0.0 <= out["probability"] <= 1.0
    assert out["prediction"] == int(out["probability"] >= bundle.threshold)
    assert out["risk_level"] == map_risk_level(out["probability"])
    assert out["threshold"] == 0.5
    assert out["model_name"] == "logreg"
    assert out["model_version"] == "d5-pred-test"
    assert set(out["missing_features"]) == set(ALL_FEATURES[2:])


def test_predict_batch_preserves_index_and_fills_missing_columns() -> None:
    bundle = _fit_bundle(threshold=0.45)
    df = pd.DataFrame(
        {
            ALL_FEATURES[0]: [0.1, -0.2, 1.3],
            ALL_FEATURES[1]: [1.0, 2.0, 0.5],
        },
        index=["r1", "r2", "r3"],
    )
    preds = predict_batch(bundle, df)

    assert list(preds.index) == ["r1", "r2", "r3"]
    assert list(preds.columns) == ["probability", "prediction", "risk_level"]
    assert preds["probability"].between(0.0, 1.0).all()
    assert list(preds["prediction"]) == [int(p >= bundle.threshold) for p in preds["probability"]]
    assert list(preds["risk_level"]) == [map_risk_level(float(p)) for p in preds["probability"]]
