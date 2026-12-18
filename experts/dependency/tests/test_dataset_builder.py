"""Offline unit tests for the Dependency expert D3 dataset builder."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from dependency_expert.dataset.builder import (
    DatasetSettings,
    build_dataset,
)
from dependency_expert.dataset.cli import _load_overrides
from dependency_expert.dataset.history import HistoryIndex, RunOutcome
from dependency_expert.dataset.source import (
    FailureLabelInfo,
    InMemoryDatasetSource,
    JobInfo,
    RepoInfo,
    RunInfo,
)
from dependency_expert.features.pre_execution import PRE_EXECUTION_FEATURE_COLUMNS
from features.replay import (
    CommitFileRow,
    CommitRow,
    InMemoryHistory,
    RunRow,
    SnapshotRow,
)

from shared.file_tags import FileTagger

REPO_ROOT = Path(__file__).resolve().parents[3]
FILE_TAGS_PATH = REPO_ROOT / "config" / "file_tags.yaml"
AUTHOR_HASH = "a" * 64
REPO_NAME = "Org/DepApp"
T0 = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


def _sha(seed: int) -> str:
    return f"{seed:040x}"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _add_run_fixture(
    history: InMemoryHistory,
    source: InMemoryDatasetSource,
    *,
    repo_id: int,
    repo_name: str,
    run_id: int,
    created_at: datetime,
    conclusion: str,
    attempt: int = 1,
    manifest_content: str | None = None,
    manifest_patch: str | None = None,
    log_text: str | None = None,
    platform_label: FailureLabelInfo | None = None,
    workflow_path: str = ".github/workflows/ci.yml",
    register_in_history: bool = True,
) -> None:
    sha = _sha(run_id * 10 + attempt)
    source.run_rows.setdefault(repo_id, []).append(
        RunInfo(
            run_id=run_id,
            attempt=attempt,
            head_sha=sha,
            created_at=created_at,
            head_branch="main",
            event="push",
            status="completed",
            conclusion=conclusion,
            workflow_path=workflow_path,
        )
    )
    job_id = run_id * 100 + attempt
    source.job_rows[(run_id, attempt)] = [
        JobInfo(
            job_id=job_id,
            run_id=run_id,
            attempt=attempt,
            name="ci",
            status="completed",
            conclusion=conclusion,
            log_path=f"logs/{job_id}.log.gz" if log_text else None,
            log_status="ok" if log_text else "missing",
        )
    ]
    if log_text is not None:
        source.log_texts[job_id] = log_text
    if platform_label is not None:
        source.label_rows[(run_id, attempt)] = [platform_label]

    if not register_in_history:
        return

    history.runs.append(
        (
            repo_name,
            RunRow(
                run_id=run_id,
                attempt=attempt,
                head_sha=sha,
                created_at=created_at,
                workflow_path=workflow_path,
                head_branch="main",
                actor_hash=AUTHOR_HASH,
            ),
        )
    )
    history.commits[(repo_name, sha)] = CommitRow(
        sha=sha,
        committed_at=created_at - timedelta(minutes=5),
        author_hash=AUTHOR_HASH,
        parent_shas=(_sha(run_id * 1000),),
    )
    if manifest_content is not None or manifest_patch is not None:
        history.files[(repo_name, sha)] = [
            CommitFileRow(
                path="package.json",
                status="modified",
                additions=1,
                deletions=1,
                patch=manifest_patch,
            )
        ]
        if manifest_content is not None:
            history.snapshots[(repo_name, sha, "package.json")] = SnapshotRow(
                path="package.json",
                content=manifest_content,
            )
    else:
        history.files[(repo_name, sha)] = []


def _build_fixture() -> tuple[InMemoryDatasetSource, InMemoryHistory]:
    source = InMemoryDatasetSource(
        repo_rows=[
            ("dependency", RepoInfo(1, REPO_NAME, default_branch="main")),
            ("build", RepoInfo(2, "other/build-only", default_branch="main")),
        ],
        relevant_workflows={1: {".github/workflows/ci.yml"}},
    )
    history = InMemoryHistory()
    pkg_patch = (
        "@@ -1,4 +1,4 @@\n"
        '   "dependencies": {\n'
        '-    "axios": "^1.6.0"\n'
        '+    "axios": "^1.7.0"\n'
        "   }\n"
    )
    pkg_json = json.dumps(
        {
            "name": "dep-app",
            "dependencies": {"axios": "^1.7.0"},
        }
    )

    # Run 1: lookback dep failure (10d before T0) via manual platform label.
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=1,
        created_at=T0 - timedelta(days=10),
        conclusion="failure",
        manifest_content=pkg_json,
        manifest_patch=pkg_patch,
        platform_label=FailureLabelInfo(
            run_id=1,
            attempt=1,
            job_id=101,
            category="dependency",
            sub_label="lockfile_mismatch",
            labelled_by="manual",
            is_final=True,
        ),
    )
    # Run 2: lookback dep failure missing from replay history -> still counted in outcomes.
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=2,
        created_at=T0 - timedelta(days=5),
        conclusion="failure",
        platform_label=FailureLabelInfo(
            run_id=2,
            attempt=1,
            job_id=201,
            category="dependency",
            sub_label="install_error",
            labelled_by="rule",
            is_final=True,
        ),
        register_in_history=False,
    )
    # Run 3: in-window dep failure (heuristic from log).
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=3,
        created_at=T0,
        conclusion="failure",
        manifest_content=pkg_json,
        manifest_patch=pkg_patch,
        log_text="npm ci\nnpm ERR! ERESOLVE unable to resolve dependency tree",
    )
    # Run 4: in-window mixed failure -> skipped.
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=4,
        created_at=T0 + timedelta(days=1),
        conclusion="failure",
        log_text="npm ci\nnpm ERR! ERESOLVE\nAssertionError: expected true",
    )
    # Run 5: in-window passed run -> y_dep = 0 in all_runs mode.
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=5,
        created_at=T0 + timedelta(days=2),
        conclusion="success",
    )
    # Run 6: in-window cancelled run -> skipped (non-terminal).
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=6,
        created_at=T0 + timedelta(days=3),
        conclusion="cancelled",
    )
    # Run 7: in-window verified override -> other_failure (y_dep = 0).
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=7,
        created_at=T0 + timedelta(days=4),
        conclusion="failure",
        log_text="npm ci\nnpm ERR! ERESOLVE",
    )
    # Run 7 attempt 2: rerun -> skipped by default.
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=7,
        attempt=2,
        created_at=T0 + timedelta(days=4, hours=1),
        conclusion="failure",
        log_text="AssertionError: rerun",
    )
    # Run 8: in-window missing log failure -> skipped (uncertain_missing_log).
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=8,
        created_at=T0 + timedelta(days=5),
        conclusion="failure",
        log_text=None,
    )
    # Run 9: in-window failure missing from history -> skipped (replay_data_error).
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=9,
        created_at=T0 + timedelta(days=6),
        conclusion="failure",
        log_text="AssertionError: missing replay",
        register_in_history=False,
    )
    return source, history


def test_history_index_strict_cutoff_and_cold_start() -> None:
    outcomes = [
        RunOutcome(
            "Org/App",
            1,
            1,
            T0 - timedelta(days=45),
            False,
        ),
        RunOutcome(
            "org/app",
            2,
            1,
            T0 - timedelta(hours=12),
            True,
            dep_kind="install_error",
            packages=frozenset({"Axios", " "}),
        ),
        # Exact cutoff must be excluded (strict created_at < cutoff).
        RunOutcome(
            "org/app",
            3,
            1,
            T0,
            True,
            packages=frozenset({"LeakAtBoundary"}),
        ),
        # Future outcome must be excluded.
        RunOutcome(
            "org/app",
            4,
            1,
            T0 + timedelta(hours=2),
            True,
            packages=frozenset({"FuturePkg"}),
        ),
    ]
    index = HistoryIndex(outcomes)

    cold = index.stats_before("other/repo", T0)
    assert cold.dep_fail_rate_30d is None
    assert cold.dep_fail_rate_90d is None
    assert cold.recent_dep_failure_streak is None
    assert cold.hours_since_last_dep_failure is None
    assert cold.previously_failing_packages is None

    # Naive cutoff is treated as UTC.
    stats = index.stats_before("ORG/APP", T0.replace(tzinfo=None))
    assert stats.dep_fail_rate_30d == 1.0
    assert stats.dep_fail_rate_90d == pytest.approx(0.5)
    assert stats.recent_dep_failure_streak == 1
    assert stats.hours_since_last_dep_failure == pytest.approx(12.0)
    assert stats.previously_failing_packages == frozenset({"axios"})

    # Gap inside 30d window keeps 30d rate as None while 90d rate still computes.
    gap_index = HistoryIndex([outcomes[0]])
    gap_stats = gap_index.stats_before("org/app", T0)
    assert gap_stats.dep_fail_rate_30d is None
    assert gap_stats.dep_fail_rate_90d == 0.0
    assert gap_stats.recent_dep_failure_streak == 0
    assert gap_stats.hours_since_last_dep_failure is None


def test_build_dataset_end_to_end_all_runs_and_manifest(tmp_path: Path) -> None:
    source, history = _build_fixture()
    tagger = FileTagger.load(FILE_TAGS_PATH)
    out_root = tmp_path / "datasets"
    settings = DatasetSettings(version="v1", start=T0)

    summary = build_dataset(
        source,
        history,
        out_root,
        settings,
        tagger=tagger,
        verified_overrides={(REPO_NAME.lower(), 7, 1): "other_failure"},
    )

    assert summary.rows == 3
    assert summary.positives == 1
    assert summary.negatives == 2
    assert summary.outcomes == 5  # runs 1, 2 (lookback), 3, 5, 7
    assert summary.skipped["lookback_only"] == 2
    assert summary.skipped["rerun_attempt"] == 1
    assert summary.skipped["non_terminal_conclusion"] == 1
    assert summary.skipped["mixed_failure_causes_heuristic"] == 1
    assert summary.skipped["uncertain_missing_log"] == 1
    assert summary.skipped["replay_data_error"] == 1

    rows_path = out_root / "v1" / "rows.parquet"
    outcomes_path = out_root / "v1" / "outcomes.parquet"
    manifest_path = out_root / "v1" / "manifest.json"
    assert rows_path.is_file()
    assert outcomes_path.is_file()
    assert manifest_path.is_file()

    rows = pq.read_table(rows_path).to_pylist()
    assert [r["run_id"] for r in rows] == [3, 5, 7]
    for col in PRE_EXECUTION_FEATURE_COLUMNS:
        assert col in rows[0]

    # Run 3 (at T0) sees lookback runs 1 & 2 only (both dep failures, no look-ahead).
    run3 = rows[0]
    assert run3["y_dep"] == 1
    assert run3["dep_kind"] == "peer_dependency_conflict"
    assert run3["label_source"] == "heuristic"
    assert run3["repo_dep_fail_rate_30d"] == pytest.approx(1.0)
    assert run3["recent_dep_failure_streak"] == pytest.approx(2.0)
    assert run3["hours_since_last_dep_failure"] == pytest.approx(120.0)

    # Run 5 (passed at T0+2d) sees runs 1, 2, 3 (all dep failures).
    run5 = rows[1]
    assert run5["y_dep"] == 0
    assert run5["repo_dep_fail_rate_30d"] == pytest.approx(1.0)

    # Run 7 (override other_failure at T0+4d) sees runs 1, 2, 3, 5 (3/4 dep failures).
    run7 = rows[2]
    assert run7["y_dep"] == 0
    assert run7["label_source"] == "verified_override"
    assert run7["repo_dep_fail_rate_30d"] == pytest.approx(0.75)

    outcomes = pq.read_table(outcomes_path).to_pylist()
    assert [o["run_id"] for o in outcomes] == [1, 2, 3, 5, 7]
    assert outcomes[0]["packages"] == ["axios"]

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["expert"] == "dependency"
    assert manifest["dataset_version"] == "v1"
    assert manifest["target_mode"] == "all_runs"
    assert manifest["feature_count"] == 34
    assert manifest["row_count"] == 3
    assert manifest["positive_count"] == 1
    assert manifest["negative_count"] == 2
    assert manifest["files"]["rows.parquet"]["sha256"] == _sha256(rows_path)
    assert manifest["files"]["outcomes.parquet"]["sha256"] == _sha256(outcomes_path)


def test_build_dataset_failed_only_mode(tmp_path: Path) -> None:
    source, history = _build_fixture()
    tagger = FileTagger.load(FILE_TAGS_PATH)
    summary = build_dataset(
        source,
        history,
        tmp_path / "datasets",
        DatasetSettings(version="v1_failed", start=T0, target_mode="failed_only"),
        tagger=tagger,
        verified_overrides={(REPO_NAME.lower(), 7, 1): "other_failure"},
    )
    assert summary.rows == 2
    assert summary.positives == 1
    assert summary.negatives == 1
    assert summary.skipped["passed_excluded_by_target_mode"] == 1


def test_build_dataset_refuses_overwrite_and_bad_version(tmp_path: Path) -> None:
    source, history = _build_fixture()
    tagger = FileTagger.load(FILE_TAGS_PATH)
    out_root = tmp_path / "datasets"
    settings = DatasetSettings(version="v1", start=T0)
    build_dataset(source, history, out_root, settings, tagger=tagger)

    with pytest.raises(FileExistsError):
        build_dataset(source, history, out_root, settings, tagger=tagger)

    for bad_version in ("", "../escape", "a/b", ".."):
        with pytest.raises(ValueError):
            build_dataset(
                source,
                history,
                out_root,
                DatasetSettings(version=bad_version),
                tagger=tagger,
            )


def test_load_overrides_validation(tmp_path: Path) -> None:
    valid = tmp_path / "overrides.json"
    valid.write_text(
        json.dumps(
            [
                {"repository": "Org/App", "run_id": 10, "attempt": 1, "label": "OTHER_FAILURE"},
                {"repo": "org/two", "run_id": 11, "label": "dependency_failure"},
            ]
        ),
        encoding="utf-8",
    )
    loaded = _load_overrides(valid)
    assert loaded == {
        ("org/app", 10, 1): "other_failure",
        ("org/two", 11, 1): "dependency_failure",
    }

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"repository": "org/a", "run_id": True, "label": "x"}]))
    with pytest.raises(ValueError):
        _load_overrides(bad)


def test_modified_manifest_replay_with_only_head_content_uses_patch(tmp_path: Path) -> None:
    """Replay snapshots store head_content only; modified manifests must diff via patch."""
    source = InMemoryDatasetSource(
        repo_rows=[("dependency", RepoInfo(1, REPO_NAME, default_branch="main"))]
    )
    history = InMemoryHistory()
    full_manifest = json.dumps(
        {
            "name": "dep-app",
            "dependencies": {
                "axios": "^1.7.0",
                "lodash": "^4.17.21",
                "zod": "^3.23.0",
            },
        }
    )
    small_patch = (
        "@@ -1,6 +1,6 @@\n"
        '   "dependencies": {\n'
        '-    "axios": "^1.6.0",\n'
        '+    "axios": "^1.7.0",\n'
        '     "lodash": "^4.17.21",\n'
        '     "zod": "^3.23.0"\n'
        "   }\n"
    )
    _add_run_fixture(
        history,
        source,
        repo_id=1,
        repo_name=REPO_NAME,
        run_id=10,
        created_at=T0,
        conclusion="failure",
        manifest_content=full_manifest,
        manifest_patch=small_patch,
        log_text="npm ci\nnpm ERR! ERESOLVE unable to resolve dependency tree",
    )

    tagger = FileTagger.load(FILE_TAGS_PATH)
    out_root = tmp_path / "datasets"
    build_dataset(
        source,
        history,
        out_root,
        DatasetSettings(version="v1_patch", start=T0),
        tagger=tagger,
    )

    rows = pq.read_table(out_root / "v1_patch" / "rows.parquet").to_pylist()
    outcomes = pq.read_table(out_root / "v1_patch" / "outcomes.parquet").to_pylist()
    assert rows[0]["deps_added_count"] == 0.0
    assert rows[0]["deps_updated_count"] == 1.0
    assert rows[0]["minor_version_bumps"] == 1.0
    assert outcomes[0]["packages"] == ["axios"]
