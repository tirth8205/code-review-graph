"""Which parser wrote a graph's rows, and what to do when this copy's differs.

The same source parsed by a changed parser can give different rows: new node
kinds, respelled names, other line spans. ``update`` re-parses only the files
that changed, so without a record a graph would quietly mix rows from two
parsers.

Every full build writes this record to the graph's ``metadata`` table, all
keys in one transaction:

``parser_epoch``
    :data:`PARSER_EPOCH` of the copy that parsed every file.
``parser_grammar_version``
    The tree-sitter-language-pack version it parsed with (empty when unknown).
``parser_crg_version``
    The code-review-graph version, for people to read. It is never compared:
    a release with the same epoch and grammars stores the same rows, so a new
    version alone must not cost a rebuild.
``parser_last_updated``
    The ``last_updated`` time a copy that knows the record last wrote, in a
    build or an update. A release from before the record writes
    ``last_updated`` but not this, and leaves the record in place. So when
    the two differ, such a release built or updated the graph since, and the
    record no longer holds. (Both are to the second, so a write by such a
    release in the same second goes unseen.)
``parser_parse_seconds`` and ``parser_parse_files``
    How long that build took and how many files it held, so ``update`` can
    guess how long re-parsing every file again would take.
``parser_pending_files``
    Files whose rows another copy, with another parser, wrote since. Each
    update by a copy with the recorded parser parses them again, whatever
    their hash, and drops them from the list, even a file the other parser
    left with no rows. ``forget`` takes its files off both lists. Once it
    has run, only a file the graph still holds is parsed again, so a file
    that a release which knows nothing of the list dropped stays out.
``parser_failed_files``
    Files the recorded parser could not parse, which keep older rows. The
    same parser fails the same bytes again, so they are not forced: each is
    parsed again when it changes, and leaves the list once it parses.

How a graph compares with the running copy (:func:`check_parser_record`):

``current``
    Same epoch and grammars. Nothing to do.
``outdated``
    The graph's epoch or grammars are older. ``update`` re-parses every file
    once when the guess says it takes at most ``CRG_REPARSE_MAX_SECONDS``
    (default 15 seconds). The guess is the last full build's time to collect,
    parse and resolve files, scaled to the graph's size now. It leaves out
    post-processing and any wait for the write lock, so the default is kept
    short: the pre-commit hook and MCP clients wait for ``update``. Otherwise
    ``update`` leaves the graph as it is, and ``status`` and ``doctor`` ask
    for ``build``: a hook killed half way through a long re-parse would leave
    the graph half built, and every later hook would start the same long
    build again. They also ask for ``build`` when ``forget`` dropped files,
    as a full build brings them back.

    Only an update that rebuilds flows and communities re-parses: a plain
    ``update`` and the MCP build tool's default. A full parse gives every
    node a new id, so ``update --skip-flows`` (which the editor hooks run)
    or ``--skip-postprocess`` would leave flows and communities pointing at
    nodes that are gone. So would the watcher (``watch``, ``serve --watch``,
    ``crg-daemon``), which skips post-processing when any file fails. Those
    leave it to the next plain update.
``newer``
    A newer copy parsed it. This copy leaves it alone: re-parsing here would
    only be undone by that copy, and two copies taking turns would re-parse
    everything on every update.
``unknown``
    No record, because an older release built the graph (or built or updated
    it after the record was written). Never rebuilt by ``update``. ``build``
    records it.

``update`` never warns about any of this, as hooks run it and must stay
quiet. ``status``, ``doctor`` and ``list_graph_stats_tool`` report it.

Versions are put in one fixed order (see :func:`_order_key`), so two copies
can never each see the other's record as older.
"""

from __future__ import annotations

import functools
import importlib.metadata
import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import __version__
from .constants import env_float
from .graph import _sanitize_name

#: Bump by one, by hand, in the same change as any parser change that makes
#: unchanged source store different nodes or edges: a new node or edge kind,
#: a respelled qualified name, other line spans. The next ``update`` then
#: re-parses every file once (or ``status`` asks for ``build`` on a large
#: graph). A change that only respells member names can bump one of the
#: identity versions in ``incremental.py`` instead: ``CSHARP_IDENTITY_VERSION``
#: (C# files), ``NESTED_SCOPE_IDENTITY_VERSION`` (files with nested classes)
#: and ``JAVA_RECORD_IDENTITY_VERSION`` (Java files that may declare a record)
#: re-parse only those files; ``CPP_IDENTITY_VERSION`` rebuilds a graph that
#: holds C++.
PARSER_EPOCH = 3

EPOCH_KEY = "parser_epoch"
GRAMMAR_KEY = "parser_grammar_version"
CRG_VERSION_KEY = "parser_crg_version"
LAST_WRITE_KEY = "parser_last_updated"
SECONDS_KEY = "parser_parse_seconds"
FILES_KEY = "parser_parse_files"
PENDING_KEY = "parser_pending_files"
FAILED_KEY = "parser_failed_files"
RECORD_KEYS = (
    EPOCH_KEY, GRAMMAR_KEY, CRG_VERSION_KEY, LAST_WRITE_KEY, SECONDS_KEY, FILES_KEY,
    PENDING_KEY, FAILED_KEY,
)
#: ``forget`` sets it to ``1``. A full build brings forgotten files back, so
#: ``update`` must not start one on its own.
FORGOTTEN_KEY = "intentionally_incomplete"
#: Written by every build and update that stores rows, by every release.
LAST_UPDATED_KEY = "last_updated"
#: Every key :func:`check_parser_record` reads.
CHECK_KEYS = (*RECORD_KEYS, FORGOTTEN_KEY, LAST_UPDATED_KEY)

GRAMMAR_PACKAGE = "tree-sitter-language-pack"
DEFAULT_REPARSE_MAX_SECONDS = 15.0

CURRENT = "current"
OUTDATED = "outdated"
NEWER = "newer"
UNKNOWN = "unknown"

#: What to run next: nothing, ``update`` (it re-parses by itself), ``build``,
#: or upgrade this copy.
ACTION_NONE = "none"
ACTION_UPDATE = "update"
ACTION_BUILD = "build"
ACTION_UPGRADE = "upgrade"

_MAX_SHOWN_VALUE = 64
_NUMBERS_RE = re.compile(r"\s*v?(\d+(?:\.\d+)*)")
_PRE_RELEASE_RE = re.compile(r"[.\-_]?(?:a|b|c|rc|alpha|beta|pre|preview|dev)", re.IGNORECASE)


@functools.lru_cache(maxsize=1)
def running_grammar_version() -> Optional[str]:
    """The installed tree-sitter-language-pack version, or None when unknown."""
    try:
        version = importlib.metadata.version(GRAMMAR_PACKAGE)
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError):
        return None
    return _clean(version)


def reparse_max_seconds() -> float:
    """Longest re-parse ``update`` starts by itself; 0 means never."""
    return max(0.0, env_float("CRG_REPARSE_MAX_SECONDS", DEFAULT_REPARSE_MAX_SECONDS))


def _clean(value: object) -> Optional[str]:
    """A stored text value made safe to show, or None when empty."""
    if value is None:
        return None
    text = _sanitize_name(str(value), _MAX_SHOWN_VALUE).strip()
    return text or None


def _int(value: object) -> Optional[int]:
    text = str(value).strip() if value is not None else ""
    return int(text) if text.isdecimal() else None


def _seconds(value: object) -> Optional[float]:
    try:
        seconds = float(str(value).strip()) if value is not None else math.nan
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _order_key(version: str) -> tuple[tuple[int, ...], int, str]:
    """Sort key giving every version string one place in a single order.

    Numbers first, trailing zeros ignored (``0.13`` equals ``0.13.0``); then a
    pre-release (``rc1``, ``dev2``) before the plain release before anything
    else (``.post1``, ``+local``); then the text itself, so two different
    strings never compare equal unless they mean the same release.
    """
    match = _NUMBERS_RE.match(version)
    numbers: tuple[int, ...] = ()
    rest = version
    if match:
        numbers = tuple(int(part) for part in match.group(1).split("."))
        rest = version[match.end():]
    while numbers and numbers[-1] == 0:
        numbers = numbers[:-1]
    if not rest:
        rank = 0
    elif _PRE_RELEASE_RE.match(rest):
        rank = -1
    else:
        rank = 1
    return numbers, rank, rest


def _compare_grammar(recorded: Optional[str], running: Optional[str]) -> int:
    """-1 when the graph's grammars are older, 0 the same, 1 newer.

    Unknown here means no re-parse: guessing would cost a full parse. Unknown
    in the graph means one re-parse, which records the version.
    """
    if running is None or recorded == running:
        return 0
    if recorded is None:
        return -1
    left, right = _order_key(recorded), _order_key(running)
    return (left > right) - (left < right)


def _pending(raw: Optional[str]) -> tuple[str, ...]:
    """Repository-relative paths in the pending list, safe to join to the root."""
    try:
        files = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return ()
    if not isinstance(files, list):
        return ()
    safe: set[str] = set()
    for path in files:
        if not isinstance(path, str) or not path or "\x00" in path:
            continue
        candidate = Path(path)
        if candidate.is_absolute() or candidate.anchor or ".." in candidate.parts:
            continue
        safe.add(candidate.as_posix())
    return tuple(sorted(safe))


@dataclass(frozen=True)
class ParserCheck:
    """The graph's parser record next to the running copy's."""

    state: str
    action: str
    changed: tuple[str, ...]
    recorded_epoch: Optional[int]
    recorded_grammar: Optional[str]
    recorded_crg_version: Optional[str]
    running_epoch: int
    running_grammar: Optional[str]
    running_crg_version: str
    pending_files: tuple[str, ...]
    estimated_seconds: Optional[float]
    max_seconds: float
    has_forgotten_files: bool = False
    failed_files: tuple[str, ...] = ()
    #: A record is there, but a copy that knows nothing of it wrote rows since.
    record_replaced: bool = False

    @property
    def reparse_on_update(self) -> bool:
        """True when the next ``update`` should re-parse every file."""
        return self.state == OUTDATED and self.action == ACTION_UPDATE

    @property
    def fix_command(self) -> Optional[str]:
        """The command that puts this right, or None (nothing, or upgrade)."""
        if self.action == ACTION_BUILD:
            return "code-review-graph build"
        if self.action == ACTION_UPDATE or (self.state == CURRENT and self.pending_files):
            return "code-review-graph update"
        return None

    @property
    def parses_differently(self) -> bool:
        """True when this copy would not store what the recorded parser stores."""
        return self.state in (OUTDATED, NEWER)

    def _differences(self) -> str:
        graph: list[str] = []
        here: list[str] = []
        if "epoch" in self.changed:
            graph.append(f"parser epoch {self.recorded_epoch}")
            here.append(f"parser epoch {self.running_epoch}")
        if "grammar" in self.changed:
            graph.append(f"{GRAMMAR_PACKAGE} {self.recorded_grammar or 'unknown'}")
            here.append(f"{GRAMMAR_PACKAGE} {self.running_grammar or 'unknown'}")
        return f"graph: {', '.join(graph)}; this copy: {', '.join(here)}"

    @property
    def problem(self) -> Optional[str]:
        """What is wrong, in a sentence or two, or None when nothing is."""
        if self.state == UNKNOWN:
            return (
                "The graph does not record which parser built it (an older copy "
                "built it), so some of its rows may be out of date."
            )
        if self.state == OUTDATED:
            return f"The parser changed since the graph was built ({self._differences()})."
        if self.state == NEWER:
            return f"A newer copy of code-review-graph built this graph ({self._differences()})."
        parts = []
        if self.pending_files:
            parts.append(
                f"{len(self.pending_files)} file(s) hold rows another copy's parser wrote."
            )
        if self.failed_files:
            parts.append(
                f"{len(self.failed_files)} file(s) failed to parse with this parser "
                "and keep older rows."
            )
        return " ".join(parts) or None

    @property
    def note(self) -> Optional[str]:
        """Why ``update`` will not re-parse an outdated graph by itself."""
        if self.state != OUTDATED or self.action == ACTION_UPDATE:
            return None
        if self.has_forgotten_files:
            return (
                "Files were dropped with 'forget', and parsing every file would "
                "bring them back, so update does not do it."
            )
        if self.max_seconds <= 0:
            return "CRG_REPARSE_MAX_SECONDS is 0, so update does not re-parse every file."
        if self.estimated_seconds is None:
            return (
                "The graph does not say how long a full build takes, so update "
                "does not re-parse every file."
            )
        return (
            f"Re-parsing every file would take about {self.estimated_seconds:.0f} s, "
            f"and update does that by itself only up to {self.max_seconds:g} s."
        )

    @property
    def fix(self) -> Optional[str]:
        """What to do about :attr:`problem`, or None when nothing is wrong."""
        if self.state == UNKNOWN:
            return "Run 'code-review-graph build' once to re-parse every file and record it."
        if self.state == OUTDATED and self.action == ACTION_UPDATE:
            return "The next 'code-review-graph update' re-parses every file once."
        if self.state == OUTDATED:
            return "Run 'code-review-graph build'."
        if self.state == NEWER:
            return (
                "Upgrade this copy, or run 'code-review-graph build' to re-parse "
                "every file with it."
            )
        parts = []
        if self.pending_files:
            parts.append(
                "The next 'code-review-graph update' parses the files another copy wrote again."
            )
        if self.failed_files:
            parts.append(
                "Fix or ignore the files that failed; each is parsed again when it changes."
            )
        return " ".join(parts) or None

    @property
    def message(self) -> Optional[str]:
        """:attr:`problem` and :attr:`fix` together, or None when all is well."""
        if self.problem is None:
            return None
        return " ".join(part for part in (self.problem, self.note, self.fix) if part)

    @property
    def description(self) -> str:
        """One line naming the record, for ``doctor`` and the stats summary."""
        if self.recorded_epoch is None:
            return "no parser record"
        grammar = self.recorded_grammar or "unknown"
        built_by = self.recorded_crg_version or "an unknown version"
        return (
            f"parser epoch {self.recorded_epoch}, {GRAMMAR_PACKAGE} {grammar}, "
            f"built by code-review-graph {built_by}"
        )

    def to_json(self) -> dict[str, Any]:
        """The record as plain JSON for ``status --json``, ``doctor --json`` and MCP."""
        return {
            "state": self.state,
            "action": self.action,
            "changed": list(self.changed),
            "recorded": {
                "epoch": self.recorded_epoch,
                "grammar_version": self.recorded_grammar,
                "crg_version": self.recorded_crg_version,
            },
            "running": {
                "epoch": self.running_epoch,
                "grammar_version": self.running_grammar,
                "crg_version": self.running_crg_version,
            },
            "pending_files": len(self.pending_files),
            "failed_files": len(self.failed_files),
            "estimated_reparse_seconds": (
                None if self.estimated_seconds is None else round(self.estimated_seconds, 1)
            ),
            "message": self.message,
        }


def check_parser_record(
    get_metadata: Callable[[str], Optional[str]],
    count_files: Optional[Callable[[], int]] = None,
) -> ParserCheck:
    """Compare the record *get_metadata* reads with the running copy.

    *count_files* gives the graph's current file count. It is called only when
    the graph is outdated, to scale the last build's time to the graph's size
    now: a graph that grew from 100 to 5,000 files since its last full build
    would take far longer than that build did.
    """
    recorded_epoch = _int(get_metadata(EPOCH_KEY))
    recorded_grammar = _clean(get_metadata(GRAMMAR_KEY))
    recorded_version = _clean(get_metadata(CRG_VERSION_KEY))
    # An older release's build or update leaves the record but writes rows
    # with its own parser, and a new ``last_updated`` without this key.
    replaced = (
        recorded_epoch is not None
        and get_metadata(LAST_UPDATED_KEY) != get_metadata(LAST_WRITE_KEY)
    )
    if replaced:
        recorded_epoch = recorded_grammar = recorded_version = None
    running_grammar = running_grammar_version()
    max_seconds = reparse_max_seconds()
    forgotten = get_metadata(FORGOTTEN_KEY) == "1"

    def make(
        state: str,
        action: str,
        changed: tuple[str, ...] = (),
        pending: tuple[str, ...] = (),
        estimate: Optional[float] = None,
        failed: tuple[str, ...] = (),
    ) -> ParserCheck:
        return ParserCheck(
            state=state,
            action=action,
            changed=changed,
            recorded_epoch=recorded_epoch,
            recorded_grammar=recorded_grammar,
            recorded_crg_version=recorded_version,
            running_epoch=PARSER_EPOCH,
            running_grammar=running_grammar,
            running_crg_version=__version__,
            pending_files=pending,
            estimated_seconds=estimate,
            max_seconds=max_seconds,
            has_forgotten_files=forgotten,
            failed_files=failed,
            record_replaced=replaced,
        )

    if recorded_epoch is None:
        return make(UNKNOWN, ACTION_BUILD)

    epoch_order = (recorded_epoch > PARSER_EPOCH) - (recorded_epoch < PARSER_EPOCH)
    grammar_order = _compare_grammar(recorded_grammar, running_grammar)
    changed = tuple(
        name for name, order in (("epoch", epoch_order), ("grammar", grammar_order)) if order
    )
    pending = _pending(get_metadata(PENDING_KEY))
    failed = tuple(path for path in _pending(get_metadata(FAILED_KEY)) if path not in pending)
    if epoch_order > 0 or grammar_order > 0:
        # Any part newer: leave it, so two copies cannot take turns.
        return make(NEWER, ACTION_UPGRADE, changed, pending, failed=failed)
    if changed:
        estimate = _estimate_seconds(get_metadata, count_files)
        allowed = (
            not forgotten
            and estimate is not None
            and max_seconds > 0
            and estimate <= max_seconds
        )
        return make(
            OUTDATED, ACTION_UPDATE if allowed else ACTION_BUILD, changed, pending, estimate,
            failed,
        )
    return make(CURRENT, ACTION_NONE, pending=pending, failed=failed)


def _estimate_seconds(
    get_metadata: Callable[[str], Optional[str]],
    count_files: Optional[Callable[[], int]],
) -> Optional[float]:
    """The last full build's time, scaled up if the graph has grown since."""
    seconds = _seconds(get_metadata(SECONDS_KEY))
    if seconds is None:
        return None
    files_then = max(_int(get_metadata(FILES_KEY)) or 0, 1)
    files_now = 0
    if count_files is not None:
        try:
            files_now = int(count_files())
        except (TypeError, ValueError):
            files_now = 0
    return seconds * max(1.0, files_now / files_then)


def check_store(store: Any) -> ParserCheck:
    """:func:`check_parser_record` for an open :class:`GraphStore`."""
    return check_parser_record(store.get_metadata, store.count_file_nodes)


def _paths_json(files: Iterable[str]) -> str:
    return json.dumps(sorted({Path(path).as_posix() for path in files}))


def store_file_lists(store: Any, *, pending: Iterable[str], failed: Iterable[str]) -> None:
    """Replace the pending and failed lists together."""
    store.set_metadata_many({PENDING_KEY: _paths_json(pending), FAILED_KEY: _paths_json(failed)})


def drop_from_file_lists(store: Any, files: Iterable[str]) -> None:
    """Take repository-relative *files* off the pending and failed lists.

    For ``forget``: a dropped file holds no rows, so nothing of it is out of
    date, and ``update`` must not parse it again.
    """
    drop = {Path(path).as_posix() for path in files}
    pending = set(_pending(store.get_metadata(PENDING_KEY)))
    failed = set(_pending(store.get_metadata(FAILED_KEY)))
    if drop & (pending | failed):
        store_file_lists(store, pending=pending - drop, failed=failed - drop)


def clear_record(store: Any) -> None:
    """Blank the record, so the graph reads ``unknown`` until the next build.

    For a record an older copy wrote past: the next update writes
    ``last_updated`` and :data:`LAST_WRITE_KEY` together, which would make
    the record look whole again.
    """
    store.set_metadata_many({key: "" for key in RECORD_KEYS})


def record_full_parse(
    store: Any,
    *,
    seconds: float,
    failed: Iterable[str],
    built_at: str,
) -> None:
    """Record that every file was just parsed by this copy.

    *failed* are the repository-relative files that did not parse; they keep
    older rows, so they go on the failed list rather than block the record.
    Holding the whole record back for one bad file would re-parse everything
    on every update. *built_at* is the ``last_updated`` time the build wrote.
    """
    store.set_metadata_many({
        EPOCH_KEY: str(PARSER_EPOCH),
        GRAMMAR_KEY: running_grammar_version() or "",
        CRG_VERSION_KEY: __version__,
        SECONDS_KEY: f"{max(0.0, seconds):.3f}",
        FILES_KEY: str(max(0, int(store.count_file_nodes()))),
        LAST_WRITE_KEY: built_at,
        PENDING_KEY: "[]",
        FAILED_KEY: _paths_json(failed),
    })
