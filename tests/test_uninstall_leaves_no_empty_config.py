"""Uninstall removes a config file install created, and only that.

After ``install`` and then ``uninstall`` on a machine that had no config for
a platform, ten platforms were left with an empty one in the home folder,
such as ``{"mcpServers": {}}`` in ``~/.qwen/settings.json``. Uninstall now
removes a file when the install record says install created it and nothing
is left in it: no setting and no comment.

The other half matters more: a config file the user made is never removed,
even an empty one, on any platform. Before this, an empty untracked
``.mcp.json`` the user had made in the repository was deleted.

The first half ran only in the opt-in ``platform_lifecycle`` suite before, as
an expected failure for ten platforms. These run in the default suite.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from code_review_graph import install_manifest, install_plan, uninstall
from tests.test_platform_lifecycle import (
    ENTRY_NAME,
    EXPECTATIONS,
    PLATFORM_KEYS,
    PlatformExpectation,
    Sandbox,
    run_install,
    run_uninstall,
    sandbox,  # noqa: F401  (a fixture)
    snapshot,
)

# An empty config as a user might make it, by the platform's file format.
EMPTY_BY_FORMAT: dict[str, list[str]] = {
    "object": ["", "{}\n", '{\n  "%(key)s": {}\n}\n'],
    "array": ["", "{}\n", '{\n  "%(key)s": []\n}\n'],
    "toml": ["", "\n"],
    "yaml": ["", "%(key)s:\n"],
    "dsh-patch": ["", "[]\n"],
}

EMPTY_CASES = [
    pytest.param(key, index, id=f"{key}-{index}")
    for key in PLATFORM_KEYS
    for index in range(len(EMPTY_BY_FORMAT[EXPECTATIONS[key].fmt]))
]


def _empty_text(expect: PlatformExpectation, index: int) -> str:
    return EMPTY_BY_FORMAT[expect.fmt][index] % {"key": expect.server_key}


def test_every_platform_and_format_is_covered():
    assert len(PLATFORM_KEYS) == len(EXPECTATIONS) == 18
    assert {expect.fmt for expect in EXPECTATIONS.values()} == set(EMPTY_BY_FORMAT)
    assert len(EMPTY_CASES) == sum(
        len(EMPTY_BY_FORMAT[expect.fmt]) for expect in EXPECTATIONS.values()
    )


@pytest.mark.parametrize("key", PLATFORM_KEYS)
def test_uninstall_removes_every_file_install_created(sandbox: Sandbox, key: str):  # noqa: F811
    before = snapshot(sandbox)
    run_install(sandbox, key)
    after_install = snapshot(sandbox)
    config = sandbox.config_path(key)
    assert config in after_install and config not in before
    assert ENTRY_NAME.encode() in after_install[config]

    report = run_uninstall(sandbox)

    left = sorted(
        str(path.relative_to(sandbox.repo.parent))
        for path in set(snapshot(sandbox)) - set(before)
    )
    assert left == []
    assert report.errors == []


@pytest.mark.parametrize(("key", "index"), EMPTY_CASES)
def test_uninstall_keeps_an_empty_config_the_user_made(
    sandbox: Sandbox, key: str, index: int  # noqa: F811
):
    expect = EXPECTATIONS[key]
    config = sandbox.config_path(key)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(_empty_text(expect, index), encoding="utf-8")

    run_install(sandbox, key)
    report = run_uninstall(sandbox)

    assert config.is_file(), f"{key}: uninstall deleted a config file the user made"
    assert ENTRY_NAME not in config.read_text(encoding="utf-8")
    assert report.errors == []
    assert not any(line.startswith(f"{config} (") for line in report.removed_paths)


COMMENT_BY_FORMAT = {
    "object": "// my own note\n",
    "array": "// my own note\n",
    "toml": "# my own note\n",
    "yaml": "# my own note\n",
    "dsh-patch": "# my own note\n",
}


@pytest.mark.parametrize("key", PLATFORM_KEYS)
def test_uninstall_keeps_a_created_config_once_the_user_adds_a_comment(
    sandbox: Sandbox, key: str  # noqa: F811
):
    """A comment is the user's, so the file install created stays."""
    expect = EXPECTATIONS[key]
    config = sandbox.config_path(key)
    run_install(sandbox, key)
    comment = COMMENT_BY_FORMAT[expect.fmt]
    config.write_text(comment + config.read_text(encoding="utf-8"), encoding="utf-8")

    report = run_uninstall(sandbox)

    assert config.is_file(), f"{key}: uninstall deleted a config holding the user's comment"
    text = config.read_text(encoding="utf-8")
    assert text.startswith(comment)
    assert ENTRY_NAME not in text
    assert report.errors == []


@pytest.mark.parametrize("key", PLATFORM_KEYS)
def test_a_record_that_names_nothing_as_created_removes_nothing(
    sandbox: Sandbox, key: str  # noqa: F811
):
    """A record from a release that kept no "created" lists deletes no config."""
    config = sandbox.config_path(key)
    run_install(sandbox, key)
    record = install_manifest.manifest_path(sandbox.repo)
    data = json.loads(record.read_text(encoding="utf-8"))
    assert set(data) >= {"version", "files"} and set(data) & {"created", "created_outside"}
    record.write_text(
        json.dumps({"version": data["version"], "files": data["files"]}), encoding="utf-8"
    )

    run_uninstall(sandbox)

    assert config.is_file()
    assert ENTRY_NAME not in config.read_text(encoding="utf-8")


def test_the_record_names_what_install_created_and_not_what_it_changed(
    sandbox: Sandbox,  # noqa: F811
):
    """Claude's ``.mcp.json`` is made by the user here; Qwen's file is new."""
    mine = sandbox.repo / ".mcp.json"
    mine.write_text("{}\n", encoding="utf-8")
    run_install(sandbox, "claude")
    run_install(sandbox, "qwen")

    data = json.loads(install_manifest.manifest_path(sandbox.repo).read_text(encoding="utf-8"))
    assert ".mcp.json" in data["files"]
    assert ".mcp.json" not in data["created"]
    assert ".claude/settings.json" in data["created"]
    assert set(data["created"]) <= set(data["files"])
    qwen = str(sandbox.home / ".qwen" / "settings.json")
    assert qwen in data["created_outside"]
    assert all(Path(path).is_absolute() for path in data["created_outside"])
    assert not any(".code-review-graph" in Path(path).parts for path in data["created_outside"])
    created = install_manifest.created_paths(sandbox.repo)
    assert qwen in created
    assert str(sandbox.repo / ".claude" / "settings.json") in created
    assert str(mine) not in created


@pytest.mark.parametrize("key", PLATFORM_KEYS)
def test_a_second_install_keeps_the_file_on_the_created_list(
    sandbox: Sandbox, key: str  # noqa: F811
):
    """A second install changes nothing, so the file is still install's."""
    before = snapshot(sandbox)
    config = sandbox.config_path(key)
    run_install(sandbox, key)
    first = install_manifest.created_paths(sandbox.repo)
    assert str(config) in first

    run_install(sandbox, key)

    assert install_manifest.created_paths(sandbox.repo) == first
    run_uninstall(sandbox)
    assert not config.exists()
    assert set(snapshot(sandbox)) - set(before) == set()


def _put_users_file_in_place(config: Path, key: str, how: str) -> str:
    """Put the user's own empty config where install's was; return its text."""
    mine = _empty_text(EXPECTATIONS[key], -1)
    if how == "deleted first":
        config.unlink()
    config.write_text(mine, encoding="utf-8")
    return mine


@pytest.mark.parametrize("how", ["deleted first", "written over"])
@pytest.mark.parametrize("key", PLATFORM_KEYS)
def test_uninstall_keeps_the_users_file_put_where_install_made_one(
    sandbox: Sandbox, key: str, how: str  # noqa: F811
):
    """The record named the path as created, but the file there is the user's now.

    The second install finds a file it did not leave and has to change it, so
    it takes the path off the record's created lists.
    """
    config = sandbox.config_path(key)
    run_install(sandbox, key)
    assert str(config) in install_manifest.created_paths(sandbox.repo)
    _put_users_file_in_place(config, key, how)

    run_install(sandbox, key)

    assert ENTRY_NAME in config.read_text(encoding="utf-8")
    assert str(config) not in install_manifest.created_paths(sandbox.repo)
    report = run_uninstall(sandbox)
    assert config.is_file(), f"{key}: uninstall deleted a config file the user made"
    assert ENTRY_NAME not in config.read_text(encoding="utf-8")
    assert report.errors == []
    assert not any(line.startswith(f"{config} (remove file") for line in report.removed_paths)


@pytest.mark.parametrize("key", PLATFORM_KEYS)
def test_uninstall_keeps_the_users_file_made_after_a_kept_record(
    sandbox: Sandbox, key: str  # noqa: F811
):
    """``--keep-user-configs --keep-data`` keeps the record, which names the home file."""
    config = sandbox.config_path(key)
    run_install(sandbox, key)
    run_uninstall(sandbox, keep_user_configs=True, keep_data=True)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(_empty_text(EXPECTATIONS[key], -1), encoding="utf-8")

    run_install(sandbox, key)
    run_uninstall(sandbox)

    assert config.is_file(), f"{key}: uninstall deleted a config file the user made"
    assert ENTRY_NAME not in config.read_text(encoding="utf-8")


def test_keep_data_drops_the_removed_home_file_from_the_record(sandbox: Sandbox):  # noqa: F811
    config = sandbox.home / ".qwen" / "settings.json"
    run_install(sandbox, "qwen")
    assert str(config) in install_manifest.created_paths(sandbox.repo)

    run_uninstall(sandbox, keep_data=True)

    assert not config.exists()
    assert str(config) not in install_manifest.created_paths(sandbox.repo)


def test_plan_created_lists_new_files_only(tmp_path: Path):
    old = tmp_path / "old.json"
    old.write_text("{}", encoding="utf-8")
    same = tmp_path / "same.json"
    same.write_text("{}", encoding="utf-8")
    gone = tmp_path / "gone.json"
    gone.write_text("{}", encoding="utf-8")
    with install_plan.planning() as plan:
        install_plan.write_text(old, '{"a": 1}')
        install_plan.write_text(same, "{}")
        install_plan.unlink(gone)
        install_plan.write_text(tmp_path / "new.json", "{}")
        assert plan.created() == [tmp_path / "new.json"]
        assert sorted(plan.written()) == [tmp_path / "new.json", old, same]
        assert sorted(plan.changed_existing()) == [gone, old]


def test_a_record_this_version_does_not_read_names_nothing_as_created(tmp_path: Path):
    record = install_manifest.manifest_path(tmp_path)
    record.parent.mkdir()
    lists = {"files": ["a.json"], "created": ["a.json"], "created_outside": ["/x/b.json"]}
    record.write_text(json.dumps({"version": 1, **lists}), encoding="utf-8")
    assert install_manifest.created_paths(tmp_path) == {
        str(tmp_path / "a.json"), os.path.abspath("/x/b.json"),
    }

    for text in (json.dumps({"version": 99, **lists}), json.dumps([lists]), "{"):
        record.write_text(text, encoding="utf-8")
        assert install_manifest.created_paths(tmp_path) == frozenset()


def test_text_that_does_not_parse_is_not_empty():
    assert uninstall._nothing_left(Path("config.yaml"), "mcp_servers:\n") is True
    assert uninstall._nothing_left(Path("config.yaml"), "mcp_servers: [1\n") is False
    assert uninstall._nothing_left(Path("config.toml"), "[mcp_servers]\n") is True
    assert uninstall._nothing_left(Path("config.toml"), "[mcp_servers\n") is False
    assert uninstall._nothing_left(Path("mcp.json"), '{"mcpServers": {}}') is True
    assert uninstall._nothing_left(Path("mcp.json"), '{"mcpServers": {}') is False


def test_a_setting_install_writes_is_ours_only_with_the_value_install_gives_it():
    ours = {"version": 1}
    path = Path("hooks.json")
    assert uninstall._nothing_left(path, '{"version": 1, "hooks": {}}', ours) is True
    assert uninstall._nothing_left(path, '{"version": 2, "hooks": {}}', ours) is False
    assert uninstall._nothing_left(path, '{"version": 1, "hooks": {}}') is False
