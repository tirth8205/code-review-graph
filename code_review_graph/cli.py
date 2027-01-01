"""CLI entry point for code-review-graph.

Usage:
    code-review-graph install
    code-review-graph init
    code-review-graph uninstall [--platform NAME] [--dry-run] [--yes] [--repo PATH]
    code-review-graph build [--base BASE]
    code-review-graph update [--base BASE]
    code-review-graph forget PATH [PATH ...] [--dry-run]
    code-review-graph watch
    code-review-graph status
    code-review-graph serve [--auto-watch] [--http] [--host ADDR] [--port PORT] [--multi-repo]
                            [--allow-remote] [--allow-host NAME]
    code-review-graph mcp [--auto-watch]
    code-review-graph visualize
    code-review-graph wiki
    code-review-graph detect-changes [--base BASE] [--brief] [--data-dir PATH]
    code-review-graph register <path> [--alias name]
    code-review-graph unregister <path_or_alias>
    code-review-graph repos
    code-review-graph daemon start [--foreground]
    code-review-graph daemon stop
    code-review-graph daemon restart [--foreground]
    code-review-graph daemon status
    code-review-graph daemon logs [--repo ALIAS] [--follow] [--lines N]
    code-review-graph daemon add <path> [--alias NAME]
    code-review-graph daemon remove <path_or_alias>
"""

from __future__ import annotations

import sys

# Python version check — must come before any other imports
if sys.version_info < (3, 11):
    print("code-review-graph requires Python 3.11 or higher.")
    print(f"  You are running Python {sys.version}")
    print()
    print("Install Python 3.11+: https://www.python.org/downloads/")
    sys.exit(1)

import argparse
import contextlib
import difflib
import fnmatch
import io
import json
import logging
import math
import os
import sqlite3
from functools import partial
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, TypedDict

from . import install_manifest, install_plan
from .errors import CodeReviewGraphError, is_damage_error, is_lock_error

if TYPE_CHECKING:
    from .install_gitignore import Plan as _GitignorePlan
from .neighbourhood import DEFAULT_DEPTH as NB_DEFAULT_DEPTH
from .neighbourhood import DEFAULT_MAX_NODES as NB_DEFAULT_MAX_NODES
from .stdio import configure_utf8_stdio as _configure_utf8_stdio

logger = logging.getLogger(__name__)

# Shared platform choices for install and init commands
_PLATFORM_CHOICES = [
    "codex", "claude", "claude-code", "cursor", "windsurf", "zed",
    "continue", "opencode", "mimo", "antigravity", "gemini-cli", "qwen", "kiro", "qoder",
    "copilot", "copilot-cli", "codebuddy", "hermes", "dsh", "all",
]

_GITIGNORE_HELP = (
    "Also add the files and folders this run creates, and git does not track, "
    "to a marked block in .gitignore. Off by default; uninstall removes the block"
)


class _EmbeddingRefreshKwargs(TypedDict, total=False):
    embedding_provider: str
    embedding_model: str


class _FollowSymlinksKwargs(TypedDict, total=False):
    follow_symlinks: bool


def _get_version() -> str:
    """Get the installed package version.

    Tries ``importlib.metadata`` first (canonical source from the installed
    dist-info), falling back to the package's ``__version__`` attribute if
    metadata is unavailable or corrupt. This matters for editable installs
    on filesystems where iCloud / OneDrive can leave orphan dist-info dirs
    behind that confuse importlib.metadata's lookup.
    """
    try:
        v = pkg_version("code-review-graph")
        if v:
            return v
    except PackageNotFoundError as exc:
        logger.debug("Package metadata unavailable: %s", exc)
    # Fallback: read __version__ directly from the package.
    try:
        from . import __version__ as fallback_version
        if fallback_version:
            return fallback_version
    except ImportError:
        pass
    return "dev"


def _supports_color() -> bool:
    """Check if the terminal likely supports ANSI colors."""
    if os.environ.get("NO_COLOR"):
        return False
    if not hasattr(sys.stdout, "isatty"):
        return False
    return sys.stdout.isatty()


def _print_banner() -> None:
    """Print the startup banner with graph art and available commands."""
    color = _supports_color()
    version = _get_version()

    # ANSI escape codes
    c = "\033[36m" if color else ""  # cyan — graph art
    y = "\033[33m" if color else ""  # yellow — center node
    b = "\033[1m" if color else ""  # bold
    d = "\033[2m" if color else ""  # dim
    g = "\033[32m" if color else ""  # green — commands
    r = "\033[0m" if color else ""  # reset

    print(f"""
{c}  ●──●──●{r}
{c}  │╲ │ ╱│{r}       {b}code-review-graph{r}  {d}v{version}{r}
{c}  ●──{y}◆{c}──●{r}
{c}  │╱ │ ╲│{r}       {d}Structural knowledge graph for{r}
{c}  ●──●──●{r}       {d}smarter code reviews{r}

  {b}Start:{r} code-review-graph install && code-review-graph build

{_banner_commands(b, g, r)}
  {d}Run{r} {b}code-review-graph <command> --help{r} {d}for details{r}
""")


#: Every command a user types, grouped, with one short line each. The hook
#: commands (``enrich``, ``hook-update``, ``hook-status``, ``hook-sync``) are
#: left out on purpose: only the hooks ``install`` writes call them. A test
#: holds this list to the parser, so a new command cannot be left off.
_BANNER_GROUPS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("Set up", (
        ("install", "Set up the MCP server, hooks and skills for your AI tools"),
        ("init", "Same as install"),
        ("uninstall", "Remove what install added"),
        ("doctor", "Check which copies run, the graph and the hooks"),
    )),
    ("Build the graph", (
        ("build", "Parse every file into a new graph"),
        ("update", "Parse only the files that changed"),
        ("watch", "Update the graph as files change"),
        ("status", "Show graph counts"),
        ("postprocess", "Redo flows, communities and the search index"),
        ("embed", "Add vectors for search by meaning"),
        ("forget", "Drop files from the graph"),
    )),
    ("Review", (
        ("detect-changes", "Score the risk of your changes (read-only)"),
        ("impact", "Show what a change can reach"),
        ("dead-code", "Find code that nothing calls or tests"),
        ("refactor", "Preview a rename, dead code or suggestions"),
    )),
    ("Explore", (
        ("query", "Callers, callees, imports, tests and more"),
        ("search", "Find code by name or keyword"),
        ("architecture", "Show the main parts of the code"),
        ("flows", "List execution flows"),
        ("flow", "Show one execution flow"),
        ("communities", "List groups of related code"),
        ("community", "Show one group"),
        ("large-functions", "Find very long functions and classes"),
        ("visualize", "Draw the graph as an interactive page"),
        ("wiki", "Write a Markdown wiki from the graph"),
        ("context-history", "Show the saved-context log"),
    )),
    ("Serve and more", (
        ("serve", "Start the MCP server (stdio, or --http on localhost)"),
        ("mcp", "Same as serve"),
        ("daemon", "Watch many repositories in the background"),
        ("register", "Add a repository to the multi-repo list"),
        ("unregister", "Remove a repository from that list"),
        ("repos", "Show the listed repositories"),
        ("eval", "Run the benchmarks"),
    )),
)

#: Commands only the hooks ``install`` writes call. Hidden from ``--help``
#: and from the banner, and never offered as a "did you mean".
_HIDDEN_COMMANDS = frozenset({"enrich", "hook-update", "hook-status", "hook-sync"})


def _banner_commands(bold: str, green: str, reset: str) -> str:
    """Render ``_BANNER_GROUPS`` as the banner's command list."""
    width = max(len(name) for _, rows in _BANNER_GROUPS for name, _ in rows) + 2
    lines: list[str] = []
    for title, rows in _BANNER_GROUPS:
        lines.append(f"  {bold}{title}:{reset}")
        for name, text in rows:
            lines.append(f"    {green}{name}{reset}{' ' * (width - len(name))}{text}")
        lines.append("")
    return "\n".join(lines)


def _instruction_files_to_modify(
    repo_root: Path,
    target: str,
    platforms: Iterable[str] | None = None,
) -> list[tuple[str, str]]:
    """Return ``(filename, how)`` for each instruction file that ``install``
    would write or modify, given the current state of the repo and the
    selected platform target. Shown before the question about them (#173).

    A file holding a section from an older release is listed as ``update``:
    install replaces that block in place rather than leaving it stale (#314).
    ``platforms`` narrows ``"all"`` to the platforms ``install`` selected.
    """
    from .skills import (
        _CLAUDE_MD_SECTION,
        _CLAUDE_MD_SECTION_MARKER,
        _COPILOT_SECTION,
        _PLATFORM_INSTRUCTION_CUSTOM_SECTIONS,
        _PLATFORM_INSTRUCTION_FILES,
        _upgrade_managed_block,
        instruction_file_wanted,
    )

    targets: list[tuple[str, str]] = []

    def _describe(filename: str, path: Path, section: str) -> None:
        if not install_plan.exists(path):
            targets.append((filename, "new"))
            return
        content = install_plan.read_text(path, encoding="utf-8", errors="replace")
        if _CLAUDE_MD_SECTION_MARKER not in content:
            targets.append((filename, "append"))
        elif _upgrade_managed_block(content, section) is not None:
            targets.append((filename, "update"))

    if instruction_file_wanted(("claude",), target, platforms):
        _describe("CLAUDE.md", repo_root / "CLAUDE.md", _CLAUDE_MD_SECTION)

    for filename, owners in _PLATFORM_INSTRUCTION_FILES.items():
        if not instruction_file_wanted(owners, target, platforms):
            continue
        section = (
            _COPILOT_SECTION
            if filename in _PLATFORM_INSTRUCTION_CUSTOM_SECTIONS
            else _CLAUDE_MD_SECTION
        )
        _describe(filename, repo_root / filename, section)

    return targets


def _confirm_yes_no(
    prompt: str,
    default_yes: bool = True,
    *,
    cancel_on_interrupt: bool = False,
    no_terminal_hint: str = "",
) -> bool:
    """Prompt the user [Y/n] and return True for yes.

    Non-interactive environments (no TTY on stdin, e.g. an MCP wrapper
    piping the CLI) return ``default_yes`` without blocking — the
    stdio transport cannot safely read from stdin without corrupting
    the JSON-RPC stream. See: #173, #174. They say so, with
    ``no_terminal_hint`` on how to get the other answer, so an agent that
    runs the command knows a question was answered for it.

    Ctrl-C counts as "no" unless ``cancel_on_interrupt`` is set, in which case
    it is raised so the caller can stop altogether. The end of input takes the
    default like a pipe: on Windows, stdin from ``NUL`` says it is a terminal.
    """

    def take_default() -> bool:
        answer = "yes" if default_yes else "no"
        print(f"No terminal: taking the default ({answer}). {no_terminal_hint}".rstrip())
        return default_yes

    if not sys.stdin.isatty():
        return take_default()
    suffix = "[Y/n]" if default_yes else "[y/N]"
    try:
        answer = input(f"{prompt} {suffix} ").strip().lower()
    except KeyboardInterrupt:
        print()
        if cancel_on_interrupt:
            raise
        return False
    except EOFError:
        print()
        return take_default()
    if not answer:
        return default_yes
    return answer in ("y", "yes")


def _match_files_to_forget(
    stored_files: Iterable[str],
    patterns: Iterable[str],
    repo_root: Path,
) -> list[str]:
    """Resolve user-supplied paths/globs to stored graph file paths.

    The graph keys every parsed file by its absolute path. A user may name a
    file with an absolute path, a path relative to the repository root, a
    directory whose contents should all be dropped, or a glob pattern. Each
    stored file is compared against every pattern in all of those forms and the
    sorted set of matching stored paths is returned.
    """
    root = repo_root.resolve()
    stored = list(stored_files)
    matched: set[str] = set()

    for raw in patterns:
        pattern = str(raw).strip()
        if not pattern:
            continue
        expanded = Path(pattern).expanduser()
        absolute = expanded if expanded.is_absolute() else root / expanded
        absolute_str = os.path.normpath(str(absolute))
        dir_prefix = absolute_str.rstrip(os.sep) + os.sep

        for stored_path in stored:
            normalised = os.path.normpath(stored_path)
            try:
                relative = os.path.relpath(normalised, str(root))
            except ValueError:
                relative = None

            # Exact match against the absolute or the repo-relative form.
            if normalised == absolute_str:
                matched.add(stored_path)
                continue
            if relative is not None and os.path.normpath(relative) == os.path.normpath(
                pattern
            ):
                matched.add(stored_path)
                continue
            # Every file underneath a named directory.
            if normalised.startswith(dir_prefix):
                matched.add(stored_path)
                continue
            # Glob patterns, matched against both the absolute and relative form.
            if fnmatch.fnmatch(normalised, absolute_str) or (
                relative is not None and fnmatch.fnmatch(relative, pattern)
            ):
                matched.add(stored_path)

    return sorted(matched)


_STEERING_HELP = (
    "Claude Code only: add (or, with --no-steering, remove) a hook that puts graph "
    "context beside each search and read. Off unless asked for; it uses a few "
    "hundred tokens at most on each call"
)


def _say_nothing(*_args: object, **_kwargs: object) -> None:
    """Drop a progress message: a dry run shows that change as a diff instead."""


def _apply_steering_choice(
    repo_root: Path, target: str, steering: bool, *, skip_hooks: bool, dry_run: bool,
) -> None:
    """Add or remove the steering hook, as ``--steering`` or ``--no-steering`` asked.

    Called inside the install plan in both modes, so the change is planned
    with the rest and a dry run shows it as a diff.
    """
    from .skills import install_steering_hook
    from .uninstall import remove_steering_hook

    lead = "[dry-run] " if dry_run else ""
    # Checked before either way: --no-steering for another platform must not
    # touch Claude Code's settings.
    if target not in ("claude", "all"):
        print(f"{lead}Skipped the steering hook: it is only for Claude Code.")
        return
    if not steering:
        report = remove_steering_hook(repo_root)
        for skipped in report.skipped_paths:
            print(f"{lead}Could not remove the steering hook: {skipped}")
        if report.errors:
            for error in report.errors:
                print(f"{lead}Could not remove the steering hook: {error}")
        elif report.total_actions == 0:
            if not report.skipped_paths:
                print(f"{lead}No steering hook to remove.")
        elif dry_run:
            print("[dry-run] Would remove the steering hook.")
        else:
            print("Removed the steering hook.")
        return
    if skip_hooks:
        print(f"{lead}Skipped the steering hook: --no-hooks was given.")
        return
    path = install_steering_hook(repo_root)
    if path and dry_run:
        print(f"[dry-run] Would add the steering hook to {path}.")
    elif path:
        print(f"Installed the steering hook in {path}. Remove it with --no-steering.")


def _report_gitignore_block(
    repo_root: Path, plan: _GitignorePlan, *, dry_run: bool
) -> None:
    """Plan the --gitignore block and say what it does (#471).

    Called inside the install plan in both modes, so the block is worked out
    from the files the plan creates and the dry run lists exactly what a real
    install writes.
    """
    from . import install_gitignore

    result = install_gitignore.apply(repo_root, plan, dry_run=False)
    lead = "[dry-run] " if dry_run else ""
    if result.status == "written":
        if result.added:
            verb = "Would add" if dry_run else "Added"
            print(f"{lead}{verb} to .gitignore, in the code-review-graph install files block:")
            for entry in result.added:
                print(f"    /{entry}")
        else:
            verb = "Would drop" if dry_run else "Dropped"
            print(f"{lead}{verb} entries for paths that are gone from the .gitignore block.")
    elif result.status == "unchanged":
        if result.entries:
            print(f"{lead}The .gitignore block already lists every file install created.")
        else:
            print(f"{lead}No files to add to .gitignore: install created none that git shows.")
    elif result.status == "edited":
        print(
            f"{lead}Left the code-review-graph install files block in .gitignore alone: "
            "it was edited by hand."
        )
    elif result.status == "not-git":
        print(f"{lead}Skipped --gitignore: {repo_root} is not a Git work tree.")
    else:
        print(f"{lead}Could not update .gitignore: {result.detail}", file=sys.stderr)


def _handle_init(args: argparse.Namespace) -> None:
    """Set up MCP config, hooks, skills and instructions for AI coding platforms.

    Every write is planned in memory first (see ``install_plan``). ``--dry-run``
    prints the plan as diffs and writes nothing. A real install lists the files
    it will change and asks about instruction files before it writes anything,
    then writes exactly that plan (#173).
    """
    from .incremental import find_repo_root
    from .skills import inject_instruction_files, selected_platforms

    repo_root = Path(args.repo) if args.repo else find_repo_root()
    if not repo_root:
        repo_root = Path.cwd()

    dry_run = getattr(args, "dry_run", False)
    target = getattr(args, "platform", "all") or "all"
    if target == "claude-code":
        target = "claude"
    auto_yes = getattr(args, "yes", False)
    skip_instructions = getattr(args, "no_instructions", False)
    skip_hooks = getattr(args, "no_hooks", False)
    steering = getattr(args, "steering", None)
    # Worked out once: every step writes only for these platforms.
    platforms = selected_platforms(repo_root, target)

    # --gitignore (#471, off by default): note what exists before anything is
    # planned, so only files this run creates are added to .gitignore.
    gitignore_plan: _GitignorePlan | None = None
    if getattr(args, "gitignore", False):
        from . import install_gitignore

        gitignore_plan = install_gitignore.plan(
            repo_root,
            target,
            with_skills=not getattr(args, "no_skills", False),
            with_hooks=not skip_hooks,
            with_instructions=not skip_instructions,
            platforms=platforms,
        )

    # In a real install the progress messages wait until the files are
    # written, so none of them reports a change that has not happened yet.
    # A dry run prints its messages as it goes, but not the ones that only
    # say a file was written: its diffs show those.
    report = io.StringIO()
    try:
        with install_plan.planning() as plan:
            quiet = contextlib.nullcontext() if dry_run else contextlib.redirect_stdout(report)
            with quiet:
                _plan_mcp_configs(repo_root, target, dry_run, platforms)
                codex_skill_error = _plan_integrations(
                    args, repo_root, target, platforms,
                    say=_say_nothing if dry_run else print,
                )
                if steering is not None:
                    _apply_steering_choice(
                        repo_root, target, steering, skip_hooks=skip_hooks, dry_run=dry_run,
                    )

            # Instruction files are planned before the question too, so the
            # same plan is shown in both modes and an edit made while the
            # question is open is left alone, as for every other file.
            instr_targets: list[tuple[str, str]] = []
            outcomes: dict[str, str] = {}
            before_instructions = plan.checkpoint()
            if not skip_instructions:
                instr_targets = _instruction_files_to_modify(repo_root, target, platforms)
                outcomes = inject_instruction_files(
                    repo_root, target=target, platforms=platforms
                )
            instr_changes = plan.changes_since(before_instructions)

            # The --gitignore block lists what the run creates, instruction
            # files included, so it is planned last. Its messages are kept
            # apart: saying no to the question plans it again.
            gitignore_report = io.StringIO()
            if gitignore_plan is not None:
                to = sys.stdout if dry_run else gitignore_report
                with contextlib.redirect_stdout(to):
                    print()
                    _report_gitignore_block(repo_root, gitignore_plan, dry_run=dry_run)

            # The record of what install wrote is planned after every other
            # file, so it lists them all (see install_manifest).
            install_manifest.plan_record(repo_root, plan)

            if dry_run:
                _print_instruction_conflicts(outcomes)
                if codex_skill_error and target == "codex":
                    # With --platform all the error was already printed above.
                    print(f"[dry-run] {codex_skill_error}", file=sys.stderr)
                _print_dry_run(plan, repo_root)
                return

            _print_planned_files(plan, repo_root, skip=instr_changes)
            inject = False
            if instr_changes:
                # An old copy that install removes is listed too.
                named = {(repo_root / name).resolve() for name, _ in instr_targets}
                for change in instr_changes:
                    if change.path not in named:
                        shown = install_plan.display_path(change.path, repo_root)
                        how = "old file removed" if change.after is None else "old section removed"
                        instr_targets.append((shown, how))
                print()
                print("Graph instructions will be injected into:")
                for name, how in instr_targets:
                    print(f"  {name} ({how})")
                if not auto_yes and sys.stdin.isatty():
                    print("Ctrl-C now to stop; nothing has been written yet.")
                try:
                    inject = auto_yes or _confirm_yes_no(
                        "Inject graph instructions into these files?",
                        default_yes=True,
                        cancel_on_interrupt=True,
                        no_terminal_hint="Use --no-instructions to skip them.",
                    )
                except KeyboardInterrupt:
                    # Nothing has been written yet, so stopping here leaves no trace.
                    print("Install cancelled. No files were written.")
                    raise SystemExit(130) from None
            if instr_changes and not inject:
                plan.rollback(before_instructions)
                if gitignore_plan is not None:
                    # The block must not list instruction files that will not
                    # be written, so it is planned again without them.
                    gitignore_report = io.StringIO()
                    with contextlib.redirect_stdout(gitignore_report):
                        print()
                        _report_gitignore_block(repo_root, gitignore_plan, dry_run=False)
                # The rollback dropped the record too; it must not list the
                # instruction files either.
                install_manifest.plan_record(repo_root, plan)
            with contextlib.redirect_stdout(report):
                if inject:
                    for label, wording in (
                        ("created", "Injected graph instructions into"),
                        ("updated", "Updated graph instructions in"),
                    ):
                        names = [f for f, o in outcomes.items() if o == label]
                        if names:
                            print(f"{wording}: {', '.join(names)}")
                    _print_instruction_conflicts(outcomes)
                elif skip_instructions:
                    print("Skipped instruction injection (--no-instructions).")
                elif instr_changes:
                    print("Skipped instruction injection (user declined).")
                else:
                    _print_instruction_conflicts(outcomes)
            report.write(gitignore_report.getvalue())
    except Exception:
        # A step failed while planning, before any file reached the disk.
        print("Install stopped before writing any file.", file=sys.stderr)
        raise
    planned = plan.changes()
    failures = plan.apply()

    print()
    if failures:
        # The progress messages would claim files that were left alone, so
        # name only what was written.
        failed = {path for path, _ in failures}
        written = [change for change in planned if change.path not in failed]
        if written:
            print("These files were written:")
            for change in written:
                print(f"  {install_plan.display_path(change.path, repo_root)}")
        for path, reason in failures:
            print(f"Could not write {path}: {reason}", file=sys.stderr)
        raise CodeReviewGraphError(
            f"install could not write {len(failures)} file(s); see the messages above"
        )
    sys.stdout.write(report.getvalue())
    if codex_skill_error and target == "codex":
        raise CodeReviewGraphError(codex_skill_error)
    print()
    print("Next steps:")
    print("  1. code-review-graph build    # build the knowledge graph")
    print("  2. Restart your AI coding tool to pick up the new config")


def _plan_mcp_configs(
    repo_root: Path, target: str, dry_run: bool, platforms: Iterable[str] | None = None
) -> None:
    """Plan the MCP server entry for each platform and say what it does."""
    from .skills import PLATFORMS, install_platform_configs

    print("Installing MCP server config...")
    configured = install_platform_configs(
        repo_root, target=target, dry_run=dry_run, platforms=platforms
    )
    if not configured:
        print("No platforms detected.")
    elif dry_run:
        print(
            f"\n[dry-run] Would configure {len(configured)} platform(s): "
            f"{', '.join(configured)}"
        )
    else:
        print(f"\nConfigured {len(configured)} platform(s): {', '.join(configured)}")
    if target == "all" and platforms is not None:
        missing = [key for key in PLATFORMS if key not in set(platforms)]
        if missing:
            print(f"Not found here, so not set up: {', '.join(missing)}.")
            print("Add one anyway with: code-review-graph install --platform NAME")


def _plan_integrations(
    args: argparse.Namespace,
    repo_root: Path,
    target: str,
    platforms: Iterable[str] | None = None,
    *,
    say: Callable[[str], None],
) -> str | None:
    """Plan the .gitignore entry, skills and hooks. Return a Codex skill error, if any.

    Platform-native skills and hooks are installed by default where supported
    so the graph tools are used proactively; ``--no-skills`` and ``--no-hooks``
    opt out. The legacy ``--skills``/``--hooks``/``--all`` flags are still
    accepted and do nothing. ``say`` prints a message that only reports a
    write; a warning is printed in both modes. Skills and hooks are written
    only for ``platforms``, by default :func:`skills.selected_platforms`.
    """
    from .incremental import ensure_repo_gitignore_excludes_crg
    from .skills import (
        _git_hooks_dir,
        generate_skills,
        install_codebuddy_hooks,
        install_codebuddy_skills,
        install_codex_hooks,
        install_codex_skill,
        install_cursor_hooks,
        install_gemini_cli_hooks,
        install_gemini_cli_skills,
        install_git_hook,
        install_git_sync_hooks,
        install_hermes_skills,
        install_hooks,
        install_opencode_plugin,
        install_qoder_skills,
        selected_platforms,
    )

    def shown(path: Path) -> str:
        return install_plan.display_path(path, repo_root)

    chosen = frozenset(
        selected_platforms(repo_root, target) if platforms is None else platforms
    )
    gitignore_state = ensure_repo_gitignore_excludes_crg(repo_root)
    if gitignore_state == "created":
        say("Created .gitignore and added .code-review-graph/.")
    elif gitignore_state == "updated":
        say("Updated .gitignore with .code-review-graph/.")
    else:
        say(".gitignore already contains .code-review-graph/.")

    skip_skills = getattr(args, "no_skills", False)
    skip_hooks = getattr(args, "no_hooks", False)
    codex_skill_error: str | None = None
    if not skip_skills:
        if "codex" in chosen:
            try:
                codex_skill_dir = install_codex_skill()
            except OSError as exc:
                codex_skill_dir = None
                codex_skill_error = f"Could not install Codex skill: {exc}"
            if codex_skill_dir is None:
                codex_skill_error = codex_skill_error or (
                    "Codex skill installation refused existing files; check the warning above"
                )
                if target == "all":
                    print(codex_skill_error, file=sys.stderr)
            else:
                say(f"Installed Codex skill in {shown(codex_skill_dir)}")

        if "claude" in chosen:
            skills_dir = generate_skills(repo_root)
            say(f"Generated Claude Code skills in {shown(skills_dir)}")

        # Gemini CLI skills are workspace-scoped under .gemini/.
        if "gemini-cli" in chosen:
            gemini_skills_dir = install_gemini_cli_skills(repo_root)
            say(f"Installed Gemini CLI skills in {shown(gemini_skills_dir)}")

        # CodeBuddy discovers project skills under .codebuddy/skills/.
        if "codebuddy" in chosen:
            codebuddy_skills_dir = install_codebuddy_skills(repo_root)
            say(f"Installed CodeBuddy skills in {shown(codebuddy_skills_dir)}")

        # Hermes Agent discovers skills under <HERMES_HOME>/skills/.
        if "hermes" in chosen:
            hermes_skills_dir = install_hermes_skills(repo_root)
            say(f"Installed Hermes Agent skills in {shown(hermes_skills_dir)}")

        # Qoder skills live in the project's .qoder/skills/.
        if "qoder" in chosen:
            qoder_skills_dir = install_qoder_skills(repo_root)
            if qoder_skills_dir:
                say(f"Installed Qoder skills in {shown(qoder_skills_dir)}")

    if not skip_hooks and "codebuddy" in chosen:
        try:
            codebuddy_settings = install_codebuddy_hooks(repo_root)
            if codebuddy_settings:
                say(f"Installed CodeBuddy hooks in {shown(codebuddy_settings)}")
        except Exception as exc:
            logger.warning("Could not install CodeBuddy hooks: %s", exc)
    if not skip_hooks and "codex" in chosen:
        hooks_path = install_codex_hooks(repo_root)
        if hooks_path:
            say(f"Installed Codex hooks in {shown(hooks_path)}")
    if not skip_hooks:
        for plat in ("claude", "qoder"):
            if plat not in chosen:
                continue
            settings_path = install_hooks(repo_root, platform=plat)
            if settings_path:
                say(f"Installed hooks in {shown(settings_path)}")
    # The git hooks keep the graph fresh for every tool, so they are written
    # once, and only when git has a hooks folder for this repository (the
    # lookup warns once when it has none).
    if (
        not skip_hooks
        and target in ("all", "claude", "qoder", "codex")
        and _git_hooks_dir(repo_root) is not None
    ):
        git_hook = install_git_hook(repo_root)
        if git_hook:
            say(f"Installed git pre-commit hook in {shown(git_hook)}")
        for sync_hook in install_git_sync_hooks(repo_root):
            say(f"Installed git {sync_hook.name} hook in {shown(sync_hook)}")

    # Cursor hooks are user-level, written like the MCP entry.
    if not skip_hooks and "cursor" in chosen:
        try:
            hooks_path = install_cursor_hooks()
            if hooks_path:
                say(f"Installed Cursor hooks in {shown(hooks_path)}")
        except Exception as exc:
            logger.warning("Could not install Cursor hooks: %s", exc)

    if not skip_hooks and "gemini-cli" in chosen:
        try:
            gemini_settings = install_gemini_cli_hooks(repo_root)
            if gemini_settings:
                say(f"Installed Gemini CLI hooks in {shown(gemini_settings)}")
        except Exception as exc:
            logger.warning("Could not install Gemini CLI hooks: %s", exc)

    # The OpenCode plugin is user-level, written like the MCP entry.
    if not skip_hooks and "opencode" in chosen:
        try:
            plugin_path = install_opencode_plugin()
            say(f"Installed OpenCode plugin in {shown(plugin_path)}")
        except Exception as exc:
            logger.warning("Could not install OpenCode plugin: %s", exc)
    return codex_skill_error


def _print_instruction_conflicts(outcomes: dict[str, str]) -> None:
    """Name each file whose graph block was edited by hand, so left alone (#314)."""
    stale = [f for f, o in outcomes.items() if o == "conflict"]
    if stale:
        print(
            "Left edited graph instructions alone in: "
            f"{', '.join(stale)}. Delete the section between "
            "<!-- code-review-graph MCP tools --> and its closing marker "
            "and reinstall to pick up the current text."
        )


def _print_planned_files(
    plan: install_plan.Plan,
    repo_root: Path,
    skip: Iterable[install_plan.FileChange] = (),
) -> None:
    """List each file a real install is about to write, before it writes any.

    ``skip`` holds the instruction changes, listed apart because they wait on
    the question.
    """

    skipped = {change.path for change in skip}
    changes = [change for change in plan.changes() if change.path not in skipped]
    print()
    if not changes:
        print("No config, hook or skill files need changing.")
        return
    print("Install will change these files:")
    for change in changes:
        shown = install_plan.display_path(change.path, repo_root)
        print(f"  {shown} ({install_plan.describe(change)})")
    print("Run with --dry-run to see each change first.")


def _print_dry_run(plan: install_plan.Plan, repo_root: Path) -> None:
    """Show what each file would become, then say that nothing was written."""

    changes = plan.changes()
    print()
    if not changes:
        print("[dry-run] Every file is already up to date.")
    else:
        print(f"[dry-run] Install would change {len(changes)} file(s):")
        print()
        sys.stdout.write(install_plan.render(changes, repo_root))
    print()
    print("[dry-run] No files were modified.")


def _handle_data_dir_option(args, repo_root: Path) -> None:
    """Handle --data-dir option by updating registry if specified."""
    if hasattr(args, "data_dir") and args.data_dir:
        try:
            from .registry import Registry
            data_dir_path = Path(args.data_dir).expanduser().resolve()
            data_dir_path.mkdir(parents=True, exist_ok=True)
            Registry().set_data_dir(str(repo_root), str(data_dir_path))
            logging.info(f"Graph database will be stored at: {data_dir_path}")
        except Exception as exc:
            logging.error(f"Failed to set data directory: {exc}")
            sys.exit(1)


def _add_embedding_refresh_args(command) -> None:
    """Add explicit, provider-scoped refresh options to a CLI command."""
    command.add_argument(
        "--embedding-provider",
        choices=["local", "openai", "google", "minimax", "voyage"],
        default=None,
        help=(
            "Explicitly refresh an existing embedding index with this provider; "
            "requires --embedding-model (default: disabled)"
        ),
    )
    command.add_argument(
        "--embedding-model",
        default=None,
        help=(
            "Exact model for --embedding-provider. Cloud providers may transmit "
            "source-derived text and incur API cost"
        ),
    )


def _add_follow_symlinks_arg(command) -> None:
    """Add the opt-in for following symlinked folders inside the repo (#269)."""
    command.add_argument(
        "--follow-symlinks",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "Also index files in symlinked folders, inside or outside the "
            "repository, stored under their path inside it. Links that loop "
            "are skipped, and at most CRG_MAX_FOLLOWED_FILES files are taken. "
            "Default: off, or CRG_FOLLOW_SYMLINKS"
        ),
    )


def _follow_symlinks_kwargs(args) -> _FollowSymlinksKwargs:
    """Pass the flag on only when it was given; otherwise the env var decides."""
    value = getattr(args, "follow_symlinks", None)
    if value is None:
        return {}
    return {"follow_symlinks": bool(value)}


def _embedding_refresh_kwargs(args, parser) -> _EmbeddingRefreshKwargs:
    """Validate the all-or-nothing provider/model opt-in."""
    provider = getattr(args, "embedding_provider", None)
    model = getattr(args, "embedding_model", None)
    if bool(provider) != bool(model):
        parser.error(
            "--embedding-provider and --embedding-model must be supplied together",
        )
    if not provider:
        return {}
    assert isinstance(provider, str)
    assert isinstance(model, str)
    return {
        "embedding_provider": provider,
        "embedding_model": model,
    }


def _non_negative_int(value: str) -> int:
    """Parse a non-negative integer for bounded CLI output."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return parsed


def _non_negative_seconds(value: str) -> float:
    """Parse a finite number of seconds, zero or more."""
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number of seconds") from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be zero or more seconds")
    return parsed


def _positive_int(value: str) -> int:
    """Parse a positive integer for CLI limits."""
    parsed = _non_negative_int(value)
    if parsed == 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return parsed


def _allowed_host_arg(value: str) -> str:
    """Parse ``serve --allow-host``; a port, wildcard or path is a usage error."""
    from .http_origin_guard import normalize_allowed_host

    try:
        return normalize_allowed_host(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _detail_sections_arg(value: str) -> tuple[str, ...]:
    """Parse ``detect-changes --details``; an unknown name is a usage error."""
    from .change_details import parse_detail_sections

    try:
        return parse_detail_sections(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


_GRAPH_TOOL_COMMANDS = {
    "query",
    "impact",
    "search",
    "flows",
    "flow",
    "communities",
    "community",
    "architecture",
    "large-functions",
    "refactor",
}

#: ``query`` and ``search`` answer with hits. With ``--detail-level terse``
#: their exit code says whether there were any, so a script can branch on it
#: without reading the output. The other levels keep exit 0 once the query ran.
_HIT_COMMANDS = frozenset({"query", "search"})

#: Exit code for a terse ``query`` when the target name means more than one node.
EXIT_AMBIGUOUS = 3

#: Exit code for a terse ``query`` or ``search`` when nothing matched.
EXIT_NOT_FOUND = 4

_QUERY_DETAIL_LEVELS = ("standard", "minimal", "terse")
_QUERY_DETAIL_HELP = (
    "standard (default): full JSON; minimal: smaller JSON; terse: one "
    "'<path>:<line>  <name>' line per hit, the path from the repository root"
)
_HIT_EXIT_CODES_HELP = (
    "Exit codes with --detail-level terse: 0 hits; 1 error; 2 bad usage; 3 the "
    "query target means more than one symbol; 4 nothing matched. Other levels "
    "exit 0 once the query ran, as before."
)


_PATH_REPO_COMMANDS = frozenset({
    "context-history",
    "doctor",
    "install",
    "init",
    "uninstall",
    "build",
    "update",
    "postprocess",
    "embed",
    "watch",
    "status",
    "forget",
    "visualize",
    "wiki",
    "detect-changes",
    "dead-code",
    "serve",
    "mcp",
    *_GRAPH_TOOL_COMMANDS,
})


def _canonicalize_repo_argument(args: argparse.Namespace) -> None:
    """Canonicalize path-valued ``--repo`` arguments in place.

    Commands whose ``--repo`` value is a repository *name* rather than a path
    (eval configs and daemon log aliases) are deliberately excluded. Every
    path consumer receives the same absolute, symlink-resolved spelling before
    it opens a database or compares stored paths.
    """
    repo = getattr(args, "repo", None)
    if args.command in _PATH_REPO_COMMANDS and repo:
        args.repo = str(Path(repo).expanduser().resolve())


def _find_explicit_repo_root(start: Path) -> "Path | None":
    """Resolve an explicit --repo for graph-tool commands.

    Walks upward from ``start``, stopping at the nearest directory that
    contains a ``.code-review-graph``, ``.git``, or ``.svn`` marker. Unlike
    ``find_repo_root``, a registered subproject (``.code-review-graph``)
    counts as a boundary, so a monorepo subdirectory built with
    ``build --repo mono/module`` resolves to the module — not to the
    monorepo's top-level ``.git`` (#697).
    """
    current = start.resolve()
    if not current.is_dir():
        return None
    while True:
        if any(
            (current / marker).exists()
            for marker in (".code-review-graph", ".git", ".svn")
        ):
            return current
        if current == current.parent:
            return None
        current = current.parent


#: ``eval`` flags that only mean something with ``--real-agent``.
_REAL_AGENT_ONLY_FLAGS = (
    ("model", "--model"),
    ("max_turns", "--max-turns"),
    ("effort", "--effort"),
    ("question", "--question"),
    ("dry_run", "--dry-run"),
)


def _refuse_real_agent_only_flags(args) -> None:
    """A real-agent setting without ``--real-agent`` is a mistake: say so."""
    given = [
        flag for attr, flag in _REAL_AGENT_ONLY_FLAGS
        if getattr(args, attr, None) not in (None, False)
    ]
    if given:
        raise CodeReviewGraphError(
            f"{', '.join(given)} only works with --real-agent"
        )


def _split_names(value: str | None) -> list[str] | None:
    names = [part.strip() for part in (value or "").split(",") if part.strip()]
    return names or None


def _run_real_agent_eval(args) -> None:
    """``eval --real-agent``: the opt-in, paid real-model evaluation."""
    from .eval import real_agent

    clashing = [
        flag for attr, flag in (
            ("benchmark", "--benchmark"), ("run_all", "--all"), ("report", "--report"),
        )
        if getattr(args, attr, None)
    ]
    if clashing:
        raise CodeReviewGraphError(
            f"--real-agent runs on its own; drop {', '.join(clashing)}"
        )
    model = args.model or real_agent.DEFAULT_MODEL
    max_turns = real_agent.DEFAULT_MAX_TURNS if args.max_turns is None else args.max_turns
    real_agent.validate_settings(model, max_turns, args.effort)
    repos = _split_names(args.repo)
    question_ids = _split_names(args.question)

    questions = real_agent.select_questions(
        real_agent.load_rubric(), repos, question_ids,
    )
    print(real_agent.plan(questions, model=model, max_turns=max_turns))
    if args.dry_run:
        print("Dry run: nothing was cloned, built or sent.")
        return

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    result = real_agent.run_real_agent_eval(
        repos=repos,
        question_ids=question_ids,
        model=model,
        max_turns=max_turns,
        effort=args.effort,
        output_dir=args.output_dir,
        embed=args.embed,
        embedding_provider=args.embed_provider,
        embedding_model=args.embed_model,
    )
    agg = result["aggregate"]
    print(
        f"\nCompared {agg['compared']} of {agg['questions']} question(s): crg won "
        f"{agg['wins']}, tied {agg['ties']}, lost {agg['losses']}."
    )
    print(f"Summary: {result['summary_path']}")


def _handle_doctor(args) -> None:
    """Report on the setup, read-only; exit 1 when a check failed."""
    from .doctor import run_doctor
    from .incremental import find_project_root

    if args.repo:
        given = Path(args.repo).expanduser()
        repo_root = _find_explicit_repo_root(given) or given.resolve()
    else:
        repo_root = find_project_root()
    code = run_doctor(repo_root, as_json=args.json_output)
    if code:
        raise SystemExit(code)


def _handle_context_history(args) -> None:
    """Print the opt-in context history log as a trend (#813).

    Reads only. A repository with no log, or no data directory at all, gets
    a hint and exit 0, and nothing is created.
    """
    from datetime import datetime, time, timedelta, timezone

    from . import context_history as ch
    from .incremental import find_project_root, get_data_dir

    if args.repo:
        # Same walk as the graph-tool commands, so ``impact --repo repo/src``
        # and ``context-history --repo repo/src`` use the same log.
        given = Path(args.repo).expanduser()
        repo_root = _find_explicit_repo_root(given) or given
    else:
        repo_root = find_project_root()
    if args.data_dir:
        data_dir = Path(args.data_dir).expanduser().resolve()
    else:
        data_dir = get_data_dir(repo_root, create=False)
    since = None
    if args.days:
        # Whole UTC days, matching the rows: --days 1 is today.
        first_day = datetime.now(timezone.utc).date() - timedelta(days=args.days - 1)
        since = datetime.combine(first_day, time(), tzinfo=timezone.utc)
    entries, skipped = ch.read_history(data_dir, since=since)
    recording = ch.history_enabled()
    rows = ch.summarise(entries, by=args.by)
    totals = ch.total(entries)
    log_path = data_dir / ch.HISTORY_FILE

    if args.json_output:
        print(json.dumps({
            "log": str(log_path),
            "recording": recording,
            "by": args.by,
            "days": args.days,
            "rows": rows,
            "total": totals,
            "skipped_lines": skipped,
        }, indent=2))
        return

    window = f"last {args.days} day(s)" if args.days else "whole log"
    if not entries:
        if recording:
            print(f"No context history ({window}) in {log_path}.")
        else:
            print(f"No context history ({window}). Recording is off.")
            print(
                f"Set {ch.HISTORY_ENV}=1 where the MCP server or the CLI runs, and "
                f"each call that reports context savings adds one line to {log_path}."
            )
            print("The log stays on this machine and holds only token counts and tool names.")
        if skipped:
            print(f"Skipped {skipped} line(s) that could not be read.")
        return

    print(
        f"Context history ({window}): {totals['calls']:,} call(s). "
        "Token counts are estimates (about 4 characters per token)."
    )
    print(f"Log: {log_path}")
    print()
    print(ch.format_table(rows, totals, by=args.by))
    if skipped:
        print(f"\nSkipped {skipped} line(s) that could not be read.")
    if not recording:
        print(f"\nRecording is off. Set {ch.HISTORY_ENV}=1 to add new calls.")


def _answer_exit_code(result: dict) -> int:
    """The exit code for a terse ``query`` or ``search`` answer.

    0 for hits, 3 for a target that means more than one node, 4 when
    nothing matched, and 1 for an answer that is an error.
    """
    status = result.get("status")
    if status == "ambiguous":
        return EXIT_AMBIGUOUS
    if status == "not_found":
        return EXIT_NOT_FOUND
    if status == "error":
        return 1
    if result.get("skipped") is True:
        # callers_of on a common builtin such as ``map`` searched nothing, so
        # it must not say nothing matched; the note on stderr says why.
        return 0
    if result.get("search_incomplete") is True:
        # path_to stopped at its visit limit, so a route may still exist: that
        # is not "nothing matched". The note on stderr says so.
        return 0
    if result.get("pattern") == "path_to" and result.get("target") == result.get("to"):
        # A node reaches itself in no hops: an answer, not a miss.
        return 0
    count = result.get("result_count")
    if status == "ok" and isinstance(count, int) and not isinstance(count, bool) and count == 0:
        return EXIT_NOT_FOUND
    return 0


def _print_terse_answer(result: dict) -> None:
    """Print a terse answer: one row per line on stdout, notes on stderr.

    stdout holds only rows, so it can be read line by line. For an ambiguous
    target the rows are the nodes it could mean.
    """
    status = result.get("status")
    if status == "error":
        message = result.get("error") or result.get("summary") or "the query failed"
        print(f"Error: {message}", file=sys.stderr)
        return
    for key in ("summary", "confidence"):
        note = result.get(key)
        if isinstance(note, str) and note:
            print(note, file=sys.stderr)
    sys.stderr.flush()
    rows = result.get("candidates" if status == "ambiguous" else "results") or []
    for row in rows:
        if isinstance(row, str):
            print(row)


def _run_graph_tool_command(args, repo_root: Path) -> None:
    """Run one graph-tool CLI wrapper and emit its answer.

    Every command prints exactly one JSON value, except ``query`` and
    ``search`` with ``--detail-level terse``, which print one row per line
    and exit with :func:`_answer_exit_code`.
    """
    from . import tools

    root = str(repo_root)
    detail = getattr(args, "detail_level", None) if args.command in _HIT_COMMANDS else None
    sid = getattr(args, "snapshot", None)
    if args.command == "query":
        result = tools.query_graph(
            pattern=args.pattern,
            target=args.target,
            repo_root=root,
            **({"snapshot_id": sid} if sid is not None else {}),
            **({"to": args.to} if args.to else {}),
            **({"detail_level": detail} if detail else {}),
            **({"depth": args.depth} if args.depth is not None else {}),
        )
    elif args.command == "impact":
        result = tools.get_impact_radius(
            changed_files=args.files,
            max_depth=args.depth,
            max_results=args.max_results,
            repo_root=root,
            base=args.base,
            detail_level=args.detail_level,
            max_files=args.max_files,
            **({"targets": args.targets} if args.targets else {}),
        )
    elif args.command == "search":
        result = tools.semantic_search_nodes(
            query=args.query,
            kind=args.kind,
            limit=args.limit,
            repo_root=root,
            **({"snapshot_id": sid} if sid is not None else {}),
            **({"include_source": True} if getattr(args, "include_source", False) else {}),
            **({"detail_level": detail} if detail else {}),
        )
    elif args.command == "flows":
        result = tools.list_flows(
            repo_root=root,
            sort_by=args.sort,
            limit=args.limit,
            kind=args.kind,
        )
    elif args.command == "flow":
        result = tools.get_flow(
            flow_id=args.id,
            flow_name=args.name,
            include_source=args.source,
            repo_root=root,
        )
    elif args.command == "communities":
        result = tools.list_communities_func(
            repo_root=root,
            sort_by=args.sort,
            min_size=args.min_size,
        )
    elif args.command == "community":
        result = tools.get_community_func(
            community_name=args.name,
            community_id=args.id,
            include_members=args.members,
            repo_root=root,
        )
    elif args.command == "architecture":
        result = tools.get_architecture_overview_func(
            repo_root=root,
            detail_level=args.detail_level,
        )
    elif args.command == "large-functions":
        result = tools.find_large_functions(
            min_lines=args.min_lines,
            kind=args.kind,
            file_path_pattern=args.path,
            limit=args.limit,
            repo_root=root,
        )
    else:
        result = tools.refactor_func(
            mode=args.mode,
            old_name=args.old_name,
            new_name=args.new_name,
            kind=args.kind,
            file_pattern=args.path,
            repo_root=root,
        )
    if detail != "terse":
        # The JSON levels keep their exit code: 0 once the query ran.
        print(json.dumps(result, indent=2, default=str))
        return
    _print_terse_answer(result)
    code = _answer_exit_code(result)
    if code:
        sys.stdout.flush()
        raise SystemExit(code)


#: Exit code for "another writer holds the lock; nothing was done".
#:
#: ``EX_TEMPFAIL`` from sysexits.h rather than 1: the condition is temporary
#: and expected, so a hook or script can tell it apart from a real failure
#: (bad config, corrupt database) without parsing the message, while still
#: seeing a non-zero status the way the SQLite busy timeout used to report it.
EXIT_TEMPFAIL = getattr(os, "EX_TEMPFAIL", 75)


def _exit_if_contended(result: dict) -> None:
    """Stop when another writer already owns this repository's graph.

    The process holding the lock is writing the same graph, so this invocation
    has nothing left to do. ``EXIT_TEMPFAIL`` says so precisely: non-zero, so a
    caller cannot mistake a skip for success, but distinct from the exit code
    of an actual failure.
    """
    if result.get("status") != "contended":
        return
    print(f"Skipped: {result.get('summary', 'another write is running')}", file=sys.stderr)
    sys.exit(EXIT_TEMPFAIL)


def _report_pending_passes(result: dict, quiet: bool) -> None:
    """Say when a run did extra passes for changes made while it ran.

    Those passes are for runs that stood down and left a note; one that could
    not finish leaves its notes for the next update, which is worth a warning.
    """
    passes = result.get("pending_passes")
    if passes and not quiet:
        print(f"Also ran {passes} more pass(es) for changes made during the run.")
    if result.get("pending_background") and not quiet:
        print("Started an update in the background for changes made since.")
    if result.get("pending_left"):
        print(
            "Warning: some changes made during the run are left for the next "
            "update. Run 'code-review-graph update' to add them now.",
            file=sys.stderr,
        )


def _warn_failed_files(result: dict) -> None:
    """Report files that failed to parse; their previous graph rows are kept."""
    failed = result.get("errors") or []
    if not failed:
        return
    names = ", ".join(str(item.get("file", "?")) for item in failed[:5])
    extra = f" (+{len(failed) - 5} more)" if len(failed) > 5 else ""
    print(
        f"Warning: {len(failed)} file(s) failed to parse and were not updated: "
        f"{names}{extra}",
        file=sys.stderr,
    )


def _print_build_summary(result: dict) -> None:
    """Print the short summary a build or update ends with, if it has one.

    Files no parser reads, the slowest files with the line that skips each,
    and a note when the repository is too small for the graph to help much.
    See :mod:`code_review_graph.build_summary`.
    """
    from .build_summary import render_lines

    for line in render_lines(result.get("build_summary")):
        print(line)


def _open_graph_store(db_path: Path, command: str):
    """Open a store; CLI builds request recovery inside their write lock."""
    from .tools._common import _open_graph_store as open_store

    return open_store(db_path, command)


def _require_repo_folder(repo_root: Path) -> None:
    """Stop with one line when ``--repo`` names no folder.

    The write commands used to make the folder, so a typed path left an
    empty one behind; stopping is the safer answer.
    """
    if not repo_root.is_dir():
        raise CodeReviewGraphError(
            f"--repo is not a folder: {repo_root}. Check the path and try again."
        )


def _ensure_project_marker(repo_root: Path) -> None:
    """Let a plain directory pass tool validation, without opening graph.db.

    ``build``, ``update`` and ``postprocess`` all accept one, and each now
    reaches the tools before anything has created the data directory.
    """
    if repo_root.is_dir() and not any(
        (repo_root / marker).exists() for marker in (".git", ".svn", ".code-review-graph")
    ):
        from .incremental import _create_data_dir
        _create_data_dir(repo_root / ".code-review-graph")


def _enrich_kwargs(args) -> dict:
    """``--enrich`` asks for Jedi; without it the env var decides (see full_build)."""
    return {"enrich": True} if getattr(args, "enrich", False) else {}


#: Printed after a build that stored something, so a new user knows what to
#: try next instead of stopping at a line of counts.
_BUILD_NEXT_STEP = (
    "Next: code-review-graph detect-changes --brief, "
    'or ask your assistant "Review my changes".'
)


def _run_snapshot_command(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    from .incremental import find_project_root
    from .snapshot_store import build_snapshot, snapshot_status
    from .tools._common import _validate_repo_root, trusted_repo_root

    if args.command == "build" and (
        args.follow_symlinks or args.enrich or args.skip_postprocess or args.wait
        or args.embedding_provider is not None or args.embedding_model is not None
    ):
        parser.error("--ref supports --skip-flows but not link following, enrichment, "
                     "embeddings, --skip-postprocess or --wait")
    try:
        root = Path(args.repo) if args.repo else find_project_root()
        if args.repo and args.command != "build":
            root = _find_explicit_repo_root(root) or root
        with trusted_repo_root(root):
            root = _validate_repo_root(root)
            if args.command in _HIT_COMMANDS:
                _run_graph_tool_command(args, root)
                return
            if args.command == "build":
                scope = args.submodule or args.submodules or "none"
                level = "minimal" if args.skip_flows else "full"
                result = build_snapshot(root, args.ref, scope, level)
            else:
                result = snapshot_status(root, args.snapshot)
        if not args.quiet:
            print(json.dumps(result))
    except (CodeReviewGraphError, OSError, ValueError, sqlite3.Error) as exc:
        notes = getattr(exc, "__notes__", ())
        if isinstance(exc, CodeReviewGraphError) and not notes:
            raise
        reason = "; ".join((str(exc), *notes))
        raise CodeReviewGraphError(f"Cannot use Git snapshot: {reason}") from exc


def _handle_build_update(args, repo_root: Path, embedding_refresh_kwargs) -> None:
    """Run writers before the generic CLI store initialization."""
    from .incremental import assert_graph_serves_root, get_db_path

    _ensure_project_marker(repo_root)
    if args.command == "build":
        pp = (
            "none"
            if getattr(args, "skip_postprocess", False)
            else ("minimal" if getattr(args, "skip_flows", False) else "full")
        )
        from .tools.build import build_or_update_graph

        previous_disable = logging.root.manager.disable
        if args.quiet:
            logging.disable(logging.INFO)
        try:
            result = build_or_update_graph(
                full_rebuild=True,
                recover_corrupt=True,
                repo_root=str(repo_root),
                postprocess=pp,
                wait_for_lock=getattr(args, "wait", False),
                **_enrich_kwargs(args),
                **embedding_refresh_kwargs,
                **_follow_symlinks_kwargs(args),
            )
        finally:
            logging.disable(previous_disable)
        _exit_if_contended(result)
        parsed = result.get("files_parsed", 0)
        nodes = result.get("total_nodes", 0)
        edges = result.get("total_edges", 0)
        if not args.quiet:
            print(
                f"Full build: {parsed} files, {nodes} nodes, {edges} edges "
                f"(postprocess={pp})"
            )
            if result.get("errors"):
                print(f"Errors: {len(result['errors'])}")
            _print_build_summary(result)
            if parsed == 0 and not result.get("errors"):
                # An empty graph is a working build of the wrong folder far
                # more often than a project with nothing in it.
                sys.stdout.flush()
                print(
                    f"Warning: no source files found under {repo_root}. "
                    "Is this the project root?",
                    file=sys.stderr,
                )
            elif parsed:
                print(_BUILD_NEXT_STEP)
        _report_pending_passes(result, args.quiet)

    elif args.command == "update":
        pp = (
            "none"
            if getattr(args, "skip_postprocess", False)
            else ("minimal" if getattr(args, "skip_flows", False) else "full")
        )
        from .tools.build import build_or_update_graph

        previous_disable = logging.root.manager.disable
        if args.quiet:
            logging.disable(logging.INFO)
        try:
            result = build_or_update_graph(
                full_rebuild=False,
                repo_root=str(repo_root),
                base=args.base,
                postprocess=pp,
                wait_for_lock=getattr(args, "wait", False),
                **_enrich_kwargs(args),
                **embedding_refresh_kwargs,
                **_follow_symlinks_kwargs(args),
            )
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        finally:
            logging.disable(previous_disable)
        _exit_if_contended(result)
        if result.get("status") == "error":
            print(f"Error: {result.get('summary', 'update failed')}", file=sys.stderr)
            sys.exit(1)
        nodes = result.get("total_nodes", 0)
        edges = result.get("total_edges", 0)
        if not args.quiet:
            if result.get("build_type") == "full":
                # No usable incremental base (fresh/legacy graph, or the
                # last-synced commit was lost to a rewrite/shallow clone),
                # so the update fell back to a full rebuild. Or the parser
                # changed since the last full build, so every file was re-read.
                parsed = result.get("files_parsed", 0)
                why = (
                    "the parser changed since the last full build"
                    if result.get("recovery_reason") == "parser_changed"
                    else "no usable incremental base"
                )
                print(
                    f"Full rebuild ({why}): "
                    f"{parsed} files, {nodes} nodes, {edges} edges"
                    f" (postprocess={pp})"
                )
            else:
                updated = result.get("files_updated", 0)
                print(
                    f"Incremental: {updated} files updated, "
                    f"{nodes} nodes, {edges} edges"
                    f" (postprocess={pp})"
                )
            _print_build_summary(result)
        _warn_failed_files(result)
        _report_pending_passes(result, args.quiet)

        # --brief: append a one-line change-impact summary with the same
        # estimated context-savings approximation that detect-changes uses.
        # Same baseline (changed files vs analysis response), so the two
        # commands are directly comparable.
        if getattr(args, "brief", False) and not args.quiet:
            from .changes import analyze_changes
            from .context_history import CallInfo
            from .context_savings import attach_context_savings, estimate_file_tokens
            from .incremental import discover_review_changes

            # Reuse the base the update actually resolved to (args.base is
            # None by default now, which get_changed_files cannot accept),
            # then apply the same merge-base rule as detect-changes so a
            # branch ref scopes the summary to this branch's own commits.
            changed, brief_base = discover_review_changes(
                repo_root, result.get("base_resolved") or "HEAD~1"
            )
            if changed:
                from .locking import WriteLock

                db_path = get_db_path(repo_root, read_only=True)
                brief_lock = WriteLock(db_path)
                if not brief_lock.acquire(blocking=True):
                    from .tools.build import _write_skipped_response
                    _exit_if_contended(_write_skipped_response(db_path, brief_lock.holder_pid()))
                store = None
                try:
                    store = _open_graph_store(db_path, "update")
                    assert_graph_serves_root(repo_root, store)
                    impact = analyze_changes(
                        store,
                        changed,
                        repo_root=str(repo_root),
                        base=brief_base,
                    )
                    original_tokens = estimate_file_tokens(repo_root, changed)
                    attach_context_savings(
                        impact,
                        original_tokens=original_tokens,
                        call=CallInfo(
                            data_dir=store.db_path.parent,
                            tool="update --brief",
                            files=len(changed),
                        ),
                    )
                    summary = impact.get("summary", "")
                    if summary:
                        print(summary)
                    _print_savings_panel(args, repo_root, changed, impact, original_tokens)
                finally:
                    try:
                        if store is not None:
                            store.close()
                    finally:
                        brief_lock.release()
                from .tools.build import run_pending_updates

                run_pending_updates(repo_root, db_path)


def _print_savings_panel(
    args, repo_root: Path, changed: list[str], response: dict, original_tokens: int
) -> None:
    """Print the Token Savings panel of a ``--brief`` review.

    With no changed function the response is almost empty, so the panel would
    claim nearly all of it saved for telling the reader nothing. One plain
    line says why there is no panel instead.
    """
    from .context_savings import format_context_savings_panel, verify_with_tiktoken

    if not response.get("changed_functions"):
        print("Token Savings: none to show, as no functions changed.")
        return
    verified = None
    if getattr(args, "verify", False):
        verified = verify_with_tiktoken(repo_root, changed, response)
        if verified is None:
            print("Note: --verify requires tiktoken. Install with `pip install tiktoken`.")
    panel = format_context_savings_panel(
        response.get("context_savings"),
        original_tokens=original_tokens,
        response=response,
        verified=verified,
    )
    if panel:
        print(panel)


def _handle_forget(args, repo_root: Path, db_path: Path, *, legacy: bool = False) -> None:
    """Drop files from the graph. A real run holds the write lock throughout.

    Another writer does not cover this work, so standing down says nothing was
    forgotten. A dry run takes no lock, so it opens the graph read-only: a
    writable open would upgrade an older schema. *legacy* means the graph is
    still the old top-level ``.code-review-graph.db``; a real run moves it into
    *db_path* only once it holds the lock, and a dry run reads it where it is.
    """
    from .incremental import _prepare_db_path, assert_graph_serves_root

    lock = None
    if not args.dry_run:
        from .tools.build import _lock_or_skip

        lock, contended = _lock_or_skip(
            db_path, args.wait, outcome="nothing was forgotten",
        )
        if contended is not None:
            _exit_if_contended(contended)
    store = None
    try:
        if args.dry_run:
            from .graph import GraphStore

            store = GraphStore(
                repo_root / ".code-review-graph.db" if legacy else db_path,
                read_only=True,
            )
        else:
            if legacy:
                _prepare_db_path(repo_root, db_path)
            store = _open_graph_store(db_path, args.command)
        assert_graph_serves_root(repo_root, store)
        stored_files = store.get_all_files()
        targets = _match_files_to_forget(stored_files, args.paths, repo_root)
        if not targets:
            print("No parsed files matched the given path(s).")
            print(f"The graph currently tracks {len(stored_files)} file(s).")
            return
        print(
            "[dry-run] Would forget these files:"
            if args.dry_run
            else "Forgetting these files:"
        )
        for file_path in targets:
            try:
                display = os.path.relpath(file_path, str(repo_root))
            except ValueError:
                display = file_path
            print(f"  {display}")
        if args.dry_run:
            print(
                f"\n[dry-run] {len(targets)} file(s) would be removed "
                "from the graph. No changes made."
            )
            return

        from .forget import forget_files

        summary = forget_files(store, repo_root, targets)
        reparsed = summary.get("reparsed", [])
        if reparsed:
            print(
                f"  re-resolved {len(reparsed)} referring file(s) "
                "so no edges dangle"
            )
        remaining = len(stored_files) - len(targets)
        print(
            f"\nForgot {len(targets)} file(s); "
            f"{remaining} file(s) remain in the graph."
        )
    finally:
        try:
            if store is not None:
                store.close()
        finally:
            if lock is not None:
                lock.release()
                # Also after an early return: an update that started
                # meanwhile stood down and left a note.
                from .tools.build import run_pending_updates

                run_pending_updates(repo_root, db_path)


def main() -> None:
    """Main CLI entry point.

    Two families of failure are reported here rather than raised, because
    both of them are things the tool understands about itself.

    Everything the tool can explain is raised as a
    :class:`~code_review_graph.errors.CodeReviewGraphError` (a corrupt or
    foreign graph, a data directory it may not write to, a VCS it could not
    run) and printed in the house style the rest of the CLI already uses:
    one ``Error: ...`` line on stderr, exit 1, no traceback to decode.

    One of those is reported here only because nothing could be done about
    it earlier: an unreadable graph reaches ``build`` as a rebuild (see
    ``_open_graph_store``) and only every other command as a line.

    A contended graph is separate, and stays separate: it is reported, not
    raised, and never described as damage. The choice is deliberate:
    ``build`` and ``update`` are run from pre-commit hooks and editor hooks
    where blocking indefinitely would look like a hang, and retrying past
    SQLite's five-second wait would only lengthen a hang whose real cause is
    another process that has not finished. Failing immediately is also the
    recoverable outcome — the VCS anchor is written only by a build that ran
    to completion, so nothing marks the half-written graph as current and the
    next run rebuilds it.

    Anything else really is a bug and keeps its traceback.
    """
    try:
        _dispatch()
    except CodeReviewGraphError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    except sqlite3.OperationalError as exc:
        if not is_lock_error(exc):
            raise
        print(
            f"Error: another process is updating this graph ({exc}).\n"
            "Nothing was written, and no freshness anchor was recorded, so the "
            "graph is unchanged.\n"
            "Wait for the other process (a watcher, a daemon, or another "
            "code-review-graph run) to finish and try again.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    except sqlite3.DatabaseError as exc:
        # The graph opened, and a page this command needed is damaged.
        if not is_damage_error(exc):
            raise
        print(
            f"Error: the graph database is damaged ({exc}). Run "
            "`code-review-graph build` to rebuild it from scratch.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None


# Subparsers that _dispatch() needs after parsing, to print a subcommand's help
# or raise a subcommand-scoped usage error. Populated by build_parser().
_SUBCOMMANDS: dict[str, argparse.ArgumentParser] = {}


def _is_seeded(args: argparse.Namespace) -> bool:
    """True when the visualize invocation asks for a neighbourhood view."""
    return bool(
        getattr(args, "seed_symbol", None)
        or getattr(args, "seed_file", None)
        or getattr(args, "seed_changed", False)
        or getattr(args, "seed_flow", None)
        or getattr(args, "path_from", None)
        or getattr(args, "path_to", None)
    )


def _check_visualize_flags(args: argparse.Namespace, fmt: str) -> None:
    """Reject visualize flag combinations that cannot mean anything.

    Every one of these used to be a silent no-op, which is the worst
    outcome: the command succeeds, the flag is ignored, and the user
    believes it took effect.
    """
    error = _SUBCOMMANDS["visualize"].error
    seeded = _is_seeded(args)
    tuning = [
        name for name in ("depth", "render_depth", "max_nodes")
        if getattr(args, name, None) is not None
    ]
    if getattr(args, "seed_changed_base", None) is not None and not getattr(
        args, "seed_changed", False
    ):
        error("--seed-changed-base requires --seed-changed")
    if fmt != "html":
        if seeded:
            error(
                f"the seed flags build an interactive page and have no "
                f"effect on --format {fmt}; drop the seed or use "
                "--format html"
            )
        if tuning:
            flag = "--" + tuning[0].replace("_", "-")
            error(f"{flag} has no effect on --format {fmt}")
        if getattr(args, "sidecar", False):
            error(f"--sidecar has no effect on --format {fmt}")
    if tuning and not seeded:
        flag = "--" + tuning[0].replace("_", "-")
        error(
            f"{flag} only applies to a seeded view; add --seed-symbol, "
            "--seed-file, --seed-changed, --seed-flow or "
            "--path-from/--path-to"
        )
    if seeded and (getattr(args, "mode", "auto") or "auto") not in (
        "auto", "full"
    ):
        error(
            f"--mode {args.mode} aggregates the graph into bubbles, which is "
            "the opposite of a seeded neighbourhood; use --mode full or drop "
            "the seed"
        )


def _print_seed_budget(report: dict) -> None:
    """Say what ``--max-nodes`` cost, so a trimmed view is never silent."""
    if not report:
        return
    dropped = report.get("seeds_dropped", 0)
    if dropped:
        kept = report.get("seeds", 0)
        requested = report.get("seeds_requested", kept + dropped)
        print(
            f"  --max-nodes {report.get('max_nodes')} kept the {kept} "
            f"best-connected of {requested} seed nodes; {dropped} seeds and "
            "every context hop were dropped"
        )
    elif report.get("truncated"):
        print(
            f"  --max-nodes {report.get('max_nodes')} trimmed the outer hops; "
            f"every seed kept, {report.get('node_count')} nodes shipped"
        )


def _describe_visualization(
    args: argparse.Namespace, vis_mode: str, depth: int
) -> str:
    """One-line description of what the generated page shows."""
    if getattr(args, "path_from", None):
        return f"path {args.path_from} -> {args.path_to}, depth {depth}"
    seeds: list[str] = []
    seeds.extend(getattr(args, "seed_symbol", None) or [])
    seeds.extend(getattr(args, "seed_file", None) or [])
    if getattr(args, "seed_changed", False):
        seeds.append("changed files")
    if getattr(args, "seed_flow", None):
        seeds.append(f"flow {args.seed_flow}")
    if seeds:
        shown = ", ".join(seeds[:3])
        if len(seeds) > 3:
            shown += f", +{len(seeds) - 3} more"
        return f"neighbourhood of {shown}, depth {depth}"
    return vis_mode


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser.

    Split out of :func:`_dispatch` so tests can assert on the flag surface
    without executing a command.
    """
    ap = argparse.ArgumentParser(
        prog="code-review-graph",
        description="Persistent incremental knowledge graph for code reviews",
        epilog="Start: code-review-graph install && code-review-graph build",
    )
    ap.add_argument("-v", "--version", action="store_true", help="Show version and exit")
    # Without a metavar argparse prints every command name, hidden ones too,
    # as one long {a,b,c,...} list in the usage line.
    sub = ap.add_subparsers(dest="command", metavar="<command>")

    # install (primary) + init (alias)
    install_cmd = sub.add_parser("install", help="Register MCP server with AI coding platforms")
    install_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    install_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Show each file install would change, as a diff, and write nothing",
    )
    install_cmd.add_argument(
        "--no-skills",
        action="store_true",
        help="Skip generating platform-native skill files",
    )
    install_cmd.add_argument(
        "--no-hooks",
        action="store_true",
        help="Skip installing platform-native hooks",
    )
    install_cmd.add_argument(
        "--steering",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=_STEERING_HELP,
    )
    install_cmd.add_argument(
        "--no-instructions",
        action="store_true",
        help="Skip injecting graph instructions into CLAUDE.md / AGENTS.md / etc.",
    )
    install_cmd.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Auto-confirm instruction injection without an interactive prompt",
    )
    install_cmd.add_argument(
        "--gitignore",
        action="store_true",
        help=_GITIGNORE_HELP,
    )
    # Legacy flags (kept for backwards compat, now no-ops since all is default)
    install_cmd.add_argument("--skills", action="store_true", help=argparse.SUPPRESS)
    install_cmd.add_argument("--hooks", action="store_true", help=argparse.SUPPRESS)
    install_cmd.add_argument(
        "--all", action="store_true", dest="install_all", help=argparse.SUPPRESS
    )
    install_cmd.add_argument(
        "--platform",
        choices=_PLATFORM_CHOICES,
        default="all",
        help="Target platform for MCP config (default: all detected)",
    )

    init_cmd = sub.add_parser("init", help="Alias for install")
    init_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    init_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Show each file install would change, as a diff, and write nothing",
    )
    init_cmd.add_argument(
        "--no-skills",
        action="store_true",
        help="Skip generating platform-native skill files",
    )
    init_cmd.add_argument(
        "--no-hooks",
        action="store_true",
        help="Skip installing platform-native hooks",
    )
    init_cmd.add_argument(
        "--steering",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=_STEERING_HELP,
    )
    init_cmd.add_argument(
        "--no-instructions",
        action="store_true",
        help="Skip injecting graph instructions into CLAUDE.md / AGENTS.md / etc.",
    )
    init_cmd.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Auto-confirm instruction injection without an interactive prompt",
    )
    init_cmd.add_argument(
        "--gitignore",
        action="store_true",
        help=_GITIGNORE_HELP,
    )
    init_cmd.add_argument("--skills", action="store_true", help=argparse.SUPPRESS)
    init_cmd.add_argument("--hooks", action="store_true", help=argparse.SUPPRESS)
    init_cmd.add_argument("--all", action="store_true", dest="install_all", help=argparse.SUPPRESS)
    init_cmd.add_argument(
        "--platform",
        choices=_PLATFORM_CHOICES,
        default="all",
        help="Target platform for MCP config (default: all detected)",
    )

    uninstall_cmd = sub.add_parser(
        "uninstall",
        help="Safely remove code-review-graph data, configs, hooks, and generated skills",
    )
    uninstall_cmd.add_argument(
        "--repo",
        default=None,
        help="Path inside a Git/SVN repository to clean (default: current directory)",
    )
    uninstall_cmd.add_argument(
        "--all-repos",
        action="store_true",
        help="Also clean every repository listed in the CRG registry",
    )
    uninstall_cmd.add_argument(
        "--keep-data",
        action="store_true",
        help="Keep graph databases while removing installed integrations",
    )
    uninstall_cmd.add_argument(
        "--keep-user-configs",
        action="store_true",
        help="Clean repositories only; do not edit files under the user home",
    )
    uninstall_cmd.add_argument(
        "--platform",
        choices=_PLATFORM_CHOICES,
        default="all",
        help="Unbind only this platform's MCP registration and keep the graph "
             "data and every other integration. Default: all (full uninstall).",
    )
    uninstall_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="Print every planned action without writing or deleting anything",
    )
    uninstall_cmd.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Apply without an interactive confirmation",
    )

    # doctor
    doctor_cmd = sub.add_parser(
        "doctor",
        help="Check which copies run, the graph and the hooks (read-only)",
        description=(
            "Check the setup without changing anything: every code-review-graph "
            "on PATH and its version, the version the MCP entries in this "
            "repository's configs run, the graph's schema and whether it is "
            "current, and which hooks are installed. Exit 0 when nothing "
            "failed, 1 when something did."
        ),
    )
    doctor_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    doctor_cmd.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output one machine-readable JSON object",
    )

    # build
    build_cmd = sub.add_parser("build", help="Full graph build (re-parse all files)")
    build_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    build_cmd.add_argument("--ref", help="Build a separate snapshot of a local Git commit")
    selection = build_cmd.add_mutually_exclusive_group()
    selection.add_argument(
        "--submodule", action="append", metavar="PATH",
        help="Include this direct submodule at its pinned commit (repeatable; needs --ref)",
    )
    selection.add_argument(
        "--submodules", nargs="?", const="direct", choices=("direct", "recursive"),
        help="Include pinned submodules (default: direct children; needs --ref)",
    )
    build_cmd.add_argument("-q", "--quiet", action="store_true", help="Suppress output")
    build_cmd.add_argument(
        "--skip-flows",
        action="store_true",
        help="Skip flow/community detection (signatures + FTS only)",
    )
    build_cmd.add_argument(
        "--skip-postprocess",
        action="store_true",
        help="Skip all post-processing (raw parse only)",
    )
    build_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )
    _add_embedding_refresh_args(build_cmd)
    _add_follow_symlinks_arg(build_cmd)
    build_cmd.add_argument(
        "--enrich",
        action="store_true",
        help="Also resolve Python method calls with Jedi (needs the "
             "'enrichment' extra; about a second more per Python file). "
             "Same as CRG_ENABLE_ENRICHMENT=1. Default: off",
    )
    build_cmd.add_argument(
        "--wait",
        action="store_true",
        help="If a build for this repository is already running, wait for it "
             "to finish instead of skipping. Default: report the overlap and "
             "exit without re-parsing the same files.",
    )

    # update
    update_cmd = sub.add_parser("update", help="Incremental update (only changed files)")
    update_cmd.add_argument(
        "--base",
        default=None,
        help="Git diff base (default: the commit the graph was last built at)",
    )
    update_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    update_cmd.add_argument("-q", "--quiet", action="store_true", help="Suppress output")
    update_cmd.add_argument(
        "--skip-flows",
        action="store_true",
        help="Skip flow/community detection (signatures + FTS only)",
    )
    update_cmd.add_argument(
        "--skip-postprocess",
        action="store_true",
        help="Skip all post-processing (raw parse only)",
    )
    update_cmd.add_argument(
        "--brief",
        action="store_true",
        help="After re-parsing changed files into the graph, also print the "
             "risk summary + Token Savings panel that 'detect-changes --brief' "
             "prints. Use this after a rebase or large change set when you "
             "want to refresh the graph AND see the impact in one command; "
             "use 'detect-changes --brief' alone when the graph is already "
             "up to date (analysis only, no re-parse).",
    )
    update_cmd.add_argument(
        "--verify",
        action="store_true",
        help="Calibrate the estimated savings against tiktoken's "
             "cl100k_base tokenizer (the GPT-4 family tokenizer). Adds a "
             "second row to the panel with the real token counts. Requires "
             "`pip install tiktoken`.",
    )
    update_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )
    _add_embedding_refresh_args(update_cmd)
    _add_follow_symlinks_arg(update_cmd)
    update_cmd.add_argument(
        "--enrich",
        action="store_true",
        help="Also resolve Python method calls with Jedi (needs the "
             "'enrichment' extra; about a second more per Python file). "
             "Same as CRG_ENABLE_ENRICHMENT=1. Default: off",
    )
    update_cmd.add_argument(
        "--wait",
        action="store_true",
        help="If a build for this repository is already running, wait for it "
             "to finish instead of skipping. Default: report the overlap and "
             "exit without re-parsing the same files.",
    )

    # postprocess
    pp_cmd = sub.add_parser(
        "postprocess",
        help="Run post-processing on existing graph (flows, communities, FTS)",
    )
    pp_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    pp_cmd.add_argument("--no-flows", action="store_true", help="Skip flow detection")
    pp_cmd.add_argument("--no-communities", action="store_true", help="Skip community detection")
    pp_cmd.add_argument("--no-fts", action="store_true", help="Skip FTS rebuild")
    pp_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )
    _add_embedding_refresh_args(pp_cmd)
    pp_cmd.add_argument(
        "--wait",
        action="store_true",
        help="If a build, update or postprocess is already running for this "
             "repository, wait for it to finish instead of skipping.",
    )

    # embed
    embed_cmd = sub.add_parser(
        "embed",
        help="Compute vector embeddings for semantic search",
    )
    embed_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    embed_cmd.add_argument(
        "--provider",
        choices=["local", "openai", "google", "minimax", "voyage"],
        default=None,
        help='Embedding provider (default: local, needs pip install '
             '"code-review-graph[embeddings]")',
    )
    embed_cmd.add_argument(
        "--model",
        default=None,
        help="Embedding model. For local: a Hugging Face ID or a folder written "
             "as ./path (default: CRG_EMBEDDING_MODEL, else all-MiniLM-L6-v2); "
             "for openai/google/minimax/voyage: provider-specific model ID.",
    )
    embed_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )
    embed_cmd.add_argument(
        "--wait",
        action="store_true",
        help="If another write to this graph is running, wait for it to finish "
             "instead of exiting without embedding.",
    )

    # watch
    watch_cmd = sub.add_parser("watch", help="Watch for changes and auto-update")
    watch_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    watch_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )
    _add_embedding_refresh_args(watch_cmd)
    _add_follow_symlinks_arg(watch_cmd)

    # status
    status_cmd = sub.add_parser("status", help="Show graph statistics")
    status_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    status_cmd.add_argument("--snapshot", metavar="ID", help="Show an immutable Git snapshot")
    status_cmd.add_argument("-q", "--quiet", action="store_true", help="Suppress output")
    status_cmd.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output one machine-readable JSON object",
    )
    status_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )

    # context-history
    history_cmd = sub.add_parser(
        "context-history",
        help="Show the opt-in context savings log as a per-day or per-tool trend",
        description=(
            "Read the local context history log and print a trend. Recording "
            "is off unless CRG_CONTEXT_HISTORY=1 is set; the log stays on this "
            "machine and holds only token counts and tool names."
        ),
    )
    history_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    history_cmd.add_argument(
        "--by",
        choices=["day", "tool"],
        default="day",
        help="Group by UTC day (default) or by tool",
    )
    history_cmd.add_argument(
        "--days",
        type=_positive_int,
        default=None,
        help="Only the last N days (default: everything in the log)",
    )
    history_cmd.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output one machine-readable JSON object",
    )
    history_cmd.add_argument(
        "--data-dir",
        default=None,
        help="Directory that holds graph.db, when it is not the default",
    )

    # forget
    forget_cmd = sub.add_parser(
        "forget",
        help="Remove already-parsed files from the graph without a full rebuild",
    )
    forget_cmd.add_argument(
        "paths",
        nargs="+",
        metavar="PATH",
        help="Files, directories, or glob patterns to drop from the graph. "
             "Paths may be absolute or relative to the repository root.",
    )
    forget_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    forget_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="List the files that would be forgotten without modifying the graph",
    )
    forget_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )
    forget_cmd.add_argument(
        "--wait",
        action="store_true",
        help="If another write to this graph is running, wait for it to finish "
             "instead of exiting without forgetting anything.",
    )

    # visualize
    vis_cmd = sub.add_parser("visualize", help="Generate an interactive HTML graph visualisation")
    vis_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    vis_cmd.add_argument(
        "--mode",
        choices=["auto", "full", "community", "file"],
        default="auto",
        help="Rendering mode: auto (default), full, community, or file",
    )
    vis_cmd.add_argument(
        "--serve",
        action="store_true",
        help=(
            "Serve the visualisation on localhost:8765 (only the page, its D3 "
            "copy and its --sidecar file)"
        ),
    )
    vis_group = vis_cmd.add_argument_group(
        "neighbourhood view",
        "Draw a neighbourhood instead of the whole repository. Seeded views "
        "carry only the nodes within --depth hops of the seed; everything "
        "else is left out of the payload, not dimmed.",
    )
    vis_group.add_argument(
        "--seed-symbol",
        action="append",
        default=None,
        metavar="SYMBOL",
        help="Seed from a symbol (qualified name, 'file.py::name', or a bare "
             "name). Repeatable.",
    )
    vis_group.add_argument(
        "--seed-file",
        action="append",
        default=None,
        metavar="PATH",
        help="Seed from a file and its symbols; glob patterns allowed. "
             "Repeatable.",
    )
    vis_group.add_argument(
        "--seed-changed",
        action="store_true",
        help="Seed from the files changed against --seed-changed-base",
    )
    vis_group.add_argument(
        "--seed-changed-base",
        default=None,
        metavar="REF",
        help="Git ref --seed-changed diffs against (default: HEAD~1)",
    )
    vis_group.add_argument(
        "--seed-flow",
        default=None,
        metavar="FLOW",
        help="Seed from an execution flow (name or id); see 'flows'",
    )
    vis_group.add_argument(
        "--path-from",
        default=None,
        metavar="SYMBOL",
        help="Start symbol of a shortest-path query",
    )
    vis_group.add_argument(
        "--path-to",
        default=None,
        metavar="SYMBOL",
        help="End symbol of a shortest-path query; the path through CALLS, "
             "IMPORTS_FROM and INHERITS is highlighted",
    )
    vis_group.add_argument(
        "--depth",
        type=int,
        default=None,
        metavar="K",
        help=f"Hops of context to include around the seed "
             f"(default: {NB_DEFAULT_DEPTH})",
    )
    vis_group.add_argument(
        "--render-depth",
        type=int,
        default=None,
        metavar="K",
        help="Hops drawn before expanding on click (default: 1)",
    )
    vis_group.add_argument(
        "--max-nodes",
        type=int,
        default=None,
        metavar="N",
        help=f"Hard cap on payload nodes. The outermost hop is trimmed "
             f"first; once the outer hops are gone the seed set is trimmed "
             f"too, so the cap always holds "
             f"(default: {NB_DEFAULT_MAX_NODES})",
    )
    vis_group.add_argument(
        "--sidecar",
        action="store_true",
        help="Write the payload to graph.data.js next to the page instead of "
             "inlining it. Off by default: the default output is one "
             "self-contained file",
    )
    vis_cmd.add_argument(
        "--format",
        choices=["html", "json", "graphml", "cypher", "obsidian", "svg"],
        default="html",
        help="Export format (default: html)",
    )
    vis_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )

    # wiki
    wiki_cmd = sub.add_parser("wiki", help="Generate markdown wiki from community structure")
    wiki_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    wiki_cmd.add_argument(
        "--force",
        action="store_true",
        help="Regenerate all pages even if content unchanged",
    )
    wiki_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory to store graph database (useful for network shares)"
    )

    # register
    register_cmd = sub.add_parser(
        "register", help="Register a repository in the multi-repo registry"
    )
    register_cmd.add_argument("path", help="Path to the repository root")
    register_cmd.add_argument("--alias", default=None, help="Short alias for the repository")

    # unregister
    unregister_cmd = sub.add_parser(
        "unregister", help="Remove a repository from the multi-repo registry"
    )
    unregister_cmd.add_argument("path_or_alias", help="Repository path or alias to remove")

    # repos
    sub.add_parser("repos", help="List registered repositories")

    # eval
    eval_cmd = sub.add_parser("eval", help="Run evaluation benchmarks")
    eval_cmd.add_argument(
        "--benchmark",
        default=None,
        help="Comma-separated benchmarks to run (token_efficiency, impact_accuracy, "
        "agent_baseline, flow_completeness, search_quality, build_performance, "
        "multi_hop_retrieval, incremental_fidelity)",
    )
    eval_cmd.add_argument("--repo", default=None, help="Comma-separated repo config names")
    eval_cmd.add_argument("--all", action="store_true", dest="run_all", help="Run all benchmarks")
    eval_cmd.add_argument("--report", action="store_true", help="Generate report from results")
    eval_cmd.add_argument("--output-dir", default=None, help="Output directory for results")
    eval_cmd.add_argument(
        "--embed",
        action="store_true",
        help=(
            "Build the vector index after each graph build. Required by the "
            "agent_baseline, search_quality and multi_hop_retrieval "
            "benchmarks: without it their natural-language questions hit "
            "FTS5 only and return zero results (default: disabled)"
        ),
    )
    eval_cmd.add_argument(
        "--embed-provider",
        choices=["local", "openai", "google", "minimax", "voyage"],
        default=None,
        help="Provider for --embed (default: local, needs pip install "
             '"code-review-graph[embeddings]")',
    )
    eval_cmd.add_argument(
        "--embed-model",
        default=None,
        help="Model for --embed (default: the provider's own default)",
    )
    eval_cmd.add_argument(
        "--real-agent",
        action="store_true",
        help=(
            "Opt in to the real-agent evaluation: ask a model the rubric's "
            "review questions with and without crg's tools. Calls a paid API: "
            "needs ANTHROPIC_API_KEY and never runs in CI. See "
            "docs/REPRODUCING.md for the cost"
        ),
    )
    eval_cmd.add_argument(
        "--model",
        default=None,
        help="Model for --real-agent (default: claude-sonnet-5-5)",
    )
    eval_cmd.add_argument(
        "--max-turns",
        type=int,
        default=None,
        help="Most model calls per question and arm, for --real-agent (default: 15)",
    )
    eval_cmd.add_argument(
        "--effort",
        choices=["low", "medium", "high", "xhigh", "max"],
        default=None,
        help="Effort level for --real-agent (default: the model's own)",
    )
    eval_cmd.add_argument(
        "--question",
        default=None,
        help="Comma-separated rubric question ids, for --real-agent (default: all)",
    )
    eval_cmd.add_argument(
        "--dry-run",
        action="store_true",
        help="With --real-agent: print what would run and the most API calls, then stop",
    )

    # detect-changes
    detect_cmd = sub.add_parser(
        "detect-changes",
        help="Analyse change impact against the existing graph (read-only). "
             "Does NOT re-parse files — for that, use 'update --brief'.",
    )
    detect_cmd.add_argument(
        "--base",
        default="HEAD~1",
        help="Git diff base (branch refs use their merge base with HEAD; default: HEAD~1)",
    )
    detect_cmd.add_argument(
        "--brief",
        action="store_true",
        help="Show the risk summary + Token Savings panel instead of the "
             "full JSON. Read-only against the existing graph.",
    )
    detect_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    detect_cmd.add_argument(
        "--data-dir",
        help="Directory containing an existing graph.db for this invocation",
    )
    detect_cmd.add_argument(
        "--churn",
        action="store_true",
        help="Add an opt-in change-frequency term to risk scores. Counts "
             "commits per file over 90 days by default; set "
             "CRG_CHURN_WINDOW_DAYS to adjust.",
    )
    detect_cmd.add_argument(
        "--verify",
        action="store_true",
        help="Calibrate the estimated savings against tiktoken's "
             "cl100k_base tokenizer (the GPT-4 family tokenizer). Adds a "
             "second row to the panel with the real token counts. Requires "
             "`pip install tiktoken`.",
    )
    detect_cmd.add_argument(
        "--details",
        type=_detail_sections_arg,
        default=(),
        metavar="SECTIONS",
        help="Add bounded graph context to the JSON under 'details': a "
             "comma-separated list of risk, communities, hubs, coupling, "
             "impact, gaps, graph, or all. Not used with --brief.",
    )

    # Hook-only commands: the hooks install writes call them with one JSON
    # object on stdin, and nobody types them. No ``help=`` keeps them out of
    # the command list in --help; ``help=argparse.SUPPRESS`` would not, as
    # argparse before 3.14 prints it as "==SUPPRESS==" for a subcommand.
    # ``description`` still explains each one under ``<command> --help``.
    sub.add_parser(
        "enrich",
        description="Hook command: add graph context to a Claude Code "
                    "PreToolUse event read from stdin.",
    )
    hook_update_cmd = sub.add_parser(
        "hook-update",
        description="Hook command: update the graph of the repository that "
                    "holds the edited file named in the event read from stdin.",
    )
    hook_update_cmd.add_argument(
        "--existing-only",
        action="store_true",
        help="Update only a graph that exists; never build a new one.",
    )
    sub.add_parser(
        "hook-status",
        description="Hook command: show graph status for the folder named in "
                    "the event read from stdin.",
    )
    hook_sync_cmd = sub.add_parser(
        "hook-sync",
        description="Hook command, for the Git post-checkout, post-merge, "
                    "post-rewrite and pre-commit hooks: update the graph in the "
                    "background at low priority, flows included, and return at "
                    "once, or after --max-wait seconds at most. One "
                    "update runs at a time and at most one more waits; the rest "
                    "are not needed. It logs to hook-sync.log in the graph's data "
                    "folder. Set CRG_HOOK_TIMEOUT to stop an update that runs "
                    "longer than that many seconds.",
    )
    hook_sync_cmd.add_argument(
        "--repo", default=None, help="Repository root (default: the Git work tree here)"
    )
    hook_sync_cmd.add_argument(
        "--foreground",
        action="store_true",
        help="Run the update here and wait for it, instead of in the background. "
             "Exits 75 when an update already waiting will do the work.",
    )
    hook_sync_cmd.add_argument(
        "--max-wait",
        type=_non_negative_seconds,
        default=None,
        metavar="SECONDS",
        help="Wait this long at most for the background update, then return "
             "and leave it running (the pre-commit hook uses this).",
    )

    # dead-code
    dead_cmd = sub.add_parser(
        "dead-code",
        help="Find functions/classes with no callers or test references",
    )
    dead_cmd.add_argument(
        "--kind",
        choices=["Function", "Class"],
        default=None,
        help="Filter by node kind",
    )
    dead_cmd.add_argument(
        "--file-pattern",
        default=None,
        help="Filter by file path substring",
    )
    dead_cmd.add_argument(
        "--limit",
        type=_non_negative_int,
        default=0,
        help="Maximum rows to print (0 = no limit)",
    )
    dead_cmd.add_argument(
        "--json",
        action="store_true",
        dest="json_output",
        help="Output a machine-readable JSON array",
    )
    dead_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    dead_cmd.add_argument(
        "--data-dir",
        default=None,
        help="External directory containing the graph database",
    )

    # Graph tool wrappers
    query_cmd = sub.add_parser(
        "query", help="Query graph relationships", epilog=_HIT_EXIT_CODES_HELP,
    )
    from .constants import QUERY_PATTERNS

    query_cmd.add_argument(
        "pattern",
        choices=list(QUERY_PATTERNS),
        metavar="pattern",
        help="One of: " + ", ".join(QUERY_PATTERNS),
    )
    query_cmd.add_argument("target", help="Node name, qualified name, or file path")
    query_cmd.add_argument(
        "--to", default=None, help="For path_to: the node or file to reach",
    )
    query_cmd.add_argument(
        "--detail-level", choices=_QUERY_DETAIL_LEVELS, default=None,
        help=_QUERY_DETAIL_HELP,
    )
    query_cmd.add_argument(
        "--depth", type=_positive_int, default=None,
        help="For callers_of and callees_of: hops to walk (default 1; more than 5 is cut to 5)",
    )
    query_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    query_cmd.add_argument("--snapshot", metavar="ID", help="Query a Git snapshot by ID")

    impact_cmd = sub.add_parser("impact", help="Analyse the blast radius of changes")
    impact_cmd.add_argument(
        "--files",
        nargs="+",
        default=None,
        help="Changed files (auto-detected when omitted)",
    )
    impact_cmd.add_argument(
        "--targets",
        nargs="+",
        default=None,
        metavar="SYMBOL",
        help="Symbols to start from, by qualified or plain name (at most 50)",
    )
    impact_cmd.add_argument("--depth", type=_non_negative_int, default=2)
    impact_cmd.add_argument("--max-results", type=_positive_int, default=500)
    impact_cmd.add_argument(
        "--detail-level", choices=["standard", "minimal", "compact"], default="standard",
        help="standard: graph records; minimal: summary; compact: ranked file paths",
    )
    impact_cmd.add_argument(
        "--max-files", type=_positive_int, default=25,
        help="Compact-mode file display limit (does not change graph traversal)",
    )
    impact_cmd.add_argument("--base", default="HEAD~1")
    impact_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    search_cmd = sub.add_parser(
        "search", help="Search graph entities", epilog=_HIT_EXIT_CODES_HELP,
    )
    search_cmd.add_argument("query", help="Search string")
    search_cmd.add_argument(
        "--kind",
        choices=[
            "File", "Class", "Function", "Type", "Test", "YamlPath", "DocSection",
            "Variable", "Output", "JsonPath",
        ],
        default=None,
    )
    search_cmd.add_argument("--limit", type=_positive_int, default=20)
    search_cmd.add_argument(
        "--detail-level", choices=_QUERY_DETAIL_LEVELS, default=None,
        help=_QUERY_DETAIL_HELP,
    )
    search_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    search_cmd.add_argument("--snapshot", metavar="ID", help="Search a Git snapshot by ID")
    search_cmd.add_argument(
        "--include-source", action="store_true", help="Include snippets in standard snapshot hits",
    )

    flows_cmd = sub.add_parser("flows", help="List stored execution flows")
    flows_cmd.add_argument(
        "--sort",
        choices=["criticality", "depth", "node_count", "file_count", "name"],
        default="criticality",
    )
    flows_cmd.add_argument("--limit", type=_positive_int, default=50)
    flows_cmd.add_argument("--kind", default=None, help="Entry-point kind filter")
    flows_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    flow_cmd = sub.add_parser("flow", help="Show one stored execution flow")
    flow_selector = flow_cmd.add_mutually_exclusive_group(required=True)
    flow_selector.add_argument("--id", type=_positive_int, default=None)
    flow_selector.add_argument("--name", default=None)
    flow_cmd.add_argument("--source", action="store_true", help="Include source snippets")
    flow_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    communities_cmd = sub.add_parser("communities", help="List graph communities")
    communities_cmd.add_argument(
        "--sort",
        choices=["size", "cohesion", "name"],
        default="size",
    )
    communities_cmd.add_argument("--min-size", type=_non_negative_int, default=0)
    communities_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    community_cmd = sub.add_parser("community", help="Show one graph community")
    community_selector = community_cmd.add_mutually_exclusive_group(required=True)
    community_selector.add_argument("--id", type=_positive_int, default=None)
    community_selector.add_argument("--name", default=None)
    community_cmd.add_argument("--members", action="store_true")
    community_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    architecture_cmd = sub.add_parser("architecture", help="Show architecture overview")
    architecture_cmd.add_argument(
        "--detail-level",
        choices=["minimal", "standard"],
        default="minimal",
    )
    architecture_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    large_cmd = sub.add_parser("large-functions", help="Find oversized graph nodes")
    large_cmd.add_argument("--min-lines", type=_positive_int, default=50)
    large_cmd.add_argument(
        "--kind",
        choices=["Function", "Class", "File", "Test"],
        default=None,
    )
    large_cmd.add_argument("--path", default=None, help="File-path substring filter")
    large_cmd.add_argument("--limit", type=_positive_int, default=50)
    large_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    refactor_cmd = sub.add_parser("refactor", help="Preview graph-backed refactors")
    refactor_cmd.add_argument("mode", choices=["rename", "dead_code", "suggest"])
    refactor_cmd.add_argument("--old-name", default=None)
    refactor_cmd.add_argument("--new-name", default=None)
    refactor_cmd.add_argument(
        "--kind",
        choices=["Function", "Class"],
        default=None,
    )
    refactor_cmd.add_argument("--path", default=None, help="File-path substring filter")
    refactor_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")

    # serve / mcp
    serve_cmd = sub.add_parser(
        "serve",
        help="Start MCP server (stdio by default, or HTTP on localhost with --http)",
    )
    serve_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    serve_cmd.add_argument(
        "--auto-watch",
        action="store_true",
        help="Start filesystem watch in a daemon thread while MCP server runs",
    )
    serve_cmd.add_argument(
        "--multi-worktree",
        action="store_true",
        help=(
            "Use one stdio MCP session with one child server per linked Git "
            "worktree; requires explicit repo_root for non-primary worktrees"
        ),
    )
    serve_cmd.add_argument(
        "--tools", default=None,
        help=(
            "Comma-separated list of tool names to expose "
            "(e.g. query_graph_tool,semantic_search_nodes_tool). "
            "Unlisted tools are removed. Falls back to CRG_TOOLS env var. "
            "When unset, all tools are available."
        ),
    )
    serve_cmd.add_argument(
        "--http",
        action="store_true",
        help="Listen for MCP over Streamable HTTP on localhost (default port 5555)",
    )
    serve_cmd.add_argument(
        "--host",
        default=None,
        metavar="ADDR",
        help=(
            "Bind address for --http (default: 127.0.0.1); an address that is not "
            "localhost needs --allow-remote"
        ),
    )
    serve_cmd.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help="Port for --http (default: 5555)",
    )
    serve_cmd.add_argument(
        "--multi-repo",
        action="store_true",
        help=(
            "Serve every registered repository from one server; "
            "each tool call must name one in repo_root"
        ),
    )
    serve_cmd.add_argument(
        "--allow-remote",
        action="store_true",
        help=(
            "With --http, allow a --host that is not localhost. Anyone who can "
            "reach the server can then run every tool; there is no login"
        ),
    )
    serve_cmd.add_argument(
        "--allow-host",
        action="append",
        type=_allowed_host_arg,
        default=None,
        metavar="NAME",
        help=(
            "With --allow-remote, also accept NAME in the Host header, such as a "
            "container service name (repeatable). IP addresses, localhost and the "
            "--host name are always accepted"
        ),
    )

    mcp_cmd = sub.add_parser("mcp", help="Alias for serve")
    mcp_cmd.add_argument("--repo", default=None, help="Repository root (auto-detected)")
    mcp_cmd.add_argument(
        "--auto-watch",
        action="store_true",
        help="Start filesystem watch in a daemon thread while MCP server runs",
    )
    mcp_cmd.add_argument(
        "--multi-worktree",
        action="store_true",
        help="Use one stdio MCP session with one child server per linked Git worktree",
    )

    # daemon
    daemon_cmd = sub.add_parser(
        "daemon",
        help="Multi-repo watch daemon (start/stop/status/add/remove)",
    )
    daemon_sub = daemon_cmd.add_subparsers(dest="daemon_command")

    daemon_start = daemon_sub.add_parser(
        "start",
        help="Start the watch daemon",
    )
    daemon_start.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground instead of in the background",
    )

    daemon_sub.add_parser(
        "stop",
        help="Stop the watch daemon",
    )

    daemon_restart = daemon_sub.add_parser(
        "restart",
        help="Restart the watch daemon",
    )
    daemon_restart.add_argument(
        "--foreground",
        action="store_true",
        help="Run in the foreground instead of in the background",
    )

    daemon_sub.add_parser("status", help="Show daemon and watcher status")

    daemon_logs = daemon_sub.add_parser(
        "logs",
        help="View daemon or watcher logs",
    )
    daemon_logs.add_argument(
        "--repo",
        default=None,
        help="Show logs for a specific repo alias",
    )
    daemon_logs.add_argument(
        "--follow",
        action="store_true",
        help="Follow log output (tail -f)",
    )
    daemon_logs.add_argument(
        "--lines",
        type=int,
        default=50,
        help="Number of lines to show (default: 50)",
    )

    daemon_add = daemon_sub.add_parser(
        "add",
        help="Add a repo to the watch config",
    )
    daemon_add.add_argument("path", help="Path to the repository")
    daemon_add.add_argument(
        "--alias",
        default=None,
        help="Short alias for the repo",
    )

    daemon_remove = daemon_sub.add_parser(
        "remove",
        help="Remove a repo from the watch config",
    )
    daemon_remove.add_argument(
        "path_or_alias",
        help="Repository path or alias to remove",
    )

    _SUBCOMMANDS.update({
        "refactor": refactor_cmd,
        "serve": serve_cmd,
        "daemon": daemon_cmd,
        "visualize": vis_cmd,
        "detect-changes": detect_cmd,
        "query": query_cmd,
        "impact": impact_cmd,
    })
    return ap


def _command_names(ap: argparse.ArgumentParser) -> list[str]:
    """Every top-level command name the parser accepts, hidden ones included."""
    for action in ap._actions:
        if isinstance(action, argparse._SubParsersAction):
            return list(action.choices)
    return []


def _reject_unknown_command(ap: argparse.ArgumentParser, argv: list[str]) -> None:
    """Stop on a mistyped command with a "did you mean", exit 2.

    argparse's own message lists every command, hidden ones too, in one long
    line and suggests nothing. The top level takes no option with a value, so
    the first word that is not an option is the command.
    """
    names = _command_names(ap)
    for word in argv:
        if word in ("-h", "--help") or word in names:
            return
        if word.startswith("-"):
            continue
        visible = [name for name in names if name not in _HIDDEN_COMMANDS]
        close = difflib.get_close_matches(word, visible, n=3, cutoff=0.6)
        hint = f" Did you mean {' or '.join(close)}?" if close else ""
        ap.error(
            f"unknown command '{word}'.{hint} "
            "Run code-review-graph --help to see every command."
        )


def _dispatch() -> None:
    """Parse arguments and run the requested subcommand."""
    _configure_utf8_stdio()
    ap = build_parser()
    _reject_unknown_command(ap, sys.argv[1:])
    args = ap.parse_args()

    if args.version:
        print(f"code-review-graph {_get_version()}")
        return

    if not args.command:
        _print_banner()
        return

    _canonicalize_repo_argument(args)
    snapshot_command = (
        getattr(args, "ref", None) is not None or getattr(args, "snapshot", None) is not None
    )
    if snapshot_command and getattr(args, "data_dir", None) is not None:
        ap.error("--data-dir cannot be used with Git snapshots")
    if getattr(args, "data_dir", None):
        from .data_links import refuse_snapshot_data_dir

        refuse_snapshot_data_dir(Path(args.data_dir).expanduser().resolve())

    if (
        args.command == "refactor"
        and args.mode == "rename"
        and (not args.old_name or not args.new_name)
    ):
        _SUBCOMMANDS["refactor"].error("rename requires --old-name and --new-name")

    if args.command == "query" and args.depth not in (None, 1):
        from .constants import DEPTH_PATTERNS

        if args.pattern not in DEPTH_PATTERNS:
            _SUBCOMMANDS["query"].error(
                "--depth applies to callers_of and callees_of only; "
                "use impact --targets for a wider radius"
            )

    if args.command == "impact" and args.targets:
        from .constants import MAX_IMPACT_TARGETS

        if any(not target.strip() for target in args.targets):
            _SUBCOMMANDS["impact"].error("--targets takes symbol names, not empty values")
        if len({target.strip() for target in args.targets}) > MAX_IMPACT_TARGETS:
            _SUBCOMMANDS["impact"].error(
                f"--targets takes at most {MAX_IMPACT_TARGETS} symbols; "
                "use --files for a larger change"
            )

    if args.command == "detect-changes" and args.details and args.brief:
        # The extra sections are JSON for a renderer; the panel has no room
        # for them, and dropping them without a word would look like a bug.
        _SUBCOMMANDS["detect-changes"].error(
            "--details adds to the JSON output; it cannot be used with --brief"
        )

    if args.command == "visualize":
        # Before the graph is opened: a nonsense flag pair is a usage error,
        # not something the user should have to build a graph to discover.
        _check_visualize_flags(args, getattr(args, "format", "html") or "html")

    if args.command == "enrich":
        from .enrich import run_hook

        run_hook()
        return

    if args.command == "hook-sync":
        from . import hook_update

        if args.foreground:
            # Warnings from the update go to the log, with the time they happened.
            hook_update.log_to_stderr()
        sys.exit(hook_update.run_sync_hook(
            args.repo, foreground=args.foreground, max_wait=args.max_wait,
        ))

    if args.command in {"hook-update", "hook-status"}:
        from . import hook_update

        if args.command == "hook-update":
            hook_update.run_update_hook(existing_only=args.existing_only)
        else:
            hook_update.run_status_hook()
        return

    if args.command == "search" and args.include_source and (
        args.snapshot is None or args.detail_level not in (None, "standard")
    ):
        ap.error("--include-source requires --snapshot and standard detail")
    if args.command == "build" and (args.submodule or args.submodules) and args.ref is None:
        ap.error("--submodule and --submodules require --ref")
    if snapshot_command:
        _run_snapshot_command(args, ap)
        return

    if args.command in _GRAPH_TOOL_COMMANDS:
        from .incremental import find_project_root, get_db_path

        if args.repo:
            # For an explicit --repo the walk must treat .code-review-graph
            # as a project boundary too: the plain .git/.svn walk resolves a
            # registered monorepo subdirectory to the monorepo root and the
            # graph built at the --repo path is never found (#697). Nearest
            # marker wins, so pointing inside a repo still works.
            repo_root = _find_explicit_repo_root(Path(args.repo).expanduser())
            if repo_root is None:
                print(
                    f"--repo does not look like a project root (no .git, .svn, "
                    f"or .code-review-graph found at or above): {args.repo}",
                    file=sys.stderr,
                )
                raise SystemExit(1)
        else:
            repo_root = find_project_root()
        db_path = get_db_path(repo_root, read_only=True)
        if (
            not db_path.exists()
            and db_path.resolve() == (repo_root / ".code-review-graph" / "graph.db").resolve()
            and (repo_root / ".code-review-graph.db").exists()
        ):
            # Preserve legacy migration without creating graph state for a
            # repository that has never been indexed or an external data dir.
            db_path = get_db_path(repo_root)
        if not db_path.exists():
            print(
                f"No graph found at {db_path}. Run `code-review-graph build` first.",
                file=sys.stderr,
            )
            raise SystemExit(1)
        from .context_history import recorded_as
        from .tools._common import trusted_repo_root

        # ``impact`` and ``architecture`` run the MCP tool bodies; the
        # context history log names the command that was typed instead.
        # The root came from the command line, so it may be any folder.
        with recorded_as(args.command), trusted_repo_root(repo_root):
            _run_graph_tool_command(args, repo_root)
        return

    if args.command == "context-history":
        _handle_context_history(args)
        return

    if args.command == "doctor":
        _handle_doctor(args)
        return

    embedding_refresh_kwargs = _embedding_refresh_kwargs(args, ap)

    if args.command in ("serve", "mcp"):
        auto_watch = getattr(args, "auto_watch", False)
        multi_worktree = getattr(args, "multi_worktree", False)
        if args.command == "serve":
            if args.port is not None and not args.http:
                _SUBCOMMANDS["serve"].error("--port requires --http")
            if args.host is not None and not args.http:
                _SUBCOMMANDS["serve"].error("--host requires --http")
            if args.allow_remote and not args.http:
                _SUBCOMMANDS["serve"].error("--allow-remote requires --http")
            if args.allow_host and not args.allow_remote:
                _SUBCOMMANDS["serve"].error("--allow-host requires --allow-remote")
            if args.http and args.host is not None and not args.allow_remote:
                from .http_origin_guard import is_loopback_bind

                if not is_loopback_bind(args.host):
                    _SUBCOMMANDS["serve"].error(
                        f"--host {args.host!r} is not localhost, so anyone who can "
                        "reach it could run every tool; add --allow-remote to do "
                        "this on purpose"
                    )
        multi_repo = getattr(args, "multi_repo", False)
        if multi_repo:
            serve_parser = _SUBCOMMANDS["serve"]
            if multi_worktree:
                serve_parser.error("--multi-repo cannot be combined with --multi-worktree")
            if args.repo:
                serve_parser.error(
                    "--multi-repo serves the repositories in the registry; drop --repo "
                    "and run `code-review-graph register <path>` for each one"
                )
            if auto_watch:
                serve_parser.error(
                    "--multi-repo cannot be combined with --auto-watch; use "
                    "`code-review-graph daemon` to watch several repositories"
                )
            if os.environ.get("CRG_DATA_DIR", "").strip():
                serve_parser.error(
                    "--multi-repo cannot be combined with CRG_DATA_DIR, which would put "
                    "every repository's graph in one database; use per-repository "
                    "Registry data_dir entries instead"
                )
        if multi_worktree:
            if args.command == "serve" and args.http:
                _SUBCOMMANDS["serve"].error(
                    "--multi-worktree is only supported for stdio"
                )
            if os.environ.get("CRG_DATA_DIR", "").strip():
                _SUBCOMMANDS[args.command].error(
                    "--multi-worktree cannot be combined with CRG_DATA_DIR; "
                    "use per-repository Registry data_dir entries instead"
                )
            from .multi_worktree import MultiWorktreeError, run_multi_worktree_server

            try:
                run_multi_worktree_server(
                    repo_root=args.repo,
                    auto_watch=auto_watch,
                    tools=getattr(args, "tools", None),
                )
            except MultiWorktreeError as exc:
                _SUBCOMMANDS[args.command].error(str(exc))
            return

        from .main import main as serve_main

        if args.command == "serve":
            if args.http:
                host = args.host if args.host is not None else "127.0.0.1"
                port = args.port if args.port is not None else 5555
                serve_main(
                    repo_root=args.repo,
                    auto_watch=auto_watch,
                    transport="streamable-http",
                    host=host,
                    port=port,
                    tools=args.tools,
                    multi_repo=multi_repo,
                    allow_remote=args.allow_remote,
                    allowed_hosts=tuple(args.allow_host or ()),
                )
            elif multi_repo:
                serve_main(tools=args.tools, multi_repo=True)
            else:
                serve_main(repo_root=args.repo, auto_watch=auto_watch, tools=args.tools)
        else:
            serve_main(repo_root=args.repo, auto_watch=auto_watch)
        return

    if args.command == "daemon":
        if not args.daemon_command:
            _SUBCOMMANDS["daemon"].print_help()
            return
        from .daemon_cli import (
            _handle_add,
            _handle_logs,
            _handle_remove,
            _handle_restart,
            _handle_start,
            _handle_status,
            _handle_stop,
        )

        handlers = {
            "start": _handle_start,
            "stop": _handle_stop,
            "restart": _handle_restart,
            "status": _handle_status,
            "logs": _handle_logs,
            "add": _handle_add,
            "remove": _handle_remove,
        }
        handler = handlers.get(args.daemon_command)
        if handler:
            handler(args)
        return

    if args.command == "eval":
        from .eval.reporter import generate_full_report, generate_readme_tables
        from .eval.runner import run_eval

        if getattr(args, "real_agent", False):
            _run_real_agent_eval(args)
            return
        _refuse_real_agent_only_flags(args)

        if getattr(args, "report", False):
            output_dir = Path(getattr(args, "output_dir", None) or "evaluate/results")
            report = generate_full_report(output_dir)
            report_path = Path("evaluate/reports/summary.md")
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(report, encoding="utf-8")
            print(f"Report written to {report_path}")

            tables = generate_readme_tables(output_dir)
            print("\n--- README Tables (copy-paste) ---\n")
            print(tables)
        else:
            repos = (
                [r.strip() for r in args.repo.split(",")] if getattr(args, "repo", None) else None
            )
            benchmarks = (
                [b.strip() for b in args.benchmark.split(",")]
                if getattr(args, "benchmark", None)
                else None
            )

            if not repos and not benchmarks and not getattr(args, "run_all", False):
                print("Specify --all, --repo, or --benchmark. See --help.")
                return

            results = run_eval(
                repos=repos,
                benchmarks=benchmarks,
                output_dir=getattr(args, "output_dir", None),
                embed=getattr(args, "embed", False),
                embedding_provider=getattr(args, "embed_provider", None),
                embedding_model=getattr(args, "embed_model", None),
            )
            print(f"\nCompleted {len(results)} benchmark(s).")
            print("Run 'code-review-graph eval --report' to generate tables.")
        return

    if args.command == "uninstall":
        from .uninstall import UninstallReport
        from .uninstall import run as run_uninstall

        target_repo = Path(args.repo).expanduser() if args.repo else None
        platform_target = getattr(args, "platform", "all") or "all"
        scoped_platforms = None if platform_target == "all" else [platform_target]
        options = {
            "repo": target_repo,
            "all_repos": args.all_repos,
            "keep_data": args.keep_data,
            "keep_user_configs": args.keep_user_configs,
            "platforms": scoped_platforms,
        }

        def _print_report(report: UninstallReport) -> None:
            for action in report.removed_paths:
                print(f"  delete  {action}")
            for action in report.edited_paths:
                print(f"  edit    {action}")
            for action in report.skipped_paths:
                print(f"  skip    {action}")
            for error in report.errors:
                print(f"  error   {error}")

        preview = run_uninstall(**options, dry_run=True)
        if scoped_platforms:
            print(f"code-review-graph unbind ({platform_target}) — planned actions:")
        else:
            print("code-review-graph uninstall — planned actions:")
        _print_report(preview)
        if preview.total_actions == 0:
            if preview.errors:
                raise SystemExit(1)
            if scoped_platforms:
                print(
                    f"  (nothing to do — {platform_target} has no "
                    "code-review-graph MCP registration)"
                )
            else:
                print("  (nothing to do — no code-review-graph artifacts found)")
            return
        if args.dry_run:
            print("\n[dry-run] No changes made.")
            if preview.errors:
                raise SystemExit(1)
            return
        action_word = "unbind" if scoped_platforms else "uninstall"
        if not args.yes and not _confirm_yes_no(
            f"\nProceed with {action_word}?",
            default_yes=False,
            no_terminal_hint="Use --yes to go ahead.",
        ):
            print("Aborted.")
            return

        uninstall_result = run_uninstall(**options, dry_run=False)
        print("\nApplied actions:")
        _print_report(uninstall_result)
        print(
            f"Done. Removed {len(uninstall_result.removed_paths)} path(s); "
            f"edited {len(uninstall_result.edited_paths)} shared file(s)."
        )
        if uninstall_result.errors:
            raise SystemExit(1)
        return

    if args.command in ("init", "install"):
        _handle_init(args)
        return

    if args.command in ("register", "unregister", "repos"):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
        from .registry import Registry

        registry = Registry()
        if args.command == "register":
            try:
                entry = registry.register(args.path, alias=args.alias)
                alias_info = f" (alias: {entry['alias']})" if entry.get("alias") else ""
                print(f"Registered: {entry['path']}{alias_info}")
            except ValueError as exc:
                logging.error(str(exc))
                sys.exit(1)
        elif args.command == "unregister":
            if registry.unregister(args.path_or_alias):
                print(f"Unregistered: {args.path_or_alias}")
            else:
                print(f"Not found: {args.path_or_alias}")
                sys.exit(1)
        elif args.command == "repos":
            repos = registry.list_repos()
            if not repos:
                print("No repositories registered.")
                print("Use: code-review-graph register <path> [--alias name]")
            else:
                for entry in repos:
                    alias = entry.get("alias", "")
                    alias_str = f"  ({alias})" if alias else ""
                    print(f"  {entry['path']}{alias_str}")
                    if registered_data_dir := entry.get("data_dir"):
                        try:
                            accessible = Path(registered_data_dir).is_dir()
                        except OSError:
                            accessible = False
                        missing = " [MISSING]" if not accessible else ""
                        print(f"    data_dir: {registered_data_dir}{missing}")
        return

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    from .incremental import (
        assert_graph_serves_root,
        find_project_root,
        find_repo_root,
        get_db_path,
        watch,
    )

    if args.command in ("build", "update", "postprocess") and args.repo:
        _require_repo_folder(Path(args.repo))

    if args.command == "postprocess":
        repo_root = Path(args.repo) if args.repo else find_project_root()
        _handle_data_dir_option(args, repo_root)
        _ensure_project_marker(repo_root)
        from .tools._common import trusted_repo_root
        from .tools.build import run_postprocess

        with trusted_repo_root(repo_root):
            result = run_postprocess(
                flows=not getattr(args, "no_flows", False),
                communities=not getattr(args, "no_communities", False),
                fts=not getattr(args, "no_fts", False),
                repo_root=str(repo_root),
                wait_for_lock=getattr(args, "wait", False),
                **embedding_refresh_kwargs,
            )
        _exit_if_contended(result)
        parts = []
        if result.get("flows_detected"):
            parts.append(f"{result['flows_detected']} flows")
        if result.get("communities_detected"):
            parts.append(f"{result['communities_detected']} communities")
        if result.get("fts_indexed"):
            parts.append(f"{result['fts_indexed']} FTS entries")
        print(f"Post-processing: {', '.join(parts) or 'done'}")
        if result.get("build_incomplete"):
            # Post-processing rebuilt derived data for the nodes that are
            # stored, which is not the same as a repaired graph: the build
            # that stored them never finished, so files are still missing.
            print(
                "Build state: INCOMPLETE - the last build stopped before "
                "every file was stored, so files are still missing from "
                "the graph. Post-processing cannot add them. Run "
                "'code-review-graph build' to rebuild."
            )
        return

    if args.command == "embed":
        repo_root = Path(args.repo) if args.repo else find_project_root()
        _handle_data_dir_option(args, repo_root)
        from .tools._common import trusted_repo_root
        from .tools.docs import embed_graph

        with trusted_repo_root(repo_root):
            result = embed_graph(
                repo_root=str(repo_root),
                model=args.model,
                provider=args.provider,
                wait_for_lock=args.wait,
            )
        _exit_if_contended(result)
        if result.get("status") == "error":
            logging.error(result.get("error", "embed_graph failed"))
            sys.exit(1)
        print(result.get("summary", "Embedding done."))
        return

    if args.command in ("update", "detect-changes"):
        # update and detect-changes require git for diffing
        repo_root = Path(args.repo) if args.repo else find_repo_root()
        if not repo_root and args.command == "update":
            # A project with a graph but no Git is updated in place, as with
            # --repo. A folder with no graph is not built here.
            project = find_project_root()
            if (project / ".code-review-graph").is_dir():
                repo_root = project
        if not repo_root:
            logging.error(
                "Not in a git repository. '%s' requires git for diffing.",
                args.command,
            )
            logging.error("Use 'build' for a full parse, or run 'git init' first.")
            sys.exit(1)
    elif args.command == "dead-code":
        requested_root = Path(args.repo).expanduser() if args.repo else None
        repo_root = find_project_root(requested_root)
    else:
        repo_root = Path(args.repo) if args.repo else find_project_root()

    # Handle --data-dir for commands that support it
    _data_dir_cmds = (
        "build",
        "update",
        "detect-changes",
        "status",
        "forget",
        "watch",
        "visualize",
        "wiki",
        "dead-code",
    )
    # Read-only consumers must not create graph.db / data dirs / registry
    # entries when the graph is missing (follow-up to #777 / #782; see #803).
    _read_only_db_cmds = frozenset({
        "status",
        "detect-changes",
        "visualize",
        "wiki",
        "watch",
    })
    explicit_data_dir = bool(getattr(args, "data_dir", None))
    read_only_explicit_data_dir = (
        args.command in _read_only_db_cmds and explicit_data_dir
    )
    if args.command in _data_dir_cmds and not read_only_explicit_data_dir:
        _handle_data_dir_option(args, repo_root)

    if args.command in ("build", "update"):
        from .tools._common import trusted_repo_root

        # The root came from the command line, so it may be any folder.
        with trusted_repo_root(repo_root):
            _handle_build_update(args, repo_root, embedding_refresh_kwargs)
        return

    legacy_pending = False
    if args.command in (*_read_only_db_cmds, "dead-code", "forget"):
        if read_only_explicit_data_dir:
            db_path = Path(args.data_dir).expanduser().resolve() / "graph.db"
        else:
            db_path = get_db_path(repo_root, read_only=True)
        legacy_db = repo_root / ".code-review-graph.db"
        default_db = repo_root / ".code-review-graph" / "graph.db"
        if (
            not read_only_explicit_data_dir
            and not db_path.exists()
            and db_path.resolve() == default_db.resolve()
            and legacy_db.exists()
        ):
            # Preserve the established one-time legacy migration, but do not
            # materialize graph state when neither database exists. ``forget``
            # moves it itself, once it holds the write lock.
            if args.command == "forget":
                legacy_pending = True
            else:
                db_path = get_db_path(repo_root)
    else:
        db_path = get_db_path(repo_root)
    if (
        args.command in ("dead-code", "forget", *_read_only_db_cmds)
        and not db_path.exists()
        and not legacy_pending
    ):
        print(
            f"No graph found at {db_path}. Run `code-review-graph build` first.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    if args.command == "forget":
        _handle_forget(args, repo_root, db_path, legacy=legacy_pending)
        return
    store = _open_graph_store(db_path, args.command)

    try:
        # A graph.db copied or cached from another checkout answers every
        # question with that repository's symbols and absolute paths. The
        # write side has refused that since #909; the read side used to
        # accept it in silence.
        assert_graph_serves_root(repo_root, store)
    except BaseException:
        store.close()
        raise

    try:
        if args.command == "dead-code":
            from .refactor import find_dead_code

            items = find_dead_code(
                store,
                kind=args.kind,
                file_pattern=args.file_pattern,
                root=repo_root,
            )
            total = len(items)
            shown = items[: args.limit] if args.limit else items
            if args.json_output:
                print(json.dumps(shown, indent=2))
            else:
                print(f"Dead code: {total} item(s); showing {len(shown)}")
                for item in shown:
                    kind = item.get("kind", "?")
                    name = item.get("name", "?")
                    file_path = item.get("relative_path") or item.get("file", "?")
                    line = item.get("line", "?")
                    print(f"  [{kind}] {name}  ({file_path}:{line})")

        elif args.command == "status":
            from .build_state import BUILD_IN_PROGRESS, read_build_state
            from .parser_epoch import check_store
            from .tools.build import build_was_interrupted

            stats = store.get_stats()
            parser_check = check_store(store)
            interrupted = build_was_interrupted(store)
            files_missing = read_build_state(store) == BUILD_IN_PROGRESS
            stored_branch = store.get_metadata("git_branch")
            stored_sha = store.get_metadata("git_head_sha")
            from .incremental import _git_branch_info, detect_vcs

            vcs = detect_vcs(repo_root)
            current_branch = None
            current_sha = None
            if vcs == "git":
                current_branch, current_sha = _git_branch_info(repo_root)
            stored_svn_branch = store.get_metadata("svn_branch")
            stored_rev = store.get_metadata("svn_revision")

            if args.json_output:
                print(json.dumps({
                    "nodes": stats.total_nodes,
                    "edges": stats.total_edges,
                    "files": stats.files_count,
                    "languages": list(stats.languages),
                    "last_updated": stats.last_updated,
                    "vcs": vcs,
                    "built_on_branch": stored_branch,
                    "built_at_commit": stored_sha,
                    "current_branch": current_branch,
                    "current_sha": current_sha,
                    "svn_branch": stored_svn_branch,
                    "svn_revision": stored_rev,
                    "build_incomplete": interrupted,
                    "parser": parser_check.to_json(),
                }))
            elif not args.quiet:
                print(f"Nodes: {stats.total_nodes}")
                print(f"Edges: {stats.total_edges}")
                print(f"Files: {stats.files_count}")
                print(f"Languages: {', '.join(stats.languages)}")
                print(f"Last updated: {stats.last_updated or 'never'}")
                if interrupted and files_missing:
                    # Nothing derived can put back a file that was never
                    # parsed, so this one names the repair that works.
                    print(
                        "Build state: INCOMPLETE - the last build stopped "
                        "before every file was stored, so files are missing "
                        "from the graph. Run 'code-review-graph build' to "
                        "rebuild it."
                    )
                elif interrupted:
                    # The nodes can all be present and the graph still be a
                    # half-built one: search and flows are derived afterwards.
                    print(
                        "Build state: INCOMPLETE - the last build stopped before "
                        "post-processing finished, so search and flows may be "
                        "missing. Run 'code-review-graph update' to repair it."
                    )
                if parser_check.message:
                    # Same shape as the build-state line above. A current
                    # record has a message only for files still to re-parse.
                    label = (
                        "" if parser_check.state == "current"
                        else f"{parser_check.state.upper()} - "
                    )
                    print(f"Parser: {label}{parser_check.message}")
                if stored_branch:
                    print(f"Built on branch: {stored_branch}")
                if stored_sha:
                    print(f"Built at commit: {stored_sha[:12]}")
                if stored_branch and current_branch and stored_branch != current_branch:
                    print(
                        f"WARNING: Graph was built on '{stored_branch}' "
                        f"but you are now on '{current_branch}'. "
                        f"Run 'code-review-graph build' to rebuild."
                    )
                if vcs == "svn":
                    if stored_svn_branch:
                        print(f"SVN branch: {stored_svn_branch}")
                    if stored_rev:
                        print(f"SVN revision at build: {stored_rev}")

        elif args.command == "watch":
            from .postprocessing import run_post_processing

            try:
                callback = (
                    partial(run_post_processing, **embedding_refresh_kwargs)
                    if embedding_refresh_kwargs
                    else run_post_processing
                )
                watch(
                    repo_root, store, on_files_updated=callback,
                    **_follow_symlinks_kwargs(args),
                )
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                sys.exit(1)

        elif args.command == "visualize":
            from .incremental import get_data_dir

            # Prefer an explicit --data-dir so read-only resolution still
            # writes exports next to the graph without registry side-effects.
            if getattr(args, "data_dir", None):
                data_dir = Path(args.data_dir).expanduser().resolve()
                data_dir.mkdir(parents=True, exist_ok=True)
            else:
                data_dir = get_data_dir(repo_root)
            fmt = getattr(args, "format", "html") or "html"

            if fmt == "json":
                from .exports import export_json

                out = data_dir / "graph.json"
                export_json(store, out)
                print(f"JSON exported: {out}")
            elif fmt == "graphml":
                from .exports import export_graphml

                out = data_dir / "graph.graphml"
                export_graphml(store, out)
                print(f"GraphML exported: {out}")
            elif fmt == "cypher":
                from .exports import export_neo4j_cypher

                out = data_dir / "graph.cypher"
                export_neo4j_cypher(store, out)
                print(f"Neo4j Cypher exported: {out}")
            elif fmt == "obsidian":
                from .exports import export_obsidian_vault

                out = data_dir / "obsidian"
                export_obsidian_vault(store, out)
                print(f"Obsidian vault exported: {out}")
            elif fmt == "svg":
                from .exports import MissingOptionalDependencyError, export_svg

                out = data_dir / "graph.svg"
                try:
                    export_svg(store, out)
                except MissingOptionalDependencyError as exc:
                    # A missing optional dependency is a user-fixable setup
                    # problem, not a crash: one line, no traceback, exit 1.
                    print(f"Error: {exc}", file=sys.stderr)
                    sys.exit(1)
                print(f"SVG exported: {out}")
            else:
                from .neighbourhood import SeedResolutionError
                from .visualization import generate_html

                html_path = data_dir / "graph.html"
                vis_mode = getattr(args, "mode", "auto") or "auto"
                depth = getattr(args, "depth", None)
                depth = NB_DEFAULT_DEPTH if depth is None else depth
                max_nodes = getattr(args, "max_nodes", None)
                max_nodes = (
                    NB_DEFAULT_MAX_NODES if max_nodes is None else max_nodes
                )
                seed_files = list(getattr(args, "seed_file", None) or [])
                if getattr(args, "seed_changed", False):
                    from .incremental import get_changed_files

                    base = args.seed_changed_base or "HEAD~1"
                    changed = get_changed_files(repo_root, base=base)
                    if not changed:
                        print(
                            f"No changed files against {base}; "
                            "nothing to seed.",
                            file=sys.stderr,
                        )
                        return
                    seed_files.extend(changed)
                seed_report: dict = {}
                try:
                    generate_html(
                        store,
                        html_path,
                        mode=vis_mode,
                        seed_symbols=getattr(args, "seed_symbol", None),
                        seed_files=seed_files or None,
                        seed_flow=getattr(args, "seed_flow", None),
                        path_from=getattr(args, "path_from", None),
                        path_to=getattr(args, "path_to", None),
                        depth=depth,
                        render_depth=getattr(args, "render_depth", None),
                        max_nodes=max_nodes,
                        report=seed_report,
                        sidecar=getattr(args, "sidecar", False),
                    )
                except (SeedResolutionError, ValueError) as exc:
                    print(f"visualize: {exc}", file=sys.stderr)
                    sys.exit(2)
                label = _describe_visualization(args, vis_mode, depth)
                print(f"Visualisation ({label}): {html_path}")
                _print_seed_budget(seed_report)
                if getattr(args, "sidecar", False):
                    print(f"Payload sidecar: {html_path.parent / 'graph.data.js'}")
                if getattr(args, "serve", False):
                    from .visualize_server import serve_page

                    # Serves only the page, its D3 copy and this run's
                    # sidecar, never the rest of the data folder.
                    serve_page(html_path, sidecar=getattr(args, "sidecar", False))
                else:
                    print("Open in browser to explore.")

        elif args.command == "wiki":
            from .incremental import get_data_dir
            from .wiki import generate_wiki, wiki_dir_for

            if getattr(args, "data_dir", None):
                data_dir = Path(args.data_dir).expanduser().resolve()
                data_dir.mkdir(parents=True, exist_ok=True)
            else:
                data_dir = get_data_dir(repo_root)
            wiki_dir = wiki_dir_for(data_dir)
            result = generate_wiki(store, wiki_dir, force=args.force)
            total = result["pages_generated"] + result["pages_updated"] + result["pages_unchanged"]
            print(
                f"Wiki: {result['pages_generated']} new, "
                f"{result['pages_updated']} updated, "
                f"{result['pages_unchanged']} unchanged "
                f"({total} total pages)"
            )
            print(f"Output: {wiki_dir}")

        elif args.command == "detect-changes":
            from .changes import analyze_changes
            from .context_history import CallInfo
            from .context_savings import (
                attach_context_savings,
                estimate_file_tokens,
            )
            from .incremental import discover_review_changes

            # discover_review_changes runs the same three steps on the
            # short discovery budget, with require_vcs throughout: this
            # command's exit code is a review gate, so "I could not look"
            # must never render as "there is nothing to review" — a CI job
            # keyed on exit 0 would wave through a pull request nobody read.
            # ChangeDiscoveryError reaches main() and becomes one
            # `Error: ...` line and exit 1, a --base Git does not know included.
            notes: list[str] = []
            changed, base = discover_review_changes(repo_root, args.base, notes=notes)
            for note in notes:
                print(f"Note: {note}", file=sys.stderr)

            if not changed:
                print("No changes detected.")
            else:
                result = analyze_changes(
                    store,
                    changed,
                    repo_root=str(repo_root),
                    base=base,
                    include_churn=getattr(args, "churn", False),
                    require_vcs=True,
                )
                sections = getattr(args, "details", ())
                if sections:
                    # Opt-in only: without --details the report is exactly
                    # what it was. Built before the savings estimate so the
                    # estimate measures the larger response it describes.
                    from .change_details import build_change_details
                    from .changes import review_churn_counts
                    from .parser import normalize_file_path

                    churn_counts, _ = review_churn_counts(
                        str(repo_root), getattr(args, "churn", False),
                    )
                    result["details"] = build_change_details(
                        store,
                        result,
                        sections,
                        changed_files=[
                            normalize_file_path(repo_root / fp) for fp in changed
                        ],
                        churn_counts=churn_counts,
                    )
                original_tokens = estimate_file_tokens(repo_root, changed)
                attach_context_savings(
                    result,
                    original_tokens=original_tokens,
                    call=CallInfo(
                        data_dir=store.db_path.parent,
                        tool="detect-changes",
                        files=len(changed),
                    ),
                )
                if args.brief:
                    from .changes import format_brief

                    print(format_brief(store, result, repo_root))
                    _print_savings_panel(args, repo_root, changed, result, original_tokens)
                else:
                    print(json.dumps(result, indent=2, default=str))

    finally:
        store.close()
