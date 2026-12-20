from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import numpy as np
import pandas as pd
import pytest
from dependency_expert.api import app
from dependency_expert.config import MODEL_BUNDLE_ENV
from dependency_expert.model.artifacts import ModelBundle, build_bundle, save_bundle
from dependency_expert.model.splits import ALL_FEATURES
from dependency_expert.model.train import build_model, make_feature_matrix
from dependency_expert.predict import _load_cached_bundle
from fastapi.testclient import TestClient

from shared.contracts import ChangedFile, CommitContext, FileSnapshot, FileTag, RepoRef


def _fit_dummy_bundle(version: str = "d5-api-test") -> ModelBundle:
    rng = np.random.default_rng(7)
    n = 24
    df = pd.DataFrame({col: rng.normal(size=n) for col in ALL_FEATURES})
    y = np.array([0] * 12 + [1] * 12, dtype=int)
    X = make_feature_matrix(df, ALL_FEATURES)
    model = build_model("logreg", y)
    model.fit(X, y)
    return build_bundle(
        pipeline=model,
        model_name="logreg",
        model_version=version,
        dataset_version="synthetic",
        threshold=0.5,
        metrics={"f1": 0.5},
    )


def _make_pr_context() -> dict[str, object]:
    now = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    ctx = CommitContext(
        context_id=uuid4(),
        repo=RepoRef(owner="fastify", name="fastify"),
        head_sha="a" * 40,
        event="pull_request",
        branch="dependabot/npm_and_yarn/pino-9.0.0",
        pr_number=123,
        author_hash="b" * 64,
        committed_at=now,
        history_cutoff=now,
        changed_files=[
            ChangedFile(
                path="package.json",
                status="modified",
                additions=1,
                deletions=1,
                tags=[FileTag.PACKAGE_MANIFEST],
            )
        ],
        snapshots=[
            FileSnapshot(
                path="package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content='{"dependencies": {"pino": "^8.1.0"}}',
                head_content='{"dependencies": {"pino": "^9.0.0"}}',
                changed=True,
            )
        ],
    )
    return ctx.model_dump(mode="json")


def test_api_stub_mode_when_env_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(MODEL_BUNDLE_ENV, raising=False)
    _load_cached_bundle.cache_clear()
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["model_version"] == "stub"

    pred = client.post("/predict", json=_make_pr_context())
    assert pred.status_code == 200
    body = pred.json()[0]
    assert body["model_version"] == "stub"
    assert body["status"] == "ok"
    assert 0.0 <= body["probability"] <= 1.0


def test_api_model_bundle_mode_uses_loaded_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle_path = save_bundle(_fit_dummy_bundle("d5-api-v1"), tmp_path / "dep.joblib")
    monkeypatch.setenv(MODEL_BUNDLE_ENV, str(bundle_path))
    _load_cached_bundle.cache_clear()
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["model_version"] == "d5-api-v1"

    pred = client.post("/predict", json=_make_pr_context())
    assert pred.status_code == 200
    body = pred.json()[0]
    assert body["model_version"] == "d5-api-v1"
    assert body["status"] == "ok"
    assert body["threshold"] == 0.5
    assert 0.0 <= body["probability"] <= 1.0
    assert body["alert"] == (body["probability"] >= body["threshold"])
    if body["alert"]:
        assert len(body["top_factors"]) >= 1
