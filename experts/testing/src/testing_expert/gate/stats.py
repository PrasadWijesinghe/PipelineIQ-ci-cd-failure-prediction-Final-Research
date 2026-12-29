"""Pure statistics: PR-AUC and ROC-AUC at the true failure rate, and their bootstrap intervals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class RepoData:
    """The scored commits of one repo. `cluster` says which commits are resampled together."""

    failing: np.ndarray
    weight: np.ndarray
    scores: Mapping[str, np.ndarray]
    cluster: np.ndarray
    failure_rate: float


def pr_and_roc(
    failing: np.ndarray, weight: np.ndarray, score: np.ndarray, rate: float, times: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """PR-AUC and ROC-AUC, one value per row of `times` (how often each commit was drawn).

    Failing commits together weigh `rate` and passing ones `1 - rate`, so precision is the one to
    expect at the true failure rate, not in the sample. Commits with equal scores share one step.
    """
    order = np.argsort(-score, kind="stable")
    sorted_score = score[order]
    drawn = times[:, order] * weight[order]
    is_fail = failing[order].astype(bool)
    fails = np.where(is_fail, drawn, 0.0)
    passes = np.where(is_fail, 0.0, drawn)
    total_fail = fails.sum(axis=1, keepdims=True)
    total_pass = passes.sum(axis=1, keepdims=True)
    with np.errstate(divide="ignore", invalid="ignore"):
        fails, passes = fails / total_fail, passes / total_pass
        last = np.append(sorted_score[1:] != sorted_score[:-1], True)
        found = np.cumsum(fails, axis=1)[:, last]
        wrong = np.cumsum(passes, axis=1)[:, last]
        gained = np.diff(found, axis=1, prepend=0.0)
        flagged = rate * found + (1 - rate) * wrong
        precision = np.where(flagged > 0, rate * found / flagged, 0.0)
        pr = (gained * precision).sum(axis=1)
        roc = (np.diff(wrong, axis=1, prepend=0.0) * (found - gained / 2)).sum(axis=1)
    undefined = (total_fail[:, 0] == 0) | (total_pass[:, 0] == 0)
    pr[undefined] = np.nan
    roc[undefined] = np.nan
    return pr, roc


def branch_clusters(
    sets: np.ndarray, failing: np.ndarray, branches: Sequence[object]
) -> np.ndarray:
    """Cluster ids that join the matched sets whose failing commits lie on the same branch.

    `branches` holds a text for a commit on a feature branch and anything else for the others.
    # DEFAULT: passing commits do not join sets. Each set has several, so nearly all sets of a repo
    would end up linked to each other through them.
    """
    owner = {
        s: b for s, f, b in zip(sets, failing, branches, strict=True) if f and isinstance(b, str)
    }
    return np.array([owner.get(s, f"set {s}") for s in sets], dtype=str)


def _draws(cluster: np.ndarray, n: int, rng: np.random.Generator) -> np.ndarray:
    """How often each commit is drawn when whole clusters are drawn with replacement."""
    ids, position = np.unique(cluster, return_inverse=True)
    counts = rng.multinomial(len(ids), np.full(len(ids), 1 / len(ids)), size=n)
    return np.asarray(counts[:, position], dtype=float)


@dataclass(frozen=True)
class Metrics:
    """PR-AUC and ROC-AUC per model: the value in the sample and one value per bootstrap draw."""

    point: dict[str, dict[str, float]]
    draws: dict[str, dict[str, np.ndarray]]


def measure(repos: Mapping[str, RepoData], models: Sequence[str], n: int, seed: int) -> Metrics:
    """Metrics inside each repo, averaged over repos by their number of failing commits.

    Scores of different repos are never ranked against each other. Commits are drawn within each
    repo (stratified), and all models see the same draws.
    """
    rng = np.random.default_rng(seed)
    point = {m: {"pr_auc": 0.0, "roc_auc": 0.0} for m in models}
    draws = {m: {"pr_auc": np.zeros(n), "roc_auc": np.zeros(n)} for m in models}
    total = sum(int(r.failing.sum()) for r in repos.values())
    for repo in repos.values():
        share = int(repo.failing.sum()) / total
        times = np.vstack([np.ones(len(repo.failing)), _draws(repo.cluster, n, rng)])
        for m in models:
            values = pr_and_roc(repo.failing, repo.weight, repo.scores[m], repo.failure_rate, times)
            for name, v in zip(("pr_auc", "roc_auc"), values, strict=True):
                point[m][name] += share * float(v[0])
                draws[m][name] += share * v[1:]
    return Metrics(point, draws)


def gain(
    metrics: Metrics, model: str, against: str, metric: str, confidence: float
) -> dict[str, float]:
    """Difference of two models with its interval."""
    d = metrics.draws[model][metric] - metrics.draws[against][metric]
    d = d[~np.isnan(d)]
    tail = (1 - confidence) / 2
    low, high = np.quantile(d, [tail, 1 - tail]) if len(d) else (np.nan, np.nan)
    return {
        "gain": metrics.point[model][metric] - metrics.point[against][metric],
        "low": float(low),
        "high": float(high),
    }


def mean_interval(values: Sequence[float], confidence: float, n: int, seed: int) -> dict[str, Any]:
    """Mean over commits with a bootstrap interval; empty input gives no numbers."""
    x = np.asarray(values, dtype=float)
    if not len(x):
        return {"mean": None, "low": None, "high": None}
    drawn = x[np.random.default_rng(seed).integers(0, len(x), (n, len(x)))].mean(axis=1)
    tail = (1 - confidence) / 2
    low, high = np.quantile(drawn, [tail, 1 - tail])
    return {"mean": float(x.mean()), "low": float(low), "high": float(high)}
