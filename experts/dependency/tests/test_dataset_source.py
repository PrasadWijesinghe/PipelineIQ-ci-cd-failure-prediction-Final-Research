from __future__ import annotations

import gzip
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from dependency_expert.dataset.source import (
    FailureLabelInfo,
    InMemoryDatasetSource,
    JobInfo,
    RepoInfo,
    RunInfo,
    SqlDatasetSource,
    _read_text_file,
)
from sqlalchemy import Engine


def test_read_text_file_plain_gz_and_missing(tmp_path: Path) -> None:
    plain = tmp_path / "job.log"
    plain.write_text("npm ERR! code ERESOLVE", encoding="utf-8")
    assert _read_text_file(plain) == "npm ERR! code ERESOLVE"

    gz = tmp_path / "job.log.gz"
    with gzip.open(gz, "wt", encoding="utf-8") as handle:
        handle.write("compressed log line")
    assert _read_text_file(gz) == "compressed log line"

    assert _read_text_file(tmp_path / "missing.log") is None


def test_sql_source_read_log_enforces_status_and_path_traversal(tmp_path: Path) -> None:
    data_dir = tmp_path / "logs"
    data_dir.mkdir()
    ok_log = data_dir / "repo" / "1.log"
    ok_log.parent.mkdir()
    ok_log.write_text("safe log", encoding="utf-8")

    outside = tmp_path / "secret.log"
    outside.write_text("should not read", encoding="utf-8")

    # Engine is unused by read_log; cast keeps mypy strict checks happy.
    source = SqlDatasetSource(engine=cast(Engine, None), data_dir=data_dir)

    assert source.read_log(JobInfo(1, 10, 1, log_path="repo/1.log", log_status="ok")) == "safe log"
    assert source.read_log(JobInfo(1, 10, 1, log_path="repo/1.log", log_status="expired")) is None
    assert source.read_log(JobInfo(1, 10, 1, log_path=None, log_status="ok")) is None
    assert source.read_log(JobInfo(1, 10, 1, log_path="../secret.log", log_status="ok")) is None


def test_in_memory_dataset_source_filters_repos_runs_and_records() -> None:
    t1 = datetime(2026, 6, 1, tzinfo=UTC)
    t2 = datetime(2026, 6, 5, tzinfo=UTC)
    t3 = datetime(2026, 6, 10, tzinfo=UTC)

    repo_a = RepoInfo(repo_id=1, full_name="org/alpha")
    repo_b = RepoInfo(repo_id=2, full_name="org/beta")
    job = JobInfo(job_id=100, run_id=10, attempt=1, name="test")
    label = FailureLabelInfo(run_id=10, attempt=1, job_id=100, category="dependency_failure")

    src = InMemoryDatasetSource(
        repo_rows=[("dependency", repo_b), ("dependency", repo_a), ("build", RepoInfo(3, "org/c"))],
        run_rows={
            1: [
                RunInfo(10, 1, "a" * 40, t1, workflow_path=".github/workflows/ci.yml"),
                RunInfo(11, 1, "b" * 40, t2, workflow_path=".github/workflows/lint.yml"),
                RunInfo(12, 1, "c" * 40, t3, workflow_path=".github/workflows/ci.yml"),
            ]
        },
        job_rows={(10, 1): [job]},
        label_rows={(10, 1): [label]},
        log_texts={100: "error text"},
        relevant_workflows={1: {".github/workflows/ci.yml"}},
    )

    assert [r.full_name for r in src.repos(member="dependency")] == ["org/alpha", "org/beta"]
    assert [r.full_name for r in src.repos(only=["ORG/BETA"])] == ["org/beta"]
    assert [r.run_id for r in src.runs(1, start=t1, end=t3, only_relevant=True)] == [10]
    assert src.jobs_for_runs([(10, 1), (99, 1)]) == {(10, 1): [job]}
    assert src.labels_for_runs([(10, 1)]) == {(10, 1): [label]}
    assert src.read_log(job) == "error text"
