"""How well the import map works on a real repository, over its recent commits."""

from __future__ import annotations

import logging
import statistics
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Any

from .build import ImportCache, build_graph, changed_paths, commit_changes, is_test_path, overlay
from .repo_source import DiffEntry, GitError, RepoSource
from .settings import GraphSettings
from .types import LinkedTests, RepoGraph
from .walk import linked_tests

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CommitResult:
    """The measurements of one commit."""

    sha: str
    changed_files: int
    total_tests: int
    reached_tests: int
    reached_unchanged_tests: int
    nearest_distance: int | None
    median_distance: float | None
    unresolved_share: float | None
    seconds_cold: float
    seconds_warm: float
    changed_sources: int = 0
    unlinked_changed: int = 0
    unreadable_files: int = 0


def _changes_source(entries: Sequence[DiffEntry], settings: GraphSettings) -> bool:
    return any(
        settings.is_parsed(path) and not is_test_path(path, settings)
        for path in changed_paths(entries)
    )


def _map_commit(
    source: RepoSource,
    parent: str,
    sha: str,
    entries: Sequence[DiffEntry],
    cache: ImportCache,
    settings: GraphSettings,
) -> tuple[RepoGraph, LinkedTests]:
    base = build_graph(source, parent, settings, cache)
    changes = commit_changes(source, sha, entries, base, settings)
    graph = overlay(base, changes, settings)
    return graph, linked_tests(graph, changed_paths(changes), settings.max_depth)


def survey_commit(
    source: RepoSource,
    parent: str,
    sha: str,
    entries: Sequence[DiffEntry],
    settings: GraphSettings,
) -> CommitResult:
    """Map the first parent, apply the commit, walk, and time it with and without the cache."""
    memory = ImportCache()
    started = time.perf_counter()
    graph, links = _map_commit(source, parent, sha, entries, memory, settings)
    cold = time.perf_counter() - started

    directory = settings.cache_dir / "imports"
    disk = ImportCache(directory)
    for (oid, kind), refs in memory.entries.items():
        if disk.get(oid, kind) is None:
            disk.put(oid, kind, refs)
    started = time.perf_counter()
    _map_commit(source, parent, sha, entries, ImportCache(directory), settings)
    warm = time.perf_counter() - started

    names = changed_paths(entries)
    others = [d for path, d in links.distances.items() if path not in names]
    return CommitResult(
        sha=sha,
        changed_files=len(entries),
        total_tests=links.total_tests,
        reached_tests=links.reached,
        reached_unchanged_tests=len(others),
        nearest_distance=min(others) if others else None,
        median_distance=statistics.median(others) if others else None,
        unresolved_share=(
            graph.unresolved / graph.internal_imports if graph.internal_imports else None
        ),
        seconds_cold=cold,
        seconds_warm=warm,
        changed_sources=links.changed_sources,
        unlinked_changed=links.unlinked_changed,
        unreadable_files=graph.unreadable,
    )


def spread(values: Sequence[float]) -> dict[str, float] | None:
    """Median and spread (min, quartiles, 90th percentile, max); None when there are no values."""
    if not values:
        return None
    ordered = sorted(values)

    def at(share: float) -> float:
        position = share * (len(ordered) - 1)
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        return ordered[low] + (ordered[high] - ordered[low]) * (position - low)

    points = {"min": 0.0, "p25": 0.25, "median": 0.5, "p75": 0.75, "p90": 0.9, "max": 1.0}
    return {name: round(at(share), 4) for name, share in points.items()}


def summarise(results: Sequence[CommitResult]) -> dict[str, Any]:
    """The report numbers over the usable commits."""
    total = len(results)
    sources = sum(r.changed_sources for r in results)

    def share(count: int) -> float | None:
        return round(count / total, 4) if total else None

    return {
        "commits_reaching_a_test": share(sum(r.reached_tests > 0 for r in results)),
        "commits_reaching_an_unchanged_test": share(
            sum(r.reached_unchanged_tests > 0 for r in results)
        ),
        "share_of_tests_reached": spread(
            [r.reached_tests / r.total_tests for r in results if r.total_tests]
        ),
        "share_of_tests_reached_unchanged": spread(
            [r.reached_unchanged_tests / r.total_tests for r in results if r.total_tests]
        ),
        "nearest_distance": spread(
            [r.nearest_distance for r in results if r.nearest_distance is not None]
        ),
        "median_distance": spread(
            [r.median_distance for r in results if r.median_distance is not None]
        ),
        "unresolved_share": spread(
            [r.unresolved_share for r in results if r.unresolved_share is not None]
        ),
        "changed_sources_reaching_no_test": (
            round(sum(r.unlinked_changed for r in results) / sources, 4) if sources else None
        ),
        "most_unreadable_files": max((r.unreadable_files for r in results), default=0),
        "seconds_cold": spread([r.seconds_cold for r in results]),
        "seconds_warm": spread([r.seconds_warm for r in results]),
    }


def survey_repo(
    source: RepoSource, repo: str, commits: int, settings: GraphSettings | None = None
) -> dict[str, Any]:
    """Survey the last `commits` non-merge commits that change JavaScript or TypeScript source."""
    settings = settings or source.settings
    selected = 0
    results: list[CommitResult] = []
    failures: list[dict[str, str]] = []
    for sha, parent in source.commits(commits * settings.survey_scan_factor):
        if selected >= commits:
            break
        if parent is None:
            continue
        try:
            entries = source.diff(parent, sha)
            if not _changes_source(entries, settings):
                continue
            selected += 1
            results.append(survey_commit(source, parent, sha, entries, settings))
        except (GitError, OSError, ValueError) as exc:
            logger.warning("commit not usable", extra={"sha": sha, "error": str(exc)})
            failures.append({"sha": sha, "error": str(exc)[:300]})
        logger.info("surveyed", extra={"sha": sha, "done": selected})
    return {
        "repo": repo,
        "head": source.head(),
        "commits_requested": commits,
        "commits_selected": selected,
        "commits_usable": len(results),
        "max_depth": settings.max_depth,
        "follow_type_imports": settings.follow_type_imports,
        "summary": summarise(results),
        "failures": failures,
        "commits": [asdict(r) for r in results],
    }


def format_report(report: dict[str, Any]) -> str:
    """Plain-text version of a survey report."""
    lines = [
        f"{report['repo']}: {report['commits_usable']} usable commits of "
        f"{report['commits_selected']} selected ({report['commits_requested']} requested)"
    ]
    for name, value in report["summary"].items():
        if isinstance(value, dict):
            value = "  ".join(f"{k}={v:g}" for k, v in value.items())
        lines.append(f"  {name}: {'n/a' if value is None else value}")
    if "clone_seconds" in report:
        lines.append(f"  clone_or_update_seconds: {report['clone_seconds']}")
    if report["commits"]:
        lines.append(f"  first_commit_seconds_cold: {report['commits'][0]['seconds_cold']:.2f}")
    return "\n".join(lines) + "\n"
