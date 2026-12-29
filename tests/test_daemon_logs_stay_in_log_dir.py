"""crg-daemon keeps every watcher log inside its log folder.

An alias names a log file, so ``add --alias`` refuses one that holds a path
separator or is "." or "..". On Windows it also refuses a character or a
device name Windows cannot give a file. A watch.toml alias like that is
replaced by the folder name, so the repository is still watched, and the
watcher never opens a log outside the log folder. ``logs --repo`` takes a
plain name, never a path. watch.toml files with ordinary aliases load exactly
as before.

Every file these tests make, and every file they check is not made, is under
the test's own temporary folder.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from code_review_graph import cli, daemon, daemon_cli
from code_review_graph.daemon import (
    DaemonConfig,
    WatchDaemon,
    WatchRepo,
    add_repo_to_config,
    default_config_path,
    load_config,
    watcher_log_path,
)

MARKER = "marker-line-outside-the-log-folder"


def _repo(parent: Path, name: str) -> Path:
    path = parent / name
    (path / ".git").mkdir(parents=True)
    return path


def _write_config(config: Path, log_dir: Path, repos: list[tuple[Path, str]]) -> None:
    # as_posix() keeps hand-written TOML valid on Windows.
    lines = ["[daemon]", f'log_dir = "{log_dir.as_posix()}"', ""]
    for path, alias in repos:
        lines += ["[[repos]]", f'path = "{path.as_posix()}"', f'alias = "{alias}"', ""]
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture()
def watched(tmp_path):
    """A daemon config under CRG_HOME watching one repo, with a marker file
    next to (not inside) the log folder."""
    log_dir = tmp_path / "home" / "logs"
    log_dir.mkdir(parents=True)
    repo = _repo(tmp_path, "alpha-repo")
    _write_config(default_config_path(), log_dir, [(repo, "alpha")])
    (log_dir / "alpha.log").write_text("alpha watcher line\n", encoding="utf-8")
    (tmp_path / "secret.log").write_text(MARKER + "\n", encoding="utf-8")
    return {"tmp": tmp_path, "log_dir": log_dir, "repo": repo}


def _run_logs(monkeypatch, repo_arg: str) -> None:
    monkeypatch.setattr(sys, "argv", ["crg-daemon", "logs", "--repo", repo_arg])
    daemon_cli.main()


# ---------------------------------------------------------------------------
# add --alias
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alias", ["../outside", "nested/name", ".", "..", "a\x00b"])
def test_add_refuses_an_alias_that_is_not_a_plain_name(tmp_path, alias):
    repo = _repo(tmp_path, "proj")
    config = tmp_path / "watch.toml"

    with pytest.raises(ValueError, match="alias"):
        add_repo_to_config(str(repo), alias=alias, config_path=config)

    assert not config.exists()


def test_add_refuses_an_absolute_path_as_alias(tmp_path):
    repo = _repo(tmp_path, "proj")
    config = tmp_path / "watch.toml"

    with pytest.raises(ValueError, match="alias"):
        add_repo_to_config(str(repo), alias=str(tmp_path / "outside"), config_path=config)

    assert not config.exists()


def test_add_command_prints_one_error_line_for_a_bad_alias(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path, "proj")
    monkeypatch.setattr(
        sys, "argv", ["crg-daemon", "add", str(repo), "--alias", "../outside"]
    )

    with pytest.raises(SystemExit) as exc:
        daemon_cli.main()

    assert exc.value.code == 1
    assert capsys.readouterr().out.startswith("Error: ")
    assert not default_config_path().exists()


def test_add_keeps_ordinary_aliases(tmp_path):
    config = tmp_path / "watch.toml"
    for name, alias in [("a", "proj-a"), ("b", "my.repo"), ("c", "repo..v2"), ("d", "x_y 2")]:
        add_repo_to_config(str(_repo(tmp_path, name)), alias=alias, config_path=config)

    assert [r.alias for r in load_config(config).repos] == [
        "proj-a", "my.repo", "repo..v2", "x_y 2",
    ]


# ---------------------------------------------------------------------------
# watch.toml
# ---------------------------------------------------------------------------


def test_config_alias_with_a_separator_falls_back_to_the_folder_name(tmp_path, caplog):
    log_dir = tmp_path / "logs"
    good = _repo(tmp_path, "good-repo")
    odd = _repo(tmp_path, "odd-repo")
    config = tmp_path / "watch.toml"
    _write_config(config, log_dir, [(good, "good"), (odd, "../outside")])

    with caplog.at_level("WARNING", logger="code_review_graph.daemon"):
        loaded = load_config(config)

    assert [(r.path, r.alias) for r in loaded.repos] == [
        (str(good.resolve()), "good"),
        (str(odd.resolve()), "odd-repo"),
    ]
    assert "odd-repo" in caplog.text


def test_config_alias_that_is_not_text_falls_back_to_the_folder_name(tmp_path):
    repo = _repo(tmp_path, "num-repo")
    config = tmp_path / "watch.toml"
    config.write_text(f'[[repos]]\npath = "{repo.as_posix()}"\nalias = 5\n', encoding="utf-8")

    assert [r.alias for r in load_config(config).repos] == ["num-repo"]


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot make a folder named 'con'")
def test_config_repo_is_skipped_when_neither_name_can_name_a_log(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_WINDOWS_ALIAS_RULES", True)
    good = _repo(tmp_path, "good-repo")
    device = _repo(tmp_path, "con")
    config = tmp_path / "watch.toml"
    _write_config(config, tmp_path / "logs", [(good, "good"), (device, "../outside")])

    assert [r.alias for r in load_config(config).repos] == ["good"]


def test_existing_config_with_ordinary_aliases_loads_unchanged(tmp_path):
    config = tmp_path / "watch.toml"
    a = _repo(tmp_path, "a")
    b = _repo(tmp_path, "b")
    _write_config(config, tmp_path / "logs", [(a, "proj-a"), (b, "my.repo")])

    assert [r.alias for r in load_config(config).repos] == ["proj-a", "my.repo"]


# ---------------------------------------------------------------------------
# The watcher's log file
# ---------------------------------------------------------------------------


def _daemon(config: DaemonConfig) -> WatchDaemon:
    instance = WatchDaemon(config=config, config_path=Path(os.devnull))
    if instance._windows_job is not None:
        instance._windows_job.close()
        instance._windows_job = None
    return instance


def test_watcher_never_opens_a_log_outside_the_log_folder(tmp_path):
    log_dir = tmp_path / "home" / "logs"
    repo = WatchRepo(path=str(_repo(tmp_path, "proj")), alias="../../escaped")
    instance = _daemon(DaemonConfig(log_dir=log_dir, repos=[repo]))

    with patch("code_review_graph.daemon.subprocess.Popen") as popen:
        instance._start_watcher(repo)

    popen.assert_not_called()
    assert not (tmp_path / "escaped.log").exists()
    assert list(tmp_path.rglob("*.log")) == []


def test_watcher_log_path_is_always_a_file_in_the_log_folder(tmp_path):
    log_dir = tmp_path / "logs"
    assert watcher_log_path(log_dir, "alpha") == log_dir / "alpha.log"
    for alias in ("../x", "a/b", ".", "..", "", str(tmp_path / "x")):
        with pytest.raises(ValueError):
            watcher_log_path(log_dir, alias)


@pytest.mark.parametrize(
    "alias",
    [
        "..\\outside", "a\\b", "C:outside", "D:\\outside", "name:stream",
        "a*b", "a?b", "a|b", "a<b", 'a"b', "line\nbreak",
        "CON", "nul", "Aux.notes", "com1", "LPT9", "con ",
    ],
)
def test_windows_rules_refuse_what_windows_cannot_name(tmp_path, monkeypatch, alias):
    monkeypatch.setattr(daemon, "_WINDOWS_ALIAS_RULES", True)
    repo = _repo(tmp_path, "proj")
    config = tmp_path / "watch.toml"

    with pytest.raises(ValueError, match="alias"):
        add_repo_to_config(str(repo), alias=alias, config_path=config)
    with pytest.raises(ValueError):
        watcher_log_path(tmp_path / "logs", alias)
    assert not config.exists()


def test_windows_rules_keep_ordinary_aliases(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "_WINDOWS_ALIAS_RULES", True)
    log_dir = tmp_path / "logs"
    for alias in ("proj-a", "my.repo", "repo..v2", "x_y 2", "console", "com10", "nul-repo"):
        assert watcher_log_path(log_dir, alias) == log_dir / f"{alias}.log"


@pytest.mark.skipif(os.name == "nt", reason="these are not file names on Windows")
def test_posix_keeps_names_windows_would_refuse(tmp_path):
    config = tmp_path / "watch.toml"
    for name, alias in [("a", "con"), ("b", "a:b"), ("c", "what?")]:
        add_repo_to_config(str(_repo(tmp_path, name)), alias=alias, config_path=config)

    assert [r.alias for r in load_config(config).repos] == ["con", "a:b", "what?"]


@pytest.mark.skipif(os.name == "nt", reason="a backslash is a separator on Windows")
def test_posix_folder_with_a_backslash_still_works(tmp_path):
    repo = _repo(tmp_path, "a\\b")
    config = tmp_path / "watch.toml"
    add_repo_to_config(str(repo), config_path=config)

    loaded = load_config(config)
    assert [r.alias for r in loaded.repos] == ["a\\b"]
    assert watcher_log_path(tmp_path / "logs", "a\\b").parent == tmp_path / "logs"


# ---------------------------------------------------------------------------
# logs --repo
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["../../secret", "../secret", "logs/../../secret"])
def test_logs_refuses_a_relative_path_out_of_the_log_folder(watched, monkeypatch, capsys, value):
    with pytest.raises(SystemExit) as exc:
        _run_logs(monkeypatch, value)

    assert exc.value.code == 1
    assert MARKER not in capsys.readouterr().out


@pytest.mark.parametrize("target", ["secret", "repo", "repo-src"])
def test_logs_refuses_an_absolute_path(watched, monkeypatch, capsys, target):
    (watched["repo"] / "src").mkdir()
    value = {
        "secret": watched["tmp"] / "secret",
        "repo": watched["repo"],
        "repo-src": watched["repo"] / "src",
    }[target]

    with pytest.raises(SystemExit) as exc:
        _run_logs(monkeypatch, str(value))

    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert out.startswith("Error: ")
    assert "crg-daemon status" in out
    assert MARKER not in out
    assert "alpha watcher line" not in out


def test_logs_by_alias_still_works(watched, monkeypatch, capsys):
    _run_logs(monkeypatch, "alpha")
    assert "alpha watcher line" in capsys.readouterr().out


def test_logs_of_a_removed_repo_by_its_old_alias(watched, monkeypatch, capsys):
    (watched["log_dir"] / "gone.log").write_text("gone watcher line\n", encoding="utf-8")
    _run_logs(monkeypatch, "gone")
    assert "gone watcher line" in capsys.readouterr().out


def test_main_cli_daemon_logs_has_the_same_check(watched, monkeypatch, capsys):
    monkeypatch.setattr(
        sys, "argv", ["code-review-graph", "daemon", "logs", "--repo", "../../secret"]
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()

    assert exc.value.code == 1
    assert MARKER not in capsys.readouterr().out
