"""Out-of-fold v4 scores of the training period, with whole commits on one side of every cut."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd

from ..model.compare_v4 import OOF_BLOCKS, OOF_FIRST
from ..model.metrics import combine_any
from ..model.models import SEPARATE_KIND, fit_model

Fit = Callable[[str, pd.DataFrame, list[str]], Any]


def v4_out_of_fold(train: pd.DataFrame, columns: list[str], fit: Fit = fit_model) -> pd.Series:  # type: ignore[type-arg]
    """P(any failure) per row from the v4 recipe; missing for commits of the first blocks.

    The same expanding blocks as `compare_v4.oof_scores`, with one difference: a commit belongs to
    the block of its first row, so its later runs are not scored by a model that saw its first one.
    Needs the columns `repo`, `sha`, `created_at` and `y`.

    # DEFAULT: raw scores. The v4 calibrators are fitted on the calibration slice, which this check
    # must not read. Each keeps the order inside its class, so only the mix of the two changes.
    """
    ordered = train.sort_values("created_at", kind="stable")
    first_seen = ordered.groupby(["repo", "sha"])["created_at"].transform("min")
    n = len(ordered)
    starts = [ordered["created_at"].iloc[k * n // OOF_BLOCKS] for k in range(OOF_BLOCKS)]
    scores = pd.Series(np.nan, index=train.index)
    for k in range(OOF_FIRST, OOF_BLOCKS):
        block = first_seen >= starts[k]
        if k + 1 < OOF_BLOCKS:
            block &= first_seen < starts[k + 1]
        past = ordered[ordered["created_at"] < starts[k]]
        rows = ordered[block]
        if rows.empty or past.empty:
            continue
        raw = np.asarray(fit(SEPARATE_KIND, past, columns).predict_proba(rows))
        scores.loc[rows.index] = combine_any(raw[:, 1], raw[:, 2])
    return scores
