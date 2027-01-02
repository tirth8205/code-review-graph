"""Safely reverse artifacts created by :mod:`code_review_graph.skills`.

The original implementation was contributed by Stephen Cheng in PR #491.
This current-main replacement keeps that command/report design while deriving
the live MCP inventory from ``skills.PLATFORMS`` and treating every shared file
as user-owned data that may only be edited surgically.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import stat
import subprocess
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from . import install_gitignore, install_manifest, install_plan, jsonc, skills
from .git_runner import run_git

_ENTRY_NAME = "code-review-graph"
# Sourced from the installer so the two can never drift apart.
_GIT_HOOK_MARKER = skills._GIT_HOOK_NOTE
_GITIGNORE_BANNER = "# Added by code-review-graph"


@dataclass
class UninstallReport:
    """Structured record of completed or planned uninstall actions."""

    removed_paths: list[str] = field(default_factory=list)
    edited_paths: list[str] = field(default_factory=list)
    skipped_paths: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Every file removed or edited, so the install record can drop it.
    touched: list[Path] = field(default_factory=list, repr=False, compare=False)
    # The files the install record says install created, by absolute path:
    # for the repository being processed, those Git does not track; for the
    # home folder, those made outside any repository. One that holds nothing
    # once its entries are gone is removed, not left behind as an empty
    # shell. A file the user made is never on this list.
    install_only: frozenset[str] = field(default_factory=frozenset, repr=False, compare=False)
    # Files install created outside the repositories being processed.
    created_outside: set[str] = field(default_factory=set, repr=False, compare=False)

    @property
    def total_actions(self) -> int:
        return len(self.removed_paths) + len(self.edited_paths)


# Comment-preserving JSONC edits live in ``jsonc`` so install and uninstall
# splice a commented config exactly the same way. Re-serialising one would
# delete every comment in it.
_remove_jsonc_paths = jsonc.remove_paths


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _is_lexical_child(path: Path, boundary: Path) -> bool:
    candidate = _absolute(path)
    root = _absolute(boundary)
    if candidate == root:
        return False
    try:
        candidate.relative_to(root)
    except ValueError:
        return False
    return True


def _safe_path(
    path: Path,
    boundary: Path,
    report: UninstallReport,
    *,
    describe_skip: bool = True,
) -> bool:
    """Require lexical and resolved containment, with no symlink traversal."""
    candidate = _absolute(path)
    root = _absolute(boundary)
    if not _is_lexical_child(candidate, root):
        if describe_skip:
            report.skipped_paths.append(f"{candidate} (outside allowed boundary {root})")
        return False

    try:
        resolved_root = root.resolve(strict=False)
        resolved_candidate = candidate.resolve(strict=False)
        resolved_candidate.relative_to(resolved_root)
    except (OSError, RuntimeError, ValueError):
        if describe_skip:
            report.skipped_paths.append(f"{candidate} (resolved outside allowed boundary {root})")
        return False

    current = candidate
    while current != root:
        try:
            if current.is_symlink():
                if describe_skip:
                    report.skipped_paths.append(f"{candidate} (symlink path is not removed)")
                return False
        except OSError as exc:
            if describe_skip:
                report.skipped_paths.append(f"{candidate} (cannot inspect path: {exc})")
            return False
        current = current.parent
    return True


def _done(detail: str, dry_run: bool) -> str:
    """Word an action for the report: ``detail`` starts with a verb in its base form.

    A dry run says what it would do ("would remove owned file"); a real run
    says what it did ("removed owned file").
    """
    if dry_run:
        return f"would {detail}"
    verb, _, rest = detail.partition(" ")
    past = f"{verb}d" if verb.endswith("e") else f"{verb}ed"
    return f"{past} {rest}" if rest else past


def _record_edit(report: UninstallReport, path: Path, detail: str, dry_run: bool) -> None:
    report.edited_paths.append(f"{path} ({_done(detail, dry_run)})")
    report.touched.append(path)


def _record_remove(report: UninstallReport, path: Path, detail: str, dry_run: bool) -> None:
    report.removed_paths.append(f"{path} ({_done(detail, dry_run)})")
    report.touched.append(path)


def _read_text(path: Path, report: UninstallReport) -> str | None:
    try:
        # Through the install plan, so ``install --no-steering`` sees the
        # hooks it planned a moment before (#173). Without a plan this is
        # a plain read.
        return install_plan.read_text(path, encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        report.errors.append(f"{path}: read failed ({exc})")
        return None


def _write_text(
    path: Path,
    text: str,
    report: UninstallReport,
    *,
    detail: str,
    dry_run: bool,
) -> None:
    if dry_run:
        _record_edit(report, path, detail, True)
        return
    if install_plan.active() is not None:
        # ``install --no-steering``: held with the rest of install's writes.
        install_plan.write_bytes(path, text.encode("utf-8"))
        _record_edit(report, path, detail, False)
        return
    temporary: Path | None = None
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.chmod(mode)
        os.replace(temporary, path)
        temporary = None
    except (OSError, UnicodeError) as exc:
        report.errors.append(f"{path}: write failed ({exc})")
        return
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                report.errors.append(f"{temporary}: temporary cleanup failed ({exc})")
    _record_edit(report, path, detail, False)









def _parse_jsonc(path: Path, raw: str, report: UninstallReport) -> dict[str, Any] | None:
    try:
        parsed = json.loads(skills._strip_jsonc(raw))
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        report.skipped_paths.append(f"{path} (parse failed; left unchanged: {exc})")
        return None
    if not isinstance(parsed, dict):
        report.skipped_paths.append(
            f"{path} (top level is {type(parsed).__name__}, not an object; left unchanged)"
        )
        return None
    return parsed


def _remove_mcp_entry(
    path: Path,
    *,
    key: str,
    format_name: str,
    boundary: Path,
    report: UninstallReport,
    dry_run: bool,
) -> None:
    if not path.exists():
        return
    if not _safe_path(path, boundary, report):
        return
    raw = _read_text(path, report)
    if raw is None:
        return
    data = _parse_jsonc(path, raw, report)
    if data is None or key not in data:
        return

    expected_type = list if format_name == "array" else dict
    container = data[key]
    if not isinstance(container, expected_type):
        expected = "array" if expected_type is list else "object"
        report.skipped_paths.append(
            f"{path} ({key!r} is {type(container).__name__}, not {expected}; left unchanged)"
        )
        return

    if format_name == "array":
        indices = [
            index
            for index, entry in enumerate(container)
            if isinstance(entry, dict) and entry.get("name") == _ENTRY_NAME
        ]
        paths: list[tuple[str | int, ...]] = [(key, index) for index in indices]
        expected_data = copy.deepcopy(data)
        expected_data[key] = [
            entry
            for entry in container
            if not (isinstance(entry, dict) and entry.get("name") == _ENTRY_NAME)
        ]
    else:
        if _ENTRY_NAME not in container:
            return
        paths = [(key, _ENTRY_NAME)]
        expected_data = copy.deepcopy(data)
        del expected_data[key][_ENTRY_NAME]
    if not paths:
        return

    try:
        rewritten = _remove_jsonc_paths(raw, paths)
        reparsed = json.loads(skills._strip_jsonc(rewritten))
    except (IndexError, KeyError, RecursionError, ValueError, json.JSONDecodeError) as exc:
        report.skipped_paths.append(f"{path} (safe JSONC edit failed; left unchanged: {exc})")
        return
    if reparsed != expected_data:
        report.skipped_paths.append(f"{path} (safe JSONC edit did not validate; left unchanged)")
        return
    _write_or_drop(
        path,
        rewritten,
        boundary,
        report,
        detail=f"remove {_ENTRY_NAME!r} from {key!r}",
        dry_run=dry_run,
    )


def _remove_toml_entry(
    path: Path,
    key: str,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    if not path.exists() or not _safe_path(path, boundary, report):
        return
    raw = _read_text(path, report)
    if raw is None:
        return
    try:
        tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        report.skipped_paths.append(f"{path} (TOML parse failed; left unchanged: {exc})")
        return
    lines = raw.splitlines(keepends=True)
    # The same span the installer replaces, so both stop short of the comment
    # and blank lines that belong to whatever table comes next. Walking to the
    # next ``[`` header instead would delete a "DO NOT REMOVE" note written
    # above an unrelated server.
    span = skills._toml_table_span(lines, (key, _ENTRY_NAME))
    if span is None:
        return
    start, end = span
    # A blank line that only separated our table from the next one goes with
    # it; a comment never does.
    while end < len(lines) and not lines[end].strip():
        end += 1
    rewritten = "".join(lines[:start] + lines[end:])
    try:
        tomllib.loads(rewritten)
    except tomllib.TOMLDecodeError as exc:  # pragma: no cover - defensive validation
        report.skipped_paths.append(f"{path} (safe TOML edit failed; left unchanged: {exc})")
        return
    _write_or_drop(
        path,
        rewritten,
        boundary,
        report,
        detail=f"remove [{key}.{_ENTRY_NAME}]",
        dry_run=dry_run,
    )


def _remove_dsh_patch_entry(
    path: Path,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    """Cut the code-review-graph ``insert`` operation out of a DSH patch layer.

    Only that operation's lines go; comments, ``!!js`` values and every other
    operation stay byte-for-byte. A row someone merged into an ``insert`` of
    their own is reported, not edited.
    """
    from . import dsh

    if not path.exists() or not _safe_path(path, boundary, report):
        return
    raw = _read_text(path, report)
    if raw is None:
        return
    try:
        document, found = dsh.find_owned(raw)
        if not found:
            return
        op_index = dsh.removable(document, found)
        if op_index is None:
            report.skipped_paths.append(
                f"{path} (the {_ENTRY_NAME} row shares an insert with other rows; "
                "left unchanged, remove it by hand)"
            )
            return
        rewritten = dsh.without_row(raw, op_index)
    except dsh.PatchError as exc:
        report.skipped_paths.append(f"{path} ({exc}; left unchanged)")
        return
    _write_or_drop(
        path,
        rewritten,
        boundary,
        report,
        detail=f"remove the {dsh.ENTRY_ID} insert",
        dry_run=dry_run,
    )


def _remove_yaml_entry(
    path: Path,
    key: str,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    """Delete ``<key>.code-review-graph`` from a YAML config, text-surgically.

    The rest of the document — comments, ordering, formatting — is preserved
    byte-for-byte; the parsed document is used only to locate the entry and to
    validate the result before writing.
    """
    import yaml  # type: ignore[import-untyped]

    if not path.exists() or not _safe_path(path, boundary, report):
        return
    raw = _read_text(path, report)
    if raw is None:
        return
    try:
        parsed = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        report.skipped_paths.append(f"{path} (YAML parse failed; left unchanged: {exc})")
        return
    if not isinstance(parsed, dict):
        return
    container = parsed.get(key)
    if not isinstance(container, dict) or _ENTRY_NAME not in container:
        return

    lines = raw.splitlines(keepends=True)
    bounds = skills._yaml_section_bounds(lines, key)
    if bounds is None:
        report.skipped_paths.append(
            f"{path} ({key} is not a block mapping; left unchanged)"
        )
        return
    header, section_end = bounds
    child_indent = skills._yaml_block_indent(lines, header + 1, section_end)
    entry_prefix = f"{' ' * child_indent}{_ENTRY_NAME}:"
    start = next(
        (
            index
            for index in range(header + 1, section_end)
            if lines[index].rstrip("\n") == entry_prefix.rstrip()
            or lines[index].startswith(entry_prefix)
        ),
        None,
    )
    if start is None:
        report.skipped_paths.append(
            f"{path} (could not locate {_ENTRY_NAME} block; left unchanged)"
        )
        return
    end = start + 1
    while end < len(lines):
        line = lines[end]
        if line.strip() and (len(line) - len(line.lstrip())) <= child_indent:
            break
        end += 1
    # Blank lines after the block separate it from what follows and belong to
    # the user's formatting, not to our entry. Leave them in place.
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1

    rewritten = "".join(lines[:start] + lines[end:])
    try:
        reparsed = yaml.safe_load(rewritten)
    except yaml.YAMLError as exc:  # pragma: no cover - defensive validation
        report.skipped_paths.append(f"{path} (safe YAML edit failed; left unchanged: {exc})")
        return
    if not isinstance(reparsed, dict):
        report.skipped_paths.append(f"{path} (safe YAML edit failed; left unchanged)")
        return
    remaining = reparsed.get(key)
    if _ENTRY_NAME in (remaining or {}):
        report.skipped_paths.append(f"{path} (safe YAML edit failed; left unchanged)")
        return
    # Every other setting must survive the edit untouched.
    expected = copy.deepcopy(parsed)
    del expected[key][_ENTRY_NAME]
    if not expected[key]:
        # An emptied mapping is written as ``key:`` (None) rather than ``{}``.
        expected[key] = None
    if reparsed != expected:
        report.skipped_paths.append(
            f"{path} (safe YAML edit changed unrelated settings; left unchanged)"
        )
        return
    _write_or_drop(
        path,
        rewritten,
        boundary,
        report,
        detail=f"remove {key}.{_ENTRY_NAME}",
        dry_run=dry_run,
    )


def _commands(value: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        command = value.get("command")
        if isinstance(command, str):
            found.add(command)
        for child in value.values():
            found.update(_commands(child))
    elif isinstance(value, list):
        for child in value:
            found.update(_commands(child))
    return found


def _legacy_repo_hook_commands(repo_root: Path) -> set[str]:
    """Exact project hook commands earlier releases wrote and install no longer does."""
    repo_arg = json.dumps(repo_root.resolve().as_posix())
    pinned = {
        (
            "git rev-parse --git-dir >/dev/null 2>&1"
            " && code-review-graph update --skip-flows"
            f" --repo {repo_arg}"
            " || true"
        ),
        (
            "git rev-parse --git-dir >/dev/null 2>&1"
            f" && code-review-graph status --repo {repo_arg}"
            " || echo 'Not a git repo, skipping'"
        ),
    }
    # v2.3.4 - v2.3.6 drained stdin in front of the pinned commands.
    drained = {"cat >/dev/null || true; " + command for command in pinned}
    # v2.4.0 ran whichever copy PATH found, before hooks named the copy that
    # ran install.
    path_copy = _commands(
        skills.generate_hooks_config(repo_root, program=skills._PATH_HOOK_PROGRAM)
    )
    # Its session hook also said "Not a git repo" when ``status`` failed.
    path_copy.add(
        skills._claude_session_hook_command(
            skills._PATH_HOOK_PROGRAM, skills._legacy_session_status_body
        )
    )
    # v2.4.0.1 named the repository with ``git rev-parse --show-toplevel``.
    path_copy.add(
        skills._claude_session_hook_command(
            skills._PATH_HOOK_PROGRAM, skills._v2401_session_status_body
        )
    )
    # v2.3.7 - v2.3.9 resolved the repository from the session's directory,
    # which #311 replaced with the edited file's repository.
    from_cwd = (
        "cat >/dev/null || true; "
        "command -v code-review-graph >/dev/null 2>&1 || exit 0; "
        "git rev-parse --git-dir >/dev/null 2>&1"
        " && code-review-graph update --skip-flows"
        ' --repo "$(git rev-parse --show-toplevel 2>/dev/null)"'
        " || true"
    )
    return pinned | drained | {from_cwd} | path_copy


def _legacy_codex_hook_commands() -> set[str]:
    """Exact Codex hook commands earlier releases wrote and install no longer does."""
    update = (
        "git rev-parse --git-dir >/dev/null 2>&1"
        " && code-review-graph update --skip-flows"
        " || true"
    )
    status = (
        "git rev-parse --git-dir >/dev/null 2>&1"
        " && code-review-graph status"
        " || echo 'Not a git repo, skipping'"
    )
    stdin_guard = "cat >/dev/null || true; "
    # v2.4.0 forwarded the event JSON to whichever copy PATH found.
    path_copy = _commands(
        skills.generate_codex_hooks_config(Path("."), program=skills._PATH_HOOK_PROGRAM)
    )
    # Its edit hook ran plain ``hook-update``, before ``--existing-only``.
    path_copy.add(skills._codex_hook_command("hook-update", skills._PATH_HOOK_PROGRAM))
    return {update, status, stdin_guard + update, stdin_guard + status} | path_copy


def _steering_hook_scopes() -> dict[str, tuple[str, Any]]:
    """Map the steering hook's command to the one event and matcher it is written under.

    Install writes it there and only there, so a copy anywhere else is the user's.
    Both spellings are listed: the one for the copy running now and the one
    that runs the copy on PATH, as 2.4.0 wrote it.
    """
    scopes: dict[str, tuple[str, Any]] = {}
    for program in (None, skills._PATH_HOOK_PROGRAM):
        config = skills.generate_steering_hooks_config(program)
        for event, groups in config["hooks"].items():
            for group in groups:
                for hook in group["hooks"]:
                    scopes[hook["command"]] = (event, group.get("matcher"))
    return scopes


def _steering_hook_scope() -> tuple[str, Any]:
    """Return the one ``(event, matcher)`` install files the steering hook under."""
    return next(iter(_steering_hook_scopes().values()))


def _clean_hook_data(
    data: dict[str, Any],
    owned_commands: set[str],
    scoped_commands: dict[str, tuple[str, Any]] | None = None,
    *,
    owns: Callable[[str], bool] | None = None,
    scoped_owns: tuple[Callable[[str], bool], tuple[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[tuple[str | int, ...]]]:
    """Drop owned hooks: ``owned_commands`` anywhere, ``scoped_commands`` only
    under their own ``(event, matcher)``.

    ``owns`` and ``scoped_owns`` do the same for a hook that names the copy
    which ran ``install``, which may not be the copy running now.
    """
    scoped = scoped_commands or {}

    def owned(command: Any, event: str, matcher: Any) -> bool:
        if not isinstance(command, str):
            return False
        if command in owned_commands or (owns is not None and owns(command)):
            return True
        scope = scoped.get(command)
        if scope is None and scoped_owns is not None and scoped_owns[0](command):
            scope = scoped_owns[1]
        return scope == (event, matcher)

    expected = copy.deepcopy(data)
    hooks_obj = data.get("hooks")
    if not isinstance(hooks_obj, dict):
        return expected, []

    paths: list[tuple[str | int, ...]] = []
    expected_hooks = expected["hooks"]
    for event, entries in hooks_obj.items():
        if not isinstance(entries, list):
            continue
        new_entries: list[Any] = []
        entry_paths: list[tuple[str | int, ...]] = []
        for entry_index, entry in enumerate(entries):
            if not isinstance(entry, dict):
                new_entries.append(copy.deepcopy(entry))
                continue
            if owned(entry.get("command"), event, entry.get("matcher")):
                entry_paths.append(("hooks", event, entry_index))
                continue

            nested = entry.get("hooks")
            if not isinstance(nested, list):
                new_entries.append(copy.deepcopy(entry))
                continue
            kept_nested: list[Any] = []
            nested_paths: list[tuple[str | int, ...]] = []
            for nested_index, hook in enumerate(nested):
                command = hook.get("command") if isinstance(hook, dict) else None
                if owned(command, event, entry.get("matcher")):
                    nested_paths.append(("hooks", event, entry_index, "hooks", nested_index))
                else:
                    kept_nested.append(copy.deepcopy(hook))
            if not kept_nested and nested_paths:
                entry_paths.append(("hooks", event, entry_index))
                continue
            new_entry = copy.deepcopy(entry)
            if nested_paths:
                new_entry["hooks"] = kept_nested
                entry_paths.extend(nested_paths)
            new_entries.append(new_entry)

        if not new_entries and entry_paths:
            expected_hooks.pop(event, None)
            paths.append(("hooks", event))
        elif entry_paths:
            expected_hooks[event] = new_entries
            paths.extend(entry_paths)

    if paths and not expected_hooks:
        expected.pop("hooks", None)
        paths = [("hooks",)]
    return expected, paths


def remove_steering_hook(repo_root: Path, *, dry_run: bool = False) -> UninstallReport:
    """Remove only the opt-in steering hook from the project's Claude Code settings."""
    report = UninstallReport()
    _remove_hooks(
        repo_root / ".claude" / "settings.json",
        set(),
        repo_root,
        report,
        dry_run=dry_run,
        scoped_commands=_steering_hook_scopes(),
        scoped_owns=(skills._is_steering_hook_command, _steering_hook_scope()),
        backup=False,
    )
    return report


def _without_our_servers(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` with every server entry named ``code-review-graph`` taken out."""
    keys = {str(spec["key"]) for spec in skills.PLATFORMS.values()}
    for spec in skills.PLATFORMS.values():
        keys.update(str(item) for item in spec.get("legacy_keys", ()))
    cleaned = dict(data)
    for key in keys & set(cleaned):
        container = cleaned[key]
        if isinstance(container, dict):
            cleaned[key] = {k: v for k, v in container.items() if k != _ENTRY_NAME}
        elif isinstance(container, list):
            cleaned[key] = [
                entry
                for entry in container
                if not (isinstance(entry, dict) and entry.get("name") == _ENTRY_NAME)
            ]
    return cleaned


def _remove_backup_of_ours(
    path: Path,
    owned_commands: set[str],
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
    scoped_commands: dict[str, tuple[str, Any]] | None,
    owns: Callable[[str], bool] | None,
    scoped_owns: tuple[Callable[[str], bool], tuple[str, Any]] | None,
) -> None:
    """Remove the ``.bak`` install made of ``path`` when it holds only our content.

    Install backs a settings file up before it merges hooks in. When the file
    held only what install wrote (hooks from an earlier install, or the server
    entry it had just added), the backup is a copy of ours and nothing of the
    user's. A backup with anything else in it is the user's, and stays.
    """
    backup = path.with_name(f"{path.name}.bak")
    if not install_plan.exists(backup) or not _safe_path(
        backup, boundary, report, describe_skip=False
    ):
        return
    raw = _read_text(backup, report)
    if raw is None:
        return
    try:
        data = json.loads(skills._strip_jsonc(raw))
    except (json.JSONDecodeError, RecursionError, ValueError):
        return
    if not isinstance(data, dict) or _holds_nothing(data):
        return
    cleaned, _paths = _clean_hook_data(
        data, owned_commands, scoped_commands, owns=owns, scoped_owns=scoped_owns
    )
    if _holds_nothing(_without_our_servers(cleaned)):
        _remove_file(
            backup, boundary, report, dry_run=dry_run,
            detail="remove backup holding only code-review-graph settings",
        )


def _remove_hooks(
    path: Path,
    owned_commands: set[str],
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
    scoped_commands: dict[str, tuple[str, Any]] | None = None,
    owns: Callable[[str], bool] | None = None,
    scoped_owns: tuple[Callable[[str], bool], tuple[str, Any]] | None = None,
    backup: bool = True,
    ours: dict[str, Any] | None = None,
) -> None:
    """Take our hooks out of ``path``, and drop its backup if only ours is in it.

    ``backup=False`` leaves the backup alone, for a change smaller than an
    uninstall. ``ours`` names top-level settings install itself writes
    beside the hooks, which do not count as the user's.
    """
    if backup:
        _remove_backup_of_ours(
            path, owned_commands, boundary, report, dry_run=dry_run,
            scoped_commands=scoped_commands, owns=owns, scoped_owns=scoped_owns,
        )
    if not install_plan.exists(path) or not _safe_path(path, boundary, report):
        return
    raw = _read_text(path, report)
    if raw is None:
        return
    data = _parse_jsonc(path, raw, report)
    if data is None:
        return
    expected, paths = _clean_hook_data(
        data, owned_commands, scoped_commands, owns=owns, scoped_owns=scoped_owns
    )
    if not paths:
        return
    try:
        rewritten = _remove_jsonc_paths(raw, paths)
        reparsed = json.loads(skills._strip_jsonc(rewritten))
    except (IndexError, KeyError, RecursionError, ValueError, json.JSONDecodeError) as exc:
        report.skipped_paths.append(f"{path} (safe hook edit failed; left unchanged: {exc})")
        return
    if reparsed != expected:
        report.skipped_paths.append(f"{path} (safe hook edit did not validate; left unchanged)")
        return
    _write_or_drop(
        path,
        rewritten,
        boundary,
        report,
        detail="remove code-review-graph hook entries",
        dry_run=dry_run,
        ours=ours,
    )


def _holds_nothing(value: Any, *, none_too: bool = False) -> bool:
    """True for ``{}``, ``[]``, or objects and lists made only of those.

    ``none_too`` also counts an empty value, which is how YAML reads a key
    with nothing under it (``mcp_servers:``).
    """
    if isinstance(value, dict):
        return all(_holds_nothing(item, none_too=none_too) for item in value.values())
    if isinstance(value, list):
        return all(_holds_nothing(item, none_too=none_too) for item in value)
    return none_too and value is None


def _nothing_left(path: Path, text: str, ours: dict[str, Any] | None = None) -> bool:
    """True when ``text`` holds no setting and no comment.

    A comment is the user's, so a file with one is never empty: JSON with a
    comment does not parse here, and a ``#`` anywhere in TOML or YAML counts
    as one. Text that does not parse is not empty either.
    """
    if not text.strip():
        return True
    suffix = path.suffix.lower()
    if suffix in (".yaml", ".yml"):
        import yaml  # type: ignore[import-untyped]

        try:
            parsed = yaml.safe_load(text)
        except yaml.YAMLError:
            return False
        return "#" not in text and _holds_nothing(parsed, none_too=True)
    try:
        if suffix == ".toml":
            return "#" not in text and _holds_nothing(tomllib.loads(text))
        data = json.loads(text)
    except (ValueError, RecursionError):  # JSON and TOML errors are ValueErrors
        return False
    if ours and isinstance(data, dict):
        data = {
            key: value for key, value in data.items()
            if not (key in ours and ours[key] == value)
        }
    return _holds_nothing(data)


def _write_or_drop(
    path: Path,
    text: str,
    boundary: Path,
    report: UninstallReport,
    *,
    detail: str,
    dry_run: bool,
    ours: dict[str, Any] | None = None,
) -> None:
    """Write ``text`` back, or remove the file when install made it and nothing is left.

    Removed only when the install record says install created the file, Git
    does not track it, and ``text`` holds no setting and no comment, such as
    ``{"mcpServers": {}}``. Anything else is written back as before, so a
    file the user made is never removed, even an empty one.
    """
    if os.path.abspath(path) in report.install_only and _nothing_left(path, text, ours):
        _remove_file(
            path, boundary, report, dry_run=dry_run,
            detail="remove file install wrote, as nothing else was in it",
        )
        return
    _write_text(path, text, report, detail=detail, dry_run=dry_run)


def _install_only_files(repo_root: Path) -> list[str]:
    """The files the install record lists that Git does not track, repo-relative.

    Empty when there is no record, or Git cannot say: then nothing is removed
    that would not have been removed before the record existed.
    """
    listed = install_manifest.read(repo_root)
    if not listed:
        return []
    try:
        result = run_git(
            ["--literal-pathspecs", "ls-files", "-z", "--", *listed],
            capture_output=True,
            cwd=str(repo_root),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    tracked = {os.fsdecode(path) for path in result.stdout.split(b"\0") if path}
    return [path for path in listed if path not in tracked]


def _prune_install_folders(repo_root: Path, relative_files: Sequence[str]) -> None:
    """Remove the folders install wrote into, deepest first, when they are empty."""
    folders: set[Path] = set()
    for relative in relative_files:
        parent = (repo_root / relative).parent
        while parent != repo_root and _is_lexical_child(parent, repo_root):
            folders.add(parent)
            parent = parent.parent
    for folder in sorted(folders, key=lambda item: len(item.parts), reverse=True):
        _prune_empty_directory(folder, repo_root)


def _remove_file(
    path: Path,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
    detail: str = "remove owned file",
) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if not _safe_path(path, boundary, report):
        return
    if dry_run:
        _record_remove(report, path, detail, True)
        return
    try:
        path.unlink()
    except OSError as exc:
        report.errors.append(f"{path}: remove failed ({exc})")
        return
    _record_remove(report, path, detail, False)


def _remove_tree(
    path: Path,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    if not path.exists() and not path.is_symlink():
        return
    if not _safe_path(path, boundary, report):
        return
    if not path.is_dir():
        report.skipped_paths.append(f"{path} (expected an owned directory; left unchanged)")
        return
    if dry_run:
        _record_remove(report, path, "remove owned directory", True)
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        report.errors.append(f"{path}: remove failed ({exc})")
        return
    _record_remove(report, path, "remove owned directory", False)


def _prune_empty_directory(path: Path, boundary: Path) -> None:
    if not path.is_dir() or path.is_symlink() or not _is_lexical_child(path, boundary):
        return
    try:
        path.rmdir()
    except OSError:
        return


def _remove_skill_file(
    path: Path,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    existed = path.exists()
    _remove_file(path, boundary, report, dry_run=dry_run, detail="remove generated skill")
    if existed and not dry_run and not path.exists():
        _prune_empty_directory(path.parent, boundary)


def _join_without_instruction(before: str, after: str) -> str:
    """Close the gap a removed instruction block leaves behind.

    The text on either side is kept. Only the whitespace at the seam is
    normalised, so removing a block from the middle of a file does not leave a
    pile of blank lines where it used to be.
    """
    if not after.strip():
        # The block ran to the end, which is where install appends it.
        return before.rstrip() + ("\n" if before.strip() else "")
    if not before.strip():
        return after.lstrip("\n")
    return before.rstrip("\n") + "\n\n" + after.lstrip("\n")


def _remove_instruction(
    path: Path,
    boundary: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    """Strip every generated instruction block from a file.

    Only text that exactly equals a block this project generated is removed, so
    a section someone edited by hand survives and is reported instead. Blocks
    written before the closing marker existed have no end boundary, which is why
    nothing here searches for one: their full recorded text is the boundary.
    Matching every known variant means a block from any past release comes out,
    not just one written by the running version (#314).
    """
    if not path.exists() or not _safe_path(path, boundary, report):
        return
    raw = _read_text(path, report)
    if raw is None:
        return

    rewritten = raw
    # Longest first, so removing a short variant cannot strand the tail of a
    # longer one that contains it. The loop also clears duplicate blocks that
    # older releases stacked up (#558).
    for known in skills._known_instruction_sections():
        while (index := rewritten.find(known)) >= 0:
            rewritten = _join_without_instruction(
                rewritten[:index], rewritten[index + len(known) :]
            )

    if rewritten == raw:
        if skills._CLAUDE_MD_SECTION_MARKER in raw:
            report.skipped_paths.append(
                f"{path} (marked instruction section differs from a known installed section; "
                "left unchanged)"
            )
        return

    if skills._CLAUDE_MD_SECTION_MARKER in rewritten:
        # One block was generated and another was edited. Remove what this
        # project owns and name the file so the user can deal with the rest.
        report.skipped_paths.append(
            f"{path} (a further marked instruction section differs from a known "
            "installed section; left unchanged)"
        )

    if rewritten:
        _write_text(
            path,
            rewritten,
            report,
            detail="remove code-review-graph instruction section",
            dry_run=dry_run,
        )
    else:
        _remove_file(
            path,
            boundary,
            report,
            dry_run=dry_run,
            detail="remove generated instruction file",
        )


def _resolve_git_hook(repo_root: Path, name: str = "pre-commit") -> Path:
    try:
        result = run_git(
            ["rev-parse", "--git-path", "hooks"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is not None and result.returncode == 0 and result.stdout.strip():
        return repo_root / result.stdout.strip() / name
    return repo_root / ".git" / "hooks" / name


def _strip_git_hook_blocks(raw: str) -> tuple[str, bool]:
    """Cut out every pre-commit block this project has ever written.

    Marked blocks are removed between their begin and end markers; blocks from
    releases that predate the markers are matched by their full recorded text,
    longest first. Nothing infers a block's extent from the shell inside it:
    the body nests an ``if``/``elif``/``else`` in an outer ``if``, so a rule
    such as "stop at the first ``fi``" leaves the outer ``fi`` behind and the
    hook becomes a syntax error that breaks every later ``git commit``.

    An unbalanced marker pair removes nothing at all: matching the body by its
    legacy text there would strip it and leave the orphan marker line sitting
    in the user's hook, which is neither a removal nor a refusal.
    """
    if (
        skills._GIT_HOOK_BEGIN_MARKER in raw
        and not skills._git_hook_markers_balanced(raw)
    ):
        return raw, False
    text = raw
    removed = False
    while (span := skills._git_hook_block_span(text)) is not None:
        begin, end = span
        text = text[:begin] + text[end:]
        removed = True
    for block in skills._known_git_hook_blocks():
        while block in text:
            text = text.replace(block, "", 1)
            removed = True
    return text, removed


def _remove_git_hook(
    repo_root: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    path = _resolve_git_hook(repo_root)
    if not path.exists() or not _safe_path(path, repo_root, report):
        # A symlinked or out-of-boundary hook is reported by ``_safe_path`` and
        # left exactly as it is; rewriting through a link is not ours to do.
        return
    raw = _read_text(path, report)
    if raw is None:
        return
    if _GIT_HOOK_MARKER not in raw and skills._GIT_HOOK_BEGIN_MARKER not in raw:
        # The hook is entirely the user's own.
        return
    if (
        skills._GIT_HOOK_BEGIN_MARKER in raw
        and not skills._git_hook_markers_balanced(raw)
    ):
        # Refused, exactly as documented: with no end marker there is no
        # trustworthy boundary, and stripping a guess leaves an orphan marker
        # line behind. Reported once, as left unchanged, and nothing is written.
        report.skipped_paths.append(
            f"{path} (a code-review-graph begin marker has no matching end marker; "
            "left unchanged)"
        )
        return

    new_text, removed = _strip_git_hook_blocks(raw)
    if not removed:
        report.skipped_paths.append(
            f"{path} (marked pre-commit block differs from a known installed block; "
            "left unchanged)"
        )
        return
    detail = "remove code-review-graph hook block"
    if _GIT_HOOK_MARKER in new_text or skills._GIT_HOOK_BEGIN_MARKER in new_text:
        # One block was generated and another was edited by hand. Take out what
        # this project owns and say so on the edit itself: the file was changed,
        # so listing it as "left unchanged" as well would contradict that.
        detail = (
            "remove code-review-graph hook block (a further block, edited by "
            "hand, stays)"
        )

    _rewrite_or_remove_hook(path, new_text, repo_root, report, detail=detail, dry_run=dry_run)


def _rewrite_or_remove_hook(
    path: Path,
    new_text: str,
    repo_root: Path,
    report: UninstallReport,
    *,
    detail: str,
    dry_run: bool,
) -> None:
    """Write back what is left of a hook, or delete it when only a shebang remains."""
    meaningful = [
        line
        for line in new_text.splitlines()
        if line.strip() and not line.strip().startswith("#!")
    ]
    if meaningful:
        _write_text(
            path,
            new_text.rstrip("\n") + "\n",
            report,
            detail=detail,
            dry_run=dry_run,
        )
    else:
        _remove_file(
            path,
            repo_root,
            report,
            dry_run=dry_run,
            detail="remove hook containing only code-review-graph",
        )


def _remove_git_sync_hooks(
    repo_root: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    """Cut the marked sync block out of post-checkout, post-merge and post-rewrite."""
    begin_marker = skills._GIT_SYNC_HOOK_BEGIN_MARKER
    end_marker = skills._GIT_SYNC_HOOK_END_MARKER
    for name in skills._GIT_SYNC_HOOK_NAMES:
        path = _resolve_git_hook(repo_root, name)
        if not path.exists() or not _safe_path(path, repo_root, report):
            continue
        raw = _read_text(path, report)
        if raw is None or begin_marker not in raw:
            continue
        if not skills._git_hook_markers_balanced(raw, begin_marker, end_marker):
            report.skipped_paths.append(
                f"{path} (a code-review-graph begin marker has no matching end marker; "
                "left unchanged)"
            )
            continue
        text = raw
        while (span := skills._git_hook_block_span(text, 0, begin_marker, end_marker)):
            begin, end = span
            text = text[:begin] + text[end:]
        _rewrite_or_remove_hook(
            path,
            text,
            repo_root,
            report,
            detail="remove code-review-graph hook block",
            dry_run=dry_run,
        )


def _remove_gitignore(
    repo_root: Path,
    report: UninstallReport,
    *,
    dry_run: bool,
) -> None:
    path = repo_root / ".gitignore"
    if not path.exists() or not _safe_path(path, repo_root, report):
        return
    try:
        # Bytes, not text mode, so CRLF line endings come back unchanged.
        raw = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        report.errors.append(f"{path}: read failed ({exc})")
        return
    # The block ``install --gitignore`` writes (#471). Only its own lines go.
    without_block, block_state = install_gitignore.remove_block(raw)
    if block_state == "edited":
        report.skipped_paths.append(
            f"{path} (code-review-graph install files block was edited by hand; "
            "left unchanged)"
        )
    lines = without_block.splitlines(keepends=True)
    rewritten: list[str] = []
    changed = block_state == "removed"
    index = 0
    while index < len(lines):
        if (
            lines[index].strip() == _GITIGNORE_BANNER
            and index + 1 < len(lines)
            and lines[index + 1].strip() in {".code-review-graph", ".code-review-graph/"}
        ):
            changed = True
            index += 2
            continue
        rewritten.append(lines[index])
        index += 1
    if not changed:
        return
    new_text = "".join(rewritten)
    if new_text.strip():
        _write_text(
            path,
            new_text,
            report,
            detail="remove installer-owned ignore block",
            dry_run=dry_run,
        )
    else:
        _remove_file(
            path,
            repo_root,
            report,
            dry_run=dry_run,
            detail="remove generated .gitignore",
        )


def _scope_for_config(
    path: Path,
    repo_root: Path,
    home: Path,
    extra_user_boundaries: Sequence[Path] = (),
) -> tuple[str, Path] | None:
    if _is_lexical_child(path, repo_root):
        return "repo", repo_root
    if _is_lexical_child(path, home):
        return "user", home
    # ``HERMES_HOME`` may relocate the Hermes Agent config outside the user's
    # home directory. That directory is then the user-scope boundary for its
    # own config, otherwise install would write a file uninstall refuses to
    # clean up.
    hermes_home = _absolute(skills._hermes_home())
    if _is_lexical_child(path, hermes_home):
        return "user", hermes_home
    # ``DSH_HOME`` can move DeepSeek Harness' patch layer out of home the same way.
    dsh_home = _absolute(skills._dsh_home())
    if _is_lexical_child(path, dsh_home):
        return "user", dsh_home
    for boundary in extra_user_boundaries:
        if _is_lexical_child(path, boundary):
            return "user", boundary
    return None


def _process_platform_configs(
    repo_root: Path,
    home: Path,
    report: UninstallReport,
    *,
    scope: str,
    dry_run: bool,
    platforms: frozenset[str] | None = None,
) -> None:
    seen: set[tuple[Path, str, str]] = set()
    active_codex_home: Path | None = None
    if platforms is None or "codex" in platforms:
        from .codex_skill import codex_home

        active_codex_home = codex_home()
    else:
        active_codex_home = None
    for platform_name, spec in skills.PLATFORMS.items():
        if platforms is not None and platform_name not in platforms:
            continue
        try:
            # ``config_paths`` lists every file install may have written for a
            # platform with more than one (MiMo Code reads two); each is swept.
            all_paths = spec.get("config_paths")
            candidates = (
                all_paths(repo_root) if all_paths else (spec["config_path"](repo_root),)
            )
            paths = list(dict.fromkeys(_absolute(candidate) for candidate in candidates))
            key = str(spec["key"])
            format_name = str(spec["format"])
        except (KeyError, OSError, TypeError, ValueError) as exc:
            report.skipped_paths.append(
                f"{platform_name} config (invalid platform specification: {exc})"
            )
            continue
        for path in paths:
            destination = _scope_for_config(
                path,
                repo_root,
                home,
                (active_codex_home,) if platform_name == "codex" and active_codex_home else (),
            )
            if destination is None:
                if path.exists():
                    report.skipped_paths.append(
                        f"{path} ({platform_name} config is outside home/repo boundary)"
                    )
                continue
            config_scope, boundary = destination
            if config_scope != scope:
                continue
            legacy_keys = tuple(str(item) for item in spec.get("legacy_keys", ()))
            for entry_key in (key, *legacy_keys):
                identity = (path, entry_key, format_name)
                if identity in seen:
                    continue
                seen.add(identity)
                if format_name == "toml":
                    _remove_toml_entry(
                        path, entry_key, boundary, report, dry_run=dry_run
                    )
                elif format_name == "yaml":
                    _remove_yaml_entry(
                        path, entry_key, boundary, report, dry_run=dry_run
                    )
                elif format_name == "dsh-patch":
                    _remove_dsh_patch_entry(path, boundary, report, dry_run=dry_run)
                elif format_name in {"object", "array"}:
                    _remove_mcp_entry(
                        path,
                        key=entry_key,
                        format_name=format_name,
                        boundary=boundary,
                        report=report,
                        dry_run=dry_run,
                    )
                else:
                    report.skipped_paths.append(
                        f"{path} ({platform_name} has unsupported config format "
                        f"{format_name!r})"
                    )


def _generated_skill_slugs() -> list[str]:
    return [filename.rsplit(".", 1)[0] for filename in skills._SKILLS]


def _qoder_skill_names(repo_root: Path, report: UninstallReport) -> list[str]:
    """Return every ``.qoder/skills`` name this project has ever installed.

    Two shapes, because two releases wrote two different things:

    * Current (#909): ``install`` copies the workflows bundled in the
      distribution, so their names come from :func:`skills.bundled_skill_names`
      — the same answer the installer acts on. A normal user repository has no
      top-level ``skills/`` directory, so deriving the list from one removed
      nothing at all.
    * Before #909: ``install`` copied the *target project's* own top-level
      ``skills/`` directory. Repositories set up by those releases still carry
      those copies, and only that directory names them, so it is still read.

    Union, not replacement: dropping the legacy source would strand the files
    an older release installed.
    """
    names: list[str] = list(skills.bundled_skill_names())
    source_skills = repo_root / "skills"
    if source_skills.is_dir() and not source_skills.is_symlink():
        try:
            candidates = list(source_skills.iterdir())
        except OSError as exc:
            report.errors.append(f"{source_skills}: list failed ({exc})")
        else:
            for candidate in candidates:
                if candidate.is_dir() and (candidate / "SKILL.md").is_file():
                    names.append(candidate.name)
    return list(dict.fromkeys(names))


def _remove_legacy_mcp_configs(
    repo_root: Path,
    home: Path,
    report: UninstallReport,
    *,
    scope: str,
    dry_run: bool,
) -> None:
    """Clean only historical paths from #491 that are absent from live specs."""
    artifacts = {
        "repo": (repo_root / ".opencode.json", repo_root),
        "user": (home / ".cursor" / "mcp.json", home),
    }
    path, boundary = artifacts[scope]
    _remove_mcp_entry(
        path,
        key="mcpServers",
        format_name="object",
        boundary=boundary,
        report=report,
        dry_run=dry_run,
    )


def _process_repo(
    repo_root: Path,
    home: Path,
    report: UninstallReport,
    *,
    keep_data: bool,
    dry_run: bool,
    platforms: frozenset[str] | None = None,
) -> None:
    # Read before anything is removed: the record lives in the data folder.
    install_only = _install_only_files(repo_root)
    created = install_manifest.created_paths(repo_root)
    untracked = {os.path.abspath(repo_root / relative) for relative in install_only}
    report.install_only = frozenset(untracked & created)
    # What install made outside the repository is dealt with in _process_user.
    prefix = os.path.abspath(repo_root) + os.sep
    report.created_outside.update(path for path in created if not path.startswith(prefix))
    try:
        _process_repo_files(
            repo_root, home, report, keep_data=keep_data, dry_run=dry_run, platforms=platforms
        )
    finally:
        report.install_only = frozenset()
        if not dry_run:
            # A file uninstall removed or cleaned is no longer install's; the
            # record goes with the data folder when that is removed.
            install_manifest.forget(repo_root, report.touched)
            # Folders install made, such as .vscode or .claude/skills, that
            # are now empty go too.
            _prune_install_folders(repo_root, install_only)


def _process_repo_files(
    repo_root: Path,
    home: Path,
    report: UninstallReport,
    *,
    keep_data: bool,
    dry_run: bool,
    platforms: frozenset[str] | None = None,
) -> None:
    _process_platform_configs(
        repo_root, home, report, scope="repo", dry_run=dry_run, platforms=platforms
    )
    if platforms is not None:
        # Platform-scoped unbind: remove only the MCP registration for the
        # selected platform(s). Shared graph data, hooks, generated skills, and
        # instruction sections are left untouched so other platforms keep
        # working. A full ``uninstall`` (no --platform) removes everything.
        return
    _remove_legacy_mcp_configs(
        repo_root,
        home,
        report,
        scope="repo",
        dry_run=dry_run,
    )

    data_paths = [
        (repo_root / ".code-review-graph", "tree"),
        (repo_root / ".code-review-graph.db", "file"),
        (repo_root / ".code-review-graph.db-wal", "file"),
        (repo_root / ".code-review-graph.db-shm", "file"),
    ]
    for path, kind in data_paths:
        if keep_data:
            if path.exists() or path.is_symlink():
                report.skipped_paths.append(f"{path} (kept by --keep-data)")
            continue
        if kind == "tree":
            _remove_tree(path, repo_root, report, dry_run=dry_run)
        else:
            _remove_file(path, repo_root, report, dry_run=dry_run)

    hook_commands = _commands(skills.generate_hooks_config(repo_root))
    hook_commands.update(_legacy_repo_hook_commands(repo_root))
    pinned = skills._is_pinned_project_hook_command
    _remove_hooks(
        repo_root / ".claude" / "settings.json",
        hook_commands,
        repo_root,
        report,
        dry_run=dry_run,
        scoped_commands=_steering_hook_scopes(),
        owns=pinned,
        scoped_owns=(skills._is_steering_hook_command, _steering_hook_scope()),
    )
    _remove_hooks(
        repo_root / ".qoder" / "settings.json",
        hook_commands,
        repo_root,
        report,
        dry_run=dry_run,
        owns=pinned,
    )
    _remove_hooks(
        repo_root / ".codebuddy" / "settings.json",
        hook_commands,
        repo_root,
        report,
        dry_run=dry_run,
        owns=pinned,
    )

    gemini_script_names = skills._GEMINI_CLI_HOOK_FILENAMES
    gemini_commands = {f"bash .gemini/hooks/{name}" for name in gemini_script_names}
    _remove_hooks(
        repo_root / ".gemini" / "settings.json",
        gemini_commands,
        repo_root,
        report,
        dry_run=dry_run,
    )
    for name in gemini_script_names:
        _remove_file(
            repo_root / ".gemini" / "hooks" / name,
            repo_root,
            report,
            dry_run=dry_run,
        )

    for root_name in (".claude", ".gemini", ".codebuddy"):
        for slug in _generated_skill_slugs():
            _remove_skill_file(
                repo_root / root_name / "skills" / slug / "SKILL.md",
                repo_root,
                report,
                dry_run=dry_run,
            )
    for name in _qoder_skill_names(repo_root, report):
        _remove_skill_file(
            repo_root / ".qoder" / "skills" / name / "SKILL.md",
            repo_root,
            report,
            dry_run=dry_run,
        )

    # Every variant is matched per file, so which section a given path was
    # written with no longer has to be worked out here.
    instruction_files = dict.fromkeys(
        (
            "CLAUDE.md",
            *skills._PLATFORM_INSTRUCTION_FILES,
            *skills._LEGACY_PLATFORM_INSTRUCTION_FILES,
        )
    )
    for relative in instruction_files:
        _remove_instruction(
            repo_root / relative,
            repo_root,
            report,
            dry_run=dry_run,
        )

    _remove_git_hook(repo_root, report, dry_run=dry_run)
    _remove_git_sync_hooks(repo_root, report, dry_run=dry_run)
    _remove_gitignore(repo_root, report, dry_run=dry_run)


def _process_user(
    reference_repo: Path,
    home: Path,
    report: UninstallReport,
    *,
    keep_data: bool,
    dry_run: bool,
    platforms: frozenset[str] | None = None,
) -> None:
    # A home config install created goes when nothing else is left in it.
    report.install_only = frozenset(report.created_outside)
    try:
        _process_user_files(
            reference_repo, home, report,
            keep_data=keep_data, dry_run=dry_run, platforms=platforms,
        )
    finally:
        report.install_only = frozenset()


def _process_user_files(
    reference_repo: Path,
    home: Path,
    report: UninstallReport,
    *,
    keep_data: bool,
    dry_run: bool,
    platforms: frozenset[str] | None = None,
) -> None:
    _process_platform_configs(
        reference_repo, home, report, scope="user", dry_run=dry_run, platforms=platforms
    )
    if platforms is not None:
        # See _process_repo: platform-scoped unbind touches MCP config only.
        return
    _remove_legacy_mcp_configs(
        reference_repo,
        home,
        report,
        scope="user",
        dry_run=dry_run,
    )

    user_data = home / ".code-review-graph"
    if keep_data:
        if user_data.exists() or user_data.is_symlink():
            report.skipped_paths.append(f"{user_data} (kept by --keep-data)")
    else:
        _remove_tree(user_data, home, report, dry_run=dry_run)

    from .codex_skill import codex_home, codex_skill_dir, owned_skill_files

    active_codex_home = codex_home()
    # ``_process_platform_configs`` already handles the active CODEX_HOME via
    # the live platform registry. Keep hook/skill cleanup in the same directory
    # and use that directory itself as the deletion boundary.
    _remove_hooks(
        active_codex_home / "hooks.json",
        _commands(skills.generate_codex_hooks_config(reference_repo))
        | _legacy_codex_hook_commands(),
        active_codex_home,
        report,
        dry_run=dry_run,
        owns=skills._is_pinned_codex_hook_command,
    )
    skill_dir = codex_skill_dir()
    for owned_path in owned_skill_files(skill_dir):
        _remove_skill_file(
            owned_path,
            active_codex_home,
            report,
            dry_run=dry_run,
        )
    if not dry_run:
        # install creates the skills root, so an empty one is ours to remove.
        try:
            skill_dir.parent.rmdir()
        except OSError:
            pass
    cursor_hooks = skills.generate_cursor_hooks_config()
    _remove_hooks(
        home / ".cursor" / "hooks.json",
        _commands(cursor_hooks),
        home,
        report,
        dry_run=dry_run,
        # install writes the version beside the hooks; it is not the user's.
        ours={"version": cursor_hooks["version"]},
    )
    for filename in skills._cursor_hook_scripts():
        _remove_file(
            home / ".cursor" / "hooks" / filename,
            home,
            report,
            dry_run=dry_run,
        )
    # Where install puts the plugin now, and ``~/.config``, where it put it
    # before it followed ``$XDG_CONFIG_HOME``.
    config_home = skills._xdg_config_home()
    for plugin, boundary in {
        skills._opencode_plugin_path(): config_home,
        home / ".config" / "opencode" / "plugins" / "crg-plugin.ts": home,
    }.items():
        _remove_file(plugin, boundary, report, dry_run=dry_run)

    hermes_skills = skills._hermes_home() / "skills" / "code-review-graph"
    for slug in _generated_skill_slugs():
        _remove_skill_file(
            hermes_skills / slug / "SKILL.md",
            hermes_skills,
            report,
            dry_run=dry_run,
        )


def _registry_repo_paths(home: Path, report: UninstallReport) -> list[Path]:
    path = home / ".code-review-graph" / "registry.json"
    if not path.exists() or not _safe_path(path, home, report):
        return []
    raw = _read_text(path, report)
    if raw is None:
        return []
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        report.skipped_paths.append(f"{path} (registry parse failed: {exc})")
        return []
    repos = data.get("repos") if isinstance(data, dict) else None
    if not isinstance(repos, list):
        report.skipped_paths.append(f"{path} (registry has no valid repos array)")
        return []
    paths: list[Path] = []
    for entry in repos:
        value = entry.get("path") if isinstance(entry, dict) else None
        if isinstance(value, str) and value:
            paths.append(Path(value).expanduser())
        data_dir = entry.get("data_dir") if isinstance(entry, dict) else None
        if isinstance(data_dir, str) and data_dir:
            report.skipped_paths.append(
                f"{Path(data_dir).expanduser()} (external data directory retained for safety)"
            )
    return paths


def _normalise_repo(path: Path, home: Path, report: UninstallReport) -> Path | None:
    lexical = _absolute(path)
    try:
        resolved = lexical.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        report.skipped_paths.append(f"{lexical} (cannot resolve repository: {exc})")
        return None
    filesystem_root = Path(resolved.anchor)
    if resolved in {filesystem_root, home.resolve(strict=False)}:
        report.skipped_paths.append(f"{resolved} (refusing unsafe repository boundary)")
        return None
    if not resolved.is_dir():
        report.skipped_paths.append(f"{resolved} (repository directory is missing)")
        return None

    from .incremental import find_repo_root

    repository_root = find_repo_root(resolved)
    if repository_root is None:
        report.skipped_paths.append(f"{resolved} (not inside a Git or SVN repository)")
        return None
    try:
        repository_root = repository_root.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        report.skipped_paths.append(f"{resolved} (cannot resolve repository root: {exc})")
        return None
    if repository_root in {Path(repository_root.anchor), home.resolve(strict=False)}:
        report.skipped_paths.append(
            f"{repository_root} (refusing unsafe repository boundary)"
        )
        return None
    return repository_root


def _normalise_platform_filter(platforms: Sequence[str] | None) -> frozenset[str] | None:
    """Return the platform keys to scope an unbind to, or ``None`` for all.

    ``None``, an empty selection, or an explicit ``"all"`` disables scoping and
    restores the full uninstall. ``"claude-code"`` is accepted as an alias for
    ``"claude"`` so the flag matches the install command's spelling.
    """
    if not platforms:
        return None
    selected: set[str] = set()
    for name in platforms:
        key = "claude" if name == "claude-code" else name
        if key == "all":
            return None
        selected.add(key)
    return frozenset(selected) or None


def run(
    *,
    repo: Path | None = None,
    all_repos: bool = False,
    keep_data: bool = False,
    keep_user_configs: bool = False,
    dry_run: bool = False,
    platforms: Sequence[str] | None = None,
) -> UninstallReport:
    """Uninstall CRG artifacts and return a precise action report.

    When ``platforms`` names one or more specific platforms, the run is scoped
    to *unbinding* those platforms: only their MCP server registration is
    removed and all graph data is preserved, regardless of ``keep_data``.
    """
    report = UninstallReport()
    home = _absolute(Path.home())
    platform_filter = _normalise_platform_filter(platforms)
    requested = [repo if repo is not None else Path.cwd()]
    if all_repos:
        requested.extend(_registry_repo_paths(home, report))

    roots: list[Path] = []
    for candidate in requested:
        normalised = _normalise_repo(Path(candidate), home, report)
        if normalised is not None and normalised not in roots:
            roots.append(normalised)

    for root in roots:
        _process_repo(
            root,
            home,
            report,
            keep_data=keep_data,
            dry_run=dry_run,
            platforms=platform_filter,
        )

    if not keep_user_configs:
        reference = roots[0] if roots else home / ".crg-uninstall-repo-sentinel"
        _process_user(
            reference,
            home,
            report,
            keep_data=keep_data,
            dry_run=dry_run,
            platforms=platform_filter,
        )
        if not dry_run:
            # A home file uninstall removed or cleaned is no longer install's.
            for root in roots:
                install_manifest.forget(root, report.touched)
    return report
