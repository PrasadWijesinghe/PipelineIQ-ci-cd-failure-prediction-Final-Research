"""Read-only data source layer for the Dependency expert dataset builder.

`SqlDatasetSource` reads the collector's `raw` tables, existing labels in
`platform.failure_labels`, and stored sanitised log files on disk.
`InMemoryDatasetSource` holds plain Python objects for offline unit tests.
Nothing here calls GitHub or imports another expert package.
"""

from __future__ import annotations

import gzip
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Protocol

from sqlalchemy import Engine, func, select, tuple_
from sqlalchemy.orm import Session

from shared.db import models as m

_QUERY_CHUNK_SIZE = 500


@dataclass(frozen=True)
class RepoInfo:
    """One tracked repository from `raw.repos`."""

    repo_id: int
    full_name: str
    default_branch: str | None = None
    licence: str | None = None


@dataclass(frozen=True)
class RunInfo:
    """One workflow run attempt from `raw.workflow_runs`."""

    run_id: int
    attempt: int
    head_sha: str
    created_at: datetime
    head_branch: str | None = None
    event: str | None = None
    status: str | None = None
    conclusion: str | None = None
    updated_at: datetime | None = None
    workflow_path: str | None = None
    pr_numbers: tuple[int, ...] = ()


@dataclass(frozen=True)
class StepFacts:
    """One step summary from `raw.steps`."""

    number: int
    name: str | None = None
    status: str | None = None
    conclusion: str | None = None


@dataclass(frozen=True)
class JobInfo:
    """One job attempt from `raw.jobs`, with steps and sanitised log metadata."""

    job_id: int
    run_id: int
    attempt: int
    name: str | None = None
    job_key: str | None = None
    status: str | None = None
    conclusion: str | None = None
    runner_os: str | None = None
    labels: tuple[str, ...] = ()
    steps: tuple[StepFacts, ...] = ()
    log_path: str | None = None
    log_status: str | None = None  # ok | expired | missing | None


@dataclass(frozen=True)
class FailureLabelInfo:
    """One stored label row from `platform.failure_labels`."""

    run_id: int
    attempt: int
    job_id: int
    category: str
    sub_label: str | None = None
    labelled_by: str = "rule"
    is_final: bool = False


class DatasetSource(Protocol):
    """Read-only interface over stored CI runs, jobs, logs, and platform labels."""

    def repos(
        self,
        member: str | None = "dependency",
        only: Sequence[str] | None = None,
    ) -> list[RepoInfo]: ...

    def runs(
        self,
        repo_id: int,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        only_relevant: bool = False,
    ) -> list[RunInfo]: ...

    def jobs_for_runs(
        self,
        run_keys: Sequence[tuple[int, int]],
    ) -> dict[tuple[int, int], list[JobInfo]]: ...

    def labels_for_runs(
        self,
        run_keys: Sequence[tuple[int, int]],
    ) -> dict[tuple[int, int], list[FailureLabelInfo]]: ...

    def read_log(self, job: JobInfo) -> str | None: ...


def _read_text_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    return path.read_text(encoding="utf-8", errors="replace")


class SqlDatasetSource:
    """Read-only Postgres + local sanitised-log implementation of DatasetSource."""

    def __init__(self, engine: Engine, data_dir: Path) -> None:
        self._engine = engine
        self._data_dir = data_dir.resolve()

    def repos(
        self,
        member: str | None = "dependency",
        only: Sequence[str] | None = None,
    ) -> list[RepoInfo]:
        stmt = select(m.Repo)
        if only:
            lowered = [name.strip().lower() for name in only if name.strip()]
            if not lowered:
                return []
            stmt = stmt.where(func.lower(m.Repo.full_name).in_(lowered))
        else:
            stmt = stmt.where(m.Repo.enabled.is_(True))
            if member:
                stmt = stmt.where(m.Repo.member == member)
        stmt = stmt.order_by(m.Repo.full_name.asc())

        with Session(self._engine) as session:
            rows = session.scalars(stmt).all()
        return [
            RepoInfo(
                repo_id=r.id,
                full_name=r.full_name,
                default_branch=r.default_branch,
                licence=r.licence,
            )
            for r in rows
        ]

    def runs(
        self,
        repo_id: int,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        only_relevant: bool = False,
    ) -> list[RunInfo]:
        stmt = select(m.WorkflowRun).where(
            m.WorkflowRun.repo_id == repo_id,
            m.WorkflowRun.created_at.is_not(None),
        )
        if only_relevant:
            relevant_paths = select(m.Workflow.path).where(
                m.Workflow.repo_id == repo_id,
                m.Workflow.relevant.is_(True),
            )
            stmt = stmt.where(m.WorkflowRun.workflow_path.in_(relevant_paths))
        if start is not None:
            stmt = stmt.where(m.WorkflowRun.created_at >= start)
        if end is not None:
            stmt = stmt.where(m.WorkflowRun.created_at < end)
        stmt = stmt.order_by(
            m.WorkflowRun.created_at.asc(),
            m.WorkflowRun.run_id.asc(),
            m.WorkflowRun.attempt.asc(),
        )

        with Session(self._engine) as session:
            rows = session.scalars(stmt).all()

        result: list[RunInfo] = []
        for r in rows:
            if r.created_at is None:
                continue
            result.append(
                RunInfo(
                    run_id=r.run_id,
                    attempt=r.attempt,
                    head_sha=r.head_sha,
                    created_at=r.created_at,
                    head_branch=r.head_branch,
                    event=r.event,
                    status=r.status,
                    conclusion=r.conclusion,
                    updated_at=r.updated_at,
                    workflow_path=r.workflow_path,
                    pr_numbers=tuple(r.pr_numbers or ()),
                )
            )
        return result

    def jobs_for_runs(
        self,
        run_keys: Sequence[tuple[int, int]],
    ) -> dict[tuple[int, int], list[JobInfo]]:
        grouped: dict[tuple[int, int], list[JobInfo]] = defaultdict(list)
        unique_keys = list(dict.fromkeys(run_keys))
        if not unique_keys:
            return dict(grouped)

        with Session(self._engine) as session:
            raw_jobs: list[m.Job] = []
            for i in range(0, len(unique_keys), _QUERY_CHUNK_SIZE):
                chunk = unique_keys[i : i + _QUERY_CHUNK_SIZE]
                stmt = (
                    select(m.Job)
                    .where(tuple_(m.Job.run_id, m.Job.attempt).in_(chunk))
                    .order_by(m.Job.run_id.asc(), m.Job.attempt.asc(), m.Job.job_id.asc())
                )
                raw_jobs.extend(session.scalars(stmt).all())

            job_ids = [j.job_id for j in raw_jobs]
            steps_by_job: dict[int, list[StepFacts]] = defaultdict(list)
            logs_by_job: dict[int, m.Log] = {}

            for i in range(0, len(job_ids), _QUERY_CHUNK_SIZE):
                id_chunk = job_ids[i : i + _QUERY_CHUNK_SIZE]
                step_stmt = (
                    select(m.Step)
                    .where(m.Step.job_id.in_(id_chunk))
                    .order_by(m.Step.job_id.asc(), m.Step.number.asc())
                )
                for s in session.scalars(step_stmt).all():
                    steps_by_job[s.job_id].append(
                        StepFacts(
                            number=s.number,
                            name=s.name,
                            status=s.status,
                            conclusion=s.conclusion,
                        )
                    )
                log_stmt = select(m.Log).where(m.Log.job_id.in_(id_chunk))
                for lg in session.scalars(log_stmt).all():
                    logs_by_job[lg.job_id] = lg

        for j in raw_jobs:
            log_row = logs_by_job.get(j.job_id)
            grouped[(j.run_id, j.attempt)].append(
                JobInfo(
                    job_id=j.job_id,
                    run_id=j.run_id,
                    attempt=j.attempt,
                    name=j.name,
                    job_key=j.job_key,
                    status=j.status,
                    conclusion=j.conclusion,
                    runner_os=j.runner_os,
                    labels=tuple(j.labels or ()),
                    steps=tuple(steps_by_job.get(j.job_id, ())),
                    log_path=log_row.storage_path if log_row else None,
                    log_status=log_row.status if log_row else None,
                )
            )
        return dict(grouped)

    def labels_for_runs(
        self,
        run_keys: Sequence[tuple[int, int]],
    ) -> dict[tuple[int, int], list[FailureLabelInfo]]:
        grouped: dict[tuple[int, int], list[FailureLabelInfo]] = defaultdict(list)
        unique_keys = list(dict.fromkeys(run_keys))
        if not unique_keys:
            return dict(grouped)

        with Session(self._engine) as session:
            for i in range(0, len(unique_keys), _QUERY_CHUNK_SIZE):
                chunk = unique_keys[i : i + _QUERY_CHUNK_SIZE]
                stmt = (
                    select(m.FailureLabelRow)
                    .where(
                        tuple_(
                            m.FailureLabelRow.run_id,
                            m.FailureLabelRow.attempt,
                        ).in_(chunk)
                    )
                    .order_by(m.FailureLabelRow.id.asc())
                )
                for row in session.scalars(stmt).all():
                    grouped[(row.run_id, row.attempt)].append(
                        FailureLabelInfo(
                            run_id=row.run_id,
                            attempt=row.attempt,
                            job_id=row.job_id,
                            category=row.category,
                            sub_label=row.sub_label,
                            labelled_by=row.labelled_by,
                            is_final=row.is_final,
                        )
                    )
        return dict(grouped)

    def read_log(self, job: JobInfo) -> str | None:
        """Read a sanitised log file only when status is ok and path stays in data_dir."""
        if job.log_status != "ok" or not job.log_path:
            return None
        raw_path = Path(job.log_path)
        resolved = (
            raw_path.resolve()
            if raw_path.is_absolute()
            else (self._data_dir / raw_path).resolve()
        )
        if not resolved.is_relative_to(self._data_dir):
            return None
        return _read_text_file(resolved)


@dataclass
class InMemoryDatasetSource:
    """In-memory DatasetSource for offline unit tests."""

    repo_rows: list[tuple[str | None, RepoInfo]] = field(default_factory=list)
    run_rows: dict[int, list[RunInfo]] = field(default_factory=dict)
    job_rows: dict[tuple[int, int], list[JobInfo]] = field(default_factory=dict)
    label_rows: dict[tuple[int, int], list[FailureLabelInfo]] = field(default_factory=dict)
    log_texts: dict[int, str] = field(default_factory=dict)
    relevant_workflows: dict[int, set[str]] = field(default_factory=dict)

    def repos(
        self,
        member: str | None = "dependency",
        only: Sequence[str] | None = None,
    ) -> list[RepoInfo]:
        if only:
            wanted = {name.strip().lower() for name in only if name.strip()}
            selected = [r for _, r in self.repo_rows if r.full_name.lower() in wanted]
        elif member:
            selected = [r for m_name, r in self.repo_rows if m_name == member]
        else:
            selected = [r for _, r in self.repo_rows]
        return sorted(selected, key=lambda r: r.full_name)

    def runs(
        self,
        repo_id: int,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        only_relevant: bool = False,
    ) -> list[RunInfo]:
        items = self.run_rows.get(repo_id, [])
        if only_relevant:
            allowed = self.relevant_workflows.get(repo_id, set())
            items = [r for r in items if r.workflow_path in allowed]
        if start is not None:
            items = [r for r in items if r.created_at >= start]
        if end is not None:
            items = [r for r in items if r.created_at < end]
        return sorted(items, key=lambda r: (r.created_at, r.run_id, r.attempt))

    def jobs_for_runs(
        self,
        run_keys: Sequence[tuple[int, int]],
    ) -> dict[tuple[int, int], list[JobInfo]]:
        return {k: list(self.job_rows.get(k, ())) for k in run_keys if k in self.job_rows}

    def labels_for_runs(
        self,
        run_keys: Sequence[tuple[int, int]],
    ) -> dict[tuple[int, int], list[FailureLabelInfo]]:
        return {k: list(self.label_rows.get(k, ())) for k in run_keys if k in self.label_rows}

    def read_log(self, job: JobInfo) -> str | None:
        return self.log_texts.get(job.job_id)
