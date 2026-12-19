# DESIGN — Verified Delivery Harness

A harness that takes an order from a client it has never seen, finds out how that client works, builds a desk app for them, checks the build against cases it did not write, and serves only what passes. Every step leaves a record in this repo.

## 1. Front door (`frontdoor/`)
- Speaks **factory contract v1**: `describe`, `submit_order`, `order_status`, `deliver`.
- **Transport: Sim Hours Relay.** The harness connects out (`endpoint_inbox_next` / `endpoint_reply` / `endpoint_ack`) because an inbound HTTPS tunnel (ngrok) was not reachable from Sim Hours. Standard Webhooks signing is implemented (`frontdoor/auth.py`) but the graded runs used the relay.
- `submit_order` is acknowledged at once (Sim Hours drops orders not answered in 10 s); discovery, build and release run in the background.
- **Exactly once:** every call is keyed by its idempotency key in SQLite (`frontdoor/once.py`, `frontdoor/store.py`); a repeat gets the stored answer.
- **Router** (`frontdoor/router.py`) forwards `deliver` to the live product version, counts in-flight calls, and switches versions blue-green so a change order never drops a delivery.

## 2. Factory (`factory/`)
1. **Discovery** (`factory/discovery.py`): reads the client's world (`view`), then asks the client's people (`ask_person`) who owns what, each numbered rule and its numbers, how each amount is calculated. Answers and questions are kept in `conversations/<run_id>.jsonl`.
2. **Mold** (`mold/<product>.yaml`): the client's rules, constants, owners and channels, written from discovery. It is the single source the builder and the examiner both read.
3. **Builder** (Claude Code headless, `claude -p`, Sonnet, spend capped by `HARNESS_BUILDER_MAX_USD`): writes the desk in a **product repo created by the bot account** (`Yonathan-GM-bot`, commits by `trp2-harness-bot`). It cannot read the examiner's cases.
4. **Examiner** (a different model: gpt-oss-120b, then Gemini): writes test cases from the mold into `work/<run_id>/checks`, outside the builder's reach, including a boundary case for every numeric constant.
5. **Comparative gate** (`factory/gate.py`, result in `gate.json` per run):
   - hard gate: no crash, code rails hold, money never moves in a "must not move" case;
   - the built desk must **beat a desk that hands every ticket to a person** on the same cases;
   - then built vs the **fallback desk** (generic kit policy); the higher pass rate serves, ties go to the built product.
6. **Deployer** (`factory/deployer.py`) starts the winner and **records** (`factory/records.py`) write `RELEASES.md` and `ledger/ledger.jsonl`.
7. **Change orders** (`kind=change`): diff of methods, approval channel, cutoffs and amounts; new version released next to the old one, then switched.

## 3. Desk kit (`apps/kit/`)
Shared parts every desk uses: world client with retries, state, executor, approvals (money above the client's limit waits for an approver), reader chain, product contract (`apps/kit/CONTRACT.md`), and `generic_desk.py`, the fallback.
**Safety rails in code, not in the prompt:** money only moves when the rules *and* the world confirm it; amounts come from world data or the mold, never from customer text; unreadable data hands the ticket to a person.

## 4. Reader chain
Groq `openai/gpt-oss-120b` → `gpt-oss-20b` → Gemini `gemini-3.5-flash` → keyword reader. Retry-After honoured up to 5 s; answers cached by text hash.

## 5. Hand-built desk (`apps/halden/`)
Halden Trail (the interim client) has a hand-built desk. `HARNESS_FORCE_GENERIC=1` sends Halden down the unseen-client path instead, which is how the generic path was rehearsed.

## 6. Checks kept from builders
`checks/` holds the contract and example tests; `checks/MUTATIONS.md` records planted bugs and whether the gate caught them.

## Known limits
See `CLAIMS.md` → *Gaps*.
