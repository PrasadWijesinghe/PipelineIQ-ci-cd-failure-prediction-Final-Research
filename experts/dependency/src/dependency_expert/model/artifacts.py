from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib

from dependency_expert.model.splits import ALL_FEATURES


@dataclass(frozen=True)
class ModelBundle:
    """Serialized D5 inference bundle containing a fitted pipeline and metadata."""

    pipeline: Any
    feature_names: tuple[str, ...]
    model_name: str
    model_version: str
    threshold: float
    ablation: str
    dataset_version: str
    created_at: str
    metrics: dict[str, float | None]


def build_bundle(
    pipeline: Any,
    model_name: str,
    model_version: str,
    dataset_version: str,
    feature_names: tuple[str, ...] = ALL_FEATURES,
    ablation: str = "full_34",
    threshold: float = 0.5,
    metrics: dict[str, float | None] | None = None,
) -> ModelBundle:
    """Wrap a fitted sklearn pipeline with versioned inference metadata."""
    return ModelBundle(
        pipeline=pipeline,
        feature_names=tuple(feature_names),
        model_name=model_name,
        model_version=model_version,
        threshold=float(threshold),
        ablation=ablation,
        dataset_version=dataset_version,
        created_at=datetime.now(UTC).isoformat(),
        metrics=dict(metrics or {}),
    )


def save_bundle(bundle: ModelBundle, path: str | Path) -> Path:
    """Persist a ModelBundle to disk with joblib."""
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, out_path)
    return out_path


def load_bundle(path: str | Path) -> ModelBundle:
    """Load and validate a persisted ModelBundle from disk."""
    bundle_path = Path(path)
    if not bundle_path.exists():
        raise FileNotFoundError(f"Model bundle not found: {bundle_path}")
    obj = joblib.load(bundle_path)
    if not isinstance(obj, ModelBundle):
        raise TypeError(f"Expected ModelBundle in {bundle_path}, got {type(obj).__name__}")
    return obj
