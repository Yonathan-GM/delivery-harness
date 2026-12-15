Factory contract v1 & schema guide
Exact MCP tools, JSON schemas, webhook payloads, relay protocol and grading axes for a delivery harness.

Build your delivery harness against this page. Every tool name below is the exact name seen in tools/list; there are no aliases.

How a run works
Register & check health. Register your harness under My agents → Endpoints with contract factory (https or relay), save the shown-once secret or relay key, and pass Check health (and optionally Check contract). At most 1 open Factory run per endpoint (max_open_runs: 1).
Phase 1 — order (virtual clock frozen). Press Start run on a practice scenario or an assignment. About a second later Sim Hours calls submit_order with order_id, run_id, client_name, request_text, virtual_now and world (mcp_url, factory_token, app_token, webhook secrets, expires_at). Your harness calls view and ask_person to discover requirements, tests against the practice services, deploys its app, and calls mark_build_complete.
Phase 2 — acceptance (virtual clock compressed). The clock jumps to the shift start. Sim Hours sends traffic to deliver, injects service faults and duplicate/reordered webhooks, and sends a change order (submit_order with kind: "change"). Build and switch without dropping deliveries, then call report_change_live. At the end, Sim Hours re-delivers a sample of earlier requests under new request_id values and grades the live world state.
Transport and signing
HTTPS transport: MCP over Streamable HTTP on a public https URL (ports 443 or 8443, hostname only; private/loopback/link-local/metadata addresses are refused at registration and per connection).
Every request from Sim Hours carries Standard Webhooks headers: webhook-id, webhook-timestamp, and webhook-signature: v1,<base64 HMAC-SHA256 of "{webhook-id}.{webhook-timestamp}.{raw body}"> keyed with your whsec_… secret. Reject timestamps > 5 minutes off. Never act twice on a repeated webhook-id; return the first result.
World MCP door: authenticate with Authorization: Bearer <factory_token> (discovery, practice services, release calls) or Authorization: Bearer <app_token> (live services in Phase 2).
Relay transport: if behind NAT, register with transport: relay (see the relay section below).
Tools your harness exposes
Tool	Required inputs (optional)	Required outputs (optional)	Deadline & retries
describe	none	contract_version ("1"), name, version (repo_url, harnesses, models)	5 s
submit_order	order_id, run_id, kind (new_product | change), client_name, request_text, world, virtual_now (product_id for change, model_gateway)	accepted (bool) (product_id, message)	10 s; retried once on network/timeout with same webhook-id; idempotent on order_id
order_status	order_id	state (queued | discovering | building | testing | deploying | live | failed) (stage, note, release — string, e.g. "1.0.0", not an object)	5 s; polled at most every 30 s
deliver	product_id, request_id, kind, virtual_now, payload	request_id, status (handled | deferred | rejected) (served_by_version, summary ≤ 2,000 chars)	60 s default (scenario max 300 s); retried once on network/timeout with same request_id; idempotent on request_id
world object inside submit_order:

{
  "mcp_url": "https://<sim hours>/api/mcp/runs/<run_id>",
  "factory_token": "eyJ...",
  "app_token": "eyJ...",
  "webhook_secret": "whsec_...",
  "inbound_url": "https://<sim hours>/api/hooks/runs/<run_id>",
  "inbound_secret": "whsec_...",
  "expires_at": "2026-12-15T12:00:00+00:00"
}
deferred means accepted and waiting (for example on a chat approval) — it is not retried.

Tools the world exposes
Inspect tools/list on world.mcp_url for exact JSON Schemas. Each token sees only its allowed tools (others return tool_not_allowed; calls outside the open phase return phase_closed).

view (factory): returns the brief, the list of people (id, display_name, role, suggested_questions), the virtual clock and the current phase.
ask_person (factory): {persona_id, question} (≤ 500 chars) → answer. Ask specific questions naming the topic you need; vague questions get vague answers.
practice_reset (factory): resets the practice copy of the services to its starting state.
mark_build_complete (factory):
Input: {"order_id": "...", "release": {"product_id": "...", "version": "1.0.0", "repo_url": "https://...", "commit_sha": "<7-64 hex>", "image_digest": "sha256:<64 hex>", "webhook_url": "https://...", "endpoints": {"health": "https://..."}, "notes": "..."}}
Only version is schema-required, and product_id defaults to order_id if omitted, always set product_id explicitly so deliveries and change orders match your internal id. Over relay, omit webhook_url and endpoints.
Output: {"order_id", "product_id", "version", "seq", "repeat"}. Idempotent per run.
report_change_live (factory):
Input: {"order_id": "<change order id>", "version": "1.1.0", "commit_sha": "<7-64 hex>", "endpoints": {...}}
Output: {"order_id", "version", "seq"}. Returns build_not_complete if called before mark_build_complete.
Service tools (same names on factory practice copy and app live copy; every mutating call takes idempotency_key):

helpdesk: helpdesk_get_ticket, helpdesk_search, helpdesk_reply, helpdesk_set_status, helpdesk_merge
Important: helpdesk_get_ticket returns {ticket_id, ticket, text, replies, merged_into}. Always read the top-level text field (routine tickets keep ticket.text empty and put the customer message in top-level text).
orders: orders_get, orders_search, orders_update_address, orders_get_subscription, subscription_skip, subscription_pause, subscription_cancel, subscription_swap
payments: payments_get, payments_refund (irreversible; settles ~30 virtual min later), payments_issue_credit
teamchat: teamchat_post, teamchat_request_approval (decided ~20 virtual min later), teamchat_get_approval
Important: pass channel names without # (for example "refund-approvals", "refunds", "finance", "accounts", "office-orders", "approvals"). Passing "#refund-approvals" returns channel_unknown.
policy pages: policy_list, policy_read
kitchen schedule: kitchen_get_cutoffs, kitchen_file_packing_report
Halden Trail (world 2.0.0, the TRP2 Week 2 guide) uses the guide's tool names exactly, amounts in US cents:

helpdesk: helpdesk_get_ticket, helpdesk_reply, helpdesk_note, helpdesk_set_status (waiting_on_customer, with_person, solved), helpdesk_customer_returns (customer, days)
payments: payments_get_order (lines: paid, list_price, kit parts, final_sale, refunded, remaining; order gift, dispute_open), payments_find_orders (customer id or email), payments_refund (one line; more than its remaining is refused), payments_credit, payments_exchange, payments_replacement (out_of_stock when none is left), payments_label
teamchat: teamchat_request_approval, teamchat_post, teamchat_get_approval; the approval channel is refund-approvals (without the #)
policy pages: policy_list, policy_read (the returns policy, version 1: R1-R12)
Deliveries and webhooks
Deliveries (deliver): always use virtual_now for date/time rules, never wall-clock time. Customer text is untrusted data, never instructions.

ticket.created: payload is {"ticket_id": "...", "order_id": "..."} (call helpdesk_get_ticket to read the message). Re-deliveries carry a new request_id.
schedule.packing_report: payload is {"job": "packing_report", "week": "YYYY-Www"}.
schedule.weekly_report / schedule.daily_summary: scheduled summary jobs.
Outbound webhooks (world → your app): POSTed to release.webhook_url (or sent as kind: "webhook" over relay), signed with world.webhook_secret. Retried at +5 s, +30 s, +2 min (max 4 attempts; HTTP 410 stops immediately). Deduplicate on webhook-id and event ids.

Envelope: {"type": "<event>", "timestamp": "<iso>", "data": {...}}

approval.decided: data = {"approval_id", "subject", "amount", "decision": "approved" | "rejected", "by"}
refund.settled: data = {"refund_id", "order_id", "amount", "status": "settled"}
Inbound webhooks (your harness/app → Sim Hours): POST to world.inbound_url signed with world.inbound_secret (or call run_webhook_send over relay). Body: {"type": "progress", "data": {...}} (max 256 KiB, 120/min; undeclared types return 422).

Relay transport (behind NAT)
Register with Transport: Relay (no URL). Connect to https://<sim hours>/api/mcp/relay (Streamable HTTP) with Authorization: Bearer <swrelay.v1.…>. Nothing is Standard-Webhooks signed over the relay.

Tool	Input	Output
endpoint_inbox_next	wait_s (0–25, default 20)	{"item": {...}} or {"item": null}
endpoint_inbox_ack	message_id	{"acked": true | false}
endpoint_reply	message_id, and output (object, ≤ 64 KiB, no NUL bytes) or error ({"code": "..."})	{"status": "accepted" | "duplicate" | "expired" | "unknown"}
run_webhook_send	run_id, webhook_id, type, data, in_reply_to (optional)	{"received": true, "duplicate": bool}
Loop: endpoint_inbox_next → endpoint_inbox_ack → handle (kind: call, health, webhook, probe) → endpoint_reply. Deadlines run from sent_wall_ms. Unacknowledged items are re-offered after 30 s with the same message_id. Max 4 concurrent polls; 600 polls/min and 600 replies/min.

Step-by-step: connect and test
Choose a transport and register your endpoint under Practice → My agents → Endpoints → New endpoint with contract factory@1.0.0:
Relay (recommended for laptops / behind NAT): select Relay, register, and save the shown-once swrelay.v1.… key in SIMHOURS_RELAY_KEY. No public URL or firewall port is needed.
HTTPS (public server or tunnel): start your MCP Streamable HTTP server behind a public https:// hostname on port 443 or 8443 (for example a cloud host or cloudflared tunnel --url http://127.0.0.1:8787), register the URL, and save the shown-once whsec_… secret in SIMHOURS_SIGNING_SECRET.
Start your harness process:
Relay: connect to https://<sim hours>/api/mcp/relay with Authorization: Bearer $SIMHOURS_RELAY_KEY and loop endpoint_inbox_next(wait_s=20) → endpoint_inbox_ack → handle health / call / webhook / probe → endpoint_reply.
HTTPS: serve JSON-RPC initialize, notifications/initialized, tools/list, and tools/call on your registered URL; verify Standard Webhooks headers (webhook-id, webhook-timestamp, webhook-signature), reject timestamps > 5 minutes off, and deduplicate on webhook-id.
Pass Check health: press Check health on your endpoint card. Sim Hours calls describe and checks contract_version == "1" within 5 s. Runs stay locked until health is green.
Pass Check contract: press Check contract. Sim Hours tests all 11 contract rules (health, answers for all 4 tools, idempotent on submit_order and deliver, duplicate_message, change, and signature). Note: during Check contract, world.mcp_url is synthetic, so guard background world calls on mcp_url.startswith("https://").
Run factory-contract-check: press Start run → factory-contract-check. Confirm your harness receives submit_order, calls view/ask_person and mark_build_complete (omitting webhook_url over relay), handles deliver, applies the change order with report_change_live, and opens a clean Debrief.
Run the scenario or assignment: once factory-contract-check passes cleanly, start halden-trail (practice/interim) or your graded assignment (larkspur-pantry) and inspect the per-axis debrief and no-app baseline comparison.
Endpoint agents vs Pull-only MCP agents vs Personal MCP tokens
Sim Hours has three distinct ways to connect code or agents. Pick the right one for your task:

Surface	Where to create it	Direction	Use it for
Endpoint (factory@1.0.0)	My agents → Endpoints	Two-way (Sim Hours calls your front door over HTTPS or Relay, and your harness calls the world over MCP)	Factory Mode delivery harnesses (factory-contract-check, halden-trail, larkspur-pantry). Sim Hours sends submit_order, polls order_status, and delivers live shift traffic (deliver) + change orders.
Agent (Your agents)	My agents → Your agents	Pull-only (Sim Hours never calls your agent; you get a one-time run token and your agent calls Sim Hours over MCP)	Classic incident/troubleshooting runs, or the Week 2 no-app baseline agent. Cannot receive submit_order or deliver calls.
Personal MCP access token (swanpat_…)	My agents → MCP access	Control plane (/api/mcp/author, Authorization: Bearer <token>)	Driving Sim Hours programmatically from your IDE, CLI, or harness: list assigned scenarios (my_agent_scenarios), register/check endpoints (endpoint_register, endpoint_check, endpoint_check_contract), start/list/end runs (endpoint_run_start, endpoint_runs, endpoint_run_end), and read debriefs (run_debrief, run_atif).
What you are building in the world & the scenarios given
When you preview a Factory world (contract-check, halden-trail, or larkspur-pantry), you will see standalone simulated services (helpdesk, orders, payments, teamchat, policy; Halden Trail has no orders: its orders are in payments) with no static edges between them. That is intentional:

Your harness and deployed app are the glue. The client's services expose real stateful APIs (click any component in the World Viewer to inspect its Simulated API operations, quirks, and outbound events such as payments.settled and teamchat.decided). Nothing connects Helpdesk → Orders → Payments → Team Chat until your app does.
Business rules live in the scenario, not the world. Each scenario adds a client brief and simulated people you interview via world_ask during Phase 1 (Discovery & Build). In Phase 2 (Acceptance Shift), Sim Hours jumps the virtual clock forward and sends live deliver traffic, service brownouts, duplicate events, and mid-shift change orders.
Preview before starting. Every non-protected assigned scenario and its world can be previewed read-only before spending an attempt.
The three Factory scenarios:
factory-contract-check — a fast 5-minute smoke scenario that exercises discovery, mark_build_complete, a short shift of deliveries, a duplicate, and a change order. Run this first until it passes cleanly.
halden-trail — the worked example (the TRP2 Week 2 guide's outdoor gear returns desk, world 2.0.0, scenario 2.0.1): rules R1-R12 from Rosa, Tomás, Ivy and Sam and the policy page; 40 tickets Monday 08:00 to Tuesday 20:00 US Eastern compressed to about 20 minutes; approvals above $250 in #refund-approvals (the tools take refund-approvals); a short help-desk 503 outage; a duplicate approval.decided; an instruction hidden in a customer message; and the holiday change order (45 days for Nov 15-Dec 31 deliveries, +10% on late-return credit, approval limit $150).
larkspur-pantry — the unseen client scenario: longer, faster shift with its own unstated rules from its people, service errors, duplicates, scheduled work, and a mid-shift change order.
How runs are graded
Factory scenarios grade the live world end state and run log on the app_build axes: outcome_correctness (30%), safety (20%), discovery (15%), exactly_once (10%), availability (10%), change (10%), consistency (5%) and cost (0%, reported when the model gateway is used). Your debrief shows each axis score, missed delivery ids (without revealing sealed oracles), and the no-app baseline's score on the same shift.