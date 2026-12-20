from __future__ import annotations

import numpy as np
import pandas as pd
from dependency_expert.model.baselines import majority_class_predict, parrot_predict
from dependency_expert.model.evaluate import compute_binary_metrics
from dependency_expert.model.splits import (
    ABLATION_SETS,
    ALL_FEATURES,
    chronological_holdout,
    repo_group_kfold,
    sort_chronologically,
    walk_forward_splits,
)


def _make_sample_df() -> pd.DataFrame:
    rows = []
    for i in range(20):
        repo = "org/a" if i % 2 == 0 else "org/b"
        rows.append(
            {
                "repository": repo,
                "run_id": 100 + i,
                "workflow_path": ".github/workflows/ci.yml",
                "created_at": f"2026-12-{1 + i:02d}T10:00:00+00:00",
                "y_dep": 1 if i in (2, 7, 13, 18) else 0,
            }
        )
    return pd.DataFrame(rows)


def test_ablation_sets_partition_all_features() -> None:
    assert len(ALL_FEATURES) == 34
    assert len(ABLATION_SETS["history_only"]) == 5
    assert len(ABLATION_SETS["manifest_and_context_only"]) == 29
    assert set(ABLATION_SETS["history_only"]).isdisjoint(ABLATION_SETS["manifest_and_context_only"])


def test_chronological_holdout_has_no_future_leakage() -> None:
    df = sort_chronologically(_make_sample_df().sample(frac=1.0, random_state=7))
    fold = chronological_holdout(df, train_frac=0.75)
    assert len(set(fold.train_idx) & set(fold.test_idx)) == 0
    assert df.loc[fold.train_idx, "created_at"].max() <= df.loc[fold.test_idx, "created_at"].min()


def test_walk_forward_splits_are_expanding_and_ordered() -> None:
    df = sort_chronologically(_make_sample_df())
    folds = list(walk_forward_splits(df, n_splits=3, min_train_frac=0.4))
    assert len(folds) == 3
    prev_train_len = 0
    for f in folds:
        assert len(f.train_idx) > prev_train_len
        assert f.train_idx.max() < f.test_idx.min()
        prev_train_len = len(f.train_idx)


def test_repo_group_kfold_has_zero_repo_overlap() -> None:
    df = _make_sample_df()
    folds = list(repo_group_kfold(df, n_splits=2))
    assert len(folds) == 2
    for f in folds:
        tr_repos = set(df.iloc[f.train_idx]["repository"])
        te_repos = set(df.iloc[f.test_idx]["repository"])
        assert tr_repos.isdisjoint(te_repos)


def test_parrot_predict_is_strictly_causal() -> None:
    df = sort_chronologically(_make_sample_df())
    fold = chronological_holdout(df, train_frac=0.6)
    preds_orig = parrot_predict(df, fold.train_idx, fold.test_idx)

    # Flip the very last label: earlier predictions must remain unchanged.
    df_flipped = df.copy()
    last_idx = len(df_flipped) - 1
    df_flipped.loc[last_idx, "y_dep"] = 1 - int(df_flipped.loc[last_idx, "y_dep"])
    preds_flipped = parrot_predict(df_flipped, fold.train_idx, fold.test_idx)

    assert np.array_equal(preds_orig, preds_flipped)


def test_majority_class_and_single_class_metrics() -> None:
    y_train = np.array([0, 0, 0, 1])
    preds = majority_class_predict(y_train, n_test=4)
    assert np.all(preds == 0)

    metrics = compute_binary_metrics(
        y_true=np.zeros(4, dtype=int),
        y_pred=preds,
        y_score=np.array([0.1, 0.2, 0.3, 0.4]),
    )
    assert metrics["pr_auc"] is None
    assert metrics["roc_auc"] is None
    assert metrics["f1"] == 0.0
