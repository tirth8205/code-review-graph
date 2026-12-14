"""Wiki generation from community structure.

Generates markdown pages for each detected community and an index page,
providing a navigable documentation wiki for the codebase architecture.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import secrets
import sqlite3
import stat
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Any

from .communities import get_communities
from .errors import WikiPathError
from .flows import get_flows
from .graph import GraphStore, _sanitize_name

logger = logging.getLogger(__name__)

# Flags that exist on some platforms only; 0 leaves them out elsewhere.
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_O_BINARY = getattr(os, "O_BINARY", 0)
_JUNCTION_TAG = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)


def _is_link(path: Path) -> bool:
    """Whether *path* itself (not a folder above it) is a symlink or junction."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    return getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG


def wiki_dir_for(data_dir: str | Path) -> Path:
    """Return the wiki folder inside the graph data folder *data_dir*.

    The default data folder, ``<repo>/.code-review-graph``, comes with the
    checkout, so it may be a link to somewhere else. The wiki refuses one
    rather than write pages, or read them, wherever it points. A folder
    named with ``--data-dir`` or ``CRG_DATA_DIR`` is already a real path.

    Raises:
        WikiPathError: *data_dir* is a symlink or a Windows junction.
    """
    data_path = Path(data_dir)
    if _is_link(data_path):
        raise WikiPathError(
            f"{data_path} is a link, so the wiki will not use it. Make it a "
            "real folder, or set CRG_DATA_DIR to the folder you want."
        )
    return data_path / "wiki"


def _wiki_root_for_writing(wiki_dir: str | Path) -> Path:
    """Return the wiki folder as given, made if missing; refuse a link.

    The path is checked as written, not resolved, so a link in its last
    part is seen rather than followed.

    Raises:
        WikiPathError: *wiki_dir* is a symlink or a Windows junction.
    """
    wiki_path = Path(wiki_dir)
    if _is_link(wiki_path):
        raise WikiPathError(
            f"{wiki_path} is a link, so the wiki will not write into it. "
            "Remove the link and run the wiki again."
        )
    wiki_path.mkdir(parents=True, exist_ok=True)
    return wiki_path


def _wiki_root_for_reading(wiki_dir: str | Path) -> Path | None:
    """Return the wiki folder as given, or ``None`` if missing or a link."""
    wiki_path = Path(wiki_dir)
    if _is_link(wiki_path):
        logger.warning("wiki: %s is a link; not reading pages from it", wiki_path)
        return None
    return wiki_path if wiki_path.is_dir() else None


def _read_page(path: Path, root: Path) -> str | None:
    """Read *path* if it is a plain file inside *root*; otherwise ``None``.

    A link, a folder, or anything that resolves outside *root* is skipped.
    Where the platform has ``O_NOFOLLOW`` the open itself refuses a link,
    so the file cannot be swapped for one between the check and the read.
    """
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return None
        if not path.resolve().is_relative_to(root.resolve()):
            return None
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK | _O_BINARY)
        with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
            if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
                return None
            return fh.read()
    except OSError as exc:
        logger.debug("wiki: cannot read %s: %s", path, exc)
        return None


def _replace_file(path: Path, content: str) -> None:
    """Write *content* to *path* by swapping a new file into place.

    The text goes to a new file in the same folder, which ``os.replace``
    then moves onto *path*. A link already at *path* is replaced, not
    followed, so whatever it points at is never written or created. The
    new file is made with mode ``0o666`` less the umask, as ``write_text``
    would, and line endings follow the platform as they did before.
    """
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY
    fd = os.open(tmp, flags, 0o666)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _store_page(path: Path, content: str, force: bool) -> str:
    """Write one page unless it already holds *content*.

    Returns ``"generated"``, ``"updated"`` or ``"unchanged"``. Only a plain
    file is read for the comparison, so a link at *path* is always replaced.
    """
    existed = os.path.lexists(path)
    if existed and not force and _read_page(path, path.parent) == content:
        return "unchanged"
    _replace_file(path, content)
    return "updated" if existed else "generated"


def _md_cell(value: Any) -> str:
    """Render a value as one line of Markdown: a table cell or a heading.

    A ``|`` inside a table cell opens another column and a newline ends the
    row, so a node or community name carrying either corrupts the table it
    is written into (and a newline spills the tail of a heading into the
    page body). Pipes become the ``&#124;`` character reference, which
    renders as ``|`` without being read as a column separator; ``&`` is
    escaped first so the substitution stays reversible, and line breaks
    collapse to a space.
    """
    text = _sanitize_name(str(value))
    text = text.replace("&", "&amp;").replace("|", "&#124;")
    text = re.sub(r"\s*[\r\n]+\s*", " ", text)
    return text.strip() or "-"


def _md_line(value: Any) -> str:
    """Render a value as one line of Markdown text.

    Names and descriptions come from the repository, and a directory or
    symbol name may hold a line break. Collapsing it keeps the value on its
    own line, so it cannot start a heading or a line of its own on the page.
    """
    return re.sub(r"\s*[\r\n]+\s*", " ", _sanitize_name(str(value))).strip()


def _slugify(name: str) -> str:
    """Convert a community name to a safe filename slug."""
    normalized = unicodedata.normalize("NFKD", name)
    ascii_str = normalized.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_str.lower()).strip("-")
    return slug[:80] or "unnamed"


def _generate_community_page(store: GraphStore, community: dict[str, Any]) -> str:
    """Build markdown content for a single community.

    Includes: heading, overview (size, cohesion, language), members table
    (top 50), execution flows through the community, and dependencies.

    Args:
        store: The graph store.
        community: Community dict from get_communities().

    Returns:
        Markdown string for the community page.
    """
    name = community["name"]
    size = community["size"]
    cohesion = community.get("cohesion", 0.0)
    lang = community.get("dominant_language", "")
    description = community.get("description", "")

    lines: list[str] = []
    lines.append(f"# {_md_cell(name)}")
    lines.append("")

    # Overview section
    lines.append("## Overview")
    lines.append("")
    if description:
        lines.append(_md_line(description))
        lines.append("")
    lines.append(f"- **Size**: {size} nodes")
    lines.append(f"- **Cohesion**: {cohesion:.4f}")
    if lang:
        lines.append(f"- **Dominant Language**: {_md_line(lang)}")
    lines.append("")

    # Members table (top 50).
    #
    # ``community["members"]`` is display data: get_communities() runs every
    # member through _sanitize_name so the names are safe to hand to an MCP
    # client, but nodes are stored under their raw qualified name, so a
    # sanitised name is not a usable lookup key. Re-read the membership from
    # the store, which holds the spellings get_node() understands; otherwise
    # every node whose name carries a control character is silently dropped
    # from this table while the Size above still counts it.
    member_qns = community.get("members", [])
    community_id = community.get("id")
    if community_id is not None:
        lookup_qns = store.get_community_member_qns(community_id)
    else:
        lookup_qns = list(member_qns)
    lines.append("## Members")
    lines.append("")
    if member_qns:
        lines.append("| Name | Kind | File | Lines |")
        lines.append("|------|------|------|-------|")

        # Fetch node details for members (limit to 50)
        member_count = 0
        for qn in lookup_qns[:50]:
            node = store.get_node(qn)
            if node and node.kind != "File":
                lines.append(
                    f"| {_md_cell(node.name)} | {_md_cell(node.kind)} "
                    f"| {_md_cell(node.file_path)} "
                    f"| {_md_cell(f'{node.line_start}-{node.line_end}')} |"
                )
                member_count += 1

        if not member_count:
            # Remove the table headers if no members were added
            lines.pop()  # header separator
            lines.pop()  # header
            lines.append("No non-file members found.")

        if len(member_qns) > 50:
            lines.append("")
            lines.append(f"*... and {len(member_qns) - 50} more members.*")
    else:
        lines.append("No members found.")
    lines.append("")

    # Execution flows through community
    lines.append("## Execution Flows")
    lines.append("")
    member_set = set(member_qns)
    try:
        all_flows = get_flows(store, sort_by="criticality", limit=200)
        community_flows: list[dict] = []
        for flow in all_flows:
            # Check if this flow passes through any community member
            flow_qns = store.get_flow_qualified_names(flow["id"])
            if flow_qns & member_set:
                community_flows.append(flow)

        if community_flows:
            for flow in community_flows[:10]:
                flow_name = _md_line(flow.get("name", "unnamed"))
                criticality = flow.get("criticality", 0.0)
                depth = flow.get("depth", 0)
                lines.append(
                    f"- **{flow_name}** (criticality: {criticality:.2f}, depth: {depth})"
                )
            if len(community_flows) > 10:
                lines.append(f"- *... and {len(community_flows) - 10} more flows.*")
        else:
            lines.append("No execution flows pass through this community.")
    except sqlite3.OperationalError as exc:
        logger.debug("wiki: flows table unavailable: %s", exc)
        lines.append("Execution flow data not available.")
    lines.append("")

    # Dependencies (cross-community edges)
    lines.append("## Dependencies")
    lines.append("")
    try:
        outgoing_targets: Counter[str] = Counter()
        incoming_sources: Counter[str] = Counter()
        if member_qns:
            qns = list(member_qns)

            # Outgoing: source is a member
            for t in store.get_outgoing_targets(qns):
                if t not in member_set:
                    outgoing_targets[t] += 1

            # Incoming: target is a member
            for s in store.get_incoming_sources(qns):
                if s not in member_set:
                    incoming_sources[s] += 1

        if outgoing_targets:
            lines.append("### Outgoing")
            lines.append("")
            for target, count in outgoing_targets.most_common(15):
                lines.append(f"- `{_md_line(target)}` ({count} edge(s))")
            lines.append("")

        if incoming_sources:
            lines.append("### Incoming")
            lines.append("")
            for source, count in incoming_sources.most_common(15):
                lines.append(f"- `{_md_line(source)}` ({count} edge(s))")
            lines.append("")

        if not outgoing_targets and not incoming_sources:
            lines.append("No cross-community dependencies detected.")
            lines.append("")
    except sqlite3.OperationalError as exc:
        logger.debug("wiki: dependency edges unavailable: %s", exc)
        lines.append("Dependency data not available.")
        lines.append("")

    return "\n".join(lines)


def generate_wiki(
    store: GraphStore,
    wiki_dir: str | Path,
    force: bool = False,
) -> dict[str, Any]:
    """Generate a markdown wiki from the community structure.

    For each community, generates a markdown page. Also generates an
    index.md with links to all community pages.

    Each page is written to a new file that then replaces the old one, so
    a link left at a page name is swapped for a real file and whatever it
    points at is not touched.

    Args:
        store: The graph store.
        wiki_dir: Directory to write wiki pages into.
        force: If True, regenerate all pages even if content unchanged.

    Returns:
        Dict with pages_generated, pages_updated, pages_unchanged counts.

    Raises:
        WikiPathError: *wiki_dir* is a symlink or a Windows junction.
    """
    wiki_path = _wiki_root_for_writing(wiki_dir)

    communities = get_communities(store)

    counts: Counter[str] = Counter()

    page_entries: list[tuple[str, str, int]] = []  # (slug, name, size)

    # Track slugs we've already used in THIS run so two communities that
    # slugify to the same filename don't overwrite each other (#222 follow-up).
    # Previously "Data Processing" and "data processing" both became
    # "data-processing.md", causing silent data loss and inflated "updated"
    # counters (each collision was counted as an update while only one file
    # made it to disk).
    used_slugs: set[str] = set()

    for comm in communities:
        name = comm["name"]
        base_slug = _slugify(name)
        slug = base_slug
        suffix = 2
        while slug in used_slugs:
            slug = f"{base_slug}-{suffix}"
            suffix += 1
        used_slugs.add(slug)

        content = _generate_community_page(store, comm)
        counts[_store_page(wiki_path / f"{slug}.md", content, force)] += 1
        page_entries.append((slug, name, comm["size"]))

    # Generate index.md
    index_lines: list[str] = []
    index_lines.append("# Code Wiki")
    index_lines.append("")
    index_lines.append(
        "Auto-generated documentation from the code knowledge graph community structure."
    )
    index_lines.append("")
    index_lines.append(f"**Total communities**: {len(communities)}")
    index_lines.append("")
    index_lines.append("## Communities")
    index_lines.append("")
    index_lines.append("| Community | Size | Link |")
    index_lines.append("|-----------|------|------|")
    for slug, name, size in sorted(page_entries, key=lambda x: x[1]):
        index_lines.append(
            f"| {_md_cell(name)} | {size} | [{slug}.md]({slug}.md) |"
        )
    index_lines.append("")

    index_content = "\n".join(index_lines)
    counts[_store_page(wiki_path / "index.md", index_content, force)] += 1

    return {
        "pages_generated": counts["generated"],
        "pages_updated": counts["updated"],
        "pages_unchanged": counts["unchanged"],
    }


def get_wiki_page(wiki_dir: str | Path, page_name: str) -> str | None:
    """Retrieve a specific wiki page by community name.

    Looks for ``<slug>.md``, then a file named exactly *page_name*, then
    the first ``.md`` file (by name) whose stem holds the slug. Only plain
    files directly inside the wiki folder count: a link, a name that leaves
    the folder, and a wiki folder that is itself a link all give ``None``.

    Args:
        wiki_dir: Directory containing wiki pages.
        page_name: Community name (will be slugified for filename lookup).

    Returns:
        Page content as a string, or None if the page does not exist.
    """
    root = _wiki_root_for_reading(wiki_dir)
    if root is None:
        return None
    slug = _slugify(page_name)

    content = _read_page(root / f"{slug}.md", root)
    if content is not None:
        return content

    # Exact file name: one plain name in the wiki folder, never a path.
    if _is_plain_name(page_name):
        content = _read_page(root / page_name, root)
        if content is not None:
            return content

    # Partial match on the slug.
    try:
        with os.scandir(root) as entries:
            names = sorted(
                entry.name for entry in entries if entry.is_file(follow_symlinks=False)
            )
    except OSError as exc:
        logger.debug("wiki: cannot list %s: %s", root, exc)
        return None
    for name in names:
        candidate = Path(name)
        if candidate.suffix == ".md" and slug in candidate.stem:
            content = _read_page(root / name, root)
            if content is not None:
                return content

    return None


def _is_plain_name(name: str) -> bool:
    """Whether *name* is one file name, with no folder, drive or ``..``."""
    if not name or name in (".", "..") or "\x00" in name:
        return False
    if any(sep in name for sep in ("/", "\\", ":")):
        return False
    return len(Path(name).parts) == 1
