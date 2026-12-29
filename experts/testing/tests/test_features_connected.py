"""Connected-test features (`ig_`, `igh_`, `px_`, P4.24): pure code, no database, no network."""
# ruff: noqa: E501

from __future__ import annotations

import math
import random
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Any

import pandas as pd
import pytest
from testing_expert import explain
from testing_expert.dataset import dataset_feature_names, write_dataset
from testing_expert.features import (
    build_row,
    compute,
    compute_features_batch,
    feature_names,
    load_descriptions,
    loader,
    repo,
)
from testing_expert.features._types import FeatureDict, FileChange, JobTarget
from testing_expert.features.connected import (
    LOG_COUNT_FEATURES,
    PREFIXES,
    ConnectedTests,
    connected_tests,
)
from testing_expert.features.history import EMPTY_SERIES
from testing_expert.features.history_tests import EMPTY_TEST_HISTORY, ResultRow, TestHistory
from testing_expert.features.import_reach import FEATURE_NAMES as IG
from testing_expert.features.proximity import FEATURE_NAMES as PX
from testing_expert.features.reach_history import FEATURE_NAMES as IGH
from testing_expert.features.reach_history import ambiguous_result_paths, history_features
from testing_expert.features.settings import get_settings
from testing_expert.graph.build import assemble
from testing_expert.graph.settings import get_settings as graph_settings
from testing_expert.graph.types import IMPORT, ImportRef
from testing_expert.graph.walk import linked_tests
from testing_expert.model.compare_v5 import CONFIGS, config_columns
from testing_expert.model.data import FEATURE_PREFIXES, feature_columns

S = get_settings()
DAY = 86_400.0
NOW = 1_800_000_000.0
NEW = (*IG, *IGH, *PX)

TESTS = frozenset(
    {
        "src/a.test.ts",
        "src/b.test.ts",
        "test/deep.test.ts",
        "packages/p/src/x.test.ts",
        "packages/p/test/y.test.ts",
    }
)
FILES = TESTS | {
    "package.json",
    "src/a.ts",
    "src/b.ts",
    "packages/p/package.json",
    "packages/p/src/x.ts",
}
BASE = ConnectedTests(
    files=frozenset(FILES),
    test_files=TESTS,
    changed=frozenset({"src/a.ts", "src/b.test.ts"}),
    distances={
        "src/b.test.ts": 0,
        "src/a.test.ts": 1,
        "test/deep.test.ts": 2,
        "packages/p/test/y.test.ts": 4,  # too far for the igh_ features
    },
    unresolved=1,
    internal_imports=8,
)


def fc(path: str, *tags: str) -> FileChange:
    return FileChange(path, 1, 1, frozenset(tags))


CHANGED = [fc("src/a.ts", "source"), fc("src/b.test.ts", "test")]


def target(job_id: int = 1, **kw: Any) -> JobTarget:
    base: dict[str, Any] = dict(
        run_id=1, attempt=1, job_id=job_id, repo_id=1, cutoff=NOW, head_sha="x", event="push",
        branch="main", default_branch="main", runner_os="Linux", workflow_path="ci.yml",
        series_key="test", matrix_size=1, jobs_in_run=1,
    )  # fmt: skip
    base.update(kw)
    return JobTarget(**base)


def rows(
    *events: tuple[str | None, float, bool], gran: str = "file", start: int = 1
) -> list[ResultRow]:
    """One job per (result path, days before NOW, failed)."""
    return [
        ResultRow(i, NOW - days * DAY, f"{path}-{i}", path, failed, gran)
        for i, (path, days, failed) in enumerate(events, start)
    ]


HISTORY_ROWS = rows(
    ("src/a.test.ts", 10, True),
    ("src/a.test.ts", 5, False),
    ("src/a.test.ts", 2, False),
    ("test/deep.test.ts", 4, True),
    ("test/deep.test.ts", 3, False),
    ("src/b.test.ts", 1, True),  # a changed test file: not part of the reach
    ("packages/p/test/y.test.ts", 1, True),  # beyond history_steps
)
HISTORY = TestHistory(HISTORY_ROWS)


def row_for(
    connected: ConnectedTests | None,
    history: TestHistory = EMPTY_TEST_HISTORY,
    files: Sequence[FileChange] = CHANGED,
) -> FeatureDict:
    return build_row(
        target(),
        files,
        EMPTY_SERIES,
        repo.EMPTY_DURATIONS,
        repo.EMPTY_TIMELINE,
        S,
        test_history=history,
        connected=connected,
    )


def pick(row: FeatureDict, names: Iterable[str]) -> FeatureDict:
    return {n: row[n] for n in names}


# --- names -----------------------------------------------------------------------------------


def test_feature_names_of_the_three_groups() -> None:
    assert IG == (
        "ig_map_missing",
        "ig_test_share",
        "ig_test_share_within_1",
        "ig_test_share_within_2",
        "ig_test_share_within_3",
        "ig_nearest_distance",
        "ig_near_tests_log",
        "ig_unresolved_share",
        "ig_global_file_changed",
        "ig_unlinked_share",
    )
    assert IGH == (
        "igh_max_fail_rate",
        "igh_mean_fail_rate",
        "igh_history_share",
        "igh_days_since_failure",
    )
    assert PX == (
        "px_folder_tests_log",
        "px_folder_test_share",
        "px_package_tests_log",
        "px_package_test_share",
    )
    assert PREFIXES == ("ig_", "igh_", "px_")
    assert feature_names(S)[-len(NEW) :] == NEW
    assert not any(n.startswith(PREFIXES) for n in feature_names(S)[: -len(NEW)])


# --- hand-computed values --------------------------------------------------------------------


def test_reach_values() -> None:
    got = pick(row_for(BASE), IG)
    assert got == {
        "ig_map_missing": 0,
        "ig_test_share": pytest.approx(3 / 5),  # a, deep and y; not the changed b
        "ig_test_share_within_1": pytest.approx(1 / 5),
        "ig_test_share_within_2": pytest.approx(2 / 5),
        "ig_test_share_within_3": pytest.approx(2 / 5),
        "ig_nearest_distance": 1,  # not the 0 of the changed test file
        "ig_near_tests_log": pytest.approx(math.log(3)),
        "ig_unresolved_share": pytest.approx(1 / 8),
        "ig_global_file_changed": 0,
        "ig_unlinked_share": None,  # BASE counts no changed code file
    }


def test_share_bands_count_tests_up_to_each_distance() -> None:
    spread = replace(
        BASE,
        distances={
            "src/a.test.ts": 1,
            "packages/p/src/x.test.ts": 2,
            "test/deep.test.ts": 3,
            "packages/p/test/y.test.ts": 7,
        },
    )
    row = row_for(spread)
    bands = [row[f"ig_test_share_within_{n}"] for n in (1, 2, 3)]
    assert bands == [pytest.approx(share) for share in (0.2, 0.4, 0.6)]
    assert row["ig_test_share"] == pytest.approx(0.8)


def test_history_values() -> None:
    got = pick(row_for(BASE, HISTORY), IGH)
    assert got == {
        "igh_max_fail_rate": pytest.approx(0.5),
        "igh_mean_fail_rate": pytest.approx((1 / 3 + 1 / 2) / 2),
        "igh_history_share": pytest.approx(1.0),
        "igh_days_since_failure": pytest.approx(4.0),
    }


def test_history_reaches_only_the_configured_number_of_steps() -> None:
    assert S.history_steps == 2
    nearest = replace(S, history_steps=1)
    assert history_features(BASE, HISTORY, NOW, nearest)["igh_max_fail_rate"] == pytest.approx(
        1 / 3
    )
    wide = history_features(BASE, HISTORY, NOW, replace(S, history_steps=4))
    assert wide["igh_max_fail_rate"] == 1.0  # y.test, 4 steps away
    assert wide["igh_days_since_failure"] == pytest.approx(1.0)
    far_only = replace(BASE, distances={"test/deep.test.ts": 3})
    assert pick(row_for(far_only, HISTORY), IGH) == dict.fromkeys(IGH)


def test_proximity_values() -> None:
    got = pick(row_for(BASE), PX)
    # folder src/: a.test (b.test is changed). Root package: a.test and deep.test; p/ is its own.
    assert got == {
        "px_folder_tests_log": pytest.approx(math.log(2)),
        "px_folder_test_share": pytest.approx(1 / 5),
        "px_package_tests_log": pytest.approx(math.log(3)),
        "px_package_test_share": pytest.approx(2 / 5),
    }


def test_proximity_uses_the_nearest_package_json() -> None:
    changed = replace(BASE, changed=frozenset({"packages/p/src/x.ts"}), distances={})
    got = pick(row_for(changed), PX)
    assert got["px_folder_tests_log"] == pytest.approx(math.log(2))  # x.test.ts
    assert got["px_package_tests_log"] == pytest.approx(math.log(3))  # x.test and y.test
    assert got["px_package_test_share"] == pytest.approx(2 / 5)


def test_proximity_without_any_package_json_is_one_package() -> None:
    bare = replace(BASE, files=frozenset(FILES - {"package.json", "packages/p/package.json"}))
    assert row_for(bare)["px_package_test_share"] == pytest.approx(4 / 5)  # all but changed b.test


# --- missing versus zero ---------------------------------------------------------------------


def test_map_missing_gives_missing_values_never_zeros() -> None:
    row = row_for(None, HISTORY)
    assert row["ig_map_missing"] == 1
    assert {n for n in NEW if row[n] is not None} == {"ig_map_missing"}


def test_nothing_reached_keeps_real_zeros() -> None:
    nothing = replace(BASE, changed=frozenset({"README.md"}), distances={})
    row = row_for(nothing, HISTORY, [fc("README.md", "docs")])
    assert row["ig_map_missing"] == 0
    for name in (
        n for n in IG if "share_within" in n or n in ("ig_test_share", "ig_near_tests_log")
    ):
        assert row[name] == 0, name
    assert row["ig_nearest_distance"] is None  # there is no distance to nothing
    assert row["ig_global_file_changed"] == 0
    assert pick(row, IGH) == dict.fromkeys(IGH)
    assert row["px_folder_tests_log"] == 0 and row["px_folder_test_share"] == 0


def test_repo_without_tests_or_internal_imports_has_no_shares() -> None:
    empty = ConnectedTests(frozenset({"a.ts"}), frozenset(), frozenset({"a.ts"}), {})
    row = row_for(empty)
    assert row["ig_near_tests_log"] == 0 and row["px_folder_tests_log"] == 0
    shares = [n for n in (*IG, *PX) if "share" in n]
    assert {n: row[n] for n in shares} == dict.fromkeys(shares)


def test_changed_test_files_are_excluded() -> None:
    only_changed = replace(BASE, distances={"src/b.test.ts": 0})
    row = row_for(only_changed, HISTORY)
    assert row["ig_test_share"] == 0 and row["ig_test_share_within_1"] == 0
    assert row["ig_near_tests_log"] == 0 and row["ig_nearest_distance"] is None
    assert row["igh_history_share"] is None and row["igh_max_fail_rate"] is None


@pytest.mark.parametrize(
    ("unlinked", "sources", "expected"), [(1, 4, 0.25), (0, 2, 0.0), (3, 3, 1.0), (0, 0, None)]
)
def test_unlinked_share(unlinked: int, sources: int, expected: float | None) -> None:
    connected = replace(BASE, unlinked_changed=unlinked, changed_sources=sources)
    assert row_for(connected)["ig_unlinked_share"] == expected
    assert row_for(None)["ig_unlinked_share"] is None


@pytest.mark.parametrize(
    ("path", "tags", "expected"),
    [
        ("package-lock.json", ("lockfile",), 1),
        ("packages/p/yarn.lock", ("lockfile",), 1),
        ("packages/p/vitest.config.ts", ("test_config",), 1),
        ("package.json", ("package_manifest",), 1),
        ("tsconfig.json", ("build_config",), 1),
        ("packages/p/package.json", ("package_manifest",), 0),
        ("packages/p/tsconfig.json", ("build_config",), 0),
        ("eslint.config.js", ("lint_config", "source"), 0),
        ("src/a.ts", ("source",), 0),
    ],
)
def test_global_file_flag(path: str, tags: tuple[str, ...], expected: int) -> None:
    assert row_for(BASE, files=[fc(path, *tags)])["ig_global_file_changed"] == expected


# --- past results ----------------------------------------------------------------------------


def test_partial_history_share() -> None:
    history = TestHistory(rows(("src/a.test.ts", 3, False)))
    got = pick(row_for(BASE, history), IGH)
    assert got["igh_history_share"] == 0.5
    assert got["igh_max_fail_rate"] == 0.0 and got["igh_mean_fail_rate"] == 0.0
    assert got["igh_days_since_failure"] is None  # never failed


def test_series_with_history_but_none_of_the_reached_tests() -> None:
    history = TestHistory(rows(("packages/p/test/y.test.ts", 3, True)))
    got = pick(row_for(BASE, history), IGH)
    assert got == {**dict.fromkeys(IGH), "igh_history_share": 0.0}


def test_mocha_history_without_file_names_is_missing() -> None:
    mocha = TestHistory(rows((None, 3, True), (None, 2, False), gran="test"))
    assert pick(row_for(BASE, mocha), IGH) == dict.fromkeys(IGH)


def test_test_level_rows_are_ignored() -> None:
    """Passing test-level rows were pruned using later failures, so only file rows count."""
    mixed = TestHistory([*HISTORY_ROWS, *rows(("src/a.test.ts", 1, True), gran="test", start=100)])
    assert pick(row_for(BASE, mixed), IGH) == pick(row_for(BASE, HISTORY), IGH)


def test_unique_suffix_matches() -> None:
    reached = replace(BASE, distances={"packages/p/src/x.test.ts": 2})
    history = TestHistory(rows(("src/x.test.ts", 2, True), ("src/x.test.ts", 1, False)))
    got = pick(row_for(reached, history), IGH)
    assert got["igh_history_share"] == 1.0 and got["igh_max_fail_rate"] == 0.5
    assert ambiguous_result_paths(reached, history, NOW) == 0


def test_ambiguous_suffix_is_no_match_and_is_counted() -> None:
    two = replace(
        BASE,
        files=BASE.files | {"packages/q/src/x.test.ts"},
        test_files=TESTS | {"packages/q/src/x.test.ts"},
        distances={"packages/p/src/x.test.ts": 1, "packages/q/src/x.test.ts": 1},
    )
    history = TestHistory(rows(("src/x.test.ts", 2, True), ("x.test.ts", 1, True)))
    assert pick(row_for(two, history), IGH) == dict.fromkeys(IGH)  # cannot tell, not "no history"
    assert ambiguous_result_paths(two, history, NOW) == 2
    assert ambiguous_result_paths(two, history, NOW - 1.5 * DAY) == 1  # only results before cutoff


def test_ambiguous_tests_are_left_out_of_numerator_and_denominator() -> None:
    two = replace(
        BASE,
        files=BASE.files | {"packages/q/src/x.test.ts"},
        distances={"src/a.test.ts": 1, "test/deep.test.ts": 1, "packages/p/src/x.test.ts": 1},
    )
    seen = rows(("src/a.test.ts", 3, False), ("src/x.test.ts", 2, True))
    got = pick(row_for(two, TestHistory(seen)), IGH)
    assert got == {
        "igh_max_fail_rate": 0.0,
        "igh_mean_fail_rate": 0.0,
        "igh_history_share": 0.5,  # a of (a, deep); x is left out
        "igh_days_since_failure": None,
    }
    # A result of its own makes the test count again, on that result only.
    own = TestHistory([*seen, *rows(("packages/p/src/x.test.ts", 1, True), start=10)])
    assert row_for(two, own)["igh_history_share"] == pytest.approx(2 / 3)
    assert row_for(two, own)["igh_max_fail_rate"] == 1.0
    # An ambiguous result at or after the cutoff excludes nothing.
    later = TestHistory(rows(("src/a.test.ts", 3, False), ("src/x.test.ts", 0, True)))
    assert row_for(two, later)["igh_history_share"] == pytest.approx(1 / 3)


def test_exact_path_beats_suffix_and_segments_must_be_whole() -> None:
    both = replace(
        BASE,
        files=BASE.files | {"src/x.test.ts"},
        distances={"packages/p/src/x.test.ts": 1},
    )
    history = TestHistory(rows(("src/x.test.ts", 2, True), ("rc/x.test.ts", 1, True)))
    assert row_for(both, history)["igh_history_share"] == 0.0  # belongs to src/x.test.ts
    assert (
        row_for(replace(both, distances={"src/x.test.ts": 1}), history)["igh_max_fail_rate"] == 1.0
    )
    assert ambiguous_result_paths(both, history, NOW) == 0


def test_two_spellings_of_one_file_are_merged() -> None:
    reached = replace(BASE, distances={"packages/p/src/x.test.ts": 1})
    history = TestHistory(rows(("src/x.test.ts", 4, True), ("packages/p/src/x.test.ts", 2, False)))
    got = pick(row_for(reached, history), IGH)
    assert got["igh_max_fail_rate"] == 0.5
    assert got["igh_days_since_failure"] == pytest.approx(4.0)


# --- order and leakage -----------------------------------------------------------------------


def test_order_does_not_matter() -> None:
    expected = row_for(BASE, HISTORY)
    rng = random.Random(7)
    for _ in range(5):
        shuffled_rows = rng.sample(HISTORY_ROWS, len(HISTORY_ROWS))
        files = rng.sample(sorted(BASE.files), len(BASE.files))
        distances = dict(rng.sample(sorted(BASE.distances.items()), len(BASE.distances)))
        connected = replace(
            BASE, files=frozenset(files), test_files=frozenset(TESTS), distances=distances
        )
        changes = rng.sample(CHANGED, len(CHANGED))
        assert row_for(connected, TestHistory(shuffled_rows), changes) == expected


def test_results_at_or_after_the_cutoff_change_nothing() -> None:
    later = [
        ResultRow(1000 + i, NOW + offset, f"t{i}", path, True, "file")
        for i, (path, offset) in enumerate(
            [
                ("src/a.test.ts", 0.0),
                ("test/deep.test.ts", 0.0),
                ("src/a.test.ts", 1.0),
                ("packages/p/test/y.test.ts", DAY),
                ("src/x.test.ts", 2 * DAY),
                ("x.test.ts", 0.0),
            ]
        )
    ]
    two = replace(BASE, files=BASE.files | {"packages/q/src/x.test.ts"})
    for base_rows in (HISTORY_ROWS, [], rows(("packages/p/src/x.test.ts", 3, False))):
        before, after = TestHistory(base_rows), TestHistory([*base_rows, *later])
        assert history_features(two, after, NOW, S) == history_features(two, before, NOW, S)
        assert ambiguous_result_paths(two, after, NOW) == ambiguous_result_paths(two, before, NOW)
        assert row_for(two, after) == row_for(two, before)


# --- old columns stay as they were -----------------------------------------------------------


def test_connected_input_changes_no_old_value() -> None:
    old = [n for n in feature_names(S) if not n.startswith(PREFIXES)]
    assert pick(row_for(BASE, HISTORY), old) == pick(row_for(None, HISTORY), old)


_V1 = """cs_files_changed cs_lines_added cs_lines_deleted cs_source_files cs_test_files
cs_config_files cs_source_lines cs_test_lines cs_config_lines stl_source_without_tests
stl_only_tests_changed stl_test_to_source_ratio tc_test_config_changed tc_test_config_files
td_manifest_changed td_lockfile_changed td_test_lib_bumped td_test_lib_added_or_removed h_runs_7d
h_fail_rate_7d h_runs_30d h_fail_rate_30d h_runs_90d h_fail_rate_90d h_n_prior h_fail_rate_all
h_weighted_flip_rate h_consecutive_failures h_reruns_30d h_days_since_last_failure h_last_failed
rs_runner_os rs_matrix_size rs_jobs_in_run rs_is_pull_request rs_event rs_on_default_branch
rs_attempt rp_avg_test_job_minutes rp_test_jobs_in_window rp_framework""".split()
_H_OS = """h_os_runs_7d h_os_fail_rate_7d h_os_runs_30d h_os_fail_rate_30d h_os_runs_90d
h_os_fail_rate_90d h_os_n_prior h_os_fail_rate_all h_os_weighted_flip_rate
h_os_consecutive_failures h_os_reruns_30d h_os_days_since_last_failure h_os_last_failed""".split()
_TW = """tw_test_files_parsed tw_new_tests tw_new_async_tests tw_unawaited_promises tw_set_timeout
tw_real_timers tw_date_now tw_math_random tw_unmocked_network tw_timeout_changes tw_only_added
tw_skip_added tw_file_level_state tw_missing_cleanup""".split()
_HT = """ht_test_level ht_parsed_runs_30d ht_parsed_runs_90d ht_last_run_failed_tests
ht_persistent_failing_tests ht_failed_tests_30d ht_failed_tests_90d ht_flaky_tests_30d
ht_flaky_tests_90d ht_touched_test_files ht_touched_files_with_history ht_touched_fail_rate
ht_touched_max_flip_rate ht_touched_last_failed ht_touched_failures_90d""".split()
# v1 is v4 without the later groups; h_os_ follows h_, then tw_, then the rest.
_AT = _V1.index("rs_runner_os")
_V3 = [*_V1[:_AT], *_H_OS, *_TW, *_V1[_AT:]]
_V4 = [*_V3, *_HT]


def test_dataset_columns_of_v1_to_v4_are_unchanged() -> None:
    assert dataset_feature_names("v1") == _V1
    assert dataset_feature_names("v2") == _V3
    assert dataset_feature_names("v3") == _V3  # the served model's columns (dataset v3)
    assert dataset_feature_names("v4") == _V4
    assert dataset_feature_names("v5") == [*_V4, *NEW]


def test_model_column_selection() -> None:
    assert all(n.startswith(FEATURE_PREFIXES) for n in feature_names(S))
    v4 = pd.DataFrame(columns=["run_id", "repo", *_V4, "label"])
    v5 = pd.DataFrame(columns=["run_id", "repo", *_V4, *NEW, "label"])
    assert feature_columns(v4) == _V4
    assert feature_columns(v5) == [*_V4, *NEW]
    for name in CONFIGS:
        assert config_columns(feature_columns(v5), name) == config_columns(_V4, name), name
    assert config_columns(feature_columns(v5), "v4") == _V3


def test_v5_manifest_says_the_new_groups(tmp_path: Any) -> None:
    import pyarrow as pa  # type: ignore[import-untyped]

    cols: dict[str, list[Any]] = {
        "repo": ["a/b"],
        "created_at": [pd.Timestamp(NOW, unit="s", tz="UTC")],
        "label": ["pass"],
        "label_confidence": ["high"],
        "genuine_strict": [False],
    }
    v4 = write_dataset(pa.table(cols), tmp_path / "v4", "v4")
    v5 = write_dataset(pa.table(cols), tmp_path / "v5", "v5")
    assert not any(g.startswith(PREFIXES) for g in v4["feature_groups_added"])
    for prefix in PREFIXES:
        assert any(g.startswith(prefix) for g in v5["feature_groups_added"]), prefix
    assert any("import map" in c for c in v5["cuts"])
    assert not any("import map" in c for c in v4["cuts"])


# --- descriptions and reasons ----------------------------------------------------------------


def test_every_new_feature_is_described_with_a_missing_text() -> None:
    texts = load_descriptions()
    for name in NEW:
        assert texts[name]["template"] and texts[name]["missing"], name
    for name in NEW:
        for value in (None, float("nan"), 0, 0.5, 1.0):
            text = explain.reason_text(name, value)
            assert text and name not in text and len(text) <= explain.MAX_REASON_CHARS, name


def test_reasons_show_counts_not_logarithms() -> None:
    assert set(LOG_COUNT_FEATURES) == {n for n in NEW if n.endswith("_log")}
    for name in LOG_COUNT_FEATURES:
        assert explain.reason_text(name, math.log1p(12)).startswith("12 "), name
        assert explain.reason_text(name, None) == load_descriptions()[name]["missing"]
    factor = explain.make_factor("ig_near_tests_log", math.log1p(12), 0.4)
    assert factor.value == pytest.approx(math.log(13))  # the model's own number


# --- adapter and batch path ------------------------------------------------------------------


def test_adapter_from_the_import_map() -> None:
    files = {"package.json", "src/a.ts", "src/b.ts", "src/a.test.ts"}
    graph = assemble(
        files,
        {
            "src/b.ts": (ImportRef("./a", IMPORT), ImportRef("./gone", IMPORT)),
            "src/a.test.ts": (ImportRef("./b", IMPORT),),
        },
        {},
        graph_settings(),
    )
    changed = ["src/a.ts"]
    got = connected_tests(graph, linked_tests(graph, changed, 10), iter(changed))
    assert got == ConnectedTests(
        files=frozenset(files),
        test_files=frozenset({"src/a.test.ts"}),
        changed=frozenset(changed),
        distances={"src/a.test.ts": 2},
        unresolved=1,
        internal_imports=3,
        unlinked_changed=0,
        changed_sources=1,
    )
    row = row_for(got)
    assert row["ig_nearest_distance"] == 2 and row["ig_unresolved_share"] == pytest.approx(1 / 3)


class _NoQueries:
    """A connection that fails the test on any use."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"unexpected database use: {name}")


def test_batch_path_takes_an_optional_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    targets = [target(1), target(2, head_sha="y")]
    keys = [(t.run_id, t.attempt, t.job_id) for t in targets]
    ambiguous_history = TestHistory([*HISTORY_ROWS, *rows(("x.test.ts", 1, True), start=50)])
    calls: list[str] = []

    def fake(name: str, result: Any) -> None:
        def load(*args: Any, **kwargs: Any) -> Any:
            calls.append(name)
            return result

        monkeypatch.setattr(loader, name, load)

    fake("load_targets", targets)
    fake("load_files", {(1, "x"): CHANGED, (1, "y"): CHANGED})
    for name in (
        "load_series",
        "load_series_by_os",
        "load_test_files",
        "load_durations",
        "load_frameworks",
    ):
        fake(name, {})
    fake("load_test_history", {loader.series_key_of(targets[0]): ambiguous_history})
    conn: Any = _NoQueries()

    plain = compute_features_batch(conn, keys, S)
    plain_calls = list(calls)
    assert [plain[k]["ig_map_missing"] for k in keys] == [1, 1]
    assert all(plain[k][n] is None for k in keys for n in NEW if n != "ig_map_missing")

    two = replace(
        BASE,
        files=BASE.files | {"packages/q/src/x.test.ts"},
        test_files=TESTS | {"packages/q/src/x.test.ts"},
    )
    calls.clear()
    report: dict[tuple[int, int, int], int] = {}
    mapped = compute.compute_features_batch(
        conn, keys, S, connected={(1, "x"): two}, ambiguous_paths=report
    )
    assert calls == plain_calls  # the mapping adds no query
    assert mapped[keys[0]]["ig_map_missing"] == 0
    assert mapped[keys[0]]["igh_history_share"] == 1.0
    assert mapped[keys[1]]["ig_map_missing"] == 1  # no entry for this commit
    assert report == {keys[0]: 1}
    old = [n for n in feature_names(S) if not n.startswith(PREFIXES)]
    assert all(pick(mapped[k], old) == pick(plain[k], old) for k in keys)
