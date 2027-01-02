"""An ``update`` gives the same graph as a fresh ``build``, whatever changed before it (#1418).

Each example is a small Git repository in Python, TypeScript and Go. It goes
through random steps (edit, rename, delete, restore, add, move a function,
change an import, stop tracking a file, change .gitignore), committed or not,
with an ``update`` after each one. Then every node and edge is compared with a
build made from nothing, all but the ids and the times.

The default run is short and always the same. ``CRG_PROPERTY_EXAMPLES`` asks
for more. One example here builds a whole repository several times over, so one
is run for every ten asked for. ``CRG_PROPERTY_SEED`` gives other steps.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple

import pytest
from hypothesis import HealthCheck, example, given, note, seed, settings
from hypothesis import strategies as st

from code_review_graph.graph import GraphStore
from code_review_graph.tools.build import build_or_update_graph

_EXAMPLES = max(8, int(os.environ.get("CRG_PROPERTY_EXAMPLES") or 0) // 10)
_SEED = os.environ.get("CRG_PROPERTY_SEED")

_NAMES = ("alpha", "beta", "gamma", "delta")
_STEMS = ("a", "b", "c", "d", "e")
_OLD_CANDIDATES = {
    "bare_call_target", "unresolved_target_count", "unresolved_targets",
    "unresolved_targets_truncated",
}
_FOLDERS = {"app": "py", "web": "ts", "store": "go", "cmd": "go"}


class Function(NamedTuple):
    name: str
    number: int
    #: The function it calls, by name, from the imported file or its own.
    calls: str | None = None


@dataclass(frozen=True)
class Source:
    """What one source file holds, whatever its name is."""

    language: str
    folder: str
    functions: tuple[Function, ...]
    #: The file it imports from.
    imports: str | None = None

    def text(self) -> str:
        return {"py": self._python, "ts": self._typescript, "go": self._go}[self.language]()

    def _python(self) -> str:
        own = {function.name for function in self.functions}
        wanted = sorted({f.calls for f in self.functions if f.calls and f.calls not in own})
        lines = []
        if self.imports and wanted:
            module = self.imports.removesuffix(".py").replace("/", ".")
            lines += [f"from {module} import {', '.join(wanted)}", "", ""]
        for function in self.functions:
            call = f"{function.calls}() + " if function.calls else ""
            lines += [f"def {function.name}():", f"    return {call}{function.number}", "", ""]
        return "\n".join(lines)

    def _typescript(self) -> str:
        own = {function.name for function in self.functions}
        wanted = sorted({f.calls for f in self.functions if f.calls and f.calls not in own})
        lines = []
        if self.imports and wanted:
            module = "./" + Path(self.imports).stem
            lines += [f'import {{ {", ".join(wanted)} }} from "{module}";', ""]
        for function in self.functions:
            call = f"{function.calls}() + " if function.calls else ""
            lines += [
                f"export function {function.name}(): number {{",
                f"  return {call}{function.number};",
                "}",
                "",
            ]
        return "\n".join(lines)

    def _go(self) -> str:
        outside = self.folder == "cmd"
        lines = [f"package {'main' if outside else self.folder}", ""]
        if outside and any(function.calls for function in self.functions):
            lines += ['import "example.com/shop/store"', ""]
        for function in self.functions:
            target = (function.calls or "").capitalize()
            call = f"{'store.' if outside else ''}{target}() + " if target else ""
            lines += [
                f"func {function.name.capitalize()}() int {{",
                f"\treturn {call}{function.number}",
                "}",
                "",
            ]
        return "\n".join(lines)


def _extension(folder: str) -> str:
    return {"py": ".py", "ts": ".ts", "go": ".go"}[_FOLDERS[folder]]


def _first_sources() -> dict[str, Source]:
    def source(folder: str, *functions: Function, imports: str | None = None) -> Source:
        return Source(_FOLDERS[folder], folder, functions, imports)

    return {
        "app/a.py": source("app", Function("alpha", 1), Function("beta", 2, "alpha")),
        "app/b.py": source("app", Function("gamma", 3, "alpha"), imports="app/a.py"),
        "web/a.ts": source("web", Function("alpha", 4), Function("beta", 5, "alpha")),
        "web/b.ts": source("web", Function("gamma", 6, "beta"), imports="web/a.ts"),
        "store/a.go": source("store", Function("alpha", 7), Function("beta", 8)),
        "cmd/a.go": source("cmd", Function("gamma", 9, "alpha")),
    }


class GraphsDifferError(AssertionError):
    """The updated graph is not the one a build gives."""


class Step(NamedTuple):
    action: str
    first: int
    second: int
    commit: bool


@dataclass
class Project:
    """The repository on disk, and the sources its files were written from."""

    root: Path
    fresh: Path
    sources: dict[str, Source] = field(default_factory=dict)
    removed: dict[str, Source] = field(default_factory=dict)
    rules: list[str] = field(default_factory=list)
    count: int = 100
    #: Compare what an unresolved call once could have meant (a known gap).
    compare_old_candidates: bool = False
    #: The files of the commit the graph was last updated at, and their text.
    synced: dict[str, str] = field(default_factory=dict)

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.root, check=True, capture_output=True, text=True,
            stdin=subprocess.DEVNULL,
        ).stdout

    def write(self, name: str, source: Source) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source.text(), encoding="utf-8")
        self.sources[name] = source

    def write_rules(self) -> None:
        text = "".join(f"{rule}\n" for rule in self.rules)
        (self.root / ".gitignore").write_text(text, encoding="utf-8")

    def delete(self, name: str) -> None:
        (self.root / name).unlink()
        self.removed[name] = self.sources.pop(name)

    def restore(self, name: str) -> None:
        self.write(name, self.removed.pop(name))

    def stop_tracking(self, name: str) -> None:
        self.git("rm", "-q", "--cached", "--ignore-unmatch", "--", name)
        self.rules.append(f"/{name}")
        self.write_rules()

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "change")

    def number(self) -> int:
        self.count += 1
        return self.count

    # -- steps ------------------------------------------------------------

    def run(self, step: Step) -> None:
        names = sorted(self.sources)
        if names or step.action in ("add", "restore", "rule"):
            getattr(self, f"_{step.action}")(names, step.first, step.second)
        if step.commit:
            self.commit()

    def _edit(self, names: list[str], first: int, second: int) -> None:
        name = names[first % len(names)]
        source = self.sources[name]
        functions = list(source.functions)
        if functions:
            place = second % len(functions)
            functions[place] = functions[place]._replace(number=self.number())
        self.write(name, replace(source, functions=tuple(functions)))

    def _rename_function(self, names: list[str], first: int, second: int) -> None:
        name = names[first % len(names)]
        source = self.sources[name]
        taken = {function.name for function in source.functions}
        free = [word for word in _NAMES if word not in taken]
        if source.functions and free:
            changed = source.functions[0]._replace(name=free[second % len(free)])
            self.write(name, replace(source, functions=(changed, *source.functions[1:])))

    def _free_name(self, folder: str, pick: int) -> str | None:
        free = [
            name for stem in _STEMS
            if (name := f"{folder}/{stem}{_extension(folder)}") not in self.sources
        ]
        return free[pick % len(free)] if free else None

    def _rename(self, names: list[str], first: int, second: int) -> None:
        name = names[first % len(names)]
        source = self.sources[name]
        new = self._free_name(source.folder, second)
        if new is not None:
            (self.root / name).rename(self.root / new)
            self.sources[new] = self.sources.pop(name)
            self.removed.pop(new, None)

    def _delete(self, names: list[str], first: int, second: int) -> None:
        self.delete(names[first % len(names)])

    def _restore(self, names: list[str], first: int, second: int) -> None:
        gone = sorted(set(self.removed) - set(self.sources))
        if gone:
            self.restore(gone[first % len(gone)])

    def _add(self, names: list[str], first: int, second: int) -> None:
        folder = sorted(_FOLDERS)[first % len(_FOLDERS)]
        name = self._free_name(folder, second)
        if name is None:
            return
        beside = [other for other in names if other.startswith(f"{folder}/")]
        imports = beside[second % len(beside)] if beside else None
        self.write(name, Source(_FOLDERS[folder], folder, (
            Function(_NAMES[first % 4], self.number()),
            Function(_NAMES[(first + 1) % 4], self.number(), _NAMES[second % 4]),
        ), imports))

    def _move_function(self, names: list[str], first: int, second: int) -> None:
        name = names[first % len(names)]
        source = self.sources[name]
        beside = [
            other for other in names if other != name
            and self.sources[other].language == source.language
        ]
        if not source.functions or not beside:
            return
        other = beside[second % len(beside)]
        moved = source.functions[second % len(source.functions)]
        target = self.sources[other]
        self.write(name, replace(
            source, functions=tuple(f for f in source.functions if f is not moved),
        ))
        self.write(other, replace(target, functions=(
            *(f for f in target.functions if f.name != moved.name), moved,
        )))

    def _change_import(self, names: list[str], first: int, second: int) -> None:
        name = names[first % len(names)]
        source = self.sources[name]
        beside = [
            other for other in names if other != name
            and self.sources[other].folder == source.folder
        ]
        imports = beside[second % len(beside)] if beside else None
        functions = source.functions
        if functions:
            last = functions[-1]._replace(calls=_NAMES[second % len(_NAMES)])
            functions = (*functions[:-1], last)
        self.write(name, replace(source, imports=imports, functions=functions))

    def _stop_tracking(self, names: list[str], first: int, second: int) -> None:
        self.stop_tracking(names[first % len(names)])

    def _rule(self, names: list[str], first: int, second: int) -> None:
        """Take one rule away, or add one."""
        if self.rules and first % 2:
            self.rules.pop(second % len(self.rules))
        else:
            folder = sorted(_FOLDERS)[second % len(_FOLDERS)]
            stem = _STEMS[first % len(_STEMS)]
            self.rules.append(f"{folder}/{stem}{_extension(folder)}")
        self.write_rules()

    # -- what an update is known to miss ------------------------------------

    def edit_what_an_update_misses(self, before: set[str]) -> None:
        """Edit each file that a known gap would leave stale.

        *before* holds the files there were at the last update. Every gap has
        an expected failure of its own at the end of this module. A gap that is
        closed turns that test red: take its lines out of here then, so that
        the random steps cover it.
        """
        now = set(self.sources)
        stale: set[str] = set()
        for name in now - before:
            stale |= self._importers(name)
        for name in before - now:
            last_of_package = name.startswith("store/") and not any(
                other.startswith("store/") for other in now
            )
            if name not in self.synced or last_of_package:
                stale |= self._importers(name)
        with GraphStore(self.db) as store:
            held = {Path(path).relative_to(self.root).as_posix() for path in store.get_all_files()}
        tracked = set(self.git("ls-files").splitlines())
        stale |= {
            name for name in (now & tracked) - held
            if self.synced.get(name) == self.sources[name].text()
        }
        for name in sorted(stale):
            source = self.sources[name]
            functions = tuple(f._replace(number=self.number()) for f in source.functions)
            self.write(name, replace(source, functions=functions))

    def _importers(self, name: str) -> set[str]:
        return {
            other for other, source in self.sources.items()
            if source.imports == name
            or (source.folder == "cmd" and name.startswith("store/"))
        }

    # -- the graph ----------------------------------------------------------

    @property
    def db(self) -> Path:
        return self.root / ".code-review-graph" / "graph.db"

    def update(self) -> None:
        result = build_or_update_graph(repo_root=str(self.root))
        assert result["status"] == "ok", result
        assert result["build_type"] == "incremental", result
        self.record_commit()

    def record_commit(self) -> None:
        self.synced = {
            name: self.git("show", f"HEAD:{name}")
            for name in self.git("ls-tree", "-r", "--name-only", "HEAD").splitlines()
        }

    def build(self) -> None:
        result = build_or_update_graph(full_rebuild=True, repo_root=str(self.root))
        assert result["status"] == "ok", result

    def fresh_rows(self) -> dict[str, Counter]:
        shutil.rmtree(self.fresh, ignore_errors=True)
        with pytest.MonkeyPatch.context() as patch:
            patch.setenv("CRG_DATA_DIR", str(self.fresh))
            self.build()
        return self.rows(self.fresh / "graph.db")

    def rows(self, db: Path) -> dict[str, Counter]:
        """Every node and edge, but for the ids and the times."""
        rows = {}
        with GraphStore(db) as store:
            for table in ("nodes", "edges"):
                columns = [
                    row["name"] for row in store._conn.execute(f"PRAGMA table_info({table})")
                    if row["name"] not in ("id", "community_id", "updated_at")
                ]
                rows[table] = Counter(
                    "  ".join(f"{name}={self._cell(name, row[name])}" for name in columns)
                    for row in store._conn.execute(f"SELECT * FROM {table}")
                )
        return rows

    def _cell(self, column: str, value: object) -> str:
        if column == "extra" and not self.compare_old_candidates:
            extra = json.loads(str(value))
            if "unresolved_targets" in extra:
                value = json.dumps({
                    key: kept for key, kept in extra.items() if key not in _OLD_CANDIDATES
                })
        return str(value).replace(f"{self.root.as_posix()}/", "")

    def check(self) -> None:
        differences = self.differences()
        if differences:
            raise GraphsDifferError("\n".join(differences))

    def differences(self) -> list[str]:
        updated, fresh = self.rows(self.db), self.fresh_rows()
        assert fresh["nodes"] or not self.sources
        return [
            f"{side} {table}: {row}"
            for table in ("nodes", "edges")
            for side, left, right in (
                ("only in update", updated, fresh), ("only in build", fresh, updated),
            )
            for row in sorted((left[table] - right[table]).elements())
        ]


def _project(folder: Path) -> Project:
    root = (folder / "repo").resolve()
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    project = Project(root, folder / "fresh")
    project.git("init", "-q")
    (root / "go.mod").write_text("module example.com/shop\n\ngo 1.22\n", encoding="utf-8")
    project.write_rules()
    for name, source in _first_sources().items():
        project.write(name, source)
    project.commit()
    project.build()
    project.record_commit()
    return project


@pytest.fixture(scope="module")
def folder(tmp_path_factory):
    return tmp_path_factory.mktemp("update-matches-build")


_ACTIONS = (
    "edit", "rename_function", "rename", "delete", "restore", "add",
    "move_function", "change_import", "stop_tracking", "rule",
)
_STEPS = st.lists(
    st.builds(
        Step, st.sampled_from(_ACTIONS), st.integers(0, 11), st.integers(0, 11), st.booleans(),
    ),
    min_size=1, max_size=8,
)


@settings(
    max_examples=_EXAMPLES, deadline=None, database=None, derandomize=_SEED is None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(steps=_STEPS)
# Every kind of step, half of them committed.
@example(steps=[Step(action, 1, 2, place % 2 == 0) for place, action in enumerate(_ACTIONS)])
# The diff goes on listing a file no longer tracked until that is committed.
@example(steps=[Step("stop_tracking", 0, 0, False), Step("edit", 0, 0, False)])
def test_update_gives_the_graph_a_build_gives(folder, steps):
    project = _project(folder)
    for step in steps:
        note(f"{step}")
        before = set(project.sources)
        project.run(step)
        project.edit_what_an_update_misses(before)
        project.update()
        project.check()


if _SEED is not None:
    seed(int(_SEED))(test_update_gives_the_graph_a_build_gives)


# -- the known gaps -----------------------------------------------------------


def _known_gap(reason: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(strict=True, raises=GraphsDifferError, reason=reason)


@pytest.fixture
def project(tmp_path):
    return _project(tmp_path)


def _updated(project: Project) -> None:
    """Update, where nothing is expected to go wrong yet."""
    project.update()
    assert project.differences() == []


@_known_gap("#1371: a file put back as it was at the last commit stays out of the graph")
@pytest.mark.parametrize("way_out", ["deleted", "ignored"])
def test_gap_file_comes_back_unchanged(project, way_out):
    if way_out == "deleted":
        project.delete("web/a.ts")
    else:
        project.stop_tracking("web/a.ts")
    _updated(project)

    if way_out == "deleted":
        project.restore("web/a.ts")
    else:
        project.rules.clear()
        project.write_rules()
        project.git("add", "web/a.ts")
    project.update()

    project.check()


@_known_gap("PR #1399: importers are not read again when a file Git never tracked is deleted")
def test_gap_untracked_file_is_deleted(project):
    project.write("web/c.ts", Source("ts", "web", (Function("delta", 1),)))
    project.write("web/d.ts", Source("ts", "web", (Function("alpha", 2, "delta"),), "web/c.ts"))
    _updated(project)

    project.delete("web/c.ts")
    project.update()

    project.check()


@_known_gap("an import that found no file is not read again when that file is added")
@pytest.mark.parametrize(("name", "importer"), [
    ("web/c.ts", "web/d.ts"), ("app/c.py", "app/d.py"),
])
def test_gap_file_an_import_waited_for_is_added(project, name, importer):
    language, folder = Path(name).suffix[1:], name.split("/")[0]
    project.write(importer, Source(language, folder, (Function("alpha", 2, "delta"),), name))
    _updated(project)

    project.write(name, Source(language, folder, (Function("delta", 1),)))
    project.update()

    project.check()


@_known_gap("importers of an ignored file are not read again when it goes from the disk")
def test_gap_ignored_file_is_deleted(project):
    project.stop_tracking("web/a.ts")
    project.commit()
    _updated(project)

    project.delete("web/a.ts")
    project.update()

    project.check()


@_known_gap("a Go import is not read again when the last file of its package goes, unless "
            "a call into that package was resolved")
def test_gap_last_file_of_a_go_package_is_deleted(project):
    caller = project.sources["cmd/a.go"]
    project.write("cmd/a.go", replace(caller, functions=(Function("gamma", 9, "delta"),)))
    _updated(project)

    project.delete("store/a.go")
    project.update()

    project.check()


@_known_gap("a call keeps the list of what it could have meant after one of two "
            "same-named functions goes")
def test_gap_old_candidates_stay_on_a_call(project):
    project.compare_old_candidates = True
    caller = project.sources["cmd/a.go"]
    project.write("cmd/a.go", replace(caller, functions=(Function("alpha", 9, "alpha"),)))
    _updated(project)

    project.stop_tracking("store/a.go")
    project.update()

    project.check()


@_known_gap("flows.py: a function that gets its first caller keeps the flow it headed until then")
def test_gap_flow_stays_after_its_head_gets_a_caller(project):
    """Flows are not nodes or edges, so the random steps do not compare them."""
    def flows(db: Path) -> set[str]:
        with GraphStore(db) as store:
            return {
                name.replace(f"{project.root.as_posix()}/", "") for (name,) in store._conn.execute(
                    "SELECT n.qualified_name FROM flows f JOIN nodes n ON n.id = f.entry_point_id"
                )
            }

    assert "app/b.py::gamma" in flows(project.db)
    project.write("app/c.py", Source("py", "app", (Function("delta", 1),)))
    _updated(project)
    project.write("app/c.py", Source("py", "app", (Function("delta", 1, "gamma"),), "app/b.py"))
    _updated(project)

    project.fresh_rows()
    extra = flows(project.db) - flows(project.fresh / "graph.db")
    if extra:
        raise GraphsDifferError(f"only in update flows: {sorted(extra)}")
