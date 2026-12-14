"""Run git with the program keys in the repository's config turned off.

Git reads the config of the repository it runs in, and some keys there name a
program for git to start. code-review-graph runs git in folders that an MCP
client or an edit hook names, so every git command goes through
:func:`run_git`, which turns these off:

* ``core.fsmonitor``, which most commands that look at the work tree start
  (a user's own ``core.fsmonitor=true``, git's built-in monitor, is kept);
* ``diff.external`` and ``diff.<driver>.textconv``, on ``diff``, ``log`` and
  ``show``;
* ``gpg.program``, which ``log.showSignature`` starts;
* the hooks under ``core.hooksPath`` (``git diff`` can rewrite the index,
  which runs ``post-index-change``);
* the fetch a partial clone makes for a missing object, which starts the
  remote's ``uploadpack`` program, ``core.sshCommand`` or a credential helper.

Settings given with ``-c`` win over every config file. Other keys still
work: a ``clean`` filter that ``.git/config`` names, for one, runs when
``git diff`` reads a changed file. A clone never copies ``.git/config``, but
a ``.git`` folder can arrive some other way, such as in an unpacked archive.

``safe.bareRepository=explicit`` makes git 2.38 and later refuse a bare
repository it finds by walking up from the folder, such as one whose files
are committed inside a checkout. Older git ignores the setting, so
:func:`enclosing_bare_git_dir` lets callers refuse such a folder on every
version.
"""

from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Any, Mapping, Sequence

#: Settings for every command, after ``core.fsmonitor``.
_SETTINGS = (
    "safe.bareRepository=explicit",
    "log.showSignature=false",
)

#: ``core.fsmonitor`` off. It is empty, not ``false``: git 2.36 and later read
#: an empty value as false, and older git, which reads the value as a program
#: to start, reads an empty one as none. Older git would start a program named
#: ``false``.
_FSMONITOR_OFF = "core.fsmonitor="
#: Git's built-in monitor (git 2.36 and later), kept when the user turns it on.
_FSMONITOR_BUILTIN = "core.fsmonitor=true"

#: A hooks folder that cannot exist, as it would sit below this file. On
#: Windows ``os.devnull`` is the relative ``nul``, which git would look for in
#: the work tree. ``rev-parse`` is left out: it never runs a hook, and
#: ``rev-parse --git-path hooks`` has to name the folder git really uses,
#: where ``install`` writes its hooks.
_NO_HOOKS = "core.hooksPath=" + os.path.join(os.path.abspath(__file__), "no-hooks")
_COMMANDS_WITHOUT_HOOKS = frozenset({"rev-parse"})

#: No transport may be used, so a partial clone never fetches a missing
#: object. A ``protocol.<name>.allow`` in the repository's config wins over
#: ``protocol.allow``, so each transport is named too. ``GIT_NO_LAZY_FETCH``
#: does the same on git 2.44 and later.
_TRANSPORTS = ("file", "git", "ssh", "http", "https", "ftp", "ftps", "ext")
_NO_FETCH = (
    "protocol.allow=never",
    *(f"protocol.{name}.allow=never" for name in _TRANSPORTS),
)
_NO_FETCH_ENV = {"GIT_NO_LAZY_FETCH": "1"}
#: Commands that fetch on purpose (the benchmarks clone their repositories).
_FETCH_COMMANDS = frozenset({"clone", "fetch"})

#: Commands that can show a diff, and the options that stop them starting a
#: program to make or filter one.
_DIFF_COMMANDS = frozenset({"diff", "log", "show"})
_DIFF_OPTIONS = ("--no-ext-diff", "--no-textconv")

#: Options before the command that take the next argument as their value.
_OPTIONS_WITH_VALUE = frozenset(
    {"-c", "-C", "--git-dir", "--work-tree", "--namespace", "--config-env"}
)

#: Variables that choose the global and system config files, and the git.
_USER_CONFIG_ENV = (
    "HOME",
    "USERPROFILE",
    "XDG_CONFIG_HOME",
    "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM",
    "GIT_CONFIG_NOSYSTEM",
    "PATH",
)
_fsmonitor_settings: dict[tuple[str | None, ...], str] = {}
_fsmonitor_lock = threading.Lock()
#: Kept apart from ``subprocess.run``, so a stand-in for it (as tests use)
#: sees only the commands callers asked for.
_run_lookup = subprocess.run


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


def _command(args: Sequence[str]) -> str | None:
    at = _command_index(args)
    return args[at] if at is not None else None


def _user_turns_on_builtin_fsmonitor(env: Mapping[str, str]) -> bool:
    """True when the user's global or system config sets ``core.fsmonitor`` to true.

    The repository's own config is not read: its value may name a program.
    """
    for scope in ("--global", "--system"):
        argv = ["git", "--no-pager"]
        for setting in _SETTINGS:
            argv += ["-c", setting]
        argv += ["config", scope, "--includes", "--bool", "--get", "core.fsmonitor"]
        try:
            result = _run_lookup(
                argv,
                env=dict(env),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError, ValueError):
            return False
        if result.returncode != 1:  # 1: not set in this file, so look further
            return result.returncode == 0 and result.stdout.strip() == "true"
    return False


def _fsmonitor_setting(env: Mapping[str, str]) -> str:
    """``core.fsmonitor`` off, or git's built-in monitor if the user turned it on.

    The built-in monitor starts git itself, not a program a config names, and
    large repositories need it to stay fast. Asked once per set of config
    files for the life of the process.
    """
    key = tuple(env.get(name) for name in _USER_CONFIG_ENV)
    with _fsmonitor_lock:
        setting = _fsmonitor_settings.get(key)
    if setting is None:
        on = _user_turns_on_builtin_fsmonitor(env)
        setting = _FSMONITOR_BUILTIN if on else _FSMONITOR_OFF
        with _fsmonitor_lock:
            _fsmonitor_settings[key] = setting
    return setting


def git_argv(args: Sequence[str], env: Mapping[str, str] | None = None) -> list[str]:
    """The full ``git`` argv for ``args``, the arguments after ``git``.

    ``env`` is the environment the command runs with (default: this
    process's); it decides which global config counts as the user's own.
    """
    args = list(args)
    at = _command_index(args)
    command = args[at] if at is not None else None
    settings = [_fsmonitor_setting(os.environ if env is None else env), *_SETTINGS]
    if command not in _COMMANDS_WITHOUT_HOOKS:
        settings.append(_NO_HOOKS)
    if command not in _FETCH_COMMANDS:
        settings.extend(_NO_FETCH)
    argv = ["git", "--no-pager"]
    for setting in settings:
        argv += ["-c", setting]
    if at is not None and command in _DIFF_COMMANDS:
        args[at + 1:at + 1] = _DIFF_OPTIONS
    return argv + args


def git_env(env: Mapping[str, str] | None = None, *, fetch: bool = False) -> dict[str, str]:
    """``env`` (or this process's environment) with git's prompts and optional locks off.

    With no optional locks, ``git status`` never rewrites the index, so it
    cannot collide with the user's own git commands. Unless ``fetch`` is
    true, a partial clone does not fetch missing objects either.
    """
    merged = dict(os.environ if env is None else env)
    merged["GIT_TERMINAL_PROMPT"] = "0"
    merged["GIT_OPTIONAL_LOCKS"] = "0"
    if not fetch:
        merged.update(_NO_FETCH_ENV)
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
    merged = git_env(env, fetch=_command(args) in _FETCH_COMMANDS)
    return subprocess.run(git_argv(args, merged), env=merged, **kwargs)


def _may_hold_git_dir(path: Path) -> bool:
    """True when git could take ``path`` itself as a repository.

    Git's own test wants a ``HEAD`` that names a ref or a commit, and
    ``objects`` and ``refs`` it may enter, looked up in the folder a
    ``commondir`` file names when there is one. This test is looser, so it
    says yes wherever git does: a ``HEAD`` entry of any kind, even a symlink
    to nothing, with ``objects`` and ``refs`` entries of any kind, or with a
    ``commondir`` entry. ``GIT_OBJECT_DIRECTORY`` stands in for ``objects``,
    as it does in git.
    """
    if not os.path.lexists(path / "HEAD"):
        return False
    if os.path.lexists(path / "commondir"):
        return True
    has_objects = os.path.lexists(path / "objects") or bool(os.environ.get("GIT_OBJECT_DIRECTORY"))
    return has_objects and os.path.lexists(path / "refs")


def enclosing_bare_git_dir(path: Path | str) -> Path | None:
    """The bare repository git could use for ``path``, or None.

    Git walks up from ``path``. In each folder, a ``.git`` file or a ``.git``
    folder holding a repository ends the walk at a checkout. Otherwise a
    folder that itself holds a repository is a bare one, and git uses it. A
    checkout's ``.git`` is never committed, but a bare repository's files
    can be, so a clone can hold one.

    Both tests use :func:`_may_hold_git_dir`, which is looser than git. For
    the bare folder that errs towards refusing. For ``.git`` it could end the
    walk where git goes on, but git never checks out a ``.git`` entry, so
    such a folder did not come from a clone.
    """
    start = Path(path)
    try:
        start = start.resolve()
    except (OSError, RuntimeError):  # a symlink loop: walk the path as given
        pass
    for folder in (start, *start.parents):
        dot_git = folder / ".git"
        try:
            checkout = dot_git.is_file() or (dot_git.is_dir() and _may_hold_git_dir(dot_git))
        except OSError:  # git cannot read it either, and goes on
            checkout = False
        if checkout:
            return None
        if _may_hold_git_dir(folder):
            return folder
    return None
