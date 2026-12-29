"""The whole check on data in memory (pure): scores, gains, verdicts and breakdowns."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

import numpy as np
import pandas as pd

from ..labels.rules import STREAK_MIN
from .planted import plant, reach_signal, smallest_gain
from .settings import GateSettings
from .stack import MODELS, V4, score_models
from .stats import RepoData, branch_clusters, gain, mean_interval, measure
from .units import check_training_only, weighted_sets

GO, NO_GO, INCONCLUSIVE = "GO", "NO-GO", "INCONCLUSIVE"
TOO_LITTLE = "TOO LITTLE DATA"
# The two models that get a verdict, and what each must beat.
CANDIDATES = {"ig_": "v4_ig", "ig_ + igh_": "v4_ig_igh"}
RIVALS = (V4, "v4_px")
_METRICS = ("pr_auc", "roc_auc")
_FOR_VERDICT = (*RIVALS, *CANDIDATES.values())
# This label rule calls a commit failing because the job had failed several times before. The
# features built from past results (igh_) partly repeat that rule, so a win could be circular.
CIRCULAR_RULE = "persistent_failure_streak"
_OPTIONAL = ("branch_group", "failing_test_changed", "reach_failed", "reach_average")
BANDS: tuple[int | None, ...] = (1, 2, 3, None)
BAND_NAMES = ("within_1", "within_2", "within_3", "any_distance")


def _repo_data(
    scored: pd.DataFrame,
    population: Mapping[str, tuple[int, int]],
    minimum: int,
    by_branch: bool,
    failing_share: Mapping[str, float] | None = None,
) -> dict[str, RepoData]:
    """Scored sets per repo. `failing_share` lowers the failure rate to that of a group."""
    out: dict[str, RepoData] = {}
    for repo, rows in scored.groupby("repo"):
        n_fail, n_pass = population[str(repo)]
        if int(rows["failing"].sum()) < minimum or not n_fail or not n_pass:
            continue
        expected = n_fail * (failing_share[str(repo)] if failing_share else 1.0)
        cluster = rows["set_id"].to_numpy()
        if by_branch:
            cluster = branch_clusters(
                cluster, rows["failing"].to_numpy(bool), list(rows["branch_group"])
            )
            if len(np.unique(cluster)) < minimum:
                continue  # nothing to draw from: the interval would collapse to a point
        out[str(repo)] = RepoData(
            failing=rows["failing"].to_numpy(bool),
            weight=rows["weight"].to_numpy(float),
            scores={m: rows[f"score_{m}"].to_numpy(float) for m in MODELS if f"score_{m}" in rows},
            cluster=cluster,
            failure_rate=expected / (expected + n_pass),
        )
    return out


def _score(sample: pd.DataFrame, settings: GateSettings, models: Sequence[str]) -> pd.DataFrame:
    """The sets whose commits all lie in scored folds, with a `score_<model>` column per model."""
    sample = weighted_sets(sample)
    scores = score_models(sample, settings, models).add_prefix("score_")
    joined = pd.concat([sample, scores], axis=1)
    # Passing commits in a warm-up fold are dropped, and the rest of their set is weighed again.
    return weighted_sets(joined[joined[f"score_{V4}"].notna()].drop(columns="weight"))


def _numbers(
    data: Mapping[str, RepoData], settings: GateSettings, models: Sequence[str] = tuple(MODELS)
) -> dict[str, Any]:
    """Metrics of every model and the gains of every model over v4 and over v4 + px_."""
    metrics = measure(data, models, settings.bootstrap_draws, settings.seed)
    gains = {
        model: {
            against: {
                name: gain(metrics, model, against, name, settings.confidence) for name in _METRICS
            }
            for against in RIVALS
            if against != model
        }
        for model in models
        if model != V4
    }
    return {
        "failing_commits": int(sum(r.failing.sum() for r in data.values())),
        "passing_commits": int(sum((~r.failing).sum() for r in data.values())),
        "repos": sorted(data),
        "models": metrics.point,
        "gains": gains,
    }


def decide(numbers: Mapping[str, Any] | None, settings: GateSettings) -> dict[str, str]:
    """The verdict per feature set (the rule is explained in config/test_graph.yaml).

    NO-GO is looked at first: a gain that is certain, but certainly too small, is not a GO.
    """
    out: dict[str, str] = {}
    for name, model in CANDIDATES.items():
        if numbers is None or numbers["failing_commits"] < settings.min_failing:
            out[name] = TOO_LITTLE
            continue
        against = [numbers["gains"][model][rival] for rival in RIVALS]
        if any(g["roc_auc"]["high"] < settings.min_useful_roc_gain for g in against):
            out[name] = NO_GO
        elif all(g["roc_auc"]["low"] > 0 and g["pr_auc"]["gain"] > 0 for g in against):
            out[name] = GO
        else:
            out[name] = INCONCLUSIVE
    return out


def verdict_for(
    sample: pd.DataFrame,
    population: Mapping[str, tuple[int, int]],
    settings: GateSettings,
    by_branch: bool = False,
    models: Sequence[str] = tuple(MODELS),
) -> tuple[pd.DataFrame, dict[str, Any] | None, dict[str, str]]:
    """Scored commits, their numbers and the verdicts. The one path every verdict goes through."""
    scored = _score(sample, settings, models)
    data = _repo_data(scored, population, settings.min_failing_per_repo, by_branch)
    numbers = _numbers(data, settings, models) if data else None
    return scored, numbers, decide(numbers, settings)


def detectable_gains(
    sample: pd.DataFrame, population: Mapping[str, tuple[int, int]], settings: GateSettings
) -> dict[str, dict[str, Any] | None]:
    """Per feature set, the gain over v4 that this sample turns into a GO with the wanted power.

    `or_less` means that even the smallest planted effect was found that often. None means that no
    planted effect was large enough.
    """
    sample = weighted_sets(sample)
    signal = reach_signal(sample)
    if signal is None:
        return dict.fromkeys(CANDIDATES)
    fast = replace(settings, bootstrap_draws=settings.planted_draws)
    rng = np.random.default_rng([settings.seed, 1])
    rates: dict[str, list[float]] = {name: [] for name in CANDIDATES}
    gains: dict[str, dict[str, list[float]]] = {n: {m: [] for m in _METRICS} for n in CANDIDATES}
    for effect in settings.planted_effects:
        go = dict.fromkeys(CANDIDATES, 0)
        total = {name: dict.fromkeys(_METRICS, 0.0) for name in CANDIDATES}
        for _ in range(settings.planted_repeats):
            planted = plant(sample, signal, effect, rng)
            _, numbers, verdicts = verdict_for(planted, population, fast, models=_FOR_VERDICT)
            assert numbers is not None  # the same commits as in the main verdict
            for name, model in CANDIDATES.items():
                go[name] += verdicts[name] == GO
                for metric in _METRICS:
                    total[name][metric] += numbers["gains"][model][V4][metric]["gain"]
        for name in CANDIDATES:
            rates[name].append(go[name] / settings.planted_repeats)
            for metric in _METRICS:
                gains[name][metric].append(total[name][metric] / settings.planted_repeats)
        if all(max(r) >= settings.power for r in rates.values()):
            break
    out: dict[str, dict[str, Any] | None] = {}
    for name in CANDIDATES:
        found = {m: smallest_gain(gains[name][m], rates[name], settings.power) for m in _METRICS}
        roc, pr = found["roc_auc"], found["pr_auc"]
        out[name] = {"roc_auc": roc[0], "pr_auc": pr[0], "or_less": roc[1]} if roc and pr else None
    return out


def _after_streak(sample: pd.DataFrame) -> pd.Series:  # type: ignore[type-arg]
    """Commits whose job had already failed several times in a row, failing and passing alike.

    Dropping only the failures of the circular rule would be a trap: passing commits with a bad
    past would stay, and "bad past" would then look like a sign of passing.
    """
    streak = sample["failures_before"].astype(float) >= STREAK_MIN
    return streak | (sample["rule_name"] == CIRCULAR_RULE)


def _verdict_without(
    sample: pd.DataFrame,
    dropped: pd.Series,  # type: ignore[type-arg]
    population: Mapping[str, tuple[int, int]],
    settings: GateSettings,
) -> dict[str, Any]:
    """The verdict without the commits marked in `dropped` (and sets left with one side only)."""
    kept = sample[~dropped]
    before = sample.groupby(["repo", "failing"]).size()
    after = kept.groupby(["repo", "failing"]).size()

    def left(repo: str, failing: bool, count: int) -> int:
        key = (repo, failing)
        return round(count * after.get(key, 0) / before.get(key, 1))

    # The dropped commits no longer count in the true failure rate either.
    rest = {
        repo: (left(repo, True, n_fail), left(repo, False, n_pass))
        for repo, (n_fail, n_pass) in population.items()
    }
    _, numbers, verdicts = verdict_for(kept, rest, settings, models=_FOR_VERDICT)
    return {
        "failing_commits": numbers["failing_commits"] if numbers else 0,
        "verdicts": verdicts,
    }


def _groups(
    scored: pd.DataFrame,
    population: Mapping[str, tuple[int, int]],
    settings: GateSettings,
    column: str,
) -> dict[str, Any]:
    """The same numbers for failing commits with one value of `column` only. No verdict."""
    out: dict[str, Any] = {}
    cases = scored[scored["failing"]]
    per_repo = cases.groupby("repo").size()
    for value in sorted(cases[column].dropna().astype(str).unique()):
        members = cases[cases[column].astype(str) == value]
        part = scored[scored["set_id"].isin(members["set_id"])]
        share = (members.groupby("repo").size() / per_repo).fillna(0.0)
        data = _repo_data(
            part,
            population,
            settings.min_failing_per_repo,
            by_branch=False,
            failing_share={str(r): float(s) for r, s in share.items()},
        )
        used = int(sum(r.failing.sum() for r in data.values()))
        entry: dict[str, Any] = {"failing_commits": len(members), "failing_commits_used": used}
        if used >= settings.min_failing_per_group:
            entry.update({k: v for k, v in _numbers(data, settings).items() if k != "repos"})
        out[value] = entry
    return out


def _per_repo(
    scored: pd.DataFrame, population: Mapping[str, tuple[int, int]], settings: GateSettings
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    data = _repo_data(scored, population, settings.min_failing_per_repo, by_branch=False)
    in_sample = scored[scored["failing"]].groupby("repo").size()
    for repo in sorted(population):
        n_fail, n_pass = population[repo]
        entry: dict[str, Any] = {
            "failing_commits": int(in_sample.get(repo, 0)),
            "failure_rate": n_fail / (n_fail + n_pass) if n_fail + n_pass else None,
        }
        if repo in data:
            entry.update(
                {k: v for k, v in _numbers({repo: data[repo]}, settings).items() if k != "repos"}
            )
        out[repo] = entry
    return out


def reach_bands(distances: Mapping[str, int], tests: Sequence[str]) -> dict[str, float] | None:
    """Share of `tests` connected within 1, 2, 3 and any number of steps."""
    if not tests:
        return None
    steps = [distances.get(t) for t in tests]
    return {
        name: sum(1 for d in steps if d is not None and (band is None or d <= band)) / len(tests)
        for name, band in zip(BAND_NAMES, BANDS, strict=True)
    }


def reach_diagnostic(sample: pd.DataFrame, settings: GateSettings) -> dict[str, Any]:
    """Are failing test files closer to the change than the average unchanged test file?

    Uses the `reach_failed` and `reach_average` dicts of failing commits, both from the same
    commit and both without test files the commit changed itself. Not part of the verdict.
    """
    rows = sample[sample["failing"].astype(bool)]
    known = [
        (f, a)
        for f, a in zip(rows["reach_failed"], rows["reach_average"], strict=True)
        if isinstance(f, dict) and isinstance(a, dict)
    ]
    out: dict[str, Any] = {"commits": len(known), "bands": {}}
    if not known:
        return out
    for name in BAND_NAMES:
        difference = [f[name] - a[name] for f, a in known]
        out["bands"][name] = {
            "failing_test_files": float(np.mean([f[name] for f, _ in known])),
            "average_unchanged_test_file": float(np.mean([a[name] for _, a in known])),
            "difference": mean_interval(
                difference, settings.confidence, settings.bootstrap_draws, settings.seed
            ),
        }
    return out


def analyse(
    sample: pd.DataFrame,
    population: Mapping[str, tuple[int, int]],
    boundary: pd.Timestamp,
    settings: GateSettings,
) -> dict[str, Any]:
    """Everything the report shows, from matched commits that have their features.

    `sample` is `units.match_controls` output plus the feature columns, for commits with an import
    map. The columns in `_OPTIONAL` may be absent.
    """
    check_training_only(sample["time"], boundary)
    sample = sample.copy()
    for column in _OPTIONAL:
        if column not in sample:
            sample[column] = None
    scored, numbers, verdicts = verdict_for(sample, population, settings)
    _, _, by_branch = verdict_for(sample, population, settings, True, _FOR_VERDICT)
    enough = any(v != TOO_LITTLE for v in verdicts.values())
    detectable = detectable_gains(sample, population, settings) if enough else {}
    return {
        "verdicts": {
            name: {"verdict": v, "smallest_detectable": detectable.get(name)}
            for name, v in verdicts.items()
        },
        "numbers": numbers,
        "same_branch_together": by_branch,
        "without_repo": {
            str(repo): _verdict_without(sample, sample["repo"] == repo, population, settings)
            for repo in sorted(sample["repo"].unique())
        },
        "without_streaks": _verdict_without(sample, _after_streak(sample), population, settings),
        "per_repo": _per_repo(scored, population, settings),
        "groups": {
            column: _groups(scored, population, settings, column)
            for column in ("kind", "rule_name", "label_confidence", "failing_test_changed")
        },
        "reach": reach_diagnostic(sample, settings),
    }
