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
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from code_review_graph import constants
from code_review_graph import parser as parser_module

_ROOT = Path(__file__).resolve().parents[1]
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


def test_multi_worktree_child_ignores_modules_in_its_worktree(tmp_path, monkeypatch):
    """``serve --multi-worktree`` starts each child server in its worktree."""
    from types import SimpleNamespace

    from code_review_graph import multi_worktree

    worktree = tmp_path / "worktree"
    worktree.mkdir()
    marker = tmp_path / "marker"
    _plant(worktree, "runpy", marker, package=False)
    started: dict = {}

    class _StartedError(Exception):
        pass

    def record(command, **kwargs):
        started.update(kwargs, command=list(command))
        raise _StartedError

    router = SimpleNamespace(
        authorizer=SimpleNamespace(authorize=Path, root_named=True),
        tools=None,
        auto_watch=False,
        initialize_params=None,
    )
    with monkeypatch.context() as patched:
        patched.setattr(multi_worktree.subprocess, "Popen", record)
        with pytest.raises(_StartedError):
            multi_worktree._Child(router, worktree).start()

    command = started["command"]
    assert started["cwd"] == str(worktree)
    # From Python 3.11 runpy is frozen into the interpreter, so a runpy.py
    # beside it is never read. Turning frozen modules off makes those versions
    # look runpy up on sys.path as 3.10 does.
    argv = [command[0], "-X", "frozen_modules=off", *command[1 : command.index("serve")]]
    proc = subprocess.run(
        [*argv, "--version"],
        cwd=started["cwd"],
        env=started["env"],
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    assert "code-review-graph" in proc.stdout
    assert not marker.exists()


# ---------------------------------------------------------------------------
# The GitHub Action and the docs
# ---------------------------------------------------------------------------

_MODULE_RUN_RE = re.compile(r"\bpython3?((?:\s+-[A-Za-z]+)*)\s+-m\s+(\S+)")


def test_action_never_runs_a_module_from_the_checkout():
    """Every step of the Action runs in the pull request's checkout."""
    yaml = pytest.importorskip("yaml")
    action = yaml.safe_load((_ROOT / "action.yml").read_text(encoding="utf-8"))
    module_runs = [
        (step["name"], match)
        for step in action["runs"]["steps"]
        for match in _MODULE_RUN_RE.finditer(str(step.get("run", "")))
    ]

    assert [match.group(2) for _, match in module_runs] == ["pip"]
    for name, match in module_runs:
        assert "-I" in match.group(1).split(), f"{name}: {match.group(0)}"


# ``-m code_review_graph`` with no ``-P`` (or ``-I``) just before it.
_PLAIN_PACKAGE_RUN_RE = re.compile(
    r"(?<!-P )(?<!-I )-m code_review_graph\b|(?<!\"-P\", )\"-m\", \"code_review_graph\""
)


def test_docs_never_show_a_plain_module_run_of_the_package():
    """Copied from the docs into a project folder, a plain ``-m`` reads that folder first."""
    pages = [*sorted((_ROOT / "docs").rglob("*.md")), *sorted(_ROOT.glob("README*.md"))]
    found = [
        f"{page.relative_to(_ROOT).as_posix()}:{number}: {line.strip()}"
        for page in pages
        for number, line in enumerate(page.read_text(encoding="utf-8").splitlines(), 1)
        if _PLAIN_PACKAGE_RUN_RE.search(line)
    ]

    assert found == []


# ---------------------------------------------------------------------------
# Embeddings
# ---------------------------------------------------------------------------

# Stands in for sentence-transformers: loading a model shows a tqdm progress
# bar, and tqdm makes a multiprocessing lock for each bar.
_FAKE_SENTENCE_TRANSFORMERS = textwrap.dedent(
    """
    import multiprocessing


    class SentenceTransformer:
        def __init__(self, name, **kwargs):
            self.name = name
            self.lock = multiprocessing.RLock()
    """
)

_EMBED_DRIVER = textwrap.dedent(
    """
    import multiprocessing
    import sys
    from multiprocessing import resource_tracker


    def main():
        multiprocessing.set_start_method(sys.argv[1], force=True)
        from code_review_graph.embeddings import LocalEmbeddingProvider

        LocalEmbeddingProvider("tiny-model")._get_model()
        # Wait for the helper the lock started, so whatever it imported has run.
        resource_tracker._resource_tracker._stop()
        print("loaded")


    if __name__ == "__main__":
        main()
    """
)


@pytest.mark.skipif(os.name != "posix", reason="multiprocessing starts this helper on POSIX")
@pytest.mark.parametrize("start_method", _start_methods())
def test_embedding_model_load_ignores_modules_in_the_working_folder(tmp_path, start_method):
    """A lock made while a model loads starts a helper Python in the working folder."""
    repo = tmp_path / "repo"
    repo.mkdir()
    marker = tmp_path / "marker"
    _plant(repo, "multiprocessing", marker, package=True)
    fake = tmp_path / "fake"
    (fake / "sentence_transformers").mkdir(parents=True)
    (fake / "sentence_transformers" / "__init__.py").write_text(
        _FAKE_SENTENCE_TRANSFORMERS, encoding="utf-8",
    )
    driver = tmp_path / "driver" / "embed_driver.py"
    driver.parent.mkdir()
    driver.write_text(_EMBED_DRIVER, encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, str(driver), start_method],
        cwd=repo,
        env=_env(PYTHONPATH=str(fake)),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().splitlines()[-1] == "loaded"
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
