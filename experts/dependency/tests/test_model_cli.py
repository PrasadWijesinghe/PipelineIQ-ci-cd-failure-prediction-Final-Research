from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
from dependency_expert.model.artifacts import load_bundle
from dependency_expert.model.cli import (
    filter_build_ci_workflows,
    is_build_ci_workflow,
    main,
)
from dependency_expert.model.splits import ALL_FEATURES


def _make_synthetic_dataset(path: Path, n_rows: int = 40) -> Path:
    rng = np.random.default_rng(99)
    data: dict[str, object] = {col: rng.normal(size=n_rows) for col in ALL_FEATURES}
    data["y_dep"] = [i % 2 for i in range(n_rows)]
    data["repository"] = ["org/repo-a" if i < n_rows // 2 else "org/repo-b" for i in range(n_rows)]
    data["workflow_path"] = [
        ".github/workflows/md-lint.yml" if i % 5 == 0 else ".github/workflows/ci.yml"
        for i in range(n_rows)
    ]
    data["created_at"] = pd.date_range("2026-01-01", periods=n_rows, freq="D", tz="UTC")
    df = pd.DataFrame(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)
    return path


def test_filter_build_ci_workflows_drops_non_build_files() -> None:
    assert is_build_ci_workflow(".github/workflows/ci.yml") is True
    assert is_build_ci_workflow(".github/workflows/build-and-test.yml") is True
    assert is_build_ci_workflow(".github/workflows/pr-label.yml") is False
    assert is_build_ci_workflow(".github/workflows/md-lint.yml") is False

    df = pd.DataFrame(
        {
            "workflow_path": [
                ".github/workflows/ci.yml",
                ".github/workflows/stale.yml",
                ".github/workflows/docs.yml",
            ],
            "y_dep": [1, 0, 0],
        }
    )
    filtered = filter_build_ci_workflows(df)
    assert list(filtered["workflow_path"]) == [".github/workflows/ci.yml"]


def test_cli_main_writes_reports_and_exports_bundle(tmp_path: Path) -> None:
    dataset_path = _make_synthetic_dataset(tmp_path / "v_syn" / "rows.parquet")
    out_dir = tmp_path / "reports"
    bundle_path = out_dir / "dep_model.joblib"

    exit_code = main(
        [
            "--dataset",
            str(dataset_path),
            "--out-dir",
            str(out_dir),
            "--splits",
            "chronological",
            "--models",
            "logreg",
            "--skip-shap",
            "--export-model",
            str(bundle_path),
            "--export-model-name",
            "logreg",
            "--model-version",
            "d5-cli-test",
        ]
    )

    assert exit_code == 0
    summary = json.loads((out_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["all_workflows_rows"] == 40
    assert summary["build_ci_only_rows"] == 32
    assert summary["unique_repos"] == 2

    ablation_csv = out_dir / "ablation_results.csv"
    assert ablation_csv.exists()
    res_df = pd.read_csv(ablation_csv)
    assert not res_df.empty
    assert set(res_df["subset"]) == {"all_workflows", "build_ci_only"}

    bundle = load_bundle(bundle_path)
    assert bundle.model_name == "logreg"
    assert bundle.model_version == "d5-cli-test"
    assert bundle.dataset_version == "v_syn"
    assert bundle.feature_names == ALL_FEATURES
