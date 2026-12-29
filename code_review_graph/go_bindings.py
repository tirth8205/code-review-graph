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
_IGNORE_DIRECTIVE = re.compile(rb"^(?://go:build|//[ \t]+\+build)[ \t]+ignore[ \t]*$")
_BLOCKS = frozenset({
    "block", "communication_case", "default_case", "expression_case", "type_case",
})
_DECLARATIONS = frozenset({"const_spec", "type_alias", "type_spec", "var_spec"})
_TYPE_DECLARATIONS = frozenset({"type_alias", "type_spec"})
_FUNCTIONS = frozenset({"function_declaration", "method_declaration", "func_literal"})
_PARAMETER_LISTS = frozenset({"parameter_list", "type_parameter_list"})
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
    ignored = path.name.startswith((".", "_"))
    constrained = "_" in stem and stem.rpartition("_")[2] in _PLATFORM_SUFFIXES
    modern_constraints: list[bytes] = []
    legacy_constraints: list[bytes] = []
    for child in root.named_children:
        if child.type == "package_clause":
            identifier = next(
                (part for part in child.named_children if part.type == "package_identifier"),
                None,
            )
            if identifier is not None:
                package = _text(identifier)
        elif child.type == "comment" and not package:
            # A CRLF checkout leaves the carriage return in the comment text.
            directive = (child.text or b"").rstrip(b"\r")
            if _BUILD_DIRECTIVE.match(directive):
                constrained = True
                if directive[2:].lstrip().startswith(b"go:build"):
                    modern_constraints.append(directive)
                else:
                    legacy_constraints.append(directive)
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
    # The conventional standalone ignore constraint excludes generator
    # files. Do not treat a compound expression (e.g. ignore || linux)
    # as excluded, and prefer modern syntax when both are present.
    constraints = modern_constraints or legacy_constraints
    ignored |= len(constraints) == 1 and _IGNORE_DIRECTIVE.fullmatch(constraints[0]) is not None
    return {
        "go_package": package,
        **({"go_build_ignored": True} if ignored else {}),
        "go_package_names": symbols,
        "go_build_constrained": constrained,
        **({"go_dot_imports": dot_imports} if dot_imports else {}),
    }, file_names


def _visible_ranges(
    root: Node,
) -> tuple[dict[str, list[tuple[int, int, int | None]]], list[tuple[Node, str]]]:
    """Record bindings' byte ranges and bare calls in one iterative AST walk."""
    by_name: dict[str, list[tuple[int, int, int | None]]] = defaultdict(list)
    calls: list[tuple[Node, str]] = []

    def bind(names: list[str], start: int, end: int, type_offset: int | None = None) -> None:
        for name in names:
            if name != "_":
                by_name[name].append((start, end, type_offset))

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
                    # A bare result type such as ``*pkg.Helper`` names no value.
                    if parameters is None or parameters.type not in _PARAMETER_LISTS:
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
            type_offset = node.start_byte if kind in _TYPE_DECLARATIONS else None
            start = type_offset if type_offset is not None else node.end_byte
            bind(_names(node, "name"), start, scope.end_byte, type_offset)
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


def go_package_evidence(root: Node, path: Path) -> tuple[dict, set[int], dict[int, int]]:
    """Return file data, package call IDs and exact local type offsets by call ID."""
    file_extra, file_names = _file_bindings(root, path)
    if not file_extra or root.has_error or file_extra.get("go_build_ignored"):
        # Recovered declarations still help other files. The lexical bindings
        # in an incomplete tree cannot safely override a caller's legacy path.
        # Go never builds an ignored file with its package, so its calls keep
        # the legacy same-file path too.
        return file_extra, set(), {}

    by_name, calls = _visible_ranges(root)
    interval_cache: dict[str, tuple[list[int], list[int]]] = {}

    def shadows(name: str, offset: int) -> bool:
        if name not in interval_cache:
            starts: list[int] = []
            ends: list[int] = []
            for start, end, _ in sorted(by_name.get(name, ()), key=lambda item: item[:2]):
                if starts and start <= ends[-1]:
                    ends[-1] = max(ends[-1], end)
                else:
                    starts.append(start)
                    ends.append(end)
            interval_cache[name] = starts, ends
        starts, ends = interval_cache[name]
        index = bisect_right(starts, offset) - 1
        return index >= 0 and offset < ends[index]

    package_calls: set[int] = set()
    local_types: dict[int, int] = {}
    type_names = {
        name for name, ranges in by_name.items()
        if any(type_offset is not None for _, _, type_offset in ranges)
    }
    for call, name in calls:
        if name in {"_", "init"}:
            continue
        offset = call.start_byte
        if not shadows(name, offset):
            if name not in file_names:
                package_calls.add(call.id)
        elif name in type_names:
            # The innermost visible binding is the last one to begin.
            # A local variable or parameter can shadow a local type again.
            visible = (item for item in by_name[name] if item[0] <= offset < item[1])
            _, _, type_offset = max(visible, key=lambda item: (item[0], -item[1]))
            if type_offset is not None:
                local_types[call.id] = type_offset
    return file_extra, package_calls, local_types
