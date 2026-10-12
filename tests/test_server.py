"""Health/readiness routes and read-only mode of the MCP server."""

import asyncio
import json
import threading

import pytest

from delphi_pam_mcp.server import PendingIndex, add_health_routes, build_server


def tool_names(server) -> set[str]:
    return {t.name for t in asyncio.run(server.list_tools())}


def call(server, path: str):
    route = next(r for r in server._custom_starlette_routes if r.path == path)
    resp = asyncio.run(route.endpoint(None))
    return resp.status_code, json.loads(resp.body)


def make(open_index):
    pending = PendingIndex(open_index)
    server = build_server(pending)
    add_health_routes(server, pending)
    return pending, server


def test_ready_indexing_then_ready():
    gate = threading.Event()
    pending, server = make(lambda: gate.wait(10) and object())
    assert call(server, "/health") == (200, {"status": "ok"})
    assert call(server, "/ready") == (503, {"status": "indexing"})
    gate.set()
    pending._ready.wait(10)
    assert call(server, "/ready") == (200, {"status": "ready"})


def test_ready_error():
    def boom():
        raise OSError("cannot create index directory /nope")

    pending, server = make(boom)
    pending._ready.wait(10)
    status, body = call(server, "/ready")
    assert status == 503
    assert body == {"status": "error", "error": "cannot create index directory /nope"}
    assert call(server, "/health")[0] == 200


@pytest.mark.parametrize("read_only", [False, True])
def test_annotate_registration(read_only):
    server = build_server(object(), read_only=read_only)
    assert ("annotate" in tool_names(server)) is (not read_only)
    assert ("annotate()" in server.instructions) is (not read_only)
