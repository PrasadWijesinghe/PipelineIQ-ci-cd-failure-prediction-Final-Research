"""How large must a real gain be for this very sample to end in GO? Answered by planting one.

A formula from the width of an interval says too little: GO needs four conditions at once, and the
gain of a refitted model varies more than one interval shows. So the real commits are used, their
own link between features and failure is removed, a link of known strength is added, and the whole
check (models, intervals, rule) runs on the result.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .stack import SIZE, model_columns

_BUNDLE = ("ig_", "igh_", "px_")


def reach_signal(sample: pd.DataFrame) -> np.ndarray | None:
    """What the `ig_` features have in common: their first principal component inside each repo.

    # DEFAULT: the planted cause. It is as strongly related to `px_` as reach is in this sample, so
    `px_` explains a realistic part of it. None when no `ig_` feature varies.
    """
    columns = model_columns(list(sample.columns), "v4_ig")
    if not columns or sample.empty:
        return None
    x = sample[columns].astype(float)
    x = x - x.groupby(sample["repo"]).transform("mean")
    values = np.nan_to_num(x.to_numpy(), nan=0.0)
    spread = values.std(axis=0)
    values = values[:, spread > 1e-9] / spread[spread > 1e-9]
    if not values.shape[1]:
        return None
    _, vectors = np.linalg.eigh(values.T @ values)
    signal = values @ vectors[:, -1]
    return np.asarray(signal / signal.std())


def plant(
    sample: pd.DataFrame, signal: np.ndarray, effect: float, rng: np.random.Generator
) -> pd.DataFrame:
    """The sample with failures that depend on `signal` and on nothing else but the v4 score.

    Inside each matched set the commits swap their feature rows (and sizes, which belong to them).
    The failing commit gets a row with probability proportional to exp(effect * signal), as in a
    logistic model; the passing commits share the rest at random. With effect 0 no feature has
    anything to do with failing.
    """
    n = len(sample)
    failing = sample["failing"].to_numpy(bool)
    sets = np.unique(sample["set_id"].to_numpy(), return_inverse=True)[1]
    key = effect * signal + rng.gumbel(size=n)
    best = np.full(sets.max() + 1, -np.inf)
    np.maximum.at(best, sets, key)
    source = np.lexsort((rng.random(n), key < best[sets], sets))
    target = np.lexsort((rng.random(n), ~failing, sets))
    columns = [c for c in sample.columns if c == SIZE or c.startswith(_BUNDLE)]
    order = np.empty(n, dtype=int)
    order[target] = source
    moved = sample[columns].iloc[order].set_axis(sample.index)
    return pd.concat([sample.drop(columns=columns), moved], axis=1)


def smallest_gain(
    gains: list[float], go_rates: list[float], power: float
) -> tuple[float, bool] | None:
    """The gain at which the GO rate reaches `power`; the flag says "or less".

    None when no planted effect was large enough.
    """
    rates = np.maximum.accumulate(np.asarray(go_rates, dtype=float))
    reached = np.flatnonzero(rates >= power)
    if not len(reached):
        return None
    i = int(reached[0])
    if i == 0:
        return gains[0], True
    part = (power - rates[i - 1]) / (rates[i] - rates[i - 1])
    return float(gains[i - 1] + part * (gains[i] - gains[i - 1])), False
