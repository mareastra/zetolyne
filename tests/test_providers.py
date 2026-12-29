import httpx
import pytest
from conftest import mock_client

from providers import (
    ProviderError,
    _raise_for_status,
    brave_search,
    exa_extract,
    exa_search,
    tavily_extract,
    tavily_search,
)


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


@pytest.mark.asyncio
async def test_403_classifies_forbidden_not_auth():
    client = mock_client(make(httpx.Response(403, text="cloudflare challenge")))
    with pytest.raises(ProviderError) as ei:
        await tavily_search(client, "k", "q")
    assert ei.value.kind == "forbidden"


@pytest.mark.asyncio
async def test_undecodable_error_body_classifies_server():
    # resp.text can raise DecodingError on corrupt/truncated bodies;
    # _raise_for_status must still classify, not propagate.
    class BadText(httpx.Response):
        @property
        def text(self):
            raise httpx.DecodingError("bad gzip")

    with pytest.raises(ProviderError) as ei:
        _raise_for_status(BadText(500))
    assert ei.value.kind == "server"


@pytest.mark.asyncio
async def test_malformed_field_types_do_not_crash():
    # Exa: highlights of wrong type must not raise TypeError.
    payload = {"results": [{"title": "E", "url": "https://x.dev/b", "highlights": 123}]}
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await exa_search(client, "k", "q")
    assert out[0]["snippet"] == ""  # type-guarded, falls back to text (absent)
    # Brave: non-str extra_snippets entries / non-list values must not crash.
    payload = {"web": {"results": [{"title": "B", "url": "https://x.dev/c",
                                     "description": "d", "extra_snippets": [1, 2]}]}}
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await brave_search(client, "k", "q")
    assert out[0]["snippet"] == "d"


@pytest.mark.asyncio
async def test_retry_after_http_date_parsed():
    import datetime as _dt
    import email.utils as _eu

    from providers import _retry_after

    class R:
        def __init__(self, v):
            self.headers = {"Retry-After": v}

    future = _eu.format_datetime(_dt.datetime.now(_dt.UTC) + _dt.timedelta(seconds=120))
    v = _retry_after(R(future), "Retry-After")
    assert v is not None and 0 < v <= 120
    assert _retry_after(R("120"), "Retry-After") == 120.0
    assert _retry_after(R("not-a-date"), "Retry-After") is None


@pytest.mark.asyncio
async def test_tavily_extract_normalize_and_failed_exclusion():
    payload = {
        "results": [
            {"url": "https://x.dev/a", "raw_content": "page a"},
            {"url": "https://x.dev/b", "raw_content": "page b"},
            {"url": "https://x.dev/c", "raw_content": "page c"},
            {"url": "https://x.dev/d", "raw_content": None},
            {"url": 123, "raw_content": "ignored"},
        ],
        "failed_results": [{"url": "https://x.dev/c", "error": "timeout"}],
    }
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await tavily_extract(client, "k", ["https://x.dev/a", "https://x.dev/b",
                                             "https://x.dev/c", "https://x.dev/d"])
    # c also appears in results but is in failed_results -> excluded;
    # d has no raw_content -> ""; non-str url dropped.
    assert out == {"https://x.dev/a": "page a", "https://x.dev/b": "page b",
                   "https://x.dev/d": ""}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,kind", [(432, "ooc"), (433, "ooc"), (429, "ratelimit"),
                                         (401, "auth"), (403, "forbidden"),
                                         (400, "client"), (500, "server")])
async def test_tavily_extract_classify(status, kind):
    client = mock_client(make(httpx.Response(status, json={})))
    with pytest.raises(ProviderError) as ei:
        await tavily_extract(client, "k", ["https://x.dev/a"])
    assert ei.value.kind == kind


@pytest.mark.asyncio
async def test_exa_extract_normalize_and_missing():
    payload = {"results": [
        {"url": "https://x.dev/a", "text": "page a"},
        {"url": "https://x.dev/b", "text": None},
        {"url": "https://x.dev/c"},
        {"url": 123, "text": "ignored"},
        "not-a-dict",
    ]}
    client = mock_client(make(httpx.Response(200, json=payload)))
    out = await exa_extract(client, "k", ["https://x.dev/a", "https://x.dev/b",
                                          "https://x.dev/c", "https://x.dev/missing"])
    # null/missing text -> ""; non-str url and non-dict rows dropped;
    # a requested url absent from results gets no entry (Exa has no
    # failed_results list to consult).
    assert out == {"https://x.dev/a": "page a", "https://x.dev/b": "",
                   "https://x.dev/c": ""}
    assert "https://x.dev/missing" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize("status,text,kind", [(402, "", "ooc"), (429, "", "ratelimit"),
                                              (401, "", "auth"), (403, "", "forbidden"),
                                              (400, "PAYMENT_REQUIRED", "ooc"),
                                              (400, "", "client"), (500, "", "server")])
async def test_exa_extract_classify(status, text, kind):
    client = mock_client(make(httpx.Response(status, text=text)))
    with pytest.raises(ProviderError) as ei:
        await exa_extract(client, "k", ["https://x.dev/a"])
    assert ei.value.kind == kind


@pytest.mark.asyncio
@pytest.mark.parametrize("extract", [tavily_extract, exa_extract])
async def test_extract_malformed_json_is_server_error(extract):
    # Same _json_dict path as search: non-JSON / non-object 200 bodies
    # must classify as `server` so the router falls through.
    for resp in [httpx.Response(200, text="<html>nope</html>"),
                 httpx.Response(200, json=["a", "list"]),
                 httpx.Response(200, json="just a string")]:
        client = mock_client(make(resp))
        with pytest.raises(ProviderError) as ei:
            await extract(client, "k", ["https://x.dev/a"])
        assert ei.value.kind == "server"
