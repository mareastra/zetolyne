import os

os.environ.setdefault("TAVILY_API_KEY", "test-tavily-key")
os.environ.setdefault("EXA_API_KEY", "test-exa-key")
os.environ.setdefault("STATE_FILE", "/tmp/zetolyne-test-state.json")

import httpx
import pytest
from starlette.testclient import TestClient

import main as app_main


@pytest.fixture
def client(monkeypatch, tmp_path):
    def handler(req):
        if "tavily" in req.url.host:
            return httpx.Response(200, json={"results": [
                {"title": "T", "url": "https://a.dev/1", "content": "snip"}]})
        return httpx.Response(500, json={})

    monkeypatch.setattr(app_main, "http_client",
                        httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    # Isolate per-test: fresh state file path + reset in-memory cursors/cache.
    app_main.router.state_file = str(tmp_path / "state.json")
    app_main.router._cache.clear()
    app_main.router.provider_cursor = 0
    app_main.router.key_cursor = {p: 0 for p in app_main.router.key_cursor}
    with TestClient(app_main.build_app(), raise_server_exceptions=False,
                    base_url="http://127.0.0.1:18080") as c:
        yield c


def test_healthz(client):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json() == {"ok": True}


def test_v1_search_and_external(client):
    r = client.post("/v1/search", json={"query": "hello", "max_results": 2})
    # first provider in rotation may be tavily (cursor 0) -> success
    assert r.status_code == 200 and r.json()["results"][0]["url"] == "https://a.dev/1"

    r = client.post("/external-search", json={"query": "hello", "count": 2})
    assert r.status_code == 200
    assert r.json() == [{"link": "https://a.dev/1", "title": "T", "snippet": "snip"}]


def test_external_search_empty_on_failure(client, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(app_main, "do_search", boom)
    r = client.post("/external-search", json={"query": "x", "count": 1})
    assert r.status_code == 200 and r.json() == []


def test_mcp_tools_list_and_status(client):
    h = {"Accept": "application/json, text/event-stream"}
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                  "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                             "clientInfo": {"name": "t", "version": "0"}}},
                                  headers=h)
    assert r.status_code == 200
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=h)
    names = {t["name"] for t in r.json()["result"]["tools"]}
    assert {"web_search", "web_fetch", "search_status"} <= names
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                  "params": {"name": "search_status", "arguments": {}}}, headers=h)
    assert r.status_code == 200


def test_v1_search_rejects_non_dict_body(client):
    r = client.post("/v1/search", json=["not-a-dict"])
    assert r.status_code == 400
    r = client.post("/v1/search", json={"query": 123})
    assert r.status_code == 400
    r = client.post("/v1/search", content=b"not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_clamp_count_overflow_and_bool():
    import main as m
    assert m._clamp_count(float("inf")) == 5  # int(inf) OverflowError, not 500
    assert m._clamp_count(1e999) == 5
    assert m._clamp_count(True) == 5  # bool is not a count
    assert m._clamp_count(False) == 5
    assert m._clamp_count(3) == 3 and m._clamp_count(999) == 20


def test_v1_search_inf_max_results_does_not_500(client):
    r = client.post("/v1/search", content=b'{"query": "x", "max_results": 1e999}',
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 200


def test_v1_search_rejects_oversize_query_and_body(client):
    r = client.post("/v1/search", json={"query": "x" * 5000})
    assert r.status_code == 400
    r = client.post("/v1/search", content=b'{"query": "' + b"x" * 70000 + b'"}',
                    headers={"Content-Type": "application/json",
                             "Content-Length": str(70000)})
    assert r.status_code == 400
    r = client.post("/external-search", json={"query": "x" * 5000})
    assert r.status_code == 200 and r.json() == []  # contract: [] on error


def test_v1_search_rejects_chunked_oversize_body(client):
    # No Content-Length (chunked): the streaming cap must still reject.
    def gen():
        yield b'{"query": "'
        yield b"x" * 70000
        yield b'"}'

    r = client.post("/v1/search", content=gen(),
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400
