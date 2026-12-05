"""The MCP layer end to end: a real HTTP server, the SDK's own client, the fake Seerr."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import anyio
import httpx
import httpx2
import pytest
import uvicorn
from conftest import TOKEN, FakeSeerr, movie, settings
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client

from seerr_mcp.client import Seerr
from seerr_mcp.server import INSTRUCTIONS, build_app
from seerr_mcp.service import Requests

EXPECTED = {
    # name: (readOnly, destructive, idempotent, openWorld)
    "search": (True, False, True, False),
    "get_title": (True, False, True, False),
    "list_requests": (True, False, True, False),
    "recently_added": (True, False, True, False),
    "list_issues": (True, False, True, False),
    "request": (False, False, False, True),
    "cancel_request": (False, True, True, False),
    "report_issue": (False, False, False, False),
}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Running:
    def __init__(self, port: int, fake: FakeSeerr) -> None:
        self.base = f"http://127.0.0.1:{port}"
        self.fake = fake


@pytest.fixture()
def server(fake: FakeSeerr) -> Iterator[Running]:
    seerr = Seerr(settings(), transport=httpx.MockTransport(fake.handler))
    port = free_port()
    config = uvicorn.Config(
        build_app(TOKEN, seerr, Requests(seerr, watch_region="AR")), host="127.0.0.1", port=port, log_level="error", lifespan="on"
    )
    srv = uvicorn.Server(config)
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(250):
        if srv.started:
            break
        time.sleep(0.02)
    yield Running(port, fake)
    srv.should_exit = True
    t.join(5)


def call(base: str, fn: Any) -> Any:
    async def go() -> Any:
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {TOKEN}"}, timeout=30) as http:
            async with streamable_http_client(f"{base}/mcp", http_client=http) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    return await fn(session, init)

    return anyio.run(go)


def test_tools_and_annotations(server: Running) -> None:
    async def fn(session: ClientSession, init: types.InitializeResult) -> Any:
        return init, await session.list_tools()

    init, listed = call(server.base, fn)
    assert init.server_info.name == "seerr-mcp"
    assert init.instructions == INSTRUCTIONS
    assert "untrusted" in INSTRUCTIONS
    got = {t.name: t for t in listed.tools}
    assert set(got) == set(EXPECTED)
    for name, (ro, destructive, idem, open_world) in EXPECTED.items():
        a = got[name].annotations
        assert (a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint) == (
            ro,
            destructive,
            idem,
            open_world,
        ), name
        assert got[name].input_schema["additionalProperties"] is False


def test_bearer_auth_and_health(server: Running) -> None:
    with httpx.Client() as http:
        assert http.post(f"{server.base}/mcp", json={}).status_code == 401
        r = http.get(f"{server.base}/healthz")
        assert (r.status_code, r.text) == (200, "ok")
        server.fake.down = True
        r = http.get(f"{server.base}/healthz")
        assert (r.status_code, r.text) == (503, "unavailable: seerr_unavailable")


def test_a_call_round_trip(server: Running) -> None:
    server.fake.movies[129] = movie(129, "Spirited Away", status=5)

    async def fn(session: ClientSession, _: Any) -> tuple[types.CallToolResult, types.CallToolResult]:
        ok = await session.call_tool("get_title", {"type": "movie", "tmdb_id": 129})
        missing = await session.call_tool("get_title", {"type": "movie", "tmdb_id": 404})
        return ok, missing

    ok, missing = call(server.base, fn)
    assert not ok.is_error
    assert ok.structured_content == json.loads(ok.content[0].text)
    assert ok.structured_content["status"] == "available"
    assert missing.is_error and missing.structured_content["error"] == "not_found"


def test_arguments_are_checked_against_the_schema(server: Running) -> None:
    """The SDK no longer validates input, so the server does: a wrong type, a missing
    key and an extra key each come back as an error the model can read, and never
    reach Seerr."""

    async def fn(session: ClientSession, _: Any) -> list[types.CallToolResult]:
        return [
            await session.call_tool("get_title", {"type": "movie", "tmdb_id": "129"}),
            await session.call_tool("get_title", {"type": "movie"}),
            await session.call_tool("get_title", {"type": "movie", "tmdb_id": 129, "extra": 1}),
            await session.call_tool("get_title", {"type": "film", "tmdb_id": 129}),
        ]

    before = len(server.fake.calls)
    results = call(server.base, fn)
    assert len(server.fake.calls) == before
    for r in results:
        assert r.is_error
        assert r.content[0].text.startswith("Input validation error: ")
    assert "'129' is not of type 'integer'" in results[0].content[0].text
    assert "'tmdb_id' is a required property" in results[1].content[0].text
    assert "extra" in results[2].content[0].text
    assert "'film' is not one of" in results[3].content[0].text
