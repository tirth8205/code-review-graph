"""Go receiver method call resolution and generic receiver unwrapping
(issue #829 / PR #830, issue #832 / PR #833).

These stress the lexical-scope walk beyond the shipped fixture coverage:
closures and goroutines capturing the receiver, shadow leakage between
sibling scopes, else-branch sharing of an if-init binding, assignment (as
opposed to declaration) forms, unicode identifiers with multibyte byte
offsets, labels, method values, cross-package selectors, and deep nesting.
``TestGoGenericReceiverEdges`` covers the generic-receiver unwrapping that
gives generic methods the right parent name. ``TestDeclaredReceiverTypes``
covers the declared type a call on any other value records (issue #1262).
"""

from pathlib import Path

import pytest

from code_review_graph.parser import CodeParser, normalize_file_path


def _parse(source: str):
    parser = CodeParser()
    return parser.parse_bytes(Path("edge_case.go"), source.encode())


def _receiver_calls(edges, method_suffix: str, receiver: str = "a"):
    return [
        edge for edge in edges
        if edge.kind == "CALLS"
        and edge.source.endswith(method_suffix)
        and edge.extra.get("receiver") == receiver
    ]


def _resolution(edges, method_suffix: str, target_suffix: str, receiver: str = "a"):
    return [
        edge.target.endswith(target_suffix)
        for edge in _receiver_calls(edges, method_suffix, receiver)
    ]


def _parents(nodes):
    return {n.name: n.parent_name for n in nodes if n.kind == "Function"}


class TestClosureCapture:
    def test_goroutine_and_defer_closures_keep_receiver(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func (a *A) Save() {}\n"
            "func (a *A) M() {\n"
            "\tgo func() { a.Save() }()\n"
            "\tdefer func() { a.Save() }()\n"
            "\tfunc() { func() { a.Save() }() }()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [True, True, True]

    def test_shadow_inside_closure_body_blocks_resolution(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b *B) Save() {}\n"
            "func (a *A) M() {\n"
            "\tfunc() {\n"
            "\t\tvar a *B\n"
            "\t\ta.Save()\n"
            "\t}()\n"
            "\ta.Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True]


class TestScopeBoundaries:
    def test_else_branch_shares_if_init_shadow(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() bool { return true }\n"
            "func (b *B) Save() bool { return true }\n"
            "func (a *A) M() {\n"
            "\tif a := (&B{}); a.Save() {\n"
            "\t\ta.Save()\n"
            "\t} else {\n"
            "\t\ta.Save()\n"
            "\t}\n"
            "\ta.Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [
            False, False, False, True,
        ]

    def test_sibling_switch_cases_do_not_leak_shadow(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b *B) Save() {}\n"
            "func (a *A) M(x int) {\n"
            "\tswitch x {\n"
            "\tcase 1:\n"
            "\t\tvar a *B\n"
            "\t\ta.Save()\n"
            "\tcase 2:\n"
            "\t\ta.Save()\n"
            "\t}\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True]

    def test_sibling_blocks_do_not_leak_shadow(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b *B) Save() {}\n"
            "func (a *A) M() {\n"
            "\t{\n"
            "\t\ta := &B{}\n"
            "\t\ta.Save()\n"
            "\t}\n"
            "\t{\n"
            "\t\ta.Save()\n"
            "\t}\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True]

    def test_range_assignment_form_keeps_receiver(self):
        # ``for _, a = range`` assigns to the receiver variable; it does not
        # declare a new one, so the static type (and method set) is unchanged.
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func (a *A) Save() {}\n"
            "func (a *A) M() {\n"
            "\tfor _, a = range []*A{nil} {\n"
            "\t\ta.Save()\n"
            "\t}\n"
            "\ta.Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [True, True]

    def test_multi_name_var_declaration_shadows(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b *B) Save() {}\n"
            "func (a *A) M() {\n"
            "\t{\n"
            "\t\tvar x, a *B\n"
            "\t\t_ = x\n"
            "\t\ta.Save()\n"
            "\t}\n"
            "\ta.Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True]

    def test_label_does_not_shadow_receiver(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func (a *A) Save() {}\n"
            "func (a *A) M() {\n"
            "a:\n"
            "\tfor {\n"
            "\t\tbreak a\n"
            "\t}\n"
            "\ta.Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [True]


class TestFalseEdgeGuards:
    def test_sibling_file_method_does_not_bind_to_free_function(self):
        # ``Missing`` the method is defined on A in a sibling file of the
        # same package; this file only has an unrelated free ``Missing``.
        # The parser sees one file at a time, so the call must stay bare
        # rather than bind to the free function.
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func Missing() {}\n"
            "func (a *A) M() { a.Missing() }\n"
        )
        calls = _receiver_calls(edges, "::A.M")
        assert len(calls) == 1
        assert calls[0].target == "Missing"

    def test_cross_package_selector_stays_unresolved(self):
        # ``fmt.Println`` must not bind to a same-file free ``Println``.
        _, edges = _parse(
            "package edge\n"
            'import "fmt"\n'
            "func Println() {}\n"
            "type A struct{}\n"
            "func (a *A) M() {\n"
            '\tfmt.Println("x")\n'
            "}\n"
        )
        calls = [
            edge for edge in edges
            if edge.kind == "CALLS" and edge.source.endswith("::A.M")
        ]
        assert len(calls) == 1
        assert calls[0].target == "Println"
        assert "go_method_receiver" not in calls[0].extra

    def test_two_types_resolve_to_their_own_methods(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Help() {}\n"
            "func (a *A) Do() { a.Help() }\n"
            "func (b *B) Help() {}\n"
            "func (b *B) Do() { b.Help() }\n"
        )
        assert _resolution(edges, "::A.Do", "::A.Help") == [True]
        assert _resolution(edges, "::B.Do", "::B.Help", receiver="b") == [True]

    def test_method_value_creates_no_call_edge_to_method(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func (a *A) Save() {}\n"
            "func (a *A) M() {\n"
            "\tf := a.Save\n"
            "\tf()\n"
            "}\n"
        )
        targets = [
            edge.target for edge in edges
            if edge.kind == "CALLS" and edge.source.endswith("::A.M")
        ]
        assert all(not target.endswith("::A.Save") for target in targets)


class TestReceiverForms:
    def test_value_receiver_resolves(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func (a A) Save() {}\n"
            "func (a A) M() { a.Save() }\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [True]

    def test_parenthesized_receiver_resolves(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func (a *A) Save() {}\n"
            "func (a *A) M() {\n"
            "\t(a).Save()\n"
            "\t((a)).Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [True, True]

    def test_pointer_deref_of_shadowed_binding_stays_unresolved(self):
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b B) Save() {}\n"
            "func (a *A) M() {\n"
            "\t{\n"
            "\t\tvar a *B\n"
            "\t\t(*a).Save()\n"
            "\t}\n"
            "\ta.Save()\n"
            "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True]

    def test_unicode_receiver_and_method_names(self):
        _, edges = _parse(
            "package edge\n"
            "type Alpha struct{}\n"
            "type Beta struct{}\n"
            "func (α *Alpha) Σ() {}\n"
            "func (β *Beta) Σ() {}\n"
            "func (α *Alpha) Μέθοδος() {\n"
            "\tα.Σ()\n"
            "\t{\n"
            "\t\tvar α *Beta\n"
            "\t\tα.Σ()\n"
            "\t}\n"
            "\tα.Σ()\n"
            "}\n"
        )
        assert _resolution(
            edges, "::Alpha.Μέθοδος", "::Alpha.Σ", receiver="α",
        ) == [True, False, True]


class TestScale:
    def test_deeply_nested_shadow_blocks(self):
        # Stay inside _MAX_AST_DEPTH (180): each Go block adds two AST
        # levels, and deeper nesting is dropped by the extraction recursion
        # guard before call edges are ever emitted.
        depth = 80
        inner = "var a *B\na.Save()\n"
        body = "{\n" * depth + inner + "}\n" * depth + "a.Save()\n"
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b *B) Save() {}\n"
            "func (a *A) M() {\n" + body + "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True]

    def test_many_alternating_scopes(self):
        blocks = []
        for _ in range(150):
            blocks.append("{\nvar a *B\na.Save()\n}\na.Save()\n")
        _, edges = _parse(
            "package edge\n"
            "type A struct{}\n"
            "type B struct{}\n"
            "func (a *A) Save() {}\n"
            "func (b *B) Save() {}\n"
            "func (a *A) M() {\n" + "".join(blocks) + "}\n"
        )
        assert _resolution(edges, "::A.M", "::A.Save") == [False, True] * 150


class TestGoGenericReceiverEdges:
    def setup_method(self):
        self.parser = CodeParser()

    def parse(self, src: bytes):
        return self.parser.parse_bytes(Path("edge.go"), src)

    def test_multiple_type_params_value_and_pointer(self):
        nodes, edges = self.parse(
            b"package s\n"
            b"type Map[K comparable, V any] struct{}\n"
            b"func (m Map[K, V]) Get() {}\n"
            b"func (m *Map[K, V]) Set() {}\n"
        )
        assert _parents(nodes) == {"Get": "Map", "Set": "Map"}
        contains = {
            e.target.rsplit("::", 1)[-1]
            for e in edges
            if e.kind == "CONTAINS" and e.source.endswith("::Map")
        }
        assert contains == {"Map.Get", "Map.Set"}

    def test_unnamed_generic_receivers(self):
        nodes, _ = self.parse(
            b"package s\n"
            b"type Box[T any] struct{}\n"
            b"func (Box[T]) A() {}\n"
            b"func (*Box[T]) B() {}\n"
        )
        assert _parents(nodes) == {"A": "Box", "B": "Box"}

    def test_underscore_receiver_name(self):
        nodes, _ = self.parse(
            b"package s\n"
            b"type Box[T any] struct{}\n"
            b"func (_ Box[T]) C() {}\n"
        )
        assert _parents(nodes) == {"C": "Box"}

    def test_non_generic_receivers_unchanged(self):
        nodes, _ = self.parse(
            b"package s\n"
            b"type T struct{}\n"
            b"func (s T) K() {}\n"
            b"func (s *T) L() {}\n"
            b"func (T) M() {}\n"
            b"func (*T) N() {}\n"
        )
        assert _parents(nodes) == {"K": "T", "L": "T", "M": "T", "N": "T"}

    def test_unicode_receiver_type_name(self):
        nodes, _ = self.parse(
            "package s\n"
            "type Böx[T any] struct{}\n"
            "func (b Böx[T]) J() {}\n".encode()
        )
        assert _parents(nodes) == {"J": "Böx"}

    def test_nested_generic_receiver_does_not_crash(self):
        # Illegal Go (receiver type params must be plain identifiers) but
        # tree-sitter parses it; the base type must still win, never Pair.
        nodes, _ = self.parse(b"package s\nfunc (b Box[Pair[K, V]]) D() {}\n")
        assert _parents(nodes).get("D") == "Box"

    def test_comment_inside_receiver_before_pointer(self):
        nodes, _ = self.parse(
            b"package s\ntype T struct{}\nfunc (b /*c*/ *T) G() {}\n"
        )
        assert _parents(nodes) == {"G": "T"}

    def test_comment_between_generic_base_and_type_args(self):
        nodes, _ = self.parse(
            b"package s\n"
            b"type Box[T any] struct{}\n"
            b"func (b Box /*c*/ [T]) E() {}\n"
        )
        assert _parents(nodes) == {"E": "Box"}

    def test_malformed_receivers_do_not_crash(self):
        nodes, _ = self.parse(b"package s\nfunc () H() {}\nfunc (,) I() {}\n")
        parents = _parents(nodes)
        # Both must degrade to top-level functions, never raise.
        assert parents.get("H") is None
        assert parents.get("I") is None

    def test_many_generic_methods_scale(self):
        src = [b"package s", b"type Big[T any] struct{}"]
        for i in range(200):
            src.append(b"func (b *Big[T]) M%d() {}" % i)
        nodes, _ = self.parse(b"\n".join(src) + b"\n")
        parents = _parents(nodes)
        assert len(parents) == 200
        assert set(parents.values()) == {"Big"}


_GO_REPO_FILES = {
    "go.mod": "module example.com/demo\n\ngo 1.22\n",
    "web/web.go": (
        "package web\n"
        "type Context struct{}\n"
        "func (c *Context) String() string { return \"\" }\n"
        "type Echo struct{}\n"
        "func New() *Echo { return &Echo{} }\n"
        "func (e *Echo) NewContext() *Context { return nil }\n"
    ),
}


class TestDeclaredReceiverTypes:
    """The type a Go call's receiver is declared with, stamped on the edge (#1262)."""

    @pytest.fixture()
    def repo(self, tmp_path: Path) -> Path:
        for name, text in _GO_REPO_FILES.items():
            path = tmp_path / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        return tmp_path

    @staticmethod
    def _calls(repo: Path, body: str, header: str = "") -> list:
        path = repo / "mw" / "mw.go"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "package mw\n"
            + (header or 'import "example.com/demo/web"\n')
            + body,
            encoding="utf-8",
        )
        _, edges = CodeParser(repo_root=str(repo)).parse_file(path)
        return [edge for edge in edges if edge.kind == "CALLS"]

    @staticmethod
    def _web(repo: Path) -> str:
        return normalize_file_path((repo / "web").resolve())

    def test_qualified_parameter_records_type_and_package(self, repo):
        (edge,) = self._calls(repo, "func H(c *web.Context) { c.String() }\n")
        assert edge.extra["receiver_type"] == "Context"
        assert edge.extra["receiver_resolution"] == "go_declared_type"
        assert edge.extra["receiver_package_dir"] == self._web(repo)

    @pytest.mark.parametrize("declaration", [
        "var c web.Context",
        "var c *web.Context",
        "c := &web.Context{}",
        "c := web.Context{}",
        "c := new(web.Context)",
        "var c = &web.Context{}",
        "c, _ := x.(*web.Context)",
    ])
    def test_local_declarations_record_the_type(self, repo, declaration):
        calls = self._calls(
            repo, f"func H(x any) {{\n\t{declaration}\n\tc.String()\n}}\n",
        )
        (edge,) = [edge for edge in calls if edge.target == "String"]
        assert edge.extra["receiver_type"] == "Context"
        assert edge.extra["receiver_package_dir"] == self._web(repo)

    def test_aliased_import_resolves_through_its_alias(self, repo):
        (edge,) = self._calls(
            repo,
            "func H(c *w.Context) { c.String() }\n",
            header='import w "example.com/demo/web"\n',
        )
        assert edge.extra["receiver_package_dir"] == self._web(repo)

    def test_unqualified_type_names_the_callers_own_directory(self, repo):
        path = repo / "web" / "handler.go"
        path.write_text(
            "package web\nfunc H(c Context) { c.String() }\n", encoding="utf-8",
        )
        _, edges = CodeParser(repo_root=str(repo)).parse_file(path)
        (edge,) = [edge for edge in edges if edge.kind == "CALLS"]
        assert edge.extra["receiver_type"] == "Context"
        assert edge.extra["receiver_package_dir"] == normalize_file_path(
            path,
        ).rpartition("/")[0]

    def test_package_function_result_records_the_function(self, repo):
        calls = self._calls(repo, "func H() {\n\te := web.New()\n\te.NewContext()\n}\n")
        (edge,) = [edge for edge in calls if edge.target == "NewContext"]
        assert edge.extra["receiver_call"] == "New"
        assert edge.extra["receiver_call_package_dir"] == self._web(repo)
        assert "receiver_type" not in edge.extra

    def test_standard_library_type_records_nothing(self, repo):
        (edge,) = self._calls(
            repo,
            "func H(r *http.Request) { r.Context() }\n",
            header='import "net/http"\n',
        )
        assert edge.extra == {"receiver": "r"}

    def test_inner_rebinding_drops_the_type_in_its_scope_only(self, repo):
        calls = self._calls(
            repo,
            "func H(c *web.Context, items []any) {\n"
            "\tfor _, c := range items {\n"
            "\t\tc.String()\n"
            "\t}\n"
            "\tif c := other(); true {\n"
            "\t\tc.String()\n"
            "\t}\n"
            "\tc.String()\n"
            "}\n",
        )
        stamped = [
            edge.extra.get("receiver_type") for edge in calls if edge.target == "String"
        ]
        assert stamped == [None, None, "Context"]

    def test_type_parameter_is_not_a_package_type(self, repo):
        path = repo / "web" / "generic.go"
        path.write_text(
            "package web\n"
            "type Set[T any] struct{}\n"
            "func Each[Context any](c Context) { c.String() }\n"
            "func (s *Set[Context]) Add(c Context) { c.String() }\n",
            encoding="utf-8",
        )
        _, edges = CodeParser(repo_root=str(repo)).parse_file(path)
        calls = [edge for edge in edges if edge.kind == "CALLS"]
        assert len(calls) == 2
        assert all("receiver_type" not in edge.extra for edge in calls)

    def test_dot_import_leaves_unqualified_names_alone(self, repo):
        (edge,) = self._calls(
            repo,
            "func H(c Context) { c.String() }\n",
            header='import . "example.com/demo/web"\n',
        )
        assert "receiver_type" not in edge.extra

    def test_call_on_the_methods_own_receiver_is_not_restamped(self, repo):
        path = repo / "web" / "self.go"
        path.write_text(
            "package web\nfunc (c *Context) Twice() { c.String() }\n",
            encoding="utf-8",
        )
        _, edges = CodeParser(repo_root=str(repo)).parse_file(path)
        (edge,) = [edge for edge in edges if edge.kind == "CALLS"]
        assert edge.extra.get("go_method_receiver") is True
        assert "receiver_type" not in edge.extra

    def test_function_nodes_record_their_single_result(self, repo):
        nodes, _ = CodeParser(repo_root=str(repo)).parse_file(repo / "web" / "web.go")
        functions = {node.name: node for node in nodes if node.kind == "Function"}
        assert functions["New"].return_type == "*Echo"
        assert functions["String"].return_type == "string"
        assert functions["NewContext"].return_type == "*Context"

    def test_method_params_keep_the_receiver(self, repo):
        # Dead-code search reads a method's params for the types in use, and a
        # Go type with methods is in use through its receiver.
        nodes, _ = CodeParser(repo_root=str(repo)).parse_file(repo / "web" / "web.go")
        functions = {node.name: node for node in nodes if node.kind == "Function"}
        assert functions["String"].params == "(c *Context)"

    def test_type_parameter_result_is_not_recorded(self):
        # ``V`` is whatever the caller passes, not the package's own ``V``.
        nodes, _ = _parse(
            "package edge\n"
            "type V struct{}\n"
            "type Set[T any] struct{}\n"
            "func Must[V any](v V, err error) V { return v }\n"
            "func Make[T any]() T { var zero T; return zero }\n"
            "func Ptr[T any]() *T { return nil }\n"
            "func (s *Set[T]) Get() T { var zero T; return zero }\n"
            "func Of[T any](v T) *Set[T] { return nil }\n"
            "func Plain() V { return V{} }\n"
        )
        functions = {node.name: node for node in nodes if node.kind == "Function"}
        assert functions["Must"].return_type is None
        assert functions["Make"].return_type is None
        assert functions["Ptr"].return_type is None
        assert functions["Get"].return_type is None
        assert functions["Of"].return_type == "*Set[T]"
        assert functions["Plain"].return_type == "V"

    def test_several_results_record_no_return_type(self):
        nodes, _ = _parse(
            "package edge\n"
            "type A struct{}\n"
            "func Make() (*A, error) { return nil, nil }\n"
            "func Named() (a *A) { return nil }\n"
            "func Pair() (a, b *A) { return nil, nil }\n"
        )
        functions = {node.name: node for node in nodes if node.kind == "Function"}
        assert functions["Make"].return_type is None
        assert functions["Named"].return_type == "*A"
        assert functions["Pair"].return_type is None


class TestGoTypeShapes:
    """What a Go type is, and which package an embedding names (#1262).

    The resolver trusts a struct's method set to be complete in the graph,
    but not an interface's, and follows ``struct { web.Context }`` only to
    the package the file imports as ``web``.
    """

    def test_type_nodes_record_their_kind(self):
        nodes, _ = _parse(
            "package edge\n"
            "import \"io\"\n"
            "type S struct{}\n"
            "type I interface{ M() }\n"
            "type R io.Reader\n"
            "type L []string\n"
            "type F func() []string\n"
            "type A = S\n"
            "type (\n"
            "\tG struct{}\n"
            "\tH interface{}\n"
            ")\n"
        )
        kinds = {
            node.name: node.extra.get("go_kind")
            for node in nodes if node.kind == "Class"
        }
        assert kinds == {
            "S": "struct", "I": "interface", "R": "named", "L": "other",
            "F": "other", "G": "struct", "H": "interface",
        }

    def test_qualified_embedding_records_the_imported_package(self, tmp_path):
        (tmp_path / "go.mod").write_text("module example.com/demo\n\ngo 1.22\n")
        (tmp_path / "web").mkdir()
        (tmp_path / "web" / "web.go").write_text("package web\ntype Context struct{}\n")
        path = tmp_path / "mw" / "mw.go"
        path.parent.mkdir()
        path.write_text(
            "package mw\n"
            "import (\n"
            "\t\"sync\"\n"
            "\t\"github.com/acme/kit\"\n"
            "\tw \"example.com/demo/web\"\n"
            ")\n"
            "type Base struct{}\n"
            "type Context struct {\n"
            "\t*w.Context\n"
            "\tsync.Mutex\n"
            "\tkit.Box\n"
            "\tBase\n"
            "}\n",
            encoding="utf-8",
        )
        _, edges = CodeParser(repo_root=str(tmp_path)).parse_file(path)
        embeds = {
            edge.target: edge.extra.get("go_package_dir")
            for edge in edges if edge.kind == "INHERITS"
        }
        assert embeds == {
            "w.Context": normalize_file_path((tmp_path / "web").resolve()),
            # The standard library is outside the graph: no stamp.
            "sync.Mutex": None,
            # So is a module that is not here.
            "kit.Box": None,
            # The file's own package needs none.
            "Base": None,
        }
        # Only the standard library is surely not the repository's. A module
        # path with a dot may be a go.work neighbour. See: #1292
        standard = {
            edge.target for edge in edges
            if edge.kind == "INHERITS" and edge.extra.get("go_standard_library") is True
        }
        assert standard == {"sync.Mutex"}
