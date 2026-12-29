"""The reading half of the go or no-go check: small local clones, a small dataset, no network."""

from __future__ import annotations

import dataclasses
import os
import subprocess
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import psycopg
import pyarrow as pa
import pytest
from testing_expert.dataset import write_dataset
from testing_expert.gate import collect
from testing_expert.gate.settings import GateSettings, load_gate_settings
from testing_expert.graph.build import ImportCache
from testing_expert.graph.repo_source import GitError, RepoSource, clone
from testing_expert.graph.settings import GraphSettings, get_settings

FILES = {
    "package.json": '{"name": "demo"}',
    "src/a.ts": "export const a = 1",
    "src/b.ts": "import {a} from './a'\nexport const b = a",
    "test/b.test.ts": "import {b} from '../src/b'",
    "test/far.test.ts": "export {}",
}
GONE = "f" * 40


class Repo:
    """A throwaway repository; `commit` writes files and returns the commit id."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")

    def git(self, *args: str) -> str:
        who = {
            f"GIT_{role}_{key}": value
            for role in ("AUTHOR", "COMMITTER")
            for key, value in (("NAME", "t"), ("EMAIL", "t@example.invalid"))
        }
        env = {**os.environ, **who, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        command = ["git", "-C", str(self.root), *args]
        done = subprocess.run(command, check=True, capture_output=True, text=True, env=env)
        return done.stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, content in files.items():
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def gate() -> GateSettings:
    return load_gate_settings()


@pytest.fixture
def graph(tmp_path: Path) -> GraphSettings:
    return dataclasses.replace(get_settings(), cache_dir=tmp_path / "cache")


@pytest.fixture
def cloned(tmp_path: Path, graph: GraphSettings) -> tuple[collect.CommitSource, dict[str, str]]:
    """A clone made before a pull request exists, whose commit is only reachable by its id."""
    repo = Repo(tmp_path / "remote")
    shas = {"root": repo.commit(FILES), "main": repo.commit({"src/a.ts": "export const a = 2"})}
    source = clone(repo.root.as_uri(), tmp_path / "clone.git", graph, "file")
    repo.git("checkout", "-q", "-b", "pr")
    shas["pr"] = repo.commit({"src/b.ts": "import {a} from './a'\nexport const b = a + 1"})
    repo.git("update-ref", "refs/pull/1/head", shas["pr"])
    repo.git("checkout", "-q", "main")
    repo.git("branch", "-q", "-D", "pr")
    return collect.CommitSource.of(source), shas


def test_missing_commits_are_fetched_by_id_and_the_rest_counted(
    cloned: tuple[collect.CommitSource, dict[str, str]], gate: GateSettings
) -> None:
    source, shas = cloned
    assert source.present([*shas.values(), GONE]) == {shas["root"], shas["main"]}
    maps, reasons, calls = collect.map_commits(source, [*shas.values(), GONE], gate, seed=1)
    # The first call fails and names the commit that is gone; the second fetches the other one.
    assert calls == 2
    assert reasons == {GONE: collect.NO_SHA, shas["root"]: collect.NO_PARENT}
    assert maps[shas["main"]].reached_tests == {"test/b.test.ts": 2}
    assert maps[shas["pr"]].reached_tests == {"test/b.test.ts": 1}
    assert maps[shas["pr"]].changed == {"src/b.ts"}


def test_fetching_stays_within_its_limits(
    cloned: tuple[collect.CommitSource, dict[str, str]], gate: GateSettings
) -> None:
    source, shas = cloned
    none = dataclasses.replace(gate, fetch_max_commits=0)
    _, reasons, calls = collect.map_commits(source, [shas["pr"]], none, seed=1)
    assert (reasons, calls) == ({shas["pr"]: collect.NOT_FETCHED}, 0)
    one = dataclasses.replace(gate, fetch_max_calls=1)
    assert source.fetch_commits([GONE, shas["pr"]], one) == (1, {shas["pr"]})
    with pytest.raises(GitError):
        source.present(["--upload-pack=x"])


def test_a_few_lost_commits_do_not_stop_the_others(
    tmp_path: Path, graph: GraphSettings, gate: GateSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """3% of a full sample of one repo is gone on the remote; every other commit is asked for."""
    source = collect.CommitSource(tmp_path, graph, "file")
    shas = [f"{i:040x}" for i in range(gate.fetch_max_commits)]
    lost = set(shas[:: 100 // 3])
    fetched: set[str] = set()

    def git(*args: str, stdin: bytes, **_: Any) -> bytes:
        asked = stdin.decode().split()
        for sha in asked:
            if sha in lost:  # like git, which names the first one only
                raise GitError(f"git failed (128): fatal: remote error: not our ref {sha}")
        fetched.update(asked)
        return b""

    monkeypatch.setattr(source, "_git", git)
    calls, left = source.fetch_commits(shas, gate)
    assert len(lost) >= 0.03 * len(shas)
    assert fetched == set(shas) - lost and not left
    assert calls <= gate.fetch_max_calls / 2

    # An error without a name still isolates the bad commit, by halving.
    def nameless(*args: str, stdin: bytes, **_: Any) -> bytes:
        if lost & set(stdin.decode().split()):
            raise GitError("git failed (128): the remote end hung up")
        fetched.update(stdin.decode().split())
        return b""

    fetched.clear()
    monkeypatch.setattr(source, "_git", nameless)
    source.fetch_commits(shas[:200], gate)
    assert fetched == set(shas[:200]) - lost


def test_sharing_paths_changes_no_field(
    cloned: tuple[collect.CommitSource, dict[str, str]],
) -> None:
    source, shas = cloned
    tests = collect.map_commit(source, shas["root"], shas["main"], ImportCache(), source.settings)
    # Every field gets a value of its own, so a field that is not copied cannot go unnoticed.
    numbers: dict[str, Any] = {
        f.name: i for i, f in enumerate(dataclasses.fields(tests), 3) if f.type == "int"
    }
    assert {"unlinked_changed", "changed_sources"} <= set(numbers)
    tests = dataclasses.replace(tests, **numbers)
    copy = collect._share_strings(tests, {})
    for field in dataclasses.fields(tests):
        assert getattr(copy, field.name) == getattr(tests, field.name), field.name


class NoTransaction:
    """Stands in for the connection; every query function is replaced in these tests."""

    def rollback(self) -> None:
        pass


def test_features_are_added_to_mapped_commits_only(
    cloned: tuple[collect.CommitSource, dict[str, str]],
    gate: GateSettings,
    graph: GraphSettings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source, shas = cloned

    def features(
        conn: Any, keys: list[tuple[int, int, int]], connected: dict[tuple[int, str], Any]
    ) -> dict[tuple[int, int, int], dict[str, Any]]:
        assert {sha for _, sha in connected} == {shas["main"], shas["pr"]}
        assert {repo for repo, _ in connected} == {7}
        return {
            k: {"ig_test_share": k[0] / 10, "px_folder_test_share": None, "h_x": 1} for k in keys
        }

    monkeypatch.setattr(collect, "compute_features_batch", features)
    monkeypatch.setattr(
        collect, "load_failed_files", lambda conn, jobs: {j: {"b.test.ts"} for j in jobs}
    )

    def open_repo(name: str, settings: GraphSettings) -> RepoSource:
        if name == "o/closed":
            raise GitError("not found")
        return source

    sample = pd.DataFrame(
        {
            "repo": ["o/r", "o/r", "o/r", "o/closed"],
            "sha": [shas["main"], shas["pr"], GONE, GONE],
            "failing": [True, False, True, True],
            "event": ["push", "pull_request", "pull_request", None],
            "run_id": [1, 2, 3, 4],
            "attempt": 1,
            "job_id": [11, 12, 13, 14],
            "failing_jobs": [(11, 21), None, (13,), (14,)],
        }
    )
    conn: Any = NoTransaction()
    rows, info = collect.add_features(
        conn, sample, {"o/r": 7, "o/closed": 8}, gate, graph, open_repo
    )
    assert list(rows["sha"]) == [shas["main"], shas["pr"]]
    assert list(rows["ig_test_share"]) == [0.1, 0.2]
    assert "h_x" not in rows
    assert rows["failing_test_changed"].tolist()[0] == "unchanged"
    assert rows["reach_failed"][0]["within_2"] == 1.0 and rows["reach_failed"][0]["within_1"] == 0.0
    assert rows["reach_average"][0]["any_distance"] == 0.5
    assert info["commits_without_a_map"] == {collect.NO_SHA: 1, collect.NO_REPO: 1}
    assert {(h["event"], h["outcome"], h["share"]) for h in info["map_hit_rate"]} == {
        ("push", "failing", 1.0),
        ("pull_request", "passing", 1.0),
        ("pull_request", "failing", 0.0),
        ("unknown", "failing", 0.0),
    }


def test_failing_test_changed_by_the_commit(
    cloned: tuple[collect.CommitSource, dict[str, str]], gate: GateSettings
) -> None:
    source, shas = cloned
    maps, _, _ = collect.map_commits(source, [shas["main"]], gate, seed=1)
    tests = dataclasses.replace(
        maps[shas["main"]], changed=frozenset({"test/b.test.ts"}), distances={"test/b.test.ts": 0}
    )
    described = collect.describe_failure(tests, ["test/b.test.ts"])
    assert described["failing_test_changed"] == "changed"
    assert described["reach_failed"] is None and described["reach_average"] is None
    assert collect.describe_failure(tests, ["nowhere.test.ts"])["failing_test_changed"] == "unknown"


def test_only_training_rows_leave_the_dataset(
    tmp_path: Path, gate: GateSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    n = 200
    times = pd.date_range("2026-01-01", periods=n, freq="h", tz="UTC")
    table = pa.table(
        {
            "run_id": list(range(n)), "attempt": [1] * n, "job_id": list(range(n)),
            "repo": ["o/r"] * n, "created_at": list(times), "series_key": ["test"] * n,
            "label": ["pass"] * n, "label_confidence": ["high"] * n,
            "rule_name": ["first_attempt_pass"] * n, "genuine_strict": [False] * n,
            "cs_files_changed": [1] * n, "h_consecutive_failures": [0] * n, "ht_x": [1.0] * n,
        }
    )  # fmt: skip
    folder = tmp_path / "data" / "datasets" / "testing" / gate.dataset
    write_dataset(table, folder, gate.dataset)
    asked: list[tuple[int, int]] = []

    def runs(conn: Any, keys: list[tuple[int, int]]) -> pd.DataFrame:
        asked.extend(keys)
        return pd.DataFrame(
            {
                "run_id": [k[0] for k in keys], "attempt": 1, "repo_id": 7,
                "sha": [f"s{k[0]}" for k in keys], "event": "push", "branch": "main",
                "workflow": "ci.yml", "default_branch": "main",
            }
        )  # fmt: skip

    latest: list[pd.Timestamp] = []

    class Model:
        def predict_proba(self, rows: pd.DataFrame) -> np.ndarray:
            latest.append(rows["created_at"].max())
            return np.full((len(rows), 3), 0.5)

    def fit(kind: str, past: pd.DataFrame, columns: list[str]) -> Model:
        assert columns == [
            "cs_files_changed",
            "h_consecutive_failures",
        ]  # the v4 columns: no ht_, ig_, igh_ or px_
        latest.append(past["created_at"].max())
        return Model()

    monkeypatch.setattr(collect, "load_runs", runs)
    conn: Any = NoTransaction()
    rows, boundary, info = collect.training_rows(conn, tmp_path, gate, fit)
    assert boundary == times[139]
    assert len(rows) == 140 and rows["created_at"].max() == boundary
    assert max(k[0] for k in asked) == 139 and max(latest) == boundary
    assert info["rows_never_read"] == 60
    assert rows["series"].unique().tolist() == ["ci.yml\x1ftest"]

    (folder / "rows.parquet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="manifest"):
        collect.training_rows(conn, tmp_path, gate, fit)


# --- the SQL (needs a database; skipped without one) -------------------------------------------

REPO = 987_654_322
CREATED = datetime(2030, 1, 1, tzinfo=UTC)


@pytest.fixture
def conn() -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(os.environ["DATABASE_URL"].replace("+psycopg", "")) as c:
        c.execute(
            "insert into raw.repos (id, full_name, default_branch) values (%s, 'x/gate', 'main')",
            (REPO,),
        )
        for n, (label, rule) in enumerate(
            [("pass", "first_attempt_pass"), ("unclear", "no_log"), ("not_test", "non_test_log")]
        ):
            run_id = REPO * 10 + n
            c.execute(
                "insert into raw.workflow_runs (run_id, attempt, repo_id, workflow_path, head_sha,"
                " head_branch, event, created_at) values (%s, 1, %s, 'ci.yml', %s, 'main', 'push',"
                " %s)",
                (run_id, REPO, f"sha{n}", CREATED),
            )
            c.execute(
                "insert into testing.labels (run_id, attempt, job_id, sub_label, rule_name,"
                " confidence, labelled_by, is_final, payload)"
                " values (%s, 1, %s, %s, %s, 'low', 'rule', true, '{}')",
                (run_id, run_id, label, rule),
            )
        yield c
        c.rollback()


@pytest.mark.integration
def test_queries(conn: psycopg.Connection[Any]) -> None:
    runs = collect.load_runs(conn, [(REPO * 10, 1), (-1, 1)])
    assert runs.iloc[0][["sha", "event", "branch", "workflow"]].tolist() == [
        "sha0", "push", "main", "ci.yml",
    ]  # fmt: skip
    unclear = collect.load_unclear(conn, pd.Timestamp(CREATED))
    assert {s for r, s in unclear if r == "x/gate"} == {"sha1", "sha2"}
    earlier = collect.load_unclear(conn, pd.Timestamp(CREATED) - pd.Timedelta(days=1))
    assert not {s for r, s in earlier if r == "x/gate"}
    assert collect.load_failed_files(conn, [-1]) == {}
