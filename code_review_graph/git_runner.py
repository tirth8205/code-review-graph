"""Run git so that the repository it runs in cannot make it start a program.

Git reads the config of the repository it runs in, and some keys there name a
program for git to start: ``core.fsmonitor`` on most commands that look at the
work tree, ``diff.external`` and ``diff.<driver>.textconv`` on ``diff``,
``gpg.program`` when ``log.showSignature`` is on, and any hook under
``core.hooksPath`` (``git diff`` can rewrite the index, which runs
``post-index-change``). code-review-graph runs git in folders that an MCP
client or an edit hook names, so every git command goes through
:func:`run_git`. Its ``-c`` options turn those keys off, and options given on
the command line win over every config file.

``safe.bareRepository=explicit`` makes git 2.38 and later refuse a bare
repository it finds by walking up from the folder, such as a folder holding
``HEAD``, ``objects/`` and ``refs/`` committed inside a checkout. Older git
ignores the setting, so :func:`enclosing_bare_git_dir` lets callers refuse
such a folder on every version.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

#: Settings for every command.
#:
#: ``core.fsmonitor`` is empty, not ``false``: git 2.36 and later read an empty
#: value as false, and older git, which reads the value as a program to start,
#: reads an empty one as none. Older git would start a program named ``false``.
_SETTINGS = (
    "core.fsmonitor=",
    "safe.bareRepository=explicit",
    "log.showSignature=false",
)

#: Points git at a folder with no hooks in it. ``rev-parse`` is left out: it
#: never runs a hook, and ``rev-parse --git-path hooks`` has to name the folder
#: git really uses, where ``install`` writes its hooks.
_NO_HOOKS = f"core.hooksPath={os.devnull}"
_COMMANDS_WITHOUT_HOOKS = frozenset({"rev-parse"})

#: Commands that can show a diff, and the options that stop them starting a
#: program to make or filter one.
_DIFF_COMMANDS = frozenset({"diff", "log", "show"})
_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv")

#: Options before the command that take the next argument as their value.
_OPTIONS_WITH_VALUE = frozenset(
    {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"}
)


def _command_index(args: Sequence[str]) -> int | None:
    """Where the git command (``diff``, ``ls-files``...) sits in ``args``."""
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in _OPTIONS_WITH_VALUE:
            index += 2
        elif arg.startswith("-"):
            index += 1
        else:
            return index
    return None


def git_argv(args: Sequence[str]) -> list[str]:
    """The full ``git`` argv for ``args``, the arguments after ``git``."""
    args = list(args)
    at = _command_index(args)
    command = args[at] if at is not None else None
    argv = ["git", "--no-pager"]
    for setting in _SETTINGS:
        argv += ["-c", setting]
    if command not in _COMMANDS_WITHOUT_HOOKS:
        argv += ["-c", _NO_HOOKS]
    if at is not None and command in _DIFF_COMMANDS:
        args[at + 1:at + 1] = _DIFF_OPTIONS
    return argv + args


def git_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """``env`` (or this process's environment) with git's prompts and optional locks off.

    With no optional locks, ``git status`` never rewrites the index, so it
    cannot collide with the user's own git commands.
    """
    merged = dict(os.environ if env is None else env)
    merged["GIT_TERMINAL_PROMPT"] = "0"
    merged["GIT_OPTIONAL_LOCKS"] = "0"
    return merged


def run_git(
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Run ``git <args>`` with :func:`git_argv` and :func:`git_env`.

    Takes the keyword arguments of :func:`subprocess.run` and raises what it
    raises. Stdin is closed unless ``input`` or ``stdin`` is given, so git
    never waits on the caller's stdin.
    """
    if "input" not in kwargs and "stdin" not in kwargs:
        kwargs["stdin"] = subprocess.DEVNULL
    return subprocess.run(git_argv(args), env=git_env(env), **kwargs)


def _holds_git_dir(path: Path) -> bool:
    """True when ``path`` itself holds a repository: ``HEAD``, ``objects/``, ``refs/``."""
    try:
        return (
            (path / "HEAD").is_file()
            and (path / "objects").is_dir()
            and (path / "refs").is_dir()
        )
    except OSError:
        return False


def enclosing_bare_git_dir(path: Path | str) -> Path | None:
    """The bare repository git would use for ``path``, or None.

    Git walks up from ``path``. In each folder, a ``.git`` file or a ``.git``
    folder holding a repository ends the walk at a checkout. Otherwise a
    folder that itself holds a repository is a bare one, and git uses it. A
    checkout's ``.git`` is never committed, but a bare repository's files
    can be, so a clone can hold one.
    """
    start = Path(path)
    try:
        start = start.resolve()
    except (OSError, RuntimeError):  # a symlink loop: walk the path as given
        pass
    for folder in (start, *start.parents):
        dot_git = folder / ".git"
        try:
            if dot_git.is_file() or _holds_git_dir(dot_git):
                return None
        except OSError:
            return None
        if _holds_git_dir(folder):
            return folder
    return None
