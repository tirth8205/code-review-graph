"""Rare hosts, ports and roots that a check must still refuse, or still accept.

Found by changing the checks one at a time and seeing no test fail; there is no
public issue number. The first class is also the regression test for a crash: a
port of more than 4,300 digits made ``split_host_port`` raise, so ``serve
--http`` answered 500 and ``visualize --serve`` dropped the connection.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_review_graph.http_origin_guard import (
    LoopbackOriginGuard,
    is_loopback_bind,
    is_loopback_host,
    loopback_origin_allowed,
    normalize_allowed_host,
    split_host_port,
)
from code_review_graph.tools import _common
from code_review_graph.visualize_server import judge_request

REFUSED = ("", None)
LONG_PORT = "1" * 5000


def _status(guard: LoopbackOriginGuard, host: str, origin: str | None = None) -> int:
    """What *guard* answers a request with these headers; 200 means it let it in."""
    sent: list[dict] = []

    async def app(_scope, _receive, send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def send(message) -> None:
        sent.append(message)

    guard.app = app
    headers = [(b"host", host.encode("latin-1"))]
    if origin is not None:
        headers.append((b"origin", origin.encode("latin-1")))
    asyncio.run(guard({"type": "http", "headers": headers}, None, send))
    return sent[0]["status"]


def _guard(host: str, port: int = 5555) -> LoopbackOriginGuard:
    return LoopbackOriginGuard(None, host=host, port=port)


class TestOverLongPort:
    """A port no computer has is refused like any other bad port, never a crash."""

    @pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]", "evil.example"])
    def test_it_is_refused(self, host: str) -> None:
        assert split_host_port(f"{host}:{LONG_PORT}") == REFUSED

    @pytest.mark.parametrize("bind", ["127.0.0.1", "0.0.0.0"])
    def test_the_mcp_server_answers_403(self, bind: str) -> None:
        guard = _guard(bind)
        assert _status(guard, "localhost:5555") == 200
        assert _status(guard, f"localhost:{LONG_PORT}") == 403
        assert _status(guard, "localhost:5555", f"http://localhost:{LONG_PORT}") == 403

    def test_the_page_server_answers_403(self) -> None:
        def status(**headers: str) -> int:
            return judge_request("GET", "/", headers, routes={"/": Path("graph.html")}).status

        assert status(host="localhost:5555") == 200
        assert status(host=f"localhost:{LONG_PORT}") == 403
        assert status(host="localhost:5555", origin=f"http://localhost:{LONG_PORT}") == 403

    def test_zeros_in_front_do_not_count(self) -> None:
        assert split_host_port("localhost:0005555") == ("localhost", "5555")
        assert split_host_port("localhost:" + "0" * 5000 + "5555") == ("localhost", "5555")
        assert split_host_port("localhost:000") == ("localhost", "0")


class TestHostAndPort:
    def test_65535_is_the_last_port(self) -> None:
        assert split_host_port("localhost:65535") == ("localhost", "65535")
        assert split_host_port("localhost:65536") == REFUSED
        assert split_host_port("localhost:99999") == REFUSED

    def test_only_an_ipv6_address_goes_in_brackets(self) -> None:
        assert split_host_port("[127.0.0.1]:5555") == REFUSED
        assert split_host_port("[127.0.0.1]") == REFUSED
        assert split_host_port("[localhost]:5555") == REFUSED

    @pytest.mark.parametrize("value", ["localhost]:80", "localhost]", "local[host:80", "[::1"])
    def test_a_stray_bracket_is_refused(self, value: str) -> None:
        assert split_host_port(value) == REFUSED

    @pytest.mark.parametrize("value", ["[::1x", "x::1]", "[::1", "::1]"])
    def test_half_a_pair_of_brackets_is_not_taken_off(self, value: str) -> None:
        assert not is_loopback_host(value)
        with pytest.raises(ValueError, match="allowed host"):
            normalize_allowed_host(value)

    @pytest.mark.parametrize("value", ["127.0.0.1 ", " 127.0.0.1", "localhost\n", "::1\t"])
    def test_an_address_with_space_round_it_is_not_a_local_bind(self, value: str) -> None:
        """The server would bind the value as it is, not the address inside it."""
        assert not is_loopback_bind(value)
        assert is_loopback_bind(value.strip())

    @pytest.mark.parametrize("value", ["::1", "localhost::80", "localhost:80:80", ":80", ""])
    def test_a_second_colon_or_no_name_is_refused(self, value: str) -> None:
        assert split_host_port(value) == REFUSED

    @pytest.mark.parametrize("char", [*"/\\?#@ \t"])
    def test_a_character_no_host_name_has_is_refused(self, char: str) -> None:
        assert split_host_port(f"local{char}host") == REFUSED
        assert split_host_port(f"localhost{char}:80") == REFUSED

    @pytest.mark.parametrize("address", ["::1", "::12", "fe80::1", "1:2:3:4:5:6:7:8"])
    def test_an_ipv6_address_of_any_length_is_read(self, address: str) -> None:
        assert split_host_port(f"[{address}]") == (f"[{address}]", None)
        assert split_host_port(f"[{address}]:80") == (f"[{address}]", "80")
        assert _status(_guard("0.0.0.0"), f"[{address}]:80") == 200

    def test_an_allowed_name_may_use_every_letter_digit_and_dash(self) -> None:
        name = "abcdefghijklmnopqrstuvwxyz-0123456789_"
        assert normalize_allowed_host(name) == name


class TestOriginWithNoPort:
    """``http`` then means port 80 and ``https`` port 443, and nothing else."""

    @pytest.mark.parametrize("origin, port, allowed", [
        ("http://localhost", 80, True),
        ("https://localhost", 443, True),
        ("https://localhost", 80, False),
        ("http://localhost", 443, False),
    ])
    def test_it_means_the_usual_port(self, origin: str, port: int, allowed: bool) -> None:
        assert loopback_origin_allowed(origin, port=str(port)) is allowed
        status = _status(_guard("127.0.0.1", port), f"localhost:{port}", origin)
        assert status == (200 if allowed else 403)

    @pytest.mark.parametrize("origin", ["null", "", "localhost:80", "ftp://localhost:80"])
    def test_an_origin_that_is_not_a_web_page_is_refused(self, origin: str) -> None:
        assert loopback_origin_allowed(origin, port="80") is False
        assert _status(_guard("127.0.0.1", 80), "localhost:80", origin) == 403


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / ".git").mkdir(parents=True)
    return root


class TestProjectRoot:
    def test_a_disk_with_no_file_numbers_does_not_make_every_folder_home(
        self, project: Path, monkeypatch
    ) -> None:
        """FAT and exFAT on Windows report file number 0 for every file."""
        monkeypatch.setattr(
            _common, "_stat", lambda _path: SimpleNamespace(st_ino=0, st_dev=1)
        )
        assert _common._validate_repo_root(project) == project.resolve()

    def test_a_project_holding_a_link_to_home_is_accepted(
        self, project: Path, tmp_path: Path, monkeypatch
    ) -> None:
        """Only a folder that really holds home is refused, not one with a link to it."""
        home = tmp_path / "users" / "me"
        (home / ".git").mkdir(parents=True)
        monkeypatch.setattr(_common, "home_folders", lambda: [home.resolve()])
        (project / "me").symlink_to(home, target_is_directory=True)

        assert _common._validate_repo_root(project) == project.resolve()
        with pytest.raises(ValueError, match="holds your home folder"):
            _common._validate_repo_root(tmp_path / "users")

    def test_the_top_of_the_disk_is_refused_with_no_known_home(self, monkeypatch) -> None:
        """A second Windows drive holds no home folder, so nothing else refuses its top."""
        monkeypatch.setattr(_common, "home_folders", lambda: [])
        with pytest.raises(ValueError, match="top of the file system"):
            _common._validate_repo_root(Path(os.path.abspath(os.sep)))
