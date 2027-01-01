"""Per-prediction SHAP explanation helper for D5 serving."""

from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from shared.contracts import RiskFactor

from .artifacts import ModelBundle
from .train import make_feature_matrix

logger = logging.getLogger(__name__)

_DESCRIPTIONS_PATH = Path(__file__).resolve().parents[1] / "features" / "descriptions.yaml"


@lru_cache(maxsize=1)
def load_descriptions() -> dict[str, dict[str, str]]:
    """Load human-readable SHAP templates from features/descriptions.yaml."""
    if not _DESCRIPTIONS_PATH.exists():
        return {}
    with _DESCRIPTIONS_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def _format_value(value: Any) -> str:
    """Format feature value concisely for plain-language reasons."""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        if float(value).is_integer():
            return str(int(value))
        return f"{float(value):.3f}".rstrip("0").rstrip(".")
    return str(value)


def format_reason(feature: str, value: Any, direction: str) -> str:
    """Render a plain-language reason string (max 200 chars) for a RiskFactor."""
    templates = load_descriptions().get(feature, {})
    template = templates.get(direction)
    if template:
        try:
            text = template.format(value=_format_value(value))
        except (KeyError, ValueError):
            text = template
    else:
        verb = "increases" if direction == "raises" else "reduces"
        text = (
            f"Feature '{feature}={_format_value(value)}' {verb} predicted dependency failure risk."
        )
    return text[:200]


def _extract_positive_shap_row(raw_shap: Any) -> np.ndarray | None:
    """Normalize SHAP output across RF/XGB/LGBM into a 1D array for class 1."""
    if isinstance(raw_shap, list):
        if len(raw_shap) >= 2:
            arr = np.asarray(raw_shap[1])
        else:
            arr = np.asarray(raw_shap[0])
        return arr[0].astype(float) if arr.ndim == 2 else arr.astype(float)

    arr = np.asarray(raw_shap)
    if arr.ndim == 3:
        # (n_samples, n_features, n_classes)
        return arr[0, :, -1].astype(float)
    if arr.ndim == 2:
        return arr[0].astype(float)
    if arr.ndim == 1:
        return arr.astype(float)
    return None


def explain_single(
    bundle: ModelBundle,
    features: dict[str, Any],
    top_k: int = 5,
) -> list[RiskFactor] | None:
    """Compute top-k local SHAP RiskFactors for a single prediction.

    Returns None if SHAP is unavailable or the estimator is not tree-based,
    allowing callers to fall back gracefully.
    """
    try:
        import shap
    except ImportError:
        logger.debug("shap not installed; skipping SHAP explanation")
        return None
    if bundle is None:
        return None

    pipeline = bundle.pipeline
    if not hasattr(pipeline, "steps") or len(pipeline.steps) == 0:
        return None

    estimator = pipeline.steps[-1][1]
    row = {name: features.get(name, np.nan) for name in bundle.feature_names}
    df_row = pd.DataFrame([row])
    X_raw = make_feature_matrix(df_row, bundle.feature_names)

    if len(pipeline.steps) > 1:
        X_transformed = pipeline[:-1].transform(X_raw)
    else:
        X_transformed = X_raw

    try:
        explainer = shap.TreeExplainer(estimator)
        raw_shap = explainer.shap_values(X_transformed)
    except Exception:
        logger.debug("TreeExplainer unsupported for %s", type(estimator).__name__)
        return None

    shap_row = _extract_positive_shap_row(raw_shap)
    if shap_row is None or len(shap_row) != len(bundle.feature_names):
        return None

    scored: list[tuple[str, Any, float]] = []
    for name, val in zip(bundle.feature_names, shap_row, strict=False):
        if name not in features:
            continue
        feat_val = features[name]
        if feat_val is None or (isinstance(feat_val, float) and np.isnan(feat_val)):
            continue
        shap_val = float(val)
        if shap_val == 0.0:
            continue
        scored.append((name, feat_val, shap_val))

    if not scored:
        return []

    scored.sort(key=lambda item: abs(item[2]), reverse=True)

    # Prefer risk-raising factors first when explaining an alert, then fill if needed.
    raising = [item for item in scored if item[2] > 0]
    chosen = raising[:top_k] if raising else scored[:top_k]

    factors: list[RiskFactor] = []
    for name, feat_val, shap_val in chosen:
        direction = "raises" if shap_val >= 0 else "lowers"
        factors.append(
            RiskFactor(
                feature=name,
                value=feat_val,
                shap_value=round(shap_val, 6),
                direction=direction,
                reason=format_reason(name, feat_val, direction),
            )
        )
    return factors
