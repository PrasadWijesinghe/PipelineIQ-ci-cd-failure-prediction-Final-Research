from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from dependency_expert.model.evaluate import compute_binary_metrics, run_ablation_suite
from dependency_expert.model.splits import ABLATION_SETS, ALL_FEATURES
from dependency_expert.model.train import (
    build_model,
    compute_scale_pos_weight,
    make_feature_matrix,
)
from sklearn.pipeline import Pipeline


def _make_synthetic_df(n_rows: int = 36) -> pd.DataFrame:
    rng = np.random.default_rng(21)
    data: dict[str, object] = {col: rng.normal(size=n_rows) for col in ALL_FEATURES}
    data["y_dep"] = [i % 2 for i in range(n_rows)]
    data["repository"] = ["org/repo-a" if i < n_rows // 2 else "org/repo-b" for i in range(n_rows)]
    data["workflow_path"] = [".github/workflows/ci.yml" for _ in range(n_rows)]
    data["created_at"] = pd.date_range("2026-02-01", periods=n_rows, freq="D", tz="UTC")
    return pd.DataFrame(data)


def test_make_feature_matrix_coerces_to_float64() -> None:
    df = pd.DataFrame({"a": [1, "bad", None], "b": [True, False, True], "extra": [9, 9, 9]})
    X = make_feature_matrix(df, ("a", "b"))
    assert list(X.columns) == ["a", "b"]
    assert all(dtype == np.float64 for dtype in X.dtypes)
    assert np.isnan(X.loc[1, "a"])
    assert np.isnan(X.loc[2, "a"])


def test_compute_scale_pos_weight_cases() -> None:
    assert compute_scale_pos_weight(np.array([0, 0, 0, 1], dtype=int)) == 3.0
    assert compute_scale_pos_weight(np.array([0, 1, 0, 1], dtype=int)) == 1.0
    assert compute_scale_pos_weight(np.array([1, 1, 1, 0], dtype=int)) == 1.0
    assert compute_scale_pos_weight(np.array([0, 0, 0], dtype=int)) == 1.0


def test_build_model_supported_and_invalid_names() -> None:
    y = np.array([0, 1, 0, 1], dtype=int)
    for name in ("logreg", "rf", "xgb", "lgbm"):
        pipe = build_model(name, y)
        assert isinstance(pipe, Pipeline)
        assert "imputer" in pipe.named_steps
        assert "clf" in pipe.named_steps

    with pytest.raises(ValueError, match="Unknown model_name"):
        build_model("unknown_clf", y)


def test_compute_binary_metrics_handles_single_and_dual_class() -> None:
    dual = compute_binary_metrics(
        y_true=np.array([0, 1, 0, 1], dtype=int),
        y_pred=np.array([0, 1, 1, 1], dtype=int),
        y_score=np.array([0.1, 0.9, 0.6, 0.8], dtype=float),
    )
    assert dual["pred_pos"] == 3
    assert dual["pr_auc"] is not None
    assert dual["roc_auc"] is not None
    assert 0.0 <= float(dual["f1"] or 0.0) <= 1.0

    single = compute_binary_metrics(
        y_true=np.array([0, 0, 0], dtype=int),
        y_pred=np.array([0, 1, 0], dtype=int),
        y_score=np.array([0.1, 0.8, 0.2], dtype=float),
    )
    assert single["pr_auc"] is None
    assert single["roc_auc"] is None
    assert single["pred_pos"] == 1


def test_run_ablation_suite_chronological_and_invalid_mode() -> None:
    df = _make_synthetic_df()
    res = run_ablation_suite(df, model_names=("logreg",), split_mode="chronological")
    assert not res.empty
    assert set(res["ablation"]) == set(ABLATION_SETS)
    assert set(res["model"]) == {"majority", "parrot", "logreg"}

    # Baselines should be emitted only once (on the first ablation set)
    baseline_rows = res[res["model"].isin(["majority", "parrot"])]
    assert len(baseline_rows) == 2

    with pytest.raises(ValueError, match="Unknown split_mode"):
        run_ablation_suite(df, model_names=("logreg",), split_mode="invalid_mode")
