"""`uv run --env-file .env dependency-dataset --version v1`: build a frozen Dependency dataset.

Reads Postgres (DATABASE_URL) and stored sanitised logs (DATA_DIR, default <checkout>/data).
Never calls GitHub, so no token is needed.
Output: data/datasets/dependency/<version>/ (rows.parquet, outcomes.parquet, manifest.json).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path

from features.replay import SqlHistory

from shared.db.session import get_engine
from shared.file_tags import FileTagger

from .builder import DatasetSettings, TargetMode, build_dataset
from .source import SqlDatasetSource

# experts/dependency/src/dependency_expert/dataset/cli.py -> checkout root is 5 folders up.
REPO_ROOT = Path(__file__).resolve().parents[5]
DEFAULT_DATA_DIR = REPO_ROOT / "data"


def _day(text: str) -> datetime:
    try:
        return datetime.combine(date.fromisoformat(text), time(0, 0), tzinfo=UTC)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not a date (YYYY-MM-DD): {text!r}") from exc


def _load_overrides(path: Path) -> dict[tuple[str, int, int], str]:
    """Load verified label overrides from a JSON list of records.

    Expected item keys: repository (or repo), run_id, attempt (default 1), label.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"Overrides file must contain a JSON list: {path}")

    overrides: dict[tuple[str, int, int], str] = {}
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"Override entry #{idx} is not a JSON object")
        repo = item.get("repository") or item.get("repo")
        run_id = item.get("run_id")
        attempt = item.get("attempt", 1)
        label = item.get("label")
        if (
            not isinstance(repo, str)
            or not repo.strip()
            or isinstance(run_id, bool)
            or not isinstance(run_id, int)
            or isinstance(attempt, bool)
            or not isinstance(attempt, int)
            or not isinstance(label, str)
            or not label.strip()
        ):
            raise ValueError(f"Override entry #{idx} is missing valid keys")
        overrides[(repo.strip().lower(), run_id, attempt)] = label.strip().lower()
    return overrides


def build_parser() -> argparse.ArgumentParser:
    """Command-line options for `dependency-dataset`."""
    p = argparse.ArgumentParser(prog="dependency-dataset", description=__doc__)
    p.add_argument("--version", required=True, help="dataset version folder, e.g. v1")
    p.add_argument("--from", dest="start", type=_day, help="first day of runs (UTC, inclusive)")
    p.add_argument("--to", dest="end", type=_day, help="day after the last day (UTC, exclusive)")
    p.add_argument("--repo", action="append", help="only this owner/name (repeatable)")
    p.add_argument(
        "--member",
        default="dependency",
        help="raw.repos member filter when --repo is not set (default: dependency)",
    )
    p.add_argument(
        "--target-mode",
        choices=("all_runs", "failed_only"),
        default="all_runs",
        help="all_runs (passed + failed, default) or failed_only",
    )
    p.add_argument(
        "--include-reruns",
        action="store_true",
        help="include rerun attempts (attempt > 1); default keeps attempt 1 only",
    )
    p.add_argument(
        "--only-relevant-workflows",
        action="store_true",
        help="limit runs to workflows flagged relevant=true in raw.workflows",
    )
    p.add_argument(
        "--overrides",
        type=Path,
        help="optional JSON list of verified (repository, run_id, attempt, label) overrides",
    )
    p.add_argument("--data-dir", type=Path, help="where logs live (default: DATA_DIR or ./data)")
    p.add_argument(
        "--out",
        type=Path,
        help="dataset root (default: <data-dir>/datasets/dependency)",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for `dependency-dataset`."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_parser().parse_args(argv)

    overrides: dict[tuple[str, int, int], str] | None = None
    if args.overrides is not None:
        try:
            overrides = _load_overrides(args.overrides)
        except (OSError, ValueError) as exc:
            sys.stderr.write(f"dependency-dataset: {exc}\n")
            return 2

    data_dir = args.data_dir or Path(os.environ.get("DATA_DIR") or DEFAULT_DATA_DIR)
    out_root = args.out or data_dir / "datasets" / "dependency"

    try:
        engine = get_engine()
    except RuntimeError as exc:
        sys.stderr.write(f"dependency-dataset: {exc}\n")
        return 2

    target_mode: TargetMode = args.target_mode
    settings = DatasetSettings(
        version=args.version,
        member=args.member or None,
        start=args.start,
        end=args.end,
        repos=args.repo or None,
        target_mode=target_mode,
        include_reruns=args.include_reruns,
        only_relevant_workflows=args.only_relevant_workflows,
    )
    try:
        summary = build_dataset(
            SqlDatasetSource(engine, data_dir),
            SqlHistory(engine),
            out_root,
            settings,
            tagger=FileTagger.load(REPO_ROOT / "config" / "file_tags.yaml"),
            verified_overrides=overrides,
            repo_root=REPO_ROOT,
        )
    except (FileExistsError, ValueError) as exc:
        sys.stderr.write(f"dependency-dataset: {exc}\n")
        return 1
    finally:
        engine.dispose()

    skipped = ", ".join(f"{k}={v}" for k, v in sorted(summary.skipped.items())) or "none"
    sys.stdout.write(
        f"dependency/{args.version}: {summary.rows} rows "
        f"({summary.positives} dependency failures, {summary.negatives} negative), "
        f"{summary.outcomes} outcomes; skipped: {skipped}\n{summary.out_dir}\n"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
