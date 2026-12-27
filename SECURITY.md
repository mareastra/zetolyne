# Security policy

## ⚠️ No authentication — trusted network only

zetolyne has **no authentication or authorization**, binds `0.0.0.0:8080` by
default, and disables MCP DNS-rebinding protection by design
(`TransportSecuritySettings(enable_dns_rebinding_protection=False)` in
`main.py`). Anyone who can reach the port can issue searches/fetches on your
paid Tavily/Exa/Brave keys and exhaust credits.

**Never expose zetolyne directly to the internet.** Run it only on a trusted
LAN, tailnet, or mesh/VPN, and front it with your own auth/reverse proxy if
you must cross trust boundaries.

Other hardening already in place:

- Provider keys arrive via environment/podman secrets only — never CLI flags,
  never persisted (state file holds sha256 fingerprints only, mode `0600`).
- Upstream HTTP is HTTPS-only with redirects disabled; upstream error bodies
  are never echoed to callers or logs.
- `/v1/search` validates the request body; `/external-search` always returns
  `[]` on error (no internals leaked).

## Reporting a vulnerability

Open a private security advisory on GitHub, or email the maintainer. Please
include affected version/commit, reproduction steps, and impact. Do not open a
public issue for undisclosed vulnerabilities.

Supported: latest `main` only (pre-1.0).
