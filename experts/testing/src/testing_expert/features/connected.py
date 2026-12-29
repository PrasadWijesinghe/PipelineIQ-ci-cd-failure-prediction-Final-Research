"""The input of the connected-test features (`ig_`, `igh_`, `px_`; P4.24): plain data, no I/O.

`ConnectedTests` is what those three groups know about one commit. It comes from the import map
(`testing_expert.graph`) through `connected_tests`. A commit with no import map has no
`ConnectedTests` at all (None), which the groups report as missing values, never as zeros.
"""

from __future__ import annotations

import posixpath
from collections import Counter
from collections.abc import Container, Iterable, Mapping
from dataclasses import dataclass
from functools import cached_property

from ..graph.types import LinkedTests, RepoGraph

# Column prefixes of the three groups. They belong to dataset v5 only (see dataset.py).
PREFIXES = ("ig_", "igh_", "px_")

# Features stored as log(1 + count); reasons turn them back into counts (see explain.py).
LOG_COUNT_FEATURES = (
    "ig_near_tests_log",
    "px_folder_tests_log",
    "px_package_tests_log",
)


@dataclass(frozen=True)
class ConnectedTests:
    """What the connected-test features need to know about one commit.

    `files` is every file of the commit and `test_files` the test files among them. `changed` holds
    the changed paths (both names of a renamed file). `distances` maps each test file reached from
    the changes to its number of import steps (changed test files have 0). `unresolved` of the
    `internal_imports` imports that point inside the repository match no file. Of the
    `changed_sources` changed non-test code files, `unlinked_changed` reach no test.
    """

    files: frozenset[str]
    test_files: frozenset[str]
    changed: frozenset[str]
    distances: Mapping[str, int]
    unresolved: int = 0
    internal_imports: int = 0
    unlinked_changed: int = 0
    changed_sources: int = 0

    @cached_property
    def reached_tests(self) -> dict[str, int]:
        """Reached test files that the commit did not change itself, in path order."""
        return {p: d for p, d in sorted(self.distances.items()) if p not in self.changed}

    @cached_property
    def _package_dirs(self) -> frozenset[str]:
        return frozenset(
            posixpath.dirname(p) for p in self.files if posixpath.basename(p) == "package.json"
        )

    def package_of(self, path: str) -> str:
        """Nearest folder of `path` with a package.json, else "" (the repository root)."""
        folder = posixpath.dirname(path)
        while folder and folder not in self._package_dirs:
            folder = posixpath.dirname(folder)
        return folder

    # The two counts below are built once per commit, however many jobs ask for them.
    @cached_property
    def unchanged_tests_by_folder(self) -> Counter[str]:
        """How many unchanged test files each folder holds."""
        return Counter(posixpath.dirname(t) for t in self.test_files - self.changed)

    @cached_property
    def unchanged_tests_by_package(self) -> Counter[str]:
        """How many unchanged test files each package holds."""
        return Counter(self.package_of(t) for t in self.test_files - self.changed)

    @cached_property
    def _by_name(self) -> dict[str, list[str]]:
        index: dict[str, list[str]] = {}
        for path in self.files:
            index.setdefault(posixpath.basename(path), []).append(path)
        return index

    def candidates(self, result_path: str) -> list[str]:
        """Files a path printed in a test log can mean: itself, else every file ending in it.

        A runner started inside a package prints `src/x.test.ts` for `packages/p/src/x.test.ts`.
        More than one candidate means the path is ambiguous.
        """
        if result_path in self.files:
            return [result_path]
        tail = "/" + result_path
        named = self._by_name.get(posixpath.basename(result_path), ())
        return [p for p in named if p.endswith(tail)]

    def result_paths_of(self, path: str, known: Container[str]) -> list[str]:
        """The result paths in `known` that mean the repository file `path`, and nothing else."""
        return [t for t in _tails(path) if t in known and self.candidates(t) == [path]]

    def ambiguous_result_paths_of(self, path: str, known: Container[str]) -> list[str]:
        """The result paths in `known` that can mean `path` but also other files."""
        return [t for t in _tails(path) if t in known and len(self.candidates(t)) > 1]


def _tails(path: str) -> list[str]:
    """`path` and every shorter form of it that keeps whole folder names."""
    parts = path.split("/")
    return ["/".join(parts[i:]) for i in range(len(parts))]


def connected_tests(
    graph: RepoGraph, linked: LinkedTests, changed_paths: Iterable[str]
) -> ConnectedTests:
    """The input made from a commit's import map and the walk over it.

    `changed_paths` must be the paths the walk started from (`graph.build.changed_paths`).
    """
    return ConnectedTests(
        files=graph.files,
        test_files=graph.test_files,
        changed=frozenset(changed_paths),
        distances=dict(linked.distances),
        unresolved=graph.unresolved,
        internal_imports=graph.internal_imports,
        unlinked_changed=linked.unlinked_changed,
        changed_sources=linked.changed_sources,
    )
