"""``register``, ``unregister`` and ``repos``: the words printed and the file left behind.

Each test reads ``registry.json`` itself, as that file is what every later
command and the MCP server load.
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from code_review_graph import cli
from code_review_graph.registry import Registry

Run = Callable[..., tuple[int, str]]


@pytest.fixture
def run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> Run:
    """Run one command in this process: its exit code and stdout."""

    def _run(*argv: str) -> tuple[int, str]:
        capsys.readouterr()
        monkeypatch.setattr(sys, "argv", ["code-review-graph", *argv])
        code = 0
        try:
            cli.main()
        except SystemExit as stop:
            code = int(stop.code or 0)
        return code, capsys.readouterr().out

    return _run


@pytest.fixture
def registry_file(isolated_crg_home: Path) -> Path:
    return isolated_crg_home / "registry.json"


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    return _repo(tmp_path, "shop")


@pytest.fixture
def bank(tmp_path: Path) -> Path:
    return _repo(tmp_path, "bank")


def _repo(folder: Path, name: str) -> Path:
    root = folder.resolve() / name
    (root / ".git").mkdir(parents=True)
    return root


def _entries(registry_file: Path) -> list[dict[str, str]]:
    return json.loads(registry_file.read_text(encoding="utf-8"))["repos"]


def test_register_prints_the_path_and_writes_the_registry(
    run: Run, shop: Path, registry_file: Path,
) -> None:
    assert run("register", str(shop), "--alias", "store") == (
        0, f"Registered: {shop} (alias: store)\n",
    )
    assert registry_file.read_text(encoding="utf-8") == (
        "{\n"
        '  "repos": [\n'
        "    {\n"
        f'      "path": {json.dumps(str(shop), ensure_ascii=False)},\n'
        '      "alias": "store"\n'
        "    }\n"
        "  ]\n"
        "}\n"
    )


def test_a_repository_needs_no_alias(run: Run, shop: Path, registry_file: Path) -> None:
    assert run("register", str(shop)) == (0, f"Registered: {shop}\n")
    assert _entries(registry_file) == [{"path": str(shop)}]


def test_a_second_repository_goes_after_the_first(
    run: Run, shop: Path, bank: Path, registry_file: Path,
) -> None:
    run("register", str(shop), "--alias", "store")
    run("register", str(bank))

    assert _entries(registry_file) == [
        {"path": str(shop), "alias": "store"}, {"path": str(bank)},
    ]


def test_registering_twice_keeps_one_entry_and_its_alias(
    run: Run, shop: Path, registry_file: Path,
) -> None:
    run("register", str(shop), "--alias", "store")

    # Another spelling of the same folder, and no alias this time.
    spelled = shop / ".git" / ".."
    assert run("register", str(spelled)) == (0, f"Registered: {shop} (alias: store)\n")

    assert _entries(registry_file) == [{"path": str(shop), "alias": "store"}]


def test_registering_twice_with_a_new_alias_replaces_the_old_one(
    run: Run, shop: Path, registry_file: Path,
) -> None:
    run("register", str(shop), "--alias", "store")

    assert run("register", str(shop), "--alias", "till") == (
        0, f"Registered: {shop} (alias: till)\n",
    )

    assert _entries(registry_file) == [{"path": str(shop), "alias": "till"}]
    assert run("unregister", "store") == (1, "Not found: store\n")


def test_registering_again_keeps_the_data_folder(
    run: Run, shop: Path, tmp_path: Path, registry_file: Path,
) -> None:
    data_dir = tmp_path.resolve() / "graphs"
    Registry().set_data_dir(str(shop), str(data_dir))

    run("register", str(shop), "--alias", "store")

    assert _entries(registry_file) == [
        {"path": str(shop), "data_dir": str(data_dir), "alias": "store"},
    ]


def test_register_refuses_a_path_that_has_gone(
    run: Run, shop: Path, registry_file: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    shutil.rmtree(shop)

    assert run("register", str(shop)) == (1, "")

    assert caplog.record_tuples == [
        ("root", logging.ERROR, f"Path is not a directory: {shop}"),
    ]
    assert not registry_file.exists()


def test_register_refuses_a_folder_that_is_not_a_repository(
    run: Run, tmp_path: Path, registry_file: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    plain = tmp_path.resolve() / "notes"
    plain.mkdir()

    assert run("register", str(plain)) == (1, "")

    assert caplog.record_tuples == [(
        "root", logging.ERROR,
        "Path does not look like a repository (no .git, .svn, or .code-review-graph): "
        f"{plain}",
    )]
    assert not registry_file.exists()


def test_unregister_by_alias_leaves_the_other_repository(
    run: Run, shop: Path, bank: Path, registry_file: Path,
) -> None:
    run("register", str(shop), "--alias", "store")
    run("register", str(bank), "--alias", "vault")

    assert run("unregister", "store") == (0, "Unregistered: store\n")

    assert _entries(registry_file) == [{"path": str(bank), "alias": "vault"}]


def test_unregister_by_path(run: Run, shop: Path, registry_file: Path) -> None:
    run("register", str(shop), "--alias", "store")

    assert run("unregister", str(shop)) == (0, f"Unregistered: {shop}\n")

    assert registry_file.read_text(encoding="utf-8") == '{\n  "repos": []\n}\n'


def test_unregister_an_unknown_alias_changes_nothing(
    run: Run, shop: Path, registry_file: Path,
) -> None:
    run("register", str(shop), "--alias", "store")
    before = registry_file.read_bytes()

    assert run("unregister", "stor") == (1, "Not found: stor\n")

    assert registry_file.read_bytes() == before


def test_a_repository_that_has_gone_is_still_listed_and_can_be_removed(
    run: Run, shop: Path, registry_file: Path,
) -> None:
    run("register", str(shop))
    shutil.rmtree(shop)

    assert run("repos") == (0, f"  {shop}\n")
    assert run("unregister", str(shop)) == (0, f"Unregistered: {shop}\n")
    assert _entries(registry_file) == []


def test_repos_shows_each_alias_and_a_missing_data_folder(
    run: Run, shop: Path, bank: Path, tmp_path: Path,
) -> None:
    here, gone = tmp_path.resolve() / "here", tmp_path.resolve() / "gone"
    here.mkdir()
    run("register", str(shop), "--alias", "store")
    Registry().set_data_dir(str(shop), str(here))
    Registry().set_data_dir(str(bank), str(gone))

    assert run("repos") == (0, (
        f"  {shop}  (store)\n"
        f"    data_dir: {here}\n"
        f"  {bank}\n"
        f"    data_dir: {gone} [MISSING]\n"
    ))


def test_repos_says_how_to_add_the_first_one(run: Run, registry_file: Path) -> None:
    assert run("repos") == (0, (
        "No repositories registered.\n"
        "Use: code-review-graph register <path> [--alias name]\n"
    ))
    assert not registry_file.exists()


@pytest.mark.xfail(
    strict=True,
    reason="register gives a second repository an alias that is taken, so the alias finds only "
    "the first one and unregister drops both",
)
def test_one_alias_names_one_repository(
    run: Run, shop: Path, bank: Path, registry_file: Path,
) -> None:
    run("register", str(shop), "--alias", "main")
    run("register", str(bank), "--alias", "main")

    assert [entry.get("alias") for entry in _entries(registry_file)].count("main") == 1
