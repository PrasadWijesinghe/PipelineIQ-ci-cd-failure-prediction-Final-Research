"""Reads the dataset, the database and the clones for the check. The only module with I/O.

Only rows of the training period are used for any query: the calibration and test rows of the
dataset are dropped right after the split, and every later step refuses them again.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import psycopg

from ..dataset import verify_manifest
from ..features import compute_features_batch
from ..features.connected import PREFIXES, ConnectedTests, connected_tests
from ..graph.build import ImportCache, build_graph, changed_paths, commit_changes, overlay
from ..graph.repo_source import GitError, RepoSource, check_sha, open_github
from ..graph.settings import GraphSettings
from ..graph.walk import linked_tests
from ..model.compare_v5 import config_columns
from ..model.data import dataset_dir, feature_columns, load_dataset, temporal_split
from ..model.models import fit_model
from .analyse import reach_bands
from .settings import GateSettings
from .units import ROW_COLUMNS, Commits, check_training_only, collapse, match_controls
from .v4_scores import Fit, v4_out_of_fold

logger = logging.getLogger(__name__)

_CHUNK = 20_000
_LOST = re.compile(r"not our ref ([0-9a-f]{40})")
NO_SHA, NO_PARENT, NO_MAP = "commit not in the clone", "no parent commit", "map failed"
NO_REPO = "repository not available"
NOT_FETCHED = "not fetched (limit reached)"

_RUNS_SQL = """
select w.run_id, w.attempt, w.repo_id, w.head_sha, w.event, w.head_branch, w.workflow_path,
       r.default_branch
from raw.workflow_runs w join raw.repos r on r.id = w.repo_id
join unnest(%s::bigint[], %s::int[]) as k(run_id, attempt)
  on k.run_id = w.run_id and k.attempt = w.attempt
"""

# DEFAULT: a commit whose test job failed before any test ran (`non_test_log`) is not a known pass
# either, so it is left out of the passing commits together with the unclear ones.
_UNCLEAR_SQL = """
select distinct r.full_name, w.head_sha
from testing.labels l
join raw.workflow_runs w on w.run_id = l.run_id and w.attempt = l.attempt
join raw.repos r on r.id = w.repo_id
where l.labelled_by = 'rule' and (l.sub_label = 'unclear' or l.rule_name = 'non_test_log')
  and w.created_at <= %s
"""

_FAILED_FILES_SQL = """
select distinct job_id, file from testing.test_results
where job_id = any(%s) and outcome = 'failed' and coalesce(file, '') <> ''
"""


# --- database --------------------------------------------------------------------------------


def load_runs(conn: psycopg.Connection[Any], keys: Sequence[tuple[int, int]]) -> pd.DataFrame:
    """Commit, event, branch and workflow of each (run_id, attempt)."""
    rows: list[Any] = []
    for i in range(0, len(keys), _CHUNK):
        part = keys[i : i + _CHUNK]
        rows += conn.execute(_RUNS_SQL, ([k[0] for k in part], [k[1] for k in part])).fetchall()
    names = ["run_id", "attempt", "repo_id", "sha", "event", "branch", "workflow", "default_branch"]
    return pd.DataFrame(rows, columns=names)


def load_unclear(conn: psycopg.Connection[Any], boundary: pd.Timestamp) -> set[tuple[str, str]]:
    """(repo, sha) of training-period commits with a failed test job that has no usable label."""
    rows = conn.execute(_UNCLEAR_SQL, (boundary.to_pydatetime(),)).fetchall()
    return {(r[0], r[1]) for r in rows}


def load_failed_files(conn: psycopg.Connection[Any], jobs: Iterable[int]) -> dict[int, set[str]]:
    """Failed test files per job, as printed in its log."""
    out: dict[int, set[str]] = {}
    for job_id, file in conn.execute(_FAILED_FILES_SQL, (sorted(jobs),)).fetchall():
        out.setdefault(job_id, set()).add(file)
    return out


# --- git -------------------------------------------------------------------------------------


class CommitSource(RepoSource):
    """A clone that can also say which commits it holds and fetch the missing ones by id."""

    @classmethod
    def of(cls, source: RepoSource) -> CommitSource:
        """The same clone with the extra commands."""
        return cls(source.git_dir, source.settings, source.protocol)

    def present(self, shas: Iterable[str]) -> set[str]:
        """Those of `shas` that are commits in the clone."""
        wanted = sorted({check_sha(s) for s in shas})
        if not wanted:
            return set()
        out = self._git(
            "cat-file", "--batch-check", stdin="".join(f"{s}\n" for s in wanted).encode("ascii")
        )
        rows = (line.split() for line in out.decode("ascii", "replace").splitlines())
        return {r[0] for r in rows if len(r) == 3 and r[1] == "commit"}

    def first_parents(self, shas: Iterable[str]) -> dict[str, str]:
        """First parent of each commit; a commit without one is left out."""
        wanted = sorted({check_sha(s) for s in shas})
        if not wanted:
            return {}
        out = self._git(
            "rev-list", "--no-walk", "--parents", "--stdin",
            stdin="".join(f"{s}\n" for s in wanted).encode("ascii"),
        )  # fmt: skip
        rows = (line.split() for line in out.decode("ascii").splitlines())
        return {r[0]: r[1] for r in rows if len(r) > 1}

    def fetch_commits(self, shas: Sequence[str], settings: GateSettings) -> tuple[int, set[str]]:
        """Fetch commits by id in bulk. Returns the calls made and the commits never asked for.

        One commit that GitHub no longer has makes a whole call fail, but the error names it, so
        only that one is dropped and the rest is asked for again. An error without such a name
        splits the call in half.
        """
        wanted = [check_sha(s) for s in shas]
        size = settings.fetch_commits_per_call
        tried = wanted[: settings.fetch_max_commits]
        queue = [tried[i : i + size] for i in range(0, len(tried), size)]
        calls = 0
        while queue and calls < settings.fetch_max_calls:
            part = queue.pop(0)
            calls += 1
            try:
                self._git(
                    "fetch", "origin", "--no-tags", "--no-write-fetch-head",
                    "--recurse-submodules=no", "--filter=blob:none", "--stdin",
                    stdin="".join(f"{s}\n" for s in part).encode("ascii"),
                    timeout=self.settings.fetch_seconds,
                )  # fmt: skip
            except GitError as exc:
                lost = _LOST.search(str(exc))
                if lost and lost[1] in part:
                    part = [s for s in part if s != lost[1]]
                    queue += [part] if part else []
                    continue
                logger.info("fetch failed", extra={"commits": len(part), "error": str(exc)})
                if len(part) > 1:
                    half = len(part) // 2
                    queue += [part[:half], part[half:]]
        left = {s for part in queue for s in part}
        return calls, left | set(wanted[settings.fetch_max_commits :])


def map_commit(
    source: RepoSource, parent: str, sha: str, cache: ImportCache, settings: GraphSettings
) -> ConnectedTests:
    """The import map of the first parent with the commit laid over it, walked to the tests."""
    base = build_graph(source, parent, settings, cache)
    changes = commit_changes(source, sha, source.diff(parent, sha), base, settings)
    names = changed_paths(changes)
    graph = overlay(base, changes, settings)
    return connected_tests(graph, linked_tests(graph, names, settings.max_depth), names)


def _share_strings(tests: ConnectedTests, known: dict[str, str]) -> ConnectedTests:
    """The same data with one copy of each path, so many commits of a repo fit in memory."""

    def one(path: str) -> str:
        return known.setdefault(path, path)

    return replace(
        tests,
        files=frozenset(map(one, tests.files)),
        test_files=frozenset(map(one, tests.test_files)),
        changed=frozenset(map(one, tests.changed)),
        distances={one(p): d for p, d in tests.distances.items()},
    )


def map_commits(
    source: CommitSource, shas: Sequence[str], gate: GateSettings, seed: int
) -> tuple[dict[str, ConnectedTests], dict[str, str], int]:
    """Maps per commit, the reason for each commit without one, and the fetch calls made."""
    wanted = sorted(set(shas))
    missing = sorted(set(wanted) - source.present(wanted))
    calls, left = 0, set[str]()
    if missing:
        # Shuffled, so a reached limit cuts failing and passing commits alike.
        np.random.default_rng(seed).shuffle(missing)
        calls, left = source.fetch_commits(missing, gate)
    here = source.present(wanted)
    parents = source.first_parents(here)
    cache = ImportCache(source.settings.cache_dir / "imports")
    paths: dict[str, str] = {}
    maps: dict[str, ConnectedTests] = {}
    reasons: dict[str, str] = {}
    for sha in wanted:
        if sha not in here:
            reasons[sha] = NOT_FETCHED if sha in left else NO_SHA
        elif sha not in parents:
            reasons[sha] = NO_PARENT
        else:
            try:
                tests = map_commit(source, parents[sha], sha, cache, source.settings)
                maps[sha] = _share_strings(tests, paths)
            except (GitError, OSError, ValueError) as exc:
                logger.warning("commit not mapped", extra={"sha": sha, "error": str(exc)[:300]})
                reasons[sha] = NO_MAP
        if (len(maps) + len(reasons)) % 100 == 0:
            logger.info("mapping", extra={"done": len(maps) + len(reasons), "of": len(wanted)})
    return maps, reasons, calls


# --- the run ---------------------------------------------------------------------------------


@dataclass
class Collected:
    """What `analyse` needs, plus facts for the report."""

    sample: pd.DataFrame
    commits: Commits
    boundary: pd.Timestamp
    info: dict[str, Any]


def training_rows(
    conn: psycopg.Connection[Any], root: Path, gate: GateSettings, fit: Fit = fit_model
) -> tuple[pd.DataFrame, pd.Timestamp, dict[str, Any]]:
    """Job rows of the training period with their commit and out-of-fold v4 score."""
    if not verify_manifest(dataset_dir(gate.dataset, root)):
        raise ValueError(f"dataset {gate.dataset} does not match its manifest")
    df, manifest = load_dataset(gate.dataset, root)
    train, calibration, test = temporal_split(df)
    boundary = train["created_at"].max()
    info: dict[str, Any] = {
        "dataset": gate.dataset,
        "dataset_sha256": manifest["files"]["rows.parquet"]["sha256"],
        "training_period_ends": boundary.isoformat(),
        "training_rows": len(train),
        "rows_never_read": len(calibration) + len(test),
    }
    columns = config_columns(feature_columns(df), "v4")
    del df, calibration, test
    check_training_only(train["created_at"], boundary)
    keys = train[["run_id", "attempt"]].drop_duplicates()
    runs = load_runs(conn, [(int(a), int(b)) for a, b in keys.itertuples(index=False)])
    train = train.merge(runs, on=["run_id", "attempt"], how="left", validate="many_to_one")
    found = train["sha"].notna()
    info["rows_without_a_run_in_the_database"] = int((~found).sum())
    train = train[found].reset_index(drop=True)
    train["repo_id"] = train["repo_id"].astype("int64")
    logger.info("scoring", extra={"rows": len(train)})
    train["v4_score"] = v4_out_of_fold(train, columns, fit)
    train["series"] = train["workflow"].fillna("") + "\x1f" + train["series_key"]
    train["changed_files"] = train["cs_files_changed"]
    train["failures_before"] = train["h_consecutive_failures"]
    return train, boundary, info


def describe_failure(tests: ConnectedTests, printed: Iterable[str]) -> dict[str, Any]:
    """Was a failing test file changed by the commit, and how far are the failing ones away?"""
    mapped = {c[0] for p in printed if len(c := tests.candidates(p)) == 1}
    status = "unknown"
    if mapped:
        status = "changed" if mapped & tests.changed else "unchanged"
    failed = reach_bands(tests.distances, sorted(mapped - tests.changed))
    average = reach_bands(tests.distances, sorted(tests.test_files - tests.changed))
    return {
        "failing_test_changed": status,
        "reach_failed": failed,
        "reach_average": average if failed else None,
    }


def _hit_rates(sample: pd.DataFrame) -> list[dict[str, Any]]:
    """Share of the sampled commits with a map, by event type and outcome."""
    out = []
    events = sample.assign(event=sample["event"].fillna("unknown"))
    for (event, failing), rows in events.groupby(["event", "failing"], sort=True):
        mapped = int(rows["mapped"].sum())
        out.append(
            {
                "event": str(event),
                "outcome": "failing" if failing else "passing",
                "commits": len(rows),
                "mapped": mapped,
                "share": mapped / len(rows),
            }
        )
    return out


def add_features(
    conn: psycopg.Connection[Any],
    sample: pd.DataFrame,
    repo_ids: dict[str, int],
    gate: GateSettings,
    graph: GraphSettings,
    open_repo: Callable[[str, GraphSettings], RepoSource] = open_github,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """The sampled commits that have an import map, with their ig_, igh_ and px_ features."""
    parts: list[pd.DataFrame] = []
    reasons: Counter[str] = Counter()
    fetch_calls = 0
    for name, rows in sample.groupby("repo", sort=True):
        repo = str(name)
        rows = rows.reset_index(drop=True)
        logger.info("repository", extra={"repo": repo, "commits": len(rows)})
        try:
            source = CommitSource.of(open_repo(repo, graph))
            maps, missed, calls = map_commits(source, list(rows["sha"]), gate, gate.seed)
        except (GitError, OSError) as exc:
            logger.warning("repository skipped", extra={"repo": repo, "error": str(exc)[:300]})
            maps, missed, calls = {}, dict.fromkeys(rows["sha"], NO_REPO), 0
        fetch_calls += calls
        reasons.update(missed.values())
        rows["mapped"] = rows["sha"].isin(maps)
        if maps:
            rows = _with_features(conn, rows, maps, repo_ids[repo])
        parts.append(rows)
        conn.rollback()  # do not keep a transaction open while the next repo is cloned
    joined = pd.concat(parts, ignore_index=True) if parts else sample.assign(mapped=False)
    info = {
        "sampled_commits": len(joined),
        "mapped_commits": int(joined["mapped"].sum()),
        "commits_without_a_map": dict(reasons),
        "map_hit_rate": _hit_rates(joined),
        "fetch_calls": fetch_calls,
    }
    return joined[joined["mapped"].astype(bool)].reset_index(drop=True), info


def _with_features(
    conn: psycopg.Connection[Any],
    rows: pd.DataFrame,
    maps: dict[str, ConnectedTests],
    repo_id: int,
) -> pd.DataFrame:
    mapped = rows[rows["mapped"]]
    keys = {
        i: (int(r.run_id), int(r.attempt), int(r.job_id))
        for i, r in zip(mapped.index, mapped.itertuples(), strict=True)
    }
    connected = {(repo_id, sha): tests for sha, tests in maps.items()}
    features = compute_features_batch(conn, list(keys.values()), connected=connected)
    jobs = {j for ids in mapped.loc[mapped["failing"], "failing_jobs"] for j in ids}
    printed = load_failed_files(conn, jobs) if jobs else {}
    extra: dict[int, dict[str, Any]] = {}
    for i, key in keys.items():
        row = features.get(key, {})
        extra[i] = {n: v for n, v in row.items() if n.startswith(PREFIXES)}
        if mapped.at[i, "failing"]:
            files = {f for j in mapped.at[i, "failing_jobs"] for f in printed.get(j, ())}
            extra[i].update(describe_failure(maps[str(mapped.at[i, "sha"])], files))
    return rows.join(pd.DataFrame.from_dict(extra, orient="index"))


def collect(
    conn: psycopg.Connection[Any], root: Path, gate: GateSettings, graph: GraphSettings
) -> Collected:
    """Everything `analyse` needs, for the real run."""
    train, boundary, info = training_rows(conn, root, gate)
    commits = collapse(train[list(ROW_COLUMNS)], boundary, load_unclear(conn, boundary))
    conn.rollback()
    sample, matching = match_controls(commits, gate)
    default = train.drop_duplicates("repo").set_index("repo")["default_branch"]
    other = sample["branch"].notna() & (sample["branch"] != sample["repo"].map(default))
    sample["branch_group"] = (sample["repo"] + ":" + sample["branch"].fillna("")).where(other, None)
    ids = train.drop_duplicates("repo").set_index("repo")["repo_id"]
    repo_ids = {str(r): int(i) for r, i in ids.items()}
    del train
    mapped, maps = add_features(conn, sample, repo_ids, gate, graph)
    return Collected(mapped, commits, boundary, {**info, **commits.counts, **matching, **maps})
