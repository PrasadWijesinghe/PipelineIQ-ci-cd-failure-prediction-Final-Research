"""Leak-free historical risk lookup shared by D3 dataset building and D5 serving."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from ..features.pre_execution import RepoHistoryStats

WINDOW_30D = timedelta(days=30)
WINDOW_90D = timedelta(days=90)


def _to_utc(dt: datetime) -> datetime:
    """Return a timezone-aware UTC datetime (naive values are treated as UTC)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(frozen=True)
class RunOutcome:
    """Minimal outcome record stored in outcomes.parquet for history lookups."""

    repository: str
    run_id: int
    attempt: int
    created_at: datetime
    is_dependency_failure: bool
    dep_kind: str | None = None
    label_source: str = "heuristic"
    packages: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        object.__setattr__(self, "repository", self.repository.strip().lower())
        object.__setattr__(self, "created_at", _to_utc(self.created_at))
        normalized_pkgs = frozenset(p.strip().lower() for p in self.packages if p.strip())
        object.__setattr__(self, "packages", normalized_pkgs)


@dataclass(frozen=True)
class _RepoTimeline:
    timestamps: tuple[datetime, ...]
    outcomes: tuple[RunOutcome, ...]


class HistoryIndex:
    """Chronological per-repository index that strictly enforces created_at < cutoff."""

    def __init__(self, outcomes: Iterable[RunOutcome] = ()) -> None:
        grouped: dict[str, list[RunOutcome]] = defaultdict(list)
        for item in outcomes:
            grouped[item.repository].append(item)

        timelines: dict[str, _RepoTimeline] = {}
        for repo, items in grouped.items():
            ordered = sorted(items, key=lambda o: (o.created_at, o.run_id, o.attempt))
            timelines[repo] = _RepoTimeline(
                timestamps=tuple(o.created_at for o in ordered),
                outcomes=tuple(ordered),
            )
        self._timelines = timelines

    @property
    def repositories(self) -> tuple[str, ...]:
        return tuple(sorted(self._timelines))

    def __len__(self) -> int:
        return sum(len(tl.outcomes) for tl in self._timelines.values())

    def stats_before(self, repository: str, cutoff: datetime) -> RepoHistoryStats:
        """Compute RepoHistoryStats using only runs strictly before ``cutoff``."""
        repo_key = repository.strip().lower()
        timeline = self._timelines.get(repo_key)
        if timeline is None:
            return RepoHistoryStats()

        cutoff_utc = _to_utc(cutoff)
        end_idx = bisect_left(timeline.timestamps, cutoff_utc)
        if end_idx == 0:
            return RepoHistoryStats()

        prior = timeline.outcomes[:end_idx]

        start_30d = cutoff_utc - WINDOW_30D
        start_90d = cutoff_utc - WINDOW_90D
        idx_30d = bisect_left(timeline.timestamps, start_30d, 0, end_idx)
        idx_90d = bisect_left(timeline.timestamps, start_90d, 0, end_idx)

        window_30d = prior[idx_30d:]
        window_90d = prior[idx_90d:]

        rate_30d = (
            sum(1 for o in window_30d if o.is_dependency_failure) / len(window_30d)
            if window_30d
            else None
        )
        rate_90d = (
            sum(1 for o in window_90d if o.is_dependency_failure) / len(window_90d)
            if window_90d
            else None
        )

        streak = 0
        for outcome in reversed(prior):
            if outcome.is_dependency_failure:
                streak += 1
            else:
                break

        hours_since_last: float | None = None
        failing_packages: set[str] = set()
        for outcome in reversed(prior):
            if outcome.is_dependency_failure:
                if hours_since_last is None:
                    delta_seconds = (cutoff_utc - outcome.created_at).total_seconds()
                    hours_since_last = delta_seconds / 3600.0
                failing_packages.update(outcome.packages)

        return RepoHistoryStats(
            dep_fail_rate_30d=rate_30d,
            dep_fail_rate_90d=rate_90d,
            recent_dep_failure_streak=streak,
            hours_since_last_dep_failure=hours_since_last,
            previously_failing_packages=frozenset(failing_packages),
        )
