"""No file may hang, crash or break the parser, whatever bytes it holds.

Each language's samples are damaged at random (cut, repeated, swapped, nested
hundreds deep, given NUL bytes and odd Unicode) and mixed with short random
text. A grammar is C code, so Python cannot stop one that loops for ever: every
input is parsed in a child process with a time limit. A hang, a crash or an
exception fails the test, but for one: ``RecursionError`` passes when the input
nests hundreds deep, as a build names such a file and goes on.

The default run is short, and the same until a language's samples change. Three
settings make it longer:

``CRG_FUZZ_INPUTS``   inputs for each language (default 10)
``CRG_FUZZ_SECONDS``  fuzz for this long in all, shared out between languages
``CRG_FUZZ_SEED``     another seed gives other inputs (default 1)

When an input fails, fix the parser and add the input to ``_ONCE_FAILED``. A
crash may be a security hole, so report it as ``SECURITY.md`` asks first.

Added in #1413.
"""

from __future__ import annotations

import functools
import itertools
import logging
import multiprocessing
import os
import random
import time
import traceback
from pathlib import Path

import pytest
import tree_sitter_language_pack as language_pack

from code_review_graph import parser as parser_module
from code_review_graph.graph import GraphStore
from code_review_graph.incremental import full_build
from code_review_graph.parser import EXTENSION_TO_LANGUAGE, CodeParser

_SEED = os.environ.get("CRG_FUZZ_SEED") or "1"
_INPUTS = int(os.environ.get("CRG_FUZZ_INPUTS") or 10)
_SECONDS = float(os.environ.get("CRG_FUZZ_SECONDS") or 0)

#: Seconds one input may take. A healthy parse takes a few thousandths.
_LIMIT = 10.0
#: Seconds a new child may take to start, and to load a grammar.
_START_LIMIT = 120.0
#: Seconds one try may take while a failing input is made smaller, and all tries.
_SHRINK_LIMIT = 2.0
_SHRINK_BUDGET = 40.0
_MAX_BYTES = 20_000
#: Levels a syntax tree must have before ``RecursionError`` is allowed. Python
#: stops at 1,000 calls inside each other, and the deepest sample has 30 levels.
_DEEP = 200

_FIXTURES = Path(__file__).parent / "fixtures"
#: Nothing is here, so no import in an input finds a file.
_NOWHERE = Path("/crg-fuzz")

#: Samples for what ``tests/fixtures`` has no file of.
_MORE_SAMPLES = {
    "app.js": b"""import { load } from './load.js';
export class Cart extends Base {
  #items = [];
  add(item) { this.#items.push(load(`${item}`)); return () => this.add(item); }
}
module.exports = function total(cart) { return cart.sum(/a[/]b/g); };
""",
    "App.svelte": b"""<script lang="ts">
  import Row from './Row.svelte';
  export let rows: string[] = [];
  function pick(row: string) { console.log(row); }
</script>
{#each rows as row}<Row on:click={() => pick(row)} />{/each}
<style>p { color: red; }</style>
""",
    "tools.ps1": b"""using module ./Shared.psm1
class Disk : Device { [int] Size() { return 1 } }
function Get-Disk { param([string]$Name = "a") Write-Host "$($Name)"; Get-Item $Name | Sort-Object }
Get-Disk -Name @'
text
'@
""",
    "login.robot": b"""*** Settings ***
Resource    shared.resource
*** Test Cases ***
User Can Log In
    [Setup]    Open Page
    Log In    name=${USER}
*** Keywords ***
Log In
    [Arguments]    ${name}
    Input Text    id:name    ${name}
""",
    "Orders.vb": b"""Imports System.Text
Namespace Shop
  Public Class Orders
    Inherits Store
    Public Function Total(ByVal id As Integer) As Integer
      Return Add(id, 1) ' done
    End Function
  End Class
End Namespace
""",
    "application.properties": b"""server.port=8080
spring.datasource.url=jdbc:h2:mem:${DB_NAME:shop}
long.value=one \\
  two
""",
    "application.yml": b"server:\n  port: ${PORT:8080}\n---\nspring:\n  profiles: [a, b]\n",
    "compose.yaml": b"""x-base: &base
  image: "app:1"
services:
  web:
    <<: *base
    command: |
      run --all
""",
    "page.blade.php": b"""@extends('layouts.app')
@section('body')
  @include('parts.row', ['id' => $id]) {{ route('home') }} <x-alert type="a" />
@endsection
""",
    "README.md": b"""# Guide

Call `parse_file()` in [parser](src/parser.py).

```python
def run(): pass
```

Setup
-----
<a id="x"></a> | a | b |
""",
    "guide.rst": b"""Guide
=====

Call :func:`parse_file`, see `parser <src/parser.py>`_.

.. code-block:: python

   run()

Setup
-----
""",
}

_LONG = b"b" * 5000
#: Every input that ever failed, and the names it must give, so that none fails
#: again: ``(what it holds, file name, bytes, names)``.
_ONCE_FAILED = [
    ("comment cut short", "run.pl", b"x#", []),
    ("comment cut short", "Run.pm", b"exit # done", []),
    ("comment cut short", "run.t", b"__PACKAGE__ # end", []),
    ("pointer to pointer", "a.cpp", b"void f(int " + b"*" * 60 + b");", ["f"]),
    (
        "long row of asterisks", "login.robot",
        b"*" * 6000 + b"x\n*** Keywords ***\nLog In\n    No Operation\n", ["Log In"],
    ),
    ("over-long import", "A.java", b"import a." + _LONG + b";\nclass A {}\n", ["A"]),
    (
        "over-long import", "app.js",
        b"import b from './" + _LONG + b"';\nfunction run() {}\n", ["run"],
    ),
    (
        "over-long import", "page.xsl",
        b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
        b'<xsl:import href="' + _LONG + b'"/><xsl:template name="row"/></xsl:stylesheet>',
        ["row"],
    ),
    (
        "NUL in an import", "nul.xsl",
        b'<xsl:stylesheet xmlns:xsl="http://www.w3.org/1999/XSL/Transform">'
        b'<xsl:import href="a\x00b"/><xsl:template name="row"/></xsl:stylesheet>',
        ["row"],
    ),
    (
        "half a surrogate pair", "run.ipynb",
        b'{"cells": [{"cell_type": "code", "source": ["def run(): return \'\\ud800\'"]}],'
        b' "metadata": {"kernelspec": {"language": "python"}}, "nbformat": 4}',
        ["run"],
    ),
    (
        "too deep for Python's own parser", "deep.py",
        b"def run(): pass\nx = " + b"-" * 9000 + b"1\n", ["run"],
    ),
]


def _samples() -> dict[str, list[tuple[str, bytes]]]:
    """Name and bytes of every sample, by the language of its suffix."""
    detect = CodeParser().detect_language
    named = {
        path.relative_to(_FIXTURES).as_posix(): path.read_bytes()
        for path in sorted(_FIXTURES.rglob("*")) if path.is_file()
    } | _MORE_SAMPLES
    samples: dict[str, list[tuple[str, bytes]]] = {}
    for name, data in named.items():
        path = Path(name)
        language = EXTENSION_TO_LANGUAGE.get(path.suffix.lower()) or detect(path, data)
        if language and len(data) <= _MAX_BYTES:
            samples.setdefault(language, []).append((name, data))
    return samples


_SAMPLES = _samples()


# --- Making inputs ---------------------------------------------------------

_ODD_TEXT = [
    b"\x00", b"\x00" * 9, b"\xff\xfe", b"\xed\xa0\x80", b"\xc0\x80", b"\r", b"\x0b", b"\x1a",
    *(text.encode() for text in (
        "\ufeff", "\u2028", "\u00a0", "\u202e", "\u200d", "e\u0301", "\u0130", "\U0001f600",
    )),
]
_OPENERS = [
    b"(", b"[", b"{", b"<", b"<a>", b"<div>", b"f(", b"a.b(", b"if (", b"if x:\n ", b"a+",
    b"/*", b"(*", b"<<A\n", b"-", b"!", b"*", b"a::", b"- ", b"begin ", b"function(){",
    b"class A{", b"#if A\n", b"{%if a%}", b"@if(a)", b"x=>", b"[[", b"a?b:", b"else if(a){}",
]
_CLOSERS = [b")", b"]", b"}", b">", b"</a>", b"</div>", b'}"', b"*/", b" end", b"\n"]
_PIECES = [
    *(bytes([code]) for code in range(33, 127) if not chr(code).isalnum()),
    b" ", b"\n", b"\t", b"\\\n", b"//", b"/*", b"--", b"<<", b"=>", b"::", b"'''", b'"""',
    b"0x", b"1e", b"x", b"=pod", b"q", b"s", b"r#", b"@\"", b"$$", b"<?", b"<!", b"end", b"def ",
]


def _span(rng: random.Random, data: bytes) -> tuple[int, int]:
    start = rng.randint(0, len(data))
    return start, min(len(data), start + rng.choice((1, 3, 20, 200)))


def _damage(rng: random.Random, data: bytes) -> bytes:
    start, end = _span(rng, data)
    kind = rng.randrange(9)
    if kind == 0:
        return data[:start]
    if kind == 1:
        return data[:end] + data[start:end] * rng.choice((1, 2, 30)) + data[end:]
    if kind == 2:
        return data[:start] + data[end:]
    if kind == 3:
        other, stop = _span(rng, data[:start])
        return data[:other] + data[start:end] + data[stop:start] + data[other:stop] + data[end:]
    if kind == 4:
        return data.rstrip(b"\r\n")
    if kind == 5:
        return data[:start] + rng.choice(_ODD_TEXT) + data[start:]
    if kind == 6:
        # Some grammars slow down sharply when a broken file nests much deeper.
        depth = rng.choice((10, 100, 300))
        closers = rng.choice(_CLOSERS) * rng.choice((0, depth))
        return data[:start] + rng.choice(_OPENERS) * depth + closers + data[start:]
    if kind == 7:
        return data[:start] + bytes([rng.randrange(256)]) * rng.choice((40, 3000)) + data[start:]
    return data[:start] + rng.choice(_PIECES) + data[end:]


def _make_input(language: str, number: int) -> tuple[str, bytes]:
    """Input *number* for *language*: the same for one seed on every machine."""
    rng = random.Random(f"{_SEED}:{language}:{number}")
    name, data = rng.choice(_SAMPLES[language])
    if rng.random() < 0.3:
        words = data.split() or [b"x"]
        data = b"".join(
            rng.choice(rng.choice((words, _PIECES))) for _ in range(rng.randint(1, 12))
        )
    else:
        for _ in range(rng.randint(1, 3)):
            data = _damage(rng, data)
    return name, data[:_MAX_BYTES]


# --- Parsing them in a child process ---------------------------------------


class _Grammar:
    """Child process: a grammar's parser that keeps the trees of one input."""

    trees: list = []

    def __init__(self, parser) -> None:
        self._parser = parser
        self.language = parser.language

    def parse(self, source: bytes):
        self.trees.append(self._parser.parse(source))
        return self.trees[-1]


def _is_deep(tree) -> bool:
    level = [tree.root_node]
    for _ in range(_DEEP):
        level = [child for node in level for child in node.children]
    return bool(level)


@functools.cache
def _parser() -> CodeParser:
    """Child process: its one parser, as a build has one."""
    # The product first loads a grammar in a process of its own, in case it
    # hangs. This process is already one that may be killed.
    parser_module._parser_load_probe_succeeds = lambda grammar, timeout_seconds=None: True
    load = language_pack.get_parser
    language_pack.get_parser = lambda grammar: _Grammar(load(grammar))
    return CodeParser()


def _parse(name: str, data: bytes) -> list[str]:
    """Child process: the names the file defines."""
    nodes, _ = _parser().parse_bytes(_NOWHERE / name, data)
    return [node.name for node in nodes if node.kind != "File"]


def _serve(connection, parse) -> None:
    """Child process: parse each input sent, and answer with what came of it."""
    logging.disable(logging.CRITICAL)
    connection.send([])
    while True:
        try:
            name, data = connection.recv()
        except EOFError:
            return
        _Grammar.trees.clear()
        try:
            answer = parse(name, data)
        except Exception as error:
            if isinstance(error, RecursionError) and any(map(_is_deep, _Grammar.trees)):
                answer = []
            else:
                # The last calls only: endless recursion has a thousand.
                answer = (type(error).__name__, traceback.format_exc(limit=-20))
        connection.send(answer)


class _ParseError(Exception):
    """What one input did: ``kind`` is hang, crash or the exception's name."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(detail)
        self.kind = kind


class _Child:
    """One child process, kept until an input hangs or kills it."""

    def __init__(self, parse=_parse) -> None:
        self._parse = parse
        self._process = None
        self._connection = None
        #: Parsed first by every new child, so loading a grammar is not timed.
        self.warm_up: tuple[str, bytes] | None = None

    def stop(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.join()
            self._connection.close()
            self._process = None

    def parse(self, name: str, data: bytes, limit: float = _LIMIT) -> list[str]:
        """What the parse function gives for *data*, or a :class:`_ParseError`."""
        if self._process is None:
            context = multiprocessing.get_context("spawn")
            self._connection, theirs = context.Pipe()
            self._process = context.Process(
                target=_serve, args=(theirs, self._parse), daemon=True,
            )
            self._process.start()
            theirs.close()
            self._answer(_START_LIMIT)
            if self.warm_up is not None:
                self._connection.send(self.warm_up)
                self._answer(_START_LIMIT)
        self._connection.send((name, data))
        return self._answer(limit)

    def _answer(self, limit: float) -> list[str]:
        if not self._connection.poll(limit):
            self.stop()
            raise _ParseError("hang", f"it did not finish in {limit:g} seconds")
        try:
            answer = self._connection.recv()
        except (EOFError, OSError):
            self._process.join()
            code = self._process.exitcode
            self.stop()
            raise _ParseError("crash", f"it ended the process with code {code}") from None
        if isinstance(answer, tuple):
            raise _ParseError(*answer)
        return answer


def _shrink(data: bytes, still_fails, budget: float = _SHRINK_BUDGET) -> bytes:
    """The smallest failing input found in *budget* seconds by leaving parts out."""
    stop_at = time.monotonic() + budget
    size = len(data)
    while size:
        start = 0
        while start < len(data) and time.monotonic() < stop_at:
            shorter = data[:start] + data[start + size:]
            if still_fails(shorter):
                data = shorter
            else:
                start += size
        size //= 2
    return data


def _report(child: _Child, language: str, number: int, name: str, data: bytes,
            failure: _ParseError) -> str:
    def still_fails(shorter: bytes) -> bool:
        try:
            child.parse(name, shorter, _SHRINK_LIMIT)
        except _ParseError as error:
            return error.kind == failure.kind
        return False

    smallest = _shrink(data, still_fails)
    return (
        f"{language}: {failure.kind} on input {number} of seed {_SEED}\n"
        f"Smallest failing input found, for a file named {name} "
        f"({len(smallest)} of {len(data)} bytes):\n{smallest!r}\n"
        f"Run it again: CRG_FUZZ_SEED={_SEED} CRG_FUZZ_INPUTS={number + 1} "
        "pytest 'tests/test_parser_fuzz.py"
        f"::test_damaged_and_random_input_always_parses[{language}]'\n"
        f"{failure}"
    )


# --- The tests -------------------------------------------------------------


@pytest.fixture(scope="module")
def child():
    child = _Child()
    yield child
    child.stop()


def test_every_language_has_samples():
    assert set(_SAMPLES) >= {*EXTENSION_TO_LANGUAGE.values(), "markdown", "rst"}


@pytest.mark.parametrize("language", sorted(_SAMPLES))
def test_damaged_and_random_input_always_parses(child, language):
    samples = _SAMPLES[language]
    # Samples that define nothing would mean that the grammar never ran.
    assert any([child.parse(*sample, _START_LIMIT) for sample in samples])
    child.warm_up = samples[0]

    stop_at = time.monotonic() + _SECONDS / len(_SAMPLES)
    for number in itertools.count():
        if (time.monotonic() >= stop_at) if _SECONDS else (number >= _INPUTS):
            break
        name, data = _make_input(language, number)
        failure = None
        try:
            child.parse(name, data)
        except _ParseError as error:
            failure = error
        if failure is not None:
            pytest.fail(_report(child, language, number, name, data, failure), pytrace=False)


@pytest.mark.parametrize(
    ("name", "data", "names"),
    [pytest.param(*case, id=f"{case[0]}: {what}") for what, *case in _ONCE_FAILED],
)
def test_an_input_that_once_failed_parses(child, name, data, names):
    child.warm_up = None

    assert child.parse(name, data) == names


def _misbehave(name: str, data: bytes) -> list[str]:
    """Child process: a parser that does what the input says."""
    while data == b"hang":
        pass
    if data == b"crash":
        os._exit(3)
    if data == b"raise":
        raise ValueError(name)
    if data.startswith(b"nest"):
        _parser()._get_parser("python").parse(data)
        raise RecursionError
    return [name]


def test_a_hang_a_crash_and_an_exception_are_each_caught():
    child = _Child(_misbehave)
    try:
        for data, kind in ((b"hang", "hang"), (b"crash", "crash"), (b"raise", "ValueError")):
            with pytest.raises(_ParseError) as caught:
                child.parse("a.pl", data, 1.0 if data == b"hang" else _LIMIT)
            assert caught.value.kind == kind
            # The next input gets a child that works.
            assert child.parse("b.pl", b"fine") == ["b.pl"]
    finally:
        child.stop()


def test_only_a_file_nested_hundreds_deep_may_raise_a_recursion_error():
    child = _Child(_misbehave)
    try:
        # The last one is long, but it does not nest.
        for data in (b"nest", b"nest" + b"(" * 20 + b")" * 20, b"nest\n" * 4000):
            with pytest.raises(_ParseError) as caught:
                child.parse("a.py", data, _START_LIMIT)
            assert caught.value.kind == "RecursionError"
        assert child.parse("a.py", b"nest" + b"(" * 300 + b")" * 300) == []
    finally:
        child.stop()


def test_a_failing_input_is_cut_down_to_what_makes_it_fail():
    data = b"sub f { 1 }\n" * 20 + b"exit # done" + b"\nmore" * 9

    assert _shrink(data, lambda shorter: b"t" in shorter and b"#" in shorter) == b"t#"


def test_a_file_nested_too_deep_does_not_stop_a_build(tmp_path):
    """The one exception the fuzz test allows costs a build that file at most."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "deep.php").write_bytes(b"<?php\n$x = " + b"$a . " * 5000 + b"$a;\n")
    (tmp_path / "tool.py").write_bytes(b"def main():\n    pass\n")

    with GraphStore(tmp_path / "graph.db") as store:
        result = full_build(tmp_path, store)
        names = {node.name for node in store.get_nodes_by_file((tmp_path / "tool.py").as_posix())}

    assert "main" in names
    assert {error["file"] for error in result["errors"]} <= {"deep.php"}
