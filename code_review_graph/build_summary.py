"""The short summary printed at the end of ``build`` and ``update``.

It says three things, and only when there is something to say:

* how many source-like files no parser reads, with the top extensions, so a
  graph that leaves out a whole language does not do so in silence;
* which files were slow to parse or large, with the time, the size and the
  exact ``.code-review-graphignore`` line that skips each one;
* that the repository is so small the graph adds little over reading it.

The build collects what this needs as it goes: two clock reads and a length
per parsed file, two heaps of five, and a counter filled by a check the file
inventory already makes. Nothing here reads a file again.

``build_or_update_graph_tool`` returns the summary in ``build_summary``;
with ``detail_level="minimal"`` it is cut to one ``text`` string.
"""

from __future__ import annotations

import heapq
import logging
import sqlite3
import time
from collections import Counter
from typing import Any, Callable, Mapping

from .graph import _UNSAFE_NAME_CHARS, _sanitize_name

logger = logging.getLogger(__name__)

#: The file whose lines keep paths out of the graph, at the repository root.
IGNORE_FILE_NAME = ".code-review-graphignore"

#: Extensions of source code that no built-in parser reads. A file with one of
#: these suffixes and no parser is counted in the summary; any other file the
#: graph leaves out (docs, images, data) is not, so the share means "code the
#: graph cannot see". A custom language in ``.code-review-graph/languages.toml``
#: gives such a file a parser, and it then counts as read.
SOURCE_LIKE_EXTENSIONS: frozenset[str] = frozenset({
    # C, C++ and their relatives
    ".c++", ".h++", ".hxx", ".ipp", ".inl", ".tcc", ".tpp", ".cu", ".cuh",
    ".ino", ".mm", ".metal",
    # JVM and .NET
    ".groovy", ".gvy", ".gradle", ".sbt", ".clj", ".cljs", ".cljc",
    ".fs", ".fsi", ".fsx", ".csx", ".vbs", ".bas",
    # Functional languages
    ".hs", ".lhs", ".ml", ".mli", ".sml", ".elm", ".purs", ".erl", ".hrl",
    ".gleam", ".rkt", ".scm", ".ss", ".lisp", ".lsp", ".cl", ".el", ".fnl",
    # Scripting and general purpose
    ".pyi", ".pyx", ".pxd", ".pyw", ".rake", ".gemspec", ".coffee", ".tcl",
    ".awk", ".fish", ".nu", ".bat", ".cmd", ".raku", ".rakumod", ".p6", ".pm6",
    ".cr", ".nim", ".hx", ".vala", ".odin", ".mojo", ".vhd", ".vhdl",
    ".f", ".f90", ".f95", ".f03", ".f08", ".for", ".cob", ".cbl",
    ".ada", ".adb", ".ads", ".pas", ".asm", ".s", ".wat", ".qml", ".abap", ".sas",
    # Interfaces, schemas, builds and shaders
    ".proto", ".thrift", ".graphql", ".gql", ".prisma", ".bzl", ".bazel",
    ".star", ".cmake", ".mk", ".rego", ".cue", ".jsonnet", ".libsonnet",
    ".glsl", ".hlsl", ".wgsl",
    # Contracts
    ".move", ".cairo", ".vy",
})

#: A file is named when its parse took at least this long ...
SLOW_FILE_SECONDS = 0.5
#: ... or when it is at least this large.
LARGE_FILE_BYTES = 512 * 1024
#: At most this many files are named.
MAX_LISTED_FILES = 5
#: At most this many extensions are named; the rest are counted as "other".
MAX_LISTED_EXTENSIONS = 3
#: A graph with fewer files than this ...
SMALL_REPO_MAX_FILES = 10
#: ... and fewer nodes than this gets the small-repository note.
SMALL_REPO_MAX_NODES = 200
#: Names and lines are cut to this many characters, as ``_sanitize_name`` does.
MAX_LINE_CHARS = 256

ParseRecord = tuple[str, float, int]


def _pick_parse_clock() -> Callable[[], float]:
    """The clock parse times are read from: this thread's CPU time.

    Wall time would blame a file for whatever else ran meanwhile: in a thread
    pool every file waits its turn for the interpreter lock, so with eight
    workers a quick file can look eight times slower. CPU time counts only
    the work done for that file. ``time.thread_time`` exists on Linux, macOS
    and Windows; where it does not work, wall time is the fallback.
    """
    clock = getattr(time, "thread_time", None)
    if clock is not None:
        try:
            clock()
            return clock
        except OSError:
            pass
    return time.perf_counter


#: Call twice around a file's parse to get its time in seconds.
parse_clock: Callable[[], float] = _pick_parse_clock()


class ParseProfile:
    """The slowest and the largest files of one parse run, kept as it goes.

    Two heaps of at most ``keep`` entries each, so a run of any size holds ten
    tuples here and pays one comparison (rarely a heap swap) per file.
    """

    def __init__(self, keep: int = MAX_LISTED_FILES) -> None:
        self._keep = max(1, keep)
        self._slowest: list[tuple[float, int, str]] = []
        self._largest: list[tuple[int, float, str]] = []

    def record(self, rel_path: str, seconds: float, size: int) -> None:
        """Note one parsed file: its repository-relative path, time and size."""
        self._push(self._slowest, (seconds, size, rel_path))
        self._push(self._largest, (size, seconds, rel_path))

    def record_result(self, result: Any) -> None:
        """Note a worker's parse result, when it says how long it took.

        Workers return a ``_ParsedFile``, which carries ``seconds`` and
        ``size``; a plain tuple (a test double, say) carries neither and is
        skipped.
        """
        seconds = getattr(result, "seconds", None)
        size = getattr(result, "size", None)
        if seconds is None or size is None:
            return
        self.record(str(result[0]), float(seconds), int(size))

    def _push(self, heap: list, item: tuple) -> None:
        if len(heap) < self._keep:
            heapq.heappush(heap, item)
        elif item > heap[0]:
            heapq.heapreplace(heap, item)

    def notable(self) -> list[ParseRecord]:
        """Files slow or large enough to name, slowest first.

        ``(rel_path, seconds, size)``, at most ``keep`` of them. A file that is
        neither slow nor large is left out, so a quick build names nothing.
        """
        seen: dict[str, tuple[float, int]] = {}
        for seconds, size, path in self._slowest:
            seen[path] = (seconds, size)
        for size, seconds, path in self._largest:
            seen[path] = (seconds, size)
        picked = [
            (path, seconds, size)
            for path, (seconds, size) in seen.items()
            if seconds >= SLOW_FILE_SECONDS or size >= LARGE_FILE_BYTES
        ]
        picked.sort(key=lambda item: (-item[1], -item[2], item[0]))
        return picked[: self._keep]


def count_no_parser(no_parser: Counter, suffix: str) -> None:
    """Count a file the build leaves out for want of a parser, if it is code."""
    suffix = suffix.lower()
    if suffix in SOURCE_LIKE_EXTENSIONS:
        no_parser[suffix] += 1


def _unsafe_char(char: str) -> bool:
    """A character a line in the ignore file cannot hold as itself.

    A newline, or any character ``_sanitize_name`` drops or rewrites on the
    way to an MCP client: control characters (``\\r`` and the other line
    breaks the file reader splits on among them), and characters that draw
    nothing or change the order text is shown in.
    """
    return char == "\n" or _UNSAFE_NAME_CHARS.match(char) is not None


def ignore_line(rel_path: str, max_chars: int = MAX_LINE_CHARS) -> str:
    """The ``.code-review-graphignore`` line that skips exactly *rel_path*.

    Most paths are their own line. The rest are written so the file reader
    and its matcher (``fnmatch``) still take them literally:

    * ``*``, ``?`` and ``[`` become ``[*]``, ``[?]`` and ``[[]``;
    * a character no line can hold (see :func:`_unsafe_char`), and blank
      space at either end (lines are trimmed), becomes ``?``;
    * a line that would start with ``#`` (a comment) or ``!`` (keep) gets a
      leading ``/``, which anchors it at the root and changes nothing else.

    A line longer than *max_chars* keeps its start and end around one ``*``,
    so it still skips the file and fits where names are capped.
    """
    text = rel_path.replace("\\", "/").lstrip("/")
    leading = len(text) - len(text.lstrip())
    trailing = len(text) - len(text.rstrip())
    tokens: list[str] = []
    for index, char in enumerate(text):
        if index < leading or index >= len(text) - trailing or _unsafe_char(char):
            tokens.append("?")
        elif char in "*?[":
            tokens.append(f"[{char}]")
        else:
            tokens.append(char)
    if tokens and tokens[0][:1] in ("#", "!"):
        tokens.insert(0, "/")
    line = "".join(tokens)
    if len(line) <= max_chars:
        return line
    # Keep whole tokens, so an escape is never cut in half.
    room = max(2, max_chars - 1)
    head: list[str] = []
    used = 0
    for token in tokens:
        if used + len(token) > room // 2:
            break
        head.append(token)
        used += len(token)
    tail: list[str] = []
    rest = room - used
    for token in reversed(tokens[len(head):]):
        if len(token) > rest:
            break
        tail.append(token)
        rest -= len(token)
    return "".join(head) + "*" + "".join(reversed(tail))


def _display_path(rel_path: str) -> str:
    return _sanitize_name(rel_path.replace("\\", "/"))


def _no_parser_section(
    no_parser: Mapping[str, int], with_parser: int, scope: str,
) -> dict[str, Any] | None:
    files = sum(no_parser.values())
    if files <= 0:
        return None
    ranked = sorted(no_parser.items(), key=lambda item: (-item[1], item[0]))
    top = dict(ranked[:MAX_LISTED_EXTENSIONS])
    of = files + max(0, with_parser)
    section: dict[str, Any] = {
        "scope": scope,
        "files": files,
        "of": of,
        "share": round(files / of, 3),
        "by_extension": top,
    }
    other = files - sum(top.values())
    if other:
        section["other"] = other
    return section


def small_graph_size(store: Any) -> tuple[int, int] | None:
    """``(files, nodes)`` in the graph when it is small, else ``None``.

    Both counts stop at the threshold, so this costs the same on a graph of
    any size. A graph with no files at all is not "small": it is empty, and
    the build says so on its own.
    """
    try:
        files = store._conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM nodes WHERE kind = 'File' LIMIT ?)",
            (SMALL_REPO_MAX_FILES,),
        ).fetchone()[0]
        if not files or files >= SMALL_REPO_MAX_FILES:
            return None
        nodes = store._conn.execute(
            "SELECT COUNT(*) FROM (SELECT 1 FROM nodes LIMIT ?)",
            (SMALL_REPO_MAX_NODES,),
        ).fetchone()[0]
    except sqlite3.Error as exc:
        # The graph is already written; a summary must never fail the build.
        logger.warning("Could not count the graph for the build summary: %s", exc)
        return None
    if nodes >= SMALL_REPO_MAX_NODES:
        return None
    return int(files), int(nodes)


def summarize(
    *,
    scope: str,
    with_parser: int,
    no_parser: Mapping[str, int] | None,
    profile: ParseProfile | None,
    small: tuple[int, int] | None,
) -> dict[str, Any]:
    """Build the ``build_summary`` field; empty when there is nothing to say.

    *scope* is ``"repo"`` for a full build, which counts every file in the
    inventory, and ``"changed"`` for an update, which counts only the files
    it was asked about. *with_parser* is how many files in that scope have a
    parser. *small* is :func:`small_graph_size`'s answer.
    """
    summary: dict[str, Any] = {}
    section = _no_parser_section(no_parser or {}, with_parser, scope)
    if section is not None:
        summary["no_parser"] = section
    slow = profile.notable() if profile is not None else []
    if slow:
        summary["slow_files"] = []
        for rel_path, seconds, size in slow:
            entry: dict[str, Any] = {
                # Already free of what _sanitize_name changes, and within its
                # cap, so this keeps the line exact; it is here for the rule.
                "ignore_line": _sanitize_name(ignore_line(rel_path)),
                "seconds": round(seconds, 2),
                "bytes": int(size),
            }
            shown = _display_path(rel_path)
            if shown != entry["ignore_line"]:
                entry["file"] = shown
            summary["slow_files"].append(entry)
        summary["ignore_file"] = IGNORE_FILE_NAME
        summary["hint"] = (
            f"To skip a file, add its ignore_line to {IGNORE_FILE_NAME} "
            "at the repository root."
        )
    if small is not None:
        files, nodes = small
        summary["small_repo"] = {
            "files": files,
            "nodes": nodes,
            "note": _small_repo_sentence(files),
        }
    return summary


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _percent(share: float) -> str:
    if 0 < share < 0.01:
        return "under 1%"
    return f"{round(share * 100)}%"


def _no_parser_sentence(section: Mapping[str, Any]) -> str:
    parts = [f"{ext} {count}" for ext, count in section.get("by_extension", {}).items()]
    if section.get("other"):
        parts.append(f"other {section['other']}")
    files = int(section.get("files", 0))
    of = int(section.get("of", files))
    left_out = f"so the graph leaves {'it' if files == 1 else 'them'} out: {', '.join(parts)}."
    if section.get("scope") == "changed":
        return f"No parser for {files} of {_plural(of, 'changed source file')}, {left_out}"
    share = _percent(float(section.get("share", 0)))
    return f"No parser for {files} of {_plural(of, 'source file')} ({share}), {left_out}"


def _small_repo_sentence(files: int) -> str:
    return (
        f"Small repository ({_plural(files, 'file')}): the graph adds little "
        "over reading the files."
    )


def format_seconds(seconds: float) -> str:
    return f"{seconds:.1f} s" if seconds >= 10 else f"{seconds:.2f} s"


def format_bytes(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{round(size / 1024)} KB"
    return f"{size} B"


def render_lines(summary: Mapping[str, Any] | None) -> list[str]:
    """The summary as the lines the CLI prints after its count line."""
    if not summary:
        return []
    lines: list[str] = []
    section = summary.get("no_parser")
    if section:
        lines.append(_no_parser_sentence(section))
    slow = summary.get("slow_files") or []
    if slow:
        ignore_file = summary.get("ignore_file", IGNORE_FILE_NAME)
        lines.append(f"Slow or large files. To skip one, add its line to {ignore_file}:")
        for entry in slow:
            lines.append(
                f"  {format_seconds(float(entry['seconds'])):>7}  "
                f"{format_bytes(int(entry['bytes'])):>8}  {entry['ignore_line']}"
            )
    small = summary.get("small_repo")
    if small:
        lines.append(str(small.get("note") or _small_repo_sentence(int(small["files"]))))
    return lines


def render_text(summary: Mapping[str, Any] | None) -> str:
    """The summary as one short paragraph, for ``detail_level="minimal"``."""
    if not summary:
        return ""
    sentences: list[str] = []
    section = summary.get("no_parser")
    if section:
        sentences.append(_no_parser_sentence(section))
    slow = summary.get("slow_files") or []
    if slow:
        ignore_file = summary.get("ignore_file", IGNORE_FILE_NAME)
        listed = "; ".join(
            f"{entry['ignore_line']} ({format_seconds(float(entry['seconds']))}, "
            f"{format_bytes(int(entry['bytes']))})"
            for entry in slow
        )
        sentences.append(
            f"Slow or large files; to skip one, add its line to {ignore_file}: {listed}."
        )
    small = summary.get("small_repo")
    if small:
        sentences.append(str(small.get("note") or _small_repo_sentence(int(small["files"]))))
    return " ".join(sentences)


def shape_build_summary(result: Any, detail_level: str = "standard") -> Any:
    """Cut ``build_summary`` to one ``text`` string for ``detail_level="minimal"``.

    Anything else, and a result without a summary, is returned as it is.
    """
    if detail_level != "minimal" or not isinstance(result, dict):
        return result
    summary = result.get("build_summary")
    if not isinstance(summary, dict):
        return result
    text = render_text(summary)
    shaped = dict(result)
    if text:
        shaped["build_summary"] = {"text": text}
    else:
        shaped.pop("build_summary", None)
    return shaped
