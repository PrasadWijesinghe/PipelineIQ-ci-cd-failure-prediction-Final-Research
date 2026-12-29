"""Every import form of the import map's extractor."""

import dataclasses
import time

import pytest
from testing_expert.graph.extract import extract_file, extract_imports
from testing_expert.graph.settings import get_settings
from testing_expert.graph.types import ImportRef


def refs(code: str, path: str = "a.ts") -> list[tuple[str, str]]:
    return [(r.specifier, r.kind) for r in extract_imports(code.encode(), path)]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("import a from './a'", [("./a", "import")]),
        ("import * as a from './a'\nimport {b} from './b'", [("./a", "import"), ("./b", "import")]),
        ("import './setup'", [("./setup", "side_effect")]),
        ("import type {A} from './t'", [("./t", "type")]),
        ("import type from './a'", [("./a", "import")]),
        ("export {a} from './a'\nexport * from './b'\nexport * as n from './c'",
         [("./a", "export_from"), ("./b", "export_from"), ("./c", "export_from")]),
        ("export type {A} from './t'", [("./t", "type")]),
        ("export const x = 'from'", []),
        ("import x = require('./x')", [("./x", "require")]),
        ("const a = require('x'); require(`./y`)", [("x", "require"), ("./y", "require")]),
        ("const a = await import('./a')", [("./a", "dynamic")]),
        ("require.resolve('./r')", [("./r", "require_resolve")]),
        ("jest.mock('./m', () => ({}))", [("./m", "mock")]),
        ("jest.unstable_mockModule('./m', f)", [("./m", "mock")]),
        ("const a = jest.requireActual('./m')", [("./m", "mock")]),
        ("vi.mock('./m')", [("./m", "mock")]),
        ("await vi.importActual('./m')", [("./m", "mock")]),
        ("vi.mock(import('./m'))", [("./m", "dynamic")]),
        ("type T = typeof import('./t')", [("./t", "type")]),
        ("let a: import('./t').A", [("./t", "type")]),
        ("jest.mock(name); foo.require('./no'); vi.fn('./no')", []),
    ],
)  # fmt: skip
def test_import_forms(code: str, expected: list[tuple[str, str]]) -> None:
    assert refs(code) == expected


def test_generic_import_actual_is_still_a_mock() -> None:
    code = "const m = await vi.importActual<typeof import('./m')>('./m')"
    assert ("./m", "mock") in refs(code)


def test_non_literal_dynamic_imports_are_counted() -> None:
    code = "import(name); require(path.join(a, 'b')); import(`./l/${lang}.js`)"
    assert refs(code) == [("", "non_literal")] * 3


@pytest.mark.parametrize("ext", ["js", "jsx", "ts", "tsx", "mjs", "cjs", "mts", "cts"])
def test_every_extension(ext: str) -> None:
    assert refs("import a from './a'", f"src/x.{ext}") == [("./a", "import")]


def test_jsx_in_js_and_tsx() -> None:
    code = "import A from './a'\nexport const C = () => <A x={require('./b')} />"
    for path in ("c.js", "c.jsx", "c.tsx"):
        assert [r[0] for r in refs(code, path)] == ["./a", "./b"]


def test_other_files_give_nothing() -> None:
    assert extract_imports(b"import a from './a'", "a.vue") == []


def test_broken_syntax_keeps_what_it_can() -> None:
    code = "import a from './a'\nfunction ( {{{ <<< \nconst b = require('./b')\n)))"
    assert ("./a", "import") in refs(code)


def test_binary_and_deeply_nested_input_does_not_crash() -> None:
    assert extract_imports(bytes(range(256)) * 50 + b"import", "a.js") == []
    nested = "(" * 20_000 + "require('./x')" + ")" * 20_000
    assert isinstance(extract_imports(nested.encode(), "a.js"), list)


def test_huge_file_is_skipped() -> None:
    limit = get_settings().max_source_bytes
    source = b"require('./a')\n" + b" " * limit
    assert extract_imports(source, "a.js") == []
    assert extract_imports(source[: limit - 1], "a.js") == [ImportRef("./a", "require")]


def test_reference_paths_are_type_links() -> None:
    code = (
        "#!/usr/bin/env node\n"
        '/// <reference path="./a.d.ts" />\n'
        "// a normal comment\n"
        "/// <reference path='b.d.ts' />\n"
        '/// <reference types="node" />\n'
        "declare const x: number\n"
        '/// <reference path="./late.d.ts" />\n'  # TypeScript ignores it here
    )
    assert refs(code, "types/index.d.ts") == [("./a.d.ts", "type"), ("./b.d.ts", "type")]


def test_setup_keys_are_read_as_literals_only() -> None:
    code = (
        "export default defineConfig({ test: {\n"
        "  setupFiles: ['test-setup.ts', path.join(a, 'no'), `./t.ts`],\n"
        "  'globalSetup': './global.ts',\n"
        "  setupFilesAfterEnv: ['<rootDir>/after.js'],\n"
        "  other: ['./no.ts'], setupFiles: makeList() } })\n"
    )
    assert refs(code, "vitest.config.ts") == [
        ("test-setup.ts", "setup"),
        ("./t.ts", "setup"),
        ("./global.ts", "setup"),
        ("<rootDir>/after.js", "setup"),
    ]


@pytest.mark.parametrize("ext", ["vue", "svelte"])
def test_script_blocks_of_components(ext: str) -> None:
    code = (
        "<!-- <script>import no from './commented'</script> -->\n"
        "<script context=\"module\">import a from './a'</script>\n"
        '<script setup lang="ts" generic="T extends Record<string, any>">\n'
        "import type {T} from './t'\nimport B from './B.vue'\n"
        "</script>\n<template><div>import x from './no'</div></template>\n"
    )
    assert refs(code, f"src/C.{ext}") == [("./a", "import"), ("./t", "type"), ("./B.vue", "import")]


def test_unclosed_script_tags_are_fast() -> None:
    started = time.monotonic()
    for source in ("<script " * 25_000, "<script>" * 25_000, "<!--" * 50_000):
        assert extract_imports(f"{source} import".encode(), "a.vue") == []
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("unit", ["(", "<a>", "vi.mock<"])
def test_hostile_files_are_fast(unit: str) -> None:
    source = (unit * (200_000 // len(unit)) + " import").encode()
    started = time.monotonic()
    extract_imports(source, "a.ts")
    assert time.monotonic() - started < 4


def test_time_budget_interrupts_the_parser() -> None:
    tight = dataclasses.replace(get_settings(), max_parse_seconds=0.05)
    source = b"import {" * 25_000  # tree-sitter alone needs many seconds for this
    started = time.monotonic()
    assert extract_file(source, "a.js", tight) is None
    assert time.monotonic() - started < 2
    # The cached parser is usable again.
    assert extract_file(b"import a from './a'", "a.js", tight) == [ImportRef("./a", "import")]
