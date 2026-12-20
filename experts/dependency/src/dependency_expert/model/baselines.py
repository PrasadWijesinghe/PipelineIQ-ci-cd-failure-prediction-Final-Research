from __future__ import annotations

import numpy as np
import pandas as pd


def majority_class_predict(y_train: np.ndarray, n_test: int) -> np.ndarray:
    """Always predict the most frequent class observed in y_train."""
    if len(y_train) == 0:
        return np.zeros(n_test, dtype=int)
    pos_rate = float(np.mean(y_train))
    label = 1 if pos_rate >= 0.5 else 0
    return np.full(n_test, label, dtype=int)


def parrot_predict(
    df_ordered: pd.DataFrame,
    train_idx: np.ndarray,
    test_idx: np.ndarray,
    target_col: str = "y_dep",
    group_cols: tuple[str, ...] = ("repository", "workflow_path"),
    default_label: int = 0,
) -> np.ndarray:
    """Echo the immediately previous outcome per (repository, workflow_path).

    Strictly causal: only labels from rows BEFORE each test row are visible.
    Matches the 'Parrot' baseline highlighted in Sun (2024).
    """
    last_seen: dict[tuple[object, ...], int] = {}
    y = df_ordered[target_col].to_numpy(dtype=int)
    keys = [tuple(row) for row in df_ordered[list(group_cols)].itertuples(index=False, name=None)]

    train_set = set(int(i) for i in train_idx)
    test_map: dict[int, int] = {}
    test_set = set(int(i) for i in test_idx)

    for idx in range(len(df_ordered)):
        key = keys[idx]
        if idx in test_set:
            test_map[idx] = last_seen.get(key, default_label)
        if idx in train_set or idx in test_set:
            last_seen[key] = int(y[idx])

    return np.array([test_map[int(i)] for i in test_idx], dtype=int)
