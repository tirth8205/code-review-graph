"""Post-build resolver for PHP/Rust/C# scoped calls and receiver-typed calls.

Tree-sitter extraction records a scoped/static call such as ``Mailer::send($x)``
(PHP) or ``Mailer::send(x)`` / ``Self::new()`` (Rust) as a ``CALLS`` edge whose
target is the intermediate ``Class::method`` string.  That string matches
neither the canonical node key (``<file>::Class.method``) nor a bare method
name, so ``callers_of``, ``get_impact_radius`` and ``tests_for`` never see the
edge and report zero callers for a method that is obviously being called
(GitHub #567).

PHP instance calls keep their historical bare method target during parsing.
When a local receiver was directly constructed (``$x = new Type(); $x->run()``),
the parser stores the class as ``extra.receiver_scope`` and this pass uses that
evidence to resolve the call without changing parse-only output (GitHub #745).

C# calls use the dedicated namespace-aware pass in ``csharp_resolver``.

This module runs after the graph is built and rewrites the resolvable
``Class::method`` targets to the canonical qualified name of the defined
method node, in the same style as the Spring/Temporal/ReScript resolvers.

It is deliberately conservative so it never fabricates an edge:

* Only genuine ``Class::method`` targets are considered; already-resolved
  targets (``<file>::Class.method``) are left alone.
* ``self`` / ``static`` (PHP) and ``self`` / ``Self`` (Rust) resolve to the
  enclosing class/type of the caller.
* A target resolves when exactly one ``(class, method)`` node exists in the
  graph and the caller's file backs it (same file, an import naming the class,
  or for PHP the caller's own namespace), or when the caller file's
  ``IMPORTS_FROM`` edges disambiguate between several same-named definitions.
  Being the only match in the graph is not enough on its own.
* Ambiguous or unknown targets (external types such as ``Vec::new`` or
  ``Redis::get`` with no in-graph definition) are left untouched, keeping the
  behaviour of unresolved external calls exactly as it is today.

Rewritten edges are tagged ``confidence_tier = INFERRED`` to distinguish a
heuristically resolved scoped call from a directly-extracted one.

Language notes:

* PHP scopes are namespace-qualified (``App\\Mail\\Mailer``) and PHP keywords
  are case-insensitive, so ``self`` / ``static`` (any case) mean the enclosing
  class.
* Rust scoped calls come through as ``::``-joined path segments.  Only genuine
  two-segment ``Type::method`` targets are resolved; multi-segment module paths
  (``crate::mailer::Mailer::new``) are left alone because resolving them by
  their last two segments would point at an unrelated type.  ``Self`` (the
  associated-function receiver) resolves to the enclosing type, while lowercase
  ``self`` is a *module* path — never a type — so it is not resolved here.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from .csharp_resolver import resolve_csharp_calls

if TYPE_CHECKING:
    from .graph import GraphStore

logger = logging.getLogger(__name__)

# Languages whose scoped/static calls dangle as ``Class::method`` targets.
_SCOPED_LANGUAGES = ("php", "rust")

# Languages whose parsers keep a bare method target and record the receiver
# class in ``extra.receiver_scope`` for this pass to resolve.
_RECEIVER_SCOPE_LANGUAGES = ("php",)

# Node kinds that can be a scoped-call target (methods live under a class).
_METHOD_KINDS = ("Function", "Test", "Method")

# PHP scope receivers (case-insensitive) that mean the enclosing class.
_PHP_SELF_SCOPES = {"self", "static"}

# PHP helper functions treated as Laravel container lookups when not shadowed.
_PHP_CONTAINER_FUNCTIONS = ("app", "resolve")


def _load_php_namespaces(conn) -> dict[str, set[str]]:
    """Map each PHP file path to the lower-cased namespaces it declares."""
    php_namespaces: dict[str, set[str]] = {}
    for row in conn.execute(
        "SELECT file_path, extra FROM nodes WHERE kind = 'File' AND language = 'php'"
    ).fetchall():
        try:
            file_extra = json.loads(row["extra"] or "{}")
        except (json.JSONDecodeError, TypeError):
            file_extra = {}
        declared = file_extra.get("php_namespaces") if isinstance(file_extra, dict) else None
        if isinstance(declared, list):
            php_namespaces[row["file_path"]] = {
                name.casefold() for name in declared if isinstance(name, str)
            }
    return php_namespaces


def php_container_function_keys(
    store: GraphStore,
    php_namespaces: dict[str, set[str]] | None = None,
) -> set[tuple[str, str]]:
    """Return ``(namespace, name)`` pairs for repo-defined PHP ``app``/``resolve`` functions.

    Class methods are ignored; only free functions (``php_function_namespace`` in
    ``extra``, or legacy top-level nodes with no ``parent_name``) shadow the
    global Laravel container helpers (#1304).
    """
    conn = store._conn
    if php_namespaces is None:
        php_namespaces = _load_php_namespaces(conn)
    placeholders = ",".join("?" for _ in _PHP_CONTAINER_FUNCTIONS)
    defined: set[tuple[str, str]] = set()
    for row in conn.execute(
        "SELECT name, file_path, parent_name, extra FROM nodes "
        "WHERE kind IN ('Function', 'Test') AND language = 'php' "
        f"AND LOWER(name) IN ({placeholders})",  # nosec B608
        _PHP_CONTAINER_FUNCTIONS,
    ).fetchall():
        fn_name = row["name"].casefold()
        try:
            node_extra = json.loads(row["extra"] or "{}")
        except (json.JSONDecodeError, TypeError):
            node_extra = {}
        if isinstance(node_extra, dict) and "php_function_namespace" in node_extra:
            ns = str(node_extra["php_function_namespace"]).casefold()
            defined.add((ns, fn_name))
        elif not row["parent_name"]:
            # Legacy graph rows parsed before ``php_function_namespace`` existed.
            file_ns = php_namespaces.get(row["file_path"], set())
            if file_ns:
                for ns in file_ns:
                    defined.add((ns, fn_name))
            else:
                defined.add(("", fn_name))
    return defined

# Separators that split an import target into path segments across languages
# (PHP ``App\Mail\Mailer``, Rust ``crate::mail::Mailer``, resolved paths).
_IMPORT_SEGMENT_SEPARATORS = ("::", "\\", "/")


def _import_segments(target: str) -> list[str]:
    """Split an import target into its path segments on any separator."""
    normalized = target
    for sep in _IMPORT_SEGMENT_SEPARATORS[1:]:
        normalized = normalized.replace(sep, "::")
    return [seg for seg in normalized.split("::") if seg]


def _fold(name: str, language: str) -> str:
    """Case-fold identifiers for PHP (case-insensitive) but not Rust.

    PHP class and function names are matched case-insensitively by the language,
    so ``Mailer::DISPATCH`` and ``mailer::dispatch`` name the same symbol.  Rust
    identifiers are case-sensitive, so ``Mailer::send`` and ``Mailer::Send`` are
    different symbols and must never be conflated.
    """
    return name.casefold() if language == "php" else name


def _path_tokens(file_path: str) -> list[str]:
    """Path split into segments, with the file extension stripped off the last.

    ``/repo/src/Queue/Mailer.php`` → ``["repo", "src", "Queue", "Mailer"]``;
    ``/repo/src/mailer.rs`` → ``["repo", "src", "mailer"]``.
    """
    parts = [p for p in file_path.replace("\\", "/").split("/") if p]
    if parts:
        parts[-1] = parts[-1].rsplit(".", 1)[0]
    return parts


def _path_key(file_path: str) -> str:
    """Normalize path separators for exact resolved-import comparisons."""
    return file_path.replace("\\", "/")


def _path_ends_with(
    path_tokens: list[str], suffix: list[str], language: str
) -> bool:
    """Whether a complete import/module suffix matches a defining file path."""
    if not suffix or len(suffix) > len(path_tokens):
        return False
    path_tail = path_tokens[-len(suffix) :]
    return all(
        _fold(left, language) == _fold(right, language)
        for left, right in zip(path_tail, suffix)
    )


def _safe_import_suffixes(segments: list[str], language: str) -> list[list[str]]:
    """Return complete import suffixes that can safely identify a source path.

    PHP projects commonly map one leading namespace root (for example ``App``)
    onto a source directory. Rust imports carry a trailing type and may start
    with a module-root keyword. We strip only those known structural segments;
    arbitrary leading namespace/module segments are never discarded.
    """
    if language == "php":
        suffixes = [segments]
        if len(segments) > 2:
            suffixes.append(segments[1:])
        return [suffix for suffix in suffixes if len(suffix) >= 2]

    if language == "rust" and len(segments) >= 2:
        module_path = segments[:-1]
        suffixes = [module_path]
        if module_path and module_path[0] in {"crate", "self", "super"}:
            suffixes.append(module_path[1:])
        return [suffix for suffix in suffixes if suffix]

    return []


def _is_unresolved_scoped_target(target: str) -> bool:
    """True when *target* is a raw ``Class::method`` string, not a node key.

    Canonical node names have the shape ``<abs-file>::Class.method`` — the head
    before the first ``::`` is a filesystem path and the tail after the last
    ``::`` contains a ``.``.  A raw scoped call (``Mailer::dispatch``,
    ``App\\Mail\\Mailer::dispatch``) has neither, so it is what we resolve.
    """
    if "::" not in target:
        return False
    head = target.split("::", 1)[0]
    if "/" in head:  # already a <file>::... qualified name
        return False
    tail = target.rsplit("::", 1)[1]
    if "." in tail:  # already a Class.method qualified name
        return False
    return True


def _enclosing_class(source_qualified: str) -> Optional[str]:
    """Return the class/type short name that encloses a caller node, if any.

    ``<file>::Mailer.dispatch`` → ``Mailer``; a free function
    ``<file>::register`` (no ``.``) → ``None``.
    """
    if "::" not in source_qualified:
        return None
    tail = source_qualified.split("::", 1)[1]
    if "." not in tail:
        return None
    return tail.rsplit(".", 1)[0]


def _scope_and_method(
    target: str, language: str
) -> Optional[tuple[Optional[str], str, bool]]:
    """Parse a raw scoped target into ``(class, method, needs_enclosing)``.

    ``class`` is ``None`` when ``needs_enclosing`` is set (``self`` / ``Self`` /
    ``static``), signalling the caller's enclosing class should be used.
    Returns ``None`` for targets that must be left untouched (``parent::``, a
    Rust module path, a lowercase ``self::`` module call, …).
    """
    if language == "php":
        scope, _, method = target.partition("::")
        if not scope or not method or "::" in method:
            return None
        lowered = scope.strip("\\").casefold()
        if lowered in _PHP_SELF_SCOPES:
            return None, method, True
        if lowered == "parent":
            return None
        # Strip a namespace prefix: ``App\Mail\Mailer`` → ``Mailer``.
        class_name = scope.strip("\\").rsplit("\\", 1)[-1]
        if not class_name:
            return None
        return class_name, method, False

    if language == "rust":
        # Only genuine two-segment ``Type::method`` calls are resolvable;
        # longer module paths are deliberately left alone.
        segments = target.split("::")
        if len(segments) != 2:
            return None
        scope, method = segments
        if not scope or not method:
            return None
        if scope == "Self":
            return None, method, True
        if scope == "self":
            # ``self::foo`` is a module-relative function, never a type method.
            return None
        return scope, method, False

    return None


def resolve_scoped_calls(store: GraphStore, repo_root: Path | None = None) -> dict:
    """Rewrite evidence-backed scoped CALLS targets to node qualified names.

    Safe to call repeatedly. PHP/Rust skip resolved edges; C# re-evaluates
    retained source references and only writes bindings that have changed.

    Returns a dict with resolution counts for telemetry.
    """
    csharp_stats = resolve_csharp_calls(store, repo_root)
    conn = store._conn

    lang_placeholders = ",".join("?" for _ in _SCOPED_LANGUAGES)
    # file_language: file_path → language, restricted to the scoped languages.
    file_language: dict[str, str] = {
        row["file_path"]: row["language"]
        for row in conn.execute(
            "SELECT DISTINCT file_path, language FROM nodes "
            f"WHERE language IN ({lang_placeholders})",  # nosec B608
            _SCOPED_LANGUAGES,
        ).fetchall()
    }
    if not file_language:
        return csharp_stats

    # ------------------------------------------------------------------
    # method_map: (language, class_key, method_key) → [qualified, ...]
    # Keyed by language so a PHP class never resolves a same-named Rust type;
    # keys are case-folded for PHP only (Rust identifiers are case-sensitive).
    # ------------------------------------------------------------------
    method_map: dict[tuple[str, str, str], list[str]] = {}
    file_of: dict[str, str] = {}
    kind_placeholders = ",".join("?" for _ in _METHOD_KINDS)
    for row in conn.execute(
        "SELECT name, parent_name, qualified_name, file_path, language FROM nodes "
        f"WHERE kind IN ({kind_placeholders}) "  # nosec B608
        f"AND language IN ({lang_placeholders}) "  # nosec B608
        "AND parent_name IS NOT NULL",
        (*_METHOD_KINDS, *_SCOPED_LANGUAGES),
    ).fetchall():
        lang = row["language"]
        key = (lang, _fold(row["parent_name"], lang), _fold(row["name"], lang))
        method_map.setdefault(key, []).append(row["qualified_name"])
        file_of[row["qualified_name"]] = row["file_path"]

    scoped_file_list = sorted(file_language.keys())
    php_namespaces = _load_php_namespaces(conn)
    defined_php_container_funcs = php_container_function_keys(store, php_namespaces)

    calls_rows = []
    for start in range(0, len(scoped_file_list), 450):
        batch = scoped_file_list[start : start + 450]
        placeholders = ",".join("?" for _ in batch)
        calls_rows.extend(
            conn.execute(
                "SELECT id, source_qualified, target_qualified, extra, file_path, line "
                f"FROM edges WHERE kind = 'CALLS' AND file_path IN ({placeholders})",
                batch,
            ).fetchall()
        )

    # Reconcile PHP container edges shadowed by repo-defined app()/resolve()
    # free functions even when method_map is empty (#1304).
    changed = False
    remaining_calls = []
    for row in calls_rows:
        language = file_language.get(row["file_path"])
        if language != "php":
            remaining_calls.append(row)
            continue
        try:
            extra = json.loads(row["extra"] or "{}")
        except (json.JSONDecodeError, TypeError):
            extra = {}
        if not isinstance(extra, dict):
            extra = {}
        container_fn = extra.get("container_function")
        container_ns = extra.get("container_namespaces")
        if (
            isinstance(container_fn, str)
            and isinstance(container_ns, list)
            and any(
                (str(ns).casefold(), container_fn.casefold())
                in defined_php_container_funcs
                for ns in container_ns
            )
        ):
            target = row["target_qualified"]
            if extra.get("laravel_kind") == "container_lookup":
                conn.execute("DELETE FROM edges WHERE id = ?", (row["id"],))
                for tb_row in conn.execute(
                    "SELECT id, extra FROM edges WHERE kind = 'TESTED_BY' "
                    "AND source_qualified = ? AND target_qualified = ? "
                    "AND file_path = ? AND line = ?",
                    (target, row["source_qualified"], row["file_path"], row["line"]),
                ).fetchall():
                    try:
                        tb_extra = json.loads(tb_row["extra"] or "{}")
                    except (json.JSONDecodeError, TypeError):
                        tb_extra = {}
                    if (
                        isinstance(tb_extra, dict)
                        and tb_extra.get("laravel_kind") == "container_lookup"
                    ):
                        conn.execute("DELETE FROM edges WHERE id = ?", (tb_row["id"],))
                changed = True
                continue
            if extra.get("receiver_resolution") == "container_receiver":
                restored_target = target
                for extra_key in (
                    "receiver_scope",
                    "receiver_type",
                    "receiver_resolution",
                    "container_function",
                    "container_namespaces",
                ):
                    extra.pop(extra_key, None)
                if extra.pop("scoped_resolved", None):
                    extra.pop("scoped_via", None)
                    raw_target = extra.pop("container_raw_target", None)
                    if isinstance(raw_target, str) and raw_target:
                        restored_target = raw_target
                else:
                    extra.pop("container_raw_target", None)
                serialized_extra = json.dumps(extra)
                conn.execute(
                    "UPDATE edges SET target_qualified = ?, extra = ?, "
                    "confidence_tier = 'EXTRACTED' WHERE id = ?",
                    (restored_target, serialized_extra, row["id"]),
                )
                for tb_row in conn.execute(
                    "SELECT id, extra FROM edges WHERE kind = 'TESTED_BY' "
                    "AND source_qualified = ? AND target_qualified = ? "
                    "AND file_path = ? AND line = ?",
                    (target, row["source_qualified"], row["file_path"], row["line"]),
                ).fetchall():
                    try:
                        tb_extra = json.loads(tb_row["extra"] or "{}")
                    except (json.JSONDecodeError, TypeError):
                        tb_extra = {}
                    if (
                        isinstance(tb_extra, dict)
                        and tb_extra.get("receiver_resolution") == "container_receiver"
                    ):
                        conn.execute(
                            "UPDATE edges SET source_qualified = ?, extra = ?, "
                            "confidence_tier = 'EXTRACTED' WHERE id = ?",
                            (restored_target, serialized_extra, tb_row["id"]),
                        )
                changed = True
                continue
        remaining_calls.append(row)

    if not method_map:
        if changed:
            store.commit()
        return {
            "files_indexed": len(file_language) + csharp_stats["files_indexed"],
            "calls_resolved": csharp_stats["calls_resolved"],
        }

    # ------------------------------------------------------------------
    # imports_by_file: caller file → set of imported target strings, used to
    # disambiguate between several same-named definitions.
    # ------------------------------------------------------------------
    imports_by_file: dict[str, set[str]] = {}
    for start in range(0, len(scoped_file_list), 450):
        batch = scoped_file_list[start : start + 450]
        placeholders = ",".join("?" for _ in batch)
        for row in conn.execute(
            "SELECT file_path, target_qualified FROM edges "
            f"WHERE kind = 'IMPORTS_FROM' AND file_path IN ({placeholders})",
            batch,
        ).fetchall():
            imports_by_file.setdefault(row["file_path"], set()).add(
                row["target_qualified"]
            )

    def disambiguate(
        candidates: list[str], caller_file: str, class_name: str, language: str
    ) -> Optional[str]:
        imported = imports_by_file.get(caller_file, set())
        if not imported:
            return None
        # (1) Prefer a candidate whose defining file is explicitly imported.
        # #574's PHP import resolver rewrites resolvable ``use`` targets to the
        # absolute path of the class file, so a direct path match is exact.
        imported_paths = {
            _path_key(target)
            for target in imported
            if "/" in target or "\\" in target
        }
        matched = [
            candidate
            for candidate in candidates
            if _path_key(file_of.get(candidate, "")) in imported_paths
        ]
        if len(matched) == 1:
            return matched[0]
        # (2) Fall back to a fully-qualified ``use`` target that could not be
        # resolved to a path (no composer/module map). A candidate must match a
        # complete normalized import suffix, not merely have the longest partial
        # overlap. Otherwise an unrelated import such as
        # ``App\Warehouse\Queue\Mailer`` could be fabricated as
        # ``src/Order/Queue/Mailer.php`` just because both end in Queue/Mailer.
        matched_by_suffix: set[str] = set()
        for candidate in candidates:
            tokens = _path_tokens(file_of.get(candidate, ""))
            for target in imported:
                segments = _import_segments(target)
                if not segments:
                    continue
                if _fold(segments[-1], language) != _fold(class_name, language):
                    continue
                suffixes = _safe_import_suffixes(segments, language)
                if any(
                    _path_ends_with(tokens, suffix, language)
                    for suffix in suffixes
                ):
                    matched_by_suffix.add(candidate)
                    break
        if len(matched_by_suffix) == 1:
            return next(iter(matched_by_suffix))
        return None

    def php_namespace_backs(candidate_file: str, caller_file: str, scope: str) -> bool:
        """Is the class the scope names in the candidate's namespace?"""
        theirs = php_namespaces.get(candidate_file, set())
        ours = php_namespaces.get(caller_file, set())
        written = scope.strip("\\").rpartition("\\")[0].casefold()
        if not written:
            # Unqualified: the caller's own namespace, or the global one.
            return bool(theirs & ours) or (not theirs and not ours)
        if scope.startswith("\\"):
            return written in theirs
        return written in theirs or any(f"{ns}\\{written}" in theirs for ns in ours)

    def backed(
        candidate: str, caller_file: str, class_name: str, scope: str, language: str,
    ) -> bool:
        """Does the caller's file say *candidate* is the class it means?

        Being the one match in the whole graph is no evidence on its own: a
        vendor class or another crate's type of the same name may be meant.
        """
        candidate_file = file_of.get(candidate, "")
        if candidate_file == caller_file:
            return True
        if (
            language == "php"
            and "\\" in scope.strip("\\")
            and not php_namespace_backs(candidate_file, caller_file, scope)
        ):
            # A scope that names its namespace, such as
            # ``Illuminate\Contracts\Config\Repository``, is not a class of the
            # same short name declared elsewhere, whatever the imports say (#850).
            return False
        if disambiguate([candidate], caller_file, class_name, language) is not None:
            return True
        folded = _fold(class_name, language)
        for target in imports_by_file.get(caller_file, ()):
            segments = _import_segments(target)
            if segments and _fold(segments[-1], language) == folded:
                return True
        if language == "php":
            return php_namespace_backs(candidate_file, caller_file, scope)
        return False

    resolved = 0
    for row in remaining_calls:
        language = file_language.get(row["file_path"])
        if language is None:
            continue
        target = row["target_qualified"]
        try:
            extra = json.loads(row["extra"] or "{}")
        except (json.JSONDecodeError, TypeError):
            extra = {}
        if not isinstance(extra, dict):
            extra = {}

        resolution_target = target
        receiver_scope = extra.get("receiver_scope")
        if (
            language in _RECEIVER_SCOPE_LANGUAGES
            and "::" not in target
            and isinstance(receiver_scope, str)
            and receiver_scope
        ):
            resolution_target = f"{receiver_scope}::{target}"
        elif not _is_unresolved_scoped_target(target):
            continue

        parsed = _scope_and_method(resolution_target, language)
        if parsed is None:
            continue
        class_name, method, needs_enclosing = parsed

        if needs_enclosing:
            enclosing = _enclosing_class(row["source_qualified"])
            if not enclosing:
                continue
            class_name = enclosing
        assert class_name is not None  # non-enclosing parse always sets a class

        candidates = method_map.get(
            (language, _fold(class_name, language), _fold(method, language))
        )
        if not candidates:
            continue

        if len(candidates) == 1:
            new_target = candidates[0]
            via = "single_match"
            if not needs_enclosing and not backed(
                new_target, row["file_path"], class_name,
                resolution_target.partition("::")[0], language,
            ):
                continue
        else:
            new_target = disambiguate(
                candidates, row["file_path"], class_name, language
            )
            if new_target is None:
                continue
            via = "import"

        if isinstance(extra.get("container_function"), str):
            extra["container_raw_target"] = target
        extra["scoped_resolved"] = True
        extra["scoped_via"] = via
        serialized_extra = json.dumps(extra)

        conn.execute(
            "UPDATE edges SET target_qualified = ?, extra = ?, "
            "confidence_tier = 'INFERRED' WHERE id = ?",
            (new_target, serialized_extra, row["id"]),
        )
        # The parser mirrors calls made by Test nodes as TESTED_BY edges.
        # Keep that mirror aligned when a scoped target becomes canonical;
        # otherwise public tests_for still sees the original Class::method
        # source even though callers_of sees the resolved CALLS target.
        conn.execute(
            "UPDATE edges SET source_qualified = ?, extra = ?, "
            "confidence_tier = 'INFERRED' "
            "WHERE kind = 'TESTED_BY' AND source_qualified = ? "
            "AND target_qualified = ? AND file_path = ? AND line = ?",
            (
                new_target,
                serialized_extra,
                target,
                row["source_qualified"],
                row["file_path"],
                row["line"],
            ),
        )
        resolved += 1
        logger.debug(
            "Scoped resolver: %s → %s (via %s)",
            resolution_target, new_target, via,
        )

    if resolved or changed:
        store.commit()

    logger.info(
        "Scoped resolver: resolved %d CALLS edges across %d files",
        resolved, len(file_language),
    )
    return {
        "files_indexed": len(file_language) + csharp_stats["files_indexed"],
        "calls_resolved": resolved + csharp_stats["calls_resolved"],
    }
