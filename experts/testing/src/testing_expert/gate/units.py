"""From job rows to matched commits (pure): one failing commit with similar passing commits.

A commit is one (repo, head sha). It is **failing** when at least one of its labelled job attempts
is labelled genuine or flaky, and **passing** when all of them passed. It counts once, in one job
series, however many matrix jobs, runs and re-runs it has:

- a failing commit is described in the series it failed in (the one most passing commits also ran,
  when it failed in several); a passing commit in the series of the failing commit it is matched to.
- its v4 score is the average log-odds over the matrix jobs of its earliest labelled run attempt in
  that series. The same rule holds for both sides and never looks at which job failed.
"""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .settings import GateSettings

# One row per labelled job attempt. `v4_score` is the out-of-fold score (missing = never scored);
# `failures_before` counts how often the job had failed in a row just before this run.
ROW_COLUMNS = (
    "repo", "sha", "series", "created_at", "run_id", "attempt", "job_id", "label",
    "label_confidence", "rule_name", "v4_score", "changed_files", "event", "branch",
    "failures_before",
)  # fmt: skip
PASS, GENUINE, FLAKY = "pass", "genuine_fail", "flaky_fail"
_EPS = 1e-6
_DAY = 86_400.0


class PeriodError(ValueError):
    """A row from the calibration or test period reached the check."""


def epoch_days(times: pd.Series) -> np.ndarray:  # type: ignore[type-arg]
    """Timezone-aware times as days since 1970."""
    return np.asarray((times - pd.Timestamp(0, tz="UTC")).dt.total_seconds() / _DAY, dtype=float)


def check_training_only(times: pd.Series, boundary: pd.Timestamp) -> None:  # type: ignore[type-arg]
    """Raise when any time lies after `boundary`, the end of the training period, or is unknown."""
    if pd.isna(boundary):
        raise PeriodError("the end of the training period is unknown")
    late = int((~(times <= boundary)).sum())
    if late:
        raise PeriodError(
            f"{late} of {len(times)} rows are not from the training period (it ends {boundary}); "
            "the check never reads the calibration or test period"
        )


@dataclass(frozen=True)
class Commits:
    """The commits that can be sampled. `controls` has one row per passing commit and series."""

    cases: pd.DataFrame
    controls: pd.DataFrame
    # Per repo: (failing commits, passing commits), the source of the true failure rate.
    population: dict[str, tuple[int, int]]
    counts: dict[str, int] = field(default_factory=dict)


def _first_attempts(rows: pd.DataFrame) -> pd.DataFrame:
    """One row per commit and series, from the matrix jobs of its earliest labelled attempt."""
    keys = ["repo", "sha", "series"]
    ordered = rows.sort_values(["created_at", "run_id", "attempt", "job_id"], kind="stable")
    first = ordered.groupby(keys, sort=False)[["run_id", "attempt"]].transform("first")
    legs = ordered[
        (ordered["run_id"] == first["run_id"]) & (ordered["attempt"] == first["attempt"])
    ]
    p = legs["v4_score"].clip(_EPS, 1 - _EPS)
    legs = legs.assign(v4_logit=np.log(p / (1 - p)))
    # DEFAULT: average, not maximum, over the matrix jobs: a maximum grows with the number of
    # labelled jobs, and a failing commit can have fewer of those (unclear ones are not labelled).
    return legs.groupby(keys, sort=False, as_index=False).agg(
        time=("created_at", "first"),
        run_id=("run_id", "first"),
        attempt=("attempt", "first"),
        job_id=("job_id", "first"),
        v4_logit=("v4_logit", "mean"),
        changed_files=("changed_files", "first"),
        event=("event", "first"),
        branch=("branch", "first"),
        failures_before=("failures_before", "max"),
    )


def collapse(
    rows: pd.DataFrame, boundary: pd.Timestamp, unclear: Set[tuple[str, str]] = frozenset()
) -> Commits:
    """One row per commit from job rows of the training period.

    `unclear` lists (repo, sha) of commits with a failed test job that got no usable label. They
    are not known to have passed, so they are never used as passing commits.
    """
    check_training_only(rows["created_at"], boundary)
    counts = {"job_rows": len(rows)}
    rows = rows[rows["v4_score"].notna()]
    counts["job_rows_with_v4_score"] = len(rows)
    commit = pd.MultiIndex.from_frame(rows[["repo", "sha"]])
    failed = rows["label"] != PASS
    failing_ids = commit[failed].unique()
    is_failing = commit.isin(failing_ids)
    is_unclear = commit.isin(list(unclear)) if unclear else np.zeros(len(rows), bool)
    counts["passing_commits_left_out_as_unclear"] = len(commit[~is_failing & is_unclear].unique())

    first = _first_attempts(rows)
    ids = pd.MultiIndex.from_frame(first[["repo", "sha"]])
    unclear_first = ids.isin(list(unclear)) if unclear else np.zeros(len(first), bool)
    controls = first[~ids.isin(failing_ids) & ~unclear_first].reset_index(drop=True)

    ran = controls.groupby(["repo", "series"]).size().rename("ran").reset_index()
    fails = rows[failed].sort_values(["created_at", "attempt", "job_id"], kind="stable")
    options = fails[["repo", "sha", "series"]].drop_duplicates()
    options = options.merge(ran, on=["repo", "series"], how="left").fillna({"ran": 0})
    options = options.sort_values(["ran", "series"], ascending=[False, True], kind="stable")
    chosen = options.drop_duplicates(["repo", "sha"])[["repo", "sha", "series"]]
    # DEFAULT: genuine wins when matrix jobs of the series were labelled differently.
    fails = fails.merge(chosen, on=["repo", "sha", "series"])
    fails = fails.assign(_flaky=(fails["label"] != GENUINE).astype(int))
    described = (
        fails.sort_values("_flaky", kind="stable")
        .groupby(["repo", "sha"], sort=False, as_index=False)
        .agg(
            kind=("label", "first"),
            rule_name=("rule_name", "first"),
            label_confidence=("label_confidence", "first"),
            failing_jobs=("job_id", lambda s: tuple(int(j) for j in s)),
        )
    )
    cases = first.merge(chosen, on=["repo", "sha", "series"]).merge(described, on=["repo", "sha"])

    n_fail = cases.groupby("repo").size()
    n_pass = controls.drop_duplicates(["repo", "sha"]).groupby("repo").size()
    population = {
        str(r): (int(n_fail.get(r, 0)), int(n_pass.get(r, 0)))
        for r in sorted({*n_fail.index, *n_pass.index})
    }
    counts["failing_commits"] = len(cases)
    counts["passing_commits"] = int(n_pass.sum())
    return Commits(cases.reset_index(drop=True), controls, population, counts)


def _event(rows: pd.DataFrame) -> pd.Series:  # type: ignore[type-arg]
    return rows["event"].fillna("unknown")


def _match_repo(
    cases: pd.DataFrame, controls: pd.DataFrame, settings: GateSettings, rng: np.random.Generator
) -> list[tuple[int, int]]:
    """(case position, control position) pairs; a passing commit is used at most once."""
    # DEFAULT: the event must be equal too. A pull request run tests other commits than a push to
    # the main branch, fails at another rate, and its commits are less often still in the clone.
    ordered = controls.assign(event=_event(controls)).sort_values("time", kind="stable")
    by_series = {
        key: (epoch_days(g["time"]), np.log1p(g["changed_files"].to_numpy(float)), g.index)
        for key, g in ordered.groupby(["series", "event"], sort=False)
    }
    shas = controls["sha"].to_numpy()
    used: set[str] = set()
    pairs: list[tuple[int, int]] = []
    max_gap = np.log(settings.max_files_ratio) + 1e-9
    open_cases = list(rng.permutation(len(cases)))
    series = list(zip(cases["series"], _event(cases), strict=True))
    times = epoch_days(cases["time"])
    files = np.log1p(cases["changed_files"].to_numpy(float))
    # One control per case and round, so early cases cannot take every good control.
    for _ in range(settings.passing_per_failing):
        still_open = []
        for i in open_cases:
            if series[i] not in by_series:
                continue
            c_time, c_files, c_index = by_series[series[i]]
            days = np.abs(c_time - times[i])
            gap = np.abs(c_files - files[i])
            cost = days / settings.max_days + gap / max(max_gap, 1e-9)
            cost[(days > settings.max_days) | (gap > max_gap)] = np.inf
            for j in np.argsort(cost, kind="stable"):
                if not np.isfinite(cost[j]):
                    break
                position = int(c_index[j])
                if shas[position] not in used:
                    used.add(shas[position])
                    pairs.append((int(i), position))
                    still_open.append(i)
                    break
        open_cases = still_open
    return pairs


def match_controls(commits: Commits, settings: GateSettings) -> tuple[pd.DataFrame, dict[str, int]]:
    """Failing commits, each with up to `passing_per_failing` similar passing commits.

    Similar means same repo, job series and event type, close in time and in number of changed
    files. Every commit is in one matched set only (`set_id`). Failing commits without a match are
    left out.
    """
    parts: list[pd.DataFrame] = []
    counts = {"failing_not_sampled": 0, "failing_without_match": 0}
    next_id = 0
    for repo in sorted(commits.cases["repo"].unique()):
        # DEFAULT: one random stream per repo, so adding a repo does not change the others.
        rng = np.random.default_rng([settings.seed, *str(repo).encode()])
        cases = commits.cases[commits.cases["repo"] == repo].reset_index(drop=True)
        controls = commits.controls[commits.controls["repo"] == repo].reset_index(drop=True)
        if len(cases) > settings.max_failing_per_repo:
            counts["failing_not_sampled"] += len(cases) - settings.max_failing_per_repo
            keep = rng.choice(len(cases), settings.max_failing_per_repo, replace=False)
            cases = cases.iloc[np.sort(keep)].reset_index(drop=True)
        pairs = _match_repo(cases, controls, settings, rng)
        matched = sorted({i for i, _ in pairs})
        counts["failing_without_match"] += len(cases) - len(matched)
        if not matched:
            continue
        ids = {i: next_id + n for n, i in enumerate(matched)}
        next_id += len(matched)
        parts.append(cases.iloc[matched].assign(set_id=[ids[i] for i in matched], failing=True))
        parts.append(
            controls.iloc[[j for _, j in pairs]].assign(
                set_id=[ids[i] for i, _ in pairs], failing=False
            )
        )
    if not parts:
        empty = commits.cases.iloc[:0].assign(set_id=0, failing=True)
        return empty, counts
    return pd.concat(parts, ignore_index=True), counts


def weighted_sets(sample: pd.DataFrame) -> pd.DataFrame:
    """Keep the sets with a failing and a passing commit left, and weigh them.

    The failing commit weighs 1 and its passing commits share 1, so a set with few passing commits
    (for example a very large change) cannot make "large change" look like a sign of failure.
    """
    if sample.empty:
        return sample.assign(weight=pd.Series(dtype=float))
    failing = sample["failing"].astype(bool)
    n_fail = failing.groupby(sample["set_id"]).transform("sum")
    n_pass = (~failing).groupby(sample["set_id"]).transform("sum")
    kept = sample[(n_fail == 1) & (n_pass > 0)]
    weight = np.where(kept["failing"], 1.0, 1.0 / n_pass[kept.index])
    return kept.assign(weight=weight).reset_index(drop=True)
