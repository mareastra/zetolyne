import httpx
import pytest
from conftest import mock_client

from rotation import AUTH_COOLDOWN, Router, SearchAllFailed, parse_key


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


def test_parse_key_and_strict_single():
    assert parse_key(" a, b ,,c\n") == ["a", "b", "c"]
    assert parse_key(None) == [] and parse_key("") == []
    assert parse_key("a,a,b") == ["a", "b"]  # deduped, order preserved
    assert parse_key(" solo ") == ["solo"]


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
    # invalid URLs are never fetched but are reported missing, not dropped
    assert missing == ["ftp://bad-scheme/x", "not-a-url"]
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


from rotation import FORBIDDEN_COOLDOWN  # noqa: E402


@pytest.mark.asyncio
async def test_one_key_per_provider_is_strict(clock):
    with pytest.raises(ValueError, match="at most one"):
        Router({"tavily": ["k1", "k2"]}, clock=clock)
    # one key (or none) per provider is fine
    Router({"tavily": ["k1"], "exa": []}, clock=clock)


@pytest.mark.asyncio
async def test_client_error_falls_through_to_next_provider(clock):
    def h(req):
        if "tavily" in req.url.host:
            return httpx.Response(400, json={})
        return ok_exa(req)

    r = Router({"tavily": ["tk"], "exa": ["ek"]}, order=["tavily", "exa"], clock=clock, cache_ttl=0)
    out, _ = await r.search(mock_client(h), "q")
    assert out[0]["provider"] == "exa"


@pytest.mark.asyncio
async def test_client_error_all_providers_surfaces_via_search_all_failed(clock):
    r = Router({"tavily": ["tk"]}, order=["tavily"], clock=clock, cache_ttl=0)
    with pytest.raises(SearchAllFailed) as ei:
        await r.search(mock_client(handler_by_host({"tavily": httpx.Response(400, json={})})), "q")
    assert "client" in ei.value.attempts[0]["error"]


@pytest.mark.asyncio
async def test_forbidden_is_24h_not_auth_30d(clock):
    r = Router({"tavily": ["tk"]}, order=["tavily"], clock=clock, cache_ttl=0)
    with pytest.raises(SearchAllFailed):
        await r.search(mock_client(handler_by_host(
            {"tavily": httpx.Response(403, text="cloudflare challenge")})), "q")
    st = r.states[("tavily", 0)]
    assert st.last_error == "forbidden"
    # loose bounds: 24h backoff, well short of the 30d auth cooldown
    assert clock.t + 3600 <= st.disabled_until <= clock.t + FORBIDDEN_COOLDOWN + 1
    assert st.disabled_until < clock.t + AUTH_COOLDOWN


@pytest.mark.asyncio
async def test_transport_errors_fall_through(clock):
    # Decoding/Protocol errors are RequestErrors, not just Timeout/Network:
    # they must classify as "server" so the next provider serves the request.
    for exc in (httpx.DecodingError("bad gzip"), httpx.RemoteProtocolError("early close")):
        def h(req, exc=exc):
            if "tavily" in req.url.host:
                raise exc
            return ok_exa(req)

        r = Router({"tavily": ["tk"], "exa": ["ek"]}, order=["tavily", "exa"],
                   clock=clock, cache_ttl=0)
        out, _ = await r.search(mock_client(h), "q")
        assert out[0]["provider"] == "exa"


@pytest.mark.asyncio
async def test_fetch_filters_then_caps_at_10(clock):
    seen = []

    async def good(client, key, urls):
        seen.extend(urls)
        return {u: "x" for u in urls}

    r = Router({"tavily": ["tk"]}, order=["tavily"], clock=clock, cache_ttl=0)
    urls = ["ftp://bad"] * 3 + [f"https://ok.dev/{i}" for i in range(12)]
    pages, missing, _ = await r.fetch(mock_client(lambda req: httpx.Response(200, json={})),
                                     urls, extract_funcs={"tavily": good})
    assert seen == [f"https://ok.dev/{i}" for i in range(10)]  # 11th+ valid not fetched
    assert set(pages) == {f"https://ok.dev/{i}" for i in range(10)}
    assert set(missing) == {"ftp://bad", "https://ok.dev/10", "https://ok.dev/11"}


from rotation import CACHE_MAX_ENTRIES  # noqa: E402


@pytest.mark.asyncio
async def test_cache_capped_at_max_entries(clock):
    r = Router({"tavily": ["tk"]}, clock=clock, cache_ttl=600)
    c = mock_client(handler_by_host({"tavily": ok_tavily}))
    # exceed the cap by a little; earliest-expiring evicted first
    for i in range(CACHE_MAX_ENTRIES + 5):
        await r.search(c, f"q{i}")
    assert len(r._cache) == CACHE_MAX_ENTRIES


@pytest.mark.asyncio
async def test_save_debounced_within_interval(clock, tmp_path):
    state = tmp_path / "state.json"
    r = Router({"tavily": ["tk"]}, clock=clock, state_file=str(state), cache_ttl=0)
    c = mock_client(handler_by_host({"tavily": ok_tavily}))
    await r.search(c, "one")  # first save goes through
    assert state.exists()
    first = state.read_text()
    await r.search(c, "two")  # within SAVE_MIN_INTERVAL: debounced, no rewrite
    assert state.read_text() == first
    clock.advance(11)
    await r.search(c, "three")  # interval passed: saved again
    assert state.read_text() != first
