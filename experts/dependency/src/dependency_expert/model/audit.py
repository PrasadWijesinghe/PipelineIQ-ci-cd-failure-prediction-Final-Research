from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

SHORTCUT_CANDIDATES: frozenset[str] = frozenset(
    {
        "repo_dep_fail_rate_30d",
        "repo_dep_fail_rate_90d",
        "recent_dep_failure_streak",
        "hours_since_last_dep_failure",
        "is_pull_request",
    }
)


def compute_shap_importance(
    model_pipeline: Any,
    X_train: pd.DataFrame,
    X_eval: pd.DataFrame,
    top_k: int = 15,
) -> pd.DataFrame:
    """Compute mean |SHAP| feature importance and flag potential shortcut features.

    Expects a fitted sklearn Pipeline with an ``imputer`` step and a tree-based
    ``clf`` step (``rf``, ``xgb``, or ``lgbm``).
    """
    try:
        import shap
    except ImportError as exc:
        raise RuntimeError(
            "SHAP is not installed. Run `uv sync --extra prototype` to enable shortcut auditing."
        ) from exc

    imputer = model_pipeline.named_steps["imputer"]
    clf = model_pipeline.named_steps["clf"]

    X_eval_imp = pd.DataFrame(
        imputer.transform(X_eval),
        columns=X_eval.columns,
        index=X_eval.index,
    )

    explainer = shap.TreeExplainer(clf)
    raw_values = explainer.shap_values(X_eval_imp)

    # Handle binary classifiers that return [neg_array, pos_array] or 3D (n, f, 2).
    if isinstance(raw_values, list):
        shap_arr = np.asarray(raw_values[1])
    else:
        shap_arr = np.asarray(raw_values)
        if shap_arr.ndim == 3:
            shap_arr = shap_arr[:, :, 1]

    mean_abs = np.mean(np.abs(shap_arr), axis=0)
    total = float(np.sum(mean_abs)) or 1.0

    df_imp = pd.DataFrame(
        {
            "feature": list(X_eval.columns),
            "mean_abs_shap": mean_abs,
            "share_pct": (mean_abs / total) * 100.0,
            "is_shortcut_candidate": [c in SHORTCUT_CANDIDATES for c in X_eval.columns],
        }
    )
    return df_imp.sort_values("mean_abs_shap", ascending=False).head(top_k).reset_index(drop=True)
