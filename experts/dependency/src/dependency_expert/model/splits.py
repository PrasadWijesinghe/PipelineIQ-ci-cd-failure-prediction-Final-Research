from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.model_selection import GroupKFold

HISTORY_FEATURES: tuple[str, ...] = (
    "repo_dep_fail_rate_30d",
    "repo_dep_fail_rate_90d",
    "recent_dep_failure_streak",
    "hours_since_last_dep_failure",
    "touched_previously_failing_pkg",
)

MANIFEST_AND_CONTEXT_FEATURES: tuple[str, ...] = (
    "manifest_files_changed",
    "deps_added_count",
    "deps_removed_count",
    "deps_updated_count",
    "major_version_bumps",
    "minor_version_bumps",
    "patch_version_bumps",
    "wildcard_or_git_spec_added",
    "peer_deps_changed_count",
    "engines_field_changed",
    "overrides_or_resolutions_changed",
    "lifecycle_scripts_changed",
    "manifest_lines_added",
    "manifest_lines_deleted",
    "lockfiles_changed_count",
    "lockfile_lines_added",
    "lockfile_lines_deleted",
    "manifest_changed_without_lockfile",
    "lockfile_changed_without_manifest",
    "multiple_lockfiles_present",
    "node_version_count",
    "node_major_min",
    "node_major_max",
    "node_major_spread",
    "workflow_or_node_config_changed",
    "uses_frozen_lockfile_install",
    "has_windows_or_macos_runner",
    "is_dependency_bot_branch",
    "is_pull_request",
)

ALL_FEATURES: tuple[str, ...] = MANIFEST_AND_CONTEXT_FEATURES + HISTORY_FEATURES

ABLATION_SETS: dict[str, tuple[str, ...]] = {
    "history_only": HISTORY_FEATURES,
    "manifest_and_context_only": MANIFEST_AND_CONTEXT_FEATURES,
    "full_34": ALL_FEATURES,
}


@dataclass(frozen=True)
class FoldIndices:
    name: str
    train_idx: np.ndarray
    test_idx: np.ndarray


def sort_chronologically(df: pd.DataFrame, time_col: str = "created_at") -> pd.DataFrame:
    """Sort rows strictly in ascending timestamp order (tie-break by run_id)."""
    sort_cols = [time_col] + (["run_id"] if "run_id" in df.columns else [])
    return df.sort_values(sort_cols, kind="mergesort").reset_index(drop=True)


def chronological_holdout(
    df: pd.DataFrame,
    train_frac: float = 0.8,
    time_col: str = "created_at",
) -> FoldIndices:
    """Single chronological train/test split (no future leakage)."""
    if not 0.0 < train_frac < 1.0:
        raise ValueError("train_frac must be between 0 and 1.")
    ordered = sort_chronologically(df, time_col=time_col)
    n = len(ordered)
    cut = int(n * train_frac)
    return FoldIndices(
        name="chronological_holdout",
        train_idx=np.arange(0, cut),
        test_idx=np.arange(cut, n),
    )


def walk_forward_splits(
    df: pd.DataFrame,
    n_splits: int = 3,
    min_train_frac: float = 0.4,
    time_col: str = "created_at",
) -> Iterator[FoldIndices]:
    """Expanding-window walk-forward splits over chronologically ordered rows."""
    if n_splits < 1:
        raise ValueError("n_splits must be >= 1.")
    ordered = sort_chronologically(df, time_col=time_col)
    n = len(ordered)
    start = max(1, int(n * min_train_frac))
    remaining = n - start
    if remaining < n_splits:
        raise ValueError(
            f"Not enough rows ({remaining}) after min_train_frac for {n_splits} splits."
        )
    step = remaining // n_splits
    for i in range(n_splits):
        train_end = start + i * step
        test_end = n if i == n_splits - 1 else train_end + step
        yield FoldIndices(
            name=f"walk_forward_{i + 1}",
            train_idx=np.arange(0, train_end),
            test_idx=np.arange(train_end, test_end),
        )


def repo_group_kfold(
    df: pd.DataFrame,
    n_splits: int = 5,
    group_col: str = "repository",
) -> Iterator[FoldIndices]:
    """Repo-level GroupKFold to test cross-repository generalization."""
    groups = df[group_col].to_numpy()
    unique_groups = len(np.unique(groups))
    actual_splits = min(n_splits, unique_groups)
    if actual_splits < 2:
        raise ValueError(
            f"Need at least 2 unique '{group_col}' values for GroupKFold; found {unique_groups}."
        )
    gkf = GroupKFold(n_splits=actual_splits)
    for i, (tr, te) in enumerate(gkf.split(df, groups=groups), start=1):
        yield FoldIndices(
            name=f"group_kfold_{i}",
            train_idx=tr,
            test_idx=te,
        )
