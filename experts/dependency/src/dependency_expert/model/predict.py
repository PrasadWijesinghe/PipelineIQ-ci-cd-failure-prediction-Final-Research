from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from dependency_expert.model.artifacts import ModelBundle
from dependency_expert.model.train import make_feature_matrix


def map_risk_level(probability: float) -> str:
    """Map failure probability to a simple human-readable risk tier."""
    if probability >= 0.7:
        return "high"
    if probability >= 0.35:
        return "medium"
    return "low"


def predict_single(
    bundle: ModelBundle,
    features: dict[str, Any],
) -> dict[str, Any]:
    """Run single-record inference using a loaded ModelBundle.

    Missing feature keys are filled with NaN so the pipeline's fitted median
    imputer can handle them cleanly.
    """
    row = {name: features.get(name, np.nan) for name in bundle.feature_names}
    df_row = pd.DataFrame([row])
    X = make_feature_matrix(df_row, bundle.feature_names)
    prob = float(bundle.pipeline.predict_proba(X)[0, 1])
    pred = int(prob >= bundle.threshold)
    return {
        "probability": round(prob, 6),
        "prediction": pred,
        "risk_level": map_risk_level(prob),
        "threshold": bundle.threshold,
        "model_name": bundle.model_name,
        "model_version": bundle.model_version,
        "ablation": bundle.ablation,
        "missing_features": [name for name in bundle.feature_names if name not in features],
    }


def predict_batch(
    bundle: ModelBundle,
    df: pd.DataFrame,
) -> pd.DataFrame:
    """Run batch inference and return probability, prediction, and risk_level."""
    aligned = pd.DataFrame(
        {name: df[name] if name in df.columns else np.nan for name in bundle.feature_names},
        index=df.index,
    )
    X = make_feature_matrix(aligned, bundle.feature_names)
    probs = bundle.pipeline.predict_proba(X)[:, 1].astype(float)
    preds = (probs >= bundle.threshold).astype(int)
    return pd.DataFrame(
        {
            "probability": probs,
            "prediction": preds,
            "risk_level": [map_risk_level(float(p)) for p in probs],
        },
        index=df.index,
    )
