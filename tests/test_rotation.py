import json

import httpx
import pytest

from conftest import mock_client
from rotation import AUTH_COOLDOWN, Router, SearchAllFailed, parse_keys


def handler_by_host(mapping):
    def h(req):
        host = req.url.host
        for key, resp in mapping.items():
            if key in host:
                return resp(req) if callable(resp) else resp
        return httpx.Response(500)
    return h


def ok_tavily(req):
    return httpx.Response(200, json={"results": [{"title": "T", "url": "https://a.dev",
                                                   "content": "s"}]})


def ok_exa(req):
    return httpx.Response(200, json={"results": [{"title": "E", "url": "https://b.dev",
                                                   "highlights": ["s"]}]})


@pytest.mark.asyncio
async def test_round_robin_alternates_start_provider(clock):
    client = mock_client(handler_by_host({"tavily": ok_tavily, "exa": ok_exa}))
    r = Router({"tavily": ["tk"], "exa": ["ek"]}, order=["tavily", "exa"], clock=clock, cache_ttl=0)
    a, _ = await r.search(client, "q1")
    b, _ = await r.search(client, "q2")
    assert a[0]["provider"] == "tavily" and b[0]["provider"] == "exa"


@pytest.mark.asyncio
async def test_ooc_cooldown_skips_key_then_next_provider(clock):
    def h(req):
        if "tavily" in req.url.host:
            return httpx.Response(432, json={})
        return ok_exa(req)
    client = mock_client(h)
    r = Router({"tavily": ["tk"], "exa": ["ek"]}, order=["tavily", "exa"], clock=clock, cache_ttl=0)
    out, meta = await r.search(client, "q")
    assert out[0]["provider"] == "exa"
    # next call starts at exa anyway; force tavily start via cursor reset check:
    st = r.states[("tavily", 0)]
    assert st.disabled_until > clock.t
    clock.advance(25 * 3600)
    assert r._available_keys("tavily") == [0]


@pytest.mark.asyncio
async def test_auth_disables_key_long(clock):
    client = mock_client(handler_by_host({"tavily": httpx.Response(401, json={})}))
    r = Router({"tavily": ["tk"]}, order=["tavily"], clock=clock, cache_ttl=0)
    with pytest.raises(SearchAllFailed):
        await r.search(client, "q")
    assert r.states[("tavily", 0)].disabled_until >= clock.t + AUTH_COOLDOWN - 1


@pytest.mark.asyncio
async def test_cache_hit_and_expiry(clock):
    calls = {"n": 0}
    def h(req):
        calls["n"] += 1
        return ok_tavily(req)
    client = mock_client(h)
    r = Router({"tavily": ["tk"]}, clock=clock, cache_ttl=600)
    await r.search(client, "same")
    _, meta = await r.search(client, "same")
    assert meta["cached"] is True and calls["n"] == 1
    clock.advance(601)
    await r.search(client, "same")
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_state_round_trip_no_keys_stored(clock, tmp_path):
    state = tmp_path / "state.json"
    secret = "tvly-verysecretvalue1234"
    client = mock_client(handler_by_host({"tavily": httpx.Response(432, json={})}))
    r = Router({"tavily": [secret]}, clock=clock, state_file=str(state))
    with pytest.raises(SearchAllFailed):
        await r.search(client, "q")
    raw = state.read_text()
    assert secret not in raw and "1234" not in raw  # sha256 fingerprint only, no key tail
    r2 = Router({"tavily": [secret]}, clock=clock, state_file=str(state))
    assert r2.states[("tavily", 0)].total == 1


def test_parse_keys():
    assert parse_keys(" a, b ,,c\n") == ["a", "b", "c"]
    assert parse_keys(None) == [] and parse_keys("") == []
    assert parse_keys("a,a,b") == ["a", "b"]  # deduped, order preserved


@pytest.mark.asyncio
async def test_malformed_upstream_falls_back(clock):
    # Tavily returns garbage non-JSON; Exa must still serve the request.
    def h(req):
        if "tavily" in req.url.host:
            return httpx.Response(200, text="<html>error page</html>")
        return ok_exa(req)

    client = mock_client(h)
    r = Router({"tavily": ["tk"], "exa": ["ek"]}, order=["tavily", "exa"], clock=clock, cache_ttl=0)
    out, _ = await r.search(client, "q")
    assert out[0]["provider"] == "exa"


@pytest.mark.asyncio
async def test_retry_after_clamped_to_cap(clock):
    client = mock_client(handler_by_host(
        {"tavily": httpx.Response(429, json={}, headers={"Retry-After": "999999999"})}))
    r = Router({"tavily": ["tk"]}, order=["tavily"], clock=clock, cache_ttl=0)
    with pytest.raises(SearchAllFailed):
        await r.search(client, "q")
    from rotation import RATELIMIT_CAP
    assert r.states[("tavily", 0)].disabled_until <= clock.t + RATELIMIT_CAP


def test_load_wrong_shape_state_is_fresh(tmp_path):
    state = tmp_path / "state.json"
    for bad in ['["a-list"]', '{"keys": ["nope"]}', '{"keys": {"x": "not-a-dict"}}', "not json"]:
        state.write_text(bad)
        r = Router({"tavily": ["tk"]}, state_file=str(state))
        assert r.states[("tavily", 0)].total == 0  # fresh, no crash


@pytest.mark.asyncio
async def test_fetch_only_counts_success_when_pages_returned(clock):
    async def empty(client, key, urls):
        return {}

    async def good(client, key, urls):
        return {urls[0]: "page text"}

    r = Router({"tavily": ["tk"], "exa": ["ek"]}, order=["tavily", "exa"], clock=clock, cache_ttl=0)
    pages, missing, attempts = await r.fetch(
        mock_client(lambda req: httpx.Response(200, json={})),
        ["https://a.dev/1", "ftp://bad-scheme/x", "not-a-url"],
        extract_funcs={"tavily": empty, "exa": good})
    assert pages == {"https://a.dev/1": "page text"}
    assert missing == []  # invalid URLs filtered out before fetching
    assert r.states[("exa", 0)].success == 1
    assert r.states[("tavily", 0)].success == 0  # empty {} is not a success


@pytest.mark.asyncio
async def test_cache_prunes_expired_on_insert(clock):
    client = mock_client(handler_by_host({"tavily": ok_tavily}))
    r = Router({"tavily": ["tk"]}, clock=clock, cache_ttl=600)
    await r.search(client, "old")
    clock.advance(601)  # "old" now expired
    await r.search(client, "new")
    assert len(r._cache) == 1  # expired entry pruned on insert
