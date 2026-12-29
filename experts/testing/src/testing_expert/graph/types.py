"""Data passed between the parts of the import map."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

# Values of `ImportRef.kind`.
IMPORT = "import"
SIDE_EFFECT = "side_effect"
TYPE = "type"
EXPORT_FROM = "export_from"
REQUIRE = "require"
DYNAMIC = "dynamic"
REQUIRE_RESOLVE = "require_resolve"
MOCK = "mock"
# A file named by `setupFiles`, `setupFilesAfterEnv` or `globalSetup`. Not an import: it only
# counts when it is written in a test runner's config.
SETUP = "setup"
# DEFAULT: a `require(x)` / `import(x)` whose argument is not a literal is kept as an ImportRef
# with an empty specifier, so `extract_imports` can return one list and still be counted.
NON_LITERAL = "non_literal"

# Values of `FileChange.status` (the same words as the CommitContext contract).
ADDED = "added"
MODIFIED = "modified"
REMOVED = "removed"
RENAMED = "renamed"


@dataclass(frozen=True)
class ImportRef:
    """One import written in a source file."""

    specifier: str
    kind: str


@dataclass(frozen=True)
class FileChange:
    """One changed file of a commit; `content` is the new content when the caller has it."""

    path: str
    status: str
    previous_path: str | None = None
    content: bytes | None = None


@dataclass(frozen=True)
class RepoGraph:
    """The import map of one commit.

    `files` is every regular file of the commit. An edge `forward[a]` contains `b` when file `a`
    imports file `b`; `reverse` is the same edges turned around. `internal_imports` counts the
    imports that point inside the repository (relative, alias or workspace package), found or not;
    `unresolved` counts those of them that match no file. After an overlay, `reverse` can also hold
    a removed path, for the files that still import it. A test also "imports" the setup files its
    runner config loads.

    `type_reverse` holds the links that exist only for the type checker (`import type`, reference
    paths); only walks that end in one of the `type_tests` use them. `unreadable_files` are the
    files that could not be read within the time budget.
    """

    files: frozenset[str]
    test_files: frozenset[str]
    forward: Mapping[str, frozenset[str]]
    reverse: Mapping[str, frozenset[str]]
    unresolved: int
    internal_imports: int
    non_literal: int = 0
    # Kept so that an overlay can resolve everything again without reading the base commit.
    imports: Mapping[str, tuple[ImportRef, ...]] = field(default_factory=dict)
    configs: Mapping[str, str] = field(default_factory=dict)
    type_reverse: Mapping[str, frozenset[str]] = field(default_factory=dict)
    type_tests: frozenset[str] = frozenset()
    unreadable_files: frozenset[str] = frozenset()

    @property
    def unreadable(self) -> int:
        """How many files were over the time budget, so their imports are unknown."""
        return len(self.unreadable_files)


@dataclass(frozen=True)
class LinkedTests:
    """Test files reached from the changed files, with the number of import steps to each."""

    distances: Mapping[str, int]
    changed_files: int
    visited_files: int
    total_tests: int
    # The changed non-test code files that exist after the commit, and how many of them reach no
    # test: no reached test says nothing about those.
    changed_sources: int = 0
    unlinked_changed: int = 0

    @property
    def reached(self) -> int:
        """How many test files were reached (changed test files included)."""
        return len(self.distances)

    @property
    def changed_tests(self) -> int:
        """How many reached test files were changed themselves (distance 0)."""
        return sum(1 for d in self.distances.values() if d == 0)
