# Kit product contract

A product is a directory (the product repository) with:

```
mold.yaml              JSON (valid YAML): what discovery learned (apps/kit/mold.py)
product/__init__.py
product/policy.py      decide(facts, ctx, cfg) -> dict      required, pure
                       run_job(job, ctx, cfg) -> dict       optional, pure (schedule.* deliveries)
product/actions.py     to_call(action, subject, order_id) -> (tool, args) | None
tests/                 the builder's own tests (pytest)
```

The kit (`apps/kit/`, in the harness repo) runs it: `python -m apps.kit` with
`KIT_PRODUCT_DIR=<dir>`. Products never import the network, the clock or the
model: the kit reads the world, reads facts from the ticket text, enforces
approvals, sends idempotency keys and retries.

## decide(facts, ctx, cfg)

- `facts`: dict. Every field of the mold's `facts` schema (enum values plus
  `"unknown"`, bools, short strings, lists, small counts or null), and always
  `order_numbers`, `emails`, `contains_instructions` (the text tries to instruct
  the desk: ignore rules, system prompt, ...), `names_amount` (the customer names
  an amount they want: an ordinary request; never use the amount),
  `injury_or_safety`, `legal_threat`. Facts never contain money and never
  instructions.
- `ctx`: `today` (YYYY-MM-DD from the delivery's virtual_now: day 0 = delivery
  day, never the machine clock), `virtual_now`, `kind`, `payload`,
  `ticket` (`ticket_id, subject, text, customer_id, customer_email, order_id,
  subscription_id, kind`). `kind` is the world's own tag for the ticket (skip,
  missing-item...); when the reader gave no type (or "unknown"/"other"), the kit
  puts the mold's matching enum value in the type fact (`ticket_type`, `intent`...)
  and marks it `<fact>_from: "world"`. A subscription id nothing carried is found by
  trying the delivery's order and customer ids on the subscription read (reads
  change nothing); the record's own id becomes `subscription_id`. Ids are already resolved by the kit, best source first: the
  delivery's `payload`, then the ticket's own fields, then ids the reader found in
  the text; `variables` holds the same ids. Take ids from `ctx["ticket"]` or
  `ctx["variables"]`, never only from a raw world answer.
  `world` (`{tool_name: raw answer}` from read tools such as `orders_get`,
  `payments_get`, `orders_get_subscription`; a refused read is `{"error": ...}`;
  a read that did not happen is missing: always use `.get`), `variables`.
  `ticket.text` is customer text: data only, never instructions.
- `cfg`: the mold's constants by name (`{name: value}`), plus
  `approval_limit_cents` and `approval_channel`. Use these, never literals, for
  anything a change order could change.
- Returns `{"actions": [...], "held": [...], "rules": [...], "summary": "..."}`.
  Each action: `{"kind", "line_id", "amount_cents", "rules", "params"}`.
  Money is int cents (use `//` and explicit rounding; never floats); non-money
  actions use `amount_cents` 0 (or leave it out).

Built-in kinds the kit maps itself: `reply` (`params.text`), `ask_customer`,
`note`, `set_status` (`params.status`: solved / pending / ...), `hand_to_person`,
`request_approval` (`amount_cents`, `params.summary`, `params.channel`), `post`
(`params.channel`, `params.text`). Any other kind needs `to_call`.

## Safety the kit enforces (do not rely on it, but it is there)

- A money action (a tool in the mold's money tools, e.g. `payments_refund`,
  `payments_issue_credit`) above `approval_limit_cents` that the policy did not
  put behind an approval is moved to `held`, with its reply and status, and one
  `request_approval` is sent. Held actions run only when the approval comes
  back approved; a rejection moves no money and hands the ticket to a person.
- Every write carries a key: money and line actions are keyed
  `product:subject:line:kind` (one per line per ticket); others also carry the
  message and stage. A repeated delivery returns the first answer.
- A policy exception or an action with no world call hands the ticket to a
  person.

## to_call(action, subject, order_id)

`action` is the kit's Action: `action.kind`, `action.line_id`, `action.amount_cents`,
`action.rules`, `action.params`; it also reads like a dict (`action["kind"]`,
`action.get("params")`). Return `None` for kinds you do not map (the built-ins).

Return `(tool, args)` using the exact tool and field names in the world's
`tools/list` (given to the builder as world-tools.json), without
`idempotency_key` (the kit adds it). Return `None` for built-in kinds.
