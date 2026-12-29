"""Resolve calls through PHP constructor-promoted services (#851)."""

from pathlib import Path

import pytest

from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build, incremental_update
from code_review_graph.parser import CodeParser
from code_review_graph.scoped_resolver import resolve_scoped_calls
from code_review_graph.tools.query import query_graph

_CONTROLLER = "app/Http/Checkout.php"
_BILLING = "app/Billing/Service.php"
_OTHER = "app/Other/Service.php"


def _controller(parameter, call="$this->billing->charge()", name="Checkout", method="submit"):
    return rf"""<?php
namespace App\Http;
use App\Billing\Service as Payments;
use App\Other\Service;
class {name} {{
    public function {method}() {{ {call}; }}
    public function __construct({parameter}) {{}}
}}
"""


def _write(root, name, source):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def _build(root, code, caller=_CONTROLLER):
    (root / ".git").mkdir()
    _write(root, "composer.json", r'{"autoload":{"psr-4":{"App\\":"app/"}}}')
    for path, ns in [(_BILLING, "Billing"), (_OTHER, "Other")]:
        _write(root, path, rf"""<?php
namespace App\{ns};
class Service {{ public function charge() {{}} }}
""")
    _write(root, caller, code)
    store = GraphStore(root / ".code-review-graph" / "graph.db")
    assert not full_build(root, store)["errors"]
    return store


def _targets(store, root):
    return [
        e.target_qualified
        for e in store.get_edges_by_source(f"{(root / _CONTROLLER).as_posix()}::Checkout.submit")
        if e.kind == "CALLS"
    ]


@pytest.mark.parametrize(("param", "operator"), [
    ("private readonly Payments $billing", "->"),
    (r"protected \App\Billing\Service $billing", "->"),
    ("public ?Payments $billing = null", "?->"),
])
def test_callers_identify_service_by_type_and_namespace(tmp_path, param, operator):
    code = _controller(param, f"$this->billing{operator}charge()")
    with _build(tmp_path, code) as store:
        service = f"{(tmp_path / _BILLING).as_posix()}::Service.charge"
        assert _targets(store, tmp_path) == [service]
        assert resolve_scoped_calls(store)["calls_resolved"] == 0
        result = query_graph("callers_of", service, repo_root=str(tmp_path))
        assert [r["name"] for r in result["results"]] == ["submit"]


def test_distinct_properties_on_one_line_and_incremental_rebinding(tmp_path):
    code = _controller(
        "private Payments $billing, private Service $other",
        "$this->billing->charge(); $this->other->charge()",
    )
    with _build(tmp_path, code) as store:
        billing, other = [
            f"{(tmp_path / p).as_posix()}::Service.charge" for p in (_BILLING, _OTHER)
        ]
        assert set(_targets(store, tmp_path)) == {billing, other}
        _write(tmp_path, _CONTROLLER, _controller("private Service $billing"))
        assert not incremental_update(tmp_path, store, changed_files=[_CONTROLLER])["errors"]
        assert _targets(store, tmp_path) == [other]
        assert not [e for e in store.get_edges_by_target(billing) if e.kind == "CALLS"]


def test_promoted_property_in_a_test_keeps_tested_by_in_sync(tmp_path):
    code = _controller("private Payments $billing", name="CheckoutTest", method="test_charge")
    caller = "tests/CheckoutTest.php"
    with _build(tmp_path, code, caller) as store:
        service = f"{(tmp_path / _BILLING).as_posix()}::Service.charge"
        tests = [e.target_qualified for e in store.get_edges_by_source(service)
                 if e.kind == "TESTED_BY"]
        assert tests == [f"{(tmp_path / caller).as_posix()}::CheckoutTest.test_charge"]


def test_missing_service_cannot_be_replaced_by_another_import(tmp_path):
    with _build(tmp_path, _controller(r"private \Vendor\Service $billing")) as store:
        assert _targets(store, tmp_path) == [r"\Vendor\Service::charge"]


def test_duplicate_and_removed_method_invalidate_an_unchanged_caller(tmp_path):
    with _build(tmp_path, _controller("private Payments $billing")) as store:
        service = f"{(tmp_path / _BILLING).as_posix()}::Service.charge"
        original = (tmp_path / _BILLING).read_text(encoding="utf-8")
        duplicate = "copy/Service.php"
        for path, code, expected in [
            (duplicate, original, r"\App\Billing\Service::charge"),
            (duplicate, "<?php class Other {}", service),
            (_BILLING, original.replace("charge", "refund"), r"\App\Billing\Service::charge"),
            (_BILLING, original, service),
        ]:
            _write(tmp_path, path, code)
            assert not incremental_update(tmp_path, store, changed_files=[path])["errors"]
            assert _targets(store, tmp_path) == [expected]


def test_only_the_first_call_in_a_chain_belongs_to_the_promoted_type():
    code = _controller("private Payments $billing", "$this->billing->charge()->receipt()")
    _, edges = CodeParser().parse_bytes(Path("Checkout.php"), code.encode())
    calls = [e for e in edges if e.kind == "CALLS"]
    assert {e.target for e in calls} == {r"\App\Billing\Service::charge", "receipt"}
    assert all("_php_end" not in e.extra for e in calls)


@pytest.mark.parametrize(("param", "call"), [
    ("Payments $billing", "$this->billing->charge()"),
    ("private Payments|Service $billing", "$this->billing->charge()"),
    ("private $billing", "$this->billing->charge()"),
    ("private Payments $billing", "$other->billing->charge()"),
    ("private Payments $billing", "$this->$field->charge()"),
    ("private Payments $billing", "$this->billing->factory()->charge()"),
    ("private Payments $billing", "$this->Billing->charge()"),
])
def test_no_type_evidence_for_unrelated_receivers(param, call):
    code = _controller(param, call)
    _, edges = CodeParser().parse_bytes(Path("Checkout.php"), code.encode())
    assert [e.target for e in edges if e.kind == "CALLS" and "charge" in e.target] == ["charge"]


def test_namespace_blocks_and_classes_have_separate_types():
    code = br"""<?php
namespace First {
    use App\Billing\Service as S;
    class Checkout {
        function __construct(private S $payment) {}
        function buy() { $this->payment->charge(); }
    }
}
namespace Second {
    class Order {
        function __construct(private S $payment) {}
        function buy() { $this->payment->charge(); }
    }
    class Unrelated {
        function buy() { $this->payment->charge(); }
    }
}
"""
    _, edges = CodeParser().parse_bytes(Path("Checkout.php"), code)
    assert [e.target for e in edges if e.kind == "CALLS"] == [
        r"\App\Billing\Service::charge", r"\Second\S::charge", "charge",
    ]
