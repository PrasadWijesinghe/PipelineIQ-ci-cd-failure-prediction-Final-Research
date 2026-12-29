"""Out-of-fold scores of the nested models: the v4 score, and what each feature group adds to it.

Every model is `v4 part + extra part`. The v4 part (intercept and slope on the v4 log-odds) is
fitted first and is the same in all models, so a model can only differ from "v4 alone" through its
extra part: a ridge logistic regression with the v4 part as fixed offset.

The extra part of every model except "v4 alone" also holds the number of changed files. Matching
makes the two sides similar in size, not equal, and a larger change reaches more tests. Without
this, a feature that only measures size could win; with it, `v4_px` knows the size too, so such a
feature cannot beat it.

Extra features are deviations from the mean of the same repo's earlier commits. A value that only
says which repo it is becomes 0 and cannot help. A repo without earlier commits has no extra part.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np
import pandas as pd

from .settings import GateSettings
from .units import epoch_days

V4 = "v4"
MODELS: dict[str, tuple[str, ...]] = {
    V4: (),
    "v4_px": ("px_",),
    "v4_ig": ("ig_",),
    "v4_igh": ("igh_",),
    "v4_ig_igh": ("ig_", "igh_"),
}
SIZE = "changed_files"
# Constant in the sample: commits without a map are left out on both sides.
_NOT_USED = ("ig_map_missing",)
_TINY = 1e-9


def ridge_logistic(
    x: np.ndarray, y: np.ndarray, weight: np.ndarray, offset: np.ndarray, penalty: np.ndarray
) -> np.ndarray:
    """Coefficients of a weighted logistic regression with a fixed offset (Newton's method)."""

    def loss(b: np.ndarray) -> float:
        z = offset + x @ b
        return float((weight * (np.logaddexp(0, z) - y * z)).sum() + 0.5 * (penalty * b * b).sum())

    beta = np.zeros(x.shape[1])
    current = loss(beta)
    for _ in range(50):
        p = 1 / (1 + np.exp(-np.clip(offset + x @ beta, -30, 30)))
        gradient = x.T @ (weight * (p - y)) + penalty * beta
        hessian = (x.T * (weight * p * (1 - p))) @ x + np.diag(penalty + _TINY)
        step = np.linalg.solve(hessian, gradient)
        size = 1.0
        while size > 1e-4 and loss(beta - size * step) > current:
            size /= 2
        beta = beta - size * step
        previous, current = current, loss(beta)
        if abs(previous - current) < 1e-9 * (1 + abs(previous)):
            break
    return beta


def model_columns(columns: Sequence[str], model: str) -> list[str]:
    """The extra feature columns of one model."""
    prefixes = MODELS[model]
    return [c for c in columns if prefixes and c.startswith(prefixes) and c not in _NOT_USED]


def _extra_part(
    values: np.ndarray, repos: np.ndarray, train: np.ndarray, test: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Standardised deviations from the repo's training mean; missing values get their own flag.

    Returns the training rows, the scored rows, and which input column each output column is from.
    """
    absent = np.isnan(values)
    columns = np.hstack([values, absent.astype(float)])
    source = np.tile(np.arange(values.shape[1]), 2)
    out = np.zeros_like(columns)
    seen = train | test
    for repo in np.unique(repos[seen]):
        rows = repos == repo
        past = columns[rows & train]
        if not len(past):
            continue
        known = (~np.isnan(past)).sum(axis=0)
        mean = np.where(known > 0, np.nansum(past, axis=0) / np.maximum(known, 1), np.nan)
        out[rows] = columns[rows] - mean
    # DEFAULT: a missing value counts as the repo's average; the flag column keeps "missing" itself.
    out = np.nan_to_num(out, nan=0.0)
    spread = out[train].std(axis=0)
    usable = spread > 1e-9
    scaled = out[:, usable] / spread[usable]
    return scaled[train], scaled[test], source[usable]


def fold_starts(times: np.ndarray, folds: int) -> list[float]:
    """Start time of each time-ordered block; the first one starts at the first commit."""
    ordered = np.sort(times)
    return [float(ordered[k * len(ordered) // folds]) for k in range(folds)]


def score_models(
    sample: pd.DataFrame, settings: GateSettings, models: Sequence[str] = tuple(MODELS)
) -> pd.DataFrame:
    """One score column per model; missing for commits of the warm-up folds.

    A block is scored by models trained only on commits strictly older than the block's start.
    Each commit is one row, so no commit is on both sides.
    """
    out = pd.DataFrame(np.nan, index=sample.index, columns=list(models))
    if sample.empty:
        return out
    times = epoch_days(sample["time"])
    y = sample["failing"].to_numpy(float)
    weight = sample["weight"].to_numpy(float)
    v4 = sample["v4_logit"].to_numpy(float)
    repos = sample["repo"].to_numpy(str)
    files = sample[SIZE].to_numpy(float)
    size = np.column_stack([np.log1p(files), files])
    # DEFAULT: ties of the v4 score are broken at random, in the same way for every model.
    # Otherwise a model that only adds noise would beat a v4 score with many equal values.
    ties = np.random.default_rng(settings.seed).standard_normal(len(sample)) * 1e-7
    starts = fold_starts(times, settings.folds)
    ends = [*starts[1:], np.inf]
    for k in range(settings.warmup_folds, settings.folds):
        test = (times >= starts[k]) & (times < ends[k])
        train = times < starts[k]
        if not test.any() or len(np.unique(y[train])) < 2:
            continue
        centre, spread = v4[train].mean(), v4[train].std() or 1.0
        z = (v4 - centre) / spread
        x = np.column_stack([np.ones(len(z)), z])
        intercept, slope = ridge_logistic(
            x[train], y[train], weight[train], np.zeros(int(train.sum())), np.array([0.0, _TINY])
        )
        base = intercept + max(slope, settings.min_v4_slope) * z
        for model in models:
            score = base[test] + ties[test]
            if model != V4:
                columns = model_columns(list(sample.columns), model)
                values = np.column_stack([size, sample[columns].astype(float).to_numpy()])
                x_train, x_test, source = _extra_part(values, repos, train, test)
                # The size columns are not shrunk, or what is left of them could be picked up
                # by a feature that follows the size.
                penalty = np.where(source < size.shape[1], _TINY, 1 / settings.regularisation_c)
                beta = ridge_logistic(x_train, y[train], weight[train], base[train], penalty)
                score = score + x_test @ beta
            out.loc[test, model] = score
    return out
