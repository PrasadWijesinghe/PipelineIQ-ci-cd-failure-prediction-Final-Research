from __future__ import annotations

import numpy as np
import pandas as pd
import pytest
from dependency_expert.model.audit import SHORTCUT_CANDIDATES, compute_shap_importance
from dependency_expert.model.splits import ALL_FEATURES
from dependency_expert.model.train import build_model, make_feature_matrix


def test_shortcut_candidates_include_history_and_pr_flag() -> None:
    assert "repo_dep_fail_rate_30d" in SHORTCUT_CANDIDATES
    assert "repo_dep_fail_rate_90d" in SHORTCUT_CANDIDATES
    assert "recent_dep_failure_streak" in SHORTCUT_CANDIDATES
    assert "hours_since_last_dep_failure" in SHORTCUT_CANDIDATES
    assert "is_pull_request" in SHORTCUT_CANDIDATES


def test_compute_shap_importance_returns_ranked_table() -> None:
    pytest.importorskip("shap")
    rng = np.random.default_rng(12)
    n = 30
    df = pd.DataFrame({col: rng.normal(size=n) for col in ALL_FEATURES})
    # Make one shortcut feature strongly correlated with y_dep.
    y = (df["repo_dep_fail_rate_30d"] > 0).astype(int).to_numpy()
    X = make_feature_matrix(df, ALL_FEATURES)

    model = build_model("rf", y)
    model.fit(X, y)

    top_k = 10
    result = compute_shap_importance(model, X, X, top_k=top_k)

    assert list(result.columns) == [
        "feature",
        "mean_abs_shap",
        "share_pct",
        "is_shortcut_candidate",
    ]
    assert len(result) == top_k
    assert result["mean_abs_shap"].is_monotonic_decreasing
    assert result["mean_abs_shap"].ge(0.0).all()
    assert 0.0 < float(result["share_pct"].sum()) <= 100.01
    for _, row in result.iterrows():
        assert row["is_shortcut_candidate"] == (row["feature"] in SHORTCUT_CANDIDATES)
