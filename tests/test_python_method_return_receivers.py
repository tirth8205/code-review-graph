"""A method's return annotation types the name its call is bound to.

Issue #1261. ``conn = self.connection_from_host(host)`` on a method written
``-> Pool`` left ``conn`` with no type, so ``conn.urlopen(url)`` stayed a
bare ``urlopen`` even though the file says plainly which class it is. Only
module-level ``def`` annotations and ``@property`` getters were read.

The method's own annotation is the only thing read: no method body is
inspected for a return type. Everything else keeps the default: a
method with no annotation, two answers for one method in different branches
of an ``if`` or ``try``, a builtin return, a return that names no one class
(``Any``, ``object``, ``Self``, a type variable, ``A | B``), a decorator that
may wrap the method, and an ``async def`` all leave the call unresolved.

Issue #1297 (PR #1317). A method or class written twice in the same block is
not two answers: Python keeps the later one, so its return is read.

Assertions go through ``query_graph``, the entry point the MCP tool calls,
and name exact targets, as ``tests/test_python_receiver_shapes.py`` does.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import CodeParser
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools import query_graph

# The issue's own sample: three classes share ``urlopen``.
_POOL = '''\
from functools import wraps


def wrap(function):
    @wraps(function)
    def inner(*args, **kwargs):
        return function(*args, **kwargs)
    return inner


class Pool:
    def urlopen(self, url):
        return url


class ProxyManager:
    def urlopen(self, url):
        return None


class Registry:
    def get(self, key):
        return key


class PoolManager:
    def __init__(self):
        self.conn = self.connection_from_host("example.com")

    def urlopen(self, url):
        return url

    def connection_from_host(self, host) -> Pool:
        return Pool()

    def through_annotated_return(self, url):
        conn = self.connection_from_host("example.com")
        return conn.urlopen(url)

    def through_field(self, url):
        return self.conn.urlopen(url)

    def unannotated(self, host):
        return Pool()

    def through_unannotated_return(self, url):
        conn = self.unannotated("example.com")
        return conn.urlopen(url)

    def headers(self) -> dict[str, str]:
        return {}

    def through_builtin_return(self):
        found = self.headers()
        return found.get("host")

    def pair(self) -> tuple[Pool, ProxyManager]:
        return Pool(), ProxyManager()

    def through_tuple_first(self, url):
        conn, proxy = self.pair()
        return conn.urlopen(url)

    def through_tuple_second(self, url):
        conn, proxy = self.pair()
        return proxy.urlopen(url)

    @staticmethod
    def build() -> Pool:
        return Pool()

    def through_static_method(self, url):
        conn = self.build()
        return conn.urlopen(url)

    @wrap
    def wrapped(self) -> Pool:
        return Pool()

    def through_wrapped_method(self, url):
        conn = self.wrapped()
        return conn.urlopen(url)

    async def connect(self) -> Pool:
        return Pool()

    def through_async_without_await(self, url):
        conn = self.connect()
        return conn.urlopen(url)

    def reads_without_calling(self):
        handler = self.connection_from_host
        return handler


class Twice:
    def make(self) -> Pool:
        return Pool()

    def make(self) -> ProxyManager:  # noqa: F811
        return ProxyManager()

    def through_disagreeing_return(self, url):
        conn = self.make()
        return conn.urlopen(url)
'''

_CONNECTIONPOOL = '''\
class HTTPConnectionPool:
    def urlopen(self, url):
        return url
'''

# Same class name, never imported by ``poolmanager``: the edge must not land
# here.
_DECOY = '''\
class HTTPConnectionPool:
    def urlopen(self, url):
        return None
'''

_POOLMANAGER = '''\
from .connectionpool import HTTPConnectionPool


class HostManager:
    def connection_from_host(self, host) -> HTTPConnectionPool:
        return HTTPConnectionPool()

    def through_imported_return(self, url):
        conn = self.connection_from_host("example.com")
        return conn.urlopen(url)
'''

_USE = '''\
from .pool import PoolManager
from .poolmanager import HostManager


def outside_local_return(url):
    manager = PoolManager()
    conn = manager.connection_from_host("example.com")
    return conn.urlopen(url)


def outside_typed_parameter(manager: PoolManager, url):
    conn = manager.connection_from_host("example.com")
    return conn.urlopen(url)


def outside_imported_return(url):
    manager = HostManager()
    conn = manager.connection_from_host("example.com")
    return conn.urlopen(url)


def outside_reads_without_calling():
    manager = PoolManager()
    handler = manager.connection_from_host
    return handler
'''


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("method_returns")
    package = root / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "pool.py").write_text(_POOL, encoding="utf-8")
    (package / "connectionpool.py").write_text(_CONNECTIONPOOL, encoding="utf-8")
    (package / "decoy.py").write_text(_DECOY, encoding="utf-8")
    (package / "poolmanager.py").write_text(_POOLMANAGER, encoding="utf-8")
    (package / "use.py").write_text(_USE, encoding="utf-8")
    db_path = root / ".code-review-graph" / "graph.db"
    store = GraphStore(db_path)
    try:
        full_build(root, store)
        run_post_processing(store)
    finally:
        store.close()
    return root


def _qn(repo_root: Path, relative: str, symbol: str) -> str:
    return f"{(repo_root / relative).resolve().as_posix()}::{symbol}"


def _callers(
    repo_root: Path, qualified_name: str, resolution: str = "all",
) -> set[str]:
    """``callers_of`` through the tool, as the set of caller names.

    ``resolution="direct"`` leaves out calls that match by name only.
    """
    found = query_graph(
        pattern="callers_of", target=qualified_name,
        repo_root=str(repo_root), detail_level="standard", max_results=500,
        resolution=resolution,
    )
    assert found["status"] == "ok", found
    return {result["name"] for result in found["results"]}


def _bindings(repo_root: Path, relative: str, receiver: str) -> dict[int, str]:
    """``receiver_binding`` of each call on *receiver*, by line."""
    _nodes, edges = CodeParser(repo_root=repo_root).parse_file(
        repo_root / relative,
    )
    return {
        edge.line: edge.extra.get("receiver_binding")
        for edge in edges
        if edge.kind == "CALLS" and edge.extra.get("receiver") == receiver
    }


@pytest.fixture(scope="module")
def pool_urlopen_callers(repo) -> set[str]:
    return _callers(repo, _qn(repo, "pkg/pool.py", "Pool.urlopen"))


# ---------------------------------------------------------------------------
# (a) the issue's sample
# ---------------------------------------------------------------------------


def test_a_method_return_annotation_types_the_bound_name(pool_urlopen_callers):
    """``conn = self.connection_from_host()`` with ``-> Pool``."""
    assert "through_annotated_return" in pool_urlopen_callers


def test_the_same_named_methods_on_other_classes_get_nothing(repo):
    for decoy in ("ProxyManager.urlopen", "PoolManager.urlopen"):
        assert "through_annotated_return" not in _callers(
            repo, _qn(repo, "pkg/pool.py", decoy),
        )


def test_a_field_bound_from_a_method_call_is_typed(pool_urlopen_callers):
    """``self.conn = self.connection_from_host()`` in ``__init__``."""
    assert "through_field" in pool_urlopen_callers


def test_a_static_method_called_on_the_instance_is_typed(pool_urlopen_callers):
    assert "through_static_method" in pool_urlopen_callers


# ---------------------------------------------------------------------------
# (b) the returned class is imported from another module
# ---------------------------------------------------------------------------


def test_an_imported_return_class_links_to_its_own_module(repo):
    assert "through_imported_return" in _callers(
        repo, _qn(repo, "pkg/connectionpool.py", "HTTPConnectionPool.urlopen"),
    )


def test_an_imported_return_class_is_not_a_same_named_class_elsewhere(repo):
    decoy = _callers(repo, _qn(repo, "pkg/decoy.py", "HTTPConnectionPool.urlopen"))
    assert "through_imported_return" not in decoy
    assert "outside_imported_return" not in decoy


# ---------------------------------------------------------------------------
# (c) the method is called from another file
# ---------------------------------------------------------------------------


def test_a_method_on_an_instance_from_another_file_is_typed(pool_urlopen_callers):
    """``manager = PoolManager(); conn = manager.connection_from_host()``."""
    assert "outside_local_return" in pool_urlopen_callers


def test_a_typed_parameter_from_another_file_is_typed(pool_urlopen_callers):
    assert "outside_typed_parameter" in pool_urlopen_callers


def test_an_imported_return_class_from_another_file_is_typed(repo):
    """The class the method returns is itself imported by the method's module."""
    assert "outside_imported_return" in _callers(
        repo, _qn(repo, "pkg/connectionpool.py", "HTTPConnectionPool.urlopen"),
    )


# ---------------------------------------------------------------------------
# (d)-(f) no answer or a builtin answer: the call stays bare. A method or
# class written twice in one block: the later one wins
# ---------------------------------------------------------------------------


def test_an_unannotated_method_types_nothing(pool_urlopen_callers):
    assert "through_unannotated_return" not in pool_urlopen_callers


def test_last_method_in_the_class_body_wins(repo, pool_urlopen_callers):
    assert "through_disagreeing_return" not in pool_urlopen_callers
    assert "through_disagreeing_return" in _callers(
        repo, _qn(repo, "pkg/pool.py", "ProxyManager.urlopen"),
    )


def test_last_class_in_the_module_supplies_the_method(tmp_path):
    (tmp_path / "models.py").write_text(
        "class Pool:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "    def use(self, url):\n"
        "        conn = self.make()\n"
        "        return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert "use" in _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"))


def test_last_class_in_the_module_wins_when_the_two_disagree(tmp_path):
    (tmp_path / "models.py").write_text(
        "class Pool:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Other:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "class Maker:\n"
        "    def make(self) -> Other:\n        return Other()\n\n"
        "    def use(self, url):\n"
        "        conn = self.make()\n"
        "        return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert "use" in _callers(tmp_path, _qn(tmp_path, "models.py", "Other.urlopen"))
    assert "use" not in _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"))


def test_classes_in_the_two_branches_of_an_if_still_type_nothing(tmp_path):
    (tmp_path / "models.py").write_text(
        "import os\n\n"
        "class Pool:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Other:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "if os.getenv('FAST'):\n"
        "    class Maker:\n"
        "        def make(self) -> Pool:\n            return Pool()\n"
        "else:\n"
        "    class Maker:\n"
        "        def make(self) -> Other:\n            return Other()\n\n"
        "def use(maker: Maker, url):\n"
        "    conn = maker.make()\n"
        "    return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    assert set(_bindings(tmp_path, "models.py", "conn").values()) == {"unknown"}


def test_last_class_in_another_module_wins(tmp_path):
    (tmp_path / "models.py").write_text(
        "class Pool:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Other:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "class Maker:\n"
        "    def make(self) -> Other:\n        return Other()\n",
        encoding="utf-8",
    )
    (tmp_path / "use.py").write_text(
        "from models import Maker\n\n"
        "def use(maker: Maker, url):\n"
        "    conn = maker.make()\n"
        "    return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert "use" in _callers(tmp_path, _qn(tmp_path, "models.py", "Other.urlopen"))
    assert "use" not in _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"))


def test_a_builtin_return_stays_bare(repo):
    assert "through_builtin_return" not in _callers(
        repo, _qn(repo, "pkg/pool.py", "Registry.get"),
    )
    assert set(_bindings(repo, "pkg/pool.py", "found").values()) == {"builtin"}


def test_a_decorator_that_may_wrap_the_method_types_nothing(pool_urlopen_callers):
    assert "through_wrapped_method" not in pool_urlopen_callers


def test_an_async_method_called_without_await_types_nothing(pool_urlopen_callers):
    """The call gives back a coroutine, not the annotated class."""
    assert "through_async_without_await" not in pool_urlopen_callers


# A name that is no one class: ``Any``, ``object``, ``Self`` or a type variable.
# It must add no evidence, so the constructor in ``__init__`` still types the
# field.
_OPAQUE_HOLDER = '''\
from typing import Any, Self, TypeVar

T = TypeVar("T")


class Pool:
    def urlopen(self, url):
        return url


class Holder{class_params}:
    def __init__(self):
        self.conn = Pool()

    def reset(self):
        self.conn = self._raw()

    def _raw{method_params}(self) -> {annotation}:
        return None

    def use_field(self):
        return self.conn.urlopen("/")

    def use_local(self):
        raw = self._raw()
        return raw.urlopen("/")
'''


def _build(repo_root: Path) -> Path:
    store = GraphStore(repo_root / ".code-review-graph" / "graph.db")
    try:
        full_build(repo_root, store)
        run_post_processing(store)
    finally:
        store.close()
    return repo_root


@pytest.mark.parametrize(
    ("class_params", "method_params", "annotation"),
    [
        ("", "", "Any"),
        ("", "", "object"),
        ("", "", "Self"),
        ("", "", "T"),
        ("", "[U]", "U"),
        ("[K]", "", "K"),
    ],
)
def test_a_return_that_names_no_class_adds_no_evidence(
    tmp_path, class_params, method_params, annotation,
):
    (tmp_path / "models.py").write_text(
        _OPAQUE_HOLDER.format(
            class_params=class_params, method_params=method_params,
            annotation=annotation,
        ),
        encoding="utf-8",
    )
    _build(tmp_path)
    assert "use_field" in _callers(
        tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"),
    )
    assert set(_bindings(tmp_path, "models.py", "raw").values()) == {"unknown"}


# ``-> Pool | Spare`` may give back either class, so it is no one class, the
# same for a method and a top-level ``def``. ``-> Pool | None`` is still Pool.
_UNION_HOLDER = '''\
class Pool:
    def urlopen(self, url):
        return url


class Spare:
    def urlopen(self, url):
        return None


def make_either() -> {annotation}:
    return Pool()


class Holder:
    def __init__(self):
        self.conn = Pool()

    def reset(self):
        self.conn = self._raw()

    def _raw(self) -> {annotation}:
        return None

    def maybe(self) -> "Pool | None":
        return None

    def use_field(self):
        return self.conn.urlopen("/")

    def use_local(self):
        raw = self._raw()
        return raw.urlopen("/")

    def use_function(self):
        either = make_either()
        return either.urlopen("/")

    def use_optional(self):
        found = self.maybe()
        return found.urlopen("/")
'''


@pytest.mark.parametrize(
    "annotation", ["Pool | Spare", "Spare | Pool", '"Pool | None | Spare"'],
)
def test_a_return_that_may_be_two_classes_adds_no_evidence(tmp_path, annotation):
    (tmp_path / "models.py").write_text(
        _UNION_HOLDER.format(annotation=annotation), encoding="utf-8",
    )
    (tmp_path / "use.py").write_text(
        "from models import Holder\n\n"
        "def outside(holder: Holder):\n"
        "    raw = holder._raw()\n"
        "    return raw.urlopen('/')\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    pool_callers = _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"))
    spare_callers = _callers(tmp_path, _qn(tmp_path, "models.py", "Spare.urlopen"))
    assert {"use_field", "use_optional"} <= pool_callers
    assert not {"use_local", "use_function", "outside"} & (pool_callers | spare_callers)
    assert set(_bindings(tmp_path, "models.py", "raw").values()) == {"unknown"}
    assert set(_bindings(tmp_path, "models.py", "either").values()) == {"unknown"}
    assert set(_bindings(tmp_path, "use.py", "raw").values()) == {"unknown"}


@pytest.mark.parametrize(("annotation", "single"), [
    ("Pool | None", True),
    ("None | Pool", True),
    ("Union[Pool, None]", True),
    ("typing.Union[None, Pool]", True),
    ("'Union[Pool, None]'", True),
    ("Optional[Union[Pool, None]]", True),
    ("Pool | Spare", False),
    ("Union[Pool, Spare]", False),
    ("Optional[Pool | Spare]", False),
])
def test_union_parameter_and_factory_agree(tmp_path, annotation, single):
    (tmp_path / "models.py").write_text(
        "import typing\nfrom typing import Optional, Union\n\n"
        "class Pool:\n    def urlopen(self): pass\n\n"
        "class Spare:\n    def urlopen(self): pass\n\n"
        f"def factory() -> {annotation}:\n    return Pool()\n\n"
        f"def parameter(x: {annotation}):\n    if x is not None: x.urlopen()\n\n"
        "def result():\n    x = factory()\n    if x is not None: x.urlopen()\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    expected = {"parameter", "result"} if single else set()
    assert _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen")) == expected
    assert not _callers(tmp_path, _qn(tmp_path, "models.py", "Spare.urlopen"))


# Every place an annotation is read agrees on a union (#1303): a local, a
# field, and the return of a method or of a def in another file.
_UNION_EVERYWHERE = '''\
import typing as t
from typing import Optional, Union


class Pool:
    def urlopen(self):
        pass


class Spare:
    def urlopen(self):
        pass


def load():
    return None


def factory() -> {annotation}:
    return Pool()


def local():
    x: {annotation} = load()
    if x is not None:
        x.urlopen()


class Holder:
    def __init__(self):
        self.conn: {annotation} = load()

    def make(self) -> {annotation}:
        return Pool()

    def field(self):
        if self.conn is not None:
            self.conn.urlopen()

    def method(self):
        x = self.make()
        if x is not None:
            x.urlopen()
'''

_UNION_ELSEWHERE = '''\
from models import Holder, factory


def other_function():
    x = factory()
    if x is not None:
        x.urlopen()


def other_method(holder: Holder):
    x = holder.make()
    if x is not None:
        x.urlopen()
'''


@pytest.mark.parametrize(("annotation", "single"), [
    ("Optional[Pool]", True),
    ("None | Pool", True),
    ("Union[None, Pool]", True),
    ("t.Union[Pool, None]", True),
    ("'Pool | None'", True),
    ("Pool | Spare", False),
    ("Union[Pool, Spare]", False),
    ("t.Optional[Pool | Spare]", False),
])
def test_union_locals_fields_and_other_files_agree(tmp_path, annotation, single):
    (tmp_path / "models.py").write_text(
        _UNION_EVERYWHERE.format(annotation=annotation), encoding="utf-8",
    )
    (tmp_path / "use.py").write_text(_UNION_ELSEWHERE, encoding="utf-8")
    _build(tmp_path)
    expected = (
        {"local", "field", "method", "other_function", "other_method"}
        if single else set()
    )
    assert _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen")) == expected
    assert not _callers(tmp_path, _qn(tmp_path, "models.py", "Spare.urlopen"))


def test_a_union_split_over_lines_is_still_read(tmp_path):
    """A parameter list may break ``Pool | None`` over two lines."""
    (tmp_path / "models.py").write_text(
        "class Pool:\n    def urlopen(self): pass\n\n"
        "class Spare:\n    def urlopen(self): pass\n\n"
        "def single(\n    x: Pool\n    | None,\n):\n    x.urlopen()\n\n"
        "def either(\n    x: Pool\n    | Spare,\n):\n    x.urlopen()\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen")) == {"single"}
    assert not _callers(tmp_path, _qn(tmp_path, "models.py", "Spare.urlopen"))


# ``-> asyncio.Task`` is not the ``Task`` this file defines; ``-> models.Pool``
# is the ``Pool`` of the module ``models`` names, not a same-named decoy; and
# ``-> Outer.Inner`` and ``-> Frame.Part`` are still the nested classes.
_DOTTED_RUNNER = '''\
import asyncio

import pkg.shapes
from pkg import models

from .shapes import Frame


class Task:
    def cancel(self):
        return None


class Outer:
    class Inner:
        def go(self):
            return 1


class Runner:
    def spawn(self) -> asyncio.Task:
        return None

    @property
    def current(self) -> "asyncio.Task":
        return None

    def pool(self) -> models.Pool:
        return models.Pool()

    def use_spawn(self):
        task = self.spawn()
        return task.cancel()

    def use_current(self):
        running = self.current
        return running.cancel()

    def inner(self) -> Outer.Inner:
        return Outer.Inner()

    def use_pool(self):
        conn = self.pool()
        return conn.urlopen("/")

    def use_inner(self):
        found = self.inner()
        return found.go()

    def part(self) -> Frame.Part:
        return Frame.Part()

    def use_part(self):
        piece = self.part()
        return piece.bend()

    def shaped(self) -> pkg.shapes.Task:
        return None

    def use_shaped(self):
        task = self.shaped()
        return task.cancel()
'''

_SHAPES = '''\
class Frame:
    class Part:
        def bend(self):
            return 1


class Task:
    def cancel(self):
        return 2
'''


def test_a_dotted_return_is_read_in_the_module_its_prefix_names(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "models.py").write_text(_PLAIN_POOL, encoding="utf-8")
    (package / "decoy.py").write_text(_PLAIN_POOL, encoding="utf-8")
    (package / "shapes.py").write_text(_SHAPES, encoding="utf-8")
    (package / "runner.py").write_text(_DOTTED_RUNNER, encoding="utf-8")
    (package / "use.py").write_text(
        "from .runner import Runner\n\n"
        "def outside(runner: Runner):\n"
        "    task = runner.spawn()\n"
        "    return task.cancel()\n\n"
        "def outside_inner(runner: Runner):\n"
        "    found = runner.inner()\n"
        "    return found.go()\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert not _callers(tmp_path, _qn(tmp_path, "pkg/runner.py", "Task.cancel"))
    assert {"use_inner", "outside_inner"} <= _callers(
        tmp_path, _qn(tmp_path, "pkg/runner.py", "Inner.go"),
    )
    assert "use_part" in _callers(
        tmp_path, _qn(tmp_path, "pkg/shapes.py", "Part.bend"),
    )
    # ``-> asyncio.Task`` is no class here; ``-> pkg.shapes.Task`` is the one
    # ``pkg/shapes.py`` defines.
    assert sorted(_bindings(tmp_path, "pkg/runner.py", "task").values()) == [
        "class", "unknown",
    ]
    assert "use_shaped" in _callers(
        tmp_path, _qn(tmp_path, "pkg/shapes.py", "Task.cancel"),
    )
    assert set(_bindings(tmp_path, "pkg/use.py", "task").values()) == {"unknown"}
    assert "use_pool" in _callers(
        tmp_path, _qn(tmp_path, "pkg/models.py", "Pool.urlopen"),
    )
    assert not _callers(tmp_path, _qn(tmp_path, "pkg/decoy.py", "Pool.urlopen"))


_DOTTED_PARAMETERS = '''\
import asyncio

import pkg.shapes
import pkg.shapes as sh
from pkg import shapes


class Task:
    def cancel(self):
        return None


class Outer:
    class Inner:
        def go(self):
            return 1


def stop(task: asyncio.Task):
    return task.cancel()


def stop_quoted(task: "asyncio.Task"):
    return task.cancel()


def stop_shape(task: pkg.shapes.Task):
    return task.cancel()


def stop_module(task: shapes.Task):
    return task.cancel()


def stop_alias(task: sh.Task):
    return task.cancel()


def stop_local(task: Task):
    return task.cancel()


def go_inner(found: Outer.Inner):
    return found.go()
'''


def test_a_dotted_parameter_annotation_is_read_in_the_module_its_prefix_names(
    tmp_path,
):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "shapes.py").write_text(_SHAPES, encoding="utf-8")
    (package / "runner.py").write_text(_DOTTED_PARAMETERS, encoding="utf-8")
    _build(tmp_path)
    assert _callers(tmp_path, _qn(tmp_path, "pkg/runner.py", "Task.cancel")) == {
        "stop_local",
    }
    assert {"stop_shape", "stop_module", "stop_alias"} <= _callers(
        tmp_path, _qn(tmp_path, "pkg/shapes.py", "Task.cancel"),
    )
    assert "go_inner" in _callers(
        tmp_path, _qn(tmp_path, "pkg/runner.py", "Inner.go"),
    )


def test_a_dotted_annotation_follows_a_package_re_export(tmp_path):
    """``falcon.Request`` is the class ``falcon/__init__.py`` re-exports (#1296)."""
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text(
        "from .shapes import Task\n", encoding="utf-8",
    )
    (package / "shapes.py").write_text(_SHAPES, encoding="utf-8")
    other = tmp_path / "other"
    other.mkdir()
    (other / "__init__.py").write_text("", encoding="utf-8")
    (other / "tasks.py").write_text(_SHAPES, encoding="utf-8")
    (tmp_path / "use.py").write_text(
        "import pkg\n\n\n"
        "def stop(task: pkg.Task):\n"
        "    return task.cancel()\n\n\n"
        "class Runner:\n"
        "    def spawn(self) -> pkg.Task:\n"
        "        return None\n\n"
        "    def use_spawn(self):\n"
        "        task = self.spawn()\n"
        "        return task.cancel()\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert {"stop", "use_spawn"} <= _callers(
        tmp_path, _qn(tmp_path, "pkg/shapes.py", "Task.cancel"),
    )
    assert not _callers(tmp_path, _qn(tmp_path, "other/tasks.py", "Task.cancel"))


_DOTTED_PARAMETERS_NO_LOCAL = '''\
import asyncio

import pkg.shapes
import pkg.shapes as sh
from pkg import shapes


def stop(task: asyncio.Task):
    return task.cancel()


def stop_shape(task: pkg.shapes.Task):
    return task.cancel()


def stop_module(task: shapes.Task):
    return task.cancel()


def stop_alias(task: sh.Task):
    return task.cancel()
'''


@pytest.mark.parametrize(
    ("files", "caller"),
    [
        # ``pkg`` is a namespace package: no ``__init__.py`` binds it.
        ({"pkg/shapes.py": _SHAPES}, "pkg/runner.py"),
        ({"pkg/shapes.py": _SHAPES}, "app/runner.py"),
        # A src layout read from ``tests/``, where the import reader does not
        # look in ``src/``: the name still answers, as before.
        (
            {"src/pkg/__init__.py": "", "src/pkg/shapes.py": _SHAPES},
            "tests/test_runner.py",
        ),
    ],
    ids=["namespace-package", "namespace-package-outside", "src-layout-tests"],
)
def test_a_dotted_parameter_keeps_its_link_when_the_package_is_hard_to_place(
    tmp_path, files, caller,
):
    for relative, text in {**files, caller: _DOTTED_PARAMETERS_NO_LOCAL}.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _build(tmp_path)
    shapes_file = next(name for name in files if name.endswith("shapes.py"))
    # ``asyncio.Task`` is a standard library class, never a repository one.
    assert _callers(tmp_path, _qn(tmp_path, shapes_file, "Task.cancel")) == {
        "stop_shape", "stop_module", "stop_alias",
    }


@pytest.mark.parametrize(
    ("imports", "annotation"),
    [
        ("from pkg import shapes\nfrom pkg.shapes import Task\n", "shapes.Task"),
        ("import pkg.shapes\nfrom pkg.shapes import Task\n", "pkg.shapes.Task"),
    ],
    ids=["from-import", "plain-import"],
)
def test_a_dotted_parameter_keeps_its_link_beside_an_import_of_the_same_class(
    tmp_path, imports, annotation,
):
    """``from pkg.shapes import Task`` is the ``Task`` of ``shapes.Task`` (#1318)."""
    _write(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/shapes.py": _SHAPES,
        "tests/test_runner.py": (
            f"{imports}\n\n"
            f"def stop(task: {annotation}):\n"
            "    return task.cancel()\n"
        ),
    })
    _build(tmp_path)
    assert _callers(
        tmp_path, _qn(tmp_path, "src/pkg/shapes.py", "Task.cancel"),
        resolution="direct",
    ) == {"stop"}


def test_a_dotted_parameter_is_not_another_class_imported_by_that_name(tmp_path):
    """``Task`` from another module does not answer for ``shapes.Task`` (#1318)."""
    _write(tmp_path, {
        "src/pkg/__init__.py": "",
        "src/pkg/shapes.py": _SHAPES,
        "other.py": _SHAPES,
        "tests/test_runner.py": (
            "from other import Task\n"
            "from pkg import shapes\n\n\n"
            "def stop(task: shapes.Task):\n"
            "    return task.cancel()\n"
        ),
    })
    _build(tmp_path)
    assert not _callers(
        tmp_path, _qn(tmp_path, "other.py", "Task.cancel"), resolution="direct",
    )


def test_a_dotted_variable_annotation_is_read_as_a_parameter_is(tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "shapes.py").write_text(_SHAPES, encoding="utf-8")
    (package / "runner.py").write_text(
        "import asyncio\n\nimport pkg.shapes\n\n\n"
        "class Task:\n"
        "    def cancel(self):\n"
        "        return None\n\n\n"
        "def stop_variable(make):\n"
        "    task: pkg.shapes.Task = make()\n"
        "    return task.cancel()\n\n\n"
        "def stop_outside(make):\n"
        "    task: asyncio.Task = make()\n"
        "    return task.cancel()\n\n\n"
        "class Holder:\n"
        "    task: pkg.shapes.Task\n\n"
        "    def stop_field(self):\n"
        "        return self.task.cancel()\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert not _callers(tmp_path, _qn(tmp_path, "pkg/runner.py", "Task.cancel"))
    assert _callers(tmp_path, _qn(tmp_path, "pkg/shapes.py", "Task.cancel")) == {
        "stop_variable", "stop_field",
    }


def _write(tmp_path: Path, files: dict[str, str]) -> None:
    for relative, text in files.items():
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


_SESSION = "class Session:\n    def close(self):\n        return 1\n"
_QUERY_SET = "class QuerySet:\n    def filter(self):\n        return 1\n"


@pytest.mark.parametrize(
    ("files", "target", "receiver"),
    [
        (
            {
                "app/__init__.py": "",
                "app/orm/__init__.py": "",
                "app/orm/session.py": _SESSION,
                "app/use.py": (
                    "from sqlalchemy import orm\n\n\n"
                    "def f(s: orm.session.Session):\n"
                    "    return s.close()\n\n\n"
                    "def g(make):\n"
                    "    s: orm.session.Session = make()\n"
                    "    return s.close()\n"
                ),
            },
            ("app/orm/session.py", "Session.close"),
            ("app/use.py", "s"),
        ),
        (
            {
                "shop/__init__.py": "",
                "shop/models/__init__.py": "",
                "shop/models/query.py": _QUERY_SET,
                "shop/views.py": (
                    "from django.db import models\n\n\n"
                    "def f(qs: models.query.QuerySet):\n"
                    "    return qs.filter()\n"
                ),
            },
            ("shop/models/query.py", "QuerySet.filter"),
            ("shop/views.py", "qs"),
        ),
    ],
    ids=["sqlalchemy-orm", "django-models"],
)
def test_a_dotted_annotation_under_an_outside_module_links_no_repository_class(
    tmp_path, files, target, receiver,
):
    """``orm.session.Session`` is read in ``sqlalchemy.orm``, not ``./orm`` (#1318)."""
    _write(tmp_path, files)
    assert set(_bindings(tmp_path, *receiver).values()) == {"unknown"}
    _build(tmp_path)
    assert not _callers(tmp_path, _qn(tmp_path, *target), resolution="direct")


def test_a_dotted_annotation_is_read_under_the_module_its_root_is_bound_to(
    tmp_path,
):
    """An alias or a ``from`` import says which module the rest is in (#1318)."""
    _write(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/shapes.py": _SHAPES,
        "other/__init__.py": "",
        "other/shapes.py": _SHAPES,
        # ``shapes.sub`` read from where the caller is would find this file.
        "shapes/__init__.py": "",
        "shapes/sub.py": _SHAPES,
        "lib/__init__.py": "",
        "lib/shapes/__init__.py": "",
        "lib/shapes/sub.py": _SHAPES,
        "lib/use.py": (
            "from . import shapes\n\n\n"
            "def stop_relative(task: shapes.sub.Task):\n"
            "    return task.cancel()\n"
        ),
        "use.py": (
            "import other as pkg\n"
            "import other.shapes\n"
            "from lib import shapes\n\n\n"
            "def stop_alias(task: pkg.shapes.Task):\n"
            "    return task.cancel()\n\n\n"
            "def stop_from(task: shapes.sub.Task):\n"
            "    return task.cancel()\n"
        ),
    })
    _build(tmp_path)
    assert _callers(tmp_path, _qn(tmp_path, "other/shapes.py", "Task.cancel")) == {
        "stop_alias",
    }
    assert _callers(tmp_path, _qn(tmp_path, "lib/shapes/sub.py", "Task.cancel")) == {
        "stop_from", "stop_relative",
    }
    for decoy in ("pkg/shapes.py", "shapes/sub.py"):
        assert not _callers(
            tmp_path, _qn(tmp_path, decoy, "Task.cancel"), resolution="direct",
        )


_USE_PKG_TASK = (
    "import pkg\n\n\n"
    "def stop(task: pkg.Task):\n"
    "    return task.cancel()\n\n\n"
    "def stop_variable(make):\n"
    "    task: pkg.Task = make()\n"
    "    return task.cancel()\n"
)


@pytest.mark.parametrize(
    "init",
    [
        "from .shapes import *\n",
        "from . import shapes\n\nTask = shapes.Task\n",
    ],
    ids=["star-import", "name-alias"],
)
def test_a_dotted_annotation_follows_a_star_or_alias_re_export(tmp_path, init):
    """``pkg.Task`` from ``from .shapes import *`` or ``Task = shapes.Task`` (#1318)."""
    _write(tmp_path, {
        "pkg/__init__.py": init,
        "pkg/shapes.py": _SHAPES,
        "other/__init__.py": "",
        "other/tasks.py": _SHAPES,
        "use.py": _USE_PKG_TASK,
    })
    _build(tmp_path)
    assert _callers(
        tmp_path, _qn(tmp_path, "pkg/shapes.py", "Task.cancel"), resolution="direct",
    ) == {"stop", "stop_variable"}
    assert not _callers(tmp_path, _qn(tmp_path, "other/tasks.py", "Task.cancel"))


def test_a_dotted_parameter_keeps_its_name_when_the_package_makes_it_lazily(
    tmp_path,
):
    """A lazy ``__getattr__`` hides the class: the last name still answers (#1318)."""
    _write(tmp_path, {
        "pkg/__init__.py": (
            "def __getattr__(name):\n"
            "    from . import shapes\n"
            "    return getattr(shapes, name)\n"
        ),
        "pkg/shapes.py": _SHAPES,
        "use.py": "from pkg.shapes import Frame\n" + _USE_PKG_TASK,
    })
    assert set(_bindings(tmp_path, "use.py", "task").values()) == {"class"}
    _build(tmp_path)
    assert _callers(tmp_path, _qn(tmp_path, "pkg/shapes.py", "Task.cancel")) == {
        "stop", "stop_variable",
    }


# ---------------------------------------------------------------------------
# (g) a tuple return annotation
# ---------------------------------------------------------------------------


def test_a_tuple_return_types_each_position(repo, pool_urlopen_callers):
    assert "through_tuple_first" in pool_urlopen_callers
    assert "through_tuple_second" not in pool_urlopen_callers
    assert "through_tuple_second" in _callers(
        repo, _qn(repo, "pkg/pool.py", "ProxyManager.urlopen"),
    )


# ---------------------------------------------------------------------------
# (h) a property that replaces a method of the same name
# ---------------------------------------------------------------------------

# The later ``@property`` wins, so ``self.make()`` calls what the getter gives
# back. The method's ``-> Pool`` no longer says what the call returns.
_SHADOWED = (
    "class Pool:\n"
    "    def urlopen(self, url):\n        return url\n\n"
    "class ProxyManager:\n"
    "    def urlopen(self, url):\n        return None\n\n"
    "class Maker:\n"
    "    def make(self) -> Pool:\n        return Pool()\n\n"
    "    @property\n"
    "    def make(self) -> ProxyManager:  # noqa: F811\n"
    "        return ProxyManager()\n\n"
    "    def use(self, url):\n"
    "        conn = self.make()\n"
    "        return conn.urlopen(url)\n"
)


def test_a_method_a_property_replaces_types_nothing(tmp_path):
    (tmp_path / "models.py").write_text(_SHADOWED, encoding="utf-8")
    assert set(_bindings(tmp_path, "models.py", "conn").values()) == {"unknown"}


def test_a_method_a_property_replaces_in_another_module_types_nothing(tmp_path):
    (tmp_path / "models.py").write_text(_SHADOWED, encoding="utf-8")
    (tmp_path / "use.py").write_text(
        "from models import Maker\n\n"
        "def use(maker: Maker, url):\n"
        "    conn = maker.make()\n"
        "    return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    assert set(_bindings(tmp_path, "use.py", "conn").values()) == {"unknown"}


# ---------------------------------------------------------------------------
# (i) reading a method without calling it is not a property read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("relative", "caller"),
    [
        ("pkg/pool.py", "reads_without_calling"),
        ("pkg/use.py", "outside_reads_without_calling"),
    ],
)
def test_reading_a_method_without_calling_it_adds_no_edge(repo, relative, caller):
    _nodes, edges = CodeParser(repo_root=repo).parse_file(repo / relative)
    assert not [
        edge for edge in edges
        if edge.kind == "CALLS" and edge.extra.get("python_property_read")
    ]
    assert caller not in _callers(
        repo, _qn(repo, "pkg/pool.py", "PoolManager.connection_from_host"),
    )


def test_the_whole_answer_is_exactly_the_shapes_the_files_state(
    pool_urlopen_callers,
):
    """The full set, so a future widening cannot slip past unnoticed."""
    assert pool_urlopen_callers == {
        "through_annotated_return",
        "through_field",
        "through_static_method",
        "through_tuple_first",
        "outside_local_return",
        "outside_typed_parameter",
    }


# ---------------------------------------------------------------------------
# (j) an imported name that is no class: a type variable or a type alias
# ---------------------------------------------------------------------------

_TYPES = '''\
from typing import TypeVar

T = TypeVar("T")
Alias = int
'''

_IMPORTED_OPAQUE_HOLDER = '''\
{import_line}
from .pool import Pool


class Holder:
    def __init__(self):
        self.conn = Pool()

    def reset(self):
        self.conn = self._raw()

    def _raw(self) -> {annotation}:
        return None

    def use_field(self):
        return self.conn.urlopen("/")

    def use_local(self):
        raw = self._raw()
        return raw.urlopen("/")
'''

_PLAIN_POOL = '''\
class Pool:
    def urlopen(self, url):
        return url
'''


@pytest.mark.parametrize(
    ("import_line", "annotation"),
    [
        ("from ._types import T", "T"),
        ("from ._types import Alias", "Alias"),
        ("from . import _types", "_types.T"),
        ("from . import _types", "_types.Alias"),
    ],
)
def test_an_imported_name_that_is_no_class_adds_no_evidence(
    tmp_path, import_line, annotation,
):
    """``from ._types import T`` then ``-> T``: there is no class ``T``."""
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "_types.py").write_text(_TYPES, encoding="utf-8")
    (package / "pool.py").write_text(_PLAIN_POOL, encoding="utf-8")
    (package / "models.py").write_text(
        _IMPORTED_OPAQUE_HOLDER.format(
            import_line=import_line, annotation=annotation,
        ),
        encoding="utf-8",
    )
    (package / "use.py").write_text(
        "from .models import Holder\n\n"
        "def outside(holder: Holder):\n"
        "    raw = holder._raw()\n"
        "    return raw.urlopen('/')\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert "use_field" in _callers(
        tmp_path, _qn(tmp_path, "pkg/pool.py", "Pool.urlopen"),
    )
    assert set(_bindings(tmp_path, "pkg/models.py", "raw").values()) == {"unknown"}
    assert set(_bindings(tmp_path, "pkg/use.py", "raw").values()) == {"unknown"}


def test_a_return_class_a_package_re_exports_is_typed(tmp_path):
    """``from .impl import Pool`` where ``impl/__init__.py`` re-exports it."""
    package = tmp_path / "pkg"
    (package / "impl").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "impl" / "__init__.py").write_text(
        "from .pool import Pool\n", encoding="utf-8",
    )
    (package / "impl" / "pool.py").write_text(_PLAIN_POOL, encoding="utf-8")
    (package / "models.py").write_text(
        "from .impl import Pool\n\n\n"
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "    def inside(self, url):\n"
        "        conn = self.make()\n"
        "        return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    (package / "use.py").write_text(
        "from .models import Maker\n\n"
        "def outside(maker: Maker, url):\n"
        "    conn = maker.make()\n"
        "    return conn.urlopen(url)\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert {"inside", "outside"} <= _callers(
        tmp_path, _qn(tmp_path, "pkg/impl/pool.py", "Pool.urlopen"),
    )


# ---------------------------------------------------------------------------
# (k) across modules: one method written twice, one class written twice
# ---------------------------------------------------------------------------


def _write_maker_and_use(tmp_path: Path, models: str) -> None:
    (tmp_path / "models.py").write_text(
        "class Pool:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Other:\n"
        "    def urlopen(self, url):\n        return url\n\n" + models,
        encoding="utf-8",
    )
    (tmp_path / "use.py").write_text(
        "from models import Maker\n\n"
        "def use(maker: Maker, url):\n"
        "    conn = maker.make()\n"
        "    return conn.urlopen(url)\n",
        encoding="utf-8",
    )


def test_last_method_in_another_module_wins(tmp_path):
    _write_maker_and_use(
        tmp_path,
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "    def make(self) -> Other:  # noqa: F811\n        return Other()\n",
    )
    _build(tmp_path)
    assert "use" in _callers(tmp_path, _qn(tmp_path, "models.py", "Other.urlopen"))
    assert "use" not in _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"))


def test_conditional_methods_still_have_two_possible_returns(tmp_path):
    _write_maker_and_use(
        tmp_path,
        "import os\nclass Maker:\n"
        "    if os.getenv('FAST'):\n"
        "        def make(self) -> Pool: return Pool()\n"
        "    else:\n"
        "        def make(self) -> Other: return Other()\n"
        "    def inside(self):\n"
        "        conn = self.make()\n"
        "        return conn.urlopen('/')\n",
    )
    for module in ("models.py", "use.py"):
        assert set(_bindings(tmp_path, module, "conn").values()) == {"unknown"}


def test_a_class_written_twice_in_another_module_types_nothing(tmp_path):
    """The later ``Maker`` wins and has no ``make``; the first one's is moot."""
    _write_maker_and_use(
        tmp_path,
        "class Maker:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "class Maker:\n"
        "    def other(self):\n        return None\n",
    )
    assert set(_bindings(tmp_path, "use.py", "conn").values()) == {"unknown"}


# ---------------------------------------------------------------------------
# (l) fields: a nested function's parameter, and two classes for one field
# ---------------------------------------------------------------------------


def test_a_nested_function_parameter_is_not_the_receiver(tmp_path):
    """In ``def helper(other)`` inside a method, ``other`` is not ``self``."""
    (tmp_path / "models.py").write_text(
        "class Pool:\n"
        "    def urlopen(self, url):\n        return url\n\n"
        "class Holder:\n"
        "    def make(self) -> Pool:\n        return Pool()\n\n"
        "    def setup(self):\n"
        "        def helper(other):\n"
        "            self.conn = other.make()\n"
        "        return helper\n\n"
        "    def use(self):\n"
        "        return self.conn.urlopen('/')\n",
        encoding="utf-8",
    )
    _build(tmp_path)
    assert "use" not in _callers(tmp_path, _qn(tmp_path, "models.py", "Pool.urlopen"))


_FIELD_CLASH = '''\
class Base:
    def send(self):
        return 1


class Http(Base):
    def send(self):
        return 2


class Pool:
    def urlopen(self, url):
        return url


class BasePool:
    def urlopen(self, url):
        return None


class Client:
    def __init__(self):
        self.adapter = Http()
        self.conn = Pool()

    def default_adapter(self) -> Base:
        return Base()

    @property
    def fallback(self) -> BasePool:
        return BasePool()

    def reset(self):
        self.adapter = self.default_adapter()
        self.conn = self.fallback

    def use_adapter(self):
        return self.adapter.send()

    def use_conn(self):
        return self.conn.urlopen("/")
'''


def test_a_field_two_classes_claim_stays_untyped(tmp_path):
    """A field set from a constructor and from an annotated method or property.

    Fields now read ``self.m()`` returns and ``self.prop`` getters too. When
    that names another class than a constructor elsewhere gives, the two
    contradict and the field is left untyped, as any such clash is, rather
    than picking one.
    """
    (tmp_path / "models.py").write_text(_FIELD_CLASH, encoding="utf-8")
    _build(tmp_path)
    for target in ("Base.send", "Http.send"):
        assert "use_adapter" not in _callers(
            tmp_path, _qn(tmp_path, "models.py", target),
        )
    for target in ("Pool.urlopen", "BasePool.urlopen"):
        assert "use_conn" not in _callers(
            tmp_path, _qn(tmp_path, "models.py", target),
        )
