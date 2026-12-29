"""Test files close to the change on disk (`px_*`): the simple rival that needs no import map.

Only the list of repository paths is used. Test files the commit changes itself are left out, as
in `ig_*`; shares divide by all test files of the repository.

# DEFAULT: folder and package are separate numbers, because files of one folder always share a
# package, so "same folder or package" as one number would just be the package. "Same folder" is
# the exact folder (no subfolders). The package of a file is its nearest folder with a
# package.json, else the repository root.
"""

from __future__ import annotations

import posixpath
from math import log1p

from ._types import FeatureDict
from .connected import ConnectedTests

FEATURE_NAMES = (
    "px_folder_tests_log",
    "px_folder_test_share",
    "px_package_tests_log",
    "px_package_test_share",
)


def proximity_features(connected: ConnectedTests | None) -> FeatureDict:
    """Count (log) and share of test files in a changed file's folder and in its package."""
    out: FeatureDict = dict.fromkeys(FEATURE_NAMES)
    if connected is None:
        return out
    total = len(connected.test_files)
    folders = {posixpath.dirname(p) for p in connected.changed}
    packages = {connected.package_of(p) for p in connected.changed}
    for name, per_place, places in (
        ("folder", connected.unchanged_tests_by_folder, folders),
        ("package", connected.unchanged_tests_by_package, packages),
    ):
        count = sum(per_place[place] for place in places)
        out[f"px_{name}_tests_log"] = log1p(count)
        out[f"px_{name}_test_share"] = count / total if total else None
    return out
