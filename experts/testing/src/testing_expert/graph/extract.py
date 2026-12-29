"""Imports written in one JavaScript or TypeScript file, found with tree-sitter.

Only literal specifiers are kept. The file is parsed, never executed. A file with syntax errors
still gives the imports tree-sitter could recover. Besides imports it finds reference paths, the
setup files named by test runner configs, and the `<script>` blocks of Vue and Svelte files.
"""

from __future__ import annotations

import re
import time
import warnings
from bisect import bisect_left
from collections.abc import Iterator, Sequence
from functools import lru_cache

import tree_sitter_javascript as ts_js
import tree_sitter_typescript as ts_ts
from tree_sitter import Language, Node, Parser

from .settings import GraphSettings, get_settings
from .types import (
    DYNAMIC,
    EXPORT_FROM,
    IMPORT,
    MOCK,
    NON_LITERAL,
    REQUIRE,
    REQUIRE_RESOLVE,
    SETUP,
    SIDE_EFFECT,
    TYPE,
    ImportRef,
)

# Raise this when the extraction changes, so old cache entries are not reused.
EXTRACTOR_VERSION = 2

_MOCK_CALLS = frozenset(
    {
        b"jest.mock",
        b"jest.unstable_mockModule",
        b"jest.requireActual",
        b"vi.mock",
        b"vi.importActual",
    }
)
# tree-sitter reads `await vi.importActual<typeof import('./x')>('./x')` as two comparisons, so
# the argument after the type brackets is matched as text.
_GENERIC_CALL = re.compile(
    rb"""\s{0,100}<[^;]{0,300}?>\s{0,100}\(\s{0,100}(['"])([^'"\\\n]{1,1000})\1"""
)
# DEFAULT: longer "specifiers" are data, not paths.
_MAX_SPECIFIER = 1000
_SETUP_KEYS = frozenset({"setupFiles", "setupFilesAfterEnv", "globalSetup"})
# Every node that gives an import holds one of these words, so other subtrees are skipped.
_WORDS = re.compile(rb"import|require|from|mock|setupFiles|globalSetup")
_REFERENCE_PATH = re.compile(rb"""///\s{0,100}<reference\s{1,100}path\s{0,100}=\s{0,100}(['"])""")
# `<script ...>` of a .vue or .svelte file; an attribute value may hold `>`.
_SCRIPT_OR_COMMENT = re.compile(rb"<!--|<script(?=[\s/>])", re.IGNORECASE)
_ATTRIBUTE = re.compile(rb"""[^>"']+|"[^"]*"|'[^']*'""")
_SCRIPT_END = re.compile(rb"</script\s{0,100}>", re.IGNORECASE)
_LANG = re.compile(rb"""\blang\s{0,10}=\s{0,10}["']?(tsx?)\b""")
_CHECK_EVERY = 4096  # nodes between two looks at the clock


class _OverBudget(Exception):
    """A file needed more than `max_parse_seconds`."""


def parser_kind(path: str) -> str:
    """How this file is read: the grammar `ts`, `tsx` or `js`, or `sfc` for script blocks."""
    lower = path.lower()
    if lower.endswith(get_settings().component_extensions):
        return "sfc"
    if lower.endswith(".tsx"):
        return "tsx"
    if lower.endswith((".ts", ".mts", ".cts")):
        return "ts"
    return "js"


@lru_cache(maxsize=3)
def _grammar(kind: str) -> Parser:
    if kind == "js":
        return Parser(Language(ts_js.language()))
    make = ts_ts.language_tsx if kind == "tsx" else ts_ts.language_typescript
    return Parser(Language(make()))


def _literal(node: Node | None) -> str | None:
    """Text of a string or of a template without `${}`; None for anything else."""
    if node is None or node.type not in ("string", "template_string"):
        return None
    if node.type == "template_string" and any(
        c.type == "template_substitution" for c in node.named_children
    ):
        return None
    raw = node.text
    if raw is None or len(raw) < 2 or len(raw) > _MAX_SPECIFIER or raw[-1:] != raw[:1]:
        return None
    return raw[1:-1].decode("utf-8", "replace")


def _has_token(node: Node, token: str) -> bool:
    return any(not c.is_named and c.type == token for c in node.children)


def _in_type_position(ancestors: Sequence[Node]) -> bool:
    """True for `typeof import('x')` and `import('x').Name` written as a type."""
    for parent in reversed(ancestors[-6:]):
        if parent.type in ("type_query", "type_annotation", "type_arguments"):
            return True
        if parent.type == "unary_expression":
            return _has_token(parent, "typeof")
        if parent.type not in ("member_expression", "nested_type_identifier"):
            return False
    return False


def _import_statement(node: Node) -> ImportRef | None:
    specifier = _literal(node.child_by_field_name("source"))
    if specifier is None:
        return None
    if _has_token(node, "type") or _has_token(node, "typeof"):
        return ImportRef(specifier, TYPE)
    if not any(c.type == "import_clause" for c in node.named_children):
        return ImportRef(specifier, SIDE_EFFECT)
    return ImportRef(specifier, IMPORT)


def _call(node: Node, ancestors: Sequence[Node]) -> ImportRef | None:
    function = node.child_by_field_name("function")
    arguments = node.child_by_field_name("arguments")
    if function is None or arguments is None or arguments.type != "arguments":
        return None
    if function.type == "import":
        kind = DYNAMIC
    elif function.type == "identifier" and function.text == b"require":
        kind = REQUIRE
    elif function.type == "member_expression" and function.end_byte - function.start_byte < 40:
        name = b"".join((function.text or b"").split())
        if name == b"require.resolve":
            kind = REQUIRE_RESOLVE
        elif name in _MOCK_CALLS:
            kind = MOCK
        else:
            return None
    else:
        return None
    first = next((c for c in arguments.named_children if c.type != "comment"), None)
    specifier = _literal(first)
    if specifier is None:
        # A mock of `import('./x')` is picked up by the inner import.
        counted = first is not None and kind in (DYNAMIC, REQUIRE)
        return ImportRef("", NON_LITERAL) if counted else None
    if kind == DYNAMIC and _in_type_position(ancestors):
        kind = TYPE
    return ImportRef(specifier, kind)


def _generic_mock(node: Node, parent: Node | None, source: bytes) -> ImportRef | None:
    if node.end_byte - node.start_byte >= 40:
        return None
    if b"".join((node.text or b"").split()) not in _MOCK_CALLS:
        return None
    if parent is not None and parent.type == "call_expression":
        return None
    match = _GENERIC_CALL.match(source, node.end_byte)
    return ImportRef(match.group(2).decode("utf-8", "replace"), MOCK) if match else None


def _setup(node: Node) -> list[ImportRef]:
    """The literal files of a `setupFiles: ...` property."""
    key = node.child_by_field_name("key")
    value = node.child_by_field_name("value")
    if key is None or value is None or key.end_byte - key.start_byte > 40:
        return []
    name = _literal(key) if key.type == "string" else (key.text or b"").decode("utf-8", "replace")
    if name not in _SETUP_KEYS:
        return []
    items = value.named_children if value.type == "array" else [value]
    return [ImportRef(text, SETUP) for item in items if (text := _literal(item)) is not None]


def _refs_of(node: Node, ancestors: Sequence[Node], source: bytes) -> list[ImportRef]:
    ref: ImportRef | None = None
    kind = node.type
    if kind == "import_statement":
        ref = _import_statement(node)
    elif kind == "export_statement":
        specifier = _literal(node.child_by_field_name("source"))
        if specifier is not None:
            ref = ImportRef(specifier, TYPE if _has_token(node, "type") else EXPORT_FROM)
    elif kind == "import_require_clause":
        specifier = _literal(node.child_by_field_name("source"))
        if specifier is not None:
            ref = ImportRef(specifier, REQUIRE)
    elif kind == "call_expression":
        ref = _call(node, ancestors)
    elif kind == "member_expression":
        owner = node.child_by_field_name("object")
        name = node.child_by_field_name("property")
        if owner is not None and name is not None:
            if owner.type == "identifier" and name.type == "property_identifier":
                ref = _generic_mock(node, ancestors[-1] if ancestors else None, source)
    elif kind == "pair":
        return _setup(node)
    return [] if ref is None else [ref]


def _references(root: Node) -> Iterator[ImportRef]:
    """`/// <reference path="x" />` lines; TypeScript reads them only before the first statement."""
    cursor = root.walk()
    if not cursor.goto_first_child():
        return
    while cursor.node is not None and cursor.node.type in ("comment", "hash_bang_line"):
        node = cursor.node
        if node.end_byte - node.start_byte <= _MAX_SPECIFIER + 200:
            text = node.text or b""
            match = _REFERENCE_PATH.match(text)
            if match:
                close = text.find(match.group(1), match.end())
                if close > match.end():
                    path = text[match.end() : close].decode("utf-8", "replace")
                    # The path is relative to the file, with or without `./`.
                    yield ImportRef(path if path.startswith((".", "/")) else f"./{path}", TYPE)
        if not cursor.goto_next_sibling():
            return


def _parse(source: bytes, kind: str, deadline: float) -> list[ImportRef]:
    """The imports of one piece of JavaScript or TypeScript, in file order.

    The tree is walked here and not with a tree-sitter query: queries and `Node.parent` take
    quadratic time on deeply nested files.
    """
    words = [m.start() for m in _WORDS.finditer(source)]
    reference = b"<reference" in source
    if not words and not reference:
        return []
    left = deadline - time.monotonic()
    if left <= 0:
        raise _OverBudget
    parser = _grammar(kind)
    with warnings.catch_warnings():
        # Deprecated, but its replacement crashes tree-sitter 0.25.2 when it interrupts.
        warnings.simplefilter("ignore", DeprecationWarning)
        parser.timeout_micros = max(1, int(left * 1_000_000))  # type: ignore[misc]
    try:
        tree = parser.parse(source)
    except ValueError:
        parser.reset()  # or the next parse would continue this one
        raise _OverBudget from None

    found = list(_references(tree.root_node)) if reference else []
    cursor = tree.walk()
    ancestors: list[Node] = []
    visited = 0
    while True:
        visited += 1
        if visited % _CHECK_EVERY == 0 and time.monotonic() > deadline:
            raise _OverBudget
        node = cursor.node
        assert node is not None
        next_word = bisect_left(words, node.start_byte)
        if next_word < len(words) and words[next_word] < node.end_byte:
            found += _refs_of(node, ancestors, source)
            if cursor.goto_first_child():
                ancestors.append(node)
                continue
        while not cursor.goto_next_sibling():
            if not cursor.goto_parent():
                return found
            ancestors.pop()


def _script_blocks(source: bytes) -> Iterator[tuple[str, bytes]]:
    """(grammar, content) of every `<script>` block; one pass over the file."""
    position = 0
    while match := _SCRIPT_OR_COMMENT.search(source, position):
        if match.group() == b"<!--":
            end = source.find(b"-->", match.end())
            if end < 0:
                return
            position = end + 3
            continue
        position = match.end()
        while attribute := _ATTRIBUTE.match(source, position):
            position = attribute.end()
        if source[position : position + 1] != b">":
            return
        attributes = source[match.end() : position]
        closing = _SCRIPT_END.search(source, position + 1)
        if closing is None:
            return
        position = closing.end()
        if not attributes.endswith(b"/"):
            lang = _LANG.search(attributes)
            grammar = lang.group(1).decode() if lang else "js"
            yield grammar, source[match.end() + len(attributes) + 1 : closing.start()]


def extract_file(
    source: bytes, path: str, settings: GraphSettings | None = None
) -> list[ImportRef] | None:
    """Every import in `source`, in file order; None when it takes over the time budget.

    Empty for other or oversized files.
    """
    settings = settings or get_settings()
    if not settings.is_read(path) or len(source) > settings.max_source_bytes:
        return []
    deadline = time.monotonic() + settings.max_parse_seconds
    kind = parser_kind(path)
    try:
        if kind != "sfc":
            return _parse(source, kind, deadline)
        return [r for how, block in _script_blocks(source) for r in _parse(block, how, deadline)]
    except _OverBudget:
        return None


def extract_imports(source: bytes, path: str) -> list[ImportRef]:
    """Like `extract_file`, with an empty list for a file over the time budget."""
    return extract_file(source, path) or []
