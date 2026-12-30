"""End-to-end tests for the ``serve --http`` Host/Origin guard.

These exercise the real FastMCP ASGI application with the real middleware, and
assert the kwargs the server entry point passes are actually accepted by the
installed FastMCP. A mock of ``mcp.run`` cannot catch a keyword the pinned
FastMCP does not accept, so the signature contract is asserted explicitly.
"""

from __future__ import annotations

import inspect

import pytest
from fastmcp import FastMCP
from starlette.testclient import TestClient

from code_review_graph.http_origin_guard import (
    LoopbackOriginGuard,
    build_http_middleware,
    is_loopback_bind,
    is_loopback_host,
    split_host_port,
)

HOST = "127.0.0.1"
PORT = 5555
BASE_URL = f"http://{HOST}:{PORT}"
MCP_PATH = "/mcp/"
# streamable-http requires both content types; without them FastMCP answers 406
# before dispatching, which is still proof the request passed the guard.
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def client() -> TestClient:
    """A test client over the real FastMCP app wrapped in the real guard."""
    mcp: FastMCP = FastMCP("guard-test")

    @mcp.tool
    def ping() -> str:  # pragma: no cover - registered so the app has a tool
        return "pong"

    app = mcp.http_app(middleware=build_http_middleware(HOST, PORT))
    with TestClient(app, base_url=BASE_URL) as test_client:
        yield test_client


def _post(client: TestClient, **kwargs) -> int:
    return client.post(
        MCP_PATH, headers={**MCP_HEADERS, **kwargs.pop("headers", {})}, json={}, **kwargs
    ).status_code


class TestGuardEndToEnd:
    """Foreign Origin is rejected; same-Origin and no-Origin clients still work."""

    def test_foreign_origin_is_rejected(self, client: TestClient) -> None:
        assert _post(client, headers={"Origin": "http://evil.example"}) == 403

    def test_foreign_origin_over_https_is_rejected(self, client: TestClient) -> None:
        assert _post(client, headers={"Origin": "https://evil.example"}) == 403

    def test_same_origin_is_allowed(self, client: TestClient) -> None:
        assert _post(client, headers={"Origin": BASE_URL}) != 403

    def test_localhost_origin_is_allowed(self, client: TestClient) -> None:
        assert _post(client, headers={"Origin": f"http://localhost:{PORT}"}) != 403

    def test_no_origin_client_is_allowed(self, client: TestClient) -> None:
        """Ordinary (non-browser) MCP clients send no Origin at all."""
        assert _post(client) != 403

    def test_rebound_host_is_rejected(self, client: TestClient) -> None:
        """DNS rebinding arrives on loopback but carries the attacker's Host."""
        assert _post(client, headers={"Host": "evil.example"}) == 403

    def test_rebound_host_with_matching_port_is_rejected(self, client: TestClient) -> None:
        assert _post(client, headers={"Host": f"evil.example:{PORT}"}) == 403

    def test_origin_on_wrong_port_is_rejected(self, client: TestClient) -> None:
        assert _post(client, headers={"Origin": f"http://127.0.0.1:{PORT + 1}"}) == 403

    def test_origin_with_implicit_wrong_port_is_rejected(
        self,
        client: TestClient,
    ) -> None:
        assert _post(client, headers={"Origin": "http://127.0.0.1"}) == 403
        assert _post(client, headers={"Origin": "https://localhost"}) == 403

    def test_non_http_origin_scheme_is_rejected(self, client: TestClient) -> None:
        assert _post(client, headers={"Origin": "file://"}) == 403

    def test_other_ipv4_loopback_bind_is_guarded(self) -> None:
        """Every address in 127.0.0.0/8 is loopback, not only 127.0.0.1."""
        mcp: FastMCP = FastMCP("alternate-loopback-guard-test")
        host = "127.0.0.2"
        app = mcp.http_app(middleware=build_http_middleware(host, PORT))
        with TestClient(app, base_url=f"http://{host}:{PORT}") as test_client:
            assert (
                _post(
                    test_client,
                    headers={"Origin": "http://evil.example"},
                )
                == 403
            )


class TestFastMcpSignatureContract:
    """The kwargs the entry point passes must exist on the installed FastMCP.

    This is the regression guard for the failure a mocked ``mcp.run`` hides: a
    keyword the pinned FastMCP rejects raises ``TypeError`` at startup.
    """

    def test_run_http_async_accepts_the_kwargs_we_pass(self) -> None:
        signature = inspect.signature(FastMCP.run_http_async)
        # ``run`` forwards **transport_kwargs straight through to this method.
        signature.bind_partial(
            None,
            transport="streamable-http",
            host=HOST,
            port=PORT,
            middleware=build_http_middleware(HOST, PORT),
        )

    def test_middleware_is_a_supported_parameter(self) -> None:
        assert "middleware" in inspect.signature(FastMCP.run_http_async).parameters


class TestGuardStaysOnForNetworkBinds:
    """A bind beyond localhost (``serve --http --allow-remote``) keeps the checks."""

    @pytest.fixture(scope="class")
    def network_client(self) -> TestClient:
        mcp: FastMCP = FastMCP("network-bind-guard-test")
        app = mcp.http_app(middleware=build_http_middleware("0.0.0.0", PORT))
        with TestClient(app, base_url=f"http://192.168.1.20:{PORT}") as test_client:
            yield test_client

    def test_rebound_host_is_rejected(self, network_client: TestClient) -> None:
        assert _post(network_client, headers={"Host": "evil.example"}) == 403
        assert _post(network_client, headers={"Host": f"evil.example:{PORT}"}) == 403

    def test_rebound_host_reaching_loopback_is_rejected(self, network_client: TestClient) -> None:
        """A 0.0.0.0 bind also answers on 127.0.0.1; a rebound name is still refused."""
        assert _post(network_client, headers={"Host": "localhost.evil.example"}) == 403

    def test_foreign_origin_is_rejected(self, network_client: TestClient) -> None:
        assert _post(network_client, headers={"Origin": "http://evil.example"}) == 403
        assert _post(network_client, headers={"Origin": "null"}) == 403

    def test_ip_host_and_same_origin_are_allowed(self, network_client: TestClient) -> None:
        assert _post(network_client) != 403
        assert _post(network_client, headers={"Origin": f"http://192.168.1.20:{PORT}"}) != 403
        assert _post(network_client, headers={"Host": f"localhost:{PORT}"}) != 403

    def test_loopback_rules_apply_only_to_loopback_binds(self) -> None:
        for host in ("127.0.0.1", "localhost", "::1"):
            assert LoopbackOriginGuard(lambda *_: None, host=host, port=PORT).loopback
        for host in ("0.0.0.0", "::", "devbox.example"):
            assert not LoopbackOriginGuard(lambda *_: None, host=host, port=PORT).loopback


class TestHelpers:
    def test_split_host_port_handles_ipv6_and_bare_hosts(self) -> None:
        assert split_host_port("127.0.0.1:5555") == ("127.0.0.1", "5555")
        assert split_host_port("localhost") == ("localhost", None)
        assert split_host_port("[::1]:5555") == ("[::1]", "5555")
        assert split_host_port("[::1]") == ("[::1]", None)

    def test_split_host_port_rejects_trailing_data_after_ipv6(self) -> None:
        assert split_host_port("[::1]evil") == ("", None)
        assert split_host_port("[::1]:5555evil") == ("", None)

    def test_is_loopback_host(self) -> None:
        assert is_loopback_host("127.0.0.1")
        assert is_loopback_host("127.0.0.2")
        assert is_loopback_host("LocalHost")
        assert not is_loopback_host("0.0.0.0")
        assert not is_loopback_host("evil.example")

    def test_is_loopback_bind_refuses_padded_values(self) -> None:
        assert is_loopback_bind("127.0.0.1")
        assert is_loopback_bind("::1")
        assert not is_loopback_bind(" 127.0.0.1")
        assert not is_loopback_bind("")
        assert not is_loopback_bind("0.0.0.0")

    def test_split_host_port_rejects_non_ascii_digits_without_raising(self) -> None:
        # Latin-1 superscripts (U+00B2/B3/B9) satisfy str.isdigit() but fail int();
        # Arabic-Indic digits satisfy both but are not valid ASCII TCP port digits.
        assert split_host_port("127.0.0.1:\xb2") == ("", None)
        assert split_host_port("[::1]:\xb3") == ("", None)
        assert split_host_port("127.0.0.1:\u0665\u0665\u0665\u0665") == ("", None)


class TestDuplicateHeadersAndLatin1Ports:
    """Duplicate Host/Origin headers and non-ASCII port digits must be rejected."""

    @staticmethod
    def _run_guard(headers: list[tuple[bytes, bytes]]) -> tuple[int, bool]:
        import asyncio

        reached = False
        status_code = 0

        async def app(scope, receive, send) -> None:
            nonlocal reached
            reached = True
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        async def send(message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = message["status"]

        guard = LoopbackOriginGuard(app, host=HOST, port=PORT)
        scope = {"type": "http", "headers": headers}
        asyncio.run(guard(scope, lambda: None, send))
        return status_code, reached

    def test_duplicate_origin_header_cannot_bypass_guard(self) -> None:
        status, reached = self._run_guard(
            [
                (b"host", f"{HOST}:{PORT}".encode("latin-1")),
                (b"origin", b"https://evil.example"),
                (b"origin", BASE_URL.encode("latin-1")),
            ]
        )
        assert status == 403
        assert not reached

    def test_duplicate_host_header_cannot_bypass_guard(self) -> None:
        status, reached = self._run_guard(
            [
                (b"host", b"evil.example"),
                (b"host", f"{HOST}:{PORT}".encode("latin-1")),
            ]
        )
        assert status == 403
        assert not reached

    def test_latin1_superscript_digit_port_returns_403_without_crash(self) -> None:
        status, reached = self._run_guard(
            [
                (b"host", b"127.0.0.1:\xb2"),
            ]
        )
        assert status == 403
        assert not reached

    @pytest.mark.parametrize(
        "headers",
        [
            # The loopback copy first, so a guard where the first copy wins fails.
            [
                (b"host", f"{HOST}:{PORT}".encode("latin-1")),
                (b"origin", BASE_URL.encode("latin-1")),
                (b"origin", b"https://evil.example"),
            ],
            [
                (b"host", f"{HOST}:{PORT}".encode("latin-1")),
                (b"host", b"evil.example"),
            ],
            # Names differ only in case.
            [
                (b"host", f"{HOST}:{PORT}".encode("latin-1")),
                (b"Origin", BASE_URL.encode("latin-1")),
                (b"ORIGIN", b"https://evil.example"),
            ],
            # No Host at all.
            [(b"origin", BASE_URL.encode("latin-1"))],
        ],
        ids=["origin-loopback-first", "host-loopback-first", "origin-mixed-case", "no-host"],
    )
    def test_any_order_or_missing_host_is_refused(
        self, headers: list[tuple[bytes, bytes]]
    ) -> None:
        status, reached = self._run_guard(headers)
        assert status == 403
        assert not reached

    @pytest.mark.parametrize(
        "headers",
        [
            [(b"host", f"{HOST}:{PORT}".encode("latin-1"))],
            [
                (b"host", f"{HOST}:{PORT}".encode("latin-1")),
                (b"origin", BASE_URL.encode("latin-1")),
            ],
        ],
        ids=["host-only", "host-and-origin"],
    )
    def test_one_loopback_host_and_origin_still_pass(
        self, headers: list[tuple[bytes, bytes]]
    ) -> None:
        status, reached = self._run_guard(headers)
        assert status == 200
        assert reached
