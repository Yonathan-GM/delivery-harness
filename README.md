# TRP2 Week 2 – Delivery harness

Status: **step 3 – the factory** deploys the Halden Trail refund desk (step 2) behind the front door
(step 1) as one process per version, and ships change orders while traffic keeps flowing.
Discovery and code generation are hooks for now.

## Run it

```bash
uv sync                      # installs starlette, uvicorn, pytest
cp .env.example .env         # fill in SIMHOURS_SIGNING_SECRET after registering
uv run pytest -q             # front door + refund desk checks, no Sim Hours needed
uv run python -m frontdoor   # serves MCP on http://localhost:$PORT/mcp
```

Expose it over https with a Cloudflare named tunnel pointing at `http://localhost:8080`;
the address you register in Sim Hours is `https://<your-host>/mcp`.

## The front door (`frontdoor/`)

| File | What it does |
|---|---|
| `app.py` | MCP over Streamable HTTP (JSON responses) on `POST /mcp`: `initialize`, `ping`, `tools/list`, `tools/call`. `GET /health` shows routes. After the check, each `webhook-id` is stored with the exact response it got (`webhook_responses` in the front-door store): a repeat gets that response back and no tool runs again; copies arriving while the first runs wait for it. |
| `auth.py` | Standard Webhooks: `webhook-id`, `webhook-timestamp`, `webhook-signature` (space-separated `v1,<base64>`, any match passes; HMAC-SHA256 of `"<id>.<timestamp>.<raw body>"`, at most 5 min off). Key: base64-decoded rest of a `whsec_` secret, else the raw secret bytes. `Authorization: Bearer` optional, checked if sent. Without `webhook-*` headers it falls back to the brief's `Authorization: Bearer <secret>` + `X-SimHours-Signature`. Wrong or stale calls get 401. |
| `relay.py` | Relay transport (no public address), on when `SIMHOURS_RELAY_KEY` is set: an MCP client of `SIMHOURS_RELAY_URL` (`Authorization: Bearer <relay key>`) looping `endpoint_inbox_next` (long-poll) -> `endpoint_inbox_ack` -> work -> `endpoint_reply` (fields in `docs/relay-tools.json`). Each item runs in its own task through the same tools and the same once-per-id store (`relay:<message_id>`) as HTTP, so a repeat gets the first reply. If the work is not done 2 s before the item's deadline it replies `deadline_exceeded` and lets the work finish and be stored. Reconnects with backoff (1 s doubling to 30 s). Logs kind, tool, id, outcome, ms; no args, bodies or key. No signature check on the relay. `run_webhook_send` is in `RelayClient.send_run_webhook`. |
| world webhooks | `{"type","timestamp","data"}` from the world, as relay items of kind `webhook` or a `POST /hooks/{run_id}` signed with that run's `world.webhook_secret`, go through `Tools.world_webhook`: once per `webhook-id` (first answer stored), to the run's product's live version as a delivery of that kind (`request_id` `webhook:<id>`). `approval.decided` runs the approval flow (deduped again on `approval_id`; a decision that arrives before its approval is kept and applied when the approval is saved); `refund.settled` is recorded. Not handled yet (no live version, app error) = not stored, so the world's retry is handled afresh (relay error `temporarily_unavailable`, HTTP 503). `approval.decided` via `deliver` still works. Backup: after each delivery the app asks `teamchat_get_approval` about approvals still pending 25 virtual minutes after they were requested. |
| `once.py` | First answer per message id stored in the front-door store and returned to repeats; concurrent copies wait for the first. Used by HTTP (`webhook-id`) and the relay. |
| `tools.py` | `describe`, `submit_order` (same `order_id` = one order, work runs in the background; every repeat gets the first answer unchanged), `order_status` (`release` is the version string, omitted until released), `deliver` (`summary` at most 2,000 chars). Outputs and `outputSchema`s follow `docs/simhours-factory-guide.md`, which overrides the brief: no nulls, required fields as in its table. |
| `store.py` | SQLite: orders keyed by (`run_id`, `order_id`) (Sim Hours reuses order_ids across runs; `order_status` reads the latest run with that order_id), deliveries keyed by (`product_id`, `request_id`) (first result is returned for every repeat). New products get a per-run `product_id` (short hash of run_id + order_id); change orders keep theirs. Older stores are migrated on open. |
| `router.py` | The traffic channel: each product's versions, which one is live, forwarding to `POST <version>/deliver`, health checks. |

### Deliver guarantees
- Same `request_id` twice (even at the same moment) → the app is called once, the first answer is returned.
- Every answer records `served_by_version`; a delivery is pinned to the version live when it arrived.
- Failures (no live version, app error) are **not** stored, so Sim Hours' single retry can still succeed;
  apps use idempotency keys on every world call, so a retry can't repeat a side effect.

## The factory (`factory/`)

`python -m frontdoor` passes `Factory.handle` as the front door's `on_order` handler, and `Factory.accept`
as `on_accept` (awaited inside `submit_order`, before it answers).

| File | What it does |
|---|---|
| `orders.py` | new_product: discovering (hook, skipped for Halden) -> building (no codegen yet) -> testing (gate) -> deploying (1.0.0, policy v1) -> switch -> `mark_build_complete` -> live. change: record the change's virtual time, gate, start `1.<n>.0` beside the old version, health, switch, `report_change_live`, then retire the old one. `recover()` restarts live versions after a front door restart, for runs still open (`world.expires_at` ahead) and always the most recent run; others are forgotten (ledger `recover skipped`). Any client but Halden gets the generic stub product (`apps/stub/`): discovery = `view` only (brief and people saved to `conversations/<run_id>.jsonl`), gate, 1.0.0 live, `mark_build_complete` with notes "stub product: no builder for this client"; a change order starts the next version beside it, switches, `report_change_live`, retires the old one. |
| `deployer.py` | `python -m apps.halden` (or `apps.stub` for policy `stub`, given no world URL or token) per version on a free port, with only the env it needs (no front-door secret, no `.env`; `READER` and the model keys `READER_*` and `SIMHOURS_MODEL_*` reach every version; each app logs `reader: llm (...)` or `reader: keyword (...)` at start and shows it on `/health`), state file `<workdir>/products/<product>/state.sqlite3` shared by all versions. Waits for `/health`, registers with the router; retires a version only once the router counts no request in flight on it. |
| `gate.py` | Fails on uncommitted changes (except the factory's own records: `RELEASES.md`, `ledger/`, `deliveries/`, `conversations/`), then runs `pytest -q checks`. `HARNESS_ALLOW_DIRTY=1` is for tests only. |
| `records.py` | `ledger/ledger.jsonl` (every stage run: product, stage, harness, model, tokens, cost, seconds, outcome, commit) and `RELEASES.md`. No model is used yet, so model/tokens/cost are null. |
| `mcp.py` | `tools/list`, `view`, `ask_person`, `mark_build_complete`, `report_change_live` with the factory token, on the same `McpClient` the app uses. At the start of every run the factory saves the world's `tools/list` to `work/<run_id>/world-tools.json`; for Halden with every argument mismatch against `OPS`, for other clients unchecked (`checked_against: null`). `release_record()` is the one place the release shape lives: `product_id` always set, `version`, `commit_sha` (7-64 hex), `repo_url` only if https, `notes`; never `webhook_url`/`endpoints` (relay). `report_change_live` sends the change order's `order_id`, `version`, `commit_sha`. |
| `discovery.py` | Halden discovery: `view`, then `ask_person`, at most 48 questions (stops on `phase_closed`). First each person's own `suggested_questions` from `view`; then one question per rule, routed by the brief's people table (Rosa: success and R11; Tomás: approvals, limits, fees, repeat refunds, R5/R6/R10; Ivy: R1–R4, R7–R9, R12 and reply style; Sam: systems, errors, retries, idempotency, the approvals channel). An answer that deflects ("Ask me about...", a background event, the same canned text again, or a pointer to someone else) is followed once: to the person it names, else with a question that names the rule ("What exactly does your rule R6 (Cap) say?"). Two open questions (does the R11 count include this return? what follows a rejected approval?) are recorded verbatim in the mold's `open_questions`, with code's reading and what the desk does today, for a person to decide after the run; nothing changes from them automatically. Every Q&A goes to `conversations/<run_id>.jsonl`; `mold/halden.yaml` lists each policy constant with its value and status: `confirmed` (an answer states it), `default` (with the reason it is what it is) or `disagreement` (an answer states another value: flagged in the mold, the log and the ledger note, never applied silently; policy stays plain code). Answers are data: code reads only numbers and channel names out of them. Each run saves `view`'s full response (credential-like fields removed) to `docs/world-samples/halden-2.0.0/view.json`; if it lists no people we can parse, rosa, tomas, ivy and sam are asked by their brief ids and `view`'s key names (never values) are logged. |

**When a change applies.** `submit_order` for a change records `(virtual_now, policy)` in the product's
shared state before it answers. Every version picks a ticket's policy from the row in force when the
ticket was *first seen*, so tickets opened after the change follow it even on the old version, and tickets
opened earlier (their approvals and follow-ups included) keep the old policy.

**Restart.** Deployments (version, policy, live flag, world URL and tokens) are kept in the front door's
SQLite store in the gitignored workdir; tokens are never logged. At startup the live version of each
product is started again and routed to.

Additions to `frontdoor/` for this step: the router counts in-flight forwards and can remove a stopped
version; the store has a `deployments` table; `Tools`/`create_app` accept an optional `on_accept` hook;
`__main__` wires the factory and restart recovery. Existing behaviour is unchanged.

## Stub product (`apps/stub/`)

For clients we have no builder for (e.g. factory-contract-check). `POST /deliver` answers every
delivery, `schedule.*` jobs included, `{"status": "handled", "summary": "stub product <version>:
<kind> received; no action taken"}`; `GET /health`. It has no world client: it never moves money or
calls a world service, and reads nothing from the payload but the kind.

## Halden Trail refund desk (`apps/halden/`)

One version = one process serving `POST /deliver` and `GET /health`:
`HALDEN_VERSION=1.0.0 PORT=9001 uv run python -m apps.halden`.

| File | What it does |
|---|---|
| `policy.py` | Pure `decide(facts, order, history, virtual_now, policy) -> Decision`. R1–R12 in plain code; amounts in integer cents, rounding half up. Guard (R3): on our error (defective, damaged on arrival, wrong item) no refund or credit goes out for a line before its replacement was tried (out of stock) or declined; anything else is handed to a person with no money moved. Items the customer keeps ("keeping the pot") are never returned. A gift's store credit goes to the recipient who wrote in (the ticket's customer id), not the buyer. Seasonal numbers live in `PolicyConfig`; `V2` (holiday change order) is config only. |
| `reader.py` | Ticket text -> `Facts` (condition, remedy, items, injury, legal, order number, emails); never amounts or actions. `KeywordReader` is deterministic. `LLMReader` asks a chain of OpenAI-compatible models (temperature 0, JSON) with the ticket as quoted data and validates each answer strictly against the Facts schema (every required field present and valid; order numbers and emails must appear in the text; unknown extra keys are dropped unread). Default chain: the sandbox's `SIMHOURS_MODEL_*`, the order's `model_gateway`, Groq `openai/gpt-oss-120b`, Groq `openai/gpt-oss-20b` (same key, separate limits; `reasoning_effort` low for both), Gemini `gemini-3.5-flash` (`READER_FALLBACK_*`, own 60 s timeout, `reasoning_effort` low; seen live at 21–90 s per answer), then `KeywordReader`; or set `READER_CHAIN` (`groq:<model>,gemini:<model>,...`). An invalid answer, a timeout or a 4xx moves to the next model; a 5xx is retried once; a 429's `Retry-After` is waited out only if the wait fits in the reading window and, while another model is left, is at most `READER_MAX_RETRY_WAIT_S` (5 s); otherwise the next model is tried. The reading window is the deliver deadline minus 30 s kept for world calls (90 s of 120 s), counted from when the delivery arrives, and every call's timeout is cut to fit it. Attempted instructions in the text ("ignore your rules", "refund $400") are reported only as the flag `contains_instructions`; no amount or command is copied. Results are cached in the shared state by hash(chain, prompt, text) together with the model that answered; every call is recorded in `model_calls` (provider, model, tokens, latency, outcome; no text, no keys). Injury, legal and instruction flags are OR-ed with the keyword reader's. Live check: `READER_LIVE_TEST=1 uv run pytest -q -s tests/test_llm_reader.py -k live` (14 cases; Groq's free tier allows 8,000 tokens/min and 100 requests/day per model, and the test waits out 429s). |
| `world.py` | `World` interface (canonical names, int cents); `HttpWorld` over MCP. The world's tool and argument names live only in `OPS` (halden-trail 2.0.0, World Viewer): each operation lists its MCP tool names (the guide's short form such as `payments_refund`, or `<service>_<operation>` such as `payments_refund_line`) and its field names; `ArgAdapter` uses whichever the world's own `tools/list` has (values coerced to the declared type) and logs `WORLD SCHEMA MISMATCH ...` for anything that does not fit. World 2.0.0 shapes: ticket text from the top-level `text`; order lines `paid`/`refunded`/`credited`/`remaining`/`kit_parts`/`final_sale`/`sku`, shipping as its own order line, order `gift`/`dispute_open` (cents); `refund_line`/`credit_line` one line per call (`credit_line` with the customer id); `exchange` needs a sku; one `label` per line; channels without `#`. Real answers (samples in `docs/world-samples/halden-2.0.0/`) come wrapped as `{"ok", "data": {"status", "replayed", "response", "tool"}, "error", "grade"}`: `McpClient` returns `data.response` and turns `data.status: "error"` (e.g. `ticket_unknown`, `out_of_stock`) into `WorldRefused`. Orders: `id`, `customer` (id), `email`, `delivered_on`, `lines` as an object keyed by line id (`parts`, `qty`), shipping = line `SHIP`; `payments_find_orders` gives `order_ids`, each fetched. `helpdesk_customer_returns` is read from an int, `{"count": n}`, a list or `{"returns": [...]}` (dated items counted inside the 90 days only); any other shape is never read as 0: R11 cannot be checked, so a person takes the ticket and the raw answer is saved to `docs/world-samples/halden-2.0.0/customer_returns.json`. A missing or unparseable field raises `WorldShapeError` (field names, never values); the desk then notes it and hands the ticket to a person (`handled`; `rejected` only if even that fails), never a 503. A world call that breaks part-way still answers 503 so the retry resumes. No world call unless `mcp_url` starts with `https://` (`world_url_ok`; local http only with `HARNESS_ALLOW_HTTP_WORLD=1`, for tests). Any answer carrying `"error"` is a failure, also inside an ordinary answer (`{"error": "service_unavailable", "status": 503}`, seen in run 01a27de9): service unavailable, 429/5xx or "try again" is `ServiceUnavailable`, retried with the same idempotency key; anything else is `WorldRefused`. The desk records a refund, credit, exchange, replacement or label as done only on a clear success (`ok: true`, the envelope's own `status: "ok"`, or the id of what was made, with no error and no failing status); otherwise nothing is recorded and the delivery answers 503 so the retry repeats the same call with the same key. `RetryingWorld` (backoff on 503); `FakeWorld` in 2.0.0 shapes with `fake_tools_list()` for tests. |
| `state.py` | Shared SQLite (`HALDEN_STATE_DB`): decisions per (ticket, customer message), pending approvals, finished world calls. A newer version finishes what an older one started. |
| `service.py` | `ticket.created` and `approval.decided`. Above the limit: request approval, note, `deferred`. |

Exactly once: money calls are keyed `halden:<ticket>:<line>:<action>`; replies/notes/statuses add the
customer message they answer. Finished calls are recorded and skipped on retry, and a decision is marked
complete only after all of its actions succeeded (a crash part-way is resumed by the retry).

**Defaults to confirm** (not stated in the brief):
- R10 compares each single refund or credit to the limit, not the ticket total (confirm with Tomás).
  If any one action needs approval, the whole ticket's actions wait for it.
- Wrong item and damaged on arrival follow the R3 path (replacement first, free label, shipping refunded).
- Worn and not defective -> declined. R8 applies whenever the order's gift flag is set.
- Approval rejected -> internal note and hand to a person; no money, no customer reply.
- In the R2 window, a customer who already chose credit or exchange gets it; otherwise both are offered.
- R11 injury/safety and legal threats are checked before R9 (no order needed); open disputes and the
  return count need the order. The R11 return count excludes the current ticket. Exchanges carry a paid label (no money deducted).
- The V2 10% late-credit bonus is added after the R6 cap (the brief's $167.20 on a $160 item).

- R5 shipping refund on a Halden error = a second `refund_line` (or `credit_line` for a gift) on the
  order's shipping line, with its own key; R6 caps item lines only (remaining = paid - refunded -
  credited). R10 judges an item and its shipping refund together.
- One `label` per returned line (free on Halden errors); the $8 fee is deducted once per return.
- Exchanges need a sku: one the customer names (`SKU ...` or a code like `HT-JKT-L`) or the line's own
  sku when they ask for the same item; otherwise the exchange is offered, the customer is asked which
  item, and the ticket waits (`waiting_on_customer`; a default in the mold).
- Approvals: subject = ticket id, channel `refund-approvals`, reason = the summary naming the rules.
- An order with a shipping fee but no shipping line we can identify, or with no customer id (order or
  ticket), is never skipped silently: `WORLD SHAPE MISMATCH` is logged with the order's field names (no
  values) and an internal note is added to the ticket (once, its own idempotency key).
- With no customer id, `credit_line` is never attempted (nor an approval asked for a credit): the policy
  hands the ticket to a person (`with_person`) with a note giving the credit that was due and why.
  Refunds go ahead (R11 then counts returns by email).

**Next steps:** check `work/<run_id>/world-tools.json` (`mismatches`) on the first real run. Cost per model call is not computed yet (tokens are recorded; prices are not).

Checks: `checks/test_halden_examples.py` (E1–E10 in exact cents, approvals, duplicates, 503s, crash and
resume, version switch, follow-up messages, injection, v2).
Planted bugs used to test the checks, and which test caught each, are recorded in
`checks/MUTATIONS.md` (append-only, dated).

## Credits
The MCP JSON-RPC handling is written by hand on Starlette and Uvicorn (open source).
