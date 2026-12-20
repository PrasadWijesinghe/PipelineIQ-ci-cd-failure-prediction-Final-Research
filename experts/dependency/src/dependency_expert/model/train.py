from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from xgboost import XGBClassifier


def make_feature_matrix(
    df: pd.DataFrame,
    feature_cols: tuple[str, ...] | list[str],
) -> pd.DataFrame:
    """Select and coerce pre-execution features to numeric float64."""
    X = df.loc[:, list(feature_cols)].copy()
    for col in X.columns:
        X[col] = pd.to_numeric(X[col], errors="coerce").astype("float64")
    return X


def compute_scale_pos_weight(y_train: np.ndarray) -> float:
    """Compute negative/positive ratio for imbalanced binary classification."""
    pos = int(np.sum(y_train == 1))
    neg = int(np.sum(y_train == 0))
    if pos == 0:
        return 1.0
    return float(max(neg / pos, 1.0))


def build_model(model_name: str, y_train: np.ndarray, random_state: int = 42) -> Any:
    """Construct an imbalance-aware classifier pipeline for pre-execution features."""
    spw = compute_scale_pos_weight(y_train)

    if model_name == "logreg":
        return Pipeline(
            steps=[
                ("imputer", SimpleImputer(strategy="median")),
                ("scaler", StandardScaler()),
                (
                    "clf",
                    LogisticRegression(
                        class_weight="balanced",
                        max_iter=1000,
                        random_state=random_state,
                    ),
                ),
            ]
        )

    if model_name == "rf":
        return Pipeline(
            steps=[
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "clf",
                    RandomForestClassifier(
                        n_estimators=300,
                        class_weight="balanced_subsample",
                        min_samples_leaf=2,
                        n_jobs=-1,
                        random_state=random_state,
                    ),
                ),
            ]
        )

    if model_name == "xgb":
        return Pipeline(
            steps=[
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "clf",
                    XGBClassifier(
                        n_estimators=300,
                        max_depth=4,
                        learning_rate=0.05,
                        subsample=0.8,
                        colsample_bytree=0.8,
                        scale_pos_weight=spw,
                        eval_metric="logloss",
                        n_jobs=-1,
                        random_state=random_state,
                    ),
                ),
            ]
        )

    if model_name == "lgbm":
        return Pipeline(
            steps=[
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "clf",
                    LGBMClassifier(
                        n_estimators=300,
                        max_depth=5,
                        learning_rate=0.05,
                        subsample=0.8,
                        colsample_bytree=0.8,
                        scale_pos_weight=spw,
                        min_child_samples=5,
                        verbose=-1,
                        n_jobs=-1,
                        random_state=random_state,
                    ),
                ),
            ]
        )

    raise ValueError(f"Unknown model_name: {model_name!r}. Expected one of logreg, rf, xgb, lgbm.")
