"""What ``serve --multi-worktree`` passes between one client and its child servers.

The router runs here for real, in this process: its read loop, its threads and
its pipes. Only the child is a stand-in. It has real pipes too, and a thread
that answers in place of a ``serve`` process, so a test can make it die, talk
nonsense or never answer. ``tests/test_e2e_mcp_client.py`` covers real children.
"""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from code_review_graph import multi_worktree
from code_review_graph.constants import SERVE_ROOT_NOT_NAMED_ENV
from code_review_graph.multi_worktree import (
    MultiWorktreeError,
    MultiWorktreeRouter,
    WorktreeAuthorizer,
    _Child,
    _iter_bounded_lines,
    run_multi_worktree_server,
)

WAIT = 20  # seconds before a test gives up; nothing here should take one


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True)


@pytest.fixture(scope="module")
def roots(tmp_path_factory) -> SimpleNamespace:
    """A repository with two linked worktrees. The router only reads them."""
    base = tmp_path_factory.mktemp("proxied").resolve()
    main = base / "main"
    main.mkdir()
    _git(main, "init", "-q", "-b", "main")
    _git(main, "commit", "-q", "--allow-empty", "-m", "first")
    for name in ("one", "two"):
        _git(main, "worktree", "add", "-q", "-b", name, str(base / name))
    return SimpleNamespace(main=main, one=base / "one", two=base / "two")


class FakeChild:
    """One child server: real pipes, and a thread that answers in its place.

    ``tools/call`` picks what it does by the tool's name; see :meth:`_answer`.
    """

    def __init__(self, world: World, command: list[str], cwd: str, env: dict[str, str]) -> None:
        self.world = world
        self.pid = 2**30 + len(world.children)  # no real process can have this number
        self.command = command
        self.root = Path(cwd)
        self.env = env
        self.received: queue.Queue[dict[str, Any]] = queue.Queue()
        self.signals: list[int] = []
        self.returncode: int | None = None
        self._exit_lock = threading.Lock()
        self._exited = threading.Event()
        self._in, self.stdin = _pipe()
        self.stdout, self._out = _pipe()
        self.stderr, self._err = _pipe()
        threading.Thread(target=self._serve, daemon=True).start()

    # -- what the router uses of a process --------------------------------

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int | None:
        if not self._exited.wait(timeout):
            raise subprocess.TimeoutExpired(self.command, timeout or 0)
        return self.returncode

    def signal(self, number: int) -> None:
        self.signals.append(number)
        if number not in self.world.ignored:
            self.exit(-number)

    # -- the server --------------------------------------------------------

    def exit(self, code: int) -> None:
        with self._exit_lock:
            if self.returncode is not None:
                return
            self.returncode = code
        self._out.close()
        self._err.close()
        self._exited.set()

    def print(self, text: str) -> None:
        self._out.write(text.encode() + b"\n")
        self._out.flush()

    def log(self, text: str) -> None:
        self._err.write(text.encode() + b"\n")
        self._err.flush()

    def say(self, message: object) -> None:
        self.print(json.dumps(message))

    def _serve(self) -> None:
        with self._in:
            for line in self._in:
                message = json.loads(line)
                self.received.put(message)
                self._answer(message)
                if self.returncode is not None:
                    return
        if "end of input" not in self.world.ignored:
            self.exit(0)

    def _answer(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method == "initialize":
            self.world.handshake(self, message)
            return
        if method == "exit":
            self.exit(0)
        if method != "tools/call":
            return
        name = message["params"]["name"]
        arguments = message["params"].get("arguments", {})
        if name == "where":
            self.reply(message, {"root": str(self.root), "arguments": arguments})
        elif name == "die":
            self.exit(1)
        elif name == "print":
            self.print(arguments["text"])
        elif name == "say":
            self.say(arguments["message"])
        elif name == "log":
            self.log(arguments["text"])
            self.reply(message, {})
        else:
            assert name == "never answers"

    def reply(self, message: dict[str, Any], result: dict[str, Any]) -> None:
        self.say({"jsonrpc": "2.0", "id": message["id"], "result": result})


def _pipe() -> tuple[Any, Any]:
    read, write = os.pipe()
    return os.fdopen(read, "rb"), os.fdopen(write, "wb")


def _say_hello(child: FakeChild, message: dict[str, Any]) -> None:
    child.reply(message, {"hello": child.root.name})


class World:
    """The router, its client's end of the pipes, and every child it started."""

    def __init__(self, primary: Path, tools: str | None = None, auto_watch: bool = False) -> None:
        self.children: list[FakeChild] = []
        self._started = threading.Condition()
        self.ignored: set[object] = set()
        self.handshake: Callable[[FakeChild, dict[str, Any]], None] = _say_hello
        self.answers: queue.Queue[dict[str, Any]] = queue.Queue()
        self.logged: queue.Queue[bytes] = queue.Queue()
        self._read, self._write = _pipe()
        self._kept: list[dict[str, Any]] = []
        self.router = MultiWorktreeRouter(WorktreeAuthorizer(str(primary)), tools, auto_watch)
        self._loop = threading.Thread(target=self.router.run, daemon=True)

    def start_child(self, command: list[str], *, cwd: str, env: dict[str, str], **_: object):
        child = FakeChild(self, command, cwd, env)
        with self._started:
            self.children.append(child)
            self._started.notify_all()
        return child

    def streams(self) -> SimpleNamespace:
        """The ``sys`` the router sees."""
        stdout = SimpleNamespace(
            write=lambda line: self.answers.put(json.loads(line)), flush=lambda: None
        )
        stderr = SimpleNamespace(write=self.logged.put, flush=lambda: None)
        return SimpleNamespace(
            executable=sys.executable,
            stdin=SimpleNamespace(buffer=self._read),
            stdout=SimpleNamespace(buffer=stdout),
            stderr=SimpleNamespace(buffer=stderr),
        )

    # -- the client ---------------------------------------------------------

    def run(self) -> None:
        self._loop.start()

    def send_line(self, line: bytes) -> None:
        self._write.write(line + b"\n")
        self._write.flush()

    def send(self, method: str | None = None, **fields: object) -> None:
        message: dict[str, object] = {"jsonrpc": "2.0", **fields}
        if method is not None:
            message["method"] = method
        self.send_line(json.dumps(message).encode())

    def call(self, request_id: object, name: str, root: Path | None = None, **arguments) -> None:
        if root is not None:
            arguments["repo_root"] = str(root)
        self.send("tools/call", id=request_id, params={"name": name, "arguments": arguments})

    def next(self, wanted: Callable[[dict[str, Any]], bool] = lambda _message: True) -> Any:
        """The next message for the client that is *wanted*; others keep their turn."""
        for message in self._kept:
            if wanted(message):
                self._kept.remove(message)
                return message
        while True:
            message = self.answers.get(timeout=WAIT)
            if wanted(message):
                return message
            self._kept.append(message)

    def answer(self, request_id: object) -> dict[str, Any]:
        """The reply to *request_id*."""
        return self.next(
            lambda message: message.get("id") == request_id and "method" not in message
        )

    def error(self, request_id: object) -> tuple[int, str]:
        error = self.answer(request_id)["error"]
        return error["code"], error["message"]

    def child(self, root: Path) -> FakeChild:
        """The last child started for *root*, once there is one."""
        with self._started:
            found = self._started.wait_for(
                lambda: [child for child in self.children if child.root == root], WAIT
            )
        assert found, f"no child was started for {root}"
        return found[-1]

    def hang_up(self) -> None:
        """Close the client's end and wait for the router to finish."""
        if not self._write.closed:
            self._write.close()
        self._loop.join(WAIT)
        assert not self._loop.is_alive()

    def nothing_more(self) -> None:
        """After the router has finished: no message is left that no test read."""
        assert self._kept == [] and self.answers.empty()


@pytest.fixture
def open_world(roots, monkeypatch) -> Iterator[Callable[..., World]]:
    worlds: list[World] = []

    def kill_group(pid: int, number: int) -> None:
        next(child for child in worlds[-1].children if child.pid == pid).signal(number)

    def build(**options: Any) -> World:
        world = World(roots.main, **options)
        worlds.append(world)
        monkeypatch.setattr(multi_worktree, "sys", world.streams())
        monkeypatch.setattr(multi_worktree, "subprocess", SimpleNamespace(
            Popen=world.start_child, PIPE=subprocess.PIPE,
            TimeoutExpired=subprocess.TimeoutExpired,
        ))
        monkeypatch.setattr(os, "killpg", kill_group)
        return world

    yield build
    for world in worlds:
        world.ignored = set()
        world.handshake = _say_hello
        if world._loop.is_alive():
            world.hang_up()
        for child in world.children:
            child.exit(0)
    # A thread still at work would start its child in the next test.
    for thread in threading.enumerate():
        if thread.name.startswith("crg-multi-worktree-"):
            thread.join(WAIT)
            assert not thread.is_alive(), thread.name


@pytest.fixture
def world(open_world) -> World:
    opened = open_world()
    opened.run()
    return opened


def _received(child: FakeChild, count: int) -> list[dict[str, Any]]:
    return [child.received.get(timeout=WAIT) for _ in range(count)]


class TestRouting:
    def test_each_worktree_gets_its_own_child(self, world, roots) -> None:
        for request_id, root in enumerate((None, roots.one, roots.two, roots.one, roots.main)):
            world.call(request_id, "where", root)
        served = [world.answer(request_id)["result"]["root"] for request_id in range(5)]
        assert served == [
            str(root) for root in (roots.main, roots.one, roots.two, roots.one, roots.main)
        ]
        assert sorted(child.root.name for child in world.children) == ["main", "one", "two"]

    def test_the_child_is_told_the_root_it_serves_not_the_path_it_was_given(
        self, world, roots
    ) -> None:
        inside = f"{roots.one}{os.sep}..{os.sep}one"
        world.send("tools/call", id="a", params={
            "name": "where", "arguments": {"repo_root": inside, "depth": 2},
        })
        assert world.answer("a")["result"] == {
            "root": str(roots.one),
            "arguments": {"repo_root": str(roots.one), "depth": 2},
        }

    def test_the_clients_handshake_goes_to_the_main_child_and_is_repeated_for_others(
        self, world, roots
    ) -> None:
        params = {"clientInfo": {"name": "editor"}, "protocolVersion": "1"}
        world.send("initialize", id=1, params=params)
        assert world.answer(1)["result"] == {"hello": "main"}
        world.send("notifications/initialized", params={})
        world.call(2, "where", roots.one)
        assert world.answer(2)["result"]["root"] == str(roots.one)

        first, second = _received(world.child(roots.main), 2)
        assert (first["method"], first["id"], first["params"]) == ("initialize", 1, params)
        assert second["method"] == "notifications/initialized"
        own, ready, call = _received(world.child(roots.one), 3)
        assert (own["method"], own["params"]) == ("initialize", params)
        assert own["id"] != 1
        assert ready["method"] == "notifications/initialized"
        assert call["id"] == 2
        world.hang_up()
        world.nothing_more()  # the second handshake never reaches the client

    def test_the_child_gets_the_servers_options(self, open_world, roots) -> None:
        world = open_world(tools="a_tool,b_tool", auto_watch=True)
        world.run()
        world.call(1, "where", roots.one)
        world.answer(1)
        command = world.child(roots.one).command
        assert command[0] == sys.executable
        assert command[command.index("serve"):] == [
            "serve", "--repo", str(roots.one), "--tools", "a_tool,b_tool", "--auto-watch",
        ]

    def test_only_the_root_the_user_named_is_trusted(self, world, roots) -> None:
        for request_id, root in enumerate((roots.main, roots.one)):
            world.call(request_id, "where", root)
            world.answer(request_id)
        assert SERVE_ROOT_NOT_NAMED_ENV not in world.child(roots.main).env
        assert world.child(roots.one).env[SERVE_ROOT_NOT_NAMED_ENV] == "1"

    def test_two_calls_while_a_child_starts_share_that_child(self, open_world, roots) -> None:
        world = open_world()
        shaking, go_on = threading.Event(), threading.Event()

        def slow(child: FakeChild, message: dict[str, Any]) -> None:
            shaking.set()
            assert go_on.wait(WAIT)
            _say_hello(child, message)

        world.run()
        world.send("initialize", id=0, params={})
        world.answer(0)
        world.handshake = slow
        world.call(1, "where", roots.one)
        assert shaking.wait(WAIT)
        world.call(2, "where", roots.one)
        # The other worktree is not held up by the slow one.
        world.call(3, "where", roots.main)
        assert world.answer(3)["result"]["root"] == str(roots.main)
        go_on.set()
        assert world.answer(1)["result"]["root"] == str(roots.one)
        assert world.answer(2)["result"]["root"] == str(roots.one)
        assert [child.root.name for child in world.children] == ["main", "one"]

    def test_a_childs_log_reaches_the_routers_log(self, world, roots) -> None:
        world.call(1, "log", roots.one, text="built the graph")
        assert world.answer(1)["result"] == {}
        assert world.logged.get(timeout=WAIT) == b"built the graph\n"

    def test_a_long_log_line_is_cut(self, world, roots, monkeypatch) -> None:
        world.call(1, "where", roots.one)
        world.answer(1)
        monkeypatch.setattr(multi_worktree, "_MAX_FRAME_BYTES", 300)
        world.child(roots.one).log("y" * 1000)
        world.child(roots.one).log("next")
        assert world.logged.get(timeout=WAIT) == b"y" * 300 + b"\n"
        assert world.logged.get(timeout=WAIT) == b"next\n"


class TestMessagesFromAChild:
    def test_a_question_goes_to_the_client_and_its_answer_comes_back(self, world, roots) -> None:
        question = {"jsonrpc": "2.0", "id": 7, "method": "roots/list"}
        for name in ("one", "two"):
            world.call(name, "say", getattr(roots, name), message=question)
        asked = [world.next(lambda message: message.get("method") == "roots/list") for _ in "ab"]
        # Both children used the number 7, so the client must see two others.
        assert len({message["id"] for message in asked} | {7}) == 3
        for message in asked:
            world.send(id=message["id"], result={"roots": []})
        for root in (roots.one, roots.two):
            call, reply = _received(world.child(root), 2)
            assert call["method"] == "tools/call"
            assert reply == {"jsonrpc": "2.0", "id": 7, "result": {"roots": []}}

    def test_an_answer_to_no_question_goes_nowhere(self, world, roots) -> None:
        world.call(1, "where")
        world.answer(1)
        world.send(id="unknown", result={})
        world.call(2, "where")
        world.answer(2)
        assert [message.get("id") for message in _received(world.child(roots.main), 2)] == [1, 2]

    def test_a_notification_reaches_the_client_unchanged(self, world, roots) -> None:
        news = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"n": 1}}
        world.call(1, "say", roots.one, message=news)
        assert world.next() == news

    def test_a_child_cannot_answer_for_another(self, world, roots) -> None:
        for root in (roots.one, roots.two):
            world.call("start", "where", root)
            world.answer("start")
        world.call("asked one", "never answers", roots.one)
        forged = {"jsonrpc": "2.0", "id": "asked one", "result": "from two"}
        world.call("asked two", "say", roots.two, message=forged)
        world.call("last", "where", roots.two)
        assert world.answer("last")["result"]["root"] == str(roots.two)
        world.hang_up()
        world.nothing_more()

    def test_too_many_open_questions_are_refused(self, world, roots, monkeypatch) -> None:
        monkeypatch.setattr(multi_worktree, "_MAX_INFLIGHT_REQUESTS", 1)
        world.call(1, "where")
        world.answer(1)
        for number in (7, 8):
            world.send("tools/call", params={"name": "say", "arguments": {
                "message": {"jsonrpc": "2.0", "id": number, "method": "roots/list"},
            }})
        assert world.next()["method"] == "roots/list"
        assert _received(world.child(roots.main), 4)[-1] == {
            "jsonrpc": "2.0", "id": 8,
            "error": {"code": -32002, "message": "too many in-flight requests"},
        }
        world.hang_up()
        world.nothing_more()


class TestMessagesTheRouterRefuses:
    def test_an_over_long_line_is_refused_and_the_next_one_served(
        self, open_world, monkeypatch
    ) -> None:
        monkeypatch.setattr(multi_worktree, "_MAX_FRAME_BYTES", 2000)
        world = open_world()
        world.run()
        # One line over the limit that fits one read, and one that needs many.
        for length in (3000, 100_000):
            world.send_line(b"x" * length)
            assert world.error(None) == (-32700, "JSON-RPC frame is too large")
        world.call(1, "where")
        assert "result" in world.answer(1)

    @pytest.mark.parametrize("line, code, message", [
        (b"{not json", -32700, "invalid JSON-RPC message"),
        (b"\xff\xfe", -32700, "invalid JSON-RPC message"),
        (b"[1, 2]", -32600, "JSON-RPC message must be an object"),
    ])
    def test_a_line_that_is_not_a_message(self, world, line, code, message) -> None:
        world.send_line(line)
        assert world.error(None) == (code, message)
        world.call(1, "where")
        assert "result" in world.answer(1)

    @pytest.mark.parametrize("method, params, message", [
        ("initialize", [1], "initialize params must be an object"),
        ("tools/call", [1], "tools/call params must be an object"),
        ("tools/call", {"name": "where", "arguments": [1]},
         "tools/call arguments must be an object"),
    ])
    def test_params_of_the_wrong_shape(self, world, method, params, message) -> None:
        world.send(method, id=1, params=params)
        assert world.error(1) == (-32602, message)
        assert world.children == []

    def test_a_folder_outside_the_repository_starts_no_child(self, world, tmp_path) -> None:
        world.call(1, "where", tmp_path)
        code, message = world.error(1)
        assert code == -32602
        assert message.startswith("Git command failed: rev-parse --show-toplevel")
        # With no id there is nobody to tell, and still no child.
        world.send("tools/call", params={
            "name": "where", "arguments": {"repo_root": str(tmp_path)},
        })
        world.call(2, "where")
        world.answer(2)
        assert [child.root.name for child in world.children] == ["main"]

    def test_the_same_id_twice_at_once(self, world, roots) -> None:
        world.call(1, "never answers", roots.one)
        _received(world.child(roots.one), 1)
        world.call(1, "where", roots.one)
        assert world.error(1) == (-32001, "duplicate in-flight JSON-RPC request id")

    def test_too_many_requests_at_once(self, world, roots, monkeypatch) -> None:
        monkeypatch.setattr(multi_worktree, "_MAX_INFLIGHT_REQUESTS", 1)
        world.call(1, "never answers", roots.one)
        _received(world.child(roots.one), 1)
        world.call(2, "where", roots.one)
        assert world.error(2) == (-32001, "too many in-flight JSON-RPC requests")

    def test_too_many_worktrees_at_once(self, world, roots, monkeypatch) -> None:
        monkeypatch.setattr(multi_worktree, "_MAX_CHILDREN", 1)
        world.call(1, "where", roots.one)
        assert "result" in world.answer(1)
        world.call(2, "where", roots.two)
        assert world.error(2) == (-32001, "too many active worktree MCP children")
        assert [child.root.name for child in world.children] == ["one"]

    def test_too_many_requests_waiting_for_a_start(self, open_world, roots) -> None:
        world = open_world()
        world.router.waiting_for_start = threading.BoundedSemaphore(1)
        world.run()
        world.send("initialize", id=0, params={})
        world.answer(0)
        shaking, go_on = threading.Event(), threading.Event()

        def slow(child: FakeChild, message: dict[str, Any]) -> None:
            shaking.set()
            assert go_on.wait(WAIT)
            _say_hello(child, message)

        world.handshake = slow
        world.call(1, "where", roots.one)
        assert shaking.wait(WAIT)
        world.call(2, "where", roots.two)
        assert world.error(2) == (-32002, "too many in-flight requests")
        go_on.set()
        assert world.answer(1)["result"]["root"] == str(roots.one)
        # The place is given back, or in time no child could start.
        assert world.router.waiting_for_start.acquire(timeout=WAIT)


class TestAChildThatFails:
    def test_when_it_dies_its_requests_fail_and_the_next_call_starts_another(
        self, world, roots
    ) -> None:
        world.call("bystander", "where", roots.two)
        world.answer("bystander")
        world.call("lost", "never answers", roots.one)
        _received(world.child(roots.one), 1)
        world.call("fatal", "die", roots.one)
        for request_id in ("lost", "fatal"):
            assert world.error(request_id) == (-32001, f"MCP child exited: {roots.one}")

        world.call("again", "where", roots.one)
        assert world.answer("again")["result"]["root"] == str(roots.one)
        world.call("bystander", "where", roots.two)
        assert world.answer("bystander")["result"]["root"] == str(roots.two)
        assert [child.root.name for child in world.children] == ["two", "one", "one"]

    @pytest.mark.parametrize("text, reason", [
        ("Traceback (most recent call last):", "MCP child emitted invalid JSON"),
        ("[1, 2]", "MCP child emitted a non-object message"),
        ("x" * 3000, "MCP child emitted an oversized JSON-RPC frame"),
    ])
    def test_one_that_does_not_speak_the_protocol_is_stopped(
        self, open_world, roots, monkeypatch, text, reason
    ) -> None:
        monkeypatch.setattr(multi_worktree, "_MAX_CHILD_FRAME_BYTES", 2000)
        world = open_world()
        world.run()
        world.call(1, "print", roots.one, text=text)
        assert world.error(1) == (-32001, f"{reason}: {roots.one}")
        assert world.child(roots.one).wait(WAIT) == 0
        world.call(2, "where", roots.one)
        assert "result" in world.answer(2)

    def test_its_open_questions_are_forgotten(self, world, roots, monkeypatch) -> None:
        """Else each one would count for ever, and in time no child could ask."""
        monkeypatch.setattr(multi_worktree, "_MAX_INFLIGHT_REQUESTS", 2)
        question = {"jsonrpc": "2.0", "id": 7, "method": "roots/list"}
        for number in range(3):
            world.call(f"ask {number}", "say", roots.one, message=question)
            assert world.next(lambda message: "method" in message)["method"] == "roots/list"
            world.call(f"die {number}", "die", roots.one)
            assert world.error(f"die {number}") == (-32001, f"MCP child exited: {roots.one}")

    def test_an_answer_to_its_question_does_not_reach_the_next_child(self, world, roots) -> None:
        question = {"jsonrpc": "2.0", "id": 7, "method": "roots/list"}
        world.call(1, "say", roots.one, message=question)
        asked = world.next(lambda message: "method" in message)
        world.call(2, "die", roots.one)
        assert world.error(2)[0] == -32001
        world.send(id=asked["id"], result={})
        world.call(3, "where", roots.one)
        assert "result" in world.answer(3)
        assert [message["id"] for message in _received(world.child(roots.one), 1)] == [3]

    def test_one_that_refuses_the_handshake(self, open_world, roots) -> None:
        world = open_world()
        world.run()
        world.send("initialize", id=0, params={})
        world.answer(0)
        world.handshake = lambda child, message: child.say(
            {"jsonrpc": "2.0", "id": message["id"], "error": {"code": 1, "message": "no"}}
        )
        world.call(1, "where", roots.one)
        assert world.error(1) == (-32001, f"MCP child initialization failed for {roots.one}")
        assert world.child(roots.one).wait(WAIT) == 0
        world.handshake = _say_hello
        world.call(2, "where", roots.one)
        assert "result" in world.answer(2)

    def test_one_that_never_finishes_the_handshake(self, open_world, roots, monkeypatch) -> None:
        world = open_world()
        world.run()
        world.send("initialize", id=0, params={})
        world.answer(0)
        monkeypatch.setattr(multi_worktree, "_CHILD_START_TIMEOUT", 0.05)
        world.handshake = lambda _child, _message: None
        world.call(1, "where", roots.one)
        assert world.error(1) == (-32001, f"MCP child did not initialize for {roots.one}")
        assert world.child(roots.one).wait(WAIT) == 0

    def test_one_that_dies_during_the_handshake(self, open_world, roots) -> None:
        world = open_world()
        world.run()
        world.send("initialize", id=0, params={})
        world.answer(0)
        world.handshake = lambda child, _message: child.exit(1)
        world.call(1, "where", roots.one)
        assert world.error(1) == (-32001, f"MCP child initialization failed for {roots.one}")

    @pytest.mark.parametrize("method", ["initialize", "tools/call"])
    def test_one_that_cannot_be_started(self, world, monkeypatch, method) -> None:
        def missing(*_args: object, **_kwargs: object) -> None:
            raise FileNotFoundError("no python here")

        working = multi_worktree.subprocess.Popen
        monkeypatch.setattr(multi_worktree.subprocess, "Popen", missing)
        world.send(method, id=1, params={})
        assert world.error(1) == (-32001, "no python here")
        monkeypatch.setattr(multi_worktree.subprocess, "Popen", working)
        world.call(2, "where")
        assert "result" in world.answer(2)

    @pytest.mark.parametrize("message", [
        {"method": "notifications/initialized"},
        {"method": "notifications/cancelled", "params": {"requestId": 1}},
        {"id": "asked", "result": {}},
        {"method": "exit"},
    ], ids=lambda message: message.get("method", "answer"))
    def test_a_message_it_can_no_longer_take_drops_it(
        self, world, roots, monkeypatch, message
    ) -> None:
        """Its input can break before its output says that it has gone."""
        monkeypatch.setattr(multi_worktree, "_CHILD_STOP_TIMEOUT", 0.05)
        world.ignored = {"end of input"}
        question = {"jsonrpc": "2.0", "id": 7, "method": "roots/list"}
        world.call(1, "say", roots.main, message=question)
        asked = world.next(lambda sent: "method" in sent)
        child = world.child(roots.main)
        child.stdin.close()
        message = {"jsonrpc": "2.0", **message}
        if message.get("id") == "asked":
            message["id"] = asked["id"]
        world.send_line(json.dumps(message).encode())
        assert child.wait(WAIT) == -signal.SIGTERM
        if message.get("method") == "exit":
            world.hang_up()
        else:
            world.call(2, "where")
            assert "result" in world.answer(2)
            assert len(world.children) == 2


class TestStopping:
    def test_when_the_client_hangs_up_every_child_ends(self, world, roots) -> None:
        for request_id, root in enumerate((roots.main, roots.one, roots.two)):
            world.call(request_id, "where", root)
            world.answer(request_id)
        world.hang_up()
        assert [child.wait(WAIT) for child in world.children] == [0, 0, 0]
        assert [child.signals for child in world.children] == [[], [], []]
        assert world.router.children == {}
        assert world.router.db_paths == {}
        world.nothing_more()

    def test_exit_is_passed_to_every_child_and_ends_the_router(self, world, roots) -> None:
        for request_id, root in enumerate((roots.main, roots.one)):
            world.call(request_id, "where", root)
            world.answer(request_id)
        world.send("exit")
        world._loop.join(WAIT)
        assert not world._loop.is_alive()
        for child in world.children:
            assert [message["method"] for message in _received(child, 2)] == ["tools/call", "exit"]
            assert child.wait(WAIT) == 0

    @pytest.mark.parametrize("ignores_sigterm", [False, True])
    def test_a_child_that_does_not_end_is_made_to(
        self, world, roots, monkeypatch, ignores_sigterm
    ) -> None:
        world.call(1, "where", roots.one)
        world.answer(1)
        monkeypatch.setattr(multi_worktree, "_CHILD_STOP_TIMEOUT", 0.05)
        world.ignored = {"end of input", signal.SIGTERM} if ignores_sigterm else {"end of input"}
        world.hang_up()
        child = world.child(roots.one)
        last = signal.SIGKILL if ignores_sigterm else signal.SIGTERM
        assert child.signals == ([signal.SIGTERM, last] if ignores_sigterm else [last])
        assert child.wait(WAIT) == -last

    def test_stopping_does_not_hang_on_a_child_nothing_can_end(
        self, world, roots, monkeypatch
    ) -> None:
        world.call(1, "where", roots.one)
        world.answer(1)
        monkeypatch.setattr(multi_worktree, "_CHILD_STOP_TIMEOUT", 0.05)
        world.ignored = {"end of input", signal.SIGTERM, signal.SIGKILL}
        world.hang_up()
        assert world.child(roots.one).signals == [signal.SIGTERM, signal.SIGKILL]

    def test_a_child_that_never_started_can_be_stopped_but_not_used(self, world, roots) -> None:
        child = _Child(world.router, roots.one)
        child.stop()
        with pytest.raises(MultiWorktreeError, match="MCP child is not running for"):
            child.send({"method": "ping"})

    def test_a_client_that_stopped_reading_ends_the_router(self, open_world) -> None:
        world = open_world()

        def broken(_line: bytes) -> None:
            raise BrokenPipeError

        multi_worktree.sys.stdout.buffer.write = broken
        world.run()
        world.send_line(b"[]")  # the refusal is the first thing it cannot write
        world._loop.join(WAIT)
        assert not world._loop.is_alive()
        assert world.router.shutdown

    def test_one_shared_data_folder_is_refused_before_anything_starts(
        self, roots, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setenv("CRG_DATA_DIR", str(tmp_path))
        with pytest.raises(ValueError, match="cannot be combined with CRG_DATA_DIR"):
            run_multi_worktree_server(str(roots.main))


class TestBoundedLines:
    @pytest.mark.parametrize("sent, lines", [
        (b"", []),
        (b"a\nb\n", [b"a\n", b"b\n"]),
        (b"a\nb", [b"a\n", b"b"]),
        (b"1234\n12345\n12\n", [b"1234\n", None, b"12\n"]),
        (b"x" * 20_000 + b"\nok\n", [None, b"ok\n"]),
        (b"x" * 20_000, [None]),
    ])
    def test_a_line_over_the_limit_is_one_gap(self, tmp_path, sent, lines) -> None:
        path = tmp_path / "stream"
        path.write_bytes(sent)
        with path.open("rb") as stream:
            assert list(_iter_bounded_lines(stream, 5)) == lines
