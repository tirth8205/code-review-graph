"""What the parser gives for each language is recorded, so a change shows as a diff.

``tests/golden/<name>.json`` holds every node and edge the parser gives for
the files of one language under ``tests/fixtures``. A parser change that alters
a row fails the test of that language, which prints the rows that differ.

Which recorded file a fixture belongs to:

* a file under ``tests/fixtures/golden/<name>/`` belongs to ``<name>.json``, so
  a small project (a dbt project, a Helm chart) stays in one piece;
* any other file belongs to the language the parser reads it as.

Each row is one line of the recorded file, so one changed row is one changed
line in a pull request. Rows are sorted, paths start at ``tests/fixtures`` and
line ends are LF, so every machine writes the same bytes.

When a change is meant, record the files again and commit them::

    CRG_UPDATE_GOLDEN=1 uv run pytest tests/test_golden_graphs.py

That is refused when ``CI`` is set. If a fixture that did not change now gives
other rows, ``PARSER_EPOCH`` must also be higher than in the last release: the
last test here compares with the newest ``v*`` tag, fixture by fixture.
"""

from __future__ import annotations

import copy
import dataclasses
import difflib
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from code_review_graph.parser import EXTENSION_TO_LANGUAGE, CodeParser, EdgeInfo, NodeInfo
from code_review_graph.parser_epoch import PARSER_EPOCH

_TESTS = Path(__file__).resolve().parent
_REPO = _TESTS.parent
_FIXTURES = _TESTS / "fixtures"
_GOLDEN = _TESTS / "golden"
_EPOCH_FILE = "code_review_graph/parser_epoch.py"
_COMMAND = "CRG_UPDATE_GOLDEN=1 uv run pytest tests/test_golden_graphs.py"
_UPDATE = os.environ.get("CRG_UPDATE_GOLDEN") == "1"
#: What the parser reads in a way of its own, beside the languages of
#: ``EXTENSION_TO_LANGUAGE``. Each has a recorded file too.
_OTHER_FORMATS = frozenset({"ansible", "astro", "blade", "dbt", "helm", "spring_config"})
#: Formats the parser reads under another language's name, and the end of the
#: file name that shows a fixture is of that format.
_KNOWN_BY_NAME = {"astro": ".astro", "dbt": "dbt_project.yml", "helm": "Chart.yaml"}
#: How a recorded file is written. Add one when a row is written in another way
#: (one more field, another order). The rows then differ from the last
#: release's for that reason, so the epoch test leaves every language out until
#: a release holds the new format.
_FORMAT = 1
#: The most lines of a diff that a failure prints.
_DIFF_LINES = 40

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


# --- Reading the fixtures --------------------------------------------------


def _source(path: Path) -> bytes:
    """A fixture's bytes with LF line ends, whatever Git wrote on this machine."""
    return path.read_bytes().replace(b"\r\n", b"\n")


@functools.cache
def _fixtures(root: Path = _FIXTURES) -> dict[str, tuple[str, ...]]:
    """The fixtures of each recorded file, as paths from *root*, by its name."""
    detect = CodeParser(repo_root=root).detect_language
    found: dict[str, list[str]] = {}
    names = (path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())
    for name in sorted(names):
        # Only the path inside the folder is asked about, so the place of this
        # checkout cannot change the answer.
        language = detect(Path(name), _source(root / name))
        parts = name.split("/")
        if language and parts[0] == "golden" and len(parts) > 2:
            language = parts[1]
        if language:
            found.setdefault(language, []).append(name)
    return {language: tuple(names) for language, names in found.items()}


def _plain(value, root: str):
    """*value*, read from JSON, with the path of the fixtures folder taken out.

    A path inside the folder then starts there, and the folder itself is ``.``.
    """
    if isinstance(value, str):
        return value.replace(f"{root}/", "").replace(root, ".")
    if isinstance(value, dict):
        return {_plain(key, root): _plain(item, root) for key, item in value.items()}
    if isinstance(value, list):
        return [_plain(item, root) for item in value]
    return value


def _node_row(node: NodeInfo, own: str) -> dict:
    """One node. A field that holds nothing is left out, but for the first four.

    So is the file's path, when it is *own*: the fixture the node came from.
    """
    row: dict = {
        "kind": node.kind,
        "name": node.name,
        "lines": [node.line_start, node.line_end],
        "language": node.language,
    }
    if node.parent_name is not None:
        row["parent_name"] = node.parent_name
    if node.params is not None:
        row["params"] = node.params
    if node.return_type is not None:
        row["return_type"] = node.return_type
    if node.modifiers is not None:
        row["modifiers"] = node.modifiers
    if node.is_test:
        row["is_test"] = True
    # The graph names a node by this when it is set, and by ``name`` when not.
    if node.identity_name not in (None, node.name):
        row["identity_name"] = node.identity_name
    if node.extra:
        row["extra"] = node.extra
    if node.file_path != own:
        row["file_path"] = node.file_path
    return row


def _edge_row(edge: EdgeInfo, own: str) -> dict:
    row: dict = {
        "kind": edge.kind, "source": edge.source, "target": edge.target, "line": edge.line,
    }
    if edge.extra:
        row["extra"] = edge.extra
    if edge.file_path != own:
        row["file_path"] = edge.file_path
    return row


def _in_order(rows: list[dict], *keys: str) -> list[dict]:
    """*rows* by line first, as the source reads, then by their whole text."""
    def place(row: dict) -> tuple:
        return (*(row[key] for key in keys), json.dumps(row, sort_keys=True))

    return sorted(rows, key=place)


@functools.cache
def _record(language: str, root: Path = _FIXTURES) -> dict:
    """What the recorded file of *language* must hold. Do not change the answer."""
    # A parser of its own, so no language's rows depend on what was parsed before.
    parser = CodeParser(repo_root=root)
    folder = root.as_posix()
    fixtures = {}
    for name in _fixtures(root)[language]:
        source = _source(root / name)
        nodes, edges = parser.parse_bytes(root / name, source)
        own = f"{folder}/{name}"
        # Through JSON and back, so a row here is what a recorded file gives.
        node_rows = json.loads(json.dumps([_node_row(node, own) for node in nodes]))
        edge_rows = json.loads(json.dumps([_edge_row(edge, own) for edge in edges]))
        fixtures[name] = {
            "sha256": hashlib.sha256(source).hexdigest(),
            "nodes": _in_order(_plain(node_rows, folder), "lines", "kind", "name"),
            "edges": _in_order(_plain(edge_rows, folder), "line", "kind", "source"),
        }
    return {"written_by": _COMMAND, "format": _FORMAT, "fixtures": fixtures}


def _of_its_own(language: str, root: Path = _FIXTURES) -> list[str]:
    """The fixtures of *language* that are in that language.

    A folder under ``golden/`` is recorded whole, so it may hold other files
    too: the TypeScript file a Svelte component imports is no Svelte fixture.
    A fixture counts when the parser names the language, for the path or in
    the file's own node, or when its file name is the mark of the format.
    """
    names = _fixtures(root).get(language, ())
    mark = _KNOWN_BY_NAME.get(language)
    if mark is not None:
        return [name for name in names if name.endswith(mark)]
    detect = CodeParser(repo_root=root).detect_language
    own = []
    for name in names:
        rows = _record(language, root)["fixtures"][name]["nodes"]
        read_as = {row["language"] for row in rows if row["kind"] == "File"}
        if language in {detect(Path(name), _source(root / name)), *read_as}:
            own.append(name)
    return own


# --- The recorded files ----------------------------------------------------


def _render(record: dict) -> str:
    """The text of a recorded file: JSON with one node or edge on each line."""
    lines = [
        "{", f' "written_by": {json.dumps(record["written_by"])},',
        f' "format": {json.dumps(record["format"])},', ' "fixtures": {',
    ]
    fixtures = list(record["fixtures"].items())
    for number, (name, rows) in enumerate(fixtures):
        lines += [f"  {json.dumps(name)}: {{", f'   "sha256": {json.dumps(rows["sha256"])},']
        for key, end in (("nodes", ","), ("edges", "")):
            if rows[key]:
                body = ",\n".join(f"    {json.dumps(row)}" for row in rows[key])
                lines += [f'   "{key}": [', body, f"   ]{end}"]
            else:
                lines.append(f'   "{key}": []{end}')
        lines.append("  }" if number == len(fixtures) - 1 else "  },")
    return "\n".join([*lines, " }", "}", ""])


def _row_lines(rows: dict) -> list[str]:
    return [json.dumps(row) for row in (*rows.get("nodes", []), *rows.get("edges", []))]


def _difference(recorded: dict, now: dict) -> tuple[list[str], bool]:
    """The rows that differ, fixture by fixture, and whether the parser changed.

    It did when a fixture that is the same as it was recorded gives other rows.
    """
    lines = []
    then, fixtures = recorded.get("fixtures", {}), now["fixtures"]
    parser_changed = False
    for name in sorted(then.keys() | fixtures.keys()):
        if name not in then:
            lines.append(f"{name}: a fixture that is not recorded yet")
        elif name not in fixtures:
            lines.append(f"{name}: recorded, but the fixture is gone")
        else:
            changed = [
                line for line in difflib.unified_diff(
                    _row_lines(then[name]), _row_lines(fixtures[name]), n=0, lineterm="",
                )
                if line[:1] in "+-" and line[:3] not in ("+++", "---")
            ]
            if then[name].get("sha256") != fixtures[name]["sha256"]:
                changed.insert(0, "(the fixture itself changed)")
            elif changed:
                parser_changed = True
            if changed:
                lines += [f"{name}:", *(f"  {line}" for line in changed)]
    return lines, parser_changed


def _check(language: str, golden: Path = _GOLDEN, update: bool = _UPDATE) -> str | None:
    """What is wrong with the recorded file of *language*, or None.

    With *update* the file is written and not compared, unless ``CI`` is set.
    """
    path = golden / f"{language}.json"
    shown = f"tests/golden/{path.name}"
    now = _record(language)
    text = _render(now)
    if update:
        if os.environ.get("CI"):
            return (
                "CRG_UPDATE_GOLDEN=1 is refused when CI is set. Record the files on your "
                f"own machine and commit them:\n  {_COMMAND}"
            )
        golden.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return None
    how = (
        f"If the change is meant, record it again and commit {shown}:\n  {_COMMAND}\n"
        f"When the same source gives other rows, PARSER_EPOCH in {_EPOCH_FILE} must\n"
        "also be higher than in the last release (see CONTRIBUTING.md)."
    )
    if not path.is_file():
        return f"{language}: {shown} does not exist.\n{how}"
    recorded_text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    if recorded_text == text:
        return None
    try:
        recorded = json.loads(recorded_text)
    except ValueError:
        recorded = None
    if not isinstance(recorded, dict) or not isinstance(recorded.get("fixtures"), dict):
        return f"{language}: {shown} is not a recorded file this test can read.\n{how}"
    if recorded.get("format") != now["format"]:
        return (
            f"{language}: {shown} is written in format {recorded.get('format')}, and this "
            f"test writes format {now['format']}.\n{how}"
        )
    lines, parser_changed = _difference(recorded, now)
    if not lines:
        return f"{language}: {shown} holds the right rows, but not as this test writes them.\n{how}"
    more = len(lines) - _DIFF_LINES
    if more > 0:
        lines = [*lines[:_DIFF_LINES], f"... and {more} more lines"]
    why = (
        "A fixture that did not change gives other rows, so the parser changed."
        if parser_changed else "Only fixtures that were added, changed or removed give other rows."
    )
    return (
        f"{language}: the parser no longer gives what {shown} records "
        "(- recorded, + now).\n" + "\n".join(lines) + f"\n{why}\n{how}"
    )


def _writing() -> bool:
    """Whether this run writes the recorded files and does not compare them."""
    return _UPDATE and not os.environ.get("CI")


def test_every_language_has_fixtures_and_a_recorded_file():
    wanted = {*EXTENSION_TO_LANGUAGE.values(), *_OTHER_FORMATS}
    recorded = {path.stem for path in _GOLDEN.glob("*.json")}

    assert sorted(wanted - _fixtures().keys()) == [], "no fixture under tests/fixtures"
    assert sorted(name for name in wanted if not _of_its_own(name)) == [], (
        "a folder under tests/fixtures/golden, but no fixture in the language itself"
    )
    # A run that writes the files may get here before it has written them all.
    if not _writing():
        assert sorted(_fixtures().keys() - recorded) == [], f"not recorded; run: {_COMMAND}"


def test_a_file_of_another_language_in_a_folder_is_not_a_fixture_of_the_folder(tmp_path):
    """The TypeScript file of the Svelte folder alone would leave Svelte with no fixture."""
    (tmp_path / "golden" / "svelte").mkdir(parents=True)
    shutil.copy(_FIXTURES / "golden/svelte/limits.ts", tmp_path / "golden/svelte/limits.ts")

    assert _fixtures(tmp_path) == {"svelte": ("golden/svelte/limits.ts",)}
    assert _of_its_own("svelte", tmp_path) == []
    assert _of_its_own("svelte") == ["golden/svelte/Counter.svelte"]
    assert _of_its_own("astro") == ["golden/astro/Layout.astro", "golden/astro/Page.astro"]
    assert _of_its_own("dbt") == ["golden/dbt/dbt_project.yml"]
    assert _of_its_own("helm") == ["golden/helm/Chart.yaml"]


def test_a_properties_file_is_known_by_its_own_node():
    """The parser never names ``properties`` for a path, only in the file's node."""
    name = "golden/properties/application.properties"
    rows = _record("properties")["fixtures"][name]["nodes"]

    assert CodeParser(repo_root=_FIXTURES).detect_language(Path(name)) == "spring_config"
    assert [row["language"] for row in rows if row["kind"] == "File"] == ["properties"]
    assert _of_its_own("properties") == [name]


def _other(value):
    """A value that is not *value*, of the same kind when the kind is known."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, str):
        return f"{value}x"
    if isinstance(value, dict):
        return {**value, "more": 1}
    return "other"


def _unrecorded(row, sample) -> list[str]:
    """The fields of *sample* that can change while its *row* stays the same."""
    own = sample.file_path

    def changed(name: str):
        return dataclasses.replace(sample, **{name: _other(getattr(sample, name))})

    return [
        field.name for field in dataclasses.fields(sample)
        if row(changed(field.name), own) == row(sample, own)
    ]


_NODE = NodeInfo(
    kind="Function", name="total", file_path="/shop/cart.py", line_start=3, line_end=5,
    language="python", parent_name="Cart", params="(self)", return_type="int",
    modifiers="static", is_test=True, extra={"decorators": ["cached"]},
    identity_name="Cart.total",
)
_EDGE = EdgeInfo(
    kind="CALLS", source="/shop/cart.py::Cart.total", target="sum", file_path="/shop/cart.py",
    line=4, extra={"receiver": "self"},
)


def test_every_field_of_a_node_and_an_edge_is_recorded():
    """A field added to ``NodeInfo`` or ``EdgeInfo`` later must reach the rows too."""
    assert _unrecorded(_node_row, _NODE) == []
    assert _unrecorded(_edge_row, _EDGE) == []


def test_a_field_that_a_row_leaves_out_is_named():
    def without_modifiers(node: NodeInfo, own: str) -> dict:
        return {key: value for key, value in _node_row(node, own).items() if key != "modifiers"}

    def without_line(edge: EdgeInfo, own: str) -> dict:
        return {key: value for key, value in _edge_row(edge, own).items() if key != "line"}

    assert _unrecorded(without_modifiers, _NODE) == ["modifiers"]
    assert _unrecorded(without_line, _EDGE) == ["line"]


def test_no_recorded_file_is_left_without_fixtures():
    stale = sorted(path.name for path in _GOLDEN.glob("*") if path.stem not in _fixtures())
    if _writing():
        for name in stale:
            (_GOLDEN / name).unlink()
        stale = []

    assert stale == [], f"tests/golden holds files that no fixture belongs to; run: {_COMMAND}"


@pytest.mark.parametrize("language", sorted(_fixtures()))
def test_the_parser_gives_what_is_recorded(language):
    problem = _check(language)

    if problem is not None:
        pytest.fail(problem, pytrace=False)


@pytest.mark.parametrize("language", sorted(_fixtures()))
def test_a_recorded_file_reads_back_as_the_rows_it_was_written_from(language):
    record = _record(language)

    assert json.loads(_render(record)) == record
    # A fixture that gives nothing would mean its parser never ran.
    assert [name for name, rows in record["fixtures"].items() if not rows["nodes"]] == []


# --- The test tests itself -------------------------------------------------


def _changed_copy(tmp_path: Path) -> tuple[Path, str]:
    """A copy of ``tests/golden`` where one line number in ``python.json`` is wrong."""
    golden = tmp_path / "golden"
    golden.mkdir()
    record = copy.deepcopy(_record("python"))
    record["fixtures"]["sample_python.py"]["nodes"][1]["lines"] = [1, 2]
    text = _render(record)
    (golden / "python.json").write_text(text, encoding="utf-8", newline="\n")
    return golden, text


def test_a_changed_row_fails_with_the_rows_the_command_and_the_epoch_rule(tmp_path):
    golden, _ = _changed_copy(tmp_path)
    now = _record("python")["fixtures"]["sample_python.py"]["nodes"][1]
    then = {**now, "lines": [1, 2]}

    assert _check("python", golden, update=False) == (
        "python: the parser no longer gives what tests/golden/python.json records "
        "(- recorded, + now).\n"
        "sample_python.py:\n"
        f"  -{json.dumps(then)}\n"
        f"  +{json.dumps(now)}\n"
        "A fixture that did not change gives other rows, so the parser changed.\n"
        "If the change is meant, record it again and commit tests/golden/python.json:\n"
        "  CRG_UPDATE_GOLDEN=1 uv run pytest tests/test_golden_graphs.py\n"
        "When the same source gives other rows, PARSER_EPOCH in "
        "code_review_graph/parser_epoch.py must\n"
        "also be higher than in the last release (see CONTRIBUTING.md)."
    )


def test_a_long_diff_is_cut_short(tmp_path):
    golden = tmp_path / "golden"
    golden.mkdir()
    record = copy.deepcopy(_record("python"))
    for rows in record["fixtures"].values():
        for node in rows["nodes"]:
            node["lines"] = [0, 0]
    (golden / "python.json").write_text(_render(record), encoding="utf-8", newline="\n")

    problem = _check("python", golden, update=False)

    changed = 2 * sum(len(rows["nodes"]) for rows in record["fixtures"].values())
    lines = changed + len(record["fixtures"])
    assert lines > _DIFF_LINES
    assert f"\n... and {lines - _DIFF_LINES} more lines\n" in problem
    assert len(problem.splitlines()) == 1 + _DIFF_LINES + 1 + 5
    assert "\nA fixture that did not change gives other rows, so the parser changed.\n" in problem


def test_a_new_a_gone_and_a_changed_fixture_are_each_named(tmp_path):
    golden = tmp_path / "golden"
    golden.mkdir()
    record = copy.deepcopy(_record("python"))
    fixtures = record["fixtures"]
    fixtures["gone.py"] = fixtures.pop("caller_example.py")
    fixtures["test_sample.py"]["sha256"] = "0" * 64
    (golden / "python.json").write_text(_render(record), encoding="utf-8", newline="\n")

    problem = _check("python", golden, update=False)

    assert problem.splitlines()[1:7] == [
        "caller_example.py: a fixture that is not recorded yet",
        "gone.py: recorded, but the fixture is gone",
        "test_sample.py:",
        "  (the fixture itself changed)",
        "Only fixtures that were added, changed or removed give other rows.",
        "If the change is meant, record it again and commit tests/golden/python.json:",
    ]


def test_a_new_fixture_does_not_hide_other_rows_for_an_old_one(tmp_path):
    """A parser change that comes with a new fixture is still called a parser change."""
    golden, _ = _changed_copy(tmp_path)
    record = json.loads((golden / "python.json").read_text(encoding="utf-8"))
    del record["fixtures"]["caller_example.py"]
    (golden / "python.json").write_text(_render(record), encoding="utf-8", newline="\n")

    problem = _check("python", golden, update=False)

    assert problem.splitlines()[1:3] == [
        "caller_example.py: a fixture that is not recorded yet", "sample_python.py:",
    ]
    assert "\nA fixture that did not change gives other rows, so the parser changed.\n" in problem


def test_a_missing_and_an_unreadable_recorded_file_are_each_named(tmp_path):
    assert _check("python", tmp_path, update=False).startswith(
        "python: tests/golden/python.json does not exist.\nIf the change is meant"
    )
    (tmp_path / "python.json").write_text("[]", encoding="utf-8")
    assert _check("python", tmp_path, update=False).startswith(
        "python: tests/golden/python.json is not a recorded file this test can read.\n"
    )
    (tmp_path / "python.json").write_text(json.dumps(_record("python")), encoding="utf-8")
    assert _check("python", tmp_path, update=False).startswith(
        "python: tests/golden/python.json holds the right rows, but not as this test writes"
    )
    older = _render({**_record("python"), "format": _FORMAT - 1})
    (tmp_path / "python.json").write_text(older, encoding="utf-8", newline="\n")
    assert _check("python", tmp_path, update=False).startswith(
        f"python: tests/golden/python.json is written in format {_FORMAT - 1}, and this test "
        f"writes format {_FORMAT}.\nIf the change is meant"
    )


def test_update_writes_the_file_again(tmp_path, monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    golden, _ = _changed_copy(tmp_path)

    assert _check("python", golden, update=True) is None

    assert (golden / "python.json").read_bytes() == _render(_record("python")).encode()
    assert b"\r" not in (golden / "python.json").read_bytes()
    assert _check("python", golden, update=False) is None


def test_update_is_refused_when_ci_is_set(tmp_path, monkeypatch):
    monkeypatch.setenv("CI", "true")
    golden, text = _changed_copy(tmp_path)

    assert _check("python", golden, update=True) == (
        "CRG_UPDATE_GOLDEN=1 is refused when CI is set. Record the files on your "
        "own machine and commit them:\n  CRG_UPDATE_GOLDEN=1 uv run pytest "
        "tests/test_golden_graphs.py"
    )
    assert (golden / "python.json").read_text(encoding="utf-8") == text


def test_a_recorded_file_with_crlf_line_ends_still_matches(tmp_path):
    text = _render(_record("python"))
    (tmp_path / "python.json").write_bytes(text.replace("\n", "\r\n").encode())

    assert _check("python", tmp_path, update=False) is None


def test_rows_do_not_depend_on_where_the_checkout_is(tmp_path):
    """The same fixtures in another folder, with CRLF line ends, give the same rows."""
    other = tmp_path / "elsewhere"
    for name in (name for names in _fixtures().values() for name in names):
        (other / name).parent.mkdir(parents=True, exist_ok=True)
        (other / name).write_bytes(_source(_FIXTURES / name).replace(b"\n", b"\r\n"))

    assert _fixtures(other) == _fixtures()
    for language in _fixtures():
        assert _record(language, other) == _record(language), language
    # The path is in what the parser gives, so taking it out did something.
    nodes, _ = CodeParser(repo_root=other).parse_bytes(other / "sample_python.py", b"x = 1\n")
    assert nodes[0].file_path == (other / "sample_python.py").as_posix()


def test_no_recorded_file_holds_a_path_of_this_machine():
    here = {_REPO.as_posix(), str(_REPO), Path.home().as_posix(), str(Path.home())}
    holding = [
        path.name for path in sorted(_GOLDEN.glob("*.json"))
        if any(place in path.read_text(encoding="utf-8") for place in here)
    ]

    assert holding == []


# --- The fixtures that came with this test, read by a person ----------------

#: What a person who reads each of these fixtures expects: every node but the
#: file's own, then every import, call, base class and reference. Written by
#: hand and never copied from a recorded file, so a recording that is wrong
#: from the start cannot pass as right. Names are given from the fixture's own
#: folder.
_BY_HAND = {
    "astro/Page.astro": (
        ["Class Props", "Function heading"],
        [
            "CALLS Page.astro -> dates.ts::formatDate",
            "CALLS Page.astro::heading -> toUpperCase",
            "IMPORTS_FROM Page.astro -> dates.ts",
        ],
    ),
    "astro/Layout.astro": ([], ["CALLS Layout.astro -> getFullYear"]),
    "astro/dates.ts": (
        ["Function formatDate"],
        ["CALLS dates.ts::formatDate -> slice", "CALLS dates.ts::formatDate -> toISOString"],
    ),
    "blade/cart.blade.php": (
        [],
        [
            "IMPORTS_FROM cart.blade.php -> cart.total",
            "IMPORTS_FROM cart.blade.php -> layouts.shop",
            "REFERENCES cart.blade.php -> cart-counter",
        ],
    ),
    "dbt/dbt_project.yml": (
        [
            "YamlPath $", "YamlPath $.model-paths", "YamlPath $.model-paths[*]",
            "YamlPath $.name", "YamlPath $.version",
        ],
        [],
    ),
    "dbt/models/daily_sales.sql": (
        ["Class daily_sales"], ["IMPORTS_FROM models/daily_sales.sql -> stg_orders"],
    ),
    "dbt/models/stg_orders.sql": (
        ["Class stg_orders"], ["IMPORTS_FROM models/stg_orders.sql -> shop.orders"],
    ),
    "helm/Chart.yaml": (
        ["YamlPath $", "YamlPath $.apiVersion", "YamlPath $.name", "YamlPath $.version"], [],
    ),
    "helm/templates/deployment.yaml": ([], []),
    "helm/values.yaml": (
        [
            "YamlPath $", "YamlPath $.image", "YamlPath $.image.repository",
            "YamlPath $.image.tag", "YamlPath $.replicaCount",
        ],
        [],
    ),
    "javascript/cart.js": (
        [
            "Class Cart", "Function Cart.add", "Function Cart.constructor",
            "Function Cart.total", "Function emptyCart",
        ],
        [
            "CALLS cart.js::Cart.add -> push",
            "CALLS cart.js::Cart.total -> price.js::priceOf",
            "CALLS cart.js::Cart.total -> reduce",
            "CALLS cart.js::emptyCart -> cart.js::Cart",
            "IMPORTS_FROM cart.js -> price.js",
        ],
    ),
    "javascript/price.js": (["Function priceOf"], []),
    "powershell/Disks.ps1": (
        [
            "Class Disk", "Function Disk.Label", "Function Get-LargeDisk",
            "Function Show-LargeDisk",
        ],
        [
            "CALLS Disks.ps1 -> Import-Module",
            "CALLS Disks.ps1::Disk.Label -> Format-Size",
            "CALLS Disks.ps1::Get-LargeDisk -> Where-Object",
            "CALLS Disks.ps1::Show-LargeDisk -> Disks.ps1::Get-LargeDisk",
            "CALLS Disks.ps1::Show-LargeDisk -> Write-Output",
        ],
    ),
    "powershell/Units.psm1": (
        ["Function Format-Size"], ["CALLS Units.psm1 -> Export-ModuleMember"],
    ),
    "properties/application.properties": (
        [
            "ConfigProperty server.port", "ConfigProperty shop.cart.currency",
            "ConfigProperty shop.cart.maxItems", "ConfigProperty spring.application.name",
            "ConfigProperty spring.config.import",
        ],
        [],
    ),
    "robot/login.robot": (
        ["Function Log In", "Test User Can Log In"],
        [
            "CALLS login.robot::Log In -> Press Button",
            "CALLS login.robot::Log In -> Type Into",
            "CALLS login.robot::Log In -> Type Into",
            "CALLS login.robot::User Can Log In -> Open Login Page",
            "CALLS login.robot::User Can Log In -> Page Should Show",
            "CALLS login.robot::User Can Log In -> login.robot::Log In",
            "IMPORTS_FROM login.robot -> Collections",
            "IMPORTS_FROM login.robot -> shared.resource",
        ],
    ),
    "robot/shared.resource": (
        [
            "Function Open Login Page", "Function Page Should Show", "Function Press Button",
            "Function Type Into",
        ],
        [
            "CALLS shared.resource::Open Login Page -> Go To",
            "CALLS shared.resource::Page Should Show -> Page Should Contain",
            "CALLS shared.resource::Press Button -> Click Button",
            "CALLS shared.resource::Type Into -> Input Text",
        ],
    ),
    "spring_config/application.yml": (
        [
            "ConfigProperty server.port", "ConfigProperty shop.cart.currencies[0]",
            "ConfigProperty shop.cart.currencies[1]", "ConfigProperty shop.cart.maxItems",
            "ConfigProperty spring.application.name", "ConfigProperty spring.datasource.url",
        ],
        [],
    ),
    "svelte/Counter.svelte": (
        ["Function add", "Function reset"],
        [
            "CALLS Counter.svelte::add -> limits.ts::clamp",
            "IMPORTS_FROM Counter.svelte -> limits.ts",
        ],
    ),
    "svelte/limits.ts": (
        ["Function clamp", "Function label"], ["CALLS limits.ts::clamp -> min"],
    ),
    "vbnet/Orders.vb": (
        [
            "Class Shop", "Class Shop.Order", "Class Shop.OrderBook",
            "Function Shop.Order.Amount", "Function Shop.Order.Id",
            "Function Shop.OrderBook.Add", "Function Shop.OrderBook.Total",
            "Function Shop.OrderBook.Trim",
        ],
        [
            "CALLS Orders.vb::Shop.OrderBook.Add -> _orders.Add",
            "CALLS Orders.vb::Shop.OrderBook.Total -> Orders.vb::Shop.OrderBook.Trim",
            "CALLS Orders.vb::Shop.OrderBook.Trim -> Math.Round",
            "IMPORTS_FROM Orders.vb -> System.Collections.Generic",
            "INHERITS Orders.vb::Shop.OrderBook -> Ledger",
        ],
    ),
    "yaml/compose.yaml": (
        [
            "YamlPath $", "YamlPath $.services", "YamlPath $.services.db",
            "YamlPath $.services.db.image", "YamlPath $.services.web",
            "YamlPath $.services.web.depends_on", "YamlPath $.services.web.depends_on[*]",
            "YamlPath $.services.web.image", "YamlPath $.services.web.ports",
            "YamlPath $.services.web.ports[*]", "YamlPath $.volumes", "YamlPath $.volumes.data",
        ],
        [],
    ),
}

#: What the parser misses in these fixtures today: the fixture, the edge a
#: person expects, and why it is not there. Each is a strict expected failure,
#: so the fix turns it red until its line here goes.
_MISSED = [
    (
        "astro/Page.astro", "IMPORTS_FROM Page.astro -> Layout.astro",
        "the --- that opens an Astro file is read as TypeScript, so the statement after it is lost",
    ),
    (
        "blade/cart.blade.php", "IMPORTS_FROM cart.blade.php -> cart.row",
        "an @include that passes data, as in @include('cart.row', [...]), is not read",
    ),
    (
        "powershell/Disks.ps1", "CALLS Disks.ps1::Show-LargeDisk -> ForEach-Object",
        "ForEach-Object gives no call, though Where-Object and Sort-Object do",
    ),
    (
        "properties/application.properties",
        "IMPORTS_FROM application.properties -> payments.properties",
        "spring.config.import names another settings file, and gives no edge",
    ),
    (
        "svelte/Counter.svelte", "CALLS Counter.svelte -> Counter.svelte::add",
        "only the script of a Svelte file is read, so add(1) in on:click gives no call",
    ),
    (
        "svelte/Counter.svelte", "CALLS Counter.svelte -> limits.ts::label",
        "only the script of a Svelte file is read, so {label(count)} in the markup gives no call",
    ),
]


def _by_name(name: str) -> tuple[list[str], list[str]]:
    """The nodes and edges of one new fixture, named as ``_BY_HAND`` names them."""
    language = name.split("/")[0]
    rows = _record(language)["fixtures"][f"golden/{name}"]
    folder = f"golden/{language}/"
    nodes = [
        f"{row['kind']} " + ".".join(filter(None, (row.get("parent_name"), row["name"])))
        for row in rows["nodes"] if row["kind"] != "File"
    ]
    edges = [
        f"{row['kind']} {row['source']} -> {row['target']}".replace(folder, "")
        for row in rows["edges"] if row["kind"] not in ("CONTAINS", "TESTED_BY")
    ]
    return sorted(nodes), sorted(edges)


def test_every_new_fixture_is_read_by_a_person_too():
    new = sorted(
        name.removeprefix("golden/") for names in _fixtures().values() for name in names
        if name.startswith("golden/")
    )

    assert new == sorted(_BY_HAND)
    assert {name for name, _, _ in _MISSED} <= set(_BY_HAND)
    assert len({(name, edge) for name, edge, _ in _MISSED}) == len(_MISSED)


@pytest.mark.parametrize("name", sorted(_BY_HAND))
def test_a_new_fixture_gives_the_names_a_person_expects(name):
    assert _by_name(name) == _BY_HAND[name]


@pytest.mark.parametrize(
    ("name", "edge"),
    [
        pytest.param(
            name, edge, id=f"{name}:{edge.rpartition(' ')[2]}",
            marks=pytest.mark.xfail(strict=True, reason=reason),
        )
        for name, edge, reason in sorted(_MISSED)
    ],
)
def test_what_the_parser_misses_in_a_new_fixture(name, edge):
    assert edge in _by_name(name)[1]


def test_yaml_paths_hang_from_their_parents_and_a_helm_template_names_its_values_line():
    compose = _record("yaml")["fixtures"]["golden/yaml/compose.yaml"]
    template = _record("helm")["fixtures"]["golden/helm/templates/deployment.yaml"]

    assert [
        (row["source"].partition("::")[2], row["target"].partition("::")[2])
        for row in compose["edges"][:4]
    ] == [
        ("", "yaml:0:$"),
        ("yaml:0:$", "yaml:0:$.services"),
        ("yaml:0:$.services", "yaml:0:$.services.web"),
        ("yaml:0:$.services.web", "yaml:0:$.services.web.image"),
    ]
    assert template["nodes"] == [{
        "kind": "File", "name": "golden/helm/templates/deployment.yaml", "lines": [1, 12],
        "language": "yaml", "extra": {"helm_values_line": 6},
    }]
    assert template["edges"] == []


# --- The rule for PARSER_EPOCH ---------------------------------------------


def _git(repo: Path, *arguments: str) -> str | None:
    """What a git command prints in *repo*, or None when it fails."""
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=repo, capture_output=True, text=True, encoding="utf-8",
            timeout=60, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _last_release(repo: Path) -> tuple[str, int, dict[str, dict]] | str:
    """The newest ``v*`` tag of *repo*, its ``PARSER_EPOCH`` and its recorded files.

    Or, in words, why there is nothing to compare with: no such tag here, or
    one from before the recorded files.
    """
    tags = (_git(repo, "tag", "--list", "v[0-9]*", "--sort=-version:refname") or "").split()
    if not tags:
        return "this checkout has no release tag (a shallow clone fetches none)"
    epoch = re.search(
        r"^PARSER_EPOCH = (\d+)$", _git(repo, "show", f"{tags[0]}:{_EPOCH_FILE}") or "", re.M,
    )
    names = (_git(repo, "ls-tree", "--name-only", tags[0], "tests/golden/") or "").split()
    recorded = {
        Path(name).stem: json.loads(_git(repo, "show", f"{tags[0]}:{name}") or "{}")
        for name in names if name.endswith(".json")
    }
    if epoch is None or not recorded:
        return f"{tags[0]}, the newest release tag, is from before the recorded files"
    return tags[0], int(epoch.group(1)), recorded


def _breaks_the_epoch_rule(then: dict[str, dict], now: dict[str, dict],
                           epoch_then: int, epoch_now: int) -> list[str]:
    """Fixtures that are the same as in the release and give other rows.

    Each is given as ``language: fixture``. The parser changed for them, so
    ``PARSER_EPOCH`` must be higher than it was then. A fixture that was
    added, changed or removed since says nothing, and does not excuse the
    others. Nor does a language whose file is written in another format now.
    """
    if epoch_now > epoch_then:
        return []
    broken = []
    for language in sorted(then.keys() & now.keys()):
        if then[language].get("format") != now[language].get("format"):
            continue
        before, after = then[language].get("fixtures", {}), now[language]["fixtures"]
        broken += [
            f"{language}: {name}" for name in sorted(before.keys() & after.keys())
            if before[name].get("sha256") == after[name]["sha256"] and before[name] != after[name]
        ]
    return broken


def _moved(record: dict) -> dict:
    """*record* as another parser would give it: one node of its first fixture moved."""
    record = copy.deepcopy(record)
    next(iter(record["fixtures"].values()))["nodes"][0]["lines"] = [7, 7]
    return record


def _first(record: dict) -> str:
    """The name of the fixture that ``_moved`` changes."""
    return next(iter(record["fixtures"]))


def test_other_rows_for_the_same_source_need_a_higher_epoch():
    then = {"python": _record("python"), "go": _record("go")}
    now = {"python": _moved(then["python"]), "go": then["go"], "zig": _record("zig")}
    broken = [f"python: {_first(then['python'])}"]

    assert _breaks_the_epoch_rule(then, now, 3, 3) == broken
    assert _breaks_the_epoch_rule(then, now, 3, 2) == broken
    assert _breaks_the_epoch_rule(then, now, 3, 4) == []
    assert _breaks_the_epoch_rule(then, then, 3, 3) == []


def test_other_rows_for_a_changed_fixture_need_no_higher_epoch():
    then = {"python": _record("python")}
    now = {"python": _moved(then["python"])}
    now["python"]["fixtures"][_first(then["python"])]["sha256"] = "0" * 64

    assert _breaks_the_epoch_rule(then, now, 3, 3) == []


def test_a_new_a_gone_or_a_changed_fixture_does_not_excuse_the_others():
    """A parser change mostly comes with a fixture, and must not pass for that."""
    then = {"python": _record("python")}
    broken = [f"python: {_first(then['python'])}"]
    last = list(then["python"]["fixtures"])[-1]
    assert last != _first(then["python"])
    added, gone, changed = (_moved(then["python"]) for _ in range(3))
    added["fixtures"]["new.py"] = {"sha256": "1" * 64, "nodes": [], "edges": []}
    del gone["fixtures"][last]
    changed["fixtures"][last]["sha256"] = "0" * 64

    assert _breaks_the_epoch_rule(then, {"python": added}, 3, 3) == broken
    assert _breaks_the_epoch_rule(then, {"python": gone}, 3, 3) == broken
    assert _breaks_the_epoch_rule(then, {"python": changed}, 3, 3) == broken
    assert _breaks_the_epoch_rule(then, {"python": added}, 3, 4) == []


def test_a_file_written_in_another_format_needs_no_higher_epoch():
    """One more recorded field changes every row, and the parser did not change."""
    then = {"python": _record("python"), "go": _record("go")}
    now = {"python": {**_moved(then["python"]), "format": _FORMAT + 1}, "go": _moved(then["go"])}

    assert _breaks_the_epoch_rule(then, now, 3, 3) == [f"go: {_first(then['go'])}"]


def _commit(repo: Path, files: dict[str, str], tag: str) -> None:
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text, encoding="utf-8", newline="\n")
    for arguments in (("add", "-A"), ("commit", "-q", "-m", tag), ("tag", tag)):
        assert _git(repo, *arguments) is not None, arguments


@needs_git
def test_the_last_release_is_the_newest_version_tag_that_holds_recorded_files(tmp_path):
    assert _git(tmp_path, "init", "-q") is not None
    assert _last_release(tmp_path) == (
        "this checkout has no release tag (a shallow clone fetches none)"
    )

    _commit(tmp_path, {_EPOCH_FILE: "PARSER_EPOCH = 2\n"}, "v1.9.0")
    assert _last_release(tmp_path) == (
        "v1.9.0, the newest release tag, is from before the recorded files"
    )

    python = _render(_record("python"))
    _commit(tmp_path, {"tests/golden/python.json": python}, "v1.10.0")
    _commit(tmp_path, {_EPOCH_FILE: "X = 1\nPARSER_EPOCH = 3\n"}, "v1.10.0.1")
    _commit(tmp_path, {_EPOCH_FILE: "PARSER_EPOCH = 9\n"}, "vscode-v2.0.0")
    _commit(tmp_path, {"tests/golden/python.json": "{}"}, "not-a-release")

    release = _last_release(tmp_path)
    assert release == ("v1.10.0.1", 3, {"python": _record("python")})
    # Against that release: a parser change that comes with a new fixture.
    now = _moved(_record("python"))
    now["fixtures"]["new.py"] = {"sha256": "1" * 64, "nodes": [], "edges": []}
    assert _breaks_the_epoch_rule(release[2], {"python": now}, release[1], 3) == [
        f"python: {_first(now)}"
    ]


@needs_git
def test_rows_changed_since_the_last_release_come_with_a_higher_parser_epoch():
    release = _last_release(_REPO)
    if isinstance(release, str):
        pytest.skip(f"{release}, so there is nothing to compare with")
    tag, epoch, then = release

    broken = _breaks_the_epoch_rule(
        then, {language: _record(language) for language in _fixtures()}, epoch, PARSER_EPOCH,
    )

    if broken:
        pytest.fail(
            f"These fixtures are the same as in {tag} and give other rows, so the parser "
            "changed:\n" + "\n".join(f"  {name}" for name in broken)
            + f"\nPARSER_EPOCH in {_EPOCH_FILE} must be above {epoch}. Every graph is then "
            "parsed again once.",
            pytrace=False,
        )
