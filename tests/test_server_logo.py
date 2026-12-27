"""MCP clients are given the project's logo, and showing it needs no network."""

from __future__ import annotations

import base64
import struct
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from code_review_graph import constants, main

ROOT = Path(__file__).resolve().parents[1]


def _png_size(data: bytes) -> tuple[int, int]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    return struct.unpack(">II", data[16:24])


def _plugin(state: Path):
    if sys.platform == "win32":
        pytest.skip("the desktop plugin is built on and for macOS")
    from code_review_graph.plugin_server import create_server

    return create_server("chatgpt", state)


@pytest.mark.asyncio
@pytest.mark.parametrize("server", ["command line", "plugin"])
async def test_a_client_receives_the_logo(server, monkeypatch, tmp_path):
    monkeypatch.setenv("CRG_HOME", str(tmp_path))  # The plugin sets it; this puts it back.
    async with Client(main.mcp if server == "command line" else _plugin(tmp_path)) as client:
        # fastmcp 4 has server_info; fastmcp 3 keeps it in the initialize reply.
        info = getattr(client, "server_info", None) or client.initialize_result.serverInfo
    (icon,) = info.model_dump(by_alias=True, mode="json")["icons"]
    kind, _, body = icon["src"].partition(",")
    assert kind == "data:image/png;base64"  # Not a link, so nothing is fetched.
    assert icon["mimeType"] == "image/png"
    width, height = _png_size(base64.b64decode(body, validate=True))
    assert icon["sizes"] == [f"{width}x{height}"]


def test_a_missing_logo_does_not_stop_the_server(monkeypatch, tmp_path):
    monkeypatch.setattr(constants, "__file__", str(tmp_path / "constants.py"))
    assert constants.server_icons() == []


def test_the_plugin_logo_is_large_enough_for_every_app():
    """Claude asks for 512 by 512."""
    assert _png_size((ROOT / "scripts/local_plugin/icon.png").read_bytes()) == (512, 512)
