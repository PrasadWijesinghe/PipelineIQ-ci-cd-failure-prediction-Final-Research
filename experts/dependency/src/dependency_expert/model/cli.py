from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from dependency_expert.model.artifacts import build_bundle, save_bundle
from dependency_expert.model.audit import compute_shap_importance
from dependency_expert.model.evaluate import run_ablation_suite
from dependency_expert.model.splits import (
    ALL_FEATURES,
    chronological_holdout,
    sort_chronologically,
)
from dependency_expert.model.train import build_model, make_feature_matrix

NON_BUILD_WORKFLOW_KEYWORDS: tuple[str, ...] = (
    "label",
    "pr-title",
    "pull-request-title",
    "md-lint",
    "markdown",
    "link",
    "backport",
    "stale",
    "release-drafter",
    "greetings",
    "codeowners",
    "commitlint",
    "changelog",
    "docs",
)


def is_build_ci_workflow(workflow_path: object) -> bool:
    """Return True when workflow_path looks like a build/CI/test workflow."""
    if not isinstance(workflow_path, str):
        return True
    name = Path(workflow_path).name.lower()
    return not any(keyword in name for keyword in NON_BUILD_WORKFLOW_KEYWORDS)


def filter_build_ci_workflows(df: pd.DataFrame) -> pd.DataFrame:
    """Drop obvious non-install workflows (labelers, md-lint, links, backport)."""
    if "workflow_path" not in df.columns:
        return df.copy()
    mask = df["workflow_path"].map(is_build_ci_workflow)
    return df.loc[mask].reset_index(drop=True)


def _run_suite_safe(
    df: pd.DataFrame,
    split_mode: str,
    model_names: tuple[str, ...],
    n_splits: int,
    threshold: float,
    subset_name: str,
) -> pd.DataFrame:
    try:
        res = run_ablation_suite(
            df=df,
            model_names=model_names,
            split_mode=split_mode,
            n_splits=n_splits,
            threshold=threshold,
        )
    except ValueError as exc:
        print(f"[skip] {subset_name} / {split_mode}: {exc}")
        return pd.DataFrame()
    res.insert(0, "subset", subset_name)
    res.insert(1, "split_mode", split_mode)
    return res


def _run_shap_audit(
    df: pd.DataFrame,
    model_name: str,
    out_dir: Path,
    subset_name: str,
    top_k: int = 15,
) -> None:
    df_ord = sort_chronologically(df)
    fold = chronological_holdout(df_ord)
    y = df_ord["y_dep"].to_numpy(dtype=int)
    y_train = y[fold.train_idx]
    if len(set(y_train.tolist())) < 2:
        print(f"[skip] SHAP audit ({subset_name}): single-class train fold")
        return

    X = make_feature_matrix(df_ord, ALL_FEATURES)
    X_train, X_eval = X.iloc[fold.train_idx], X.iloc[fold.test_idx]
    model = build_model(model_name, y_train)
    model.fit(X_train, y_train)

    imp = compute_shap_importance(model, X_train, X_eval, top_k=top_k)
    imp_path = out_dir / f"shap_{subset_name}_{model_name}.csv"
    imp.to_csv(imp_path, index=False)
    print(f"\nSHAP top features ({subset_name}, {model_name}) -> {imp_path}")
    print(imp.to_string(index=False))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run D4 ablation suite, CI-workflow comparison, and SHAP audit."
    )
    parser.add_argument(
        "--dataset",
        required=True,
        help="Path to rows.parquet (e.g. data/datasets/dependency/v0_fastify/rows.parquet)",
    )
    parser.add_argument(
        "--out-dir",
        default="reports/dependency_d4",
        help="Directory to write CSV/JSON evaluation outputs.",
    )
    parser.add_argument(
        "--splits",
        nargs="+",
        default=["chronological", "walk_forward", "group_kfold"],
        choices=["chronological", "walk_forward", "group_kfold"],
        help="Evaluation split modes to run.",
    )
    parser.add_argument(
        "--models",
        nargs="+",
        default=["logreg", "rf", "xgb", "lgbm"],
        choices=["logreg", "rf", "xgb", "lgbm"],
        help="Models to evaluate.",
    )
    parser.add_argument(
        "--n-splits",
        type=int,
        default=3,
        help="Folds for walk-forward/GroupKFold.",
    )
    parser.add_argument("--threshold", type=float, default=0.5, help="Decision threshold.")
    parser.add_argument(
        "--shap-model",
        default="xgb",
        choices=["rf", "xgb", "lgbm"],
        help="Tree model to audit with SHAP.",
    )
    parser.add_argument("--skip-shap", action="store_true", help="Skip SHAP shortcut audit.")
    parser.add_argument(
        "--export-model",
        default=None,
        help="Optional path to save fitted ModelBundle (.joblib).",
    )
    parser.add_argument(
        "--export-model-name",
        default="xgb",
        choices=["logreg", "rf", "xgb", "lgbm"],
        help="Classifier to fit and export as ModelBundle.",
    )
    parser.add_argument(
        "--export-subset",
        default="build_ci_only",
        choices=["all_workflows", "build_ci_only"],
        help="Dataset subset to fit the exported model on.",
    )
    parser.add_argument(
        "--model-version",
        default="d5-v0",
        help="Version tag stored in ModelBundle metadata.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    dataset_path = Path(args.dataset)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    df_all = pd.read_parquet(dataset_path)
    df_ci = filter_build_ci_workflows(df_all)

    subsets = {
        "all_workflows": df_all,
        "build_ci_only": df_ci,
    }

    summary = {
        "dataset": str(dataset_path),
        "all_workflows_rows": int(len(df_all)),
        "all_workflows_pos": int(df_all["y_dep"].sum()),
        "build_ci_only_rows": int(len(df_ci)),
        "build_ci_only_pos": int(df_ci["y_dep"].sum()),
        "unique_repos": int(df_all["repository"].nunique()) if "repository" in df_all else 0,
    }
    print("Dataset summary:", json.dumps(summary, indent=2))
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    frames: list[pd.DataFrame] = []
    for subset_name, sub_df in subsets.items():
        if len(sub_df) < 10:
            print(f"[skip] {subset_name}: too few rows ({len(sub_df)})")
            continue
        for split_mode in args.splits:
            res = _run_suite_safe(
                df=sub_df,
                split_mode=split_mode,
                model_names=tuple(args.models),
                n_splits=args.n_splits,
                threshold=args.threshold,
                subset_name=subset_name,
            )
            if not res.empty:
                frames.append(res)

    if frames:
        all_results = pd.concat(frames, ignore_index=True)
        metrics_path = out_dir / "ablation_results.csv"
        all_results.to_csv(metrics_path, index=False)
        print(f"\nSaved {len(all_results)} evaluation rows -> {metrics_path}")
        cols = ["subset", "split_mode", "fold", "ablation", "model", "train_pos", "test_pos", "f1"]
        print(all_results[cols].head(20).to_string(index=False))

    if not args.skip_shap:
        for subset_name, sub_df in subsets.items():
            if len(sub_df) >= 10:
                _run_shap_audit(sub_df, args.shap_model, out_dir, subset_name)

    if args.export_model:
        export_df = subsets[args.export_subset]
        y_full = export_df["y_dep"].to_numpy(dtype=int)
        if len(set(y_full.tolist())) < 2:
            print(f"[skip] export-model ({args.export_subset}): single-class labels")
        else:
            X_full = make_feature_matrix(export_df, ALL_FEATURES)
            final_model = build_model(args.export_model_name, y_full)
            final_model.fit(X_full, y_full)
            bundle = build_bundle(
                pipeline=final_model,
                model_name=args.export_model_name,
                model_version=args.model_version,
                dataset_version=dataset_path.parent.name,
                feature_names=ALL_FEATURES,
                ablation="full_34",
                threshold=args.threshold,
                metrics={"n_rows": float(len(export_df)), "n_pos": float(y_full.sum())},
            )
            saved_path = save_bundle(bundle, args.export_model)
            print(f"Exported ModelBundle -> {saved_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
