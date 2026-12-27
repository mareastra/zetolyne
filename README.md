# zetolyne

Round-robin search gateway for AI agents. Pools Tavily, Exa and Brave keys,
rotates across providers, skips rate-limited or exhausted keys.

`POST /mcp` (tools: `web_search`, `web_fetch`, `search_status`) ·
`POST /v1/search` · `POST /external-search` (Open WebUI) · `GET /healthz`.

> ⚠️ **No authentication — trusted network only.** zetolyne binds
> `0.0.0.0:8080` with no auth and no rate limiting; anyone who can reach the
> port can spend your provider credits. Never expose it to the internet —
> see [`SECURITY.md`](SECURITY.md).

## Run

Keys via podman secrets (never `-e` on the command line):

```bash
podman secret create zetolyne_tavily_api_keys - <<< "$TAVILY_API_KEYS"
podman secret create zetolyne_exa_api_keys    - <<< "$EXA_API_KEYS"
podman secret create zetolyne_brave_api_keys  - <<< "$BRAVE_API_KEYS"
```

Temporary (foreground):

```bash
podman run --rm -p 8080:8080 -v zetolyne-data:/data \
  --secret zetolyne_tavily_api_keys,type=env,target=TAVILY_API_KEYS \
  --secret zetolyne_exa_api_keys,type=env,target=EXA_API_KEYS \
  --secret zetolyne_brave_api_keys,type=env,target=BRAVE_API_KEYS \
  ghcr.io/mareastra/zetolyne:latest
```

Permanent (quadlet; see `zetolyne.container.example`):

```bash
cp zetolyne.container.example ~/.config/containers/systemd/zetolyne.container
systemctl --user daemon-reload
systemctl --user enable --now zetolyne.service
```

## Environment

| Variable | Default | Purpose |
|---|---|---|
| `TAVILY_API_KEYS` | — | Tavily keys, comma-separated |
| `EXA_API_KEYS` | — | Exa keys, comma-separated |
| `BRAVE_API_KEYS` | — | Brave keys, comma-separated |
| `SEARCH_PROVIDERS` | `tavily,brave,exa` | Provider rotation order; keyless providers skipped; unknown names fail fast at startup |
| `HOST` | `0.0.0.0` | Listen address |
| `PORT` | `8080` | Listen port |
| `CACHE_TTL_SECONDS` | `600` | Result cache TTL in seconds (≤0 disables; negative is clamped to 0) |
| `STATE_FILE` | `/data/state.json` | Persisted cooldowns/counters (fingerprints only, no keys) |

Invalid `PORT`/`CACHE_TTL_SECONDS` values fail fast at startup with a clear
error. `GET /health` is an alias of `/healthz`.

MPL-2.0.

Vibecoded with love.
