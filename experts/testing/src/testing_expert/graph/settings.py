"""Loads config/test_graph.yaml into typed settings, and the list of repos we may read."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from shared.file_tags import glob_to_regex

CONFIG_ENV = "TEST_GRAPH_FILE"
_FILENAME = "test_graph.yaml"
_REPOS_FILENAME = "test.yaml"
# DEFAULT: our own config files are tiny; anything larger is a mistake.
_MAX_YAML_BYTES = 1_000_000


_glob = lru_cache(maxsize=256)(glob_to_regex)


@dataclass(frozen=True)
class GraphSettings:
    """Every tunable of the import map."""

    extensions: tuple[str, ...]
    ignored_folders: frozenset[str]
    test_folders: frozenset[str]
    output_folders: frozenset[str]
    source_folder: str
    format_folders: frozenset[str]
    max_depth: int
    follow_type_imports: bool
    max_source_bytes: int
    max_config_bytes: int
    max_config_files: int
    max_files: int
    git_seconds: float
    fetch_seconds: float
    clone_seconds: float
    cache_dir: Path
    survey_commits: int
    survey_scan_factor: int
    # Files whose `<script>` blocks are read.
    component_extensions: tuple[str, ...] = (".svelte", ".vue")
    type_test_patterns: tuple[str, ...] = ("**/*.test-d.*",)
    runner_configs: tuple[str, ...] = ("vite*.config*.*", "vitest.workspace.*", "jest*.config*.*")
    max_parse_seconds: float = 5.0

    def is_type_test(self, path: str) -> bool:
        """True for a test of types only, run by the type checker."""
        return any(_glob(p).fullmatch(path) for p in self.type_test_patterns)

    def is_runner_config(self, path: str) -> bool:
        """True for a Vite, Vitest or Jest config written in JavaScript or TypeScript."""
        name = PurePosixPath(path).name
        return self.is_code(path) and any(_glob(p).fullmatch(name) for p in self.runner_configs)

    def is_read(self, path: str) -> bool:
        """True for a file that can hold imports: code or a component."""
        return path.lower().endswith((*self.extensions, *self.component_extensions))

    def is_code(self, path: str) -> bool:
        """True for a JavaScript or TypeScript file."""
        return path.lower().endswith(self.extensions)

    def is_ignored(self, path: str) -> bool:
        """True when a folder of `path` is in `ignored_folders`."""
        return not self.ignored_folders.isdisjoint(PurePosixPath(path).parts[:-1])

    def is_parsed(self, path: str) -> bool:
        """True when the imports of this file are read."""
        return self.is_read(path) and not self.is_ignored(path)


def find_config_file() -> Path:
    """Locate the YAML: `TEST_GRAPH_FILE`, else `config/` in a parent folder of this file."""
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override)
    for parent in Path(__file__).resolve().parents:
        candidate = parent / "config" / _FILENAME
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(f"config/{_FILENAME} not found; set {CONFIG_ENV}")


def _read_yaml(file: Path) -> dict[str, Any]:
    with file.open("rb") as handle:
        raw = handle.read(_MAX_YAML_BYTES + 1)
    if len(raw) > _MAX_YAML_BYTES:
        raise ValueError(f"{file}: larger than {_MAX_YAML_BYTES} bytes")
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError, RecursionError) as exc:
        raise ValueError(f"{file}: invalid YAML: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{file}: top level must be a mapping")
    return data


def _strings(section: dict[str, Any], key: str, lower: bool = False) -> tuple[str, ...]:
    """A list of the YAML as a tuple; the dataclass default when the key is absent."""
    if key not in section:
        default: tuple[str, ...] = getattr(GraphSettings, key)
        return default
    return tuple(str(v).lower() if lower else str(v) for v in section[key])


def load_settings(path: Path | str | None = None) -> GraphSettings:
    """Read and validate the YAML."""
    file = Path(path) if path else find_config_file()
    raw = _read_yaml(file)
    try:
        resolve, walk, limits = raw["resolve"], raw["walk"], raw["limits"]
        timeouts, survey = raw["timeouts"], raw["survey"]
        cache = Path(str(raw["cache_dir"]))
        if not cache.is_absolute():
            # The config lives in <root>/config/, so relative folders start at <root>.
            cache = file.resolve().parent.parent / cache
        return GraphSettings(
            extensions=tuple(str(e).lower() for e in raw["extensions"]),
            ignored_folders=frozenset(str(f) for f in raw["ignored_folders"]),
            test_folders=frozenset(str(f) for f in raw["test_folders"]),
            output_folders=frozenset(str(f) for f in resolve["output_folders"]),
            source_folder=str(resolve["source_folder"]),
            format_folders=frozenset(str(f) for f in resolve["format_folders"]),
            max_depth=int(walk["max_depth"]),
            follow_type_imports=bool(walk["follow_type_imports"]),
            max_source_bytes=int(limits["max_source_bytes"]),
            max_config_bytes=int(limits["max_config_bytes"]),
            max_config_files=int(limits["max_config_files"]),
            max_files=int(limits["max_files"]),
            git_seconds=float(timeouts["git_seconds"]),
            fetch_seconds=float(timeouts["fetch_seconds"]),
            clone_seconds=float(timeouts["clone_seconds"]),
            cache_dir=cache,
            survey_commits=int(survey["commits"]),
            survey_scan_factor=int(survey["scan_factor"]),
            component_extensions=_strings(raw, "component_extensions", lower=True),
            type_test_patterns=_strings(walk, "type_test_patterns"),
            runner_configs=_strings(walk, "runner_configs"),
            max_parse_seconds=float(
                limits.get("max_parse_seconds", GraphSettings.max_parse_seconds)
            ),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"{file}: invalid graph settings: {exc!r}") from exc


@lru_cache(maxsize=1)
def get_settings() -> GraphSettings:
    """Cached settings for the process."""
    return load_settings()


def load_allowed_repos(path: Path | str | None = None) -> dict[str, str]:
    """Repos listed in config/repos/test.yaml, as `{lower-case name: name as written}`."""
    file = Path(path) if path else find_config_file().parent / "repos" / _REPOS_FILENAME
    repos = _read_yaml(file).get("repos")
    if not isinstance(repos, list):
        raise ValueError(f"{file}: 'repos' must be a list")
    names = [r.get("full_name") for r in repos if isinstance(r, dict)]
    return {n.lower(): n for n in names if isinstance(n, str)}
