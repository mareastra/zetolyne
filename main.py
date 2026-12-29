"""zetolyne: round-robin search gateway (Tavily / Exa / Brave).

One process, one port: MCP Streamable HTTP (/mcp), REST /v1/search,
OpenWebUI external-search (/external-search), /healthz.
No auth — deploy only on a trusted network.

Env:
  TAVILY_API_KEY / EXA_API_KEY / BRAVE_API_KEY   one key per provider (strict)
  SEARCH_PROVIDERS   order, default: tavily,brave,exa (keyless ones skipped;
                     startup fails if none of them has a key)
  PORT (8080), HOST (0.0.0.0), CACHE_TTL_SECONDS (600), STATE_FILE (/data/state.json)
"""

import atexit
import json
import os

import httpx
import uvicorn
from mcp.server import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from providers import EXTRACT_FUNCS, ProviderError
from rotation import Router, SearchAllFailed, parse_key


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        raise SystemExit(f"zetolyne: {name} must be an integer, got {raw!r}") from None


HOST = os.environ.get("HOST", "0.0.0.0")
PORT = _env_int("PORT", 8080)
if not (1 <= PORT <= 65535):
    raise SystemExit(f"zetolyne: PORT out of range: {PORT}")

_provider_keys = {
    "tavily": parse_key(os.environ.get("TAVILY_API_KEY")),
    "exa": parse_key(os.environ.get("EXA_API_KEY")),
    "brave": parse_key(os.environ.get("BRAVE_API_KEY")),
}
_order_raw = [
    p.strip().lower()
    for p in os.environ.get("SEARCH_PROVIDERS", "tavily,brave,exa").split(",")
    if p.strip()
]
_KNOWN = ("tavily", "exa", "brave")
_unknown = [p for p in _order_raw if p not in _KNOWN]
if _unknown:
    raise SystemExit(
        f"zetolyne: unknown SEARCH_PROVIDERS entries {_unknown}; "
        f"known: {', '.join(_KNOWN)}"
    )
_order = list(dict.fromkeys(_order_raw))

router = Router(
    _provider_keys,
    order=_order or None,
    cache_ttl=max(0, _env_int("CACHE_TTL_SECONDS", 600)),
    state_file=os.environ.get("STATE_FILE", "/data/state.json"),
)
# follow_redirects off: never let a provider redirect us (with credentials) elsewhere.
http_client = httpx.AsyncClient(timeout=20.0, follow_redirects=False)

# Fail fast: a keyless zetolyne can never succeed; don't pretend to be healthy.
if not router.order:
    raise SystemExit(
        "zetolyne: no provider keys configured "
        "(set TAVILY_API_KEY, EXA_API_KEY and/or BRAVE_API_KEY)"
    )
_ = atexit.register(router._save_now)  # flush debounced state on graceful exit

mcp = MCPServer("zetolyne")


MAX_BODY_BYTES = 64 * 1024
MAX_QUERY_CHARS = 4096
# Router.fetch already caps extraction at 10 valid URLs of <=4096 chars each
# (softly, reporting extras in `missing`); the MCP fetch cap mirrors that
# hard instead of sending an unbounded list to paid extract providers.
MAX_FETCH_URLS = 10
MAX_URL_CHARS = 4096


def _norm_topic(t: str) -> str:
    return t if t in ("general", "news", "finance") else "general"


def _norm_time_range(tr: str | None) -> str | None:
    return tr if tr in ("day", "week", "month", "year") else None


def _clamp_count(n: object, default: int = 5) -> int:
    if isinstance(n, bool):  # True/False are ints in Python; never counts
        return default
    try:
        return max(1, min(20, int(n)))
    except (TypeError, ValueError, OverflowError):
        # OverflowError: int(float("inf")) (JSON 1e999) must not 500 the request
        return default


async def do_search(
    query: str, max_results: int = 5, topic: str = "general", time_range: str | None = None
):
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query is required")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError("query too long")
    return await router.search(http_client, query, max_results=_clamp_count(max_results),
                               topic=_norm_topic(topic), time_range=_norm_time_range(time_range))


async def do_fetch(urls):
    if not isinstance(urls, list) or not urls:
        raise ValueError("urls are required")
    if len(urls) > MAX_FETCH_URLS:
        raise ValueError("too many urls")
    for u in urls:
        if not isinstance(u, str) or not u.strip():
            raise ValueError("url is required")
        if len(u) > MAX_URL_CHARS:
            raise ValueError("url too long")
    return await router.fetch(http_client, urls, extract_funcs=EXTRACT_FUNCS)


# ------------------------------------------------------------------- tools

@mcp.tool()
async def web_search(query: str, max_results: int = 5, topic: str = "general",
                     time_range: str | None = None) -> dict:
    """Search the web. Round-robins across configured providers (Tavily/Exa/Brave),
    skipping keys that are rate-limited or out of credits."""
    try:
        results, meta = await do_search(query, max_results, topic, time_range)
    except ValueError as e:
        return {"error": str(e)}
    except SearchAllFailed as e:
        return {"error": "all providers failed", "attempts": e.attempts}
    except ProviderError as e:
        return {"error": f"{e.kind}: {e.message}"}
    return {"results": results, "cached": meta["cached"], "attempts": meta["attempts"]}


@mcp.tool()
async def web_fetch(urls: list[str]) -> dict:
    """Fetch and extract page text for up to 10 URLs (Tavily, then Exa)."""
    try:
        pages, missing, attempts = await do_fetch(urls)
    except ValueError as e:
        return {"error": str(e)}
    return {"pages": pages, "missing": missing, "attempts": attempts}


@mcp.tool()
def search_status() -> dict:
    """Provider/key health: cooldowns, counters, cache. Keys shown as sha256 fingerprints only."""
    return router.status()


# ------------------------------------------------------------------ routes

# One handler, two paths: /healthz (documented) + /health (back-compat).
@mcp.custom_route("/healthz", methods=["GET"])
@mcp.custom_route("/health", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"ok": True})


async def _json_body(request: Request) -> dict | None:
    # Stream the body with a hard byte cap (chunked requests carry no
    # Content-Length, so a header check alone would be bypassable).
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    try:
        body = json.loads(b"".join(chunks))
    except Exception:
        return None
    return body if isinstance(body, dict) else None


@mcp.custom_route("/v1/search", methods=["POST"])
async def v1_search(request: Request) -> JSONResponse:
    body = await _json_body(request)
    if body is None or not isinstance(body.get("query"), str) or not body.get("query"):
        return JSONResponse({"error": "query is required"}, status_code=400)
    if len(body["query"]) > MAX_QUERY_CHARS:
        return JSONResponse({"error": "query too long"}, status_code=400)
    try:
        results, meta = await do_search(body["query"], body.get("max_results", 5),
                                        body.get("topic", "general"), body.get("time_range"))
    except ValueError as e:
        # Reachable only for inputs the pre-checks above miss (e.g. whitespace
        # query); keep the REST 400 shape instead of a 500.
        return JSONResponse({"error": str(e)}, status_code=400)
    except SearchAllFailed as e:
        return JSONResponse(
            {"error": "all providers failed", "attempts": e.attempts}, status_code=502
        )
    except ProviderError as e:
        return JSONResponse({"error": f"{e.kind}: {e.message}"}, status_code=502)
    return JSONResponse(
        {"results": results, "cached": meta["cached"], "attempts": meta["attempts"]}
    )


@mcp.custom_route("/external-search", methods=["POST"])
async def external_search(request: Request) -> JSONResponse:
    """Open WebUI external engine contract. Always 200 with an array; [] on any error."""
    try:
        body = await _json_body(request)
        if body is None:
            return JSONResponse([])
        q = str(body.get("query") or "")
        if len(q) > MAX_QUERY_CHARS:
            return JSONResponse([])
        results, _ = await do_search(q, body.get("count", 5))
        return JSONResponse([
            {"link": r["url"], "title": r.get("title"), "snippet": r.get("snippet")}
            for r in results if r.get("url")
        ])
    except Exception:
        return JSONResponse([])


def build_app():
    # DNS-rebinding protection off: this service is mesh-only by design and is
    # reached by IP/hostname from multiple peers; turn back on if ever exposed.
    ts = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    return mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True,
                                   stateless_http=True, transport_security=ts)


if __name__ == "__main__":
    # access_log off: request URLs/bodies must never carry credentials to logs.
    uvicorn.run(build_app(), host=HOST, port=PORT, log_level="info", access_log=False)
