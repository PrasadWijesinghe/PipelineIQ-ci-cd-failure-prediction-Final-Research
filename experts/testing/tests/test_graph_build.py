"""Building, overlaying and surveying the map on small real Git repositories (no network)."""

import dataclasses
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from testing_expert.graph import __main__ as cli
from testing_expert.graph import repo_source
from testing_expert.graph.build import (
    ImportCache,
    build_graph,
    changed_paths,
    commit_changes,
    overlay,
)
from testing_expert.graph.extract import EXTRACTOR_VERSION
from testing_expert.graph.repo_source import (
    GitError,
    RepoSource,
    allowed_name,
    check_sha,
    clone,
    open_github,
)
from testing_expert.graph.settings import GraphSettings, get_settings, load_allowed_repos
from testing_expert.graph.survey import format_report, spread, survey_repo
from testing_expert.graph.types import FileChange, RepoGraph
from testing_expert.graph.walk import linked_tests

_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


class Repo:
    """A throwaway repository; `commit` writes files (None deletes) and returns the id."""

    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.git("config", "uploadpack.allowFilter", "true")
        self.git("config", "uploadpack.allowAnySHA1InWant", "true")

    def git(self, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.root), *args],
            check=True,
            capture_output=True,
            text=True,
            env=_ENV,
        )
        return done.stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, content in files.items():
            path = self.root / name
            if content is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")


FILES: dict[str, str | None] = {
    "package.json": json.dumps({"name": "demo", "scripts": {"postinstall": "touch PWNED"}}),
    "tsconfig.json": '{"extends": "./config/base.json"}',
    "config/base.json": '{"compilerOptions": {"paths": {"@/*": ["../src/*"]}}}',
    "src/math.ts": "export const add = 1",
    "src/sum.ts": "import {add} from './math.js'\nexport const sum = add",
    "src/other.ts": "export const other = 2",
    "src/__tests__/sum.ts": "import {sum} from '@/sum'",
    "test/other.test.js": "const o = require('../src/other')\nrequire('./nope')\nimport(o)",
    "test/fixtures/data.js": "require('../../src/math')",
}


def settings_for(tmp_path: Path) -> GraphSettings:
    return dataclasses.replace(get_settings(), cache_dir=tmp_path / "cache")


@pytest.fixture
def demo(tmp_path: Path) -> tuple[Repo, RepoSource, str]:
    repo = Repo(tmp_path / "demo")
    sha = repo.commit(FILES)
    return repo, RepoSource(repo.root / ".git", settings_for(tmp_path), "file"), sha


def same_map(a: RepoGraph, b: RepoGraph) -> None:
    for field in dataclasses.fields(RepoGraph):
        assert getattr(a, field.name) == getattr(b, field.name), field.name


def test_build(demo: tuple[Repo, RepoSource, str]) -> None:
    repo, source, sha = demo
    graph = build_graph(source, sha)
    assert graph.test_files == {"src/__tests__/sum.ts", "test/other.test.js"}
    assert graph.reverse["src/math.ts"] == {"src/sum.ts"}
    assert graph.reverse["src/sum.ts"] == {"src/__tests__/sum.ts"}
    assert (graph.unresolved, graph.internal_imports, graph.non_literal) == (1, 4, 1)
    links = linked_tests(graph, ["src/math.ts"], 10)
    assert dict(links.distances) == {"src/__tests__/sum.ts": 2}
    assert not list(repo.root.parent.rglob("PWNED"))  # nothing from the repo was run


def test_cache_is_by_blob_and_reused(
    demo: tuple[Repo, RepoSource, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo, source, sha = demo
    first = build_graph(source, sha)
    oid = repo.git("rev-parse", f"{sha}:src/sum.ts")
    cached = (
        source.settings.cache_dir
        / "imports"
        / f"v{EXTRACTOR_VERSION}"
        / "ts"
        / oid[:2]
        / f"{oid}.json"
    )
    assert json.loads(cached.read_text()) == [["./math.js", "import"]]

    def no_parse(*_: Any) -> None:
        raise AssertionError("parsed again")

    monkeypatch.setattr("testing_expert.graph.build.extract_file", no_parse)
    same_map(build_graph(source, sha), first)

    monkeypatch.undo()
    cached.write_text("[[broken")
    assert ImportCache(source.settings.cache_dir / "imports").get(oid, "ts") is None

    # The same blob under another set of files resolves differently: links are not cached.
    moved = repo.commit({"src/math.ts": None, "src/math.js": "export const add = 1"})
    assert build_graph(source, moved).reverse["src/math.js"] == {"src/sum.ts"}


def test_symlinks_are_skipped(demo: tuple[Repo, RepoSource, str]) -> None:
    repo, source, _ = demo
    os.symlink("/etc/passwd", repo.root / "src" / "link.ts")
    sha = repo.commit({})
    assert "src/link.ts" not in build_graph(source, sha).files
    assert source.diff(f"{sha}", sha) == []
    assert source.diff(repo.git("rev-parse", "HEAD~1"), sha) == []


def step(source: RepoSource, parent: str, sha: str) -> tuple[RepoGraph, RepoGraph, set[str]]:
    base = build_graph(source, parent)
    changes = commit_changes(source, sha, source.diff(parent, sha), base)
    return base, overlay(base, changes, source.settings), changed_paths(changes)


def test_overlay_added_and_modified_equals_a_full_build(
    demo: tuple[Repo, RepoSource, str],
) -> None:
    repo, source, parent = demo
    sha = repo.commit(
        {
            "test/nope.js": "module.exports = 1",
            "src/sum.ts": "import {other} from './other'\nexport const sum = other",
            "src/new.test.ts": "import '@/math'",
            "config/base.json": '{"compilerOptions": {"paths": {"@/*": ["../src/*"]}, "x": 1}}',
        }
    )
    base, graph, names = step(source, parent, sha)
    same_map(graph, build_graph(source, sha))
    assert graph.unresolved == 0  # the added file fixes a previously broken import
    assert graph.reverse["src/other.ts"] == {"src/sum.ts", "test/other.test.js"}
    assert base.reverse["src/math.ts"] == {"src/sum.ts"}  # the base map is not touched
    assert "src/new.test.ts" in linked_tests(graph, names, 10).distances


def test_overlay_config_change_moves_links(demo: tuple[Repo, RepoSource, str]) -> None:
    repo, source, parent = demo
    sha = repo.commit({"config/base.json": "{}"})
    _, graph, _ = step(source, parent, sha)
    same_map(graph, build_graph(source, sha))
    assert "src/sum.ts" not in graph.reverse


def test_overlay_removed_file_still_reaches_its_importers(
    demo: tuple[Repo, RepoSource, str],
) -> None:
    repo, source, parent = demo
    sha = repo.commit({"src/math.ts": None})
    _, graph, names = step(source, parent, sha)
    full = build_graph(source, sha)
    assert (graph.files, graph.unresolved) == (full.files, full.unresolved)
    assert "src/math.ts" not in graph.files
    assert dict(linked_tests(graph, names, 10).distances) == {"src/__tests__/sum.ts": 2}


def test_overlay_renamed_files(demo: tuple[Repo, RepoSource, str]) -> None:
    repo, source, parent = demo
    repo.git("mv", "src/math.ts", "src/maths.ts")
    repo.git("mv", "test/other.test.js", "test/moved.test.js")
    sha = repo.commit({})
    entries = source.diff(parent, sha)
    assert {(e.status, e.previous_path, e.path) for e in entries} == {
        ("renamed", "src/math.ts", "src/maths.ts"),
        ("renamed", "test/other.test.js", "test/moved.test.js"),
    }
    _, graph, names = step(source, parent, sha)
    assert graph.test_files == {"src/__tests__/sum.ts", "test/moved.test.js"}
    links = linked_tests(graph, names, 10)
    # src/sum.ts was not updated, so it (and its test) still depends on the old name.
    assert dict(links.distances) == {"src/__tests__/sum.ts": 2, "test/moved.test.js": 0}


def test_overlay_without_content_keeps_imports(demo: tuple[Repo, RepoSource, str]) -> None:
    _, source, sha = demo
    base = build_graph(source, sha)
    graph = overlay(
        base,
        [
            FileChange("src/sum.ts", "modified"),
            FileChange("src/total.ts", "renamed", previous_path="src/sum.ts"),
            FileChange("src/blank.ts", "added"),
        ],
        source.settings,
    )
    assert graph.reverse["src/math.ts"] == {"src/total.ts"}
    assert graph.reverse["src/sum.ts"] == {"src/__tests__/sum.ts"}
    assert "src/blank.ts" in graph.files


def test_blobless_clone_prefetches_in_one_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin = Repo(tmp_path / "origin")
    sha = origin.commit(FILES)
    settings = settings_for(tmp_path)
    source = clone(origin.root.as_uri(), tmp_path / "bare.git", settings, "file")
    oid = origin.git("rev-parse", f"{sha}:src/math.ts")
    assert oid in source.missing_blobs(sha)

    calls: list[list[str]] = []
    real = repo_source._run

    def spy(args: list[str], **kwargs: Any) -> bytes:
        calls.append(args)
        return real(args, **kwargs)

    monkeypatch.setattr(repo_source, "_run", spy)
    graph = build_graph(source, sha, cache=ImportCache())
    fetches = [c for c in calls if "fetch" in c]
    # One for the sources and configs together, one for the file named only by `extends`.
    assert len(fetches) == 2
    assert graph.reverse["src/math.ts"] == {"src/sum.ts"}
    assert oid not in source.missing_blobs(sha)
    assert source.read_blobs(sha, [oid], 1000) == {oid: b"export const add = 1"}
    assert source.read_blobs(sha, [oid], 3) == {oid: None}
    assert not (tmp_path / "bare.git" / "src").exists()  # no working tree

    origin.git("mv", "src/other.ts", "src/another.ts")
    later = origin.commit({"src/math.ts": "export const add = 3"})
    source.update()
    assert source.head() == later
    assert source.commits(5) == [(later, sha), (sha, None)]
    # Diffs, renames and the whole survey work while the new blobs are still missing.
    report = survey_repo(source, "o/r", 5, settings)
    assert (report["commits_usable"], report["failures"]) == (1, [])


def test_refuses_what_it_should(tmp_path: Path) -> None:
    for bad in ("HEAD", "a" * 39, "-" + "a" * 39, "A" * 40):
        with pytest.raises(GitError):
            check_sha(bad)
    allowed = load_allowed_repos()
    assert allowed_name("tanstack/QUERY", allowed) == "TanStack/query"
    for name in (
        "evil/repo",
        "https://github.com/vitejs/vite",
        "vitejs/vite/..",
        "--upload-pack=x",
    ):
        with pytest.raises(GitError):
            open_github(name, settings_for(tmp_path))
    repo = Repo(tmp_path / "r")
    repo.commit({"a.js": ""})
    with pytest.raises(GitError):  # a local path is not an https URL
        clone(repo.root.as_uri(), tmp_path / "c.git", settings_for(tmp_path), "https")
    assert not (tmp_path / "c.git").exists()


def test_git_environment_and_timeout(
    demo: tuple[Repo, RepoSource, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DIR", "/elsewhere")
    env = repo_source._environment("https")
    assert "GIT_DIR" not in env
    assert env["GIT_TERMINAL_PROMPT"] == "0"
    assert env["GIT_ALLOW_PROTOCOL"] == "https"
    assert env["HOME"] == os.devnull
    assert "credential.helper=" in repo_source._OPTIONS
    _, source, sha = demo
    source.settings = dataclasses.replace(source.settings, git_seconds=0.000001)
    with pytest.raises(GitError, match="took more than"):
        source.tree(sha)


def test_survey_and_command(
    demo: tuple[Repo, RepoSource, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, source, _ = demo
    repo.commit({"src/math.ts": "export const add = 4"})
    repo.commit({"README.md": "docs only"})
    repo.commit({"test/other.test.js": "require('../src/other')"})
    repo.commit({"src/other.ts": "export const other = 5", "test/other.test.js": "1"})

    report = survey_repo(source, "o/r", 10)
    assert (report["commits_selected"], report["commits_usable"]) == (2, 2)
    newest, older = report["commits"]
    assert (newest["reached_tests"], newest["reached_unchanged_tests"]) == (1, 0)
    assert (older["reached_unchanged_tests"], older["nearest_distance"]) == (1, 2)
    summary = report["summary"]
    assert summary["commits_reaching_a_test"] == 1.0
    assert summary["commits_reaching_an_unchanged_test"] == 0.5
    assert summary["share_of_tests_reached"]["median"] == 0.5
    assert summary["seconds_cold"]["max"] > 0 and summary["seconds_warm"]["max"] > 0
    assert "commits_reaching_a_test: 1.0" in format_report(report)

    monkeypatch.setattr(cli, "open_github", lambda name, settings: source)
    monkeypatch.setattr(cli, "get_settings", lambda: source.settings)
    out = tmp_path / "reports" / "r.json"
    assert cli.main(["survey", "--repo", "o/r", "--commits", "1", "--json", str(out)]) == 0
    assert json.loads(out.read_text())["commits_usable"] == 1
    assert "o/r: 1 usable" in capsys.readouterr().out

    monkeypatch.undo()
    assert cli.main(["survey", "--repo", "evil/repo"]) == 1


def test_spread() -> None:
    assert spread([]) is None
    values = spread([4, 1, 3, 2])
    assert values is not None
    assert (values["min"], values["median"], values["max"]) == (1, 2.5, 4)


def build_and_step(
    tmp_path: Path, files: dict[str, str | None], change: dict[str, str | None]
) -> tuple[RepoGraph, RepoGraph, set[str]]:
    """Commit `files`, then `change`; the overlay must equal the full build of the second."""
    repo = Repo(tmp_path / "r")
    parent = repo.commit(files)
    source = RepoSource(repo.root / ".git", settings_for(tmp_path), "file")
    sha = repo.commit(change)
    base, graph, names = step(source, parent, sha)
    same_map(graph, build_graph(source, sha))
    return base, graph, names


def reached(graph: RepoGraph, names: set[str]) -> dict[str, int]:
    return dict(linked_tests(graph, names, 10).distances)


def test_type_links_count_only_for_type_tests(tmp_path: Path) -> None:
    files: dict[str, str | None] = {
        "src/types.ts": "export type A = 1",
        "src/mid.ts": "import type {A} from './types'\nexport const m = 1",
        "src/a.test-d.ts": "import {m} from './mid'",
        "src/b.test.ts": "import {m} from './mid'",
        "src/c.test.ts": "import type {A} from './types'",
        "types/index.d.ts": '/// <reference path="./deep.d.ts" />\n',
        "types/deep.d.ts": "declare const d: number",
        "test/types/x.test.ts": "import {d} from '../../types'",
        "test/runtime.test.js": "require('../types')",
        "test/direct.test-d.ts": "import {m} from '../src/mid'",
    }
    change: dict[str, str | None] = {
        "src/types.ts": "export type A = 2",
        "types/deep.d.ts": "declare const d: string",
    }
    _, graph, names = build_and_step(tmp_path, files, change)
    assert graph.type_tests == {"src/a.test-d.ts", "test/types/x.test.ts", "test/direct.test-d.ts"}
    assert reached(graph, names) == {
        "src/a.test-d.ts": 2,
        "test/direct.test-d.ts": 2,
        "test/types/x.test.ts": 2,
    }
    # The runtime maps do not hold type links.
    assert "src/types.ts" not in graph.reverse
    assert graph.type_reverse["src/types.ts"] == {"src/mid.ts", "src/c.test.ts"}


def test_setup_files_of_runner_configs(tmp_path: Path) -> None:
    files: dict[str, str | None] = {
        "v/vitest.config.ts": "export default {test: {setupFiles: ['setup.ts']}}",
        "v/setup.ts": "import './helper'",
        "v/helper.ts": "",
        "v/src/a.test.ts": "1",
        "v/src/a.test-d.ts": "1",
        "j/package.json": json.dumps({"jest": {"globalSetup": "<rootDir>/global.js"}}),
        "j/global.js": "",
        "j/a.test.js": "",
        "k/jest.config.json": json.dumps({"setupFilesAfterEnv": ["<rootDir>/after", "a-package"]}),
        "k/after.js": "",
        "k/a.test.js": "",
        "m/.mocharc.yml": "require:\n  - test/fixtures.js\n  - ts-node/register\n",
        "m/test/fixtures.js": "",
        "m/test/a.test.js": "",
        "n/.mocharc.json": json.dumps({"file": "first.js", "require": "second"}),
        "n/first.js": "",
        "n/second.js": "",
        "n/test/a.test.js": "",
        "other/a.test.js": "",
    }
    change: dict[str, str | None] = {"v/helper.ts": "export const h = 1"}
    _, graph, names = build_and_step(tmp_path, files, change)
    assert reached(graph, names) == {"v/src/a.test.ts": 2}  # type tests load no setup file
    for setup, tests in (
        ("j/global.js", {"j/a.test.js"}),
        ("k/after.js", {"k/a.test.js"}),
        ("m/test/fixtures.js", {"m/test/a.test.js"}),
        ("n/first.js", {"n/test/a.test.js"}),
        ("n/second.js", {"n/test/a.test.js"}),
    ):
        assert graph.reverse[setup] == tests, setup
    assert graph.unresolved == 0


@pytest.mark.parametrize(
    "change",
    [
        {"vitest.config.ts": "export default {test: {setupFiles: ['two.ts']}}"},
        {"vitest.config.ts": None},
        {".mocharc.yml": "require: two.ts"},
        {".mocharc.yml": None},
        {"one.ts": None},
        {"one.ts": "export const x = 2", "test/new.test.ts": "1"},
    ],
)
def test_overlay_of_setup_changes(tmp_path: Path, change: dict[str, str | None]) -> None:
    files: dict[str, str | None] = {
        "vitest.config.ts": "export default {test: {setupFiles: './one.ts'}}",
        ".mocharc.yml": "require: one.ts",
        "one.ts": "export const x = 1",
        "two.ts": "",
        "test/a.test.ts": "1",
    }
    repo = Repo(tmp_path / "r")
    parent = repo.commit(files)
    source = RepoSource(repo.root / ".git", settings_for(tmp_path), "file")
    sha = repo.commit(change)
    _, graph, names = step(source, parent, sha)
    full = build_graph(source, sha)
    if "one.ts" in change and change["one.ts"] is None:
        # A removed setup file still reaches the tests that loaded it.
        assert reached(graph, names) == {"test/a.test.ts": 1}
    else:
        same_map(graph, full)


def test_components_link_both_ways(tmp_path: Path) -> None:
    files: dict[str, str | None] = {
        "src/util.ts": "export const u = 1",
        "src/C.vue": "<script setup lang='ts'>\nimport {u} from './util'\n</script>",
        "src/D.svelte": "<script>\nimport C from './C.vue'\n</script>",
        "test/d.test.ts": "import D from '../src/D.svelte'",
        "test/samples/main.svelte": "<script>let a</script>",
    }
    change: dict[str, str | None] = {"src/util.ts": "export const u = 2"}
    _, graph, names = build_and_step(tmp_path, files, change)
    assert reached(graph, names) == {"test/d.test.ts": 3}
    assert graph.test_files == {"test/d.test.ts"}


def test_unlinked_changed_code_is_counted(tmp_path: Path) -> None:
    files: dict[str, str | None] = {
        "src/a.ts": "",
        "src/types.ts": "",
        "src/t.test-d.ts": "import type {T} from './types'",
        "a.test.ts": "import './src/a'",
        "play/main.js": "",
        "play/gone.js": "",
    }
    change: dict[str, str | None] = {
        "src/a.ts": "1",
        "src/types.ts": "1",
        "play/main.js": "1",
        "play/gone.js": None,
        "a.test.ts": "import './src/a' // 1",
        "README.md": "x",
    }
    _, graph, names = build_and_step(tmp_path, files, change)
    links = linked_tests(graph, names, 10)
    assert (links.changed_sources, links.unlinked_changed) == (3, 1)


def test_files_over_the_time_budget_are_counted(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "r")
    parent = repo.commit({"a.test.js": "require('./slow')", "slow.js": "import {" * 25_000})
    settings = dataclasses.replace(settings_for(tmp_path), max_parse_seconds=0.05)
    source = RepoSource(repo.root / ".git", settings, "file")
    sha = repo.commit({"b.js": "import {" * 25_001})
    cache = ImportCache(tmp_path / "imports")
    assert build_graph(source, parent, cache=cache).unreadable_files == {"slow.js"}
    base, graph, _ = step(source, parent, sha)
    assert graph.unreadable_files == {"slow.js", "b.js"}
    same_map(graph, build_graph(source, sha))
    # Nothing over the budget is remembered on disk: another machine may manage it.
    assert len(list((tmp_path / "imports").rglob("*.json"))) == 1
