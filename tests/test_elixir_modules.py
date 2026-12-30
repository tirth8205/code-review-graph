"""Elixir module dependencies through the build and update paths (#1322, PR #1385)."""

import sqlite3
from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.refactor import find_dead_code
from code_review_graph.tools.query import get_impact_radius, query_graph


def _write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path.as_posix()


@pytest.fixture
def store(tmp_path):
    (tmp_path / ".git").mkdir()
    with GraphStore(tmp_path / ".code-review-graph" / "graph.db") as graph:
        yield graph


def _build(root, store):
    assert not full_build(root, store)["errors"]
    # A later postprocess must not turn an alias into a bare function import.
    store.resolve_bare_call_targets()
    store.resolve_bare_tested_by_sources()
    store.refresh_target_resolution()


def _calls(store, source):
    return {e.target_qualified for e in store.get_edges_by_source(source) if e.kind == "CALLS"}


MONEY = """defmodule Shop.Money do
  def round(amount), do: Float.round(amount, 2)
end
"""


@pytest.mark.parametrize(("directive", "expression", "module", "definition", "name"), [
    ("alias Shop.Money", "Enum.map(x, &Money.round/1)", "Shop.Money", "def round(x)", "round"),
    ("require Shop.Money", "Shop.Money.twice(x)", "Shop.Money", "defmacro twice(x)", "twice"),
    ("alias __MODULE__.User", "User.load(x)", "Shop.Accounts.User", "def load(x)", "load"),
    ("", "__MODULE__.User.load(x)", "Shop.Accounts.User", "def load(x)", "load"),
])
def test_remote_use_keeps_function_out_of_dead_code(
    tmp_path, store, directive, expression, module, definition, name,
):
    provider = _write(tmp_path, "provider.ex", f"""defmodule {module} do
  {definition}, do: x
  def unused(x), do: x
end
""")
    caller = _write(tmp_path, "accounts.ex", f"""defmodule Shop.Accounts do
  {directive}
  def run(x), do: {expression}
end
""")
    _build(tmp_path, store)
    target = f"{provider}::{module}.{name}"
    dead = {item["qualified_name"] for item in find_dead_code(store, kind="Function")}
    assert f"{provider}::{module}.unused" in dead
    assert target not in dead
    assert target in _calls(store, f"{caller}::Shop.Accounts.run")


def test_unbound_call_preserves_dead_code_evidence_without_inventing_caller(tmp_path, store):
    provider = _write(tmp_path, "money.ex", MONEY.replace("Float.round(amount, 2)", "amount"))
    caller = _write(tmp_path, "cart.ex", """defmodule Shop.Cart do
  def total(), do: Shop.Money.round()
end
""")
    _build(tmp_path, store)
    assert _calls(store, f"{caller}::Shop.Cart.total") == {"Shop.Money.round"}
    dead = {item["qualified_name"] for item in find_dead_code(store, kind="Function")}
    assert f"{provider}::Shop.Money.round" not in dead


def test_capture_does_not_keep_an_unrelated_function_alive(tmp_path, store):
    # Avoid Float.round in the fixture, which is itself an unbound call to round.
    source = MONEY.replace("Float.round(amount, 2)", "amount")
    provider = _write(tmp_path, "money.ex", source)
    other = _write(tmp_path, "other.ex", source.replace("Shop.Money", "Other"))
    caller = _write(tmp_path, "cart.ex", """defmodule Shop.Cart do
  alias Other
  def mapper(), do: &Shop.Money.round/1
end
""")
    _build(tmp_path, store)
    assert _calls(store, f"{caller}::Shop.Cart.mapper") == {f"{provider}::Shop.Money.round"}
    dead = {item["qualified_name"] for item in find_dead_code(store, kind="Function")}
    assert f"{other}::Other.round" in dead


def test_division_keeps_call_arity_and_private_macros_stay_unbound(tmp_path, store):
    provider = _write(tmp_path, "money.ex", """defmodule Shop.Money do
  def total(), do: 10
  defmacrop hidden(x), do: x
end
""")
    caller = _write(tmp_path, "cart.ex", """defmodule Shop.Cart do
  def run(x), do: {Shop.Money.total() / 2, Shop.Money.hidden(x)}
end
""")
    _build(tmp_path, store)
    assert _calls(store, f"{caller}::Shop.Cart.run") == {
        f"{provider}::Shop.Money.total", "Shop.Money.hidden",
    }


def test_impact_and_callers_across_modules(tmp_path, store):
    money = _write(tmp_path, "lib/shop/money.ex", MONEY)
    cart = _write(tmp_path, "lib/shop/cart.ex", """defmodule Shop.Cart do
  alias Shop.Money
  def total(items), do: items |> Enum.sum() |> Money.round()
end
""")
    invoice = _write(tmp_path, "lib/shop/invoice.ex", """defmodule Shop.Invoice do
  def amount(items), do: Shop.Money.round(Enum.sum(items) * 1.21)
end
""")
    suite = _write(tmp_path, "test/cart_test.exs", """defmodule Shop.CartTest do
  use ExUnit.Case
  alias Shop.Cart
  test "rounds the total", do: assert(Cart.total([1.005, 2.0]) == 3.01)
end
""")
    _build(tmp_path, store)
    for impact in (store.get_impact_radius_sql, store._get_impact_radius_networkx):
        assert set(impact([money], max_depth=1)["impacted_files"]) == {cart, invoice}
        assert set(impact([money], max_depth=2)["impacted_files"]) == {cart, invoice, suite}
    rounding = f"{money}::Shop.Money.round"
    total = f"{cart}::Shop.Cart.total"
    callers = [e for e in store.get_edges_by_target(rounding) if e.kind == "CALLS"]
    assert {e.source_qualified for e in callers} == {total, f"{invoice}::Shop.Invoice.amount"}
    assert all(e.target_resolution == "direct" for e in callers)
    assert _calls(store, rounding) == {"Float.round"}
    tests = [n for n in store.get_nodes_by_file(suite) if n.kind == "Test"]
    assert len(tests) == 1 and "rounds the total" in tests[0].name
    assert total in _calls(store, tests[0].qualified_name)
    assert [e.target_qualified for e in store.get_edges_by_source(total)
            if e.kind == "TESTED_BY"] == [tests[0].qualified_name]
    radius = get_impact_radius(
        ["lib/shop/money.ex"], repo_root=str(tmp_path), detail_level="compact",
    )
    assert set(radius["impacted_files"]) == {
        "lib/shop/cart.ex", "lib/shop/invoice.ex", "test/cart_test.exs",
    }
    result = query_graph("callers_of", rounding, repo_root=str(tmp_path), resolution="direct")
    assert {row["name"] for row in result["results"]} == {"total", "amount"}
    tested = query_graph("tests_for", total, repo_root=str(tmp_path))
    assert tests[0].qualified_name in {row["qualified_name"] for row in tested["results"]}


@pytest.mark.parametrize("directive", ["alias", "require", "use", "import"])
def test_directives_reach_the_declaring_file(tmp_path, store, directive):
    provider = _write(tmp_path, "nonstandard.ex", MONEY)
    user = _write(tmp_path, "client.exs", f"{directive} Shop.Money\n")
    _build(tmp_path, store)
    assert {e.source_qualified for e in store.get_edges_by_target(provider)
            if e.kind == "IMPORTS_FROM"} == {user}


def test_aliases_follow_lexical_order_and_scope(tmp_path, store):
    money = _write(tmp_path, "amount.ex", MONEY)
    other = _write(tmp_path, "other.ex", MONEY.replace("Shop", "Other"))
    user = _write(tmp_path, "app.ex", """defmodule A do
  def before_alias(x), do: Cash.round(x)
  alias Shop.Money, as: Cash
  def first(x), do: Cash.round(x)
  def second(x) do
    alias Other.Money, as: Cash
    Cash.round(x)
  end
  def third(x), do: Cash.round(x)
  alias Other.{Money, Tax}
  def both(x), do: {Cash.round(x), Money.round(x)}
end
defmodule B do
  def last(x), do: Cash.round(x)
end
""")
    _build(tmp_path, store)
    one, two = f"{money}::Shop.Money.round", f"{other}::Other.Money.round"
    assert _calls(store, f"{user}::A.before_alias") == {"Cash.round"}
    assert _calls(store, f"{user}::A.first") == {one}
    assert _calls(store, f"{user}::A.second") == {two}
    assert _calls(store, f"{user}::A.third") == {one}
    assert _calls(store, f"{user}::A.both") == {one, two}
    assert _calls(store, f"{user}::B.last") == {"Cash.round"}


def test_no_guess_from_a_leaf_name_or_wrong_arity(tmp_path, store):
    provider = _write(tmp_path, "amount.ex", """defmodule Shop.Money do
  def round(x), do: x
  defp secret(x), do: x
end
""")
    user = _write(tmp_path, "client.ex", """defmodule Client do
  alias Shop.Money
  def go(m), do: {Other.round(m), m.round(m), round(m), Money.secret(m), Money.round()}
end
""")
    _build(tmp_path, store)
    targets = _calls(store, f"{user}::Client.go")
    assert targets and all(provider not in t for t in targets)
    assert "Other.round" in targets


def test_rebind_after_add_duplicate_delete_and_recreate(tmp_path, store):
    user = _write(tmp_path, "client.ex", "alias Shop.Money\nMoney.round(1)\n")
    _build(tmp_path, store)

    def update(name, expected):
        assert not incremental_update(tmp_path, store, changed_files=[name])["errors"]
        assert _calls(store, user) == {expected}
        imports = [e.target_qualified for e in store.get_edges_by_source(user)
                   if e.kind == "IMPORTS_FROM"]
        assert imports == [expected.partition("::")[0] if "::" in expected else "Shop.Money"]

    provider = _write(tmp_path, "provider.ex", MONEY)
    target = f"{provider}::Shop.Money.round"
    update("provider.ex", target)
    duplicate = _write(tmp_path, "duplicate.ex", MONEY)
    update("duplicate.ex", "Shop.Money.round")
    Path(duplicate).unlink()
    update("duplicate.ex", target)
    Path(provider).unlink()
    assert not incremental_update(tmp_path, store, changed_files=[])["errors"]
    assert _calls(store, user) == {"Shop.Money.round"}
    _write(tmp_path, "provider.ex", MONEY)
    update("provider.ex", target)


def test_exunit_descriptions_are_scoped_to_the_suite(tmp_path, store):
    money = _write(tmp_path, "money.ex", MONEY)
    suite = _write(tmp_path, "billing_test.exs", """defmodule BillingTest do
  use ExUnit.Case, async: true
  describe "invoice" do
    test "rounds" do
      Shop.Money.round(4)
    end
  end
  describe "cart" do
    test "rounds", do: Shop.Money.round(2)
  end
end
defmodule Other do
  test "unrelated", do: :ok
end
""")
    _build(tmp_path, store)
    cases = [n for n in store.get_nodes_by_file(suite) if n.kind == "Test"]
    assert {n.name for n in cases} == {"test invoice rounds", "test cart rounds"}
    assert all(_calls(store, n.qualified_name) == {f"{money}::Shop.Money.round"} for n in cases)


def test_case_templates_in_test_files_count_as_suites(tmp_path, store):
    # Phoenix suites use a case template such as MyApp.DataCase, not ExUnit.Case.
    money = _write(tmp_path, "lib/money.ex", MONEY)
    suite = _write(tmp_path, "test/money_test.exs", """defmodule MoneyTest do
  use MyApp.DataCase, async: true
  test "rounds", do: Shop.Money.round(1)
end
""")
    helper = _write(tmp_path, "test/support/helper.ex", """defmodule Helper do
  use MyApp.DataCase
  test "not a suite", do: Shop.Money.round(1)
end
""")
    _build(tmp_path, store)
    cases = [n for n in store.get_nodes_by_file(suite) if n.kind == "Test"]
    assert [n.name for n in cases] == ["test rounds"]
    assert _calls(store, cases[0].qualified_name) == {f"{money}::Shop.Money.round"}
    assert not [n for n in store.get_nodes_by_file(helper) if n.kind == "Test"]


def test_nested_module_defaults_and_clauses(tmp_path, store):
    provider = _write(tmp_path, "nested.ex", r"""defmodule Shop do
  defmodule Money do
    def round(x, digits \\ 0)
    def round(x, 0), do: x
    def round(x, d) when d > 0, do: Float.round(x, d)
  end
  def total(x), do: Money.round(x)
end
""")
    user = _write(tmp_path, "use.exs", """alias Shop, as: S
S.Money.round(1, 2)
Elixir.Shop.Money.round(3)
Shop.Money.round(4, 5, 6)
""")
    _build(tmp_path, store)
    fn = f"{provider}::Shop.Money.round"
    assert _calls(store, f"{provider}::Shop.total") == {fn}
    assert [(e.line, e.target_qualified) for e in store.get_edges_by_source(user)
            if e.kind == "CALLS"] == [(2, fn), (3, fn), (4, "Shop.Money.round")]


def test_upgrade_reparses_only_elixir_and_retries_failure(tmp_path, store, monkeypatch):
    from code_review_graph.parser import CodeParser

    user = _write(tmp_path, "app.exs", "Shop.Money.round(1)\n")
    provider = _write(tmp_path, "money.ex", MONEY)
    _write(tmp_path, "unrelated.py", "def other(): pass\n")
    _build(tmp_path, store)
    store.set_metadata("elixir_module_version", "1")
    store._conn.execute("DELETE FROM edges WHERE kind = 'CALLS'")
    store.commit()
    parse = CodeParser.parse_bytes
    attempts = []

    def fail_once(self, path, source):
        attempts.append(path.name)
        if path.name == "app.exs" and attempts.count("app.exs") == 1:
            raise ValueError("retry this file")
        return parse(self, path, source)

    monkeypatch.setattr(CodeParser, "parse_bytes", fail_once)
    assert len(incremental_update(tmp_path, store, changed_files=[])["errors"]) == 1
    assert sorted(attempts) == ["app.exs", "money.ex"]
    assert incremental_update(tmp_path, store, changed_files=[])["files_updated"] == 1
    assert _calls(store, user) == {f"{provider}::Shop.Money.round"}
    assert incremental_update(tmp_path, store, changed_files=[])["files_updated"] == 0


def test_non_elixir_files_are_never_rewritten(tmp_path, store):
    money = _write(tmp_path, "money.ex", MONEY)
    other = _write(tmp_path, "other.py", "import Shop.Money\n")
    _build(tmp_path, store)
    assert money not in {e.target_qualified for e in store.get_edges_by_source(other)}
    assert other not in store.get_impact_radius([money])["impacted_files"]


def test_module_rename_and_repeated_resolution(tmp_path, store):
    from code_review_graph.elixir_resolver import resolve_elixir_modules

    provider = _write(tmp_path, "provider.ex", MONEY)
    user = _write(tmp_path, "user.exs", "Shop.Money.round(1)\n")
    _build(tmp_path, store)
    before = store._conn.total_changes
    resolve_elixir_modules(store)
    assert store._conn.total_changes == before
    _write(tmp_path, "provider.ex", MONEY.replace("Shop", "Other"))
    assert not incremental_update(tmp_path, store, changed_files=["provider.ex"])["errors"]
    assert _calls(store, user) == {"Shop.Money.round"}
    assert user not in store.get_impact_radius([provider])["impacted_files"]


def test_interrupted_binding_rolls_back_calls_and_test_mirrors(tmp_path, store):
    from code_review_graph.elixir_resolver import resolve_elixir_modules

    provider = _write(tmp_path, "provider.ex", MONEY)
    _write(tmp_path, "cart_test.exs", """defmodule CartTest do
  use ExUnit.Case
  test "rounds", do: Shop.Money.round(1)
end
""")
    _build(tmp_path, store)
    target = f"{provider}::Shop.Money.round"
    store._conn.execute(
        "CREATE TEMP TRIGGER stop_binding BEFORE UPDATE OF source_qualified ON edges "
        "WHEN OLD.kind = 'TESTED_BY' BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        resolve_elixir_modules(store, excluding={provider})
    assert not store._conn.in_transaction
    assert any(e.kind == "CALLS" for e in store.get_edges_by_target(target))
    assert any(e.kind == "TESTED_BY" for e in store.get_edges_by_source(target))


def test_module_self_calls_link_in_the_file(tmp_path, store):
    path = _write(tmp_path, "self.ex", """defmodule U do
  def direct(x), do: __MODULE__.helper(x)
  def piped(x), do: x |> __MODULE__.helper()
  def hidden(x), do: __MODULE__.secret(x)
  def helper(x), do: x
  defp secret(x), do: x
  defmodule Inner do
    def go(x), do: __MODULE__.run(x)
    def run(x), do: x
  end
end
""")
    _build(tmp_path, store)
    helper = f"{path}::U.helper"
    assert _calls(store, f"{path}::U.direct") == {helper}
    assert _calls(store, f"{path}::U.piped") == {helper}
    # A remote call cannot reach a private function, so it stays unlinked.
    assert _calls(store, f"{path}::U.hidden") == {"U.secret"}
    assert _calls(store, f"{path}::U.Inner.go") == {f"{path}::U.Inner.run"}


def test_forget_keeps_links_to_other_modules(tmp_path, store):
    from code_review_graph.forget import forget_files

    money = _write(tmp_path, "lib/money.ex", MONEY)
    tax = _write(tmp_path, "lib/tax.ex", "defmodule Shop.Tax do\n  def calc(x), do: x\nend\n")
    user = _write(tmp_path, "lib/user.ex", """defmodule User do
  alias Shop.{Money, Tax}
  def go(x), do: {Money.round(x), Tax.calc(x)}
end
""")
    _build(tmp_path, store)
    go = f"{user}::User.go"
    calc = f"{tax}::Shop.Tax.calc"
    assert _calls(store, go) == {f"{money}::Shop.Money.round", calc}

    def check():
        assert _calls(store, go) == {"Shop.Money.round", calc}
        imports = {e.target_qualified for e in store.get_edges_by_source(user)
                   if e.kind == "IMPORTS_FROM"}
        assert imports == {"Shop.Money", tax}
        assert store.get_impact_radius([tax], max_depth=1)["impacted_files"] == [user]

    forget_files(store, tmp_path, [money])
    check()
    assert not incremental_update(tmp_path, store, changed_files=[])["errors"]
    check()
