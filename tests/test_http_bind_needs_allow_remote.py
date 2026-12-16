"""``serve --http`` binds an address other than localhost only with ``--allow-remote``.

Found in review; there is no public issue number. ``--host 0.0.0.0`` (or any
address that is not localhost) used to start the HTTP server at once, open to
anyone who could reach it, and it also turned the Host and Origin checks off.
Now such a bind is refused unless ``--allow-remote`` is given, the server
prints a warning when it is, and the Host and Origin checks stay on for every
bind.

Each test uses a harmless marker file in its own temp folder to show whether
the server started or a request reached the app behind the checks. No test
listens on a real network address.
"""

from __future__ import annotations

import ipaddress
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from code_review_graph import cli
from code_review_graph import main as crg_main
from code_review_graph.http_origin_guard import (
    LoopbackOriginGuard,
    build_http_middleware,
    normalize_allowed_host,
)

PORT = 5555

#: Bind addresses that are not localhost. "" binds every address too.
NETWORK_BINDS = ["0.0.0.0", "::", "192.168.1.20", "devbox.example", "", " 127.0.0.1"]
LOOPBACK_BINDS = ["127.0.0.1", "127.0.0.2", "localhost", "::1"]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    # main() applies CRG_TOOLS to the shared server for good and refuses
    # CRG_DATA_DIR in some modes: keep both out of these tests.
    monkeypatch.delenv("CRG_TOOLS", raising=False)
    monkeypatch.delenv("CRG_DATA_DIR", raising=False)
    monkeypatch.setattr(crg_main, "_default_repo_root", None)


@pytest.fixture
def started(monkeypatch, tmp_path):
    """Stand in for the real server: write a marker file instead of listening."""
    marker = tmp_path / "server-started"
    calls: list[dict] = []

    def fake_run(**kwargs):
        marker.write_text("started", encoding="utf-8")
        calls.append(kwargs)

    monkeypatch.setattr(crg_main.mcp, "run", fake_run)
    return marker, calls


def _serve(tmp_path: Path, *flags: str) -> None:
    argv = ["code-review-graph", "serve", "--repo", str(tmp_path), *flags]
    with patch.object(sys, "argv", argv):
        cli.main()


class TestCommandLine:
    @pytest.mark.parametrize("host", NETWORK_BINDS)
    def test_network_bind_without_allow_remote_is_refused(
        self, host, tmp_path, started, capsys
    ):
        marker, _calls = started
        with pytest.raises(SystemExit) as stopped:
            _serve(tmp_path, "--http", "--host", host)

        assert stopped.value.code == 2
        assert not marker.exists()
        assert "--allow-remote" in capsys.readouterr().err

    @pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "devbox.example"])
    def test_network_bind_with_allow_remote_starts_and_warns(
        self, host, tmp_path, started, capsys
    ):
        marker, calls = started
        _serve(tmp_path, "--http", "--host", host, "--allow-remote")

        assert marker.exists()
        assert calls[0]["host"] == host
        err = capsys.readouterr().err
        assert "Warning:" in err
        assert host in err
        assert "every tool" in err

    @pytest.mark.parametrize("host", LOOPBACK_BINDS)
    def test_loopback_bind_needs_no_flag_and_gives_no_warning(
        self, host, tmp_path, started, capsys
    ):
        marker, calls = started
        _serve(tmp_path, "--http", "--host", host)

        assert marker.exists()
        assert calls[0]["host"] == host
        assert "Warning:" not in capsys.readouterr().err

    def test_default_bind_is_loopback(self, tmp_path, started, capsys):
        marker, calls = started
        _serve(tmp_path, "--http")

        assert marker.exists()
        assert calls[0]["host"] == "127.0.0.1"
        assert "Warning:" not in capsys.readouterr().err

    def test_allow_remote_needs_http(self, tmp_path, started, capsys):
        marker, _calls = started
        with pytest.raises(SystemExit) as stopped:
            _serve(tmp_path, "--allow-remote")

        assert stopped.value.code == 2
        assert not marker.exists()
        assert "--allow-remote requires --http" in capsys.readouterr().err

    def test_help_names_the_flag(self, capsys):
        with patch.object(sys, "argv", ["code-review-graph", "serve", "--help"]):
            with pytest.raises(SystemExit):
                cli.main()
        out = " ".join(capsys.readouterr().out.split())
        assert "--allow-remote" in out
        assert "needs --allow-remote" in out
        assert "--allow-host" in out

    def test_allow_remote_on_localhost_says_it_changes_nothing(
        self, tmp_path, started, capsys
    ):
        marker, calls = started
        _serve(tmp_path, "--http", "--allow-remote")

        assert marker.exists()
        assert calls[0]["host"] == "127.0.0.1"
        err = capsys.readouterr().err
        assert "Warning:" not in err
        assert "Note:" in err
        assert "--allow-remote" in err

    def test_allow_host_needs_allow_remote(self, tmp_path, started, capsys):
        marker, _calls = started
        with pytest.raises(SystemExit) as stopped:
            _serve(tmp_path, "--http", "--host", "0.0.0.0", "--allow-host", "crg")

        assert stopped.value.code == 2
        assert not marker.exists()
        assert "--allow-host requires --allow-remote" in capsys.readouterr().err

    @pytest.mark.parametrize("name", ["crg:5555", "", "*", "a/b", "evil..example", "-crg"])
    def test_allow_host_takes_only_a_plain_name(self, name, tmp_path, started, capsys):
        marker, _calls = started
        with pytest.raises(SystemExit) as stopped:
            _serve(
                tmp_path, "--http", "--host", "0.0.0.0", "--allow-remote",
                "--allow-host", name,
            )

        assert stopped.value.code == 2
        assert not marker.exists()
        assert "--allow-host" in capsys.readouterr().err

    def test_allow_host_names_are_accepted_in_host(self, tmp_path, started, capsys):
        """A compose service name or a tailnet name works once it is listed."""
        _marker, calls = started
        _serve(
            tmp_path, "--http", "--host", "0.0.0.0", "--allow-remote",
            "--allow-host", "crg", "--allow-host", "CRG.tail1234.ts.net",
        )
        assert "--allow-host" in capsys.readouterr().err

        reached = tmp_path / "reached"
        middleware = calls[0]["middleware"]
        assert _post_through(middleware, reached, {"Host": f"crg:{PORT}"}) == 200
        assert _post_through(middleware, reached, {"Host": "crg.tail1234.ts.net"}) == 200
        reached.unlink()
        assert _post_through(middleware, reached, {"Host": "evil.example"}) == 403
        assert not reached.exists()


class TestServerEntryPoint:
    """``main()`` keeps the same rule for callers that skip the command line."""

    @pytest.mark.parametrize("host", NETWORK_BINDS)
    def test_network_bind_without_allow_remote_is_refused(self, host, tmp_path, started):
        marker, _calls = started
        with pytest.raises(ValueError, match="allow_remote"):
            crg_main.main(
                repo_root=str(tmp_path), transport="streamable-http", host=host, port=PORT
            )
        assert not marker.exists()

    def test_network_bind_without_allow_remote_is_refused_in_multi_repo(self, started):
        marker, _calls = started
        with pytest.raises(ValueError, match="allow_remote"):
            crg_main.main(
                transport="streamable-http", host="0.0.0.0", port=PORT, multi_repo=True
            )
        assert not marker.exists()
        assert crg_main._multi_repo is False

    def test_network_bind_with_allow_remote_keeps_the_checks(
        self, tmp_path, started, capsys
    ):
        marker, calls = started
        crg_main.main(
            repo_root=str(tmp_path),
            transport="streamable-http",
            host="0.0.0.0",
            port=PORT,
            allow_remote=True,
        )
        assert marker.exists()
        assert [m.cls for m in calls[0]["middleware"]] == [LoopbackOriginGuard]
        assert "Warning:" in capsys.readouterr().err

    def test_warning_says_calls_can_name_other_projects(self, tmp_path, started, capsys):
        """In one-repo mode a call can pass any project folder in repo_root."""
        crg_main.main(
            repo_root=str(tmp_path),
            transport="streamable-http",
            host="0.0.0.0",
            port=PORT,
            allow_remote=True,
        )
        err = " ".join(capsys.readouterr().err.split())
        assert "repo_root" in err
        assert "--multi-repo" in err

    def test_one_allowed_host_string_is_one_name(self, tmp_path, started):
        _marker, calls = started
        crg_main.main(
            repo_root=str(tmp_path),
            transport="streamable-http",
            host="0.0.0.0",
            port=PORT,
            allow_remote=True,
            allowed_hosts="crg",
        )
        assert calls[0]["middleware"][0].kwargs["allowed_hosts"] == ("crg",)

    def test_bad_allowed_host_is_refused_before_start(self, tmp_path, started):
        marker, _calls = started
        with pytest.raises(ValueError, match="allowed host"):
            crg_main.main(
                repo_root=str(tmp_path),
                transport="streamable-http",
                host="0.0.0.0",
                port=PORT,
                allow_remote=True,
                allowed_hosts=("crg:5555",),
            )
        assert not marker.exists()


def _app_behind_checks(bind_host: str, marker: Path) -> Starlette:
    """A tiny app that writes ``marker`` when a request gets past the checks."""

    async def reached(_request: Request) -> PlainTextResponse:
        marker.write_text("reached", encoding="utf-8")
        return PlainTextResponse("ok")

    return Starlette(
        routes=[Route("/mcp", reached, methods=["POST"])],
        middleware=build_http_middleware(bind_host, PORT),
    )


def _post_through(middleware: list, marker: Path, headers: dict[str, str]) -> int:
    """POST to a tiny app behind ``middleware``; the app writes ``marker``."""

    async def reached(_request: Request) -> PlainTextResponse:
        marker.write_text("reached", encoding="utf-8")
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/mcp", reached, methods=["POST"])], middleware=middleware)
    with TestClient(app, base_url=f"http://192.168.1.20:{PORT}") as client:
        return client.post("/mcp", headers=headers).status_code


def _post(bind_host: str, marker: Path, headers: dict[str, str]) -> int:
    app = _app_behind_checks(bind_host, marker)
    with TestClient(app, base_url=f"http://192.168.1.20:{PORT}") as client:
        return client.post("/mcp", headers=headers).status_code


class TestChecksStayOnForNetworkBinds:
    """A page on another site must not reach the tools by renaming the server."""

    @pytest.mark.parametrize(
        "host_header",
        ["evil.example", f"evil.example:{PORT}", "localhost.evil.example", "bad host"],
    )
    def test_host_name_the_server_does_not_use_is_refused(self, tmp_path, host_header):
        marker = tmp_path / "reached"
        assert _post("0.0.0.0", marker, {"Host": host_header}) == 403
        assert not marker.exists()

    @pytest.mark.parametrize(
        "host_header",
        [
            f"192.168.1.20:{PORT}",
            "192.168.1.20",
            f"[fe80::1]:{PORT}",
            f"localhost:{PORT}",
            # A container or proxy can map the port, so any port is accepted.
            "localhost:8080",
            f"127.0.0.1:{PORT + 1}",
        ],
    )
    def test_ip_address_or_localhost_is_accepted(self, tmp_path, host_header):
        marker = tmp_path / "reached"
        assert _post("0.0.0.0", marker, {"Host": host_header}) == 200
        assert marker.exists()

    def test_the_bound_host_name_is_accepted(self, tmp_path):
        marker = tmp_path / "reached"
        assert _post("devbox.example", marker, {"Host": f"DevBox.example:{PORT}"}) == 200
        assert marker.exists()

    def test_other_names_are_refused_when_bound_by_name(self, tmp_path):
        marker = tmp_path / "reached"
        assert _post("devbox.example", marker, {"Host": f"evil.example:{PORT}"}) == 403
        assert not marker.exists()

    @pytest.mark.parametrize(
        "origin",
        [
            "http://evil.example",
            f"http://evil.example:{PORT}",
            f"http://192.168.1.21:{PORT}",
            "http://192.168.1.20:3000",
            "http://192.168.1.20",
            f"file://192.168.1.20:{PORT}",
            "null",
        ],
    )
    def test_origin_other_than_the_server_is_refused(self, tmp_path, origin):
        marker = tmp_path / "reached"
        headers = {"Host": f"192.168.1.20:{PORT}", "Origin": origin}
        assert _post("0.0.0.0", marker, headers) == 403
        assert not marker.exists()

    @pytest.mark.parametrize(
        "host_header, origin",
        [
            (f"192.168.1.20:{PORT}", f"http://192.168.1.20:{PORT}"),
            (f"192.168.1.20:{PORT}", f"https://192.168.1.20:{PORT}"),
            ("localhost:8080", "http://localhost:8080"),
            ("192.168.1.20", "https://192.168.1.20"),
        ],
    )
    def test_origin_of_the_server_itself_is_accepted(self, tmp_path, host_header, origin):
        marker = tmp_path / "reached"
        assert _post("0.0.0.0", marker, {"Host": host_header, "Origin": origin}) == 200
        assert marker.exists()

    def test_loopback_bind_still_needs_the_bound_port(self, tmp_path):
        """The loopback rules are unchanged: Host must name the bound port."""
        marker = tmp_path / "reached"
        assert _post("127.0.0.1", marker, {"Host": "localhost:8080"}) == 403
        assert _post("127.0.0.1", marker, {"Host": "192.168.1.20"}) == 403
        assert not marker.exists()
        assert _post("127.0.0.1", marker, {"Host": f"localhost:{PORT}"}) == 200
        assert marker.exists()


class TestExtraNames:
    """``--allow-host`` adds names a client may use on a bind beyond localhost."""

    def _middleware(self, bind_host: str) -> list:
        return build_http_middleware(bind_host, PORT, allowed_hosts=("crg", "crg.local"))

    @pytest.mark.parametrize(
        "host_header", [f"crg:{PORT}", "CRG:8080", "crg", "crg.local", f"10.0.0.5:{PORT}"]
    )
    def test_listed_names_and_ip_addresses_are_accepted(self, tmp_path, host_header):
        marker = tmp_path / "reached"
        assert _post_through(self._middleware("0.0.0.0"), marker, {"Host": host_header}) == 200
        assert marker.exists()

    @pytest.mark.parametrize("host_header", ["evil.example", "crg.evil.example", "xcrg"])
    def test_other_names_are_still_refused(self, tmp_path, host_header):
        marker = tmp_path / "reached"
        assert _post_through(self._middleware("0.0.0.0"), marker, {"Host": host_header}) == 403
        assert not marker.exists()

    def test_origin_must_still_match_host(self, tmp_path):
        marker = tmp_path / "reached"
        middleware = self._middleware("0.0.0.0")
        refused = {"Host": f"crg:{PORT}", "Origin": "http://evil.example"}
        assert _post_through(middleware, marker, refused) == 403
        assert not marker.exists()
        accepted = {"Host": f"crg:{PORT}", "Origin": f"http://crg:{PORT}"}
        assert _post_through(middleware, marker, accepted) == 200
        assert marker.exists()

    def test_loopback_bind_ignores_the_names(self, tmp_path):
        marker = tmp_path / "reached"
        assert _post_through(self._middleware("127.0.0.1"), marker, {"Host": f"crg:{PORT}"}) == 403
        assert not marker.exists()

    @pytest.mark.parametrize(
        "value, expected", [("crg", "crg"), (" CRG.Local ", "crg.local"), ("10.0.0.5", "10.0.0.5")]
    )
    def test_names_are_normalised(self, value, expected):
        assert normalize_allowed_host(value) == expected

    @pytest.mark.parametrize(
        "value", ["", "crg:5555", "*", "*.example", "a/b", "evil..example", ".crg", "-crg", "a b"]
    )
    def test_values_that_are_not_a_plain_name_are_refused(self, value):
        with pytest.raises(ValueError, match="allowed host"):
            normalize_allowed_host(value)


class TestMappedLoopbackAddress:
    """``::ffff:127.0.0.1`` counts as loopback whatever the Python patch release.

    Older patch releases of Python 3.11 and 3.12 report ``is_loopback`` as
    False for an IPv4-mapped address; newer ones report True. The stand-in
    below gives the old answer, so the result does not depend on the runner.
    """

    @pytest.fixture
    def old_is_loopback(self, monkeypatch):
        monkeypatch.setattr(
            ipaddress.IPv6Address, "is_loopback", property(lambda self: int(self) == 1)
        )

    def test_mapped_loopback_is_loopback(self, old_is_loopback):
        from code_review_graph.http_origin_guard import is_loopback_bind, is_loopback_host

        assert is_loopback_host("::ffff:127.0.0.1")
        assert is_loopback_host("[::ffff:127.0.0.1]")
        assert is_loopback_bind("::ffff:127.0.0.1")
        assert is_loopback_host("::1")
        assert not is_loopback_host("::ffff:10.0.0.1")
        assert not is_loopback_host("::")
