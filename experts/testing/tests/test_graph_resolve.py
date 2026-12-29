"""Each resolution rule and the backwards walk, on in-memory sets of files."""

import json
from collections.abc import Mapping
from typing import Any

import pytest
from testing_expert.graph.build import assemble, is_test_path
from testing_expert.graph.resolve import Resolver, parse_jsonc
from testing_expert.graph.settings import GraphSettings, get_settings, load_settings
from testing_expert.graph.types import ImportRef
from testing_expert.graph.walk import linked_tests


def settings() -> GraphSettings:
    return get_settings()


def resolver(files: list[str], configs: Mapping[str, Any] | None = None) -> Resolver:
    texts = {k: v if isinstance(v, str) else json.dumps(v) for k, v in (configs or {}).items()}
    return Resolver({*files, *texts}, texts, settings())


def target(r: Resolver, specifier: str, from_path: str = "src/a.ts") -> str | None:
    found = r.resolve(from_path, specifier)
    return found.path if found.status == "internal" else found.status


@pytest.mark.parametrize(
    ("specifier", "expected"),
    [
        ("./b", "src/b.ts"),
        ("./b.ts", "src/b.ts"),
        ("./b.js", "src/b.ts"),
        ("./view.js", "src/view.tsx"),
        ("./view.jsx", "src/view.tsx"),
        ("./esm.mjs", "src/esm.mts"),
        ("./common.cjs", "src/common.cts"),
        ("./real.js", "src/real.js"),
        ("./data.json", "src/data.json"),
        ("./icon.svg?raw", "src/icon.svg"),
        ("./dir", "src/dir/index.js"),
        ("./dir/", "src/dir/index.js"),
        ("./types", "src/types.d.ts"),
        ("..", "index.js"),
        (".", "src/index.ts"),
        ("../lib/util", "lib/util.js"),
        ("./missing", "unresolved"),
        ("../../outside", "unresolved"),
        ("/abs", "unresolved"),
    ],
)
def test_relative_imports(specifier: str, expected: str) -> None:
    r = resolver(
        [
            "index.js", "lib/util.js", "src/a.ts", "src/b.ts", "src/view.tsx", "src/esm.mts",
            "src/common.cts", "src/real.js", "src/real.ts", "src/data.json", "src/icon.svg",
            "src/dir/index.js", "src/types.d.ts", "src/index.ts",
        ]
    )  # fmt: skip
    assert target(r, specifier) == expected


@pytest.mark.parametrize(
    "specifier", ["react", "node:fs", "node:test", "fs/promises", "@scope/pkg/sub", "virtual:x"]
)
def test_packages_and_builtins_are_external(specifier: str) -> None:
    assert target(resolver(["src/a.ts"]), specifier) == "external"


def test_folder_named_like_a_builtin_under_base_url() -> None:
    r = resolver(["src/constants/a.ts"], {"tsconfig.json": {"compilerOptions": {"baseUrl": "src"}}})
    assert target(r, "constants/a") == "src/constants/a.ts"
    assert target(r, "constants") == "external"


def test_folder_with_package_json_main() -> None:
    r = resolver(["src/p/lib/main.js"], {"src/p/package.json": {"main": "lib/main.js"}})
    assert target(r, "./p") == "src/p/lib/main.js"


def test_tsconfig_paths_base_url_and_extends() -> None:
    base = """// shared settings
    {
      /* comment */
      "compilerOptions": {
        "baseUrl": "..",
        "paths": { "@app/*": ["src/app/*"], "exact": ["src/exact.ts"], "~/*": ["nowhere/*"], },
      },
    }"""
    r = resolver(
        ["src/app/x.ts", "src/exact.ts", "src/plain.ts", "src/a.ts"],
        {"config/tsconfig.base.json": base, "tsconfig.json": {"extends": "./config/tsconfig.base"}},
    )
    assert target(r, "@app/x") == "src/app/x.ts"
    assert target(r, "exact") == "src/exact.ts"
    assert target(r, "src/plain") == "src/plain.ts"  # baseUrl
    assert target(r, "@app/gone") == "unresolved"
    assert target(r, "~/thing") == "unresolved"
    assert target(r, "lodash") == "external"


def test_nearest_config_wins_and_jsconfig_counts() -> None:
    r = resolver(
        ["one.ts", "pkg/two.js", "pkg/src/a.js"],
        {
            "tsconfig.json": {"compilerOptions": {"paths": {"#x": ["./one.ts"]}}},
            "pkg/jsconfig.json": {"compilerOptions": {"paths": {"#x": ["./two.js"]}}},
        },
    )
    assert target(r, "#x", "pkg/src/a.js") == "pkg/two.js"
    assert target(r, "#x", "a.ts") == "one.ts"


def test_catch_all_alias_does_not_make_packages_unresolved() -> None:
    r = resolver(
        ["types/local.ts"],
        {"tsconfig.json": {"compilerOptions": {"paths": {"*": ["types/*"]}}}},
    )
    assert target(r, "local") == "types/local.ts"
    assert target(r, "react") == "external"


def test_extends_cycle_and_broken_config() -> None:
    r = resolver(
        ["a.ts", "b.ts"],
        {
            "tsconfig.json": {"extends": "./other.json"},
            "other.json": {"extends": "./tsconfig.json"},
            "sub/tsconfig.json": "{ not json",
        },
    )
    assert target(r, "./b", "a.ts") == "b.ts"
    assert target(r, "react", "sub/x.ts") == "external"


def test_workspace_packages() -> None:
    r = resolver(
        [
            "packages/core/src/index.ts",
            "packages/core/src/sub.ts",
            "packages/core/src/node/index.ts",
            "packages/core/src/features/one.ts",
            "packages/core/client.d.ts",
            "packages/plain/main.js",
            "packages/plain/extra/thing.js",
            "packages/old/src/index.js",
            "packages/old/src/helper.ts",
            "packages/shaped/src/index.ts",
        ],
        {
            "packages/core/package.json": {
                "name": "@org/core",
                "exports": {
                    ".": {"types": "./dist/index.d.ts", "import": "./dist/esm/index.js"},
                    "./sub": "./dist/sub.js",
                    "./node": {"import": "./dist/node/index.js"},
                    "./features/*": "./build/features/*.js",
                    "./client": {"types": "./client.d.ts"},
                },
                "imports": {"#features/*": "./src/features/*.ts"},
            },
            "packages/plain/package.json": {"name": "plain", "main": "main.js"},
            "packages/old/package.json": {"name": "old", "main": "dist/old.cjs.js"},
            "packages/shaped/package.json": {
                "name": "shaped",
                "exports": "./dist/modern/index.js",
            },
        },
    )
    assert target(r, "@org/core") == "packages/core/src/index.ts"
    assert target(r, "@org/core/sub") == "packages/core/src/sub.ts"
    assert target(r, "@org/core/node") == "packages/core/src/node/index.ts"
    assert target(r, "@org/core/features/one") == "packages/core/src/features/one.ts"
    assert target(r, "@org/core/client") == "packages/core/client.d.ts"
    assert target(r, "@org/core/nope") == "unresolved"
    assert target(r, "plain") == "packages/plain/main.js"
    assert target(r, "plain/extra/thing") == "packages/plain/extra/thing.js"
    assert target(r, "old") == "packages/old/src/index.js"
    assert target(r, "old/dist/helper") == "packages/old/src/helper.ts"
    assert target(r, "shaped") == "packages/shaped/src/index.ts"
    assert target(r, "#features/one", "packages/core/src/index.ts") == (
        "packages/core/src/features/one.ts"
    )
    assert target(r, "#nothing", "packages/core/src/index.ts") == "unresolved"
    assert target(r, "../dist/sub.js", "packages/core/test/a.ts") == "packages/core/src/sub.ts"


def test_fixture_package_names_are_not_workspaces() -> None:
    r = resolver(["a.ts"], {"test/fixtures/react/package.json": {"name": "react"}})
    assert target(r, "react") == "external"


def test_jsonc_keeps_slashes_in_strings_and_tolerates_hostile_text() -> None:
    assert parse_jsonc('{"a": "http://x/*y", "b": [1, 2,], }') == {"a": "http://x/*y", "b": [1, 2]}
    assert parse_jsonc("[" * 100_000) is None
    assert parse_jsonc("/*" * 200_000) is None
    assert parse_jsonc('"' + "\\" * 100_001) is None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("test/a.js", True),
        ("packages/x/test/a.js", True),
        ("src/__tests__/a.ts", True),
        ("src/a.spec.ts", True),
        ("src/a.ts", False),
        ("test/data.json", False),
        ("test/fixtures/a.js", False),
        ("node_modules/x/a.test.js", False),
    ],
)
def test_test_files(path: str, expected: bool) -> None:
    assert is_test_path(path, settings()) is expected


def _refs(*specifiers: str) -> tuple[ImportRef, ...]:
    return tuple(ImportRef(s, "import") for s in specifiers)


def test_walk_is_cycle_safe_and_depth_limited() -> None:
    imports = {
        "a.ts": _refs("./b"),
        "b.ts": _refs("./c", "./a", "./gone"),
        "c.ts": _refs("./a"),
        "x.test.ts": _refs("./a", "./c"),
        "y.test.ts": _refs("./a"),
    }
    graph = assemble(set(imports), imports, {}, settings())
    assert (graph.unresolved, graph.internal_imports) == (1, 8)
    assert graph.forward["b.ts"] == {"a.ts", "c.ts"}
    assert graph.reverse["a.ts"] == {"c.ts", "b.ts", "x.test.ts", "y.test.ts"}

    links = linked_tests(graph, ["c.ts"], max_depth=10)
    assert dict(links.distances) == {"x.test.ts": 1, "y.test.ts": 3}
    assert (links.reached, links.total_tests, links.changed_tests) == (2, 2, 0)
    assert dict(linked_tests(graph, ["c.ts"], 2).distances) == {"x.test.ts": 1}
    both = linked_tests(graph, ["y.test.ts", "c.ts", "unknown.md"], 10)
    assert both.distances["y.test.ts"] == 0
    assert (both.changed_tests, both.changed_files) == (1, 3)


def test_type_imports_link_only_when_configured(tmp_path: Any) -> None:
    imports = {"x.test.ts": (ImportRef("./t", "type"),)}
    files = {"x.test.ts", "t.ts"}
    off = assemble(files, imports, {}, settings())
    assert off.reverse == {}
    assert off.internal_imports == 1

    from testing_expert.graph.settings import find_config_file

    text = (
        find_config_file()
        .read_text()
        .replace("follow_type_imports: false", "follow_type_imports: true")
    )
    changed = tmp_path / "config" / "test_graph.yaml"
    changed.parent.mkdir()
    changed.write_text(text)
    loaded = load_settings(changed)
    assert loaded.cache_dir == tmp_path / "data" / "graph"
    assert assemble(files, imports, {}, loaded).reverse["t.ts"] == {"x.test.ts"}


def test_invalid_settings(tmp_path: Any) -> None:
    bad = tmp_path / "test_graph.yaml"
    bad.write_text("extensions: [.js]\n")
    with pytest.raises(ValueError, match="invalid graph settings"):
        load_settings(bad)
    bad.write_text("a: [" * 50_000)
    with pytest.raises(ValueError):
        load_settings(bad)
