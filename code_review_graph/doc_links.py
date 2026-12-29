"""Doc sections from Markdown and reStructuredText, and their links to code.

Each heading of a ``.md``, ``.markdown``, ``.mdx`` or ``.rst`` file becomes a
``DocSection`` node. Its name is an anchor made from the heading the way GitHub
makes one (``#install-from-pypi``, then ``#install-from-pypi-1`` for a second
heading with the same words), so it is unique in its file. The heading itself
is kept as the node's docstring, which is what search reads.

A section links to code with a ``REFERENCES`` edge only under strict rules,
because a wrong link is worse than none:

* the name is written as inline code: Markdown backticks or ``<code>``, or in
  RST a literal, the default role or a code role such as ``:func:``;
* it names exactly one function, class or type in the graph, outside test
  files (a doc names the code it documents, not the tests);
* a bare name must look like code (an underscore, a digit or a capital letter)
  or be written as a call with nothing in the brackets (``tokenize()``, not
  ``count(x)``, which is as often SQL), and must not be a common word such as
  ``get`` or ``run``;
* a qualified name (``GraphStore.get``, ``pkg.module.func``, ``Foo::bar``) must
  match the end of exactly one symbol's module, class and name path;
* a file path (``pkg/core.py``, or just ``core.py``) must end the path of
  exactly one code file in the graph; only extensions the parser reads count;
* names in fenced code blocks, RST literal blocks and doctest blocks never count.

Release notes (``CHANGELOG``, ``HISTORY``, ``NEWS`` and the like) keep their
sections but cite nothing: an old entry that names a symbol is history, not a
doc that goes stale.

The parser keeps each section's candidate names in the node's ``extra``. The
links are made after every build and update by :func:`link_doc_sections`, in
one pass that looks up only the cited names through the ``nodes.name`` index
and writes only the links that changed. An update checks only the docs it
stored and the sections that cite a symbol name it added or removed.
``CRG_DOC_LINKS=0`` turns the whole feature off: these files are not indexed,
and the next update drops them.

Every scan of a doc's text is linear in its length, and lines, headings and
sections are cut to fixed sizes first, so a crafted file cannot stall a build.

This module imports nothing from the parser or the store at import time, so
both can import it.
"""

from __future__ import annotations

import bisect
import functools
import json
import logging
import os
import re
import sqlite3
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from .graph import GraphStore

logger = logging.getLogger(__name__)

#: Set to ``0``, ``false``, ``no`` or ``off`` to stop indexing Markdown and
#: RST files and linking their sections to code. On by default.
DOC_LINKS_ENV = "CRG_DOC_LINKS"
_OFF_VALUES = frozenset({"0", "false", "no", "off"})

DOC_SECTION_KIND = "DocSection"
#: File extension to the language the graph stores for it.
DOC_EXTENSIONS: dict[str, str] = {
    ".md": "markdown",
    ".markdown": "markdown",
    ".mdx": "markdown",
    ".rst": "rst",
}
DOC_LANGUAGES: tuple[str, ...] = ("markdown", "rst")
#: Node ``extra`` key: the section's candidate names, as ``[[text, line], ...]``.
DOC_CITES_KEY = "doc_cites"
#: Edge ``extra`` key that marks a doc link and holds the cited text.
DOC_CITE_KEY = "doc_cite"
#: The node kinds a cited name may resolve to. Symbols in test files never
#: count, whatever their kind. A cited file path resolves to a ``File`` node.
CODE_KINDS: tuple[str, ...] = ("Function", "Class", "Type")


def doc_section_sql(alias: str = "") -> str:
    """A SQL predicate on ``nodes`` that is true for a Markdown or RST section.

    *alias* is a fixed table alias chosen in code (``"n"``), never a caller
    value, so the text holds nothing from outside.
    """
    prefix = f"{alias}." if alias else ""
    return (
        f"({prefix}kind = 'DocSection' AND {prefix}language IN ('markdown', 'rst'))"
    )


DOC_SECTION_SQL = doc_section_sql()

# Bounds. A file over the byte limit keeps only its file node; past the section
# limit the rest of the file is not read. Both mark the file as truncated. The
# other limits keep one huge line, heading or section from costing much: what
# is past them is not read.
MAX_DOC_BYTES = 2_097_152
MAX_DOC_SECTIONS = 500
MAX_HEADING_CHARS = 200
#: Each line is cut to this many characters before it is read.
MAX_LINE_CHARS = 10_000
#: A section's lines are read for names up to this many characters.
MAX_SECTION_CHARS = 200_000
MAX_CITES_PER_SECTION = 50
_MAX_CITE_CHARS = 200
# Markup is taken out of at most this much of a heading before it is cut to
# MAX_HEADING_CHARS, so a long link target still comes out whole.
_MAX_RAW_HEADING_CHARS = 2 * MAX_HEADING_CHARS
_MIN_BARE_NAME_CHARS = 3
_SQL_BATCH = 400
# Past this many symbol names an update checks every section, which then costs
# less than looking for each name.
_MAX_SCOPED_NAMES = 500


def doc_links_enabled() -> bool:
    """Whether Markdown and RST files are indexed and linked to code.

    Read on every call, so tests and long-lived processes see the value in
    force when the work starts.
    """
    return os.environ.get(DOC_LINKS_ENV, "").strip().lower() not in _OFF_VALUES


def has_cited_doc_sections(store: GraphStore) -> bool:
    """Whether any Markdown or RST section in the graph names code."""
    return store._conn.execute(
        f"SELECT 1 FROM nodes WHERE {DOC_SECTION_SQL} AND instr(extra, ?) > 0 LIMIT 1",  # nosec B608
        (f'"{DOC_CITES_KEY}"',),
    ).fetchone() is not None


def is_doc_section(kind: Optional[str], language: Optional[str]) -> bool:
    """Whether a node is a Markdown or RST section (not an HTML one)."""
    return kind == DOC_SECTION_KIND and language in DOC_LANGUAGES


def is_doc_link(extra: Optional[dict[str, Any]]) -> bool:
    """Whether an edge's ``extra`` marks it as a doc section's link to code."""
    return bool(extra) and DOC_CITE_KEY in extra  # type: ignore[operator]


# ---------------------------------------------------------------------------
# Which names count
# ---------------------------------------------------------------------------

# Words a doc writes in backticks for what they are, not for a symbol. A bare
# name is checked against this list in lower case; a qualified one is not.
_COMMON_WORDS = frozenset({
    "add", "all", "and", "any", "api", "app", "apply", "args", "assert",
    "async", "await", "base", "bool", "break", "build", "bytes", "cache",
    "call", "catch", "check", "class", "clean", "clear", "client", "close",
    "cls", "commit", "config", "configure", "const", "context", "continue",
    "copy", "count", "create", "ctx", "data", "debug", "def", "default",
    "del", "delete", "deploy", "dict", "diff", "dir", "disable", "doc", "docs",
    "done", "dump", "else", "enable", "error", "errors", "event", "events",
    "example", "except", "exec", "execute", "exit", "export", "fail", "false",
    "fetch", "field", "file", "files", "filter", "find", "float", "flush",
    "foo", "bar", "baz", "for", "format", "from", "func", "function", "get",
    "global", "graph", "handle", "handler", "help", "hook", "hooks", "html",
    "http", "https", "import", "index", "info", "init", "input", "install",
    "int", "item", "items", "json", "key", "keys", "kwargs", "lambda", "len",
    "length", "let", "lint", "list", "load", "log", "main", "make", "map",
    "max", "merge", "message", "method", "min", "model", "module", "name",
    "new", "next", "nil", "node", "nodes", "none", "not", "null", "obj",
    "object", "off", "open", "option", "options", "output", "package", "parse",
    "pass", "path", "plugin", "print", "process", "pull", "push", "query",
    "raise", "read", "record", "reduce", "release", "remove", "render",
    "request", "reset", "response", "result", "results", "return", "root",
    "row", "run", "save", "search", "self", "send", "serve", "server", "set",
    "settings", "setup", "show", "size", "sleep", "sort", "source", "start",
    "state", "status", "stop", "store", "str", "string", "struct", "sum",
    "super", "sync", "table", "tag", "target", "teardown", "test", "tests",
    "text", "this", "throw", "todo", "tool", "tools", "true", "try", "type",
    "undefined", "update", "url", "user", "uuid", "validate", "value",
    "values", "var", "version", "view", "void", "wait", "warn", "warning",
    "watch", "while", "with", "write", "yaml", "yes", "yield",
})
_IDENT = r"[^\W\d]\w*"
_CITE_RE = re.compile(
    rf"^[@~!.]?(?P<path>{_IDENT}(?:(?:\.|::|#){_IDENT})*)(?P<call>\([^`]*\))?$"
)
_CITE_SPLIT_RE = re.compile(r"::|[.#]")
# Qualifiers that name an instance, not a module or class: ``self.save`` says
# nothing about which class it is.
_INSTANCE_QUALIFIERS = frozenset({"self", "this", "cls", "super", "obj", "me"})
# A relative file path: folders and a file name with an extension.
_FILE_CITE_RE = re.compile(r"^(?:[\w.\-]+/)*[\w\-][\w.\-]*\.\w+$")


@functools.lru_cache(maxsize=1)
def _code_extensions() -> frozenset[str]:
    """The file extensions the parser reads as code (docs left out)."""
    from .parser import EXTENSION_TO_LANGUAGE  # here: the parser imports this module

    return frozenset(ext for ext in EXTENSION_TO_LANGUAGE if ext not in DOC_EXTENSIONS)


def is_file_cite(text: str) -> bool:
    """Whether a cite is a file path (``pkg/core.py``), not a symbol path.

    The last part must end in an extension the parser reads as code, so
    ``GraphStore.get`` is a symbol and ``core.py`` a file.
    """
    if _FILE_CITE_RE.match(text) is None:
        return False
    if any(part in (".", "..") for part in text.split("/")):
        return False
    return PurePosixPath(text).suffix.lower() in _code_extensions()


def _looks_like_code(name: str) -> bool:
    """Whether a lone name reads as an identifier rather than a word.

    ``full_build``, ``_private``, ``GraphStore``, ``parseBytes`` and ``v2``
    do; ``render`` and the all-capitals ``JSON`` do not.
    """
    if name.startswith("_") or "_" in name.strip("_"):
        return True
    if any(ch.isdigit() for ch in name):
        return True
    return any(ch.isupper() for ch in name) and not name.isupper()


def normalize_cite(raw: str) -> Optional[str]:
    """The symbol or file path a piece of inline code cites, or ``None``.

    ``GraphStore.get()`` gives ``GraphStore.get``, and ``./pkg/core.py`` gives
    ``pkg/core.py``. A plain word, a common word, a short name, a dunder name,
    a name on ``self``, or anything that is neither an identifier path nor a
    code file's path (spaces, operators, ``my-file.md``) gives ``None``. A
    plain word counts only as a bare call: ``tokenize()`` does,
    ``communities(parent_id)`` does not, as it reads as SQL just as well.
    """
    text = raw.strip()
    if not text or len(text) > _MAX_CITE_CHARS:
        return None
    if text.startswith("./"):
        text = text[2:]
    if is_file_cite(text):
        return text
    match = _CITE_RE.match(text)
    if match is None:
        return None
    path = match.group("path")
    parts = cite_parts(path)
    if len(parts) == 1:
        name = parts[0]
        if len(name) < _MIN_BARE_NAME_CHARS:
            return None
        if name.startswith("__") and name.endswith("__"):
            return None
        if name.lower() in _COMMON_WORDS or name.strip("_").lower() in _COMMON_WORDS:
            return None
        call = match.group("call")
        if not _looks_like_code(name) and (call is None or call[1:-1].strip()):
            return None
    elif parts[0] in _INSTANCE_QUALIFIERS:
        return None
    return path


def cite_parts(path: str) -> tuple[str, ...]:
    """``Foo::bar`` and ``pkg.Foo.bar`` split into their names.

    A file path splits into its folders and file name: ``pkg/core.py`` gives
    ``("pkg", "core.py")``.
    """
    if is_file_cite(path):
        return tuple(part for part in path.split("/") if part)
    return tuple(part for part in _CITE_SPLIT_RE.split(path) if part)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


@dataclass
class DocSectionInfo:
    """One heading and what its section cites."""

    anchor: str
    heading: str
    level: int
    line_start: int
    line_end: int
    cites: list[tuple[str, int]] = field(default_factory=list)


_HISTORY_STEMS = frozenset({
    "changelog", "changes", "history", "news", "releases", "release-notes",
    "release_notes", "releasenotes", "whatsnew", "whats-new", "whats_new",
})
_HISTORY_DIRS = frozenset({
    "changelog", "changelog.d", "changes", "newsfragments", "release-notes",
    "release_notes", "releasenotes", "whatsnew",
})


def is_history_doc(relative_path: str) -> bool:
    """Whether a doc is release notes, judged inside the repository.

    *relative_path* is relative to the repository root (or a bare file name
    when the root is unknown), so folders above the checkout never count.
    """
    path = PurePosixPath(relative_path.replace("\\", "/"))
    if path.name.lower().split(".", 1)[0] in _HISTORY_STEMS:
        return True
    return any(part.lower() in _HISTORY_DIRS for part in path.parts[:-1])


def parse_doc_sections(
    source: bytes, language: str, *, cite: bool = True,
) -> tuple[list[DocSectionInfo], bool]:
    """Return a doc's sections and whether the file was cut short.

    *language* is ``"markdown"`` or ``"rst"``. With *cite* false the sections
    carry no names (release notes).
    """
    if len(source) > MAX_DOC_BYTES:
        return [], True
    text = source.decode("utf-8", errors="replace")
    if text.startswith("\ufeff"):
        text = text[1:]
    # Split on newlines only: ``str.splitlines`` also splits on form feeds and
    # other separators, which would shift every line number after them.
    lines = [line.rstrip("\r")[:MAX_LINE_CHARS] for line in text.split("\n")]
    autodoc: dict[int, str] = {}
    if language == "rst":
        headings, prose, autodoc = _scan_rst(lines)
    else:
        headings, prose = _scan_markdown(lines)
    truncated = len(headings) > MAX_DOC_SECTIONS
    sections = _build_sections(headings, len(lines))
    if cite and sections:
        _collect_cites(sections, lines, prose, autodoc, language)
    return sections, truncated


def _build_sections(
    headings: list[tuple[int, int, str]], line_count: int,
) -> list[DocSectionInfo]:
    """Turn ``(index, level, text)`` headings into numbered, named sections."""
    sections: list[DocSectionInfo] = []
    used: set[str] = set()
    kept = headings[:MAX_DOC_SECTIONS]
    for position, (index, level, raw) in enumerate(kept):
        following = (
            headings[position + 1][0] if position + 1 < len(headings) else line_count
        )
        heading = _heading_text(raw)
        sections.append(DocSectionInfo(
            anchor=_unique_anchor(heading, used),
            heading=heading,
            level=level,
            line_start=index + 1,
            line_end=max(index + 1, following),
        ))
    return sections


_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\](?:\([^)]*\)|\[[^\]]*\])")
_MD_STRONG_RE = re.compile(r"(\*\*|__)(.+?)\1")
_MD_EMPHASIS_RE = re.compile(r"(?<![\w*])[*_](?=\S)(.+?)(?<=\S)[*_](?![\w*])")
_INLINE_TAG_RE = re.compile(r"<[^<>]+>")
_ANCHOR_DROP_RE = re.compile(r"[^\w\- ]")


def _strip_html_comments(text: str) -> tuple[str, int]:
    """*text* without its closed ``<!-- -->`` comments, and where an unclosed
    one starts in what is left (``-1`` when none does).

    One pass with ``str.find``: a line of nothing but ``<!--`` costs no more
    than any other line.
    """
    start = text.find("<!--")
    if start < 0:
        return text, -1
    kept: list[str] = []
    position = 0
    while start >= 0:
        end = text.find("-->", start + 4)
        if end < 0:
            before = "".join(kept) + text[position:start]
            return before + text[start:], len(before)
        kept.append(text[position:start])
        position = end + 3
        start = text.find("<!--", position)
    kept.append(text[position:])
    return "".join(kept), -1


def _heading_text(raw: str) -> str:
    """A heading as a reader sees it: no link, emphasis or code markup.

    Only the start of a long heading is read: the patterns below can take
    time that grows with the square of their input.
    """
    text = _strip_html_comments(raw[:_MAX_RAW_HEADING_CHARS])[0]
    text = _MD_LINK_RE.sub(r"\1", text)
    text = text.replace("`", "")
    text = _MD_STRONG_RE.sub(r"\2", text)
    text = _MD_EMPHASIS_RE.sub(r"\1", text)
    text = _INLINE_TAG_RE.sub("", text)
    return " ".join(text.split())[:MAX_HEADING_CHARS]


def _unique_anchor(heading: str, used: set[str]) -> str:
    """GitHub's anchor for *heading*, with ``-1``, ``-2`` added for repeats."""
    slug = _ANCHOR_DROP_RE.sub("", heading.lower()).replace(" ", "-") or "section"
    anchor = slug
    ordinal = 0
    while anchor in used:
        ordinal += 1
        anchor = f"{slug}-{ordinal}"
    used.add(anchor)
    return f"#{anchor}"


# -- Markdown ----------------------------------------------------------------

_MD_FENCE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})(?P<info>.*)$")
_MD_FENCE_CLOSE_RE = re.compile(r"^[ \t]*(?P<fence>`{3,}|~{3,})[ \t]*$")
# Only the opening run of ``#`` is matched; the title is the rest of the line,
# cut with string methods, so no pattern can backtrack over it.
_MD_ATX_RE = re.compile(r"^ {0,3}(?P<marks>#{1,6})(?=[ \t]|$)")
_MD_SETEXT_RE = re.compile(r"^ {0,3}(?:=+|-{2,})[ \t]*$")
_MD_BLOCK_START_RE = re.compile(
    r"^[ \t]*(?:[-*+](?:[ \t]|$)|\d{1,9}[.)](?:[ \t]|$)|>|\||<|#|`{3}|~{3})"
)
_MD_BREAK_RE = re.compile(r"^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$")
_MD_QUOTE_RE = re.compile(r"^(?:[ \t]{0,3}>[ \t]?)+")
_MD_CODE_TAG_RE = re.compile(r"<code>([^<]{1,200})</code>")
_MD_BACKTICKS_RE = re.compile(r"`+")
_MD_TICK_OR_ESCAPE_RE = re.compile(r"[`\\]")


def _atx_title(text: str) -> str:
    """An ATX heading's text without trailing blanks or a closing ``#`` run."""
    text = text.rstrip(" \t")
    body = text.rstrip("#")
    if body != text and (not body or body[-1] in " \t"):
        return body.rstrip(" \t")
    return text


def _markdown_code_lines(lines: list[str]) -> list[bool]:
    """Lines no name is read from: front matter, fenced code, HTML comments."""
    code = [False] * len(lines)
    start = 0
    if lines and lines[0].strip() in ("---", "+++"):
        marker = lines[0].strip()
        for index in range(1, len(lines)):
            closing = lines[index].strip()
            if closing == marker or (marker == "---" and closing == "..."):
                for inside in range(index + 1):
                    code[inside] = True
                start = index + 1
                break
    fence: Optional[tuple[str, int]] = None
    in_comment = False
    for index in range(start, len(lines)):
        line = lines[index]
        body = _MD_QUOTE_RE.sub("", line, count=1)
        if fence is not None:
            code[index] = True
            close = _MD_FENCE_CLOSE_RE.match(body)
            if (
                close
                and close.group("fence")[0] == fence[0]
                and len(close.group("fence")) >= fence[1]
            ):
                fence = None
            continue
        if in_comment:
            code[index] = True
            if "-->" in line:
                in_comment = False
            continue
        opening = _MD_FENCE_RE.match(body)
        if opening and not (
            opening.group("fence")[0] == "`" and "`" in opening.group("info")
        ):
            fence = (opening.group("fence")[0], len(opening.group("fence")))
            code[index] = True
            continue
        if _strip_html_comments(line)[1] >= 0:
            # The text before the comment still counts; see _scan_markdown.
            in_comment = True
    return code


def _scan_markdown(
    lines: list[str],
) -> tuple[list[tuple[int, int, str]], list[Optional[str]]]:
    """Every ATX and setext heading as ``(index, level, text)``, and the prose
    of each line (``None`` for a line no name is read from)."""
    code = _markdown_code_lines(lines)
    headings: list[tuple[int, int, str]] = []
    heading_lines: set[int] = set()
    prose: list[Optional[str]] = []
    for index, line in enumerate(lines):
        if code[index]:
            prose.append(None)
            continue
        text, cut = _strip_html_comments(line)
        prose.append(text[:cut] if cut >= 0 else text)
        atx = _MD_ATX_RE.match(line)
        if atx:
            title = _atx_title(line[atx.end():].lstrip(" \t"))
            headings.append((index, len(atx.group("marks")), title))
            heading_lines.add(index)
            continue
        if (
            index > 0
            and _MD_SETEXT_RE.match(line)
            and _is_paragraph_line(lines, code, heading_lines, index - 1)
        ):
            level = 1 if line.strip().startswith("=") else 2
            headings.append((index - 1, level, lines[index - 1].strip()))
            heading_lines.update((index - 1, index))
            prose[index] = None
    return headings, prose


def _is_paragraph_line(
    lines: list[str], code: list[bool], heading_lines: set[int], index: int,
) -> bool:
    """Whether a line can be the text of a setext heading under it."""
    line = lines[index]
    if code[index] or index in heading_lines or not line.strip():
        return False
    if len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip()) >= 4:
        return False
    return not (_MD_BLOCK_START_RE.match(line) or _MD_BREAK_RE.match(line))


def _markdown_spans(line: str) -> list[str]:
    """The inline code on one line: backtick spans and ``<code>`` elements.

    Every run of backticks is found once, and a span's closing run is looked
    up by its width, so the scan stays linear however the backticks fall.
    """
    spans: list[str] = [match.group(1) for match in _MD_CODE_TAG_RE.finditer(line)]
    if "`" not in line:
        return spans
    # Where each whole run of backticks starts, by its width. A span ends at
    # the first whole run after it of exactly as many backticks.
    starts_by_width: dict[int, list[int]] = {}
    for run in _MD_BACKTICKS_RE.finditer(line):
        starts_by_width.setdefault(run.end() - run.start(), []).append(run.start())
    length = len(line)
    index = 0
    while True:
        mark = _MD_TICK_OR_ESCAPE_RE.search(line, index)
        if mark is None:
            break
        index = mark.start()
        if line[index] == "\\":
            index += 2
            continue
        run_end = index
        while run_end < length and line[run_end] == "`":
            run_end += 1
        width = run_end - index
        starts = starts_by_width.get(width, [])
        found = bisect.bisect_left(starts, run_end)
        if found == len(starts):
            index = run_end
            continue
        close = starts[found]
        content = line[run_end:close]
        if len(content) > 2 and content.startswith(" ") and content.endswith(" "):
            content = content[1:-1]
        spans.append(content)
        index = close + width
    return spans


# -- reStructuredText --------------------------------------------------------

_RST_ADORNMENT_RE = re.compile(r"^([!-/:-@\[-`{-~])\1+[ \t]*$")
_RST_DIRECTIVE_RE = re.compile(
    r"^(?P<indent>[ \t]*)\.\.[ \t]+(?P<name>[\w:+.-]+)::(?P<arg>.*)$"
)
_RST_EXPLICIT_RE = re.compile(r"^[ \t]*\.\.(?:[ \t]|$)")
# Directives whose body is code, not prose.
_RST_CODE_DIRECTIVES = frozenset({
    "code", "code-block", "sourcecode", "literalinclude", "doctest",
    "testcode", "testoutput", "testsetup", "testcleanup", "ipython",
    "jupyter-execute", "parsed-literal", "math", "raw", "highlight",
    "graphviz", "mermaid", "uml", "prompt", "csv-table", "productionlist",
})
# Directives whose argument names an existing symbol (Sphinx autodoc).
_RST_AUTODOC_DIRECTIVES = frozenset({
    "autofunction", "autoclass", "automethod", "autoexception",
    "autodecorator", "autoattribute", "autodata", "autoproperty",
})
# A role is at most four bounded names split by colons (``py:func``). No name
# holds a colon, so there is one way to split a role and a line such as
# ``:a:a:a...`` cannot make the pattern try many.
_RST_ROLE = r"[\w.+-]{1,64}(?::[\w.+-]{1,64}){0,3}"
_RST_INLINE_RE = re.compile(
    r"``(?P<literal>[^`]+?)``"
    rf"|(?::(?P<role>{_RST_ROLE}):)?`(?P<text>[^`]+)`(?P<after>__?|:{_RST_ROLE}:)?"
)
# The roles that name a code object; ``:ref:``, ``:doc:`` and ``:term:`` do not.
_RST_CODE_ROLES = frozenset({
    "any", "attr", "class", "const", "data", "decorator", "decomethod",
    "enum", "enumerator", "exc", "func", "function", "interface", "macro",
    "member", "meth", "method", "obj", "property", "struct", "type", "union",
    "var", "file",
})


def _indent_of(line: str) -> int:
    expanded = line.expandtabs(8)
    return len(expanded) - len(expanded.lstrip())


def _scan_rst(
    lines: list[str],
) -> tuple[list[tuple[int, int, str]], list[Optional[str]], dict[int, str]]:
    """Headings, the prose of each line, and autodoc arguments by line."""
    count = len(lines)
    prose: list[Optional[str]] = list(lines)
    autodoc: dict[int, str] = {}
    headings: list[tuple[int, int, str]] = []
    styles: dict[tuple[str, bool], int] = {}
    literal_indent: Optional[int] = None
    doctest = False
    heading_end = -1
    index = 0
    while index < count:
        line = lines[index]
        stripped = line.strip()
        if literal_indent is not None:
            if not stripped or _indent_of(line) > literal_indent:
                prose[index] = None
                index += 1
                continue
            literal_indent = None
        if doctest:
            if stripped:
                prose[index] = None
                index += 1
                continue
            doctest = False
        if stripped.startswith(">>>"):
            doctest = True
            prose[index] = None
            index += 1
            continue
        heading = _rst_heading_at(lines, index, heading_end)
        if heading is not None:
            consumed, char, overline, text = heading
            level = styles.setdefault((char, overline), len(styles) + 1)
            headings.append((index, level, text))
            for adornment in (index, index + consumed - 1) if overline else (index + 1,):
                prose[adornment] = None
            heading_end = index + consumed
            index += consumed
            continue
        directive = _RST_DIRECTIVE_RE.match(line)
        if directive:
            name = directive.group("name").lower().rsplit(":", 1)[-1]
            prose[index] = None
            if name in _RST_CODE_DIRECTIVES:
                literal_indent = _indent_of(line)
            elif name in _RST_AUTODOC_DIRECTIVES:
                autodoc[index] = directive.group("arg").strip()
            index += 1
            continue
        if _RST_EXPLICIT_RE.match(line):
            # A comment, a link target or a substitution definition.
            prose[index] = None
        elif stripped.endswith("::"):
            # The paragraph ends a literal block's introduction; the line
            # itself is prose.
            literal_indent = _indent_of(line)
        index += 1
    return headings, prose, autodoc


def _rst_heading_at(
    lines: list[str], index: int, heading_end: int,
) -> Optional[tuple[int, str, bool, str]]:
    """``(lines used, adornment char, has overline, title)`` for a title at *index*."""
    line = lines[index]
    if not line.strip():
        return None
    if _RST_ADORNMENT_RE.match(line):
        if index + 2 >= len(lines):
            return None
        title, under = lines[index + 1], lines[index + 2]
        if (
            title.strip()
            and not _RST_ADORNMENT_RE.match(title)
            and under.rstrip() == line.rstrip()
            and len(title.strip()) <= len(line.rstrip())
        ):
            return 3, line.strip()[0], True, title.strip()
        return None
    if line[0] in " \t" or _RST_EXPLICIT_RE.match(line):
        return None
    if index + 1 >= len(lines) or not _RST_ADORNMENT_RE.match(lines[index + 1]):
        return None
    if index > 0 and lines[index - 1].strip() and index != heading_end:
        # A title follows a blank line; this is a paragraph's last line.
        return None
    under = lines[index + 1].rstrip()
    if len(under) < len(line.rstrip()):
        return None
    return 2, under[0], False, line.strip()


def _rst_spans(line: str) -> list[str]:
    """The inline code on one RST line that may name a symbol."""
    spans: list[str] = []
    if "`" not in line:
        return spans
    for match in _RST_INLINE_RE.finditer(line):
        literal = match.group("literal")
        if literal is not None:
            spans.append(literal)
            continue
        after = match.group("after") or ""
        if after.startswith("_"):
            continue  # a hyperlink reference, not code
        role = match.group("role") or (after.strip(":") if after else None)
        if role is not None and role.lower().rsplit(":", 1)[-1] not in _RST_CODE_ROLES:
            continue
        text = match.group("text").strip()
        if role is not None and text.endswith(">") and "<" in text:
            text = text[text.rindex("<") + 1:-1]
        spans.append(text)
    return spans


def _collect_cites(
    sections: list[DocSectionInfo],
    lines: list[str],
    prose: list[Optional[str]],
    autodoc: dict[int, str],
    language: str,
) -> None:
    """Give each section the names its lines cite, first line first.

    A section is read until it has ``MAX_CITES_PER_SECTION`` names or
    ``MAX_SECTION_CHARS`` characters have been read from it.
    """
    starts = [section.line_start - 1 for section in sections]
    last = sections[-1].line_end
    position = 0
    read = 0
    seen: list[set[str]] = [set() for _ in sections]
    for index in range(starts[0], min(len(lines), last)):
        while position + 1 < len(sections) and index >= starts[position + 1]:
            position += 1
            read = 0
        if read >= MAX_SECTION_CHARS or len(seen[position]) >= MAX_CITES_PER_SECTION:
            continue
        text = prose[index] if index < len(prose) else None
        raw: list[str] = []
        if text:
            text = text[:MAX_SECTION_CHARS - read]
            read += len(text)
            raw = _rst_spans(text) if language == "rst" else _markdown_spans(text)
        if index in autodoc:
            raw.append(autodoc[index])
        if not raw:
            continue
        section = sections[position]
        for candidate in raw:
            if len(seen[position]) >= MAX_CITES_PER_SECTION:
                break
            cited = normalize_cite(candidate)
            if cited is None or cited in seen[position]:
                continue
            seen[position].add(cited)
            section.cites.append((cited, index + 1))


# ---------------------------------------------------------------------------
# Resolving names to symbols
# ---------------------------------------------------------------------------

_COLLISION_TAIL_RE = re.compile(r":S[0-9a-f]{12}(?::\d+)?$")
_SYMBOL_SPLIT_RE = re.compile(r"::|[.\\#]")


def symbol_path(qualified_name: str) -> tuple[str, ...]:
    """A symbol's module, class and name parts, from its qualified name.

    ``/repo/pkg/graph.py::GraphStore.get`` gives
    ``(..., "pkg", "graph", "GraphStore", "get")``. A package's ``__init__``
    is not a part, so ``pkg.func`` matches ``pkg/__init__.py::func``.
    """
    path_part, _, symbol = qualified_name.partition("::")
    symbol = _COLLISION_TAIL_RE.sub("", symbol)
    folder, _, base = path_part.replace("\\", "/").rpartition("/")
    stem = PurePosixPath(base).stem if base else ""
    module = [part for part in folder.split("/") if part]
    if stem and stem != "__init__":
        module.append(stem)
    return (*module, *(part for part in _SYMBOL_SPLIT_RE.split(symbol) if part))


def _file_path_parts(path: str) -> tuple[str, ...]:
    """The folders and name of a stored file path."""
    return tuple(part for part in path.replace("\\", "/").split("/") if part)


class _CiteIndex:
    """The symbols or files each cited path names, each found in one lookup.

    *by_name* holds each name's candidates: the code symbols with that name,
    or for a file name the files with it. A cited path names a candidate when
    its parts end the candidate's path. Each candidate's path is worked out
    once and kept by the lengths *cites* use, so many cites of one name that
    many symbols share cost their sum, not their product.
    """

    def __init__(
        self, by_name: Mapping[str, Sequence[str]], cites: Iterable[tuple[str, ...]],
    ) -> None:
        self._by_name = by_name
        sizes: dict[str, set[int]] = {}
        for parts in cites:
            if parts and parts[-1] in by_name:
                sizes.setdefault(parts[-1], set()).add(len(parts))
        self._ends: dict[tuple[str, ...], list[str]] = {}
        for name, lengths in sizes.items():
            path_of = _file_path_parts if is_file_cite(name) else symbol_path
            for qualified_name in by_name[name]:
                full = path_of(qualified_name)
                if not full or full[-1] != name:
                    continue  # such a path ends no cite of this name
                for size in lengths:
                    if size <= len(full):
                        self._ends.setdefault(full[-size:], []).append(qualified_name)

    def ending(self, parts: tuple[str, ...]) -> list[str]:
        """The candidates whose path ends with *parts*."""
        return self._ends.get(parts, [])

    def resolve(self, parts: tuple[str, ...]) -> list[str]:
        """The candidates a cited path names. A link needs exactly one.

        A bare name names every candidate with that name.
        """
        if len(parts) == 1:
            return list(self._by_name.get(parts[0], ()))
        return self.ending(parts)


# The symbols a doc can link to: code of these kinds, outside test files.
_CODE_SYMBOL_SQL = (
    f"kind IN ({','.join('?' for _ in CODE_KINDS)}) AND is_test = 0"
)


def _code_symbols_named(
    conn: sqlite3.Connection, names: Iterable[str],
) -> dict[str, list[str]]:
    """Qualified names of the code symbols with each name, by name.

    A file name (``core.py``) gives the code files with that name. Their
    ``name`` column holds the whole path, so the file nodes are read once
    and matched here, and only when a file name is asked for.
    """
    by_name: dict[str, list[str]] = {}
    ordered = sorted(set(names))
    file_names = {name for name in ordered if is_file_cite(name)}
    if file_names:
        ordered = [name for name in ordered if name not in file_names]
        for (path,) in conn.execute("SELECT qualified_name FROM nodes WHERE kind = 'File'"):
            file_name = path.replace("\\", "/").rpartition("/")[2]
            if file_name in file_names:
                by_name.setdefault(file_name, []).append(path)
    for start in range(0, len(ordered), _SQL_BATCH):
        batch = ordered[start:start + _SQL_BATCH]
        placeholders = ",".join("?" for _ in batch)
        for name, qualified_name in conn.execute(
            "SELECT name, qualified_name FROM nodes "  # nosec B608
            f"WHERE name IN ({placeholders}) AND {_CODE_SYMBOL_SQL}",
            (*batch, *CODE_KINDS),
        ):
            by_name.setdefault(name, []).append(qualified_name)
    return by_name


def code_symbols_in_files(
    conn: sqlite3.Connection, file_paths: Iterable[str],
) -> set[tuple[str, str]]:
    """``(qualified_name, name)`` of the symbols in these files a doc can name.

    An update reads this before and after it stores its files. A link depends
    only on a section's cites and on which symbols carry each cited name, so
    the names that differ are the only ones whose links can change. A code
    file counts too, by its file name, so adding or removing one rechecks
    the sections that cite a path ending in that name.
    """
    found: set[tuple[str, str]] = set()
    paths = sorted(set(file_paths))
    for start in range(0, len(paths), _SQL_BATCH):
        batch = paths[start:start + _SQL_BATCH]
        placeholders = ",".join("?" for _ in batch)
        for qualified_name, name, kind in conn.execute(
            "SELECT qualified_name, name, kind FROM nodes "  # nosec B608
            f"WHERE file_path IN ({placeholders}) "
            f"AND (({_CODE_SYMBOL_SQL}) OR kind = 'File')",
            (*batch, *CODE_KINDS),
        ):
            if kind == "File":
                parts = _file_path_parts(qualified_name)
                if not parts or not is_file_cite(parts[-1]):
                    continue
                name = parts[-1]
            found.add((qualified_name, name))
    return found


def _section_cites(extra_json: Optional[str]) -> list[tuple[str, int]]:
    """The ``[text, line]`` pairs a stored section carries, cleaned."""
    if not extra_json or DOC_CITES_KEY not in extra_json:
        return []
    try:
        extra = json.loads(extra_json)
    except (TypeError, ValueError):
        return []
    raw = extra.get(DOC_CITES_KEY) if isinstance(extra, dict) else None
    if not isinstance(raw, list):
        return []
    cites: list[tuple[str, int]] = []
    for item in raw[:MAX_CITES_PER_SECTION]:
        if (
            isinstance(item, list) and len(item) == 2
            and isinstance(item[0], str) and isinstance(item[1], int)
        ):
            cites.append((item[0], item[1]))
    return cites


def _cited_sections(
    conn: sqlite3.Connection,
    doc_files: Optional[Iterable[str]],
    names: Sequence[str],
) -> list[tuple[str, str, str]]:
    """``(qualified_name, file_path, extra)`` of the sections to check.

    With *doc_files* ``None``, every section that cites something. Otherwise
    the citing sections in *doc_files* and those that may cite one of
    *names*: their stored cites hold the name at the end of a string. That
    test can match a little more than it must, which costs only time.
    """
    needle = f'"{DOC_CITES_KEY}"'
    select = (
        "SELECT qualified_name, file_path, extra FROM nodes "  # nosec B608
        f"WHERE {DOC_SECTION_SQL} AND instr(extra, ?) > 0"
    )
    if doc_files is None:
        return [(row[0], row[1], row[2]) for row in conn.execute(select, (needle,))]
    found: dict[str, tuple[str, str, str]] = {}
    files = sorted(set(doc_files))
    for start in range(0, len(files), _SQL_BATCH):
        batch = files[start:start + _SQL_BATCH]
        placeholders = ",".join("?" for _ in batch)
        for row in conn.execute(
            f"{select} AND file_path IN ({placeholders})", (needle, *batch),
        ):
            found[row[0]] = (row[0], row[1], row[2])
    for start in range(0, len(names), 50):
        batch = list(names[start:start + 50])
        condition = " OR ".join("instr(extra, ?) > 0" for _ in batch)
        # The name as it ends a string in the stored JSON (non-ASCII escaped).
        needles = [json.dumps(name)[1:-1] + '"' for name in batch]
        for row in conn.execute(f"{select} AND ({condition})", (needle, *needles)):
            found[row[0]] = (row[0], row[1], row[2])
    return list(found.values())


def link_doc_sections(
    store: GraphStore,
    *,
    doc_files: Optional[Iterable[str]] = None,
    names: Optional[Iterable[str]] = None,
) -> dict[str, int]:
    """Make doc sections' links to code match what they cite now.

    A name links only when it resolves to exactly one symbol (see the module
    docstring), so a symbol added, removed or renamed anywhere can make or
    break a link. A build checks every section. An update passes the doc
    files it stored as *doc_files*, and as *names* the names of the symbols
    it added or removed; then only those docs and the sections that cite one
    of the names are checked. Only the links that changed are written, and
    only doc links are ever removed. With ``CRG_DOC_LINKS=0`` every doc link
    is removed.
    """
    conn = store._conn  # intentional: bounded post-build maintenance pass
    stats = {"sections": 0, "cites": 0, "links": 0, "added": 0, "removed": 0}
    if conn.execute(
        f"SELECT 1 FROM nodes WHERE {DOC_SECTION_SQL} LIMIT 1"  # nosec B608
    ).fetchone() is None:
        # Links come only from these sections and go with their file, so
        # there is nothing to add and nothing left to remove.
        return stats

    enabled = doc_links_enabled()
    name_list = sorted(set(names or ()))
    scoped = (
        (doc_files is not None or names is not None)
        and enabled
        and len(name_list) <= _MAX_SCOPED_NAMES
    )
    # Only sections that cite something can have links. A doc whose cites are
    # all gone was parsed again, and that dropped its old links with it.
    sections = _cited_sections(
        conn, (doc_files or ()) if scoped else None, name_list,
    )
    stats["sections"] = len(sections)

    wanted: dict[tuple[str, str, str], tuple[int, str]] = {}
    if enabled:
        cited: list[tuple[str, str, str, int, tuple[str, ...]]] = []
        for qualified_name, file_path, extra_json in sections:
            for text, line in _section_cites(extra_json):
                parts = cite_parts(text)
                if parts:
                    cited.append((qualified_name, file_path, text, line, parts))
        stats["cites"] = len(cited)
        by_name = _code_symbols_named(conn, (parts[-1] for *_, parts in cited))
        index = _CiteIndex(by_name, (parts for *_, parts in cited))
        for source, file_path, text, line, parts in cited:
            found = index.resolve(parts)
            if len(found) != 1:
                continue
            key = (source, found[0], file_path)
            if key not in wanted or line < wanted[key][0]:
                wanted[key] = (line, text)
    stats["links"] = len(wanted)

    # The doc links these sections have now. Any other edge is left alone.
    have: dict[tuple[str, str, str], tuple[int, int, Optional[str]]] = {}
    stale_ids: list[int] = []
    sources = sorted({row[0] for row in sections})
    cite_needle = f'"{DOC_CITE_KEY}"'
    for start in range(0, len(sources), _SQL_BATCH):
        batch = sources[start:start + _SQL_BATCH]
        placeholders = ",".join("?" for _ in batch)
        for edge_id, source, target, file_path, line, extra_json in conn.execute(
            "SELECT id, source_qualified, target_qualified, file_path, line, extra "  # nosec B608
            f"FROM edges WHERE source_qualified IN ({placeholders}) "
            "AND kind = 'REFERENCES' AND instr(extra, ?) > 0",
            (*batch, cite_needle),
        ):
            key = (source, target, file_path)
            if key in have:
                stale_ids.append(edge_id)
                continue
            try:
                cite = json.loads(extra_json or "{}").get(DOC_CITE_KEY)
            except (AttributeError, TypeError, ValueError):
                cite = None
            have[key] = (edge_id, line, cite if isinstance(cite, str) else None)

    now = time.time()
    inserts: list[tuple[Any, ...]] = []
    updates: list[tuple[Any, ...]] = []
    for key, (line, text) in wanted.items():
        current = have.pop(key, None)
        extra = json.dumps({DOC_CITE_KEY: text})
        if current is None:
            source, target, file_path = key
            inserts.append((
                "REFERENCES", source, target, file_path, line, extra,
                1.0, "EXTRACTED", now,
            ))
        elif current[1] != line or current[2] != text:
            updates.append((line, extra, now, current[0]))
    stale_ids.extend(edge_id for edge_id, _, _ in have.values())
    stats["added"] = len(inserts)
    stats["removed"] = len(stale_ids)
    if not (inserts or updates or stale_ids):
        return stats
    # One transaction: the store autocommits, so without it each row would be
    # its own commit and sync (issue #721), and a failure would leave half
    # the links written.
    store._begin_immediate()
    try:
        if stale_ids:
            conn.executemany("DELETE FROM edges WHERE id = ?", [(i,) for i in stale_ids])
        if updates:
            conn.executemany(
                "UPDATE edges SET line = ?, extra = ?, updated_at = ? WHERE id = ?",
                updates,
            )
        if inserts:
            conn.executemany(
                "INSERT INTO edges (kind, source_qualified, target_qualified, "
                "file_path, line, extra, confidence, confidence_tier, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                inserts,
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        store._invalidate_cache()
        raise
    store._invalidate_cache()
    logger.info("Doc links: %s", stats)
    return stats


# ---------------------------------------------------------------------------
# Reading the links back
# ---------------------------------------------------------------------------


@dataclass
class CitingSection:
    """A doc section that cites one or more of the symbols asked about."""

    qualified_name: str
    heading: str
    file_path: str
    line_start: int
    line: int
    cites: list[str] = field(default_factory=list)
    cites_removed: list[str] = field(default_factory=list)


def _heading_of(extra_json: Optional[str]) -> str:
    try:
        extra = json.loads(extra_json or "{}")
    except (TypeError, ValueError):
        return ""
    heading = extra.get("docstring") if isinstance(extra, dict) else None
    return heading if isinstance(heading, str) else ""


def sections_citing(
    store: GraphStore,
    qualified_names: Iterable[str],
    *,
    skip: Iterable[str] = (),
) -> list[CitingSection]:
    """Doc sections linked to any of *qualified_names*, by file and line.

    *skip* holds section qualified names to leave out, such as the sections a
    change already edits.
    """
    targets = sorted(set(qualified_names))
    skipped = set(skip)
    found: dict[str, CitingSection] = {}
    conn = store._conn
    needle = f'"{DOC_CITE_KEY}"'
    for start in range(0, len(targets), _SQL_BATCH):
        batch = targets[start:start + _SQL_BATCH]
        placeholders = ",".join("?" for _ in batch)
        rows = conn.execute(
            "SELECT e.source_qualified, e.line, e.extra, n.file_path, "  # nosec B608
            "n.line_start, n.extra "
            "FROM edges e JOIN nodes n ON n.qualified_name = e.source_qualified "
            f"WHERE e.target_qualified IN ({placeholders}) "
            "AND e.kind = 'REFERENCES' AND instr(e.extra, ?) > 0 "
            "AND n.kind = 'DocSection'",
            (*batch, needle),
        ).fetchall()
        for source, line, edge_extra, file_path, line_start, node_extra in rows:
            if source in skipped:
                continue
            try:
                cite = json.loads(edge_extra or "{}").get(DOC_CITE_KEY)
            except (AttributeError, TypeError, ValueError):
                cite = None
            section = found.get(source)
            if section is None:
                section = found[source] = CitingSection(
                    qualified_name=source,
                    heading=_heading_of(node_extra),
                    file_path=file_path,
                    line_start=line_start or 0,
                    line=line or line_start or 0,
                )
            else:
                section.line = min(section.line, line or section.line)
            if isinstance(cite, str) and cite not in section.cites:
                section.cites.append(cite)
    return sorted(found.values(), key=lambda s: (s.file_path, s.line_start))


def sections_citing_removed(
    store: GraphStore,
    removed: Sequence[tuple[str, str]],
    *,
    skip: Iterable[str] = (),
) -> list[CitingSection]:
    """Doc sections that still cite a symbol that is gone from the graph.

    *removed* holds ``(qualified_name, name)`` pairs. Their links went with
    them, so the sections are found by what they cite: a cite whose path ends
    the removed symbol's, and which names no symbol that is still there.
    """
    by_name: dict[str, list[str]] = {}
    for qualified_name, name in removed:
        if name:
            by_name.setdefault(name, []).append(qualified_name)
    if not by_name:
        return []
    skipped = set(skip)
    conn = store._conn
    names = sorted(by_name)
    cites: list[tuple[str, str, int, str, str, int, tuple[str, ...]]] = []
    for start in range(0, len(names), 50):
        batch = names[start:start + 50]
        condition = " OR ".join("instr(extra, ?) > 0" for _ in batch)
        # The name as it is spelled inside the stored JSON (non-ASCII escaped).
        needles = [json.dumps(name)[1:-1] for name in batch]
        rows = conn.execute(
            "SELECT qualified_name, file_path, line_start, extra FROM nodes "  # nosec B608
            f"WHERE {DOC_SECTION_SQL} AND ({condition})",
            needles,
        ).fetchall()
        for source, file_path, line_start, extra_json in rows:
            if source in skipped:
                continue
            # A section that names several batches' names is read once.
            skipped.add(source)
            for text, line in _section_cites(extra_json):
                parts = cite_parts(text)
                if parts and parts[-1] in by_name:
                    cites.append(
                        (source, file_path, line_start or 0, extra_json, text, line, parts),
                    )
    gone = _CiteIndex(by_name, (parts for *_, parts in cites))
    candidates = [cite for cite in cites if gone.ending(cite[-1])]
    if not candidates:
        return []
    cited = [parts for *_, parts in candidates]
    live = _CiteIndex(_code_symbols_named(conn, (parts[-1] for parts in cited)), cited)
    found: dict[str, CitingSection] = {}
    for source, file_path, line_start, extra_json, text, line, parts in candidates:
        if live.resolve(parts):
            continue  # the name still means a symbol that is there
        section = found.get(source)
        if section is None:
            section = found[source] = CitingSection(
                qualified_name=source,
                heading=_heading_of(extra_json),
                file_path=file_path,
                line_start=line_start,
                line=line,
            )
        else:
            section.line = min(section.line, line)
        if text not in section.cites_removed:
            section.cites_removed.append(text)
    return sorted(found.values(), key=lambda s: (s.file_path, s.line_start))
