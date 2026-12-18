"""Build a frozen Dependency-expert dataset from stored CI history (D3).

Reads `raw` tables and optional `platform.failure_labels` via `DatasetSource`,
reconstructs each run's `CommitContext` via `features.replay.build_replay_context`,
computes the 34 pre-execution features using `extract_pre_execution_features`,
and enforces strict `created_at < cutoff` history lookup via `HistoryIndex`.

Outputs under `<out_root>/<version>/`:
- rows.parquet       (training table with metadata, 34 features, and target labels)
- outcomes.parquet   (minimal history index for D5 serving /predict reuse)
- manifest.json      (version metadata, counts, skipped breakdown, SHA-256 checksums)
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import pyarrow as pa
import pyarrow.parquet as pq
from features.replay import RawHistory, ReplayDataError, build_replay_context

from shared.contracts import CommitContext, FileTag
from shared.file_tags import FileTagger

from ..features.log_features import extract_sanitized_log_features
from ..features.pre_execution import (
    PRE_EXECUTION_FEATURE_COLUMNS,
    extract_pre_execution_features,
)
from .history import HistoryIndex, RunOutcome
from .source import DatasetSource, FailureLabelInfo, JobInfo, RunInfo

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1"
HISTORY_LOOKBACK = timedelta(days=90)
TargetMode = Literal["all_runs", "failed_only"]

_TERMINAL_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out"})
_TERMINAL_SUCCESS_CONCLUSIONS = frozenset({"success"})
_DEPENDENCY_SECTIONS = (
    "dependencies",
    "devDependencies",
    "peerDependencies",
    "optionalDependencies",
)
_STRONG_DEP_FLAGS: tuple[tuple[str, str], ...] = (
    ("has_peer_dependency_conflict", "peer_dependency_conflict"),
    ("has_unsupported_engine", "unsupported_engine"),
    ("has_missing_native_binding", "missing_native_binding"),
    ("has_package_integrity_error", "package_integrity_error"),
    ("has_missing_module", "missing_module"),
    ("has_install_error", "install_error"),
)
_STRONG_NON_DEP_FLAGS: tuple[str, ...] = (
    "has_test_failure",
    "has_coverage_error",
    "has_lint_type_error",
    "has_ci_permission_error",
    "has_external_network_error",
)
_PATCH_DEP_LINE_RE = re.compile(r'^[+-]\s*"([^"\s]+)"\s*:\s*"([^"]*)"')
_NON_PACKAGE_KEYS = frozenset(
    {
        "name",
        "version",
        "description",
        "main",
        "module",
        "types",
        "typings",
        "license",
        "author",
        "homepage",
        "repository",
        "bugs",
        "private",
        "type",
        "packagemanager",
        "sideeffects",
        "node",
        "npm",
        "pnpm",
        "yarn",
    }
)
_VALID_OVERRIDE_LABELS = frozenset(
    {"dependency_failure", "other_failure", "uncertain", "mixed_failure_causes"}
)


@dataclass(frozen=True)
class DatasetSettings:
    """Configuration for a single frozen dataset build."""

    version: str
    member: str | None = "dependency"
    start: datetime | None = None
    end: datetime | None = None
    repos: Sequence[str] | None = None
    target_mode: TargetMode = "all_runs"
    include_reruns: bool = False
    only_relevant_workflows: bool = False


@dataclass
class DatasetSummary:
    """Summary counts produced by `build_dataset`."""

    out_dir: Path
    rows: int = 0
    outcomes: int = 0
    positives: int = 0
    negatives: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    rows_per_repo: Counter[str] = field(default_factory=Counter)
    label_sources: Counter[str] = field(default_factory=Counter)
    dep_kinds: Counter[str] = field(default_factory=Counter)


@dataclass(frozen=True)
class _ResolvedLabel:
    label: str  # passed | dependency_failure | other_failure | uncertain | mixed_failure_causes
    dep_kind: str | None
    source: str
    confidence: str


@dataclass(frozen=True)
class _PendingRow:
    repo: str
    run: RunInfo
    context: CommitContext
    resolved: _ResolvedLabel


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _safe_json_object(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _dep_entries(doc: dict[str, Any]) -> dict[str, str]:
    entries: dict[str, str] = {}
    for section in _DEPENDENCY_SECTIONS:
        block = doc.get(section)
        if not isinstance(block, dict):
            continue
        for name, spec in block.items():
            if isinstance(name, str) and isinstance(spec, str):
                entries[name.strip().lower()] = spec
    return entries


def extract_manifest_packages(context: CommitContext) -> frozenset[str]:
    """Return normalized package names changed in package manifest files."""
    manifest_files = context.files_with(FileTag.PACKAGE_MANIFEST)
    if not manifest_files:
        return frozenset()

    snaps_by_path = {
        snap.path: snap for snap in context.snapshots if snap.tag == FileTag.PACKAGE_MANIFEST
    }
    packages: set[str] = set()

    for changed in manifest_files:
        snap = snaps_by_path.get(changed.path)
        base_doc = _safe_json_object(snap.base_content) if snap else None
        head_doc = _safe_json_object(snap.head_content) if snap else None

        full_json_available = snap is not None and (
            (base_doc is not None and head_doc is not None)
            or (changed.status == "added" and head_doc is not None)
            or (changed.status == "removed" and base_doc is not None)
        )
        if full_json_available:
            base_deps = _dep_entries(base_doc or {})
            head_deps = _dep_entries(head_doc or {})
            for pkg in set(base_deps) | set(head_deps):
                if base_deps.get(pkg) != head_deps.get(pkg):
                    packages.add(pkg)
        elif changed.patch:
            for line in changed.patch.splitlines():
                if line.startswith(("+++", "---")):
                    continue
                match = _PATCH_DEP_LINE_RE.match(line)
                if match:
                    key = match.group(1).strip().lower()
                    if key not in _NON_PACKAGE_KEYS:
                        packages.add(key)

    return frozenset(p for p in packages if p)


def _classify_from_platform_labels(labels: Sequence[FailureLabelInfo]) -> _ResolvedLabel | None:
    if not labels:
        return None
    final_labels = [lb for lb in labels if lb.is_final]
    pool = final_labels if final_labels else list(labels)

    cats = {lb.category.strip().lower() for lb in pool}
    has_dep = "dependency" in cats
    has_non_dep = bool(cats - {"dependency", "unknown"})

    if has_dep and has_non_dep:
        return _ResolvedLabel("mixed_failure_causes", None, "platform_label", "medium")
    if has_dep:
        dep_sub = next(
            (lb.sub_label for lb in pool if lb.category.strip().lower() == "dependency"),
            None,
        )
        source = (
            "platform_manual"
            if any(lb.labelled_by == "manual" for lb in pool)
            else "platform_label"
        )
        conf = "high" if final_labels or source == "platform_manual" else "medium"
        return _ResolvedLabel("dependency_failure", dep_sub, source, conf)
    if has_non_dep:
        source = (
            "platform_manual"
            if any(lb.labelled_by == "manual" for lb in pool)
            else "platform_label"
        )
        conf = "high" if final_labels or source == "platform_manual" else "medium"
        return _ResolvedLabel("other_failure", None, source, conf)
    return _ResolvedLabel("uncertain", None, "platform_label", "low")


def _classify_from_logs(
    source: DatasetSource,
    jobs: Sequence[JobInfo],
) -> _ResolvedLabel:
    failed_jobs = [
        job for job in jobs if (job.conclusion or "").lower() in _TERMINAL_FAILURE_CONCLUSIONS
    ]
    if not failed_jobs:
        return _ResolvedLabel("uncertain", None, "heuristic", "low")

    dep_kind: str | None = None
    saw_dep = False
    saw_non_dep = False
    saw_readable_log = False

    for job in failed_jobs:
        log_text = source.read_log(job)
        if not log_text:
            continue
        saw_readable_log = True
        flags = extract_sanitized_log_features(log_text)
        for flag_name, kind in _STRONG_DEP_FLAGS:
            if flags.get(flag_name):
                saw_dep = True
                if dep_kind is None:
                    dep_kind = kind
        if any(flags.get(name) for name in _STRONG_NON_DEP_FLAGS):
            saw_non_dep = True

    if not saw_readable_log:
        return _ResolvedLabel("uncertain", None, "missing_log", "low")
    if saw_dep and saw_non_dep:
        return _ResolvedLabel("mixed_failure_causes", None, "heuristic", "low")
    if saw_dep:
        return _ResolvedLabel("dependency_failure", dep_kind, "heuristic", "medium")
    if saw_non_dep:
        return _ResolvedLabel("other_failure", None, "heuristic", "medium")
    return _ResolvedLabel("uncertain", None, "heuristic", "low")


def _resolve_run_label(
    repo_name: str,
    run: RunInfo,
    *,
    source: DatasetSource,
    jobs: Sequence[JobInfo],
    platform_labels: Sequence[FailureLabelInfo],
    verified_overrides: Mapping[tuple[str, int, int], str],
) -> _ResolvedLabel | None:
    conclusion = (run.conclusion or "").strip().lower()
    if conclusion in _TERMINAL_SUCCESS_CONCLUSIONS:
        return _ResolvedLabel("passed", None, "ci_conclusion", "high")
    if conclusion not in _TERMINAL_FAILURE_CONCLUSIONS:
        return None

    override_key = (repo_name.strip().lower(), run.run_id, run.attempt)
    override_label = verified_overrides.get(override_key)
    if override_label:
        norm = override_label.strip().lower()
        if norm in _VALID_OVERRIDE_LABELS:
            return _ResolvedLabel(norm, None, "verified_override", "high")

    platform_decision = _classify_from_platform_labels(platform_labels)
    if platform_decision is not None and platform_decision.label != "uncertain":
        return platform_decision

    log_decision = _classify_from_logs(source, jobs)
    if log_decision.label != "uncertain":
        return log_decision

    return platform_decision if platform_decision is not None else log_decision


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65_536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git_head(repo_root: Path | None) -> str | None:
    if repo_root is None:
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    value = completed.stdout.strip()
    return value or None


def _build_rows_schema() -> pa.Schema:
    fields: list[Any] = [
        pa.field("repository", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("attempt", pa.int32()),
        pa.field("head_sha", pa.string()),
        pa.field("branch", pa.string()),
        pa.field("event", pa.string()),
        pa.field("workflow_path", pa.string()),
        pa.field("created_at", pa.timestamp("us", tz="UTC")),
        pa.field("conclusion", pa.string()),
    ]
    for col in PRE_EXECUTION_FEATURE_COLUMNS:
        fields.append(pa.field(col, pa.float64()))
    fields.extend(
        [
            pa.field("y_dep", pa.int8()),
            pa.field("dep_kind", pa.string()),
            pa.field("label_source", pa.string()),
            pa.field("label_confidence", pa.string()),
        ]
    )
    return pa.schema(fields)


def _build_outcomes_schema() -> pa.Schema:
    return pa.schema(
        [
            pa.field("repository", pa.string()),
            pa.field("run_id", pa.int64()),
            pa.field("attempt", pa.int32()),
            pa.field("created_at", pa.timestamp("us", tz="UTC")),
            pa.field("is_dependency_failure", pa.bool_()),
            pa.field("dep_kind", pa.string()),
            pa.field("label_source", pa.string()),
            pa.field("packages", pa.list_(pa.string())),
        ]
    )


def _coerce_feature_value(value: int | float | None) -> float | None:
    if value is None:
        return None
    return float(value)


def build_dataset(
    source: DatasetSource,
    history: RawHistory,
    out_root: Path,
    settings: DatasetSettings,
    *,
    tagger: FileTagger | None = None,
    verified_overrides: Mapping[tuple[str, int, int], str] | None = None,
    repo_root: Path | None = None,
) -> DatasetSummary:
    """Build a frozen dataset snapshot at `<out_root>/<settings.version>`."""
    if (
        not settings.version
        or "/" in settings.version
        or "\\" in settings.version
        or settings.version in (".", "..")
    ):
        raise ValueError(f"Invalid dataset version name: {settings.version!r}")

    out_dir = out_root / settings.version
    if out_dir.exists() and any(out_dir.iterdir()):
        raise FileExistsError(
            f"Refusing to overwrite non-empty frozen dataset directory: {out_dir}"
        )

    start_utc = _to_utc(settings.start) if settings.start is not None else None
    end_utc = _to_utc(settings.end) if settings.end is not None else None
    fetch_start = start_utc - HISTORY_LOOKBACK if start_utc is not None else None
    overrides = {
        (repo.strip().lower(), int(run_id), int(attempt)): label
        for (repo, run_id, attempt), label in (verified_overrides or {}).items()
    }

    summary = DatasetSummary(out_dir=out_dir)
    pending: list[_PendingRow] = []
    outcomes: list[RunOutcome] = []

    repos = source.repos(member=settings.member, only=settings.repos)
    for repo in repos:
        runs = source.runs(
            repo.repo_id,
            start=fetch_start,
            end=end_utc,
            only_relevant=settings.only_relevant_workflows,
        )
        if not settings.include_reruns:
            filtered_runs: list[RunInfo] = []
            for run in runs:
                if run.attempt != 1:
                    summary.skipped["rerun_attempt"] += 1
                    continue
                filtered_runs.append(run)
            runs = filtered_runs

        run_keys = [(r.run_id, r.attempt) for r in runs]
        jobs_by_run = source.jobs_for_runs(run_keys)
        labels_by_run = source.labels_for_runs(run_keys)

        for run in runs:
            run_created = _to_utc(run.created_at)
            in_window = (
                (start_utc is None or run_created >= start_utc)
                and (end_utc is None or run_created < end_utc)
            )
            key = (run.run_id, run.attempt)
            resolved = _resolve_run_label(
                repo.full_name,
                run,
                source=source,
                jobs=jobs_by_run.get(key, ()),
                platform_labels=labels_by_run.get(key, ()),
                verified_overrides=overrides,
            )
            if resolved is None:
                summary.skipped["non_terminal_conclusion"] += 1
                continue
            if resolved.label in ("uncertain", "mixed_failure_causes"):
                summary.skipped[f"{resolved.label}_{resolved.source}"] += 1
                continue

            is_dep = resolved.label == "dependency_failure"
            packages: frozenset[str] = frozenset()
            context: CommitContext | None = None

            if in_window or is_dep:
                try:
                    context = build_replay_context(
                        history,
                        repo=repo.full_name,
                        run_id=run.run_id,
                        attempt=run.attempt,
                        tagger=tagger,
                    )
                except ReplayDataError as exc:
                    logger.debug(
                        "Skipping replay for %s run %s#%s: %s",
                        repo.full_name,
                        run.run_id,
                        run.attempt,
                        exc,
                    )
                    if in_window:
                        summary.skipped["replay_data_error"] += 1
                        continue
                else:
                    packages = extract_manifest_packages(context)

            outcomes.append(
                RunOutcome(
                    repository=repo.full_name,
                    run_id=run.run_id,
                    attempt=run.attempt,
                    created_at=run_created,
                    is_dependency_failure=is_dep,
                    dep_kind=resolved.dep_kind,
                    label_source=resolved.source,
                    packages=packages,
                )
            )

            if not in_window:
                summary.skipped["lookback_only"] += 1
                continue
            if settings.target_mode == "failed_only" and resolved.label == "passed":
                summary.skipped["passed_excluded_by_target_mode"] += 1
                continue
            assert context is not None
            pending.append(
                _PendingRow(
                    repo=repo.full_name,
                    run=run,
                    context=context,
                    resolved=resolved,
                )
            )

    history_index = HistoryIndex(outcomes)
    pending.sort(
        key=lambda item: (
            _to_utc(item.run.created_at),
            item.repo,
            item.run.run_id,
            item.run.attempt,
        )
    )

    row_records: list[dict[str, Any]] = []
    min_ts: datetime | None = None
    max_ts: datetime | None = None
    included_repos: set[str] = set()

    for item in pending:
        cutoff = _to_utc(item.context.history_cutoff)
        hist_stats = history_index.stats_before(item.repo, cutoff)
        feats = extract_pre_execution_features(item.context, history=hist_stats)
        y_dep = 1 if item.resolved.label == "dependency_failure" else 0
        created_utc = _to_utc(item.run.created_at)

        row: dict[str, Any] = {
            "repository": item.repo,
            "run_id": item.run.run_id,
            "attempt": item.run.attempt,
            "head_sha": item.run.head_sha,
            "branch": item.run.head_branch,
            "event": item.run.event,
            "workflow_path": item.run.workflow_path,
            "created_at": created_utc,
            "conclusion": item.run.conclusion,
        }
        for col in PRE_EXECUTION_FEATURE_COLUMNS:
            row[col] = _coerce_feature_value(feats.get(col))
        row["y_dep"] = y_dep
        row["dep_kind"] = item.resolved.dep_kind
        row["label_source"] = item.resolved.source
        row["label_confidence"] = item.resolved.confidence
        row_records.append(row)

        summary.rows += 1
        summary.rows_per_repo[item.repo] += 1
        summary.label_sources[item.resolved.source] += 1
        if y_dep == 1:
            summary.positives += 1
            summary.dep_kinds[item.resolved.dep_kind or "unspecified"] += 1
        else:
            summary.negatives += 1

        included_repos.add(item.repo)
        min_ts = created_utc if min_ts is None or created_utc < min_ts else min_ts
        max_ts = created_utc if max_ts is None or created_utc > max_ts else max_ts

    outcome_records = [
        {
            "repository": o.repository,
            "run_id": o.run_id,
            "attempt": o.attempt,
            "created_at": o.created_at,
            "is_dependency_failure": o.is_dependency_failure,
            "dep_kind": o.dep_kind,
            "label_source": o.label_source,
            "packages": sorted(o.packages),
        }
        for o in sorted(
            outcomes,
            key=lambda item: (item.created_at, item.repository, item.run_id, item.attempt),
        )
    ]
    summary.outcomes = len(outcome_records)

    out_dir.mkdir(parents=True, exist_ok=True)
    rows_path = out_dir / "rows.parquet"
    outcomes_path = out_dir / "outcomes.parquet"
    manifest_path = out_dir / "manifest.json"

    rows_table = pa.Table.from_pylist(row_records, schema=_build_rows_schema())
    outcomes_table = pa.Table.from_pylist(outcome_records, schema=_build_outcomes_schema())
    pq.write_table(rows_table, rows_path)
    pq.write_table(outcomes_table, outcomes_path)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "expert": "dependency",
        "dataset_version": settings.version,
        "target_mode": settings.target_mode,
        "include_reruns": settings.include_reruns,
        "feature_count": len(PRE_EXECUTION_FEATURE_COLUMNS),
        "feature_columns": list(PRE_EXECUTION_FEATURE_COLUMNS),
        "created_at": datetime.now(UTC).isoformat(),
        "git_commit": _git_head(repo_root),
        "requested_window": {
            "start": start_utc.isoformat() if start_utc else None,
            "end": end_utc.isoformat() if end_utc else None,
        },
        "date_range": {
            "min_created_at": min_ts.isoformat() if min_ts else None,
            "max_created_at": max_ts.isoformat() if max_ts else None,
        },
        "repositories": sorted(included_repos),
        "row_count": summary.rows,
        "outcome_count": summary.outcomes,
        "positive_count": summary.positives,
        "negative_count": summary.negatives,
        "positive_rate": (summary.positives / summary.rows) if summary.rows else None,
        "rows_per_repo": dict(sorted(summary.rows_per_repo.items())),
        "label_sources": dict(sorted(summary.label_sources.items())),
        "dep_kinds": dict(sorted(summary.dep_kinds.items())),
        "skipped": dict(sorted(summary.skipped.items())),
        "files": {
            "rows.parquet": {
                "sha256": _sha256_file(rows_path),
                "bytes": rows_path.stat().st_size,
            },
            "outcomes.parquet": {
                "sha256": _sha256_file(outcomes_path),
                "bytes": outcomes_path.stat().st_size,
            },
        },
    }
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return summary
