import httpx
import pytest

from conftest import mock_client
from providers import ProviderError, brave_search, exa_search, tavily_search


def make(resp):
    return lambda req: resp


@pytest.mark.asyncio
async def test_tavily_normalize():
    payload = {"results": [{"title": "T", "url": "https://x.dev/a", "content": "snip",
                            "published_date": "2026-01-01"}]}
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await tavily_search(client, "k", "q", max_results=3)
    assert out == [{"title": "T", "url": "https://x.dev/a", "snippet": "snip",
                    "published_date": "2026-01-01", "provider": "tavily"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,kind", [(432, "ooc"), (433, "ooc"), (429, "ratelimit"),
                                          (401, "auth"), (400, "client"), (500, "server")])
async def test_tavily_classify(status, kind):
    client = mock_client(make(httpx.Response(status, json={})))
    with pytest.raises(ProviderError) as ei:
        await tavily_search(client, "k", "q")
    assert ei.value.kind == kind


@pytest.mark.asyncio
async def test_exa_normalize_and_ooc():
    payload = {"results": [{"title": "E", "url": "https://x.dev/b", "publishedDate": "2026-02-01",
                            "highlights": ["hl"] }]}
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await exa_search(client, "k", "q")
    assert out[0]["snippet"] == "hl" and out[0]["published_date"] == "2026-02-01"

    client = mock_client(make(httpx.Response(402, json={"error": "NO_MORE_CREDITS"})))
    with pytest.raises(ProviderError) as ei:
        await exa_search(client, "k", "q")
    assert ei.value.kind == "ooc"


@pytest.mark.asyncio
async def test_malformed_json_is_server_error():
    # Non-JSON / non-object 200 bodies must classify as `server` so the
    # router falls through to the next provider instead of crashing.
    for resp in [httpx.Response(200, text="<html>nope</html>"),
                 httpx.Response(200, json=["a", "list"]),
                 httpx.Response(200, json="just a string")]:
        client = mock_client(make(resp))
        with pytest.raises(ProviderError) as ei:
            await tavily_search(client, "k", "q")
        assert ei.value.kind == "server"


@pytest.mark.asyncio
async def test_exa_news_category_mapped():
    seen = {}

    def h(req):
        import json as _j
        seen.update(_j.loads(req.content))
        return httpx.Response(200, json={"results": []})

    client = mock_client(h)
    await exa_search(client, "k", "q", topic="news")
    assert seen.get("category") == "news"
    seen.clear()
    await exa_search(client, "k", "q", topic="finance")
    assert "category" not in seen  # no Exa equivalent: omitted, all categories


@pytest.mark.asyncio
async def test_brave_web_and_quota():
    payload = {"web": {"results": [{"title": "B", "url": "https://x.dev/c",
                                     "description": "d", "age": "2 days ago"}]}}
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await brave_search(client, "k", "q")
    assert out[0]["snippet"] == "d" and out[0]["published_date"] == "2 days ago"

    client = mock_client(make(httpx.Response(429, text="QUOTA_LIMITED")))
    with pytest.raises(ProviderError) as ei:
        await brave_search(client, "k", "q")
    assert ei.value.kind == "ooc"

    client = mock_client(make(httpx.Response(429, text="RATE_LIMITED",
                                             headers={"X-RateLimit-Reset": "120"})))
    with pytest.raises(ProviderError) as ei:
        await brave_search(client, "k", "q")
    assert ei.value.kind == "ratelimit" and ei.value.retry_after == 120.0
