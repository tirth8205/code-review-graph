"""C++ scope matching stays fast on scopes a repo file can make as deep as it likes.

A class inside many inline namespaces can be written in 2**k ways, and a
scope that repeats one name gave the matcher as many paths to try. Both come
straight from repo files, so a crafted repo could stall a query or an export.
Added in PR #1254.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

from code_review_graph.constants import (
    CPP_ENCLOSING_CLASSES_KEY,
    CPP_INLINE_NAMESPACES_KEY,
    CPP_NAMESPACE_KEY,
)
from code_review_graph.graph import CppBaseScopes, _cpp_spells, _CppScope

DEPTH = 60


def _all_inline(parts: tuple[str, ...]) -> _CppScope:
    return _CppScope(parts, frozenset(range(len(parts))), False)


def test_spells_matches_with_inline_namespaces_left_out():
    scope = _CppScope(("a", "v1", "b"), frozenset({1}), False)
    assert _cpp_spells(scope, ["a", "b"])
    assert _cpp_spells(scope, ["a", "v1", "b"])
    assert not _cpp_spells(scope, ["a"])
    assert _cpp_spells(scope, ["a"], whole=False)
    assert not _cpp_spells(scope, ["b"])


def test_spells_does_not_backtrack_on_a_repeated_name():
    scope = _all_inline(("a",) * DEPTH)
    started = time.perf_counter()
    assert not _cpp_spells(scope, ["a"] * (DEPTH // 2) + ["b"])
    assert _cpp_spells(scope, ["a"] * (DEPTH // 2))
    assert time.perf_counter() - started < 1.0


def test_declared_in_keeps_scopes_not_every_spelling():
    namespaces = [f"n{index}" for index in range(DEPTH)]
    node = SimpleNamespace(
        name="Base",
        language="cpp",
        extra={
            CPP_NAMESPACE_KEY: ".".join(namespaces),
            CPP_ENCLOSING_CLASSES_KEY: "",
            CPP_INLINE_NAMESPACES_KEY: list(range(DEPTH)),
        },
    )
    store = SimpleNamespace(get_cpp_classes_declaring=lambda name: [node])
    started = time.perf_counter()
    declared = CppBaseScopes(store).declared_in("Base")  # type: ignore[arg-type]
    assert time.perf_counter() - started < 1.0
    assert len(declared) == 1
    (scope,) = declared
    assert _cpp_spells(scope, [])
    assert _cpp_spells(scope, namespaces[::2])


def test_parser_scope_depth_does_not_backtrack_on_a_repeated_name():
    from code_review_graph.parser import CodeParser

    started = time.perf_counter()
    depth = CodeParser._cpp_scope_match_depth(
        ("a",) * DEPTH, tuple(range(DEPTH)), ["a"] * (DEPTH // 2) + ["b"],
    )
    assert depth == DEPTH // 2
    assert time.perf_counter() - started < 1.0
    assert CodeParser._cpp_scope_match_depth(("a", "v1", "b"), (1,), ["a", "b"]) == 2
    assert CodeParser._cpp_scope_match_depth(None, (), ["a"]) is None
