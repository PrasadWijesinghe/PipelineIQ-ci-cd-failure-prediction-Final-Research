"""Unit tests for Dependency Expert pre-execution features and descriptions alignment."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest
import yaml
from dependency_expert.features.pre_execution import (
    PRE_EXECUTION_FEATURE_COLUMNS,
    RepoHistoryStats,
    extract_pre_execution_features,
)

from shared.contracts import CommitContext, FileTag

DESCRIPTIONS_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "dependency_expert"
    / "features"
    / "descriptions.yaml"
)
FIXTURE_CONTEXT_PATH = Path(__file__).resolve().parent / "fixtures" / "commit_context.json"


@dataclass(frozen=True)
class _FakeChangedFile:
    path: str
    tags: frozenset[FileTag] = frozenset()
    patch: str | None = None
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class _FakeSnapshot:
    path: str
    tag: FileTag
    base_content: str | None = None
    head_content: str | None = None


@dataclass(frozen=True)
class _FakeWorkflowJob:
    node_versions: tuple[str, ...] = ()
    commands: tuple[str, ...] = ()
    runs_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class _FakeCommitContext:
    changed_files: tuple[_FakeChangedFile, ...] = ()
    snapshots: tuple[_FakeSnapshot, ...] = ()
    workflow_jobs: tuple[_FakeWorkflowJob, ...] = ()
    branch: str = "main"
    event: str = "push"

    def files_with(self, tag: FileTag) -> list[_FakeChangedFile]:
        return [f for f in self.changed_files if tag in f.tags]


def _make_context(
    *,
    changed_files: tuple[_FakeChangedFile, ...] = (),
    snapshots: tuple[_FakeSnapshot, ...] = (),
    workflow_jobs: tuple[_FakeWorkflowJob, ...] = (),
    branch: str = "main",
    event: str = "push",
) -> CommitContext:
    return cast(
        CommitContext,
        _FakeCommitContext(
            changed_files=changed_files,
            snapshots=snapshots,
            workflow_jobs=workflow_jobs,
            branch=branch,
            event=event,
        ),
    )


def test_feature_columns_schema_and_empty_defaults() -> None:
    features = extract_pre_execution_features(_make_context())

    assert len(PRE_EXECUTION_FEATURE_COLUMNS) == 34
    assert len(set(PRE_EXECUTION_FEATURE_COLUMNS)) == 34
    assert tuple(features.keys()) == PRE_EXECUTION_FEATURE_COLUMNS

    # Missing runtime and historical signals must stay None, never 0 or -1.
    for key in (
        "node_major_min",
        "node_major_max",
        "node_major_spread",
        "repo_dep_fail_rate_30d",
        "repo_dep_fail_rate_90d",
        "recent_dep_failure_streak",
        "hours_since_last_dep_failure",
        "touched_previously_failing_pkg",
    ):
        assert features[key] is None

    assert features["manifest_files_changed"] == 0
    assert features["lockfiles_changed_count"] == 0
    assert features["node_version_count"] == 0
    assert features["is_pull_request"] == 0
    assert features["is_dependency_bot_branch"] == 0


def test_snapshot_diff_semver_and_manifest_sections() -> None:
    base_pkg = {
        "name": "demo-app",
        "engines": {"node": ">=18"},
        "scripts": {"test": "vitest", "postinstall": "node scripts/setup.js"},
        "dependencies": {
            "axios": "^1.5.0",
            "lodash": "^4.17.20",
            "old-pkg": "^1.0.0",
            "stay-same": "^2.1.0",
            "downgraded": "^3.0.0",
            "ranged": ">=16.0.0 || >=18.1.0",
        },
        "devDependencies": {
            "typescript": "^5.3.0",
        },
        "peerDependencies": {
            "react": "^18.2.0",
        },
        "overrides": {"minimist": "1.2.6"},
    }
    head_pkg = {
        "name": "demo-app",
        "engines": {"node": ">=20"},
        "scripts": {"test": "vitest run", "postinstall": "node scripts/setup-v2.js"},
        "dependencies": {
            "axios": "^2.0.0",  # major
            "lodash": "^4.17.21",  # patch
            "stay-same": "^2.1.0",  # unchanged
            "downgraded": "^2.9.0",  # downgrade ignored for bump counters
            "ranged": ">=16.0.0 || >=18.2.0",  # minor
            "new-unpinned": "workspace:*",  # added + unpinned
            "git-lib": "git+https://github.com/org/lib.git",  # added + unpinned
        },
        "devDependencies": {
            "typescript": "^5.4.0",  # minor
        },
        "peerDependencies": {
            "react": "^19.0.0",  # major + peer changed
        },
        "overrides": {"minimist": "1.2.8"},
    }

    ctx = _make_context(
        changed_files=(
            _FakeChangedFile(
                path="package.json",
                tags=frozenset({FileTag.PACKAGE_MANIFEST}),
                additions=12,
                deletions=9,
            ),
        ),
        snapshots=(
            _FakeSnapshot(
                path="package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content=json.dumps(base_pkg),
                head_content=json.dumps(head_pkg),
            ),
        ),
    )

    feats = extract_pre_execution_features(ctx)

    assert feats["manifest_files_changed"] == 1
    assert feats["deps_added_count"] == 2
    assert feats["deps_removed_count"] == 1
    assert feats["deps_updated_count"] == 6  # axios, lodash, downgraded, ranged, typescript, react
    assert feats["major_version_bumps"] == 2  # axios, react
    assert feats["minor_version_bumps"] == 2  # ranged, typescript
    assert feats["patch_version_bumps"] == 1  # lodash
    assert feats["wildcard_or_git_spec_added"] == 2  # workspace:*, git+...
    assert feats["peer_deps_changed_count"] == 1
    assert feats["engines_field_changed"] == 1
    assert feats["overrides_or_resolutions_changed"] == 1
    assert feats["lifecycle_scripts_changed"] == 1
    assert feats["manifest_lines_added"] == 12
    assert feats["manifest_lines_deleted"] == 9
    assert feats["manifest_changed_without_lockfile"] == 1
    assert feats["lockfile_changed_without_manifest"] == 0


def test_lifecycle_script_only_for_install_hooks_and_pnpm_overrides() -> None:
    base_pkg = {
        "scripts": {"test": "jest", "build": "tsc"},
        "pnpm": {"overrides": {"esbuild": "0.19.0"}},
    }
    head_pkg = {
        "scripts": {"test": "vitest", "build": "vite build"},
        "pnpm": {"overrides": {"esbuild": "0.20.0"}},
    }

    ctx = _make_context(
        changed_files=(
            _FakeChangedFile(path="package.json", tags=frozenset({FileTag.PACKAGE_MANIFEST})),
        ),
        snapshots=(
            _FakeSnapshot(
                path="package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content=json.dumps(base_pkg),
                head_content=json.dumps(head_pkg),
            ),
        ),
    )

    feats = extract_pre_execution_features(ctx)
    assert feats["lifecycle_scripts_changed"] == 0
    assert feats["overrides_or_resolutions_changed"] == 1
    assert feats["engines_field_changed"] == 0


def test_multiple_manifests_aggregate_counts_and_max_flags() -> None:
    root_base = {"engines": {"node": ">=18"}, "dependencies": {"zod": "^3.22.0"}}
    root_head = {"engines": {"node": ">=20"}, "dependencies": {"zod": "^3.23.0"}}
    pkg_base: dict[str, dict[str, str]] = {"dependencies": {}}
    pkg_head = {"dependencies": {"express": "^4.19.0"}}

    ctx = _make_context(
        changed_files=(
            _FakeChangedFile(
                path="package.json",
                tags=frozenset({FileTag.PACKAGE_MANIFEST}),
                additions=3,
                deletions=2,
            ),
            _FakeChangedFile(
                path="apps/api/package.json",
                tags=frozenset({FileTag.PACKAGE_MANIFEST}),
                additions=2,
                deletions=0,
            ),
        ),
        snapshots=(
            _FakeSnapshot(
                path="package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content=json.dumps(root_base),
                head_content=json.dumps(root_head),
            ),
            _FakeSnapshot(
                path="apps/api/package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content=json.dumps(pkg_base),
                head_content=json.dumps(pkg_head),
            ),
        ),
    )

    feats = extract_pre_execution_features(ctx)
    assert feats["manifest_files_changed"] == 2
    assert feats["deps_added_count"] == 1
    assert feats["deps_updated_count"] == 1
    assert feats["minor_version_bumps"] == 1
    assert feats["engines_field_changed"] == 1
    assert feats["manifest_lines_added"] == 5
    assert feats["manifest_lines_deleted"] == 2


def test_invalid_json_snapshot_falls_back_to_filtered_patch() -> None:
    patch = "\n".join(
        [
            "--- a/package.json",
            "+++ b/package.json",
            "@@ -1,12 +1,13 @@",
            '-  "name": "old-name",',
            '+  "name": "new-name",',
            '-  "version": "1.0.0",',
            '+  "version": "1.1.0",',
            '-  "test": "jest",',
            '+  "test": "vitest",',
            '-  "node": ">=18",',
            '+  "node": ">=20",',
            '-  "main": "dist/old.js",',
            '+  "main": "dist/new.js",',
            '-  "prisma": "^5.10.0",',
            '+  "prisma": "^6.0.0",',
            '+  "chalk": "latest",',
            '-  "removed-lib": "^1.2.3",',
            '+  "prepare": "husky install",',
            '   "engines": {',
            '   "overrides": {',
        ]
    )

    ctx = _make_context(
        changed_files=(
            _FakeChangedFile(
                path="package.json",
                tags=frozenset({FileTag.PACKAGE_MANIFEST}),
                patch=patch,
                additions=8,
                deletions=7,
            ),
        ),
        snapshots=(
            _FakeSnapshot(
                path="package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content="{not-json",
                head_content="{also-not-json",
            ),
        ),
    )

    hist = RepoHistoryStats(previously_failing_packages=frozenset({"prisma"}))
    feats = extract_pre_execution_features(ctx, history=hist)

    assert feats["deps_updated_count"] == 1  # prisma only
    assert feats["major_version_bumps"] == 1
    assert feats["deps_added_count"] == 1  # chalk
    assert feats["deps_removed_count"] == 1  # removed-lib
    assert feats["wildcard_or_git_spec_added"] == 1  # latest
    assert feats["engines_field_changed"] == 1
    assert feats["overrides_or_resolutions_changed"] == 1
    assert feats["lifecycle_scripts_changed"] == 1
    assert feats["touched_previously_failing_pkg"] == 1


@pytest.mark.parametrize(
    ("manifest_count", "lockfile_paths", "exp_m_no_l", "exp_l_no_m", "exp_multi"),
    [
        (0, ("package-lock.json",), 0, 1, 0),
        (1, (), 1, 0, 0),
        (1, ("pnpm-lock.yaml",), 0, 0, 0),
        (1, ("package-lock.json", "yarn.lock"), 0, 0, 1),
    ],
)
def test_lockfile_consistency_flags(
    manifest_count: int,
    lockfile_paths: tuple[str, ...],
    exp_m_no_l: int,
    exp_l_no_m: int,
    exp_multi: int,
) -> None:
    files: list[_FakeChangedFile] = [
        _FakeChangedFile(
            path=f"pkg-{i}/package.json",
            tags=frozenset({FileTag.PACKAGE_MANIFEST}),
        )
        for i in range(manifest_count)
    ]
    files.extend(
        _FakeChangedFile(
            path=lp,
            tags=frozenset({FileTag.LOCKFILE}),
            additions=10,
            deletions=4,
        )
        for lp in lockfile_paths
    )

    feats = extract_pre_execution_features(_make_context(changed_files=tuple(files)))
    assert feats["lockfiles_changed_count"] == len(lockfile_paths)
    assert feats["lockfile_lines_added"] == 10 * len(lockfile_paths)
    assert feats["lockfile_lines_deleted"] == 4 * len(lockfile_paths)
    assert feats["manifest_changed_without_lockfile"] == exp_m_no_l
    assert feats["lockfile_changed_without_manifest"] == exp_l_no_m
    assert feats["multiple_lockfiles_present"] == exp_multi


def test_runtime_and_ci_environment_features() -> None:
    ctx = _make_context(
        changed_files=(
            _FakeChangedFile(path="apps/web/.npmrc"),
            _FakeChangedFile(path=".github/workflows/ci.yml", tags=frozenset({FileTag.WORKFLOW})),
        ),
        workflow_jobs=(
            _FakeWorkflowJob(
                node_versions=("18.x", "20.11.0", "node-20", "4", "99"),
                commands=("npm ci", "npm test"),
                runs_on=("ubuntu-latest",),
            ),
            _FakeWorkflowJob(
                node_versions=("22",),
                commands=("pnpm install --frozen-lockfile",),
                runs_on=("windows-latest",),
            ),
        ),
        branch="dependabot/npm_and_yarn/axios-1.7.0",
        event="pull_request",
    )

    feats = extract_pre_execution_features(ctx)
    assert feats["node_version_count"] == 3  # 18, 20, 22 (4 and 99 filtered)
    assert feats["node_major_min"] == 18
    assert feats["node_major_max"] == 22
    assert feats["node_major_spread"] == 4
    assert feats["workflow_or_node_config_changed"] == 1
    assert feats["uses_frozen_lockfile_install"] == 1
    assert feats["has_windows_or_macos_runner"] == 1
    assert feats["is_dependency_bot_branch"] == 1
    assert feats["is_pull_request"] == 1


@pytest.mark.parametrize(
    "config_path",
    [".nvmrc", ".node-version", ".yarnrc.yml", "pnpm-workspace.yaml"],
)
def test_node_config_files_trigger_flag(config_path: str) -> None:
    ctx = _make_context(changed_files=(_FakeChangedFile(path=config_path),))
    feats = extract_pre_execution_features(ctx)
    assert feats["workflow_or_node_config_changed"] == 1


def test_single_node_version_has_zero_spread() -> None:
    ctx = _make_context(
        workflow_jobs=(
            _FakeWorkflowJob(
                node_versions=("20.x",),
                commands=("yarn install --immutable",),
                runs_on=("macos-14",),
            ),
        ),
        branch="renovate/react-19",
    )
    feats = extract_pre_execution_features(ctx)
    assert feats["node_version_count"] == 1
    assert feats["node_major_min"] == 20
    assert feats["node_major_max"] == 20
    assert feats["node_major_spread"] == 0
    assert feats["uses_frozen_lockfile_install"] == 1
    assert feats["has_windows_or_macos_runner"] == 1
    assert feats["is_dependency_bot_branch"] == 1


def test_history_rounding_and_package_overlap() -> None:
    base_pkg = {"dependencies": {"express": "^4.18.0"}}
    head_pkg = {"dependencies": {"express": "^5.0.0"}}
    ctx = _make_context(
        changed_files=(
            _FakeChangedFile(path="package.json", tags=frozenset({FileTag.PACKAGE_MANIFEST})),
        ),
        snapshots=(
            _FakeSnapshot(
                path="package.json",
                tag=FileTag.PACKAGE_MANIFEST,
                base_content=json.dumps(base_pkg),
                head_content=json.dumps(head_pkg),
            ),
        ),
    )

    hist_hit = RepoHistoryStats(
        dep_fail_rate_30d=0.123456789,
        dep_fail_rate_90d=0.25,
        recent_dep_failure_streak=3,
        hours_since_last_dep_failure=12.3456,
        previously_failing_packages=frozenset({"express", "mongoose"}),
    )
    feats_hit = extract_pre_execution_features(ctx, history=hist_hit)
    assert feats_hit["repo_dep_fail_rate_30d"] == 0.123457
    assert feats_hit["repo_dep_fail_rate_90d"] == 0.25
    assert feats_hit["recent_dep_failure_streak"] == 3
    assert feats_hit["hours_since_last_dep_failure"] == 12.35
    assert feats_hit["touched_previously_failing_pkg"] == 1

    hist_miss = RepoHistoryStats(previously_failing_packages=frozenset({"lodash"}))
    feats_miss = extract_pre_execution_features(ctx, history=hist_miss)
    assert feats_miss["touched_previously_failing_pkg"] == 0
    assert feats_miss["repo_dep_fail_rate_30d"] is None
    assert feats_miss["hours_since_last_dep_failure"] is None


def test_descriptions_yaml_matches_feature_columns() -> None:
    assert DESCRIPTIONS_PATH.exists(), f"Missing {DESCRIPTIONS_PATH}"
    data = yaml.safe_load(DESCRIPTIONS_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert set(data.keys()) == set(PRE_EXECUTION_FEATURE_COLUMNS)
    assert len(data) == len(PRE_EXECUTION_FEATURE_COLUMNS)

    for feature_name, entry in data.items():
        assert isinstance(entry, dict), f"{feature_name} must map direction -> template"
        for direction in ("raises", "lowers"):
            template = entry.get(direction)
            assert isinstance(template, str) and template.strip(), (
                f"{feature_name}.{direction} must be a non-empty string"
            )
            rendered = template.replace("{value}", "12")
            assert len(rendered) <= 200, (
                f"{feature_name}.{direction} exceeds RiskFactor.reason max_length (200)"
            )
            assert "previously caused" not in rendered.lower()
            assert "-1 hour" not in rendered.lower()


def test_fixture_commit_context_smoke() -> None:
    assert FIXTURE_CONTEXT_PATH.exists(), f"Missing {FIXTURE_CONTEXT_PATH}"
    context = CommitContext.model_validate_json(FIXTURE_CONTEXT_PATH.read_text(encoding="utf-8"))
    feats = extract_pre_execution_features(context)
    assert tuple(feats.keys()) == PRE_EXECUTION_FEATURE_COLUMNS
    assert len(feats) == 34
    assert feats["repo_dep_fail_rate_30d"] is None
