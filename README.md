# TRP2 Week 2 – Delivery harness

Status: **step 1 – the front door** (Factory contract v1). The factory (discovery, build, deploy)
and the Halden Trail refund desk come next.

## Run it

```bash
uv sync                      # installs starlette, uvicorn, pytest
cp .env.example .env         # fill in SIMHOURS_SECRET after registering
uv run pytest -q             # 11 end-to-end tests, no Sim Hours needed
uv run python -m frontdoor   # serves MCP on http://localhost:$PORT/mcp
```

Expose it over https with a Cloudflare named tunnel pointing at `http://localhost:8080`;
the address you register in Sim Hours is `https://<your-host>/mcp`.

## The front door (`frontdoor/`)

| File | What it does |
|---|---|
| `app.py` | MCP over Streamable HTTP (JSON responses) on `POST /mcp`: `initialize`, `ping`, `tools/list`, `tools/call`. `GET /health` shows routes. |
| `auth.py` | Checks `Authorization: Bearer <secret>` and `X-SimHours-Signature` (HMAC-SHA256 of `"<t>.<raw body>"`, at most 5 min old). |
| `tools.py` | `describe`, `submit_order` (same `order_id` = one order, work runs in the background), `order_status`, `deliver`. |
| `store.py` | SQLite: orders, and deliveries keyed by `request_id` (first result is returned for every repeat). |
| `router.py` | The traffic channel: each product's versions, which one is live, forwarding to `POST <version>/deliver`, health checks. |

### Deliver guarantees
- Same `request_id` twice (even at the same moment) → the app is called once, the first answer is returned.
- Every answer records `served_by_version`; a delivery is pinned to the version live when it arrived.
- Failures (no live version, app error) are **not** stored, so Sim Hours' single retry can still succeed;
  apps use idempotency keys on every world call, so a retry can't repeat a side effect.

## Credits
The MCP JSON-RPC handling is written by hand on Starlette and Uvicorn (open source).
