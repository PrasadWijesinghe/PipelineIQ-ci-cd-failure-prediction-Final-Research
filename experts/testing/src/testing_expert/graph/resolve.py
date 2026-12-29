"""Turns an import specifier into a file of the repository.

Works on the set of paths of one commit plus the text of its `package.json` and `tsconfig` files.
Nothing is read from disk and nothing is run.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from typing import Any

from .settings import GraphSettings

INTERNAL = "internal"
EXTERNAL = "external"
UNRESOLVED = "unresolved"

TSCONFIG_NAMES = ("tsconfig.json", "jsconfig.json")

_NODE_BUILTINS = frozenset(
    "assert async_hooks buffer child_process cluster console constants crypto dgram "
    "diagnostics_channel dns domain events fs http http2 https inspector module net os path "
    "perf_hooks process punycode querystring readline repl stream string_decoder sys timers tls "
    "trace_events tty url util v8 vm wasi worker_threads zlib".split()
) | frozenset(
    "assert/strict dns/promises fs/promises inspector/promises path/posix path/win32 "
    "readline/promises stream/consumers stream/promises stream/web timers/promises "
    "util/types".split()
)
_PROTOCOL = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
# Strings are matched first so that `//` inside them is not taken as a comment. Unterminated
# strings and comments run to the end, which keeps the scan linear on hostile input.
_COMMENTS = re.compile(r'("(?:\\.|[^"\\\n])*"?)|//[^\n]*|/\*(?:.*?\*/|.*)', re.DOTALL)
_TRAILING_COMMA = re.compile(r'("(?:\\.|[^"\\\n])*"?)|,(?=\s*[}\]])')
# TypeScript lets `./x.js` mean the source file `x.ts`.
_TS_TWINS = {
    ".js": (".ts", ".tsx", ".d.ts"),
    ".jsx": (".tsx",),
    ".mjs": (".mts", ".d.mts"),
    ".cjs": (".cts", ".d.cts"),
}
_DECLARATIONS = (".d.ts", ".d.mts", ".d.cts")
_ENTRY_FIELDS = ("source", "module", "main")
_CONDITIONS = ("source", "development", "import", "module", "require", "node", "default")
# DEFAULT: limits for hostile config files (`extends` chains, nested `exports`, alias lists).
_MAX_DEPTH = 8
_MAX_ENTRIES = 500


def parse_jsonc(text: str) -> Any:
    """JSON with comments and trailing commas; None when it cannot be read."""
    cleaned = _COMMENTS.sub(lambda m: m.group(1) or " ", text.lstrip("\ufeff"))
    cleaned = _TRAILING_COMMA.sub(lambda m: m.group(1) or "", cleaned)
    try:
        return json.loads(cleaned)
    except (ValueError, RecursionError):
        return None


def join_path(folder: str, target: str) -> str | None:
    """`folder/target` normalised; "" is the repo root and None is outside the repository."""
    joined = posixpath.normpath(posixpath.join(folder, target))
    if joined == ".":
        return ""
    if joined == ".." or joined.startswith(("../", "/")):
        return None
    return joined


@dataclass(frozen=True)
class Resolution:
    """Where one specifier points: `status` is internal, external or unresolved."""

    status: str
    path: str | None = None


@dataclass(frozen=True)
class _Alias:
    prefix: str
    suffix: str
    wildcard: bool
    targets: tuple[str, ...]

    def match(self, specifier: str) -> str | None:
        """The text matched by `*` (or "" for an exact pattern); None when it does not match."""
        if not self.wildcard:
            return "" if specifier == self.prefix else None
        if len(specifier) < len(self.prefix) + len(self.suffix):
            return None
        if not specifier.startswith(self.prefix) or not specifier.endswith(self.suffix):
            return None
        return specifier[len(self.prefix) : len(specifier) - len(self.suffix)]


@dataclass(frozen=True)
class _TsConfig:
    base_url: str | None = None
    paths_dir: str = ""
    aliases: tuple[_Alias, ...] = ()


def _alias(pattern: str, targets: Any) -> _Alias | None:
    if not isinstance(targets, list) or pattern.count("*") > 1:
        return None
    prefix, star, suffix = pattern.partition("*")
    kept = tuple(t for t in targets[:_MAX_ENTRIES] if isinstance(t, str))
    return _Alias(prefix, suffix, bool(star), kept)


def _condition_targets(value: Any, depth: int = 0) -> Iterator[tuple[bool, str]]:
    """Every file named by an `exports` value as (is a type declaration, path), best first."""
    if depth > _MAX_DEPTH:
        return
    if isinstance(value, str):
        yield value.endswith(_DECLARATIONS), value
    elif isinstance(value, list):
        for item in value[:_MAX_ENTRIES]:
            yield from _condition_targets(item, depth + 1)
    elif isinstance(value, dict):

        def rank(key: str) -> int:
            if key.startswith("types"):
                return len(_CONDITIONS) + 1
            return _CONDITIONS.index(key) if key in _CONDITIONS else len(_CONDITIONS)

        for key in sorted(value, key=rank)[:_MAX_ENTRIES]:
            for is_type, target in _condition_targets(value[key], depth + 1):
                yield is_type or key.startswith("types"), target


def _map_targets(mapping: dict[str, Any], key: str) -> list[tuple[bool, str]]:
    """Look `key` up in an `exports` or `imports` table, exact first, then `*` patterns."""
    if key in mapping and "*" not in key:
        return list(_condition_targets(mapping[key]))
    best: tuple[int, str, Any] | None = None
    for pattern, value in mapping.items():
        prefix, star, suffix = pattern.partition("*")
        if not star or len(key) < len(prefix) + len(suffix):
            continue
        if key.startswith(prefix) and key.endswith(suffix):
            if best is None or len(prefix) > best[0]:
                best = (len(prefix), key[len(prefix) : len(key) - len(suffix)], value)
    if best is None:
        return []
    return [(t, p.replace("*", best[1])) for t, p in _condition_targets(best[2])]


class Resolver:
    """Resolves the imports of one commit."""

    def __init__(
        self, paths: Set[str], configs: Mapping[str, str], settings: GraphSettings
    ) -> None:
        self._paths = paths
        self._configs = configs
        self._settings = settings
        self._extensions = (*settings.extensions, ".json", ".d.ts")
        self._json: dict[str, dict[str, Any]] = {}
        self._tsconfigs: dict[str, _TsConfig] = {}
        self._nearest: dict[tuple[str, tuple[str, ...]], str | None] = {}
        self._cache: dict[tuple[str, str], Resolution] = {}
        self._packages = self._find_packages()

    # -- config files -------------------------------------------------------------------------

    def _data(self, path: str) -> dict[str, Any]:
        if path not in self._json:
            data = parse_jsonc(self._configs.get(path, ""))
            self._json[path] = data if isinstance(data, dict) else {}
        return self._json[path]

    def _find_packages(self) -> dict[str, str]:
        found: dict[str, str] = {}
        manifests = [
            p
            for p in self._configs
            if posixpath.basename(p) == "package.json" and not self._settings.is_ignored(p)
        ]
        # DEFAULT: when two folders use one package name, the one nearest the root wins.
        for path in sorted(manifests, key=lambda p: (p.count("/"), p)):
            name = self._data(path).get("name")
            if isinstance(name, str) and name:
                found.setdefault(name, posixpath.dirname(path))
        return found

    def _nearest_config(self, folder: str, names: tuple[str, ...]) -> str | None:
        key = (folder, names)
        if key not in self._nearest:
            current = folder
            while True:
                candidates = (posixpath.join(current, name) for name in names)
                hit = next((c for c in candidates if c in self._configs), None)
                if hit is not None or not current:
                    break
                current = posixpath.dirname(current)
            self._nearest[key] = hit
        return self._nearest[key]

    def _tsconfig(self, path: str, seen: frozenset[str] = frozenset()) -> _TsConfig:
        if path in self._tsconfigs:
            return self._tsconfigs[path]
        if path in seen or len(seen) > _MAX_DEPTH:
            return _TsConfig()
        folder = posixpath.dirname(path)
        data = self._data(path)
        merged = _TsConfig()
        extends = data.get("extends")
        for item in extends if isinstance(extends, list) else [extends]:
            parent = extended_config(folder, item, self._configs)
            if parent is None:
                continue
            inherited = self._tsconfig(parent, seen | {path})
            merged = _TsConfig(
                base_url=inherited.base_url if inherited.base_url is not None else merged.base_url,
                paths_dir=inherited.paths_dir if inherited.aliases else merged.paths_dir,
                aliases=inherited.aliases or merged.aliases,
            )
        options = data.get("compilerOptions")
        if isinstance(options, dict):
            base_url = merged.base_url
            paths_dir, aliases = merged.paths_dir, merged.aliases
            if isinstance(options.get("baseUrl"), str):
                base_url = join_path(folder, options["baseUrl"])
            if isinstance(options.get("paths"), dict):
                entries = list(options["paths"].items())[:_MAX_ENTRIES]
                aliases = tuple(a for k, v in entries if (a := _alias(k, v)) is not None)
                paths_dir = folder
            merged = _TsConfig(base_url, paths_dir, aliases)
        self._tsconfigs[path] = merged
        return merged

    # -- files ---------------------------------------------------------------------------------

    def _with_extensions(self, base: str) -> str | None:
        for extension in self._extensions:
            if base + extension in self._paths:
                return base + extension
        return None

    def _file(self, base: str, depth: int = 0) -> str | None:
        """The file meant by a path: as written, TypeScript twin, extension, or folder."""
        if base:
            if base in self._paths:
                return base
            stem, extension = posixpath.splitext(base)
            for twin in _TS_TWINS.get(extension, ()):
                if stem + twin in self._paths:
                    return stem + twin
            hit = self._with_extensions(base)
            if hit:
                return hit
        return self._folder(base, depth)

    def _folder(self, folder: str, depth: int = 0) -> str | None:
        manifest = posixpath.join(folder, "package.json")
        if folder and manifest in self._configs and depth < _MAX_DEPTH:
            for key in _ENTRY_FIELDS:
                value = self._data(manifest).get(key)
                if not isinstance(value, str):
                    continue
                target = join_path(folder, value)
                if target is None or target == folder:
                    continue
                hit = self._file(target, depth + 1) or self._source_twin(target)
                if hit:
                    return hit
        return self._with_extensions(posixpath.join(folder, "index"))

    def _source_twin(self, target: str) -> str | None:
        """For a build output that is not in Git, the source file it was built from."""
        settings = self._settings
        parts = target.split("/")
        found = [i for i, part in enumerate(parts) if part in settings.output_folders]
        if not found:
            return None
        cut = found[-1]
        head, rest = parts[:cut], parts[cut + 1 :]
        if rest:
            rest[-1] = self._strip_extension(rest[-1])
        variants = [rest]
        if rest and rest[0] in settings.format_folders:
            variants.append(rest[1:])
        for variant in variants:
            base = "/".join([*head, settings.source_folder, *(variant or ["index"])])
            hit = base if base in self._paths else self._with_extensions(base)
            if hit is None:
                hit = self._with_extensions(posixpath.join(base, "index"))
            if hit:
                return hit
        return None

    def _strip_extension(self, name: str) -> str:
        for extension in (*_DECLARATIONS, *self._settings.extensions):
            if name.endswith(extension):
                return name[: -len(extension)].removesuffix(".min")
        return name

    # -- packages ------------------------------------------------------------------------------

    def _entries(self, folder: str, targets: list[tuple[bool, str]], root: bool) -> str | None:
        """First entry that exists (or has a source twin); type declarations come last."""
        built = False
        types: list[str] = []
        for is_type, target in targets:
            path = join_path(folder, target)
            if path is None:
                continue
            if is_type:
                types.append(path)
                continue
            built = built or not self._settings.output_folders.isdisjoint(path.split("/"))
            hit = self._file(path) or self._source_twin(path)
            if hit:
                return hit
        if root and (built or not targets):
            hit = self._with_extensions(
                posixpath.join(folder, self._settings.source_folder, "index")
            )
            if hit:
                return hit
        for path in types:
            hit = self._file(path) or self._source_twin(path)
            if hit:
                return hit
        return None

    def _package(self, folder: str, subpath: str) -> str | None:
        data = self._data(posixpath.join(folder, "package.json"))
        exports = data.get("exports")
        key = f"./{subpath}" if subpath else "."
        targets: list[tuple[bool, str]] = []
        if exports is not None:
            if isinstance(exports, dict) and any(k.startswith(".") for k in exports):
                targets = _map_targets(exports, key)
            elif not subpath:
                targets = list(_condition_targets(exports))
        if not subpath:
            if exports is None:
                for name in (*_ENTRY_FIELDS, "types"):
                    value = data.get(name)
                    if isinstance(value, str):
                        targets.append((name == "types", value))
            return self._entries(folder, targets, root=True) or self._folder(folder)
        hit = self._entries(folder, targets, root=False)
        if hit:
            return hit
        for base in (subpath, posixpath.join(self._settings.source_folder, subpath)):
            path = join_path(folder, base)
            if path is not None:
                hit = self._file(path) or self._source_twin(path)
                if hit:
                    return hit
        return None

    def _subpath_import(self, folder: str, specifier: str) -> str | None:
        # DEFAULT: `#name` imports are read from the nearest package.json "imports" table.
        manifest = self._nearest_config(folder, ("package.json",))
        if manifest is None:
            return None
        table = self._data(manifest).get("imports")
        if not isinstance(table, dict):
            return None
        return self._entries(posixpath.dirname(manifest), _map_targets(table, specifier), False)

    # -- specifiers ----------------------------------------------------------------------------

    def resolve(self, from_path: str, specifier: str) -> Resolution:
        """Resolve `specifier` as written in the file `from_path`."""
        folder = posixpath.dirname(from_path)
        key = (folder, specifier)
        if key not in self._cache:
            self._cache[key] = self._resolve(folder, specifier)
        return self._cache[key]

    def _resolve(self, folder: str, specifier: str) -> Resolution:
        # A query such as `./icon.svg?raw` is a bundler option, not part of the file name.
        name = specifier.split("?", 1)[0]
        if not name or _PROTOCOL.match(name):
            return Resolution(EXTERNAL)
        if name in (".", "..") or name.startswith(("./", "../", "/")):
            return self._found(self._relative(folder, name))

        # Only exact builtin names: `constants/x` can be a folder under `baseUrl`.
        if name in _NODE_BUILTINS:
            return Resolution(EXTERNAL)

        # DEFAULT: `@/` and `~/` are not valid npm names, so they are aliases inside the repo
        # even when no tsconfig explains them (a bundler setting we do not read).
        aliased = name.startswith(("@/", "~/"))
        config_path = self._nearest_config(folder, TSCONFIG_NAMES)
        config = self._tsconfig(config_path) if config_path else _TsConfig()
        matches = [(a, m) for a in config.aliases if (m := a.match(name)) is not None]
        if matches:
            alias, matched = max(matches, key=lambda x: (not x[0].wildcard, len(x[0].prefix)))
            base = config.base_url if config.base_url is not None else config.paths_dir
            for target in alias.targets:
                path = join_path(base, target.replace("*", matched))
                hit = None if path is None else self._file(path)
                if hit:
                    return Resolution(INTERNAL, hit)
            # DEFAULT: a catch-all "*" also matches npm packages, so it proves nothing.
            aliased = aliased or bool(alias.prefix or alias.suffix)

        if name.startswith("#"):
            return self._found(self._subpath_import(folder, name))

        parts = name.split("/")
        size = 2 if name.startswith("@") else 1
        package = "/".join(parts[:size])
        if package in self._packages:
            return self._found(self._package(self._packages[package], "/".join(parts[size:])))

        if config.base_url is not None:
            path = join_path(config.base_url, name)
            hit = None if path is None else self._file(path)
            if hit:
                return Resolution(INTERNAL, hit)
        return Resolution(UNRESOLVED if aliased else EXTERNAL)

    def _relative(self, folder: str, name: str) -> str | None:
        # DEFAULT: `/x` depends on the bundler's root folder, which is not known here.
        if name.startswith("/"):
            return None
        path = join_path(folder, name)
        if path is None:
            return None
        if name.endswith("/") or name in (".", ".."):
            return self._folder(path) or self._source_twin(path)
        # DEFAULT: the source fallback for build outputs also applies to relative imports.
        return self._file(path) or self._source_twin(path)

    @staticmethod
    def _found(path: str | None) -> Resolution:
        return Resolution(UNRESOLVED) if path is None else Resolution(INTERNAL, path)


def extended_config(folder: str, extends: Any, known: Set[str] | Mapping[str, Any]) -> str | None:
    """The file a relative `extends` of a tsconfig in `folder` points to, if it is in `known`."""
    if not isinstance(extends, str) or not extends.startswith("."):
        return None
    target = join_path(folder, extends)
    if target is None:
        return None
    for candidate in (target, f"{target}.json", posixpath.join(target, "tsconfig.json")):
        if candidate in known:
            return candidate
    return None
