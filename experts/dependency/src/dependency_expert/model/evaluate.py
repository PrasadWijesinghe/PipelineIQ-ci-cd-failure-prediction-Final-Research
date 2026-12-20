from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import (
    average_precision_score,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)

from dependency_expert.model.baselines import majority_class_predict, parrot_predict
from dependency_expert.model.splits import (
    ABLATION_SETS,
    FoldIndices,
    chronological_holdout,
    repo_group_kfold,
    sort_chronologically,
    walk_forward_splits,
)
from dependency_expert.model.train import build_model, make_feature_matrix


def compute_binary_metrics(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    y_score: np.ndarray | None = None,
) -> dict[str, float | None]:
    """Compute imbalance-safe binary metrics (handles single-class test folds)."""
    has_both = len(np.unique(y_true)) == 2
    pr_auc: float | None = None
    roc_auc: float | None = None
    if y_score is not None and has_both:
        pr_auc = float(average_precision_score(y_true, y_score))
        roc_auc = float(roc_auc_score(y_true, y_score))

    return {
        "precision": float(precision_score(y_true, y_pred, zero_division=0)),
        "recall": float(recall_score(y_true, y_pred, zero_division=0)),
        "f1": float(f1_score(y_true, y_pred, zero_division=0)),
        "pr_auc": pr_auc,
        "roc_auc": roc_auc,
        "pred_pos": int(np.sum(y_pred == 1)),
    }


def _evaluate_fold(
    df_ordered: pd.DataFrame,
    fold: FoldIndices,
    ablation_name: str,
    feature_cols: tuple[str, ...],
    model_names: tuple[str, ...],
    threshold: float = 0.5,
    include_baselines: bool = True,
) -> list[dict[str, Any]]:
    y = df_ordered["y_dep"].to_numpy(dtype=int)
    y_train, y_test = y[fold.train_idx], y[fold.test_idx]
    rows: list[dict[str, Any]] = []

    base_meta = {
        "fold": fold.name,
        "ablation": ablation_name,
        "n_train": int(len(y_train)),
        "train_pos": int(np.sum(y_train == 1)),
        "n_test": int(len(y_test)),
        "test_pos": int(np.sum(y_test == 1)),
    }

    if include_baselines:
        maj_pred = majority_class_predict(y_train, len(y_test))
        rows.append({**base_meta, "model": "majority", **compute_binary_metrics(y_test, maj_pred)})

        parrot_pred = parrot_predict(df_ordered, fold.train_idx, fold.test_idx)
        rows.append({**base_meta, "model": "parrot", **compute_binary_metrics(y_test, parrot_pred)})

    X = make_feature_matrix(df_ordered, feature_cols)
    X_train, X_test = X.iloc[fold.train_idx], X.iloc[fold.test_idx]

    if len(np.unique(y_train)) < 2:
        for name in model_names:
            rows.append({**base_meta, "model": name, "status": "skipped_single_class_train"})
        return rows

    for name in model_names:
        model = build_model(name, y_train)
        model.fit(X_train, y_train)
        probs = model.predict_proba(X_test)[:, 1]
        preds = (probs >= threshold).astype(int)
        rows.append(
            {
                **base_meta,
                "model": name,
                "status": "ok",
                **compute_binary_metrics(y_test, preds, y_score=probs),
            }
        )
    return rows


def run_ablation_suite(
    df: pd.DataFrame,
    model_names: tuple[str, ...] = ("logreg", "rf", "xgb", "lgbm"),
    split_mode: str = "chronological",
    n_splits: int = 3,
    threshold: float = 0.5,
) -> pd.DataFrame:
    """Run 3-way ablation + baselines under chronological, walk-forward, or GroupKFold splits."""
    df_ordered = sort_chronologically(df)

    if split_mode == "chronological":
        folds = [chronological_holdout(df_ordered)]
    elif split_mode == "walk_forward":
        folds = list(walk_forward_splits(df_ordered, n_splits=n_splits))
    elif split_mode == "group_kfold":
        folds = list(repo_group_kfold(df_ordered, n_splits=n_splits))
    else:
        raise ValueError(f"Unknown split_mode: {split_mode!r}")

    records: list[dict[str, Any]] = []
    for fold in folds:
        for idx, (ablation_name, feat_cols) in enumerate(ABLATION_SETS.items()):
            records.extend(
                _evaluate_fold(
                    df_ordered=df_ordered,
                    fold=fold,
                    ablation_name=ablation_name,
                    feature_cols=feat_cols,
                    model_names=model_names,
                    threshold=threshold,
                    include_baselines=(idx == 0),
                )
            )
    return pd.DataFrame(records)
