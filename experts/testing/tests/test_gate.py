"""The go or no-go check (P4.25) on synthetic commits whose cause of failure is known."""

from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml
from sklearn.metrics import average_precision_score, roc_auc_score
from testing_expert.gate import __main__ as cli
from testing_expert.gate import collect
from testing_expert.gate.analyse import (
    GO,
    INCONCLUSIVE,
    NO_GO,
    TOO_LITTLE,
    analyse,
    decide,
    detectable_gains,
    reach_bands,
    verdict_for,
)
from testing_expert.gate.planted import plant, reach_signal, smallest_gain
from testing_expert.gate.report import render
from testing_expert.gate.settings import GateSettings, load_gate_settings
from testing_expert.gate.stack import MODELS, score_models
from testing_expert.gate.stats import branch_clusters, pr_and_roc
from testing_expert.gate.units import (
    PeriodError,
    collapse,
    match_controls,
    weighted_sets,
)
from testing_expert.gate.v4_scores import v4_out_of_fold
from testing_expert.graph.settings import find_config_file

IG, BOTH = "ig_", "ig_ + igh_"

# --- synthetic commits with a known cause of failure
START = pd.Timestamp("2026-01-01", tz="UTC")
DAYS = 300
BOUNDARY = START + pd.Timedelta(days=DAYS + 1)

Cause = Callable[[pd.DataFrame], "pd.Series[float] | float"]


def commits_frame(
    seed: int,
    repos: int = 4,
    commits: int = 700,
    failure_rate: float = 0.08,
    cause: Cause = lambda c: 0.0,
) -> pd.DataFrame:
    """One row per commit with its features and outcome. `cause` returns extra log-odds.

    The v4 score is informative in every world. `ig_share` and `px_share` are correlated, as in
    real repositories; each repo has its own level and its own failure rate.
    """
    rng = np.random.default_rng(seed)
    parts = []
    for r in range(repos):
        n = commits
        folder = rng.standard_normal(n)
        reach = 0.6 * folder + 0.8 * rng.standard_normal(n)
        v4 = rng.standard_normal(n)
        c = pd.DataFrame(
            {
                "repo": f"o/r{r}",
                "sha": [f"{r}-{i}" for i in range(n)],
                "time": START + pd.to_timedelta(np.sort(rng.uniform(0, DAYS, n)), unit="D"),
                "changed_files": rng.integers(1, 12, n),
                "repo_no": r,
                "v4": v4,
                "reach": reach,
                "folder": folder,
                "old_failures": rng.standard_normal(n),
                "ig_unresolved_share": 0.01 * r + 1e-4 * rng.standard_normal(n),
                "ig_map_missing": 0,
                "failures_before": 0,
                "px_folder_test_share": 0.2 * r + 0.1 * folder,
            }
        )
        level = np.log(failure_rate / (1 - failure_rate)) + 0.5 * (r - (repos - 1) / 2)
        logit = level + 0.7 * v4 + np.asarray(cause(c))
        c["failed"] = rng.random(n) < 1 / (1 + np.exp(-logit))
        c["ig_test_share"] = 0.2 * r + 0.1 * reach
        c["igh_max_fail_rate"] = np.where(rng.random(n) < 0.3, np.nan, c["old_failures"])
        parts.append(c)
    return pd.concat(parts, ignore_index=True)


def job_rows(commits: pd.DataFrame, jobs: int | pd.Series = 3) -> pd.DataFrame:
    """`jobs` matrix jobs per commit in one series, all with the outcome of the commit."""
    times = jobs if isinstance(jobs, pd.Series) else pd.Series(jobs, index=commits.index)
    rows = commits.loc[commits.index.repeat(times)].reset_index(names="commit_no")
    rows["job_id"] = np.arange(len(rows)) + 1
    failed = rows["failed"]
    return pd.DataFrame(
        {
            "repo": rows["repo"],
            "sha": rows["sha"],
            "series": "ci.yml\x1ftest",
            "created_at": rows["time"],
            "run_id": rows["commit_no"],
            "attempt": 1,
            "job_id": rows["job_id"],
            "label": np.where(
                failed, np.where(rows["commit_no"] % 3 == 0, "flaky_fail", "genuine_fail"), "pass"
            ),
            "label_confidence": np.where(rows["commit_no"] % 2 == 0, "high", "low"),
            "rule_name": np.where(failed, "fix_commit_touches_file", "first_attempt_pass"),
            "v4_score": 1 / (1 + np.exp(-(rows["v4"] - 1))),
            "changed_files": rows["changed_files"],
            "event": "push",
            "branch": "main",
            "failures_before": rows["failures_before"],
        }
    )


@pytest.fixture(scope="module")
def settings() -> GateSettings:
    # The configured rule, with fewer passing commits, draws and planted effects for speed.
    return dataclasses.replace(
        load_gate_settings(),
        passing_per_failing=6,
        bootstrap_draws=400,
        planted_effects=(0.8,),
        planted_repeats=2,
        planted_draws=50,
    )


def sample_of(
    commits: pd.DataFrame, settings: GateSettings, jobs: int | pd.Series = 2
) -> tuple[pd.DataFrame, dict[str, tuple[int, int]]]:
    """The pipeline up to the features, which are looked up instead of computed."""
    found = collapse(job_rows(commits, jobs), BOUNDARY)
    sample, _ = match_controls(found, settings)
    names = [c for c in commits.columns if c.startswith(("ig_", "igh_", "px_"))]
    return sample.merge(commits[["repo", "sha", *names]], on=["repo", "sha"]), found.population


def run(commits: pd.DataFrame, settings: GateSettings, jobs: int | pd.Series = 2) -> dict[str, Any]:
    sample, population = sample_of(commits, settings, jobs)
    return analyse(sample, population, BOUNDARY, settings)


def verdicts(result: dict[str, Any]) -> dict[str, str]:
    return {k: v["verdict"] for k, v in result["verdicts"].items()}


def by_reach(c: pd.DataFrame) -> pd.Series:
    return 1.2 * c["reach"]


# --- verdicts --------------------------------------------------------------------------------


def test_planted_reach_signal_is_a_go(settings: GateSettings) -> None:
    result = run(commits_frame(1, cause=by_reach), settings)
    assert verdicts(result) == {IG: GO, BOTH: GO}
    # Not carried by one repo, and not by commits of one branch.
    assert all(r["verdicts"][IG] == GO for r in result["without_repo"].values())
    assert result["same_branch_together"][IG] == GO
    gains = result["numbers"]["gains"]["v4_ig"]
    for rival in ("v4", "v4_px"):
        assert 0 < gains[rival]["pr_auc"]["low"] < gains[rival]["pr_auc"]["gain"]
        assert gains[rival]["roc_auc"]["low"] > 0


def test_signal_in_past_results_only_is_a_go_for_the_combined_set(settings: GateSettings) -> None:
    result = run(commits_frame(2, cause=lambda c: 1.2 * c["old_failures"]), settings)
    assert verdicts(result)[BOTH] == GO and verdicts(result)[IG] != GO


def test_no_signal_is_a_no_go_and_false_go_rate_fits_the_interval(settings: GateSettings) -> None:
    fast = dataclasses.replace(settings, bootstrap_draws=200)
    seeds = 40
    false_go = false_wins = ruled_out = 0
    for seed in range(seeds):
        sample, population = sample_of(commits_frame(100 + seed, commits=600), fast)
        _, numbers, verdict = verdict_for(sample, population, fast)
        assert numbers is not None
        assert TOO_LITTLE not in verdict.values()
        false_go += any(v == GO for v in verdict.values())
        ruled_out += verdict[IG] == NO_GO
        false_wins += numbers["gains"]["v4_ig"]["v4"]["roc_auc"]["low"] > 0
    # A 95% interval lies above zero by chance in 2.5% of samples: one of 40. More than 4 of 40
    # would have a probability below 1%.
    assert false_go <= 1
    assert ruled_out >= 0.8 * seeds
    assert false_wins <= 4


def test_signal_shared_only_by_the_jobs_of_one_commit_is_a_no_go(settings: GateSettings) -> None:
    commits = commits_frame(3)
    jobs = pd.Series(2, index=commits.index)
    # In each repo one failing commit has 400 jobs and an extreme reach; nothing else is related.
    for _, rows in commits[commits["failed"]].groupby("repo"):
        big = rows.index[len(rows) * 3 // 4]
        jobs[big] = 400
        commits.loc[big, "ig_test_share"] += 5.0
    rows = job_rows(commits, jobs).merge(commits[["sha", "ig_test_share", "repo_no"]], on="sha")
    within_repo = rows["ig_test_share"] - 0.2 * rows["repo_no"]
    assert roc_auc_score(rows["label"] != "pass", within_repo) > 0.7  # counting jobs is fooled
    assert verdicts(run(commits, settings, jobs)) == {IG: NO_GO, BOTH: NO_GO}


def test_number_of_jobs_of_a_commit_changes_nothing(settings: GateSettings) -> None:
    commits = commits_frame(4, commits=500, cause=by_reach)
    once = run(commits, settings, jobs=1)["numbers"]
    many = run(commits, settings, jobs=7)["numbers"]
    assert many["failing_commits"] == once["failing_commits"]
    assert many["gains"]["v4_ig"]["v4"]["pr_auc"] == pytest.approx(
        once["gains"]["v4_ig"]["v4"]["pr_auc"]
    )


def test_signal_that_only_identifies_the_repo_is_a_no_go(settings: GateSettings) -> None:
    commits = commits_frame(5, cause=lambda c: 1.0 * c["repo_no"] - 1.5)
    commits["ig_test_share"] = 0.3 * commits["repo_no"]
    commits["ig_unresolved_share"] = 0.01 * commits["repo_no"]
    assert roc_auc_score(commits["failed"], commits["ig_test_share"]) > 0.6  # pooled: looks good
    result = run(commits, settings)
    assert verdicts(result) == {IG: NO_GO, BOTH: NO_GO}


def test_signal_explained_by_the_simple_rival_is_a_no_go(settings: GateSettings) -> None:
    result = run(commits_frame(6, cause=lambda c: 1.2 * c["folder"]), settings)
    assert result["numbers"]["gains"]["v4_ig"]["v4"]["pr_auc"]["low"] > 0  # beats v4 alone
    assert verdicts(result) == {IG: NO_GO, BOTH: NO_GO}


@pytest.mark.parametrize("seed", range(5))
def test_signal_that_only_measures_the_size_is_a_no_go(settings: GateSettings, seed: int) -> None:
    commits = commits_frame(20 + seed, cause=lambda c: 0.25 * (c["changed_files"] - 6))
    noise = np.random.default_rng(seed).normal(0, 0.03, len(commits))
    commits["ig_test_share"] = 0.03 * commits["changed_files"] + noise
    assert verdicts(run(commits, settings))[IG] == NO_GO


def test_result_carried_by_one_repo_is_visible(settings: GateSettings) -> None:
    commits = commits_frame(7, cause=lambda c: 3.0 * c["reach"] * (c["repo_no"] == 3))
    result = run(commits, settings)
    assert verdicts(result)[IG] == GO
    assert result["without_repo"]["o/r3"]["verdicts"][IG] == NO_GO
    report = {**result, "settings": dataclasses.asdict(settings), "data": INFO}
    assert "**Not robust:** it changes without o/r3 (NO-GO)" in render(report)


def test_result_carried_by_failure_streaks_is_visible(settings: GateSettings) -> None:
    # After a streak a job keeps failing, and its past failure rate is high. Nothing else is linked.
    commits = commits_frame(18, cause=lambda c: 2.5 * (c["old_failures"] > 0.8))
    commits["failures_before"] = np.where(commits["old_failures"] > 0.8, 5, 0)
    commits["igh_max_fail_rate"] = commits["old_failures"]
    few = dataclasses.replace(settings, min_failing=50)
    result = run(commits, few)
    rest = result["without_streaks"]
    assert verdicts(result)[BOTH] == GO
    # Also not a GO by the opposite sign, which passing commits after a streak would cause.
    assert rest["verdicts"][BOTH] in (NO_GO, INCONCLUSIVE)
    assert 0 < rest["failing_commits"] < result["numbers"]["failing_commits"]
    text = render({**result, "settings": dataclasses.asdict(few), "data": INFO})
    assert "without commits that follow a failure streak" in text


def test_too_few_failing_commits(settings: GateSettings) -> None:
    result = run(commits_frame(8, repos=2, commits=300, cause=by_reach), settings)
    assert verdicts(result) == {IG: TOO_LITTLE, BOTH: TOO_LITTLE}
    assert result["numbers"]["failing_commits"] < settings.min_failing


def test_no_failing_commit_at_all(settings: GateSettings) -> None:
    result = run(commits_frame(9, commits=100, cause=lambda c: -50.0), settings)
    assert verdicts(result) == {IG: TOO_LITTLE, BOTH: TOO_LITTLE}
    assert result["numbers"] is None
    text = render({**result, "settings": dataclasses.asdict(settings), "data": INFO})
    assert "0 failing commits could be scored" in text


# --- the verdict rule and what it can find ---------------------------------------------------


def numbers_with(roc: tuple[float, float], pr: float = 0.01, failing: int = 500) -> dict[str, Any]:
    good = {"roc_auc": {"low": 0.02, "high": 0.09}, "pr_auc": {"gain": 0.05}}
    tested = {"roc_auc": {"low": roc[0], "high": roc[1]}, "pr_auc": {"gain": pr}}
    # Against v4 all is well; the harder rival decides.
    gains = {m: {"v4": good, "v4_px": tested} for m in ("v4_ig", "v4_ig_igh")}
    return {"failing_commits": failing, "gains": gains}


@pytest.mark.parametrize(
    ("numbers", "expected"),
    [
        (numbers_with((0.001, 0.05)), GO),
        (numbers_with((0.001, 0.05), pr=-0.001), INCONCLUSIVE),
        (numbers_with((-0.001, 0.05)), INCONCLUSIVE),
        (numbers_with((-0.02, 0.011)), INCONCLUSIVE),
        (numbers_with((-0.02, 0.009)), NO_GO),
        (numbers_with((-0.05, -0.01)), NO_GO),
        (numbers_with((0.001, 0.009)), NO_GO),  # certain, but certainly too small
        (numbers_with((0.001, 0.05), failing=99), TOO_LITTLE),
        (None, TOO_LITTLE),
    ],
)
def test_verdict_rule(settings: GateSettings, numbers: Any, expected: str) -> None:
    assert decide(numbers, settings) == {IG: expected, BOTH: expected}


def test_a_small_gain_in_a_small_sample_is_inconclusive(settings: GateSettings) -> None:
    result = run(commits_frame(2, commits=500, cause=lambda c: 0.45 * c["reach"]), settings)
    assert verdicts(result)[IG] == INCONCLUSIVE
    text = render({**result, "settings": dataclasses.asdict(settings), "data": INFO})
    assert "neither shows a gain nor rules out a useful one" in text


def test_planting_keeps_the_commits_and_adds_only_the_wanted_link(settings: GateSettings) -> None:
    sample = weighted_sets(sample_of(commits_frame(17, cause=by_reach), settings)[0])
    signal = reach_signal(sample)
    assert signal is not None
    # The common part of the ig_ features is the reach of this world, whatever its sign.
    reach = sample["ig_test_share"] - 0.2 * sample["repo"].str[-1].astype(int)
    assert abs(np.corrcoef(signal, reach)[0, 1]) > 0.6
    failing = sample["failing"].to_numpy(bool)
    rng = np.random.default_rng(0)
    for effect in (0.0, 1.5):
        planted = plant(sample.assign(ig_signal=signal), signal, effect, rng)
        kept = ["repo", "sha", "set_id", "failing", "v4_logit", "weight"]
        pd.testing.assert_frame_equal(planted[kept], sample[kept])
        for column in ("ig_test_share", "px_folder_test_share", "changed_files"):
            moved = planted.groupby("set_id")[column].apply(sorted)
            assert moved.tolist() == sample.groupby("set_id")[column].apply(sorted).tolist()
        # Rows move as a whole, so the features keep their relation to each other.
        assert planted["ig_signal"].corr(planted["ig_test_share"]) == pytest.approx(
            pd.Series(signal).corr(sample["ig_test_share"])
        )
        auc = roc_auc_score(failing, planted["ig_signal"])
        assert auc > 0.75 if effect else 0.42 < auc < 0.58


def test_smallest_gain_is_read_between_the_planted_effects() -> None:
    assert smallest_gain([0.01, 0.03, 0.05], [0.1, 0.6, 1.0], 0.8) == (pytest.approx(0.04), False)
    assert smallest_gain([0.01, 0.03], [0.9, 1.0], 0.8) == (0.01, True)
    assert smallest_gain([0.01, 0.03], [0.1, 0.6], 0.8) is None


def test_smallest_detectable_gain_agrees_with_new_samples(settings: GateSettings) -> None:
    """The gain read off one sample is one that fresh samples of that size do turn into a GO."""
    fast = dataclasses.replace(
        settings, passing_per_failing=6, bootstrap_draws=100, planted_draws=100,
        planted_effects=(0.4, 0.6, 0.9, 1.3), planted_repeats=15,
    )  # fmt: skip
    models = ("v4", "v4_px", "v4_ig", "v4_ig_igh")
    sample, population = sample_of(commits_frame(30, commits=500), fast)
    found = detectable_gains(sample, population, fast)[IG]
    assert found is not None and not found["or_less"]

    causes: dict[float, Cause] = {
        s: lambda c, s=s: s * c["reach"]  # type: ignore[misc]
        for s in fast.planted_effects
    }
    gains, rates = [], []
    for strength in fast.planted_effects:
        roc, go = [], 0
        for seed in range(10):
            fresh = commits_frame(300 + seed, commits=500, cause=causes[strength])
            _, numbers, verdict = verdict_for(*sample_of(fresh, fast), fast, models=models)
            assert numbers is not None
            roc.append(numbers["gains"]["v4_ig"]["v4"]["roc_auc"]["gain"])
            go += verdict[IG] == GO
        gains.append(float(np.mean(roc)))
        rates.append(go / 10)
    simulated = smallest_gain(gains, rates, fast.power)
    assert simulated is not None
    assert found["roc_auc"] == pytest.approx(simulated[0], rel=0.5)


# --- the test period -------------------------------------------------------------------------


def test_rows_after_the_training_period_are_refused(settings: GateSettings) -> None:
    commits = commits_frame(11, commits=200)
    rows = job_rows(commits)
    late = rows["created_at"].max()
    with pytest.raises(PeriodError, match="3 of 2400 rows"):
        collapse(rows, late - pd.Timedelta(microseconds=1))
    unknown = rows.assign(created_at=rows["created_at"].where(rows.index > 0))
    with pytest.raises(PeriodError):
        collapse(unknown, BOUNDARY)
    with pytest.raises(PeriodError):
        collapse(rows, pd.NaT)
    # The analysis refuses them again, whatever the caller did before.
    sample, population = sample_of(commits, settings)
    with pytest.raises(PeriodError):
        analyse(sample, population, sample["time"].max() - pd.Timedelta(seconds=1), settings)


# --- commits and matching --------------------------------------------------------------------


def rows_of(*jobs: dict[str, Any]) -> pd.DataFrame:
    base = {
        "repo": "o/r", "sha": "a", "series": "test", "created_at": START,
        "run_id": 1, "attempt": 1, "job_id": 1, "label": "pass", "label_confidence": "high",
        "rule_name": "first_attempt_pass", "v4_score": 0.5, "changed_files": 3, "event": "push",
        "branch": "main", "failures_before": 0,
    }  # fmt: skip
    return pd.DataFrame([{**base, "job_id": i, **job} for i, job in enumerate(jobs)])


def test_commit_fails_when_any_job_fails_and_is_described_by_its_first_attempt() -> None:
    later = START + pd.Timedelta(days=1)
    rows = rows_of(
        {"v4_score": 0.5},
        {"v4_score": 0.8, "label": "flaky_fail", "rule_name": "rerun_pass_same_sha"},
        {"v4_score": 0.99, "run_id": 2, "created_at": later, "label": "genuine_fail"},
        {"series": "lint", "v4_score": 0.99},
        {"sha": "b"},
        {"sha": "c"},
        {"sha": "d", "v4_score": np.nan, "label": "genuine_fail"},
    )
    found = collapse(rows, BOUNDARY, {("o/r", "c")})
    case = found.cases.iloc[0]
    assert len(found.cases) == 1 and case["series"] == "test"
    assert case["v4_logit"] == pytest.approx(np.log(4) / 2)  # first attempt, both jobs
    assert case["kind"] == "genuine_fail"
    assert set(case["failing_jobs"]) == {1, 2}
    # b passed; c has a failure nobody could label; d was never scored by v4.
    assert list(found.controls["sha"]) == ["b"]
    assert found.population == {"o/r": (1, 1)}
    assert found.counts["passing_commits_left_out_as_unclear"] == 1


def test_matching_keeps_repo_series_event_time_and_size(settings: GateSettings) -> None:
    commits = commits_frame(12, commits=400)
    rows = job_rows(commits, 1)
    rows["series"] = np.where(rows["run_id"] % 2, "x", "y")
    rows["event"] = [("pull_request" if i % 3 else None) for i in rows["run_id"]]
    sample, _ = match_controls(collapse(rows, BOUNDARY), settings)
    assert sample["event"].isna().any() and sample["event"].notna().any()
    assert not sample.duplicated(["repo", "sha"]).any()
    for _, group in sample.groupby("set_id"):
        assert group["failing"].sum() == 1 and 2 <= len(group) <= 1 + settings.passing_per_failing
        assert group["repo"].nunique() == group["series"].nunique() == 1
        assert group["event"].fillna("unknown").nunique() == 1
        case = group[group["failing"]].iloc[0]
        gap = (group["time"] - case["time"]).abs().max()
        assert gap <= pd.Timedelta(days=settings.max_days)
        ratio = (group["changed_files"] + 1) / (case["changed_files"] + 1)
        assert ratio.between(1 / settings.max_files_ratio, settings.max_files_ratio).all()
    again, _ = match_controls(collapse(rows, BOUNDARY), settings)
    pd.testing.assert_frame_equal(sample, again)


def test_sets_without_both_sides_are_dropped_and_the_rest_weigh_the_same() -> None:
    sample = pd.DataFrame({"set_id": [1, 1, 1, 2, 3], "failing": [True, False, False, True, False]})
    kept = weighted_sets(sample)
    assert list(kept["set_id"]) == [1, 1, 1]
    assert list(kept["weight"]) == [1.0, 0.5, 0.5]


# --- out of fold -----------------------------------------------------------------------------


def test_later_commits_never_change_earlier_scores(settings: GateSettings) -> None:
    sample, _ = sample_of(commits_frame(13, commits=500, cause=by_reach), settings)
    sample = weighted_sets(sample).sort_values("time").reset_index(drop=True)
    before = score_models(sample, settings)
    start = len(sample) * (settings.folds - 1) // settings.folds  # the last fold
    changed = sample.copy()
    changed.loc[start:, "failing"] = ~changed.loc[start:, "failing"]
    changed.loc[start:, "ig_test_share"] *= -7
    after = score_models(changed, settings)
    pd.testing.assert_frame_equal(before.iloc[:start], after.iloc[:start])
    warmup = len(sample) * settings.warmup_folds // settings.folds
    assert before.iloc[:warmup].isna().all().all() and before.iloc[warmup:].notna().all().all()


def test_v4_scores_train_only_on_older_commits() -> None:
    n = 400
    times = pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC")
    train = pd.DataFrame(
        {
            "repo": "o/r",
            "sha": [str(i // 2) for i in range(n)],
            "created_at": times,
            "y": 0,
            "f": 1.0,
        }
    )
    train.loc[n - 1, "sha"] = "120"  # an old commit runs again at the very end
    seen: list[tuple[pd.Timestamp, set[str]]] = []

    class Model:
        def predict_proba(self, rows: pd.DataFrame) -> np.ndarray:
            last, shas = seen[-1]
            assert rows.groupby("sha")["created_at"].min().min() > last
            assert not shas & set(rows["sha"])
            return np.tile([0.4, 0.5, 0.5], (len(rows), 1))

    def fit(kind: str, past: pd.DataFrame, columns: list[str]) -> Model:
        assert columns == ["f"]
        seen.append((past["created_at"].max(), set(past["sha"])))
        return Model()

    scores = v4_out_of_fold(train, ["f"], fit)
    assert len(seen) == 6
    assert scores[:100].isna().all()
    assert scores[100:].tolist() == [0.75] * 300


# --- statistics ------------------------------------------------------------------------------


def test_metrics_equal_scikit_learn_with_weights_and_ties() -> None:
    rng = np.random.default_rng(0)
    y = rng.random(300) < 0.2
    score = np.round(rng.normal(size=300) + y, 1)
    w = rng.uniform(0.5, 2, 300)
    drawn = rng.integers(0, 3, (4, 300)).astype(float)
    rate = 0.03
    pr, roc = pr_and_roc(y, w, score, rate, drawn)
    for i in range(4):
        total = w * drawn[i]
        weight = np.where(y, rate * total / total[y].sum(), (1 - rate) * total / total[~y].sum())
        assert pr[i] == pytest.approx(average_precision_score(y, score, sample_weight=weight))
        assert roc[i] == pytest.approx(roc_auc_score(y, score, sample_weight=weight))


def test_pr_auc_of_a_sample_is_weighted_back_to_the_true_failure_rate() -> None:
    rng = np.random.default_rng(1)
    y = rng.random(60_000) < 0.03
    score = rng.normal(size=len(y)) + 1.5 * y
    kept = y | (rng.random(len(y)) < 0.15)
    truth = average_precision_score(y, score)
    one = np.ones((1, int(kept.sum())))
    pr, _ = pr_and_roc(y[kept], np.ones(int(kept.sum())), score[kept], y.mean(), one)
    assert pr[0] == pytest.approx(truth, abs=0.02)
    assert average_precision_score(y[kept], score[kept]) > truth + 0.1  # the unweighted one is not


def test_sets_with_failing_commits_of_one_branch_are_one_cluster() -> None:
    sets = np.array([1, 1, 2, 2, 3, 3, 4])
    failing = np.array([True, False, True, False, True, False, True])
    clusters = branch_clusters(sets, failing, ["b", "c", "b", None, None, "b", float("nan")])
    assert clusters[0] == clusters[1] == clusters[2] == clusters[3]
    assert len(set(clusters)) == 3 and clusters[4] == clusters[5] != clusters[0]


def test_commits_of_one_branch_drawn_together_widen_the_interval(settings: GateSettings) -> None:
    # Eight neighbouring commits form a branch and share reach and outcome, by pure chance.
    commits = commits_frame(15, commits=800)
    first = commits.index // 8 * 8
    for column in ("ig_test_share", "failed"):
        commits[column] = commits[column].to_numpy()[first]
    sample, population = sample_of(commits, settings)
    number = sample["sha"].str.split("-").str[1].astype(int) // 8
    sample["branch_group"] = sample["repo"] + ":" + number.astype(str)
    widths = []
    for by_branch in (False, True):
        _, numbers, _ = verdict_for(sample, population, settings, by_branch)
        assert numbers is not None
        interval = numbers["gains"]["v4_ig"]["v4"]["roc_auc"]
        widths.append(interval["high"] - interval["low"])
    assert widths[1] > 1.2 * widths[0]


def test_one_branch_per_repo_cannot_confirm_a_go(settings: GateSettings) -> None:
    sample, population = sample_of(commits_frame(1, cause=by_reach), settings)
    result = analyse(
        sample.assign(branch_group=sample["repo"] + ":b"), population, BOUNDARY, settings
    )
    assert verdicts(result)[IG] == GO
    assert result["same_branch_together"][IG] == TOO_LITTLE
    text = render({**result, "settings": dataclasses.asdict(settings), "data": INFO})
    assert "it becomes TOO LITTLE DATA when failing commits of one branch" in text


# --- breakdowns and report -------------------------------------------------------------------

INFO: dict[str, Any] = {
    "training_period_ends": "2026-10-28T00:00:00+00:00",
    "failing_commits": 41,
    "passing_commits": 42,
    "passing_commits_left_out_as_unclear": 43,
    "failing_not_sampled": 44,
    "failing_without_match": 45,
    "sampled_commits": 10,
    "mapped_commits": 9,
    "commits_without_a_map": {"commit not in the clone": 1},
    "map_hit_rate": [
        {"event": "push", "outcome": "failing", "commits": 2, "mapped": 1, "share": 0.5}
    ],
}


def test_reach_bands() -> None:
    bands = reach_bands({"a": 1, "b": 3, "c": 9}, ["a", "b", "c", "d"])
    assert bands == {"within_1": 0.25, "within_2": 0.25, "within_3": 0.5, "any_distance": 0.75}
    assert reach_bands({}, []) is None


def test_breakdowns_and_report(settings: GateSettings) -> None:
    commits = commits_frame(14, cause=by_reach)
    sample, population = sample_of(commits, settings)
    failing = sample["failing"]
    near = reach_bands({"t": 1}, ["t"])
    far = reach_bands({"t": 1}, ["t", "u", "v", "w"])
    sample["reach_failed"] = [near if f else None for f in failing]
    sample["reach_average"] = [far if f else None for f in failing]
    sample["failing_test_changed"] = [
        ("changed" if s % 2 else "unchanged") if f else None
        for s, f in zip(sample["set_id"], failing, strict=True)
    ]
    result = analyse(sample, population, BOUNDARY, settings)

    groups = result["groups"]
    assert set(groups["kind"]) == {"genuine_fail", "flaky_fail"}
    assert set(groups["failing_test_changed"]) == {"changed", "unchanged"}
    assert set(groups["label_confidence"]) == {"high", "low"}
    kinds = groups["kind"].values()
    assert sum(g["failing_commits"] for g in kinds) == result["numbers"]["failing_commits"]
    assert groups["kind"]["genuine_fail"]["gains"]["v4_ig"]["v4"]["pr_auc"]["low"] > 0
    assert set(result["per_repo"]) == set(population)
    assert result["reach"]["bands"]["within_1"]["difference"]["mean"] == pytest.approx(0.75)

    text = render({**result, "settings": dataclasses.asdict(settings), "data": INFO})
    for expected in (
        "**ig_: GO.**", "Of 100 pairs of one failing", "To get a GO 80% of the time",
        "failure rate covers labelled failures only", "tests the whole pull request",
        "without a usable label | 43 |", "(limit per repo) | 44 |", "passing commit | 45 |",
        "without an import map | 1 |", "| commits after a failure streak |",
        "## Per repo", "## Verdict with a part left out",
        "## Genuine and flaky failures", "## By label rule", "## By label confidence",
        "change the failing test file itself", "| push | failing | 2 | 1 | 50% |",
        "commit not in the clone 1",
    ):  # fmt: skip
        assert expected in text
    assert all(f"score_{m}" not in text for m in MODELS)


# --- settings and command --------------------------------------------------------------------


def test_invalid_settings_are_refused(tmp_path: Path) -> None:
    raw = yaml.safe_load(find_config_file().read_text())
    raw["gate"]["model"]["warmup_folds"] = 0
    file = tmp_path / "test_graph.yaml"
    file.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError, match="warmup_folds"):
        load_gate_settings(file)
    del raw["gate"]["verdict"]
    file.write_text(yaml.safe_dump(raw))
    with pytest.raises(ValueError, match="invalid gate settings"):
        load_gate_settings(file)


def test_command_never_overwrites_a_result_silently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DATABASE_URL", raising=False)
    (tmp_path / "gate.md").write_text("earlier result")
    assert cli.main(["--out", str(tmp_path / "gate")]) == 1
    assert "refusing" in capsys.readouterr().err
    assert cli.main(["--out", str(tmp_path / "gate"), "--force"]) == 1
    assert "DATABASE_URL is not set" in capsys.readouterr().err
    assert (tmp_path / "gate.md").read_text() == "earlier result"


def test_command_writes_both_reports(
    tmp_path: Path, settings: GateSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everything after the dataset and before the clones, with those two replaced."""
    commits = commits_frame(16, commits=300, cause=by_reach)
    rows = job_rows(commits)
    rows["repo_id"] = rows["repo"].str[-1].astype(int)
    rows["default_branch"] = "main"
    rows["branch"] = np.where(rows["run_id"] % 2, "main", "feature")

    class Connection:
        def __enter__(self) -> Connection:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def rollback(self) -> None:
            pass

    def add_features(
        conn: Any, sample: pd.DataFrame, repo_ids: dict[str, int], *_: Any
    ) -> tuple[pd.DataFrame, dict[str, Any]]:
        assert repo_ids == {f"o/r{i}": i for i in range(4)}
        assert set(sample.loc[sample["branch"] == "feature", "branch_group"]) == {
            f"o/r{i}:feature" for i in range(4)
        }
        assert sample.loc[sample["branch"] == "main", "branch_group"].isna().all()
        names = ["repo", "sha", "ig_test_share", "px_folder_test_share", "igh_max_fail_rate"]
        return sample.merge(commits[names], on=["repo", "sha"]), INFO

    monkeypatch.setenv("DATABASE_URL", "postgresql+psycopg://nowhere/x")
    monkeypatch.setattr(cli.psycopg, "connect", lambda url: Connection())
    monkeypatch.setattr(cli, "load_gate_settings", lambda: settings)
    monkeypatch.setattr(collect, "training_rows", lambda *_: (rows, BOUNDARY, {"dataset": "v4"}))
    monkeypatch.setattr(collect, "load_unclear", lambda *_: set())
    monkeypatch.setattr(collect, "add_features", add_features)
    assert cli.main(["--out", str(tmp_path / "gate")]) == 0
    saved = json.loads((tmp_path / "gate.json").read_text())
    assert saved["settings"]["confidence"] == 0.95
    assert set(saved["verdicts"]) == {IG, BOTH}
    assert "NaN" not in (tmp_path / "gate.json").read_text()
    assert (tmp_path / "gate.md").read_text().startswith("# Connected tests: go or no-go")
