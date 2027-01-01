"""Honest uncertainty markers for graph results (#314, #819, #850, #851, #984).

A bare ``result_count: 0`` is ambiguous. It can mean "the code really has no
such relationship", or it can mean "this graph cannot see that relationship":
the target was never indexed, the graph is behind the working tree, or the
target's language has a known static-analysis blind spot. Reading agents take
the first meaning, and then either draw a wrong conclusion or abandon the
graph and grep the whole repository.

One short sentence on the empty case is therefore a *token saving*, not a
cost: it replaces a multi-thousand-token fallback search with roughly thirty
tokens of honesty. To keep that trade favourable the marker is hard-capped at
``MAX_CONFIDENCE_CHARS`` and is attached only when a result list is empty,
when call-site rows in it are name matches rather than confirmed links, or when
inheritance edges name a base that no node is bound to (#935), so a
response whose results are all certain stays byte-identical to before.

The language table below is data, not scattered conditionals. Every entry
describes a gap that is real in this codebase *today*; capabilities that have
since been implemented (Go struct/interface embedding, Kotlin imports,
dotted-stem JS/TS import resolution, Python keyword-argument callbacks) are
deliberately absent.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .constants import GIT_TIMEOUT
from .git_runner import run_git
from .graph import _sanitize_name, base_qualifier
from .incremental import _load_ignore_patterns, _should_ignore
from .parser import normalize_file_path

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .graph import GraphStore

logger = logging.getLogger(__name__)

# Hard token budget. Compact context is the whole point of this project, so
# an advisory sentence that grows past this is a regression, not a feature.
MAX_CONFIDENCE_CHARS = 140

# Synthetic pattern names for the entry points that take no ``pattern``
# argument, so one table can serve every caller.
IMPACT_PATTERN = "impact_radius"

MEDIATOR_DISPATCH_WARNING = (
    "C# mediator dispatch through Send or Publish is not traced, so "
    "handler calls can be missing from the graph."
)
# An empty C# call query in a repo that uses a mediator can be missing a
# handler call or an interface call wired by the DI container, so the note
# names both causes rather than replacing the DI note.
MEDIATOR_AND_DI_NOTE = (
    "c# mediator dispatch (Send/Publish) and di-container wiring are not "
    "statically traced, so callers can be missing here"
)

_UPDATE_HINT = "run `code-review-graph update`"

_WHITESPACE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# Known static-analysis gaps, as data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LanguageGap:
    """One verified blind spot in the parser, scoped to the queries it affects.

    ``patterns`` is what keeps the note honest: a container-resolution caveat
    belongs on ``callers_of`` and ``tests_for``, and never on ``file_summary``,
    whose empty result has nothing to do with call resolution.
    """

    languages: frozenset[str]
    patterns: frozenset[str]
    note: str


_JS_FAMILY = frozenset({"javascript", "typescript", "tsx"})

# Patterns answered from CALLS edges, where an unresolved dynamic call site
# can hide a real answer. ``references_to`` is deliberately excluded: it reads
# REFERENCES edges, which is exactly where an unresolved handoff does land.
_CALL_PATTERNS = frozenset({
    "callers_of", "callees_of", "tests_for", "advises", "advised_by", IMPACT_PATTERN,
})
# Patterns answered from IMPORTS_FROM edges.
_IMPORT_PATTERNS = frozenset({"imports_of", "importers_of", IMPACT_PATTERN})

# Order matters: the first entry matching (language, pattern) is emitted.
LANGUAGE_GAPS: tuple[LanguageGap, ...] = (
    LanguageGap(
        languages=frozenset({"php"}),
        patterns=_IMPORT_PATTERNS,
        note=(
            "php dynamic include/require paths are not evaluated, so "
            "importers can be missing here (#819)"
        ),
    ),
    LanguageGap(
        languages=frozenset({"php"}),
        patterns=_CALL_PATTERNS,
        note=(
            "php container-resolved and constructor-injected calls are not "
            "statically traced, so callers can be missing (#850, #851)"
        ),
    ),
    LanguageGap(
        languages=_JS_FAMILY,
        patterns=frozenset({"handlers_of", "endpoints_for"}),
        note=(
            "js/ts route registration is not indexed and endpoint edges are "
            "spring-only, so handlers can be missing"
        ),
    ),
    LanguageGap(
        languages=_JS_FAMILY,
        patterns=_IMPORT_PATTERNS,
        note=(
            "npm-aliased imports resolve only to one local package whose "
            "version fits the alias, so importers can be missing here (#343)"
        ),
    ),
    LanguageGap(
        languages=_JS_FAMILY,
        patterns=_CALL_PATTERNS,
        note=(
            "js/ts callbacks land on REFERENCES not CALLS, and obj[name]() "
            "is unresolved, so callers can be missing"
        ),
    ),
    # gap_note() returns only the first match per (language, patterns) (see
    # its docstring), so a second java/_CALL_PATTERNS entry would never be
    # reached. The AOP gap narrowed by #592 (within/args/target/this,
    # cross-aspect refs, compound booleans) and the separate reflective-
    # invocation gap are folded into one note for that reason.
    LanguageGap(
        languages=frozenset({"java"}),
        patterns=_CALL_PATTERNS,
        note=(
            "java aop pointcuts (within/args/target/this, cross-aspect "
            "refs, compound booleans) and reflective calls are not "
            "resolved (#592)"
        ),
    ),
    LanguageGap(
        languages=frozenset({"go"}),
        patterns=frozenset({"inheritors_of"}),
        note=(
            "go interface satisfaction is structural, never declared, so "
            "implementers can be missing from inheritors_of"
        ),
    ),
    LanguageGap(
        languages=frozenset({"csharp"}),
        patterns=_CALL_PATTERNS,
        note=(
            "c# di-container registrations are not statically traced, so "
            "interface-typed callers can be missing here"
        ),
    ),
    LanguageGap(
        languages=frozenset({"python"}),
        patterns=_CALL_PATTERNS,
        note=(
            "python getattr dispatch and decorator-based registration are "
            "not statically traced, so callers can be missing here"
        ),
    ),
)


def gap_note(language: str | None, pattern: str) -> str | None:
    """Return the first verified gap note for *language* under *pattern*."""
    if not language:
        return None
    normalized = language.strip().lower()
    for gap in LANGUAGE_GAPS:
        if normalized in gap.languages and pattern in gap.patterns:
            return gap.note
    return None


# ---------------------------------------------------------------------------
# Budgeting and sanitisation
# ---------------------------------------------------------------------------


def _clip(text: str, limit: int) -> str:
    """Truncate *text* to *limit* characters, marking the cut."""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)] + "~"


def _clean(text: str) -> str:
    """Make attacker-controlled source text safe to embed in one line.

    ``_sanitize_name`` is the project's established defence: it strips ASCII
    control characters, escapes characters that draw nothing, and caps
    length. It deliberately keeps tabs and newlines, which would let a
    crafted node name break this single-line advisory into fake extra lines,
    so they are collapsed here as well.
    """
    cleaned = _sanitize_name(text, max_len=MAX_CONFIDENCE_CHARS)
    return _WHITESPACE.sub(" ", cleaned).strip()


def _fragment(text: str, limit: int) -> str:
    """Sanitized text, guaranteed to fit *limit* characters."""
    return _clip(_clean(text), max(1, limit))


def _bounded(note: str) -> str:
    """Final gate: nothing leaves this module over the budget."""
    return _fragment(note, MAX_CONFIDENCE_CHARS)


def _interpolated(prefix: str, value: str, suffix: str) -> str:
    """Build ``prefix + value + suffix`` without letting *value* blow the cap."""
    budget = MAX_CONFIDENCE_CHARS - len(prefix) - len(suffix)
    return f"{prefix}{_fragment(value, budget)}{suffix}"


def _target_fragment(target: str, limit: int) -> str:
    """Fit a query target into *limit*, keeping the half that identifies it.

    Qualified names are ``path::symbol``, so a left-anchored truncation throws
    away the symbol and keeps a directory prefix, the least useful half. Drop
    to the bare symbol before resorting to clipping. The split runs on the raw
    target because sanitising first can cut the ``::`` off a very long path.
    """
    cleaned = _clean(target)
    if len(cleaned) <= limit:
        return cleaned
    if "::" in target:
        symbol = _clean(target.rsplit("::", 1)[-1])
        if 0 < len(symbol) <= limit:
            return symbol
    return _clip(cleaned, max(1, limit))


def _interpolated_target(prefix: str, target: str, suffix: str) -> str:
    """``_interpolated`` for query targets, which are qualified names."""
    budget = MAX_CONFIDENCE_CHARS - len(prefix) - len(suffix)
    return f"{prefix}{_target_fragment(target, budget)}{suffix}"


# ---------------------------------------------------------------------------
# Individual markers
# ---------------------------------------------------------------------------


def not_indexed_note(target: str) -> str:
    """Say that the graph never saw *target*, so the zero proves nothing."""
    return _interpolated_target(
        "target not indexed: no node matching '",
        target,
        "', so this 0 is not evidence that none exist",
    )


def unresolved_stale_note(target: str) -> str:
    """Say the target is missing from a graph that predates HEAD.

    A stale graph explains the miss and has a remedy, so it outranks the
    flat "not indexed" wording, which reads like a permanent limitation.
    """
    return _interpolated_target(
        "graph is stale: no node matching '",
        target,
        "'; the graph predates HEAD, so run `code-review-graph update` first",
    )


def _confirmed_note(target: str, current: bool) -> str:
    """Say the zero is a real absence, so the agent can stop searching.

    The strong wording is only used when currency was actually checked. When
    it could not be (no VCS, no build metadata), the weaker sentence still
    saves the fallback search without claiming something unverified.
    """
    if current:
        return _interpolated_target(
            "'", target,
            "' is indexed and the graph is current, so this 0 is a real absence",
        )
    return _interpolated_target(
        "'", target,
        "' is indexed and no such edge is recorded; graph currency unverified",
    )


def unbound_inheritors_note(name: str, targets: Sequence[str]) -> str:
    """Say that inheritance edges to *targets* name *name* but nobody binds them.

    ``class A : GenericBase<string>`` is stored against the text
    ``GenericBase<string>``, and ``class B : App.Plain`` against ``App.Plain``;
    ``inheritors_of`` cannot see either until #943 binds them. The spelling
    is named, ``GenericBase<...>`` or ``*.Plain``, so the reader can search for
    it; a qualified one takes the qualifier the first such edge uses, so PHP
    ``\\App\\Plain`` reads ``*\\Plain``. Bounded here because ``query_graph``
    also attaches it to non-empty answers.
    """
    # (text before, text after) the name for each spelling present. With no
    # targets the qualified form stands alone, so the budget below never
    # divides by zero.
    forms: list[tuple[str, str]] = []
    if any(target.endswith(">") for target in targets):
        forms.append(("", "<...>"))
    qualified = [target for target in targets if not target.endswith(">")]
    if not forms or qualified:
        qualifier = next(
            (q for q in (base_qualifier(t, name) for t in qualified) if q is not None), ".",
        )
        forms.append((f"*{qualifier}", ""))
    prefix = f"{len(targets)} inheritance edge(s) name '"
    joiner = "' or '"
    suffix = "' and are not bound to this type (#943), so inheritors can be missing here"
    fixed = (
        len(prefix) + len(suffix) + len(joiner) * (len(forms) - 1)
        + sum(len(before) + len(after) for before, after in forms)
    )
    shown = _target_fragment(name, (MAX_CONFIDENCE_CHARS - fixed) // len(forms))
    spellings = joiner.join(f"{before}{shown}{after}" for before, after in forms)
    return _bounded(f"{prefix}{spellings}{suffix}")


# ``csharp_identity_version`` from which every C# type carries ``csharp_arity``
# when it is generic. An older graph lacks it on generic types too, so the
# absence of arity proves nothing there.
_CSHARP_ARITY_IDENTITY = 5


def _known_csharp_arity(store: GraphStore, node: Any) -> int | None:
    """The generic arity of a C# type node, or ``None`` when it cannot be trusted."""
    if getattr(node, "language", None) != "csharp":
        return None
    try:
        identity = int(store.get_metadata("csharp_identity_version") or 0)
    except ValueError:
        return None
    if identity < _CSHARP_ARITY_IDENTITY:
        return None
    extra = getattr(node, "extra", None)
    arity = extra.get("csharp_arity", 0) if isinstance(extra, dict) else 0
    if isinstance(arity, bool) or not isinstance(arity, int) or arity < 0:
        return None
    return arity


# The node kinds a type is stored as. Nothing inherits from a function or a
# file, so the lookup below is skipped for them.
_TYPE_KINDS = frozenset({"Class", "Type"})


def unbound_inheritance_edges(store: GraphStore, node: Any) -> list[Any] | None:
    """Inheritance edges naming *node*'s type constructed or qualified, bound to no node.

    Each one may be an inheritor ``inheritors_of`` cannot report yet (#935).
    C# types are matched by arity where the graph records it, so ``I<int>``
    does not caveat a plain ``I``. The type's own base edges are left out:
    ``class TestCase(unittest.TestCase)`` names its base, not an inheritor.
    Imports are not read, so a library base that only shares the name still
    counts until #943. Returns ``[]`` for a node that is not a type, and
    ``None`` when the database lookup fails (``sqlite3.Error``), which proves
    nothing either way; that error is caught here because this only withdraws
    a claim and must not break the query.
    """
    if getattr(node, "kind", None) not in _TYPE_KINDS:
        return []
    name = getattr(node, "name", None)
    if not isinstance(name, str) or not name:
        return []
    try:
        return list(store.iter_unbound_inheritance_edges(
            name,
            language=getattr(node, "language", None) or None,
            arity=_known_csharp_arity(store, node),
            exclude_source=getattr(node, "qualified_name", None) or None,
        ))
    except sqlite3.Error:
        logger.warning("Could not look up unbound bases of %s", name, exc_info=True)
        return None


class NotLookedUp:
    """Marks an unbound-base lookup the caller left to this module."""


NOT_LOOKED_UP = NotLookedUp()


def _live_git_head(root: Path) -> str | None:
    """Read the checked-out commit.

    Imported lazily: ``tools._common`` pulls in the tool modules, which import
    this module, so a module-level import would be circular. The call costs a
    subprocess, which is why staleness is only ever checked on an empty result
    and never on the hot path.
    """
    from .tools._common import _read_live_git_head

    return _read_live_git_head(root)


def _untracked_sources(root: Path, store: GraphStore) -> int | None:
    """Count source files git has never seen, which the index cannot contain.

    ``update`` discovers changes through git, so a file that was never added
    is absent from the graph however current the build is. Neither signal in
    ``_staleness`` can see it: the build commit still matches HEAD, and a file
    the graph holds no row for has no mtime to compare against. The gap is
    widest exactly when it matters most, because the files an agent has just
    written are the ones it is about to ask about.

    "Source" is calibrated from the graph rather than a fixed extension list,
    so a repo whose languages this build does not parse never reports a file
    the index was never going to hold. ``--exclude-standard`` honours
    ``.gitignore``, and the graph's own ignore rules are applied on top, since
    ``git add`` cannot bring in a file the graph is told to skip.

    A file the graph already holds is not counted: ``watch`` indexes a new
    file whether or not git has seen it. ``ls-files`` lists only what lies
    under ``root`` (``-- .`` says so explicitly), so a graph rooted below the
    repository top level never counts its siblings, and it prints paths
    relative to ``root``. ``git status --porcelain`` does neither: it reports
    the whole repository relative to the top level, and those paths never
    match a stored one once the graph root is a subfolder.

    Returns ``None`` when the scan could not run, which proves nothing either
    way. A clean tree returns before the graph's file inventory is read.
    """
    try:
        result = run_git(
            ["ls-files", "--others", "--exclude-standard", "-z", "--", "."],
            capture_output=True,
            cwd=str(root),
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    candidates = [os.fsdecode(record) for record in result.stdout.split(b"\0") if record]
    if not candidates:
        return 0
    # Stored paths may be absolute or repo-relative; anchoring handles both.
    indexed_files = {normalize_file_path(root / stored) for stored in store.get_all_files()}
    # Lowercased because that is how the parser picks a language by suffix.
    indexed_suffixes = {
        suffix for suffix in (Path(stored).suffix.lower() for stored in indexed_files) if suffix
    }
    if not indexed_suffixes:
        return 0
    ignore_patterns = _load_ignore_patterns(root)
    return sum(
        1 for relative in candidates
        if Path(relative).suffix.lower() in indexed_suffixes
        and normalize_file_path(root / relative) not in indexed_files
        and not _should_ignore(relative, ignore_patterns)
    )


def _is_untracked_note(note: str) -> bool:
    """Distinguish the untracked signal from the two commit/mtime ones.

    An unresolved target on a stale graph is rewritten into wording about the
    target; that rewrite would drop the file count, which is the actionable
    part here.
    """
    return "untracked by git" in note


def _untracked_note(count: int) -> str:
    """Say the working tree holds source the index was never offered."""
    # The suffix has to leave room for the count: at 140 characters it left
    # none, and _fragment clipped every count past 9 to "1~" — the one part of
    # the sentence an agent can act on. 128 leaves twelve digits.
    return _interpolated(
        "",
        str(count),
        " source file(s) untracked by git, absent from the index, so this 0 "
        "may be short; `git add` them, then `code-review-graph update`",
    )


def _settled(root: Path, store: GraphStore, verified: bool) -> tuple[str | None, bool]:
    """Last check before a caller is allowed to treat the graph as current.

    Reached from both places where the commit and mtime signals find nothing
    wrong, including the early return taken when a graph carries no build
    timestamp. Untracked source is the only remaining way for the index to be
    missing content, so it has to be answered on every such path rather than
    on the one that happens to have metadata.
    """
    untracked = _untracked_sources(root, store)
    if untracked is None:
        # The scan failed, so the caller may not claim a real absence.
        return None, False
    if untracked:
        return _untracked_note(untracked), False
    return None, verified


def _staleness(
    store: GraphStore, root: Path, file_path: str | None,
) -> tuple[str | None, bool]:
    """Return ``(stale_note, currency_verified)`` for the graph.

    Two independent signals, either of which can prove staleness: the build
    commit versus the checked-out commit, and the target file's mtime versus
    the build timestamp. The second matters because a commit match says
    nothing about uncommitted edits. ``currency_verified`` is only ``True``
    when a check actually ran and passed, so callers never confuse "checked
    and fresh" with "could not check".
    """
    if isinstance(getattr(store, "snapshot_id", None), str):
        # The surrounding checkout is not the source of an immutable snapshot.
        return None, False
    stored_sha = store.get_metadata("git_head_sha")
    live_sha = _live_git_head(root) if stored_sha else None
    if stored_sha and live_sha and live_sha != stored_sha:
        return (
            "graph is stale: built at an older commit than HEAD, so this "
            f"0 may be out of date; {_UPDATE_HINT}"
        ), False
    commit_verified = bool(stored_sha and live_sha)

    built_at_raw = store.get_metadata("last_updated")
    if not built_at_raw or not file_path:
        return _settled(root, store, commit_verified and not file_path)
    try:
        # Graphs store absolute or repo-relative paths depending on how they
        # were built, so anchor relative ones rather than stat-ing the CWD.
        path = Path(file_path)
        if not path.is_absolute():
            path = root / path
        built_at = datetime.fromisoformat(built_at_raw)
        mtime = os.stat(path).st_mtime
        # Match the stored timestamp's awareness so the comparison is valid
        # for both naive (legacy) and timezone-aware build records.
        changed_at = datetime.fromtimestamp(mtime, tz=built_at.tzinfo)
    except (OSError, OverflowError, TypeError, ValueError):
        return None, False
    if changed_at > built_at:
        return _interpolated(
            "graph is stale: ",
            path.name,
            f" changed after the last build; {_UPDATE_HINT}",
        ), False
    # Last, so every message this function already produced is unchanged. It
    # only fires where the two checks above found nothing wrong — which is
    # precisely where the caller would otherwise claim a real absence.
    return _settled(root, store, commit_verified)


# ---------------------------------------------------------------------------
# Public entry points, one per tool that can return an empty result
# ---------------------------------------------------------------------------


def empty_query_confidence(
    store: GraphStore,
    root: Path,
    pattern: str,
    target: str,
    node: Any | None = None,
    *,
    unbound_inheritance: list[Any] | None | NotLookedUp = NOT_LOOKED_UP,
) -> str | None:
    """Return the marker for an empty ``query_graph`` result, or ``None``.

    The priority order is deliberate: an unresolved target makes the zero
    meaningless, a stale graph makes it untrustworthy, and unbound bases or a
    known language gap make it incomplete. Only when none of those hold is the
    zero worth believing, and saying so is what stops an agent grepping anyway.

    *unbound_inheritance* is what ``unbound_inheritance_edges`` returned when
    the caller already ran it, so an empty ``inheritors_of`` scans the
    inheritance edges once; left out, it is looked up here.
    """
    try:
        if node is None:
            if store.get_stats().total_nodes == 0:
                return _bounded(
                    "graph is empty: nothing is indexed, so this 0 says "
                    "nothing about the code; run `code-review-graph build`"
                )
            stale, _unused = _staleness(store, root, None)
            if stale:
                return _bounded(stale if _is_untracked_note(stale)
                                else unresolved_stale_note(target))
            return _bounded(not_indexed_note(target))

        stale, current = _staleness(store, root, getattr(node, "file_path", None))
        if stale:
            return _bounded(stale)

        language = getattr(node, "language", None)
        if (
            language == "csharp"
            and pattern in {"callers_of", "callees_of", "tests_for"}
            and store.has_unresolved_csharp_mediator_calls()
        ):
            return _bounded(MEDIATOR_AND_DI_NOTE)
        lookup_failed = False
        if pattern == "inheritors_of":
            unbound = unbound_inheritance
            if isinstance(unbound, NotLookedUp):
                unbound = unbound_inheritance_edges(store, node)
            if unbound:
                return unbound_inheritors_note(
                    node.name, [edge.target_qualified for edge in unbound],
                )
            lookup_failed = unbound is None
        gap = gap_note(language, pattern)
        if gap:
            return _bounded(gap)
        if lookup_failed:
            # The lookup failed, so the zero may not be called real.
            return None

        return _bounded(_confirmed_note(target, current))
    except Exception:
        # An advisory marker must never turn a working tool call into an
        # error. Degrading to "no marker" restores exactly today's response.
        logger.debug("Could not compute empty-result confidence", exc_info=True)
        return None


def rename_not_found_confidence(
    store: GraphStore, root: Path, old_name: str, node: Any | None,
) -> str | None:
    """Return the marker for a rename preview that found nothing, or ``None``.

    *node* is the symbol *old_name* names in the graph. When there is one, the
    preview failed because its definition is not where the graph says, so the
    graph is stale whatever the file times and commits suggest.
    """
    if node is None:
        return empty_query_confidence(store, root, "rename", old_name, None)
    return _interpolated(
        "graph is stale: the definition is no longer where the graph has it in ",
        Path(node.file_path).name,
        f"; {_UPDATE_HINT}",
    )


def empty_impact_confidence(
    store: GraphStore,
    root: Path,
    changed_files: list[str],
    resolved_files: list[str],
    language: str | None = None,
    *,
    subject: str = "changed files",
    unresolved_call_sites: int = 0,
) -> str | None:
    """Return the marker for an empty ``get_impact_radius`` blast radius.

    *subject* names what the radius started from: ``"changed files"``, or
    ``"targets"`` when it started from symbols. Unresolved sites match a seed
    by name only. They can weaken a zero without proving a dependency.
    """
    try:
        if not resolved_files:
            unknown = changed_files[0] if changed_files else ""
            return _bounded(not_indexed_note(Path(unknown).name if unknown else ""))

        stale, current = _staleness(store, root, resolved_files[0])
        if stale:
            return _bounded(stale)

        gap = gap_note(language, IMPACT_PATTERN)
        if gap:
            return _bounded(gap)

        if unresolved_call_sites:
            sites = "site matches" if unresolved_call_sites == 1 else "sites match"
            return _bounded(
                f"{unresolved_call_sites} unresolved call {sites} a symbol by name only. "
                "This 0 may be incomplete."
            )

        if current:
            return _bounded(
                f"{subject} are indexed and the graph is current, so this "
                "0 is a real absence"
            )
        return _bounded(
            f"{subject} are indexed and nothing depends on them; graph "
            "currency unverified"
        )
    except Exception:
        logger.debug("Could not compute empty-impact confidence", exc_info=True)
        return None


def ambiguous_targets_note(target: str, count: int, others: int = 0) -> str:
    """Say a symbol name matches several nodes, so no radius was worked out.

    A radius from the wrong one of two same-named symbols looks just as
    certain as the right one, so the impact tool lists the candidates instead
    of picking. *others* counts the further targets that are just as unclear.
    """
    more = f"; {others} more target(s) unclear" if others > 0 else ""
    return _bounded(_interpolated_target(
        "'",
        target,
        f"' matches {count} symbols{more}, so no radius was guessed; "
        "pass a qualified_name from candidates",
    ))


def guessed_calls_confidence(split: dict[str, int] | None) -> str | None:
    """Return the marker for call-site rows that are only name matches.

    A row marked ``target_resolution`` says it is a guess; this says how much of
    the answer is, and how to ask for the rest.
    """
    if not split or not split.get("unresolved"):
        return None
    total = split["unresolved"] + split.get("direct", 0)
    return _bounded(
        f"{split['unresolved']} of {total} call sites match by name only and may "
        "be wrong; resolution='direct' keeps the confirmed ones"
    )


def empty_search_confidence(
    store: GraphStore,
    root: Path,
    query: str,
) -> str | None:
    """Return the marker for a ``semantic_search_nodes`` run with zero hits."""
    try:
        if store.get_stats().total_nodes == 0:
            return _bounded(
                "graph is empty: nothing is indexed, so this 0 says nothing "
                "about the code; run `code-review-graph build`"
            )

        stale, _current = _staleness(store, root, None)
        if stale:
            return _bounded(stale)

        return _bounded(_interpolated(
            "no indexed node matches '",
            query,
            "'; search covers names, paths and signatures, not source text",
        ))
    except Exception:
        logger.debug("Could not compute empty-search confidence", exc_info=True)
        return None
