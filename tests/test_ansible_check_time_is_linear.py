"""The Ansible content check takes time in step with the size of the file.

Files under ``tasks/``, ``handlers/``, ``playbooks/`` and ``roles/``, files
named ``site.yml``, ``main.yml``, ``install.yml`` or ``deploy.yml``, and
Spring ``application.yml`` files all go through ``_is_ansible_content``.
It now reads only the first 64 KiB and looks at one line at a time, so a YAML
file full of blank lines or long runs of spaces cannot stall ``build``,
``update`` (which the hooks run), ``detect-changes`` or the MCP build tool.

Its answers are the same as before for every file it can read in full,
including the old rule that a key at column 0 counts only after a blank line.

Added in PR #1266.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import code_review_graph
from code_review_graph.graph import GraphStore
from code_review_graph.parser import (
    _ANSIBLE_MODULE_KEYS,
    _ANSIBLE_SNIFF_BYTES,
    CodeParser,
    _is_ansible_content,
)

FIXTURES = Path(__file__).parent / "fixtures"

# Each run below finishes in well under a second. The limit is wide so a slow
# CI machine never trips it; the earlier check took minutes to hours here.
_LIMIT_SECONDS = 60

# Each input starts with a list item, the only thing the check asks for before
# it looks for keys, and then holds no keys at all.
_WIDE_INPUTS = {
    "blank lines": b"- a\n" + b"\n" * 40_000,
    "blank lines with CRLF": b"- a\r\n" + b"\r\n" * 40_000,
    "lines of one space": b"- a\n" + b" \n" * 40_000,
    "lines of form feeds": b"- a\n" + b"\f\n" * 40_000,
    "lines of vertical tabs": b"- a\n" + b"\v\n" * 40_000,
    "one long run of spaces": b"- a\n" + b" " * 1_000_000 + b"x\n",
    "one long run of tabs": b"- a\n" + b"\t" * 1_000_000 + b"x\n",
    "a run of spaces split by a dash": (
        b"- a\n" + b" " * 500_000 + b"-" + b" " * 500_000 + b"x\n"
    ),
    "lines of spaces split by a dash": b"- a\n" + (b" " * 500 + b"- " + b" " * 500 + b"\n") * 400,
}


def _child_env() -> dict[str, str]:
    package_root = str(Path(code_review_graph.__file__).resolve().parent.parent)
    env = {
        k: v for k, v in os.environ.items()
        if k not in ("CRG_DATA_DIR", "CRG_REPO_ROOT", "CRG_PARSE_EXECUTOR")
    }
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (package_root, env.get("PYTHONPATH", "")) if p
    )
    return env


def _run_limited(argv: list[str], what: str, **kwargs) -> subprocess.CompletedProcess[str]:
    """Run *argv* in a child process so a slow check fails the test, not the suite."""
    kwargs.setdefault("env", _child_env())
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=_LIMIT_SECONDS, **kwargs,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"{what} did not finish within {_LIMIT_SECONDS}s")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


_PARSE_SCRIPT = r"""
import sys
from pathlib import Path
from code_review_graph.parser import CodeParser, _is_ansible_content

source = Path(sys.argv[2]).read_bytes()
print(_is_ansible_content(source))
parser = CodeParser()
for name in ("roles/web/tasks/main.yml", "src/main/resources/application.yml"):
    path = Path(sys.argv[1]) / name
    nodes, _ = parser.parse_bytes(path, source)
    print(parser.detect_language(path), bool(nodes))
"""


@pytest.mark.parametrize("shape", sorted(_WIDE_INPUTS))
def test_check_and_parse_finish_quickly_on_wide_yaml(tmp_path: Path, shape: str) -> None:
    # Bytes go through a file, not stdin, so Windows text mode cannot turn LF
    # into CRLF on the way.
    source = tmp_path / "input.yml"
    source.write_bytes(_WIDE_INPUTS[shape])
    proc = _run_limited(
        [sys.executable, "-c", _PARSE_SCRIPT, str(tmp_path), str(source)],
        f"the Ansible check on {shape}",
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
    )
    lines = proc.stdout.strip().splitlines()
    assert lines[0] == "False"
    assert lines[1].split()[0] == "ansible"
    assert lines[2].split()[0] == "spring_config"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=str(repo), check=True, capture_output=True, text=True, timeout=30,
    )


_MCP_BUILD_SCRIPT = r"""
import sys
from code_review_graph.tools.build import build_or_update_graph

result = build_or_update_graph(full_rebuild=True, repo_root=sys.argv[1], postprocess="none")
print(result.get("status"))
"""


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
def test_every_entry_point_finishes_on_a_repository_with_wide_yaml(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / ".gitignore").write_text(".code-review-graph/\n", encoding="utf-8")
    (repo / "app.py").write_text("def handler():\n    return 1\n", encoding="utf-8")
    tasks = repo / "roles" / "web" / "tasks" / "main.yml"
    config = repo / "src" / "main" / "resources" / "application.yml"
    tasks.parent.mkdir(parents=True)
    config.parent.mkdir(parents=True)
    tasks.write_bytes(_WIDE_INPUTS["blank lines"])
    config.write_bytes(_WIDE_INPUTS["one long run of spaces"])
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "first")

    cli = [sys.executable, "-m", "code_review_graph"]
    _run_limited([*cli, "build"], "build", cwd=str(repo), stdin=subprocess.DEVNULL)

    # The hooks and the watcher run ``update``; detect-changes also parses the
    # committed side of each changed file.
    tasks.write_bytes(_WIDE_INPUTS["lines of one space"])
    config.write_bytes(_WIDE_INPUTS["blank lines with CRLF"])
    _run_limited([*cli, "update"], "update", cwd=str(repo), stdin=subprocess.DEVNULL)
    _run_limited(
        [*cli, "detect-changes", "--base", "HEAD"], "detect-changes",
        cwd=str(repo), stdin=subprocess.DEVNULL,
    )

    # The MCP server parses in threads, where one slow match holds up the
    # whole process.
    env = {**_child_env(), "CRG_PARSE_EXECUTOR": "thread"}
    proc = _run_limited(
        [sys.executable, "-c", _MCP_BUILD_SCRIPT, str(repo)], "the MCP build tool",
        cwd=str(repo), env=env, stdin=subprocess.DEVNULL,
    )
    assert proc.stdout.strip().splitlines()[-1] == "ok"

    store = GraphStore(repo / ".code-review-graph" / "graph.db")
    try:
        files = {Path(f).as_posix() for f in store.get_all_files()}
    finally:
        store.close()
    assert any(f.endswith("roles/web/tasks/main.yml") for f in files), files
    assert any(f.endswith("src/main/resources/application.yml") for f in files), files


# The check as it stood before it was bounded. Only run on small inputs here,
# to show the bounded check gives the same answers.
def _earlier_check(source: bytes) -> bool:
    text = source.decode("utf-8", errors="replace")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped == "---":
            continue
        if not (line.startswith("- ") or line == "-"):
            return False
        break
    else:
        return False
    has_hosts = bool(re.search(r"^\s+hosts\s*:", text, re.MULTILINE))
    has_tasks = bool(re.search(r"^\s+tasks\s*:", text, re.MULTILINE))
    has_handlers = bool(re.search(r"^\s+handlers\s*:", text, re.MULTILINE))
    has_import_pb = bool(re.search(r"^\s+import_playbook\s*:", text, re.MULTILINE))
    has_name = bool(re.search(r"^\s+-?\s*name\s*:", text, re.MULTILINE))
    has_module = any(
        re.search(rf"^\s+{re.escape(k)}\s*:", text, re.MULTILINE)
        for k in _ANSIBLE_MODULE_KEYS
    ) or bool(re.search(r"^\s+ansible\.\w+\.\w+\s*:", text, re.MULTILINE))
    return has_hosts or has_import_pb or has_tasks or has_handlers or (has_name and has_module)


_SAMPLES: list[tuple[str, bytes, bool]] = [
    ("fqcn module", b"- name: install\n  ansible.builtin.package:\n    name: curl\n", True),
    ("play keys", b"- name: x\n  hosts: all\n  tasks:\n    - debug:\n        msg: hi\n", True),
    ("hosts first", b"- hosts: all\n  tasks:\n    - name: x\n      apt: name=y\n", True),
    ("handlers", b"- name: web\n  handlers:\n    - name: restart\n", True),
    ("import_playbook", b"- name: all\n  import_playbook: site.yml\n", True),
    ("header and comment", b"---\n# setup\n- hosts: all\n  tasks:\n    - debug:\n", True),
    ("bare dash item", b"-\n  name: x\n  command: ls\n", True),
    ("nested bare dash", b"- block:\n    -\n      name: x\n      shell: ls\n", True),
    ("dash then name", b"- block:\n    -   name: x\n        copy:\n", True),
    ("dash right before name", b"- block:\n    -name: x\n    shell: ls\n", True),
    ("space before colon", b"- name: x\n  ansible.posix.sysctl :\n    name: a\n", True),
    ("tab indent", b"- block:\n\t- name: x\n\t  shell: ls\n", True),
    ("crlf", b"- block:\r\n    - name: x\r\n      shell: ls\r\n", True),
    ("crlf play", b"- name: x\r\n  hosts: all\r\n", True),
    ("form feed indent", b"- name: x\n\fhosts: all\n", True),
    ("other collection", b"- name: x\n  community.general.ufw:\n    rule: allow\n", False),
    ("longer key", b"- name: x\n  shell_extra: ls\n", False),
    ("name only", b"- name: only a name\n  value: 1\n", False),
    ("dash before a module key", b"- block:\n    - name: x\n    - shell: ls\n", False),
    ("mapping file", b"name: CI\non: [push]\njobs:\n  test:\n    runs-on: x\n", False),
    ("plain list", b"- a\n- b\n", False),
    ("empty", b"", False),
    ("blank only", b"\n\n  \n", False),
    ("comments only", b"# a\n# b\n", False),
    ("lone dash", b"-", False),
    ("dash no space", b"-a\n  hosts: all\n", False),
    # A key at column 0 counts only when a blank line comes before it. That is
    # how the earlier check behaved, and the bounded check keeps it.
    ("tight top-level tasks", b"- name: a\n  shell: ls\n- name: b\n  copy: x\n", False),
    ("tight top-level imports", b"- import_playbook: a.yml\n- import_playbook: b.yml\n", False),
    ("module only", b"- shell: ls\n- copy: a\n", False),
    ("trailing space is not blank", b"- name: a \n- name: b\n  shell: ls\n", False),
    ("tasks split by a blank line", b"- name: a\n  shell: ls\n\n- name: b\n  copy: x\n", True),
    ("tasks split by spaces", b"- name: a\n  shell: ls\n   \n- name: b\n", True),
    ("tasks split by a CRLF blank", b"- name: a\r\n  shell: ls\r\n\r\n- name: b\r\n", True),
    ("blank line first", b"\n- name: a\n  shell: ls\n", True),
    # Only ``name`` may follow a ``-``; other keys never could.
    ("imports split by a blank line", b"- import_playbook: a\n\n- import_playbook: b\n", False),
    ("hosts at column 0 after a blank", b"- a\n\nhosts: all\n", True),
]


@pytest.mark.parametrize(
    ("source", "expected"),
    [pytest.param(s, e, id=name) for name, s, e in _SAMPLES],
)
def test_answers_match_the_earlier_check(source: bytes, expected: bool) -> None:
    assert _is_ansible_content(source) is expected
    assert _earlier_check(source) is expected


@pytest.mark.parametrize("key", sorted(_ANSIBLE_MODULE_KEYS))
def test_every_module_key_still_counts(key: str) -> None:
    source = f"- block:\n    - name: step\n      {key}:\n        a: 1\n".encode()
    assert _is_ansible_content(source) is True
    assert _earlier_check(source) is True
    longer = f"- block:\n    - name: step\n      {key}x:\n".encode()
    assert _is_ansible_content(longer) is False
    assert _earlier_check(longer) is False


def _yaml_fixtures() -> list[Path]:
    return sorted(
        p for p in FIXTURES.rglob("*")
        if p.is_file() and p.suffix.lower() in (".yml", ".yaml")
    )


@pytest.mark.parametrize("line_end", [b"\n", b"\r\n"], ids=["lf", "crlf"])
def test_fixture_answers_are_unchanged(line_end: bytes) -> None:
    fixtures = _yaml_fixtures()
    assert fixtures
    seen = {}
    for path in fixtures:
        source = path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", line_end)
        seen[path.relative_to(FIXTURES).as_posix()] = _is_ansible_content(source)
        assert _is_ansible_content(source) is _earlier_check(source), path
    assert seen["playbooks/sample_ansible_playbook.yml"] is True
    assert seen["tasks/sample_ansible_tasks.yml"] is True


def test_fixture_files_still_parse_as_ansible() -> None:
    parser = CodeParser()
    for relative in ("playbooks/sample_ansible_playbook.yml", "tasks/sample_ansible_tasks.yml"):
        path = FIXTURES / relative
        nodes, _ = parser.parse_bytes(path, path.read_bytes())
        assert nodes and {n.language for n in nodes} == {"ansible"}, relative


def test_only_the_head_of_a_file_is_checked() -> None:
    line = b"  key: value\n"
    padding = line * (_ANSIBLE_SNIFF_BYTES // len(line) + 1)
    assert len(padding) > _ANSIBLE_SNIFF_BYTES
    head = b"- name: step\n  hosts: all\n"
    short = line * (_ANSIBLE_SNIFF_BYTES // len(line) - 10)
    started = time.perf_counter()
    assert _is_ansible_content(head + padding * 100) is True
    assert _is_ansible_content(b"- name: step\n" + short + b"  hosts: all\n") is True
    assert _is_ansible_content(b"- name: step\n" + padding + b"  hosts: all\n") is False
    assert time.perf_counter() - started < _LIMIT_SECONDS
