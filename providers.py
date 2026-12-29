"""Provider adapters: one async call per provider, error classification.

Kinds: auth | forbidden | ooc (out of credits) | ratelimit | client | server.
Unified search result: {title, url, snippet, published_date, provider}.
"""

import datetime as _dt
import email.utils
import math

import httpx

SNIPPET_MAX = 1000


def _json_dict(resp: httpx.Response) -> dict:
    """Parse a JSON object; malformed/non-object body = upstream server error."""
    try:
        data = resp.json()
    except (ValueError, httpx.DecodingError) as e:
        raise ProviderError("server", "malformed JSON response") from e
    if not isinstance(data, dict):
        raise ProviderError("server", "malformed JSON response")
    return data


def _rows(data: dict, key: str = "results") -> list:
    rows = data.get(key) or []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


class ProviderError(Exception):
    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.retry_after = retry_after


def _snippet(text: object) -> str:
    return (text if isinstance(text, str) else "").strip()[:SNIPPET_MAX]


def _str_or_none(v: object) -> str | None:
    return v if isinstance(v, str) else None


def _safe_text(resp: httpx.Response) -> str:
    """Body text for classification; undecodable bodies classify as empty."""
    try:
        return resp.text
    except (httpx.DecodingError, ValueError):
        return ""


def _retry_after(resp: httpx.Response, *header_names: str) -> float | None:
    for name in header_names:
        val = resp.headers.get(name)
        if not val:
            continue
        # Numeric delta-seconds first (take first value if comma-joined).
        first = val.split(",")[0].strip()
        try:
            v = float(first)
            if math.isfinite(v):
                return v
            continue
        except ValueError:
            pass
        # HTTP-date form (RFC 9110 IMF-fixdate "Wed, 21 Oct 2026 07:28:00 GMT",
        # plus obsolete RFC 850 / asctime): parse the FULL value — it contains
        # a comma after the weekday, so the split above must not apply here.
        try:
            dt = email.utils.parsedate_to_datetime(val.strip())
        except (TypeError, ValueError):
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_dt.UTC)
        return max(0.0, (dt - _dt.datetime.now(_dt.UTC)).total_seconds())
    return None


def _raise_for_status(resp: httpx.Response, *, ooc_statuses=(), ooc_codes=(),
                      ratelimit_headers=("Retry-After",)):
    s = resp.status_code
    if 200 <= s < 300:
        return
    # Never echo upstream bodies (or any key material) back to callers/logs.
    # Status + short code only; classification uses the body internally.
    low = _safe_text(resp).lower()
    kind = "server"
    code = ""
    if s in ooc_statuses or any(c.lower() in low for c in ooc_codes):
        kind = "ooc"
        code = next((c for c in ooc_codes if c.lower() in low), "")
    elif s == 429:
        kind = "ratelimit"
    elif s == 401:
        kind = "auth"
    elif s == 403:
        # Often a transient WAF/IP block, not a dead key: short (24h) cooldown
        # in the router, unlike auth. See rotation.FORBIDDEN_COOLDOWN.
        kind = "forbidden"
    elif 400 <= s < 500:
        kind = "client"
    retry = _retry_after(resp, *ratelimit_headers) if kind == "ratelimit" else None
    label = f"HTTP {s}" + (f" {code}" if code else "")
    raise ProviderError(kind, label, retry)


async def _request(client: httpx.AsyncClient, method: str, url: str, **kw) -> httpx.Response:
    try:
        return await client.request(method, url, **kw)
    except httpx.RequestError as e:
        # RequestError covers timeouts, network, protocol and decoding
        # failures alike: all are upstream "server" faults, never fatal.
        raise ProviderError("server", f"{type(e).__name__}: {e}") from e


# ---------------------------------------------------------------- Tavily

async def tavily_search(client: httpx.AsyncClient, key: str, query: str, *,
                        max_results: int = 5, topic: str = "general",
                        time_range: str | None = None) -> list[dict]:
    body = {
        "query": query,
        "max_results": max_results,
        "search_depth": "basic",  # 1 credit/call; advanced costs 2-5
        "topic": topic if topic in ("general", "news", "finance") else "general",
        "include_answer": False,
        "include_raw_content": False,
    }
    if time_range:
        body["time_range"] = time_range
    resp = await _request(client, "POST", "https://api.tavily.com/search",
                          headers={"Authorization": f"Bearer {key}",
                                   "Content-Type": "application/json"},
                          json=body)
    _raise_for_status(resp, ooc_statuses=(432, 433))
    out = []
    for r in _rows(_json_dict(resp)):
        out.append({
            "title": _str_or_none(r.get("title")),
            "url": _str_or_none(r.get("url")),
            "snippet": _snippet(r.get("content")),
            "published_date": _str_or_none(r.get("published_date")),
            "provider": "tavily",
        })
    return out


async def tavily_extract(client: httpx.AsyncClient, key: str, urls) -> dict[str, str]:
    resp = await _request(client, "POST", "https://api.tavily.com/extract",
                          headers={"Authorization": f"Bearer {key}",
                                   "Content-Type": "application/json"},
                          json={"urls": list(urls)})
    _raise_for_status(resp, ooc_statuses=(432, 433))
    data = _json_dict(resp)
    failed = {u for f in _rows(data, "failed_results")
              if isinstance((u := f.get("url")), str)}
    return {r["url"]: (r.get("raw_content") or "") for r in _rows(data)
            if isinstance(r.get("url"), str) and r["url"] not in failed}


# ------------------------------------------------------------------- Exa

def _exa_window(time_range: str | None) -> dict[str, str]:
    days = {"day": 1, "week": 7, "month": 30, "year": 365}.get(time_range or "")
    if not days:
        return {}
    today = _dt.date.today()
    return {
        "startPublishedDate": (today - _dt.timedelta(days=days)).isoformat(),
        "endPublishedDate": today.isoformat(),
    }


# Exa `category`: only `news` maps cleanly from our topic vocabulary;
# `general`/`finance` have no direct Exa equivalent, so omit (all categories).
_EXA_CATEGORY = {"news": "news"}


async def exa_search(client: httpx.AsyncClient, key: str, query: str, *,
                     max_results: int = 5, topic: str = "general",
                     time_range: str | None = None) -> list[dict]:
    body = {
        "query": query,
        "numResults": max_results,
        "type": "auto",
        "contents": {"highlights": True},
        **_exa_window(time_range),
    }
    if (cat := _EXA_CATEGORY.get(topic)):
        body["category"] = cat
    resp = await _request(client, "POST", "https://api.exa.ai/search",
                          headers={"x-api-key": key, "Content-Type": "application/json"},
                          json=body)
    _raise_for_status(resp, ooc_statuses=(402,),
                      ooc_codes=("NO_MORE_CREDITS", "API_KEY_BUDGET_EXCEEDED",
                                 "TEAM_BUDGET_EXCEEDED", "X402_PAYMENT_REQUIRED",
                                 "PAYMENT_REQUIRED", "INSUFFICIENT_CREDITS"))
    out = []
    for r in _rows(_json_dict(resp)):
        hl = r.get("highlights")
        snippet = hl[0] if isinstance(hl, list) and hl else r.get("text")
        out.append({
            "title": _str_or_none(r.get("title")),
            "url": _str_or_none(r.get("url")),
            "snippet": _snippet(snippet),
            "published_date": _str_or_none(r.get("publishedDate")),
            "provider": "exa",
        })
    return out


async def exa_extract(client: httpx.AsyncClient, key: str, urls) -> dict[str, str]:
    resp = await _request(client, "POST", "https://api.exa.ai/contents",
                          headers={"x-api-key": key, "Content-Type": "application/json"},
                          json={"urls": list(urls), "text": True})
    _raise_for_status(resp, ooc_statuses=(402,),
                      ooc_codes=("NO_MORE_CREDITS", "API_KEY_BUDGET_EXCEEDED",
                                 "TEAM_BUDGET_EXCEEDED", "PAYMENT_REQUIRED"))
    return {r["url"]: (r.get("text") or "") for r in _rows(_json_dict(resp))
            if isinstance(r.get("url"), str)}


# ----------------------------------------------------------------- Brave

_FRESHNESS = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}


async def brave_search(client: httpx.AsyncClient, key: str, query: str, *,
                       max_results: int = 5, topic: str = "general",
                       time_range: str | None = None) -> list[dict]:
    is_news = topic == "news"
    url = ("https://api.search.brave.com/res/v1/news/search" if is_news
           else "https://api.search.brave.com/res/v1/web/search")
    params = {"q": query, "count": min(max_results, 50 if is_news else 20)}
    if time_range in _FRESHNESS:
        params["freshness"] = _FRESHNESS[time_range]
    resp = await _request(client, "GET", url,
                          headers={"X-Subscription-Token": key, "Accept": "application/json"},
                          params=params)
    if resp.status_code == 429 and "QUOTA_LIMITED" in _safe_text(resp):
        raise ProviderError("ooc", "HTTP 429 QUOTA_LIMITED")
    _raise_for_status(resp, ooc_statuses=(402,),
                      ooc_codes=("CREDIT_EXHAUSTED", "USAGE_LIMIT_EXCEEDED"),
                      ratelimit_headers=("Retry-After", "X-RateLimit-Reset"))
    data = _json_dict(resp)
    rows = _rows(data)
    if not is_news:
        web = data.get("web")
        rows = _rows(web) if isinstance(web, dict) else []
    out = []
    for r in rows:
        desc = r.get("description") if isinstance(r.get("description"), str) else ""
        extra_raw = r.get("extra_snippets")
        extra = (" ".join(s for s in extra_raw if isinstance(s, str))
                 if isinstance(extra_raw, list) else "")
        out.append({
            "title": _str_or_none(r.get("title")),
            "url": _str_or_none(r.get("url")),
            "snippet": _snippet(f"{desc} {extra}".strip()),
            "published_date": _str_or_none(r.get("page_age") or r.get("age")),
            "provider": "brave",
        })
    return out


SEARCH_FUNCS = {"tavily": tavily_search, "exa": exa_search, "brave": brave_search}
EXTRACT_FUNCS = {"tavily": tavily_extract, "exa": exa_extract}  # Brave has no extract API
