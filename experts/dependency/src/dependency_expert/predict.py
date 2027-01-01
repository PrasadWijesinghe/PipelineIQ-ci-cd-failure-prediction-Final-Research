"""Prediction entrypoint: uses a D5 ModelBundle when configured, else falls back to stub."""

from __future__ import annotations

import hashlib
import logging
import time
from functools import lru_cache
from typing import Any

from shared.contracts import CommitContext, RiskFactor, RiskOutput

from .config import EXPERT, MODEL_VERSION, model_bundle_path
from .features.pre_execution import extract_pre_execution_features
from .model.artifacts import ModelBundle, load_bundle
from .model.explain import explain_single
from .model.predict import predict_single

logger = logging.getLogger(__name__)

# DEFAULT: docs/experts/README.md fixes the stub operating threshold at 0.5.
THRESHOLD = 0.5


def stub_probability(head_sha: str) -> float:
    """Deterministic probability in [0.01, 0.2) derived from the SHA-256 of head_sha."""
    digest = hashlib.sha256(head_sha.encode("ascii")).digest()
    fraction = int.from_bytes(digest[:8], "big") / 2**64
    # DEFAULT: 0.01..0.2 keeps stubs far below the 0.5 threshold so they never alert.
    return round(0.01 + 0.19 * fraction, 4)


@lru_cache(maxsize=4)
def _load_cached_bundle(path: str) -> ModelBundle:
    """Load and cache a serialized D5 ModelBundle from disk."""
    return load_bundle(path)


def get_active_bundle() -> ModelBundle | None:
    """Return the configured ModelBundle, or None when running in stub mode."""
    path = model_bundle_path()
    if path is None:
        return None
    return _load_cached_bundle(path)


def active_model_version() -> str:
    """Return the loaded bundle version, or the stub MODEL_VERSION."""
    bundle = get_active_bundle()
    return bundle.model_version if bundle is not None else MODEL_VERSION


def _extract_features(context: CommitContext, feature_names: tuple[str, ...]) -> dict[str, Any]:
    """Compute pre-execution features from CommitContext for inference."""
    raw = extract_pre_execution_features(context)
    return {name: raw[name] for name in feature_names if name in raw and raw[name] is not None}


def _build_top_factors(
    bundle: ModelBundle,
    features: dict[str, Any],
    probability: float,
    threshold: float,
) -> list[RiskFactor]:
    """Build SHAP RiskFactor entries when alerting (contract requires >= 1 on alert)."""
    if probability < threshold:
        return []

    shap_factors = explain_single(bundle, features, top_k=5)
    if shap_factors:
        return shap_factors

    active = [
        (name, val)
        for name, val in features.items()
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val != 0
    ]
    active.sort(key=lambda item: abs(float(item[1])), reverse=True)
    factors = [
        RiskFactor(
            feature=name,
            value=val,
            shap_value=0.0,
            direction="raises",
            reason=f"Observed pre-execution feature '{name}={val}' on alerting commit."[:200],
        )
        for name, val in active[:5]
    ]
    if not factors:
        delta = round(probability - threshold, 6)
        factors.append(
            RiskFactor(
                feature="model_probability",
                value=probability,
                shap_value=delta,
                direction="raises",
                reason=(f"Predicted risk {probability:.2f} meets threshold {threshold:.2f}.")[:200],
            )
        )
    return factors


def predict(context: CommitContext, deadline_ms: int | None = None) -> list[RiskOutput]:
    """Return the RiskOutput list for a commit using the D5 bundle or stub fallback."""
    started = time.perf_counter()
    bundle = get_active_bundle()

    top_factors: list[RiskFactor] = []
    if bundle is None:
        probability = stub_probability(context.head_sha)
        threshold = THRESHOLD
        model_version = MODEL_VERSION
        logger.info(
            "stub prediction",
            extra={"context_id": str(context.context_id), "deadline_ms": deadline_ms},
        )
    else:
        features = _extract_features(context, bundle.feature_names)
        result = predict_single(bundle, features)
        probability = float(result["probability"])
        threshold = float(result["threshold"])
        model_version = bundle.model_version
        top_factors = _build_top_factors(bundle, features, probability, threshold)
        logger.info(
            "model prediction",
            extra={
                "context_id": str(context.context_id),
                "deadline_ms": deadline_ms,
                "model_version": model_version,
                "missing_features": len(result["missing_features"]),
            },
        )

    return [
        RiskOutput(
            context_id=context.context_id,
            expert=EXPERT,
            model_version=model_version,
            scope="commit",
            status="ok",
            probability=probability,
            threshold=threshold,
            alert=probability >= threshold,
            top_factors=top_factors,
            latency_ms=int((time.perf_counter() - started) * 1000),
        )
    ]
