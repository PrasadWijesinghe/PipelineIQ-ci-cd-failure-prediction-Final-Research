"""Follows imports backwards from the changed files to the test files."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Set

from .settings import GraphSettings, get_settings
from .types import LinkedTests, RepoGraph

Links = Mapping[str, Set[str]]


def _distances(start: Iterable[str], links: tuple[Links, ...], max_depth: int) -> dict[str, int]:
    """Breadth-first distance from `start` along every map in `links`, at most `max_depth`."""
    distance = {path: 0 for path in start}
    queue = deque(sorted(distance))
    while queue:
        path = queue.popleft()
        if distance[path] >= max_depth:
            continue
        for link in links:
            for other in sorted(link.get(path, ())):
                if other not in distance:
                    distance[other] = distance[path] + 1
                    queue.append(other)
    return distance


def _turned(links: Links) -> dict[str, set[str]]:
    turned: dict[str, set[str]] = {}
    for path, others in links.items():
        for other in others:
            turned.setdefault(other, set()).add(path)
    return turned


def linked_tests(
    graph: RepoGraph,
    changed_paths: Iterable[str],
    max_depth: int,
    settings: GraphSettings | None = None,
) -> LinkedTests:
    """Test files that depend on `changed_paths`, breadth-first, at most `max_depth` steps away.

    Pass both names of a renamed file. A changed test file has distance 0. Type tests are also
    reached through type-only links; the shorter distance wins.
    """
    settings = settings or get_settings()
    changed = set(changed_paths)
    distance = _distances(changed, (graph.reverse,), max_depth)
    tests = {p: d for p, d in distance.items() if p in graph.test_files}
    if graph.type_tests:
        typed = _distances(changed, (graph.reverse, graph.type_reverse), max_depth)
        for path in graph.type_tests & typed.keys():
            tests[path] = min(typed[path], tests.get(path, typed[path]))

    sources = {
        p for p in changed & graph.files if settings.is_read(p) and p not in graph.test_files
    }
    unlinked = sources
    if sources:
        # One walk from all the tests towards what they import, not one walk per changed file.
        unlinked = sources - _distances(graph.test_files, (graph.forward,), max_depth).keys()
        if unlinked and graph.type_tests:
            links = (graph.forward, _turned(graph.type_reverse))
            unlinked -= _distances(graph.type_tests, links, max_depth).keys()
    return LinkedTests(
        distances=dict(sorted(tests.items())),
        changed_files=len(changed),
        visited_files=len(distance),
        total_tests=len(graph.test_files),
        changed_sources=len(sources),
        unlinked_changed=len(unlinked),
    )
