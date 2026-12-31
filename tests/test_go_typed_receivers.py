"""Go method calls on a value whose type the source writes out (issue #1262).

``func Handler(c *web.Context) { c.String(200, "ok") }`` can only call
``Context.String``. Before the fix the call was AMBIGUOUS between every
``String`` method in the imported package, because Go recorded the
receiver's name and never its type. The parser now records the declared
type (parameter, ``var``, composite literal, ``new(T)``) and the package
directory it lives in, or the package-level function whose single result
gives the type (``e := web.New()``). The graph resolver keeps only that
type's method in that package directory, wherever in the package the method
is declared, or the method it gets from a type it embeds. A same-named alias or
wrapper, an interface, and a function whose result is a type parameter must not
bind the call to some other type's method.

Every case drives ``full_build`` / ``incremental_update`` on a scratch tree
and reads the stored graph back.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.postprocessing import run_post_processing
from code_review_graph.tools.query import query_graph

_GO_MOD = "module example.com/demo\n\ngo 1.22\n"

_WEB = (
    "package web\n"
    "\n"
    "type Context struct{}\n"
    "\n"
    "func (c *Context) String(code int, s string) error {\n"
    "\treturn nil\n"
    "}\n"
    "\n"
    "type Echo struct{}\n"
    "\n"
    "func New() *Echo {\n"
    "\treturn &Echo{}\n"
    "}\n"
    "\n"
    "func (e *Echo) NewContext() *Context {\n"
    "\treturn &Context{}\n"
    "}\n"
)

_OTHER = (
    "package web\n"
    "\n"
    "type Value struct{}\n"
    "\n"
    "func (v *Value) String(code int, s string) error {\n"
    "\treturn nil\n"
    "}\n"
    "\n"
    "type Router struct{}\n"
    "\n"
    "func (r *Router) NewContext() *Context {\n"
    "\treturn nil\n"
    "}\n"
)

_MW = (
    "package mw\n"
    "\n"
    'import "example.com/demo/web"\n'
    "\n"
    "func Handler(c *web.Context) error {\n"
    '\treturn c.String(200, "ok")\n'
    "}\n"
    "\n"
    "func Setup() *web.Context {\n"
    "\te := web.New()\n"
    "\treturn e.NewContext()\n"
    "}\n"
)


def _write(root: Path, files: dict[str, str]) -> None:
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")


def _issue_repo(root: Path, **overrides: str) -> None:
    files = {
        "go.mod": _GO_MOD,
        "web/web.go": _WEB,
        "web/other.go": _OTHER,
        "mw/mw.go": _MW,
    }
    files.update({name.replace("__", "/") + ".go": text for name, text in overrides.items()})
    _write(root, files)


def _store(root: Path) -> GraphStore:
    return GraphStore(root / ".code-review-graph" / "graph.db")


def _build(root: Path, store: GraphStore) -> None:
    """A full build as the CLI runs it: parse, then post-process."""
    full_build(root, store)
    run_post_processing(store)


def _update(root: Path, store: GraphStore, changed: list[str]) -> None:
    incremental_update(root, store, changed_files=changed)
    run_post_processing(store)


def _calls(store: GraphStore, root: Path, source_suffix: str) -> list[dict]:
    """Every CALLS edge out of the function whose name ends ``source_suffix``."""
    prefix = f"{root.resolve().as_posix()}/"
    alt_prefix = f"{root.as_posix()}/"
    rows = store._conn.execute(
        "SELECT source_qualified, target_qualified, extra, confidence_tier "
        "FROM edges WHERE kind = 'CALLS' ORDER BY line, id",
    ).fetchall()
    found = []
    for source, target, extra, tier in rows:
        if not source.endswith(source_suffix):
            continue
        payload = json.loads(extra or "{}")
        found.append({
            "target": target.replace(prefix, "").replace(alt_prefix, ""),
            "extra": payload,
            "tier": tier,
            "ambiguous": sorted(
                candidate.replace(prefix, "").replace(alt_prefix, "")
                for candidate in payload.get("ambiguous_targets", [])
            ),
        })
    return found


def _call(store: GraphStore, root: Path, source_suffix: str, method: str) -> dict:
    matches = [
        edge for edge in _calls(store, root, source_suffix)
        if edge["target"].rsplit(".", 1)[-1].rsplit("::", 1)[-1] == method
    ]
    assert len(matches) == 1, matches
    return matches[0]


def _bound(edge: dict, target: str) -> None:
    assert edge["target"] == target, edge
    assert "ambiguous_targets" not in edge["extra"], edge
    assert "unresolved_targets" not in edge["extra"], edge
    assert edge["tier"] != "AMBIGUOUS", edge


def _undecided(edge: dict, method: str, candidates: list[str]) -> None:
    """The call stays AMBIGUOUS between exactly these methods."""
    assert edge["target"] == method, edge
    assert edge["ambiguous"] == sorted(candidates), edge
    assert edge["tier"] == "AMBIGUOUS", edge


class TestIssueRepository:
    def test_chain_through_repository_field_keeps_imported_method(self, tmp_path):
        _issue_repo(
            tmp_path,
            orders__service=(
                "package orders\ntype Service struct{}\n"
                "func (s *Service) CreateOrder(id string) error { return nil }\n"
            ),
            api__handler=(
                'package api\nimport "example.com/demo/orders"\n'
                "type Handler struct{ svc *orders.Service }\n"
                'func (h *Handler) Create() { _ = h.svc.CreateOrder("1") }\n'
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "handler.go::Handler.Create", "CreateOrder")
            _bound(edge, "orders/service.go::Service.CreateOrder")
            assert edge["tier"] == "INFERRED"

    @pytest.mark.parametrize("chain", ["x.a", "getClient(cfg)", "getClient(cfg.URL)"])
    def test_unknown_chain_keeps_staging_import_evidence(self, tmp_path, chain):
        _issue_repo(
            tmp_path,
            web__web=_WEB + "\nfunc (c *Context) Set() {}\n",
            mw__mw=(
                'package mw\nimport "example.com/demo/web"\n'
                f"func Unknown() {{ x := f(); {chain}.Set() }}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "mw.go::Unknown", "Set")
            _bound(edge, "web/web.go::Context.Set")

    def test_chain_rechecks_root_type_on_update(self, tmp_path):
        source = (
            'package mw\nimport (\n h "net/http"\n "example.com/demo/web"\n)\n'
            'type Local struct { Header *web.Context }\n'
            'func Handle(req *Local) { req.Header.Set() }\n'
        )
        _issue_repo(
            tmp_path,
            web__web=_WEB + "\nfunc (c *Context) Set() {}\n",
            mw__mw=source,
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            target = "web/web.go::Context.Set"
            _bound(_call(store, tmp_path, "mw.go::Handle", "Set"), target)
            _write(tmp_path, {"mw/mw.go": source.replace("*Local", "*h.Request")})
            _update(tmp_path, store, ["mw/mw.go"])
            edge = _call(store, tmp_path, "mw.go::Handle", "Set")
            assert edge["tier"] == "UNRESOLVED", edge
            assert "bare_call_target" not in edge["extra"]
            _write(tmp_path, {"mw/mw.go": source})
            _update(tmp_path, store, ["mw/mw.go"])
            _bound(_call(store, tmp_path, "mw.go::Handle", "Set"), target)

    def test_chained_selectors_do_not_borrow_an_imported_method(self, tmp_path):
        _issue_repo(
            tmp_path,
            web__web=_WEB + "\nfunc (c *Context) Set(key string, val any) {}\n",
            mw__mw=(
                "package mw\n\n"
                'import (\n\t"net/http"\n\tw "example.com/demo/web"\n)\n\n'
                "func Request(req *http.Request) { req.Header.Set(\"X\", \"1\") }\n"
                "func Response(r http.ResponseWriter) { r.Header().Set(\"X\", \"1\") }\n"
                "func Direct(c *w.Context) { c.Set(\"X\", \"1\") }\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(_call(store, tmp_path, "mw.go::Direct", "Set"), "web/web.go::Context.Set")
            for caller in ("Request", "Response"):
                edge = _call(store, tmp_path, f"mw.go::{caller}", "Set")
                assert edge["target"] == "Set", edge
                assert edge["tier"] == "UNRESOLVED", edge

    def test_parameter_and_constructor_result_bind_to_their_types(self, tmp_path):
        _issue_repo(tmp_path)
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/web.go::Context.String",
            )
            _bound(
                _call(store, tmp_path, "mw.go::Setup", "NewContext"),
                "web/web.go::Echo.NewContext",
            )

    def test_callers_of_follow_the_declared_type(self, tmp_path):
        _issue_repo(tmp_path)
        with _store(tmp_path) as store:
            _build(tmp_path, store)
        web = (tmp_path / "web").resolve().as_posix()

        def callers(qualified: str) -> set[str]:
            result = query_graph("callers_of", qualified, str(tmp_path))
            return {node["name"] for node in result["results"]}

        assert "Handler" in callers(f"{web}/web.go::Context.String")
        assert "Handler" not in callers(f"{web}/other.go::Value.String")
        assert "Setup" in callers(f"{web}/web.go::Echo.NewContext")
        assert "Setup" not in callers(f"{web}/other.go::Router.NewContext")

    def test_tests_for_follow_the_declared_type(self, tmp_path):
        _issue_repo(
            tmp_path,
            mw__mw_test=(
                "package mw\n"
                "\n"
                "import (\n"
                '\t"testing"\n'
                "\n"
                '\t"example.com/demo/web"\n'
                ")\n"
                "\n"
                "func TestReply(t *testing.T) {\n"
                "\tc := &web.Context{}\n"
                '\t_ = c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
        web = (tmp_path / "web").resolve().as_posix()

        def tests(qualified: str) -> set[str]:
            result = query_graph("tests_for", qualified, str(tmp_path))
            return {node["name"] for node in result["results"]}

        assert "TestReply" in tests(f"{web}/web.go::Context.String")
        assert "TestReply" not in tests(f"{web}/other.go::Value.String")

    def test_incremental_update_keeps_the_binding(self, tmp_path):
        _issue_repo(tmp_path)
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            (tmp_path / "mw" / "mw.go").write_text(
                _MW + "\nfunc Extra() {}\n", encoding="utf-8",
            )
            _update(tmp_path, store, ["mw/mw.go"])
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/web.go::Context.String",
            )
            (tmp_path / "web" / "web.go").write_text(
                _WEB + "\nfunc Unrelated() {}\n", encoding="utf-8",
            )
            (tmp_path / "web" / "other.go").write_text(
                _OTHER + "\nfunc Unrelated2() {}\n", encoding="utf-8",
            )
            _update(tmp_path, store, ["web/web.go", "web/other.go"])
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/web.go::Context.String",
            )
            _bound(
                _call(store, tmp_path, "mw.go::Setup", "NewContext"),
                "web/web.go::Echo.NewContext",
            )


class TestWhereTheMethodLives:
    def test_method_declared_in_a_different_file_from_its_type(self, tmp_path):
        _issue_repo(
            tmp_path,
            web__web=(
                "package web\n"
                "\n"
                "type Context struct{}\n"
            ),
            web__context_methods=(
                "package web\n"
                "\n"
                "func (c *Context) String(code int, s string) error {\n"
                "\treturn nil\n"
                "}\n"
                "\n"
                "type Echo struct{}\n"
                "\n"
                "func New() *Echo { return &Echo{} }\n"
                "\n"
                "func (e *Echo) NewContext() *Context { return &Context{} }\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/context_methods.go::Context.String",
            )

    def test_unqualified_type_used_from_a_sibling_file(self, tmp_path):
        _issue_repo(
            tmp_path,
            web__handler=(
                "package web\n"
                "\n"
                "func Handle(c *Context) error {\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
                "\n"
                "func Build() *Context {\n"
                "\te := New()\n"
                "\treturn e.NewContext()\n"
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "handler.go::Handle", "String"),
                "web/web.go::Context.String",
            )
            _bound(
                _call(store, tmp_path, "handler.go::Build", "NewContext"),
                "web/web.go::Echo.NewContext",
            )

    def test_same_type_name_in_another_package_is_not_chosen(self, tmp_path):
        _issue_repo(
            tmp_path,
            other__ctx=(
                "package other\n"
                "\n"
                "type Context struct{}\n"
                "\n"
                "func (c *Context) String(code int, s string) error {\n"
                "\treturn nil\n"
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/web.go::Context.String",
            )

    def test_missing_method_is_not_taken_from_a_same_named_type_elsewhere(
        self, tmp_path,
    ):
        # ``web.Context`` has no ``Close``. The imported ``other.Context`` does,
        # and the import alone used to be enough to bind the call to it.
        _issue_repo(
            tmp_path,
            other__ctx=(
                "package other\n"
                "\n"
                "type Context struct{}\n"
                "\n"
                "func (c *Context) Close() {}\n"
            ),
            mw__shut=(
                "package mw\n"
                "\n"
                "import (\n"
                '\t"example.com/demo/other"\n'
                '\t"example.com/demo/web"\n'
                ")\n"
                "\n"
                "var _ = other.Context{}\n"
                "\n"
                "func Shut(c *web.Context) {\n"
                "\tc.Close()\n"
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "shut.go::Shut", "Close")
            assert edge["target"] == "Close", edge
            # Nothing in the graph answers, so the name fallback does not
            # hand the call to ``other.Context`` either.
            assert edge["extra"].get("unresolved_targets") == [], edge
        other = (tmp_path / "other").resolve().as_posix()
        result = query_graph("callers_of", f"{other}/ctx.go::Context.Close", str(tmp_path))
        assert "Shut" not in {node["name"] for node in result["results"]}

    def test_method_promoted_from_an_embedded_struct_still_resolves(self, tmp_path):
        _issue_repo(
            tmp_path,
            web__web=_WEB.replace(
                "type Context struct{}", "type Context struct {\n\tBase\n}",
            ),
            web__base=(
                "package web\n"
                "\n"
                "type Base struct{}\n"
                "\n"
                "func (b *Base) Reset() {}\n"
            ),
            mw__mw=_MW + (
                "\n"
                "func Clear(c *web.Context) {\n"
                "\tc.Reset()\n"
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "mw.go::Clear", "Reset"),
                "web/base.go::Base.Reset",
            )


_BOTH_STRINGS = ["web/other.go::Value.String", "web/web.go::Context.String"]


class TestSameNamedTypeOfAnotherPackage:
    """An alias or a wrapper with the declared type's name reaches another package.

    ``type Context = web.Context`` declares no ``Context`` of its own, and
    ``type Context struct { *web.Context }`` gets ``String`` from the type it
    embeds. Neither may bind the call to some other type's ``String``.
    """

    def test_alias_in_the_callers_package(self, tmp_path):
        _issue_repo(
            tmp_path,
            mw__mw=(
                "package mw\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "type Context = web.Context\n"
                "\n"
                "func Handler(c *Context) error {\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _undecided(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "String", _BOTH_STRINGS,
            )

    def test_alias_in_a_facade_package(self, tmp_path):
        _issue_repo(
            tmp_path,
            app__app=(
                "package app\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "type Context = web.Context\n"
                "\n"
                "func New() *Context { return nil }\n"
            ),
            mw__mw=(
                "package mw\n"
                "\n"
                "import (\n"
                '\t"example.com/demo/app"\n'
                '\t"example.com/demo/web"\n'
                ")\n"
                "\n"
                "var _ = web.New\n"
                "\n"
                "func Handler(c *app.Context) error {\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
                "\n"
                "func Build() error {\n"
                "\tc := app.New()\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            for caller in ("mw.go::Handler", "mw.go::Build"):
                _undecided(
                    _call(store, tmp_path, caller, "String"), "String", _BOTH_STRINGS,
                )

    def test_alias_keeps_the_name_fallback_open(self, tmp_path):
        # ``mw`` imports only the facade, so no candidate has import evidence
        # and the call stays bare. ``callers_of`` may still offer it.
        _issue_repo(
            tmp_path,
            app__app=(
                "package app\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "type Context = web.Context\n"
            ),
            mw__mw=(
                "package mw\n"
                "\n"
                'import "example.com/demo/app"\n'
                "\n"
                "func Handler(c *app.Context) error {\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "mw.go::Handler", "String")
            assert edge["target"] == "String", edge
        web = (tmp_path / "web").resolve().as_posix()
        result = query_graph("callers_of", f"{web}/web.go::Context.String", str(tmp_path))
        assert "Handler" in {node["name"] for node in result["results"]}

    def test_wrapper_embedding_the_same_named_type(self, tmp_path):
        _issue_repo(
            tmp_path,
            mw__mw=(
                "package mw\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "type Context struct {\n"
                "\t*web.Context\n"
                "}\n"
                "\n"
                "func Handler(c *Context) error {\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/web.go::Context.String",
            )

    def test_method_promoted_through_two_embeddings(self, tmp_path):
        _issue_repo(
            tmp_path,
            web__wrap=(
                "package web\n"
                "\n"
                "type Wrapper struct {\n"
                "\tContext\n"
                "}\n"
            ),
            mw__mw=(
                "package mw\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "type Context struct {\n"
                "\tweb.Wrapper\n"
                "}\n"
                "\n"
                "func Handler(c Context) error {\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(
                _call(store, tmp_path, "mw.go::Handler", "String"),
                "web/web.go::Context.String",
            )


_RENDER = (
    "package web\n"
    "\n"
    "type Renderer interface {\n"
    "\tRender() string\n"
    "}\n"
    "\n"
    "type Namer interface {\n"
    "\tName() string\n"
    "}\n"
    "\n"
    "type Named interface {\n"
    "\tNamer\n"
    "}\n"
    "\n"
    "type HTML struct{}\n"
    "\n"
    'func (h *HTML) Render() string { return "" }\n'
    "\n"
    'func (h *HTML) Name() string { return "" }\n'
    "\n"
    "type JSON struct{}\n"
    "\n"
    'func (j *JSON) Render() string { return "" }\n'
    "\n"
    'func Render() string { return "" }\n'
)


class TestInterfaceTypedReceivers:
    """A call on an interface may run any implementer's method, as before."""

    @pytest.fixture()
    def repo(self, tmp_path):
        _issue_repo(
            tmp_path,
            web__render=_RENDER,
            mw__show=(
                "package mw\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "func Show(r web.Renderer) string {\n"
                "\treturn r.Render()\n"
                "}\n"
                "\n"
                "func Label(n web.Named) string {\n"
                "\treturn n.Name()\n"
                "}\n"
            ),
        )
        return tmp_path

    def test_every_implementer_stays_a_candidate(self, repo):
        with _store(repo) as store:
            _build(repo, store)
            _undecided(
                _call(store, repo, "show.go::Show", "Render"),
                "Render",
                ["web/render.go::HTML.Render", "web/render.go::JSON.Render"],
            )

    def test_interface_embedding_another_reaches_its_one_implementer(self, repo):
        with _store(repo) as store:
            _build(repo, store)
            _bound(
                _call(store, repo, "show.go::Label", "Name"),
                "web/render.go::HTML.Name",
            )



_GH = "package gh\n\ntype Config interface {\n\tToken() string\n}\n"

_CONFIG = (
    "package config\n"
    "\n"
    "type Config struct{}\n"
    "\n"
    'func (c *Config) Token() string { return "" }\n'
)

_FAKE = (
    "package fake\n"
    "\n"
    "type Stub struct{}\n"
    "\n"
    'func (s *Stub) Token() string { return "" }\n'
)

_IMPORTS = (
    "import (\n"
    '\t"example.com/demo/config"\n'
    '\t"example.com/demo/fake"\n'
    '\t"example.com/demo/gh"\n'
    ")\n"
    "\n"
    "var _ = config.Config{}\n"
    "var _ = fake.Stub{}\n"
)

_BOTH_TOKENS = ["config/config.go::Config.Token", "fake/fake.go::Stub.Token"]

_LOCK = (
    "package lock\n\ntype Mutex struct{}\n\nfunc (m *Mutex) Lock() {}\n\n"
    "func (m *Mutex) Reset() {}\n"
)

_LOCK_IMPORTS = (
    'package store\n\nimport (\n\t"sync"\n\n\t"example.com/demo/lock"\n)\n\n'
    "var _ = lock.Mutex{}\n\nvar _ sync.Locker\n\n"
)


class TestWhatTheGraphCannotSee:
    """A declared type whose methods the graph does not hold in full.

    An interface runs the method of whatever value it holds, even a type
    with its own name. A struct the graph holds in full, with no such
    method, calls a func-typed field, which no method answers. An embedding
    from outside the repository is not a same-named repository type.
    """

    def test_interface_sharing_its_name_with_an_implementer(self, tmp_path):
        # ``gh.Config`` may hold a ``config.Config``: dropping that one left
        # ``fake.Stub.Token`` alone, and it won on import evidence.
        _write(tmp_path, {
            "go.mod": _GO_MOD,
            "gh/gh.go": _GH,
            "config/config.go": _CONFIG,
            "fake/fake.go": _FAKE,
            "cmd/cmd.go": (
                "package cmd\n\n" + _IMPORTS
                + "\nfunc Run(c gh.Config) string {\n\treturn c.Token()\n}\n"
            ),
        })
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _undecided(_call(store, tmp_path, "cmd.go::Run", "Token"), "Token", _BOTH_TOKENS)

    @pytest.mark.parametrize("declaration", [
        # A type defined from an interface is an interface.
        "type Cfg gh.Config",
        # A struct embedding one runs the method of whatever value it holds.
        "type Cfg struct {\n\tgh.Config\n}",
    ], ids=["defined-from-interface", "embeds-interface"])
    def test_type_built_on_an_interface(self, tmp_path, declaration):
        _write(tmp_path, {
            "go.mod": _GO_MOD,
            "gh/gh.go": _GH,
            "config/config.go": _CONFIG,
            "fake/fake.go": _FAKE,
            "cmd/cmd.go": (
                "package cmd\n\n" + _IMPORTS + "\n" + declaration + "\n"
                + "\nfunc Run(c Cfg) string {\n\treturn c.Token()\n}\n"
            ),
        })
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _undecided(_call(store, tmp_path, "cmd.go::Run", "Token"), "Token", _BOTH_TOKENS)

    def test_shallower_interface_comes_before_a_deeper_method(self, tmp_path):
        # ``gh.Config`` is one embedding deep and ``Base`` two, so Go takes
        # ``Token`` from the interface, not from ``Base``.
        _write(tmp_path, {
            "go.mod": _GO_MOD,
            "gh/gh.go": _GH,
            "config/config.go": _CONFIG,
            "fake/fake.go": _FAKE,
            "cmd/cmd.go": (
                "package cmd\n\n" + _IMPORTS
                + "\ntype Base struct{}\n"
                + '\nfunc (b *Base) Token() string { return "" }\n'
                + "\ntype Wrap struct {\n\tBase\n}\n"
                + "\ntype Cfg struct {\n\tgh.Config\n\tWrap\n}\n"
                + "\nfunc Run(c *Cfg) string {\n\treturn c.Token()\n}\n"
            ),
        })
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _undecided(
                _call(store, tmp_path, "cmd.go::Run", "Token"),
                "Token", _BOTH_TOKENS + ["cmd/cmd.go::Base.Token"],
            )

    def test_call_through_a_func_typed_field_binds_to_no_method(self, tmp_path):
        # ``opts.Remotes()`` calls the field. ``git.Client.Remotes`` is no
        # answer, and neither is the type ``Remotes``.
        _write(tmp_path, {
            "go.mod": _GO_MOD,
            "git/client.go": (
                "package git\n"
                "\n"
                "type Client struct{}\n"
                "\n"
                "func (c *Client) Remotes() []string { return nil }\n"
            ),
            "cmd/cmd.go": (
                "package cmd\n"
                "\n"
                'import "example.com/demo/git"\n'
                "\n"
                "type Remotes []string\n"
                "\n"
                "type Options struct {\n"
                "\tGit     *git.Client\n"
                "\tRemotes func() []string\n"
                "}\n"
                "\n"
                "func List(opts *Options) []string {\n"
                "\treturn opts.Remotes()\n"
                "}\n"
            ),
        })
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "cmd.go::List", "Remotes")
            assert edge["target"] == "Remotes", edge
            assert edge["extra"].get("unresolved_targets") == [], edge
        git = (tmp_path / "git").resolve().as_posix()
        result = query_graph("callers_of", f"{git}/client.go::Client.Remotes", str(tmp_path))
        assert "List" not in {node["name"] for node in result["results"]}

    @pytest.mark.parametrize("body", [
        # The file declares another ``Lock`` too, on an unrelated type.
        "type guard struct{}\n\nfunc (g *guard) Lock() {}\n\n"
        "type Store struct {\n\tsync.Mutex\n}\n\nfunc Save(s *Store) {\n\ts.Lock()\n}\n",
        "type Store struct {\n\t*sync.RWMutex\n}\n\nfunc Save(s *Store) {\n\ts.Lock()\n}\n",
        "type inner struct {\n\tsync.Mutex\n}\n\n"
        "type Store struct {\n\tinner\n}\n\nfunc Save(s *Store) {\n\ts.Lock()\n}\n",
        # A call on the method's own receiver.
        "type Store struct {\n\tsync.Mutex\n}\n\nfunc (s *Store) Save() {\n\ts.Lock()\n}\n",
    ], ids=["mutex", "pointer-rwmutex", "nested", "own-receiver"])
    def test_embedded_type_from_outside_is_not_a_same_named_repo_type(self, tmp_path, body):
        # ``sync.Mutex`` is not the repository's ``lock.Mutex``, though the
        # file imports ``lock`` too. No repository method can run. See: #1292
        _write(tmp_path, {
            "go.mod": _GO_MOD,
            "lock/lock.go": _LOCK,
            "store/store.go": _LOCK_IMPORTS + body,
        })
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "Save", "Lock")
            assert edge["target"] == "Lock", edge
            assert edge["extra"].get("unresolved_targets") == [], edge

    @pytest.mark.parametrize(("body", "more", "method", "target"), [
        # ``sync.Mutex`` has no ``Reset``, so Go goes one level deeper.
        (
            "type inner struct {\n\tlock.Mutex\n}\n\n"
            "type Store struct {\n\tsync.Mutex\n\tinner\n}\n\n"
            "func Save(s *Store) {\n\ts.Reset()\n}\n",
            "", "Reset", "lock/lock.go::Mutex.Reset",
        ),
        # An alias has no type node, but it is still the repository's type.
        (
            "type M = lock.Mutex\n\ntype Store struct {\n\tM\n}\n\n"
            "func Save(s *Store) {\n\ts.Lock()\n}\n",
            "", "Lock", "lock/lock.go::Mutex.Lock",
        ),
        # The receiver's own method, declared in another file of its package.
        (
            "type Store struct{}\n\nfunc (s *Store) Save() {\n\ts.Reset()\n}\n",
            "func (s *Store) Reset() {}\n", "Reset", "store/more.go::Store.Reset",
        ),
    ], ids=["deeper-than-mutex", "alias", "own-receiver-other-file"])
    def test_repo_method_next_to_an_outside_embedding_is_kept(
        self, tmp_path, body, more, method, target,
    ):
        _write(tmp_path, {
            "go.mod": _GO_MOD,
            "lock/lock.go": _LOCK,
            "store/store.go": _LOCK_IMPORTS + body,
            "store/more.go": "package store\n\n" + more,
        })
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(_call(store, tmp_path, "Save", method), target)

    @pytest.mark.parametrize("caller", [
        "func Run(s *web.S) {\n\ts.Ping()\n}\n",
        "type W struct {\n\tweb.S\n}\n\nfunc Run(w *W) {\n\tw.Ping()\n}\n",
    ], ids=["declared", "embedded"])
    def test_method_declared_through_an_alias_is_not_dropped(self, tmp_path, caller):
        # ``func (t T) Ping()`` with ``type T = S`` is ``S.Ping``, but the
        # method names ``T``, which has no type node. The call must not be
        # settled as one no method answers.
        _issue_repo(
            tmp_path,
            web__alias=(
                "package web\n\ntype S struct{}\n\ntype T = S\n\nfunc (t T) Ping() {}\n"
            ),
            mw__mw='package mw\n\nimport "example.com/demo/web"\n\n' + caller,
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            _bound(_call(store, tmp_path, "mw.go::Run", "Ping"), "web/alias.go::T.Ping")


_GENERIC = (
    "package web\n"
    "\n"
    "type V struct{}\n"
    "\n"
    "func (v V) String(code int, s string) error { return nil }\n"
    "\n"
    "func Must[V any](v V, err error) V { return v }\n"
    "\n"
    "type T struct{}\n"
    "\n"
    "func (t T) String(code int, s string) error { return nil }\n"
    "\n"
    "func Make[T any]() T {\n"
    "\tvar zero T\n"
    "\treturn zero\n"
    "}\n"
    "\n"
    "func Ptr[T any]() *T { return nil }\n"
)


@pytest.mark.parametrize(
    "value",
    [
        "web.Must(get())",
        "web.Make[*web.Context]()",
        "web.Ptr[web.Context]()",
    ],
    ids=["inferred", "explicit", "pointer"],
)
def test_type_parameter_result_names_no_package_type(tmp_path, value):
    # ``Must`` returns whatever ``V`` is, not the package's own ``V``.
    _issue_repo(
        tmp_path,
        web__util=_GENERIC,
        mw__use=(
            "package mw\n"
            "\n"
            'import "example.com/demo/web"\n'
            "\n"
            "func get() (*web.Context, error) { return nil, nil }\n"
            "\n"
            "func Use() error {\n"
            f"\tc := {value}\n"
            '\treturn c.String(200, "ok")\n'
            "}\n"
        ),
    )
    with _store(tmp_path) as store:
        _build(tmp_path, store)
        edge = _call(store, tmp_path, "use.go::Use", "String")
        assert edge["target"] == "String", edge
        assert "web/web.go::Context.String" in edge["ambiguous"], edge


@pytest.mark.parametrize(
    "declaration",
    [
        "func Use(c web.Context) error {\n",
        "func Use() error {\n\tvar c web.Context\n",
        "func Use() error {\n\tvar c *web.Context = nil\n",
        "func Use() error {\n\tc := &web.Context{}\n",
        "func Use() error {\n\tc := web.Context{}\n",
        "func Use() error {\n\tc := new(web.Context)\n",
        "func Use() error {\n\tvar c = &web.Context{}\n",
        "func Use(x any) error {\n\tc, _ := x.(*web.Context)\n",
        "func Use() error {\n\tvar d web.Context\n\tc := d\n",
    ],
    ids=[
        "value-parameter", "var", "var-pointer", "address-of-literal",
        "literal", "new", "var-from-literal", "type-assertion", "copy",
    ],
)
def test_each_declared_form_binds_to_the_type(tmp_path, declaration):
    _issue_repo(
        tmp_path,
        mw__use=(
            "package mw\n"
            "\n"
            'import "example.com/demo/web"\n'
            "\n"
            f"{declaration}"
            '\treturn c.String(200, "ok")\n'
            "}\n"
        ),
    )
    with _store(tmp_path) as store:
        _build(tmp_path, store)
        _bound(
            _call(store, tmp_path, "use.go::Use", "String"),
            "web/web.go::Context.String",
        )


class TestUnchangedWhereNothingIsKnown:
    def test_inner_rebinding_keeps_the_old_result(self, tmp_path):
        _issue_repo(
            tmp_path,
            mw__mw=(
                "package mw\n"
                "\n"
                'import "example.com/demo/web"\n'
                "\n"
                "func Handler(c *web.Context, items []any) error {\n"
                "\tfor _, c := range items {\n"
                '\t\t_ = c.String(1, "inner")\n'
                "\t}\n"
                '\treturn c.String(200, "ok")\n'
                "}\n"
            ),
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            calls = [
                edge for edge in _calls(store, tmp_path, "mw.go::Handler")
                if edge["target"].endswith("String")
            ]
            assert len(calls) == 2
            inner, outer = calls
            assert "receiver_type" not in inner["extra"]
            assert inner["target"] == "String"
            assert len(inner["extra"].get("ambiguous_targets", [])) == 2
            _bound(outer, "web/web.go::Context.String")

    def test_standard_library_receiver_is_left_alone(self, tmp_path):
        _issue_repo(
            tmp_path,
            mw__http=(
                "package mw\n"
                "\n"
                "import (\n"
                '\t"net/http"\n'
                "\n"
                '\t"example.com/demo/web"\n'
                ")\n"
                "\n"
                "func Serve(r *http.Request) {\n"
                "\t_ = r.Context()\n"
                "\t_ = web.New()\n"
                "}\n"
            ),
            web__web=_WEB + "\nfunc (e *Echo) Context() *Context { return nil }\n",
        )
        with _store(tmp_path) as store:
            _build(tmp_path, store)
            edge = _call(store, tmp_path, "http.go::Serve", "Context")
            assert "receiver_type" not in edge["extra"]
            assert "receiver_package_dir" not in edge["extra"]
            assert "receiver_call" not in edge["extra"]


def test_name_fallback_admits_only_what_the_receiver_can_hold():
    """``callers_of`` and ``tests_for`` read a bare edge by the same rule."""
    extra = {
        "receiver": "c",
        "receiver_type": "Context",
        "receiver_resolution": "go_declared_type",
        "receiver_package_dir": "/repo/web",
    }
    admits = GraphStore._receiver_evidence_admits_candidate
    assert admits(extra, "/repo/web/a.go::Context.String", "/repo/web/a.go", "Context")
    # ``Context`` may be an alias of, or embed, the same-named type of another
    # package. Where the graph knows it does neither, the resolver records
    # that on the edge, and the fallback skips it.
    assert admits(
        extra, "/repo/other/a.go::Context.String", "/repo/other/a.go", "Context",
    )
    # A method call never reaches a package-level function.
    assert not admits(extra, "/repo/web/a.go::String", "/repo/web/a.go", None)
    # ``Context`` may embed ``Base`` and so have its methods.
    assert admits(extra, "/repo/web/b.go::Base.String", "/repo/web/b.go", "Base")
