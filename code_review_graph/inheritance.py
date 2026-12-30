"""Which class a name means, and which ancestor declares an inherited method.

``this.handle()`` in ``Leaf`` runs ``Alpha.handle`` when ``Leaf extends Alpha``
and only ``Alpha`` declares ``handle``. The parser reads one file, so it writes
``<leaf file>::Leaf.handle``, which names no node, and ``callers_of`` on
``Alpha.handle`` finds nothing. The same goes for ``pet.getName()`` when
``getName`` is declared on ``Pet``'s base class. See: #984

This index answers both questions from the stored graph:

* A class is known by its qualified name, never by its short name alone. Two
  files may each declare a ``Widget``.
* A name in an ``extends`` clause, or a declared receiver type, means a class
  only when the file says which one: the same file, a file it imports, a Java
  ``java_type`` or same-package class, or a PHP class in the same namespace.
* An inherited method is the nearest one up the superclass chain. For Java, a
  method that cannot take the number of arguments the call passes is not it:
  ``d.text()`` runs ``Base.text()`` when ``Doc`` only adds ``text(String)``.
  See: #1356
* Where a class has more than one parent that could hold code (Python), the
  method must be the only declaration among all ancestors, so no lookup order
  can pick another. A parent the graph cannot name stops the walk, because it
  may declare the method itself.

Contributed in idea by #1036 (Anthony Ala).
"""

from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from typing import Optional

#: Languages where a class has one superclass and its other parents are
#: interfaces. A parent the graph cannot name is then taken to be an interface
#: when another parent is a known class.
_SINGLE_SUPERCLASS = frozenset({
    "java", "csharp", "typescript", "tsx", "javascript", "php",
})

#: What may hold a comma or a bracket that separates no Java parameter.
_JAVA_LITERAL_OR_COMMENT = re.compile(
    r'"(?:\\.|[^"\\])*"|' r"'(?:\\.|[^'\\])*'|/\*.*?\*/|//[^\n]*", re.DOTALL,
)
_JAVA_RECEIVER_PARAMETER = re.compile(r"\bthis\s*$")

#: How far up a chain to walk before giving up.
_MAX_DEPTH = 32


def _load_extra(raw: Optional[str]) -> dict:
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_interface(language: str, extra: dict) -> bool:
    """Does this Class node hold no code a subclass inherits through extends?"""
    if language == "java":
        return extra.get("java_kind") == "interface"
    if language in ("typescript", "tsx"):
        return extra.get("typescript_kind") in (
            "interface_declaration", "type_alias_declaration",
        )
    if language == "php":
        return extra.get("php_kind") in ("interface", "trait")
    return False


def _strip_type(raw: str) -> str:
    """``Base<T>`` -> ``Base``; ``Foo[]`` -> ``Foo``; whitespace trimmed."""
    text = raw.strip()
    for stop in ("<", "(", "["):
        text = text.split(stop, 1)[0]
    return text.strip()


def java_params_rank(params: Optional[str], count: int) -> int:
    """Return 1 for possible fixed arity, 2 for expanded varargs, 0 for mismatch.

    Equal arity varargs may receive an array directly. Unknown parameter lists
    are conservative candidates: the graph does not resolve argument types.
    """
    text = _JAVA_LITERAL_OR_COMMENT.sub(" ", params or "").strip()
    if not (text.startswith("(") and text.endswith(")")):
        return 1
    declared: list[str] = [""]
    depth = 0
    for char in text[1:-1]:
        if char == "," and depth == 0:
            declared.append("")
            continue
        if char in "(<[{":
            depth += 1
        elif char in ")>]}":
            depth -= 1
        declared[-1] += char
    if depth != 0:
        return 1
    # ``Doc this`` names the receiver, not an argument.
    declared = [
        one for one in declared if one.strip() and not _JAVA_RECEIVER_PARAMETER.search(one)
    ]
    if count == len(declared):
        return 1
    if declared and "..." in declared[-1] and count >= len(declared) - 1:
        return 2
    return 0


class InheritanceIndex:
    """Class identities, their parents and their methods, read once from a graph.

    ``import_targets`` maps each file to the files it imports, as
    ``GraphStore._import_evidence`` builds it. ``raw_imports`` maps a file to
    the imports that name no file, short name to full name: a Java test under
    ``src/test`` imports ``org.acme.owner.Owner`` that way. The full name finds
    the class, or shows it comes from outside the graph, so a same-package class
    with that short name is not mistaken for it.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        import_targets: dict[str, set[str]],
        raw_imports: dict[str, dict[str, str]],
    ) -> None:
        self._imports = import_targets
        self._raw_imports = raw_imports
        # qualified name -> (short name, file, language, is_interface)
        self._classes: dict[str, tuple[str, str, str, bool]] = {}
        self._by_name: dict[str, list[str]] = {}
        self._java_fqcn: dict[str, Optional[str]] = {}
        self._java_package: dict[str, str] = {}
        for row in conn.execute(
            "SELECT qualified_name, name, file_path, parent_name, language, extra "
            "FROM nodes WHERE kind = 'Class'"
        ):
            qualified = row["qualified_name"]
            language = row["language"] or ""
            extra = _load_extra(row["extra"])
            self._classes[qualified] = (
                row["name"], row["file_path"], language,
                _is_interface(language, extra),
            )
            self._by_name.setdefault(row["name"], []).append(qualified)
            package = extra.get("java_package")
            if language == "java" and isinstance(package, str) and package:
                self._java_package.setdefault(row["file_path"], package)
                outer = f"{row['parent_name']}." if row["parent_name"] else ""
                fqcn = f"{package}.{outer}{row['name']}"
                # Two nodes for one name is no evidence for either.
                self._java_fqcn[fqcn] = (
                    qualified if fqcn not in self._java_fqcn else None
                )

        self._php_namespaces: dict[str, set[str]] = {}
        for row in conn.execute(
            "SELECT file_path, extra FROM nodes "
            "WHERE kind = 'File' AND extra LIKE '%\"php_namespaces\"%'"
        ):
            declared = _load_extra(row["extra"]).get("php_namespaces")
            if isinstance(declared, list):
                self._php_namespaces[row["file_path"]] = {
                    ns for ns in declared if isinstance(ns, str) and ns
                }
        # ``App\Mail\Mailer`` -> its class node, like ``_java_fqcn``.
        self._php_fqn: dict[str, Optional[str]] = {}
        for qualified, (name, file_path, language, _) in self._classes.items():
            if language != "php":
                continue
            for namespace in self._php_namespaces.get(file_path, ()):
                fqn = f"{namespace}\\{name}"
                self._php_fqn[fqn] = qualified if fqn not in self._php_fqn else None

        # (class, method name) -> the method node. A method's qualified name is
        # ``<file>::<parent_name>.<name>``, so its class is everything before
        # the last dot.
        self._methods: dict[tuple[str, str], str] = {}
        # The parameter lists of every Java method of that name in that class.
        self._java_params: dict[tuple[str, str], list[tuple[str, Optional[str]]]] = {}
        for row in conn.execute(
            "SELECT qualified_name, name, language, params FROM nodes "
            "WHERE kind IN ('Function', 'Test') AND parent_name IS NOT NULL"
        ):
            owner = row["qualified_name"].rpartition(".")[0]
            if owner in self._classes:
                key = (owner, row["name"])
                self._methods.setdefault(key, row["qualified_name"])
                if row["language"] == "java":
                    self._java_params.setdefault(key, []).append(
                        (row["qualified_name"], row["params"]),
                    )

        self._raw_parents: dict[str, list[tuple[str, dict]]] = {}
        for row in conn.execute(
            "SELECT source_qualified, target_qualified, extra FROM edges "
            "WHERE kind = 'INHERITS'"
        ):
            if row["source_qualified"] in self._classes:
                self._raw_parents.setdefault(row["source_qualified"], []).append(
                    (row["target_qualified"], _load_extra(row["extra"])),
                )

        self._parents: dict[str, tuple[list[str], bool]] = {}
        self._inherited: dict[tuple[str, str, Optional[int]], Optional[str]] = {}

    # -- Lookups ------------------------------------------------------------

    def is_class(self, qualified_name: str) -> bool:
        return qualified_name in self._classes

    def has_parents(self, qualified_name: str) -> bool:
        return qualified_name in self._raw_parents

    def java_package(self, file_path: str) -> Optional[str]:
        """The package a Java file declares, as the parser recorded it."""
        return self._java_package.get(file_path)

    def method_of(
        self, class_name: str, method: str, arguments: Optional[int] = None,
    ) -> Optional[str]:
        """The method *class_name* declares itself, if any.

        With *arguments*, a Java method that cannot take that many is no answer.
        """
        found = self._methods.get((class_name, method))
        if found is None or arguments is None:
            return found
        overloads = self._java_params.get((class_name, method))
        if overloads:
            return next(iter(self._java_methods_at(class_name, method, arguments)[1]), None)
        return found

    def _java_methods_at(
        self, class_name: str, method: str, arguments: int,
    ) -> tuple[int, list[str]]:
        ranked = [
            (java_params_rank(params, arguments), identity)
            for identity, params in self._java_params.get((class_name, method), ())
        ]
        best = min((rank for rank, _ in ranked if rank), default=0)
        return best, [identity for rank, identity in ranked if rank == best and best]

    def is_java_class(self, class_name: str) -> bool:
        return class_name in self._classes and self._classes[class_name][2] == "java"

    def java_call_candidates(
        self, class_name: str, method: str, arguments: int, *, include_self: bool = True,
    ) -> list[str]:
        """Arity-compatible identities in the nearest class for the best phase.

        Fixed arity is tried before expanded varargs (JLS 15.12.2). Types and
        Java's most-specific rule are not modeled; same-phase candidates in
        the nearest class remain ambiguous. A branching chain still uses the
        existing conservative inheritance lookup.
        """
        current = class_name
        seen = {current}
        expanded: list[str] = []
        for depth in range(_MAX_DEPTH):
            if depth or include_self:
                rank, candidates = self._java_methods_at(current, method, arguments)
                if rank == 1:
                    return candidates
                if rank == 2 and not expanded:
                    expanded = candidates
            parents, unknown = self._parents_of(current)
            if len(parents) > 1:
                inherited = self._only_declaration(current, method, arguments)
                if inherited is not None:
                    owner = inherited.rpartition(".")[0]
                    rank, candidates = self._java_methods_at(owner, method, arguments)
                    if rank == 1 or not expanded:
                        return candidates
                break
            if not parents or parents[0] in seen or (
                unknown and self._classes[current][2] not in _SINGLE_SUPERCLASS
            ):
                break
            current = parents[0]
            seen.add(current)
        return expanded

    def is_shared_name(self, name: str, language: str) -> bool:
        """Do two or more classes in *language* carry this short name?"""
        short = name.rpartition(".")[2]
        return sum(self._classes[c][2] == language for c in self._by_name.get(short, [])) > 1

    def resolve_type(
        self, raw: str, context_file: str, language: str,
    ) -> Optional[str]:
        """The one class *raw* can mean when written in *context_file*.

        None when the file gives no evidence, when two classes fit, or when the
        name comes from outside the graph.
        """
        text = _strip_type(raw)
        if language == "php":
            absolute = text.startswith("\\")
            namespace, _, name = text.strip("\\").rpartition("\\")
        else:
            absolute = False
            namespace, name = "", text.rpartition(".")[2]
        candidates = self._by_name.get(name, [])
        if not candidates:
            return None
        if namespace:
            # ``\App\Base`` or ``Sub\Base``: the namespace says which. A
            # relative one sits under the file's namespace, or under the
            # namespace a ``use`` gave its first part.
            wanted = {namespace}
            if not absolute:
                head, _, rest = namespace.partition("\\")
                wanted = {
                    f"{ns}\\{namespace}"
                    for ns in self._php_namespaces.get(context_file, ())
                }
                for target in self._imports.get(context_file, ()):
                    if target.rpartition("\\")[2] == head and "\\" in target:
                        wanted.add(f"{target}\\{rest}" if rest else target)
            return self._only([
                c for c in candidates
                if self._php_namespaces.get(self._classes[c][1], set()) & wanted
            ])
        same_file = [c for c in candidates if self._classes[c][1] == context_file]
        if same_file:
            return self._only(same_file)
        full_name = self._raw_imports.get(context_file, {}).get(name)
        if full_name is not None and language == "java":
            # None when the class is outside the graph (``java.util.Date``).
            return self._java_fqcn.get(full_name)
        if full_name is not None and language == "php":
            return self._php_fqn.get(full_name.strip("\\"))
        imported_files = self._imports.get(context_file, set())
        imported = [c for c in candidates if self._classes[c][1] in imported_files]
        if imported:
            return self._only(imported)
        if language == "java":
            package = self._java_package.get(context_file)
            if package:
                return self._only([
                    c for c in candidates
                    if self._java_package.get(self._classes[c][1]) == package
                ])
            # No ``package`` line: the class is in the default package, whose
            # files sit side by side, as the parser takes them.
            folder = posixpath.dirname(context_file)
            return self._only([
                c for c in candidates
                if self._classes[c][2] == "java"
                and self._classes[c][1] not in self._java_package
                and posixpath.dirname(self._classes[c][1]) == folder
            ])
        if language == "php":
            namespaces = self._php_namespaces.get(context_file, set())
            if namespaces:
                return self._only([
                    c for c in candidates
                    if self._php_namespaces.get(self._classes[c][1], set())
                    & namespaces
                ])
        return None

    def inherited_method(
        self, class_name: str, method: str, arguments: Optional[int] = None,
    ) -> Optional[str]:
        """The ancestor method a call to *method* on *class_name* runs, if sure.

        The class itself is not consulted: callers check ``method_of`` first.
        """
        key = (class_name, method, arguments)
        if key not in self._inherited:
            self._inherited[key] = self._walk(class_name, method, arguments)
        return self._inherited[key]

    # -- Internals ------------------------------------------------------------

    @staticmethod
    def _only(candidates: list[str]) -> Optional[str]:
        unique = set(candidates)
        return next(iter(unique)) if len(unique) == 1 else None

    def _resolve_parent(self, child: str, raw: str, extra: dict) -> Optional[str]:
        if raw in self._classes:
            return raw
        _, child_file, language, _ = self._classes[child]
        if language == "java":
            java_type = extra.get("java_type")
            if isinstance(java_type, str) and "." in _strip_type(java_type):
                # The parser read the imports and the package for us.
                return self._java_fqcn.get(_strip_type(java_type))
        return self.resolve_type(raw, child_file, language)

    def _parents_of(self, class_name: str) -> tuple[list[str], bool]:
        """(parents that can hold inherited code, whether any parent is unknown)."""
        if class_name not in self._parents:
            child_is_interface = self._classes[class_name][3]
            known: list[str] = []
            unknown = False
            for raw, extra in self._raw_parents.get(class_name, ()):
                parent = self._resolve_parent(class_name, raw, extra)
                if parent is None:
                    unknown = True
                elif parent == class_name:
                    continue
                elif self._classes[parent][3] and not child_is_interface:
                    # An implemented interface hands down no method body.
                    continue
                elif parent not in known:
                    known.append(parent)
            self._parents[class_name] = (known, unknown)
        return self._parents[class_name]

    def _walk(
        self, class_name: str, method: str, arguments: Optional[int],
    ) -> Optional[str]:
        current = class_name
        seen = {current}
        for _ in range(_MAX_DEPTH):
            parents, unknown = self._parents_of(current)
            if len(parents) > 1:
                return self._only_declaration(current, method, arguments)
            if not parents:
                return None
            if unknown and self._classes[current][2] not in _SINGLE_SUPERCLASS:
                return None
            parent = parents[0]
            if parent in seen:
                return None
            seen.add(parent)
            found = self.method_of(parent, method, arguments)
            if found:
                return found
            current = parent
        return None

    def _only_declaration(
        self, class_name: str, method: str, arguments: Optional[int],
    ) -> Optional[str]:
        """The one ancestor declaring *method*, when every ancestor is known."""
        found: set[str] = set()
        seen = {class_name}
        frontier = [class_name]
        for _ in range(_MAX_DEPTH):
            if not frontier:
                break
            next_frontier: list[str] = []
            for current in frontier:
                parents, unknown = self._parents_of(current)
                if unknown:
                    return None
                for parent in parents:
                    if parent in seen:
                        continue
                    seen.add(parent)
                    declared = self.method_of(parent, method, arguments)
                    if declared:
                        found.add(declared)
                    next_frontier.append(parent)
            frontier = next_frontier
        else:
            return None
        return next(iter(found)) if len(found) == 1 else None
