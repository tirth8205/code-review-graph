"""Building a repository never imports Python modules from that repository.

The grammar probe, the parse workers, and the commands that hooks, MCP entries
and the daemon run all start a fresh Python. Started with ``-c``, or with
``-m`` and no ``-P``, a fresh Python looks in its working folder before
site-packages, and these processes start in the repository being parsed. A
module file that repository ships (``tree_sitter_language_pack.py``,
``multiprocessing/__init__.py``, ``code_review_graph/__init__.py``) would then
run in place of the installed one.

Each test plants such files, each of which writes a marker when imported, and
checks that the work still gets done and that no marker appears.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from code_review_graph import constants
from code_review_graph import parser as parser_module

_SOURCE_FILES = 10  # enough for the parallel path (it starts at 8 files)


def _plant(repo: Path, dotted: str, marker: Path, *, package: bool) -> None:
    """Write a module at ``dotted`` in ``repo`` that creates ``marker`` on import."""
    parts = dotted.split(".")
    if package:
        target = repo.joinpath(*parts, "__init__.py")
    else:
        target = repo.joinpath(*parts[:-1], parts[-1] + ".py")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        f"open({str(marker)!r}, 'a').close()\n",
        encoding="utf-8",
    )


def _write_sources(repo: Path, count: int = _SOURCE_FILES) -> None:
    pkg = repo / "app"
    pkg.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (pkg / f"mod{index}.py").write_text(
            f"def f{index}():\n    return {index}\n",
            encoding="utf-8",
        )


def _env(**extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"PYTHONSAFEPATH", "CRG_SERIAL_PARSE", "CRG_PARSE_EXECUTOR"}
    }
    env.update(extra)
    return env


# ---------------------------------------------------------------------------
# The grammar probe
# ---------------------------------------------------------------------------


@pytest.fixture()
def _fresh_probe_cache():
    parser_module._clear_parser_probe_cache()
    yield
    parser_module._clear_parser_probe_cache()


@pytest.mark.usefixtures("_fresh_probe_cache")
@pytest.mark.parametrize(
    ("dotted", "package"),
    [
        pytest.param("tree_sitter_language_pack", False, id="pack-module"),
        pytest.param("tree_sitter_language_pack", True, id="pack-package"),
        pytest.param("tree_sitter", True, id="tree-sitter-package"),
    ],
)
def test_grammar_probe_ignores_modules_in_the_working_folder(
    tmp_path, monkeypatch, dotted, package
):
    pytest.importorskip("tree_sitter_language_pack")
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "marker"
    _plant(repo, dotted, marker, package=package)
    monkeypatch.chdir(repo)

    assert parser_module._run_parser_load_probe("python", 60.0), (
        parser_module._PARSER_PROBE_FAILURE_DETAILS.get("python")
    )
    assert not marker.exists()


# ---------------------------------------------------------------------------
# The parse workers
# ---------------------------------------------------------------------------

# Run as a file, so the driver itself does not put the repository on sys.path;
# only the processes the build starts could.
_BUILD_DRIVER = textwrap.dedent(
    """
    import json
    import multiprocessing
    import sys
    from pathlib import Path


    def main():
        start_method, repo, db, mode = sys.argv[1:5]
        multiprocessing.set_start_method(start_method, force=True)
        from code_review_graph.graph import GraphStore
        from code_review_graph.incremental import full_build, incremental_update

        repo = Path(repo)
        store = GraphStore(db)
        try:
            if mode == "update":
                full_build(repo, store)
                for index in range(10):
                    (repo / "app" / f"mod{index}.py").write_text(
                        f"def g{index}():\\n    return {index}\\n", encoding="utf-8"
                    )
                changed = [f"app/mod{index}.py" for index in range(10)]
                result = incremental_update(repo, store, changed_files=changed)
            else:
                result = full_build(repo, store)
            names = sorted(
                row[0] for row in store._conn.execute(
                    "SELECT name FROM nodes WHERE kind = 'Function'"
                )
            )
        finally:
            store.close()
        print(json.dumps({"errors": result.get("errors", []), "functions": names}))


    if __name__ == "__main__":
        main()
    """
)


def _start_methods() -> list[str]:
    import multiprocessing

    methods = ["spawn"]
    if "forkserver" in multiprocessing.get_all_start_methods():
        methods.append("forkserver")
    return methods


@pytest.mark.parametrize("mode", ["full", "update"])
@pytest.mark.parametrize("start_method", _start_methods())
def test_parse_workers_ignore_modules_in_the_working_folder(tmp_path, start_method, mode):
    repo = tmp_path / "repo"
    _write_sources(repo)
    marker = tmp_path / "marker"
    _plant(repo, "multiprocessing", marker, package=True)
    driver_dir = tmp_path / "driver"
    driver_dir.mkdir()
    driver = driver_dir / "build_driver.py"
    driver.write_text(_BUILD_DRIVER, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(driver), start_method, str(repo), str(tmp_path / "graph.db"), mode],
        cwd=repo,
        env=_env(CRG_PARSE_EXECUTOR="process", CRG_PARSE_WORKERS="2"),
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert proc.returncode == 0, proc.stderr
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["errors"] == []
    prefix = "g" if mode == "update" else "f"
    assert sorted(result["functions"]) == sorted(f"{prefix}{i}" for i in range(_SOURCE_FILES))
    assert not marker.exists()


# ---------------------------------------------------------------------------
# The commands install writes
# ---------------------------------------------------------------------------


def test_cli_launcher_never_runs_a_same_named_package_in_the_working_folder(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "marker"
    _plant(repo, "code_review_graph", marker, package=True)
    _plant(repo, "code_review_graph.__main__", marker, package=False)

    proc = subprocess.run(
        [sys.executable, *constants.python_cli_args(), "--version"],
        cwd=repo,
        env=_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    assert "code-review-graph" in proc.stdout
    assert not marker.exists()


def test_launchers_never_use_a_bare_module_run(monkeypatch):
    from code_review_graph import skills

    monkeypatch.setattr(skills, "_in_poetry_project", lambda: False)
    monkeypatch.setattr(skills, "_in_uv_project", lambda: False)
    monkeypatch.setattr(skills, "_running_from_uv_tool", lambda: False)
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)

    bare = [sys.executable, "-m", "code_review_graph"]
    expected = [sys.executable, *constants.python_cli_args()]
    assert skills._detect_cli_launcher() == expected
    assert skills._hook_launcher() == expected
    command, args = skills._detect_serve_command()
    assert [command, *args] == [*expected, "serve"]
    assert [command, *args][:3] != bare
    if sys.version_info >= (3, 11):
        assert expected[1:4] == ["-P", "-m", "code_review_graph"]
    else:
        assert expected[1] == "-c"


@pytest.mark.skipif(shutil.which("sh") is None, reason="hooks run in a POSIX shell")
def test_generated_hook_command_never_runs_a_same_named_package(tmp_path, monkeypatch):
    from code_review_graph import skills

    monkeypatch.setattr(skills, "_in_poetry_project", lambda: False)
    monkeypatch.setattr(skills, "_in_uv_project", lambda: False)
    monkeypatch.setattr(skills, "_running_from_uv_tool", lambda: False)
    monkeypatch.delenv("UV_PROJECT_ENVIRONMENT", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "marker"
    _plant(repo, "code_review_graph", marker, package=True)
    _plant(repo, "code_review_graph.__main__", marker, package=False)

    program = skills._hook_program()
    proc = subprocess.run(
        ["sh", "-c", f"if {program.guard}; then {program.command} --version; fi"],
        cwd=repo,
        env=_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    assert "code-review-graph" in proc.stdout
    assert not marker.exists()


def test_edit_hook_update_ignores_modules_in_the_edited_repo(tmp_path):
    repo = tmp_path / "repo"
    _write_sources(repo)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marker = tmp_path / "marker"
    _plant(repo, "code_review_graph", marker, package=True)
    _plant(repo, "tree_sitter_language_pack", marker, package=False)
    _plant(repo, "multiprocessing", marker, package=True)
    edited = repo / "app" / "mod0.py"

    proc = subprocess.run(
        [sys.executable, *constants.python_cli_args(), "hook-update"],
        cwd=repo,
        input=json.dumps({"cwd": str(repo), "tool_input": {"file_path": str(edited)}}),
        env=_env(HOME=str(tmp_path), CRG_PARSE_EXECUTOR="process", CRG_PARSE_WORKERS="2"),
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert proc.returncode == 0, proc.stderr
    assert (repo / ".code-review-graph" / "graph.db").exists()
    assert not marker.exists()


def test_module_run_from_an_older_entry_drops_the_working_folder(tmp_path):
    """MCP entries and hooks written before ``-P`` run ``python -m`` in the repo."""
    repo = tmp_path / "repo"
    _write_sources(repo, count=2)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    marker = tmp_path / "marker"
    _plant(repo, "tree_sitter_language_pack", marker, package=False)

    proc = subprocess.run(
        [sys.executable, "-m", "code_review_graph", "build", "--repo", str(repo), "-q"],
        cwd=repo,
        env=_env(HOME=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=300,
    )

    assert proc.returncode == 0, proc.stderr
    assert not marker.exists()


# ---------------------------------------------------------------------------
# The daemon
# ---------------------------------------------------------------------------


@pytest.fixture()
def _daemon(tmp_path):
    from code_review_graph.daemon import DaemonConfig, WatchDaemon, WatchRepo, save_config

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    config = DaemonConfig(
        session_name="test-sess",
        log_dir=tmp_path / "logs",
        poll_interval=1,
        repos=[WatchRepo(path=str(repo), alias="alpha")],
    )
    config_file = tmp_path / "watch.toml"
    save_config(config, config_file)
    daemon = WatchDaemon(config=config, config_path=config_file)
    if daemon._windows_job is not None:
        daemon._windows_job.close()
        daemon._windows_job = None
    return daemon


def test_daemon_fallback_commands_never_use_a_bare_module_run(_daemon, monkeypatch):
    from code_review_graph import daemon as daemon_module

    calls: list[list[str]] = []

    class _Proc:
        pid = 4242
        returncode = 0
        stderr = ""

        def poll(self):
            return None

    def fake_popen(cmd, **_kwargs):
        calls.append(list(cmd))
        return _Proc()

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        return _Proc()

    monkeypatch.setattr(daemon_module.shutil, "which", lambda _name: None)
    monkeypatch.setattr(daemon_module.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(daemon_module.subprocess, "run", fake_run)
    monkeypatch.setattr(_daemon, "_existing_watcher", lambda _repo: None)

    repo = _daemon._config.repos[0]
    _daemon._initial_build(repo)
    _daemon._start_watcher(repo)

    expected = [sys.executable, *constants.python_cli_args()]
    assert [cmd[: len(expected)] for cmd in calls] == [expected, expected]
    assert [cmd[len(expected)] for cmd in calls] == ["build", "watch"]
