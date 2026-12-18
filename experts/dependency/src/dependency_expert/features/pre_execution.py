"""Leak-free pre-execution feature extraction from CommitContext for Dependency Expert."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from shared.contracts import ChangedFile, CommitContext, FileSnapshot, FileTag

PRE_EXECUTION_FEATURE_COLUMNS: tuple[str, ...] = (
    # Group A: Manifest & Semver Diff (14)
    "manifest_files_changed",
    "deps_added_count",
    "deps_removed_count",
    "deps_updated_count",
    "major_version_bumps",
    "minor_version_bumps",
    "patch_version_bumps",
    "wildcard_or_git_spec_added",
    "peer_deps_changed_count",
    "engines_field_changed",
    "overrides_or_resolutions_changed",
    "lifecycle_scripts_changed",
    "manifest_lines_added",
    "manifest_lines_deleted",
    # Group B: Lockfile & Sync Consistency (6)
    "lockfiles_changed_count",
    "lockfile_lines_added",
    "lockfile_lines_deleted",
    "manifest_changed_without_lockfile",
    "lockfile_changed_without_manifest",
    "multiple_lockfiles_present",
    # Group C: Runtime & CI Environment (9)
    "node_version_count",
    "node_major_min",
    "node_major_max",
    "node_major_spread",
    "workflow_or_node_config_changed",
    "uses_frozen_lockfile_install",
    "has_windows_or_macos_runner",
    "is_dependency_bot_branch",
    "is_pull_request",
    # Group D: Historical Dependency Risk (5)
    "repo_dep_fail_rate_30d",
    "repo_dep_fail_rate_90d",
    "recent_dep_failure_streak",
    "hours_since_last_dep_failure",
    "touched_previously_failing_pkg",
)

_DEP_SECTIONS = (
    "dependencies",
    "devDependencies",
    "peerDependencies",
    "optionalDependencies",
)
_LIFECYCLE_SCRIPT_KEYS = frozenset({"preinstall", "install", "postinstall", "prepare"})
_IGNORED_PATCH_KEYS = frozenset(
    {
        "name",
        "version",
        "description",
        "main",
        "module",
        "types",
        "typings",
        "license",
        "private",
        "type",
        "node",
        "npm",
        "pnpm",
        "yarn",
        "bun",
        "test",
        "build",
        "lint",
        "start",
        "dev",
        "format",
        "typecheck",
        "check",
        "clean",
    }
)
_SEMVER_RE = re.compile(r"(\d+)(?:\.(\d+))?(?:\.(\d+))?")
_UNPINNED_SPEC_RE = re.compile(
    r"^(?:\*|latest|next|canary|beta|alpha|rc|git\+|github:|gitlab:|bitbucket:|file:|link:|workspace:\*)",
    re.IGNORECASE,
)
_VERSION_LIKE_RE = re.compile(
    r"^(?:[\^~<>=*\s]*\d+(?:\.\d+)*(?:-[0-9A-Za-z.-]+)?(?:\s*\|\|.*)?|"
    r"latest|next|canary|beta|alpha|rc|git\+|github:|gitlab:|bitbucket:|"
    r"file:|link:|workspace:|npm:|catalog:|\*)",
    re.IGNORECASE,
)
_NODE_MAJOR_RE = re.compile(r"(\d{1,2})")
_NODE_CONFIG_FILE_RE = re.compile(
    r"(?:^|/)(?:\.nvmrc|\.node-version|\.npmrc|\.yarnrc(?:\.yml)?|pnpm-workspace\.yaml)$",
    re.IGNORECASE,
)
_FROZEN_INSTALL_RE = re.compile(
    r"\b(?:npm\s+ci|pnpm\s+install\s+--frozen-lockfile|yarn\s+install\s+--(?:frozen-lockfile|immutable))\b",
    re.IGNORECASE,
)
_DEP_BOT_BRANCH_RE = re.compile(r"^(?:dependabot|renovate|snyk)[/-]", re.IGNORECASE)
_PATCH_DEP_LINE_RE = re.compile(r'^([+-])\s*"([^"]+)"\s*:\s*"([^"]+)"')


@dataclass(frozen=True)
class RepoHistoryStats:
    """Historical dependency metrics strictly before CommitContext.history_cutoff."""

    dep_fail_rate_30d: float | None = None
    dep_fail_rate_90d: float | None = None
    recent_dep_failure_streak: int | None = None
    hours_since_last_dep_failure: float | None = None
    previously_failing_packages: frozenset[str] | None = None


def _parse_semver_tuple(spec: str) -> tuple[int, int, int] | None:
    cleaned = spec.strip()
    if not cleaned or _UNPINNED_SPEC_RE.match(cleaned):
        return None
    if "||" in cleaned:
        cleaned = cleaned.split("||")[-1].strip()
    match = _SEMVER_RE.search(cleaned)
    if not match:
        return None
    major = int(match.group(1))
    minor = int(match.group(2)) if match.group(2) is not None else 0
    patch = int(match.group(3)) if match.group(3) is not None else 0
    return (major, minor, patch)


def _classify_bump(old_spec: str, new_spec: str) -> str | None:
    old_ver = _parse_semver_tuple(old_spec)
    new_ver = _parse_semver_tuple(new_spec)
    if old_ver is None or new_ver is None or new_ver <= old_ver:
        return None
    if new_ver[0] > old_ver[0]:
        return "major"
    if new_ver[1] > old_ver[1]:
        return "minor"
    if new_ver[2] > old_ver[2]:
        return "patch"
    return None


def _safe_json_dict(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _extract_dep_map(manifest: dict[str, Any], section: str) -> dict[str, str]:
    raw_section = manifest.get(section)
    if not isinstance(raw_section, dict):
        return {}
    return {
        str(pkg): str(ver)
        for pkg, ver in raw_section.items()
        if isinstance(pkg, str) and isinstance(ver, str)
    }


def _extract_lifecycle_scripts(manifest: dict[str, Any]) -> dict[str, str]:
    scripts = manifest.get("scripts")
    if not isinstance(scripts, dict):
        return {}
    return {
        key: str(val)
        for key, val in scripts.items()
        if key in _LIFECYCLE_SCRIPT_KEYS and isinstance(val, str)
    }


def _diff_manifest_dicts(
    base_doc: dict[str, Any],
    head_doc: dict[str, Any],
) -> tuple[dict[str, int], set[str]]:
    counts = {
        "deps_added_count": 0,
        "deps_removed_count": 0,
        "deps_updated_count": 0,
        "major_version_bumps": 0,
        "minor_version_bumps": 0,
        "patch_version_bumps": 0,
        "wildcard_or_git_spec_added": 0,
        "peer_deps_changed_count": 0,
        "engines_field_changed": 0,
        "overrides_or_resolutions_changed": 0,
        "lifecycle_scripts_changed": 0,
    }
    touched_packages: set[str] = set()

    for section in _DEP_SECTIONS:
        old_deps = _extract_dep_map(base_doc, section)
        new_deps = _extract_dep_map(head_doc, section)
        for pkg in set(old_deps) | set(new_deps):
            old_ver = old_deps.get(pkg)
            new_ver = new_deps.get(pkg)
            if old_ver == new_ver:
                continue
            touched_packages.add(pkg)
            if section == "peerDependencies":
                counts["peer_deps_changed_count"] += 1
            if old_ver is None and new_ver is not None:
                counts["deps_added_count"] += 1
                if _UNPINNED_SPEC_RE.match(new_ver.strip()):
                    counts["wildcard_or_git_spec_added"] += 1
            elif old_ver is not None and new_ver is None:
                counts["deps_removed_count"] += 1
            elif old_ver is not None and new_ver is not None:
                counts["deps_updated_count"] += 1
                if _UNPINNED_SPEC_RE.match(new_ver.strip()):
                    counts["wildcard_or_git_spec_added"] += 1
                bump = _classify_bump(old_ver, new_ver)
                if bump == "major":
                    counts["major_version_bumps"] += 1
                elif bump == "minor":
                    counts["minor_version_bumps"] += 1
                elif bump == "patch":
                    counts["patch_version_bumps"] += 1

    if base_doc.get("engines") != head_doc.get("engines"):
        counts["engines_field_changed"] = 1

    base_overrides = (
        base_doc.get("overrides"),
        base_doc.get("resolutions"),
        (base_doc.get("pnpm") or {}).get("overrides")
        if isinstance(base_doc.get("pnpm"), dict)
        else None,
    )
    head_overrides = (
        head_doc.get("overrides"),
        head_doc.get("resolutions"),
        (head_doc.get("pnpm") or {}).get("overrides")
        if isinstance(head_doc.get("pnpm"), dict)
        else None,
    )
    if base_overrides != head_overrides:
        counts["overrides_or_resolutions_changed"] = 1

    if _extract_lifecycle_scripts(base_doc) != _extract_lifecycle_scripts(head_doc):
        counts["lifecycle_scripts_changed"] = 1

    return counts, touched_packages


def _diff_manifest_patch_fallback(patch: str) -> tuple[dict[str, int], set[str]]:
    removed: dict[str, str] = {}
    added: dict[str, str] = {}
    for line in patch.splitlines():
        if line.startswith(("---", "+++")):
            continue
        match = _PATCH_DEP_LINE_RE.match(line)
        if not match:
            continue
        sign, key, val = match.groups()
        if key in _IGNORED_PATCH_KEYS or not _VERSION_LIKE_RE.match(val.strip()):
            continue
        if sign == "-":
            removed[key] = val
        else:
            added[key] = val

    counts = {
        "deps_added_count": 0,
        "deps_removed_count": 0,
        "deps_updated_count": 0,
        "major_version_bumps": 0,
        "minor_version_bumps": 0,
        "patch_version_bumps": 0,
        "wildcard_or_git_spec_added": 0,
        "peer_deps_changed_count": 0,
        "engines_field_changed": int('"engines"' in patch),
        "overrides_or_resolutions_changed": int(
            '"overrides"' in patch or '"resolutions"' in patch
        ),
        "lifecycle_scripts_changed": int(
            any(f'"{k}"' in patch for k in _LIFECYCLE_SCRIPT_KEYS)
        ),
    }
    touched: set[str] = set()
    for pkg in set(removed) | set(added):
        old_v = removed.get(pkg)
        new_v = added.get(pkg)
        if old_v == new_v:
            continue
        touched.add(pkg)
        if old_v is None and new_v is not None:
            counts["deps_added_count"] += 1
            if _UNPINNED_SPEC_RE.match(new_v.strip()):
                counts["wildcard_or_git_spec_added"] += 1
        elif old_v is not None and new_v is None:
            counts["deps_removed_count"] += 1
        elif old_v is not None and new_v is not None:
            counts["deps_updated_count"] += 1
            if _UNPINNED_SPEC_RE.match(new_v.strip()):
                counts["wildcard_or_git_spec_added"] += 1
            bump = _classify_bump(old_v, new_v)
            if bump == "major":
                counts["major_version_bumps"] += 1
            elif bump == "minor":
                counts["minor_version_bumps"] += 1
            elif bump == "patch":
                counts["patch_version_bumps"] += 1
    return counts, touched


def _parse_node_majors(context: CommitContext) -> list[int]:
    majors: set[int] = set()
    for job in context.workflow_jobs:
        for raw_ver in job.node_versions:
            match = _NODE_MAJOR_RE.search(raw_ver)
            if match:
                val = int(match.group(1))
                if 6 <= val <= 40:
                    majors.add(val)
    return sorted(majors)


def extract_pre_execution_features(
    context: CommitContext,
    history: RepoHistoryStats | None = None,
) -> dict[str, int | float | None]:
    """Compute the 34 pre-execution features for a CommitContext (shared by train and serve)."""
    hist = history or RepoHistoryStats()
    manifest_files: list[ChangedFile] = context.files_with(FileTag.PACKAGE_MANIFEST)
    lockfiles: list[ChangedFile] = context.files_with(FileTag.LOCKFILE)

    snapshots_by_path: dict[str, FileSnapshot] = {
        snap.path: snap for snap in context.snapshots if snap.tag == FileTag.PACKAGE_MANIFEST
    }

    agg_manifest = {
        "deps_added_count": 0,
        "deps_removed_count": 0,
        "deps_updated_count": 0,
        "major_version_bumps": 0,
        "minor_version_bumps": 0,
        "patch_version_bumps": 0,
        "wildcard_or_git_spec_added": 0,
        "peer_deps_changed_count": 0,
        "engines_field_changed": 0,
        "overrides_or_resolutions_changed": 0,
        "lifecycle_scripts_changed": 0,
    }
    touched_packages: set[str] = set()

    for changed_manifest in manifest_files:
        snap = snapshots_by_path.get(changed_manifest.path)
        base_doc = _safe_json_dict(snap.base_content) if snap else None
        head_doc = _safe_json_dict(snap.head_content) if snap else None

        file_status = getattr(changed_manifest, "status", None)
        full_json_available = snap is not None and (
            (base_doc is not None and head_doc is not None)
            or (file_status == "added" and head_doc is not None)
            or (file_status == "removed" and base_doc is not None)
        )
        if full_json_available:
            counts, pkgs = _diff_manifest_dicts(base_doc or {}, head_doc or {})
        elif changed_manifest.patch:
            counts, pkgs = _diff_manifest_patch_fallback(changed_manifest.patch)
        else:
            counts, pkgs = {}, set()

        touched_packages.update(pkgs)
        for key, val in counts.items():
            if key in (
                "engines_field_changed",
                "overrides_or_resolutions_changed",
                "lifecycle_scripts_changed",
            ):
                agg_manifest[key] = max(agg_manifest[key], val)
            else:
                agg_manifest[key] += val

    manifest_count = len(manifest_files)
    lockfile_count = len(lockfiles)
    node_majors = _parse_node_majors(context)
    node_min: int | None = node_majors[0] if node_majors else None
    node_max: int | None = node_majors[-1] if node_majors else None
    node_spread: int | None = (
        (node_max - node_min) if (node_min is not None and node_max is not None) else None
    )

    workflow_or_node_changed = int(
        bool(context.files_with(FileTag.WORKFLOW))
        or any(_NODE_CONFIG_FILE_RE.search(f.path) for f in context.changed_files)
    )
    uses_frozen_install = int(
        any(
            _FROZEN_INSTALL_RE.search(cmd)
            for job in context.workflow_jobs
            for cmd in job.commands
        )
    )
    has_non_linux_runner = int(
        any(
            any(tok in label.lower() for tok in ("windows", "macos", "darwin"))
            for job in context.workflow_jobs
            for label in job.runs_on
        )
    )

    return {
        # Group A
        "manifest_files_changed": manifest_count,
        "deps_added_count": agg_manifest["deps_added_count"],
        "deps_removed_count": agg_manifest["deps_removed_count"],
        "deps_updated_count": agg_manifest["deps_updated_count"],
        "major_version_bumps": agg_manifest["major_version_bumps"],
        "minor_version_bumps": agg_manifest["minor_version_bumps"],
        "patch_version_bumps": agg_manifest["patch_version_bumps"],
        "wildcard_or_git_spec_added": agg_manifest["wildcard_or_git_spec_added"],
        "peer_deps_changed_count": agg_manifest["peer_deps_changed_count"],
        "engines_field_changed": agg_manifest["engines_field_changed"],
        "overrides_or_resolutions_changed": agg_manifest["overrides_or_resolutions_changed"],
        "lifecycle_scripts_changed": agg_manifest["lifecycle_scripts_changed"],
        "manifest_lines_added": sum(f.additions for f in manifest_files),
        "manifest_lines_deleted": sum(f.deletions for f in manifest_files),
        # Group B
        "lockfiles_changed_count": lockfile_count,
        "lockfile_lines_added": sum(f.additions for f in lockfiles),
        "lockfile_lines_deleted": sum(f.deletions for f in lockfiles),
        "manifest_changed_without_lockfile": int(manifest_count > 0 and lockfile_count == 0),
        "lockfile_changed_without_manifest": int(lockfile_count > 0 and manifest_count == 0),
        "multiple_lockfiles_present": int(lockfile_count > 1),
        # Group C
        "node_version_count": len(node_majors),
        "node_major_min": node_min,
        "node_major_max": node_max,
        "node_major_spread": node_spread,
        "workflow_or_node_config_changed": workflow_or_node_changed,
        "uses_frozen_lockfile_install": uses_frozen_install,
        "has_windows_or_macos_runner": has_non_linux_runner,
        "is_dependency_bot_branch": int(bool(_DEP_BOT_BRANCH_RE.match(context.branch))),
        "is_pull_request": int(context.event == "pull_request"),
        # Group D (None when history prior to history_cutoff is unavailable)
        "repo_dep_fail_rate_30d": (
            round(float(hist.dep_fail_rate_30d), 6) if hist.dep_fail_rate_30d is not None else None
        ),
        "repo_dep_fail_rate_90d": (
            round(float(hist.dep_fail_rate_90d), 6) if hist.dep_fail_rate_90d is not None else None
        ),
        "recent_dep_failure_streak": (
            int(hist.recent_dep_failure_streak)
            if hist.recent_dep_failure_streak is not None
            else None
        ),
        "hours_since_last_dep_failure": (
            round(float(hist.hours_since_last_dep_failure), 2)
            if hist.hours_since_last_dep_failure is not None
            else None
        ),
        "touched_previously_failing_pkg": (
            int(bool(touched_packages.intersection(hist.previously_failing_packages)))
            if hist.previously_failing_packages is not None
            else None
        ),
    }