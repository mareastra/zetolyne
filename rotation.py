"""Round-robin router: provider cursor, key cursor, cooldowns, counters, cache.

State persists to a JSON file (cooldowns + counters only; keys themselves are
never written — only a sha256-prefix fingerprint). Missing/corrupt state = fresh.
"""

import asyncio
import hashlib
import json
import math
import os
import tempfile
import threading
import time
import urllib.parse

from providers import ProviderError

OOC_COOLDOWN = 24 * 3600
FORBIDDEN_COOLDOWN = 24 * 3600  # 403: usually transient WAF/IP block, not a dead key
AUTH_COOLDOWN = 30 * 24 * 3600  # ~permanent; clearing needs state reset or cooldown expiry
RATELIMIT_BASE = 60.0
RATELIMIT_CAP = 3600.0
CACHE_MAX_ENTRIES = 1000
SAVE_MIN_INTERVAL = 10.0  # debounce: persist state at most this often (seconds)


def fingerprint(provider: str, key: str) -> str:
    """Stable id for a key without storing key material: sha256 prefix."""
    return f"{provider}:{hashlib.sha256(key.encode()).hexdigest()[:12]}"


def parse_key(raw: str | None) -> list[str]:
    """Parse the single API key for one provider from an env value.

    Returns [] when unset/blank, [key] for a normal value. Comma/newline-
    separated multiples are returned whole so Router can reject >1 strictly
    (one key per provider is the supported deployment)."""
    if not raw:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for k in raw.replace("\n", ",").split(","):
        k = k.strip()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


class KeyState:
    __slots__ = ("disabled_until", "consec_429", "total", "success", "last_error", "last_used")

    def __init__(self):
        self.disabled_until = 0.0
        self.consec_429 = 0
        self.total = 0
        self.success = 0
        self.last_error = None
        self.last_used = None

    def to_dict(self):
        return {
            "disabled_until": self.disabled_until,
            "consec_429": self.consec_429,
            "total": self.total,
            "success": self.success,
            "last_error": self.last_error,
            "last_used": self.last_used,
        }

    @classmethod
    def from_dict(cls, d):
        ks = cls()
        if not isinstance(d, dict):
            return ks

        def _num(key, cast, default=0):
            try:
                v = cast(d.get(key) or default)
            except (TypeError, ValueError):
                return default
            return v if not isinstance(v, float) or math.isfinite(v) else default

        ks.disabled_until = _num("disabled_until", float)
        ks.consec_429 = _num("consec_429", int)
        ks.total = _num("total", int)
        ks.success = _num("success", int)
        ks.last_error = d.get("last_error") if isinstance(d.get("last_error"), str) else None
        lu = d.get("last_used")
        ks.last_used = lu if isinstance(lu, (int, float)) and math.isfinite(lu) else None
        return ks


class SearchAllFailed(Exception):
    def __init__(self, attempts):
        msg = "; ".join(f"{a['provider']}: {a['error']}" for a in attempts)
        super().__init__(msg or "no providers available")
        self.attempts = attempts


class Router:
    def __init__(self, providers_keys: dict[str, list[str]], *, order=None,
                 cache_ttl=600, state_file=None, clock=time.time):
        self.clock = clock
        # One key per provider, strictly: extras are a misconfiguration
        # (and look like credit-pool abuse), so fail fast rather than pool them.
        multi = {p: len(ks) for p, ks in providers_keys.items() if len(ks) > 1}
        if multi:
            raise ValueError(
                f"zetolyne: at most one API key per provider supported; got {multi}"
            )
        self.order = [p for p in (order or list(providers_keys)) if providers_keys.get(p)]
        self.keys: dict[str, list[str]] = {p: providers_keys[p] for p in self.order}
        self.key_cursor = {p: 0 for p in self.order}
        self.provider_cursor = 0
        self.cache_ttl = cache_ttl
        self.state_file = state_file
        self._cache: dict[str, tuple[float, list]] = {}
        self._save_lock = threading.Lock()
        self._last_save: float | None = None  # clock() of last successful save
        # (provider, key_index) -> KeyState, keyed also by fingerprint on disk
        self.states: dict[tuple[str, int], KeyState] = {}
        for p in self.order:
            for i in range(len(self.keys[p])):
                self.states[(p, i)] = KeyState()
        self._load()

    # ------------------------------------------------------------ state io
    def _load(self) -> None:
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            by_fp = data.get("keys") or {}
            if not isinstance(by_fp, dict):
                return
            for p in self.order:
                for i, key in enumerate(self.keys[p]):
                    saved = by_fp.get(fingerprint(p, key))
                    if saved:
                        self.states[(p, i)] = KeyState.from_dict(saved)
        except Exception:
            return  # corrupt/wrong-shape state = fresh

    def _save(self) -> None:
        if not self.state_file:
            return
        with self._save_lock:
            data = {"keys": {}}
            for p in self.order:
                for i, key in enumerate(self.keys[p]):
                    data["keys"][fingerprint(p, key)] = self.states[(p, i)].to_dict()
            directory = os.path.dirname(self.state_file) or "."
            tmp = None
            try:
                os.makedirs(directory, exist_ok=True)
                fd, tmp = tempfile.mkstemp(dir=directory, prefix=".state-", suffix=".tmp")
                try:
                    os.fchmod(fd, 0o600)  # mkstemp file is fresh/private: no symlink TOCTOU
                    with os.fdopen(fd, "w") as f:
                        json.dump(data, f)
                    os.replace(tmp, self.state_file)
                    tmp = None
                except BaseException:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
            except OSError:
                pass  # state is best-effort; never crash a search over it
            finally:
                if tmp is not None:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
            self._last_save = self.clock()  # debounce stamp (even on failure: no retry storm)

    async def _save_async(self) -> None:
            """Debounced save without blocking the event loop on disk I/O."""
            if self._last_save is not None and self.clock() - self._last_save < SAVE_MIN_INTERVAL:
                return
            await asyncio.to_thread(self._save)  # _save re-checks nothing; stamp set inside

    def _save_now(self) -> None:
            """Unconditional save (shutdown / tests)."""
            self._save()

    # ------------------------------------------------------------- helpers
    def _ordered_providers(self) -> list[str]:
        if not self.order:
            return []
        start = self.provider_cursor % len(self.order)
        self.provider_cursor = (self.provider_cursor + 1) % len(self.order)
        return self.order[start:] + self.order[:start]

    def _available_keys(self, provider: str) -> list[int]:
        now = self.clock()
        return [i for i in range(len(self.keys[provider]))
                if self.states[(provider, i)].disabled_until <= now]

    def _next_key(self, provider: str, available: list[int]) -> int:
        cur = self.key_cursor[provider] % len(available)
        idx = available[cur]
        self.key_cursor[provider] = cur + 1
        return idx

    def _record(self, provider: str, idx: int, kind: str | None = None,
                retry_after: float | None = None) -> None:
        st = self.states[(provider, idx)]
        st.total += 1
        st.last_used = self.clock()
        if kind is None:
            st.success += 1
            st.consec_429 = 0
            st.last_error = None
            return
        st.last_error = kind
        if kind == "auth":
            st.disabled_until = self.clock() + AUTH_COOLDOWN
        elif kind == "forbidden":
            st.disabled_until = self.clock() + FORBIDDEN_COOLDOWN
        elif kind == "ooc":
            st.disabled_until = self.clock() + OOC_COOLDOWN
        elif kind == "ratelimit":
            st.consec_429 += 1
            if retry_after and math.isfinite(retry_after) and retry_after > 0:
                delay = min(retry_after, RATELIMIT_CAP)
            else:
                delay = min(RATELIMIT_BASE * (2 ** (st.consec_429 - 1)), RATELIMIT_CAP)
            st.disabled_until = self.clock() + delay
        # client/server: no punishment

    def status(self) -> dict:
        now = self.clock()
        return {
            "cache_entries": len(self._cache),
            "providers": {
                p: {
                    "keys": [
                        {
                            "fingerprint": fingerprint(p, self.keys[p][i]),
                            "cooldown_until": (
                                self.states[(p, i)].disabled_until
                                if self.states[(p, i)].disabled_until > now else None
                            ),
                            "total": self.states[(p, i)].total,
                            "success": self.states[(p, i)].success,
                            "last_error": self.states[(p, i)].last_error,
                            "last_used": self.states[(p, i)].last_used,
                        }
                        for i in range(len(self.keys[p]))
                    ],
                }
                for p in self.order
            },
        }

    # -------------------------------------------------------------- search
    async def search(self, client, query: str, *, max_results: int = 5,
                     topic: str = "general", time_range: str | None = None):
        cache_key = json.dumps([query, max_results, topic, time_range], sort_keys=True)
        now = self.clock()
        hit = self._cache.get(cache_key)
        if hit and self.cache_ttl > 0 and hit[0] > now:
            return hit[1], {"cached": True, "attempts": []}

        from providers import SEARCH_FUNCS
        attempts = []
        for provider in self._ordered_providers():
            func = SEARCH_FUNCS.get(provider)
            if not func:
                continue
            available = self._available_keys(provider)
            if not available:
                attempts.append({"provider": provider, "error": "all keys cooling down / disabled"})
                continue
            # Try the provider's single key at most once.
            for _ in range(len(available)):
                idx = self._next_key(provider, available)
                key = self.keys[provider][idx]
                try:
                    results = await func(client, key, query, max_results=max_results,
                                         topic=topic, time_range=time_range)
                except ProviderError as e:
                    self._record(provider, idx, e.kind, e.retry_after)
                    attempts.append({"provider": provider, "error": f"{e.kind}: {e.message}"})
                    # Every kind (incl. client 400s, whose trigger may be
                    # provider-specific parameter mapping) falls through to
                    # the next provider; surfaced only if all providers fail.
                    break
                self._record(provider, idx)
                await self._save_async()
                if self.cache_ttl > 0:
                    now2 = self.clock()
                    for k in [k for k, (exp, _) in self._cache.items() if exp <= now2]:
                        del self._cache[k]
                    self._cache[cache_key] = (now2 + self.cache_ttl, results)
                    # Hard cap: evict earliest-expiring entries first.
                    while len(self._cache) > CACHE_MAX_ENTRIES:
                        oldest = min(self._cache, key=lambda k: self._cache[k][0])
                        del self._cache[oldest]
                return results, {"cached": False, "attempts": attempts}
            # provider exhausted for this request -> next provider
        await self._save_async()
        raise SearchAllFailed(attempts)

    async def fetch(self, client, urls, *, extract_funcs):
        """Fetch/extract pages via extract providers in rotation order.

        `urls` may exceed 10 entries: the first 10 valid http(s) URLs are
        fetched and the rest reported in `missing`. Success is recorded only
        when the provider actually returns pages. Returns (pages, missing,
        attempts)."""
        def _ok(u):
            if not isinstance(u, str):
                return False
            try:
                p = urllib.parse.urlsplit(u)
            except ValueError:
                return False
            return p.scheme in ("http", "https") and bool(p.netloc) and len(u) <= 4096

        out: dict[str, str] = {}
        attempts: list[dict] = []
        valid = [u for u in urls if _ok(u)]
        remaining = valid[:10]
        dropped = valid[10:] + [u for u in urls if not _ok(u)]
        for provider in self._ordered_providers():
            if not remaining:
                break
            func = extract_funcs.get(provider)
            if not func:
                continue
            available = self._available_keys(provider)
            if not available:
                continue
            idx = self._next_key(provider, available)
            try:
                got = await func(client, self.keys[provider][idx], remaining)
            except ProviderError as e:
                self._record(provider, idx, e.kind, e.retry_after)
                attempts.append({"provider": provider, "error": f"{e.kind}: {e.message}"})
                continue
            if got:
                self._record(provider, idx)
                out.update(got)
                remaining = [u for u in remaining if u not in out]
            else:
                attempts.append({"provider": provider, "error": "empty response"})
        await self._save_async()
        return out, dropped + remaining, attempts
