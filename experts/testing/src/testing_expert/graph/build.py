"""Builds the import map of a commit, and updates it with the changes of the next one.

Extracted imports are cached by blob id (the file's content), so an unchanged file is parsed once.
Resolved links are never cached: they depend on which other files exist.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import tempfile
from collections.abc import Iterable, Mapping, Set
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from shared.file_tags import FileTagger

from .extract import EXTRACTOR_VERSION, extract_file, parser_kind
from .repo_source import DiffEntry, RepoSource
from .resolve import EXTERNAL, UNRESOLVED, Resolver, extended_config, parse_jsonc
from .settings import GraphSettings, find_config_file, get_settings
from .types import (
    NON_LITERAL,
    REMOVED,
    RENAMED,
    SETUP,
    TYPE,
    FileChange,
    ImportRef,
    RepoGraph,
)

logger = logging.getLogger(__name__)

_MOCHARC = re.compile(r"\.mocharc(?:\.jsonc?|\.ya?ml)?")
_JEST_JSON = re.compile(r"jest[^/]*\.config[^/]*\.json")
_CONFIG_NAME = re.compile(
    rf"package\.json|(?:tsconfig|jsconfig)[^/]*\.json|{_MOCHARC.pattern}|{_JEST_JSON.pattern}"
)
_SETUP_KEYS = ("setupFiles", "setupFilesAfterEnv", "globalSetup")
# DEFAULT: limits for hostile runner configs.
_MAX_SETUP_FILES = 100
_MAX_MOCHARC_CHARS = 100_000

Refs = tuple[ImportRef, ...]


class ImportCache:
    """Imports by blob id, in memory and, when `directory` is given, on disk."""

    def __init__(self, directory: Path | None = None) -> None:
        self.directory = Path(directory) if directory else None
        self.entries: dict[tuple[str, str], Refs] = {}
        # Over the time budget. Kept in memory only: a faster machine may manage the file.
        self.unreadable: set[tuple[str, str]] = set()

    def _file(self, oid: str, kind: str) -> Path:
        assert self.directory is not None
        return self.directory / f"v{EXTRACTOR_VERSION}" / kind / oid[:2] / f"{oid}.json"

    def get(self, oid: str, kind: str) -> Refs | None:
        """Cached imports, or None. A damaged cache file counts as absent."""
        key = (oid, kind)
        if key in self.entries:
            return self.entries[key]
        if self.directory is None:
            return None
        try:
            rows = json.loads(self._file(oid, kind).read_bytes())
            refs = tuple(ImportRef(str(spec), str(how)) for spec, how in rows)
        except (OSError, ValueError, TypeError, RecursionError):
            return None
        self.entries[key] = refs
        return refs

    def put(self, oid: str, kind: str, refs: Refs) -> None:
        """Remember the imports of a blob; a failed disk write only costs time later."""
        self.entries[(oid, kind)] = refs
        if self.directory is None:
            return
        target = self._file(oid, kind)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            handle, partial = tempfile.mkstemp(dir=target.parent, suffix=".tmp")
            with os.fdopen(handle, "w", encoding="utf-8") as out:
                json.dump([[r.specifier, r.kind] for r in refs], out)
            os.replace(partial, target)
        except OSError:
            logger.warning("cannot write import cache", extra={"file": str(target)})


@lru_cache(maxsize=1)
def _tagger() -> FileTagger:
    # The path is given because an installed copy of `shared` cannot find config/ by itself.
    return FileTagger.load(find_config_file().parent / "file_tags.yaml")


def is_test_path(path: str, settings: GraphSettings) -> bool:
    """True for a type test, a file tagged `test`, or a code file in a nested test folder."""
    if not settings.is_parsed(path) or not settings.is_code(path):
        return False
    if settings.is_type_test(path) or "test" in _tagger().tags_for(path):
        return True
    return not settings.test_folders.isdisjoint(PurePosixPath(path).parts[:-1])


def _is_config(path: str, settings: GraphSettings) -> bool:
    return bool(_CONFIG_NAME.fullmatch(posixpath.basename(path))) and not settings.is_ignored(path)


def _names(value: Any) -> list[str]:
    """A string or a list of strings of a config file; anything else is left out."""
    items = value if isinstance(value, list) else [value]
    return [item for item in items[:_MAX_SETUP_FILES] if isinstance(item, str) and item]


def _mocharc(text: str) -> Any:
    data = parse_jsonc(text)
    # DEFAULT: YAML merge keys can expand without limit, so such a file is not read.
    if data is not None or len(text) > _MAX_MOCHARC_CHARS or "<<" in text:
        return data
    try:
        return yaml.safe_load(text)
    except Exception:  # PyYAML raises many kinds of errors on hostile text
        return None


def _setup_specifiers(
    imports: Mapping[str, Refs], configs: Mapping[str, str], settings: GraphSettings
) -> dict[str, list[str]]:
    """Per runner config, the setup files it names, as written."""
    found: dict[str, list[str]] = {}
    for path, refs in imports.items():
        if settings.is_runner_config(path):
            found[path] = [r.specifier for r in refs if r.kind == SETUP]
    for path, text in configs.items():
        name = posixpath.basename(path)
        keys: tuple[str, ...] = _SETUP_KEYS
        if _MOCHARC.fullmatch(name):
            keys, data = ("require", "file"), _mocharc(text)
        elif name == "package.json":
            data = parse_jsonc(text)
            data = data.get("jest") if isinstance(data, dict) else None
        elif _JEST_JSON.fullmatch(name):
            data = parse_jsonc(text)
        else:
            continue
        if isinstance(data, dict):
            found[path] = [value for key in keys for value in _names(data.get(key))]
    return found


def _setup_target(resolver: Resolver, config: str, specifier: str) -> str | None:
    """The repository file a runner config means; None for a package or a missing file."""
    name = specifier.replace("<rootDir>", ".")
    # DEFAULT: paths start at the config's folder; `root` and `rootDir` options are not read.
    if not name.startswith((".", "/")):
        local = resolver.resolve(config, f"./{name}")
        if local.path is not None:
            return local.path
    return resolver.resolve(config, name).path


def _setup_links(
    specifiers: Mapping[str, list[str]],
    tests: Set[str],
    resolver: Resolver,
    before: Resolver | None,
    removed: Set[str],
) -> dict[str, set[str]]:
    """Per test file, the setup files that the configs above it load."""
    by_folder: dict[str, set[str]] = {}
    for config, names in specifiers.items():
        for name in names[:_MAX_SETUP_FILES]:
            target = _setup_target(resolver, config, name)
            if target is None and before is not None:
                old = _setup_target(before, config, name)
                target = old if old in removed else None
            if target is not None and target != config:
                by_folder.setdefault(posixpath.dirname(config), set()).add(target)
    links: dict[str, set[str]] = {}
    if not by_folder:
        return links
    everywhere = {t for targets in by_folder.values() for t in targets}
    for test in tests - everywhere:  # setup files in a test folder do not load each other
        folder = posixpath.dirname(test)
        while True:
            if folder in by_folder:
                links.setdefault(test, set()).update(by_folder[folder])
            if not folder:
                break
            folder = posixpath.dirname(folder)
    return links


def assemble(
    files: Set[str],
    imports: Mapping[str, Refs],
    configs: Mapping[str, str],
    settings: GraphSettings,
    removed: Set[str] = frozenset(),
    unreadable: Set[str] = frozenset(),
) -> RepoGraph:
    """Resolve every import and build both directions of the map."""
    resolver = Resolver(files, configs, settings)
    # Finds the importers that still point at a file this commit removed.
    before = Resolver(files | removed, configs, settings) if removed else None
    forward: dict[str, set[str]] = {}
    reverse: dict[str, set[str]] = {}
    type_reverse: dict[str, set[str]] = {}
    unresolved = internal = non_literal = 0
    for path in sorted(imports):
        for ref in imports[path]:
            if ref.kind == NON_LITERAL:
                non_literal += 1
                continue
            if ref.kind == SETUP:
                continue
            resolution = resolver.resolve(path, ref.specifier)
            if resolution.status == EXTERNAL:
                continue
            internal += 1
            target = resolution.path
            if resolution.status == UNRESOLVED:
                unresolved += 1
                if before is not None:
                    old = before.resolve(path, ref.specifier).path
                    target = old if old in removed else None
            if target is None or target == path:
                continue
            if ref.kind == TYPE and not settings.follow_type_imports:
                type_reverse.setdefault(target, set()).add(path)
                continue
            forward.setdefault(path, set()).add(target)
            reverse.setdefault(target, set()).add(path)
    test_files = frozenset(p for p in files if is_test_path(p, settings))
    type_tests = frozenset(p for p in test_files if settings.is_type_test(p))
    # Type tests are only type-checked, so they load no setup file.
    specifiers = _setup_specifiers(imports, configs, settings)
    setup = _setup_links(specifiers, test_files - type_tests, resolver, before, removed)
    for test, targets in setup.items():
        for target in targets:
            forward.setdefault(test, set()).add(target)
            reverse.setdefault(target, set()).add(test)
    return RepoGraph(
        files=frozenset(files),
        test_files=test_files,
        forward={k: frozenset(v) for k, v in forward.items()},
        reverse={k: frozenset(v) for k, v in reverse.items()},
        unresolved=unresolved,
        internal_imports=internal,
        non_literal=non_literal,
        imports=dict(imports),
        configs=dict(configs),
        type_reverse={k: frozenset(v) for k, v in type_reverse.items()},
        type_tests=type_tests,
        unreadable_files=frozenset(unreadable),
    )


def _read_configs(
    source: RepoSource, sha: str, blobs: Mapping[str, str], settings: GraphSettings
) -> dict[str, str]:
    """Text of the package.json and tsconfig files, plus whatever they `extends`."""
    configs: dict[str, str] = {}
    wanted = sorted(p for p in blobs if _is_config(p, settings))
    seen: set[str] = set()
    while wanted and len(seen) < settings.max_config_files:
        wanted = wanted[: settings.max_config_files - len(seen)]
        seen.update(wanted)
        data = source.read_blobs(sha, [blobs[p] for p in wanted], settings.max_config_bytes)
        following: set[str] = set()
        for path in wanted:
            content = data[blobs[path]]
            if content is None:
                continue
            configs[path] = content.decode("utf-8", "replace")
            if posixpath.basename(path) == "package.json":
                continue
            parsed = parse_jsonc(configs[path])
            extends = parsed.get("extends") if isinstance(parsed, dict) else None
            for item in extends[:20] if isinstance(extends, list) else [extends]:
                parent = extended_config(posixpath.dirname(path), item, blobs)
                if parent is not None and parent not in seen:
                    following.add(parent)
        wanted = sorted(following)
    return configs


def build_graph(
    source: RepoSource,
    sha: str,
    settings: GraphSettings | None = None,
    cache: ImportCache | None = None,
) -> RepoGraph:
    """The import map of commit `sha`; `cache` defaults to the one on disk."""
    settings = settings or source.settings
    if cache is None:
        cache = ImportCache(settings.cache_dir / "imports")
    blobs = {entry.path: entry.oid for entry in source.tree(sha)}
    imports: dict[str, Refs] = {}
    unreadable: set[str] = set()
    pending: dict[str, list[str]] = {}
    for path, oid in blobs.items():
        if not settings.is_parsed(path):
            continue
        refs = cache.get(oid, parser_kind(path))
        if (oid, parser_kind(path)) in cache.unreadable:
            imports[path] = ()
            unreadable.add(path)
        elif refs is None:
            pending.setdefault(oid, []).append(path)
        else:
            imports[path] = refs
    # One fetch for the sources and the config files together.
    source.prefetch(sha, [*pending, *(o for p, o in blobs.items() if _is_config(p, settings))])
    contents = source.read_blobs(sha, pending, settings.max_source_bytes)
    for oid, paths in pending.items():
        content = contents[oid]
        for path in paths:
            if content is None:
                # Not cached: a changed size limit must be able to read it later.
                imports[path] = ()
                continue
            kind = parser_kind(path)
            refs = cache.get(oid, kind)
            if refs is None and (oid, kind) not in cache.unreadable:
                found = extract_file(content, path, settings)
                if found is None:
                    cache.unreadable.add((oid, kind))
                    logger.warning("file over the time budget", extra={"file": path})
                else:
                    refs = tuple(found)
                    cache.put(oid, kind, refs)
            if refs is None:
                unreadable.add(path)
            imports[path] = refs or ()
    configs = _read_configs(source, sha, blobs, settings)
    return assemble(blobs.keys(), imports, configs, settings, unreadable=unreadable)


def overlay(
    base: RepoGraph, changes: Iterable[FileChange], settings: GraphSettings | None = None
) -> RepoGraph:
    """The map after `changes`, starting from the base commit's map.

    A changed file without `content` keeps the imports it had (an added one then has none).
    """
    settings = settings or get_settings()
    changes = list(changes)
    files = set(base.files)
    imports = dict(base.imports)
    configs = dict(base.configs)
    gone = [
        (c, c.path if c.status == REMOVED else c.previous_path)
        for c in changes
        if c.status in (REMOVED, RENAMED)
    ]
    unreadable = set(base.unreadable_files)
    moved_unreadable: set[str] = set()
    moved_imports: dict[str, Refs] = {}
    moved_configs: dict[str, str] = {}
    removed: set[str] = set()
    for change, old in gone:
        if old is None:
            continue
        removed.add(old)
        files.discard(old)
        refs = imports.pop(old, None)
        text = configs.pop(old, None)
        if change.status == RENAMED and old in unreadable:
            moved_unreadable.add(change.path)
        unreadable.discard(old)
        if change.status == RENAMED:
            if refs is not None:
                moved_imports[change.path] = refs
            if text is not None:
                moved_configs[change.path] = text
    for change in changes:
        if change.status == REMOVED:
            continue
        path, content = change.path, change.content
        files.add(path)
        if not settings.is_parsed(path):
            imports.pop(path, None)
            unreadable.discard(path)
        elif content is not None:
            found = extract_file(content, path, settings)
            imports[path] = tuple(found or ())
            unreadable.discard(path)
            if found is None:
                unreadable.add(path)
        else:
            imports[path] = moved_imports.get(path, imports.get(path, ()))
            if path in moved_unreadable:
                unreadable.add(path)
        if _is_config(path, settings) or path in configs:
            if content is not None and len(content) <= settings.max_config_bytes:
                configs[path] = content.decode("utf-8", "replace")
            elif content is not None:
                configs.pop(path, None)
            elif path in moved_configs:
                configs[path] = moved_configs[path]
    return assemble(files, imports, configs, settings, removed - files, unreadable)


def commit_changes(
    source: RepoSource,
    head: str,
    entries: Iterable[DiffEntry],
    base: RepoGraph,
    settings: GraphSettings | None = None,
) -> list[FileChange]:
    """`FileChange`s for `overlay`, with the new content of code and config files."""
    settings = settings or source.settings
    entries = list(entries)

    def needed(entry: DiffEntry) -> int:
        """Size limit of a file whose content is needed, else 0."""
        if _is_config(entry.path, settings) or entry.path in base.configs:
            return settings.max_config_bytes
        return settings.max_source_bytes if settings.is_parsed(entry.path) else 0

    limit = max(settings.max_source_bytes, settings.max_config_bytes)
    contents = source.read_blobs(head, [e.oid for e in entries if e.oid and needed(e)], limit)
    changes: list[FileChange] = []
    for entry in entries:
        content = None
        if entry.oid and needed(entry):
            content = contents[entry.oid]
            if content is None or len(content) > needed(entry):
                content = b""  # too large to read: treated as a file without imports
        changes.append(FileChange(entry.path, entry.status, entry.previous_path, content))
    return changes


def changed_paths(changes: Iterable[FileChange | DiffEntry]) -> set[str]:
    """Every name touched by `changes` (both names of a renamed file), for `linked_tests`."""
    names: set[str] = set()
    for change in changes:
        names.add(change.path)
        if change.previous_path:
            names.add(change.previous_path)
    return names
