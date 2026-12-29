# zetolyne

Round-robin search gateway for AI agents. Rotates across Tavily, Exa and
Brave (one key each), skipping rate-limited or exhausted providers.

`POST /mcp` (tools: `web_search`, `web_fetch`, `search_status`) ·
`POST /v1/search` · `POST /external-search` (Open WebUI) · `GET /healthz`.

> ⚠️ **No authentication — trusted network only.** zetolyne binds
> `0.0.0.0:8080` with no auth and no rate limiting; anyone who can reach the
> port can spend your provider credits. Never expose it to the internet —
> see [`SECURITY.md`](SECURITY.md).

## Run

Keys via podman secrets (never `-e` on the command line):

```bash
podman secret create zetolyne_tavily_api_key - <<< "$TAVILY_API_KEY"
podman secret create zetolyne_exa_api_key    - <<< "$EXA_API_KEY"
podman secret create zetolyne_brave_api_key  - <<< "$BRAVE_API_KEY"
```

Temporary (foreground):

```bash
podman run --rm -p 8080:8080 -v zetolyne-data:/data \
  --secret zetolyne_tavily_api_key,type=env,target=TAVILY_API_KEY \
  --secret zetolyne_exa_api_key,type=env,target=EXA_API_KEY \
  --secret zetolyne_brave_api_key,type=env,target=BRAVE_API_KEY \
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
| `TAVILY_API_KEY` | — | Tavily key (exactly one; multiple keys per provider are rejected at startup) |
| `EXA_API_KEY` | — | Exa key (exactly one) |
| `BRAVE_API_KEY` | — | Brave key (exactly one) |
| `SEARCH_PROVIDERS` | `tavily,brave,exa` | Provider rotation order; keyless providers skipped; unknown names fail fast at startup |
| `HOST` | `0.0.0.0` | Listen address |
| `PORT` | `8080` | Listen port |
| `CACHE_TTL_SECONDS` | `600` | Result cache TTL in seconds (≤0 disables; negative is clamped to 0) |
| `STATE_FILE` | `/data/state.json` | Persisted cooldowns/counters (fingerprints only, no keys) |

Invalid `PORT`/`CACHE_TTL_SECONDS` values fail fast at startup with a clear
error. `GET /health` is an alias of `/healthz`.

## License

Licensed under the Mozilla Public License 2.0 — see [LICENSE](LICENSE).

Vibecoded with love.
