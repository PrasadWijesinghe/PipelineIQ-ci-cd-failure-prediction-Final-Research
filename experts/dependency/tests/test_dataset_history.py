from __future__ import annotations

from datetime import UTC, datetime, timedelta

from dependency_expert.dataset.history import HistoryIndex, RunOutcome


def test_history_index_normalizes_and_handles_missing_repo() -> None:
    naive_dt = datetime(2026, 6, 1, 12, 0, 0)
    outcome = RunOutcome(
        repository="  Org/Repo-A ",
        run_id=101,
        attempt=1,
        created_at=naive_dt,
        is_dependency_failure=True,
        packages=frozenset({"  Pino ", "", "Fastify"}),
    )
    index = HistoryIndex([outcome])

    assert len(index) == 1
    assert index.repositories == ("org/repo-a",)
    assert outcome.created_at.tzinfo == UTC
    assert outcome.packages == frozenset({"pino", "fastify"})

    empty = index.stats_before("org/unknown", datetime(2026, 6, 2, tzinfo=UTC))
    assert empty.dep_fail_rate_30d is None
    assert empty.dep_fail_rate_90d is None
    assert empty.recent_dep_failure_streak is None
    assert empty.hours_since_last_dep_failure is None
    assert empty.previously_failing_packages is None


def test_history_index_strictly_excludes_cutoff_and_computes_windows() -> None:
    cutoff = datetime(2026, 7, 1, 12, 0, 0, tzinfo=UTC)
    outcomes = [
        # 100d before cutoff -> outside both 30d and 90d windows, still visible for packages
        RunOutcome(
            "org/repo", 1, 1, cutoff - timedelta(days=100), True, packages=frozenset({"old-pkg"})
        ),
        # 60d before cutoff -> inside 90d only
        RunOutcome("org/repo", 2, 1, cutoff - timedelta(days=60), False),
        # 10d before cutoff -> inside 30d and 90d
        RunOutcome(
            "org/repo", 3, 1, cutoff - timedelta(days=10), True, packages=frozenset({"pino"})
        ),
        # 6h before cutoff -> inside 30d and 90d, extends streak to 2
        RunOutcome(
            "org/repo", 4, 1, cutoff - timedelta(hours=6), True, packages=frozenset({"undici"})
        ),
        # Exactly at cutoff -> MUST be excluded (no leakage)
        RunOutcome("org/repo", 5, 1, cutoff, True, packages=frozenset({"future-pkg"})),
    ]
    index = HistoryIndex(outcomes)
    stats = index.stats_before("ORG/REPO", cutoff)

    # 30d window has runs 3 and 4 -> 2/2 = 1.0
    assert stats.dep_fail_rate_30d == 1.0
    # 90d window has runs 2, 3, and 4 -> 2/3
    assert stats.dep_fail_rate_90d == 2 / 3
    assert stats.recent_dep_failure_streak == 2
    assert stats.hours_since_last_dep_failure == 6.0
    assert stats.previously_failing_packages == frozenset({"old-pkg", "pino", "undici"})
