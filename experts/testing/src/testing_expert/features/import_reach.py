"""Reach of the change over the import map (`ig_*`): which tests depend on the changed files.

# DEFAULT: test files the commit changes itself are left out of every count, share and distance:
# the `ht_touched_*` and `cs_test_files` features already describe them. Shares divide by all test
# files of the repository. A share with nothing to divide by is missing.
"""

from __future__ import annotations

from collections.abc import Sequence
from math import log1p

from ._types import FeatureDict, FileChange
from .connected import ConnectedTests
from .settings import FeatureSettings

# The distances of the `ig_test_share_within_*` features; fixed because the names carry them.
# Full-depth reach covers most tests in some repos, so these near bands carry the signal
# (experts/testing/reports/graph_survey_*.json).
SHARE_BANDS = (1, 2, 3)

FEATURE_NAMES = (
    "ig_map_missing",
    "ig_test_share",
    *(f"ig_test_share_within_{n}" for n in SHARE_BANDS),
    "ig_nearest_distance",
    "ig_near_tests_log",
    "ig_unresolved_share",
    "ig_global_file_changed",
    "ig_unlinked_share",
)


def _is_global(file: FileChange, settings: FeatureSettings) -> bool:
    """A lockfile or test config anywhere, or a manifest or build config at the repository root."""
    if file.tags & settings.global_tags:
        return True
    return "/" not in file.path and bool(file.tags & settings.root_config_tags)


def reach_features(
    connected: ConnectedTests | None, files: Sequence[FileChange], settings: FeatureSettings
) -> FeatureDict:
    """How far the change reaches into the tests. Without a map only `ig_map_missing` is known."""
    out: FeatureDict = dict.fromkeys(FEATURE_NAMES)
    out["ig_map_missing"] = int(connected is None)
    if connected is None:
        return out
    steps = list(connected.reached_tests.values())
    total = len(connected.test_files)
    if total:
        out["ig_test_share"] = len(steps) / total
        for band in SHARE_BANDS:
            out[f"ig_test_share_within_{band}"] = sum(1 for d in steps if d <= band) / total
    # DEFAULT: with nothing reached there is no distance, so it stays missing (0 would mean "here").
    out["ig_nearest_distance"] = min(steps, default=None)
    out["ig_near_tests_log"] = log1p(sum(1 for d in steps if d <= settings.near_steps))
    if connected.internal_imports:
        out["ig_unresolved_share"] = connected.unresolved / connected.internal_imports
    out["ig_global_file_changed"] = int(any(_is_global(f, settings) for f in files))
    # A change the map cannot follow looks like a harmless one in the shares above.
    if connected.changed_sources:
        out["ig_unlinked_share"] = connected.unlinked_changed / connected.changed_sources
    return out
