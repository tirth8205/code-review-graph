"""Source-only evidence for Go's unqualified package function calls.

This is not a Go type checker or build planner. Member calls retain their
existing resolution; package declarations and dot imports supply bare-name evidence.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from tree_sitter import Node

GO_BARE_CALL_KEY = "go_bare_call"

# Go's filename rule uses past and present GOOS/GOARCH names, not the host's.
# See https://go.dev/src/internal/syslist/syslist.go and 'go help buildconstraint'.
_PLATFORM_SUFFIXES = frozenset("""
    aix android darwin dragonfly freebsd hurd illumos ios js linux nacl
    netbsd openbsd plan9 solaris wasip1 windows zos
    386 amd64 amd64p32 arm armbe arm64 arm64be loong64 mips mipsle mips64
    mips64le mips64p32 mips64p32le ppc ppc64 ppc64le riscv riscv64 s390
    s390x sparc sparc64 wasm
""".split())
_BUILD_DIRECTIVE = re.compile(rb"^//[ \t]*(?:go:build|\+build)(?:\s|$)")
_BLOCKS = frozenset({
    "block", "communication_case", "default_case", "expression_case", "type_case",
})
_DECLARATIONS = frozenset({"const_spec", "type_alias", "type_spec", "var_spec"})
_TYPE_DECLARATIONS = frozenset({"type_alias", "type_spec"})
_FUNCTIONS = frozenset({"function_declaration", "method_declaration", "func_literal"})
_INIT_SCOPES = frozenset({
    "if_statement", "expression_switch_statement", "type_switch_statement", "for_statement",
})


def _text(node: Node) -> str:
    return (node.text or b"").decode("utf-8", errors="replace")


def _names(node: Node, field: str) -> list[str]:
    """The identifiers named by a declaration field, not selectors in it."""
    return [
        _text(name)
        for child in node.children_by_field_name(field)
        for name in (child.named_children if child.type == "expression_list" else [child])
        if name.type in {"identifier", "type_identifier"}
    ]


def _declaration_specs(node: Node) -> Iterator[Node]:
    for child in node.named_children:
        if child.type in _DECLARATIONS:
            yield child
        elif child.type.endswith("_spec_list"):
            yield from child.named_children


def _file_bindings(root: Node, path: Path) -> tuple[dict, set[str]]:
    """Collect literal package identity, its declarations, and import shadowing."""
    package = ""
    symbols: dict[str, bool] = {}
    file_names: set[str] = set()
    dot_imports: list[str] = []
    stem = path.stem.removesuffix("_test")
    constrained = (
        stem.startswith((".", "_"))
        or ("_" in stem and stem.rpartition("_")[2] in _PLATFORM_SUFFIXES)
    )
    for child in root.named_children:
        if child.type == "package_clause":
            identifier = next(
                (part for part in child.named_children if part.type == "package_identifier"),
                None,
            )
            if identifier is not None:
                package = _text(identifier)
        elif child.type == "comment":
            constrained |= bool(_BUILD_DIRECTIVE.match(child.text or b""))
        elif child.type == "import_declaration":
            specs = (
                part
                for item in child.named_children
                for part in (item.named_children if item.type == "import_spec_list" else [item])
                if part.type == "import_spec"
            )
            for spec in specs:
                alias = spec.child_by_field_name("name")
                literal = spec.child_by_field_name("path")
                if literal is not None and _text(literal).strip('"\x60') == "C":
                    constrained = True
                if alias is not None:
                    name = _text(alias)
                    if name == "." and literal is not None:
                        dot_imports.append(_text(literal).strip('"`'))
                    file_names.add(name)
        elif child.type == "function_declaration":
            for name in _names(child, "name"):
                if name not in {"_", "init"}:
                    symbols[name] = name not in symbols
        else:
            for spec in _declaration_specs(child):
                for name in _names(spec, "name"):
                    if name != "_":
                        # A named type can be the target of a conversion.
                        symbols[name] = spec.type in _TYPE_DECLARATIONS and name not in symbols
    if not package or package == "_":
        return {}, file_names
    return {
        "go_package": package,
        "go_package_names": symbols,
        "go_build_constrained": constrained,
        **({"go_dot_imports": dot_imports} if dot_imports else {}),
    }, file_names


def _visible_ranges(
    root: Node,
) -> tuple[dict[str, list[tuple[int, int]]], list[tuple[Node, str]]]:
    """Record bindings' byte ranges and bare calls in one iterative AST walk."""
    by_name: dict[str, list[tuple[int, int]]] = defaultdict(list)
    calls: list[tuple[Node, str]] = []

    def bind(names: list[str], start: int, end: int) -> None:
        for name in names:
            if name != "_":
                by_name[name].append((start, end))

    stack = [(root, root)]
    while stack:
        node, scope = stack.pop()
        kind = node.type
        if kind in _BLOCKS:
            scope = node
        if kind == "call_expression":
            callee = node.child_by_field_name("function")
            if callee is not None and callee.type == "identifier":
                calls.append((node, _text(callee)))
        elif kind in _FUNCTIONS:
            body = node.child_by_field_name("body")
            if body is not None:
                for field in ("parameters", "result", "receiver", "type_parameters"):
                    parameters = node.child_by_field_name(field)
                    if parameters is None:
                        continue
                    for parameter in parameters.named_children:
                        bind(_names(parameter, "name"), body.start_byte, body.end_byte)
                # A generic method declares type parameters in its receiver's
                # type arguments, not a separate type_parameters field.
                receiver = node.child_by_field_name("receiver")
                if receiver is not None:
                    parts = list(receiver.named_children)
                    while parts:
                        part = parts.pop()
                        if part.type == "type_arguments":
                            bind(
                                [_text(arg).strip() for arg in part.named_children],
                                body.start_byte, body.end_byte,
                            )
                        else:
                            parts.extend(part.named_children)
        elif kind in _DECLARATIONS and scope != root:
            start = node.start_byte if kind in _TYPE_DECLARATIONS else node.end_byte
            bind(_names(node, "name"), start, scope.end_byte)
        elif kind == "short_var_declaration":
            outer = node.parent
            if outer is not None and outer.type == "for_clause":
                outer = outer.parent
            if outer is None or outer.type not in _INIT_SCOPES:
                outer = scope
            bind(_names(node, "left"), node.end_byte, outer.end_byte)
        elif kind == "range_clause" and any(part.type == ":=" for part in node.children):
            loop = node.parent
            body = loop.child_by_field_name("body") if loop is not None else None
            if body is not None:
                bind(_names(node, "left"), body.start_byte, body.end_byte)
        elif kind == "type_switch_statement":
            names = _names(node, "alias")
            for case in node.named_children:
                if case.type not in {"default_case", "type_case"}:
                    continue
                for statements in case.named_children:
                    if statements.type == "statement_list":
                        bind(names, statements.start_byte, case.end_byte)
        elif kind == "receive_statement" and any(part.type == ":=" for part in node.children):
            if node.parent is not None:
                bind(_names(node, "left"), node.end_byte, node.parent.end_byte)
        stack.extend((child, scope) for child in node.named_children)
    return by_name, calls


def go_package_evidence(root: Node, path: Path) -> tuple[dict, set[int]]:
    """Return storable file data and the call IDs with no visible local binding."""
    file_extra, file_names = _file_bindings(root, path)
    if not file_extra or root.has_error:
        # Recovered declarations still help other files. The lexical bindings
        # in an incomplete tree cannot safely override a caller's legacy path.
        return file_extra, set()

    by_name, calls = _visible_ranges(root)
    interval_cache: dict[str, tuple[list[int], list[int]]] = {}

    def shadows(name: str, offset: int) -> bool:
        if name not in interval_cache:
            starts: list[int] = []
            ends: list[int] = []
            for start, end in sorted(by_name.get(name, ())):
                if starts and start <= ends[-1]:
                    ends[-1] = max(ends[-1], end)
                else:
                    starts.append(start)
                    ends.append(end)
            interval_cache[name] = starts, ends
        starts, ends = interval_cache[name]
        index = bisect_right(starts, offset) - 1
        return index >= 0 and offset < ends[index]

    return file_extra, {
        call.id for call, name in calls
        if name not in file_names
        and name not in {"_", "init"}
        and not shadows(name, call.start_byte)
    }
