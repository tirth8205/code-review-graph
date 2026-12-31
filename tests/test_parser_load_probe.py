"""Failure-mode tests for bounded tree-sitter parser loading."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_review_graph import incremental
from code_review_graph import parser as parser_module
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    parser_module._clear_parser_probe_cache()
    yield
    parser_module._clear_parser_probe_cache()


class _FakeLanguagePack:
    def __init__(self, failures: dict[str, Exception] | None = None) -> None:
        self.failures = failures or {}
        self.calls: list[str] = []

    def get_parser(self, grammar: str):
        self.calls.append(grammar)
        failure = self.failures.get(grammar)
        if failure is not None:
            raise failure
        return object()


def _completed(returncode: int = 0) -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode)


def test_successful_probe_runs_once_across_parser_instances(monkeypatch):
    probe_calls: list[str] = []
    language_pack = _FakeLanguagePack()

    def fake_run(command, **_kwargs):
        probe_calls.append(command[-1])
        return _completed()

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        parser_module.importlib,
        "import_module",
        lambda _name: language_pack,
    )

    assert all(CodeParser()._get_parser("python") is not None for _ in range(4))
    assert probe_calls == ["python"]
    assert language_pack.calls == ["python"] * 4


def test_probe_timeout_skips_only_the_failing_grammar(monkeypatch):
    probe_calls: list[str] = []
    language_pack = _FakeLanguagePack()

    def fake_run(command, **kwargs):
        grammar = command[-1]
        probe_calls.append(grammar)
        if grammar == "tsx":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return _completed()

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        parser_module.importlib,
        "import_module",
        lambda _name: language_pack,
    )

    parser = CodeParser()
    assert parser._get_parser("tsx") is None
    assert parser._get_parser("python") is not None
    assert CodeParser()._get_parser("tsx") is None
    assert probe_calls == ["tsx", "python"]
    assert language_pack.calls == ["python"]


def test_grammar_that_takes_seconds_to_load_is_used(monkeypatch):
    """A cold start on a slow disk took more than the old limit of 5 seconds."""

    def fake_run(command, **kwargs):
        if kwargs["timeout"] < 10:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return _completed()

    monkeypatch.delenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        parser_module.importlib,
        "import_module",
        lambda _name: _FakeLanguagePack(),
    )

    assert CodeParser()._get_parser("typescript") is not None


def test_probe_timeout_warning_says_what_to_do(monkeypatch, caplog):
    def fake_run(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setenv("CRG_PARSER_LOAD_TIMEOUT_SECONDS", "7")
    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert CodeParser()._get_parser("typescript") is None

    assert "for typescript: it did not load within 7 seconds" in caplog.text
    assert "CRG_PARSER_LOAD_TIMEOUT_SECONDS" in caplog.text


@pytest.mark.parametrize("file_count", [1, 9], ids=["serial", "parallel"])
def test_update_keeps_files_whose_grammar_did_not_load(
    tmp_path, monkeypatch, file_count
):
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")  # shares the probe results
    names = [f"module_{i}.py" for i in range(file_count)]
    for name in names:
        (tmp_path / name).write_text("def before():\n    pass\n", encoding="utf-8")

    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        for name in names:
            (tmp_path / name).write_text("def after():\n    pass\n", encoding="utf-8")

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "python", False)
        failed = incremental_update(tmp_path, store, changed_files=names)
        kept = {node.name for f in names for node in store.get_nodes_by_file(str(tmp_path / f))}

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "python", True)
        incremental_update(tmp_path, store, changed_files=names)
        updated = {node.name for f in names for node in store.get_nodes_by_file(str(tmp_path / f))}

    assert sorted(error["file"] for error in failed["errors"]) == names
    assert "before" in kept
    assert "after" in updated and "before" not in updated


def test_pool_worker_reports_its_own_grammar_failure(tmp_path, monkeypatch):
    """On spawn a worker probes for itself, so it says when the grammar failed."""
    source = b"def before():\n    pass\n"
    (tmp_path / "module.py").write_bytes(source)
    monkeypatch.setattr(incremental, "_PARSE_WORKER_STATE", threading.local())
    monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "python", False)

    rel_path, nodes, edges, error, fhash = incremental._parse_single_file(
        ("module.py", str(tmp_path)),
    )

    assert (rel_path, nodes, edges) == ("module.py", [], [])
    assert error == incremental._GRAMMAR_NOT_LOADED
    assert fhash == hashlib.sha256(source).hexdigest()


@pytest.mark.parametrize("file_count", [1, 9], ids=["serial", "parallel"])
def test_build_still_skips_a_language_whose_grammar_did_not_load(
    tmp_path, monkeypatch, file_count
):
    """The probe warns once; a build reports no error per file."""
    monkeypatch.setenv("CRG_PARSE_EXECUTOR", "thread")
    for i in range(file_count):
        (tmp_path / f"module_{i}.py").write_text("def f():\n    pass\n", encoding="utf-8")
    monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "python", False)

    with GraphStore(tmp_path / "graph.db") as store:
        result = full_build(tmp_path, store)

    assert result["errors"] == []
    assert result["total_nodes"] == 0


def test_update_does_not_retry_a_dependent_whose_grammar_did_not_load(
    tmp_path, monkeypatch
):
    """Each retry would wait on the same probe again, up to the whole limit."""
    (tmp_path / "lib.py").write_text("def helper():\n    pass\n", encoding="utf-8")
    (tmp_path / "app.py").write_text(
        "from lib import helper\n\n\ndef run():\n    helper()\n", encoding="utf-8",
    )
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        (tmp_path / "lib.py").write_text("def helper():\n    return 1\n", encoding="utf-8")

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "python", False)
        result = incremental_update(tmp_path, store, changed_files=["lib.py"])
        pending = json.loads(store.get_metadata("dependents_reparse_pending") or "[]")

    assert "app.py" in result["dependent_files"]
    assert sorted(error["file"] for error in result["errors"]) == ["app.py", "lib.py"]
    assert pending == []


def _csharp_pending(store: GraphStore) -> list[str]:
    return json.loads(store.get_metadata(incremental._CSHARP_PENDING_METADATA_KEY) or "[]")


def test_update_does_not_list_a_csharp_file_only_because_its_grammar_did_not_load(
    tmp_path, monkeypatch
):
    """Listed, it is parsed again in every later update, even an edit hook's."""
    (tmp_path / "a.cs").write_text("namespace N { class A { void M() {} } }\n")
    (tmp_path / "b.py").write_text("def b():\n    pass\n", encoding="utf-8")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "csharp", False)
        (tmp_path / "a.cs").write_text("namespace N { class A { void M2() {} } }\n")

        first = incremental_update(tmp_path, store, changed_files=["a.cs"])
        pending = _csharp_pending(store)
        (tmp_path / "b.py").write_text("def b2():\n    pass\n", encoding="utf-8")
        # Like an edit hook or a watch batch, which do not look for stale files.
        later = incremental_update(
            tmp_path, store, changed_files=["b.py"], reconcile_stale=False,
        )

    assert [error["file"] for error in first["errors"]] == ["a.cs"]
    assert pending == []
    assert later["errors"] == []


def test_update_keeps_a_listed_csharp_file_whose_grammar_did_not_load(
    tmp_path, monkeypatch
):
    """Its old rows are kept, so taking it off would mark its upgrade done."""
    (tmp_path / "a.cs").write_text("namespace N { class A { void M() {} } }\n")
    with GraphStore(tmp_path / "graph.db") as store:
        full_build(tmp_path, store)
        store.set_metadata(incremental._CSHARP_PENDING_METADATA_KEY, json.dumps(["a.cs"]))
        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "csharp", False)

        failed = incremental_update(tmp_path, store, changed_files=[])
        still_pending = _csharp_pending(store)

        monkeypatch.setitem(parser_module._PARSER_PROBE_RESULTS, "csharp", True)
        incremental_update(tmp_path, store, changed_files=[])
        done = _csharp_pending(store)

    assert [error["file"] for error in failed["errors"]] == ["a.cs"]
    assert still_pending == ["a.cs"]
    assert done == []


def test_watch_logs_a_grammar_failure_and_keeps_running(caplog):
    grammar = {"file": "a.ts", "error": incremental._GRAMMAR_NOT_LOADED}

    with caplog.at_level("WARNING"):
        incremental._raise_watch_update_errors({"errors": [grammar]}, "incremental update")
    assert "a.ts" in caplog.text and "rows were kept" in caplog.text

    other = {"file": "b.py", "error": "boom"}
    with pytest.raises(RuntimeError, match="b.py: boom") as raised:
        incremental._raise_watch_update_errors(
            {"errors": [grammar, other]}, "incremental update",
        )
    assert "a.ts" not in str(raised.value)


def test_nonzero_probe_skips_only_the_failing_grammar(monkeypatch):
    probe_calls: list[str] = []
    language_pack = _FakeLanguagePack()

    def fake_run(command, **_kwargs):
        grammar = command[-1]
        probe_calls.append(grammar)
        return _completed(1 if grammar == "verilog" else 0)

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        parser_module.importlib,
        "import_module",
        lambda _name: language_pack,
    )

    parser = CodeParser()
    assert parser._get_parser("verilog") is None
    assert parser._get_parser("rust") is not None
    assert probe_calls == ["verilog", "rust"]
    assert language_pack.calls == ["rust"]


def test_nonzero_probe_logs_the_subprocess_failure_reason(monkeypatch, caplog):
    def fake_run(_command, **_kwargs):
        return SimpleNamespace(
            returncode=1,
            stderr=(
                b"Traceback (most recent call last):\n"
                b"ModuleNotFoundError: No module named "
                b"'tree_sitter_language_pack'\n"
            ),
        )

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)

    with caplog.at_level("WARNING"):
        assert not parser_module._parser_load_probe_succeeds("java")

    assert (
        "Skipping unavailable tree-sitter parser for java: "
        "ModuleNotFoundError: No module named 'tree_sitter_language_pack'"
        in caplog.text
    )
    assert "pip install 'tree-sitter-language-pack>=0.3.0,<1'" in caplog.text


def test_install_hint_for_missing_language_pack():
    hint = parser_module._install_hint_for_probe_failure(
        "ModuleNotFoundError: No module named 'tree_sitter_language_pack'"
    )
    assert hint is not None
    assert "pip install" in hint
    assert "tree-sitter-language-pack" in hint


def test_install_hint_for_missing_grammar_library():
    hint = parser_module._install_hint_for_probe_failure(
        "LookupError: Could not find language library for c"
    )
    assert hint is not None
    assert "upgrade" in hint.lower() or "tree-sitter-language-pack" in hint


def test_parser_probe_env_includes_parent_language_pack_path(tmp_path, monkeypatch):
    """Probe env must surface the pack the parent process can import."""
    pack_root = tmp_path / "custom_site"
    package_dir = pack_root / "tree_sitter_language_pack"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text(
        "def get_parser(grammar):\n    return object()\n",
        encoding="utf-8",
    )

    real_module = sys.modules.get("tree_sitter_language_pack")
    monkeypatch.syspath_prepend(str(pack_root))
    monkeypatch.delitem(sys.modules, "tree_sitter_language_pack", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)

    try:
        env = parser_module._parser_probe_env()
        assert str(pack_root.resolve()) in env.get("PYTHONPATH", "").split(
            os.pathsep
        )
    finally:
        # Restore the real install so later tests (and the package import) work.
        monkeypatch.delitem(sys.modules, "tree_sitter_language_pack", raising=False)
        if real_module is not None:
            sys.modules["tree_sitter_language_pack"] = real_module
        else:
            try:
                importlib.import_module("tree_sitter_language_pack")
            except ImportError:
                pass


def test_probe_can_load_language_pack_from_user_site(tmp_path, monkeypatch):
    """Regression for --user installs hidden by Python's isolated mode."""
    base_executable = getattr(sys, "_base_executable", sys.executable)
    env = os.environ.copy()
    env["PYTHONUSERBASE"] = str(tmp_path / "user-base")
    user_site_result = subprocess.run(
        [
            base_executable,
            "-c",
            "import site; print(site.ENABLE_USER_SITE); "
            "print(site.getusersitepackages())",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    enabled, user_site = user_site_result.stdout.splitlines()
    if enabled != "True":
        pytest.skip("base interpreter has user-site packages disabled")

    user_site_path = Path(user_site)
    package_dir = user_site_path / "tree_sitter_language_pack"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text(
        "def get_parser(grammar):\n"
        "    assert grammar == 'user-site-only'\n"
        "    return object()\n",
        encoding="utf-8",
    )

    real_module = sys.modules.get("tree_sitter_language_pack")
    monkeypatch.setenv("PYTHONUSERBASE", env["PYTHONUSERBASE"])
    # Parent must resolve the user-site pack (not a preinstalled venv copy)
    # so _parser_probe_env injects that path for the child.
    monkeypatch.syspath_prepend(str(user_site_path))
    monkeypatch.delitem(sys.modules, "tree_sitter_language_pack", raising=False)
    monkeypatch.setattr(parser_module.sys, "executable", base_executable)

    try:
        assert parser_module._run_parser_load_probe("user-site-only", 5.0)
    finally:
        monkeypatch.delitem(sys.modules, "tree_sitter_language_pack", raising=False)
        if real_module is not None:
            sys.modules["tree_sitter_language_pack"] = real_module
        else:
            try:
                importlib.import_module("tree_sitter_language_pack")
            except ImportError:
                pass


def test_probe_passes_env_with_language_pack_path(monkeypatch):
    """Child probe must receive the env that includes the pack path."""
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["env"] = kwargs.get("env")
        return _completed()

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        parser_module,
        "_parser_probe_env",
        lambda: {"PYTHONPATH": "/fake/site", "PATH": "/bin"},
    )

    assert parser_module._run_parser_load_probe("python", 5.0)
    assert captured["env"] == {"PYTHONPATH": "/fake/site", "PATH": "/bin"}


def test_probe_starts_outside_the_working_folder(tmp_path, monkeypatch):
    """A build starts in the repository it parses; the probe must not import from it."""
    captured: dict[str, object] = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["cwd"] = kwargs.get("cwd")
        return _completed()

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.chdir(tmp_path)

    assert parser_module._run_parser_load_probe("python", 5.0)
    cwd = captured["cwd"]
    assert isinstance(cwd, str) and Path(cwd).is_dir()
    assert Path(cwd).resolve() != tmp_path.resolve()
    command = captured["command"]
    assert isinstance(command, list) and command[-1] == "python"
    # ``-P`` keeps the folder ``-c`` would add off ``sys.path``.
    assert command[1 : command.index("-c")] == ["-P"]


def test_expected_parent_load_failure_is_cached(monkeypatch):
    probe_calls: list[str] = []
    language_pack = _FakeLanguagePack({"zig": LookupError("missing grammar")})

    def fake_run(command, **_kwargs):
        probe_calls.append(command[-1])
        return _completed()

    monkeypatch.setattr(parser_module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        parser_module.importlib,
        "import_module",
        lambda _name: language_pack,
    )

    assert CodeParser()._get_parser("zig") is None
    assert CodeParser()._get_parser("zig") is None
    assert probe_calls == ["zig"]
    assert language_pack.calls == ["zig"]


def test_unexpected_parent_load_failure_still_surfaces(monkeypatch):
    language_pack = _FakeLanguagePack({"tsx": RuntimeError("native loader bug")})
    monkeypatch.setattr(
        parser_module.subprocess,
        "run",
        lambda *_args, **_kwargs: _completed(),
    )
    monkeypatch.setattr(
        parser_module.importlib,
        "import_module",
        lambda _name: language_pack,
    )

    with pytest.raises(RuntimeError, match="native loader bug"):
        CodeParser()._get_parser("tsx")


def test_probe_env_does_not_import_unvalidated_native_package(tmp_path, monkeypatch):
    """Finding the child import path must not execute package initialization."""
    pack_root = tmp_path / "custom_site"
    package_dir = pack_root / "tree_sitter_language_pack"
    package_dir.mkdir(parents=True)
    (package_dir / "__init__.py").write_text(
        "raise RuntimeError('unvalidated package executed in parent')\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(pack_root))
    monkeypatch.delitem(sys.modules, "tree_sitter_language_pack", raising=False)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    env = parser_module._parser_probe_env()
    assert env["PYTHONPATH"].split(os.pathsep)[0] == str(pack_root.resolve())
    assert "tree_sitter_language_pack" not in sys.modules
