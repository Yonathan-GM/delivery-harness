# Planted bugs (mutation record)

Append-only. Each time we plant bugs to test the checks, add a dated entry below:
what was changed, where, and which test(s) failed because of it. A bug no test
catches is recorded as MISSED together with the test added for it. Line numbers
refer to the file as committed with that entry. After each round the file is
restored and the full suite is run again.

Earlier rounds (steps 2-4: policy/desk, change-over, LLM reader v1) were run
before this record existed and are not reconstructed here.

## 2026-12-15 - Reader provider chain (`apps/halden/reader.py`)

Run with `uv run pytest -q tests/test_llm_reader.py`, one bug at a time.
The first 7 were planted before the 5 s retry-wait cap existed (all caught then)
and planted again on the committed code with the cap; results below are from
that second run.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | A 429 wait ignores the time left in the window | reader.py:520 | `and e.retry_after + MIN_CALL_S <= end - time.monotonic()` -> `and True` | CAUGHT: `test_retry_after_too_long_moves_to_next_provider` |
| 2 | Retry-After is never honoured | reader.py:522 | `again, wait = fits, (e.retry_after or 0.0) if fits else 0.0` -> `again, wait = False, 0.0` | CAUGHT: `test_retry_after_is_honoured_when_it_fits`, `test_retry_after_over_the_cap_moves_on_while_a_next_model_is_left`, `test_last_model_may_wait_longer_than_the_cap` |
| 3 | An invalid answer stops the chain (keyword reader at once) | reader.py:513 | after `outcome = f"invalid: {e}"` add `return None, None` | CAUGHT: `test_garbage_moves_to_the_next_provider`, `test_garbage_everywhere_falls_back_to_keyword_and_is_not_cached` |
| 4 | `reasoning_effort` is not sent | reader.py:544 | `payload["reasoning_effort"] = provider.reasoning_effort` -> `pass` | CAUGHT: `test_chain_120b_429_then_20b_answers` |
| 5 | The per-provider timeout (Gemini's own) is ignored | reader.py:506 | `min(provider.timeout or self.timeout, left)` -> `min(self.timeout, left)` | CAUGHT: `test_slow_gemini_gets_its_own_timeout_within_the_budget` |
| 6 | The delivery's deadline passed by the desk is ignored | reader.py:491 | `end = min(end, deadline)` -> `pass` | CAUGHT: `test_retry_after_too_long_moves_to_next_provider` |
| 7 | gpt-oss-20b missing from the default chain | reader.py:316 | removed `("primary", env.get("READER_SECOND_MODEL", DEFAULT_SECOND_MODEL)),` | CAUGHT: `test_default_chain_from_existing_vars` |

Retry-wait cap (`READER_MAX_RETRY_WAIT_S`, default 5 s), added the same day:

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 8 | The cap is ignored (any wait that fits the window is honoured) | reader.py:521 | `and (not has_next or e.retry_after <= self.max_retry_wait))` -> `)` | CAUGHT: `test_retry_after_over_the_cap_moves_on_while_a_next_model_is_left` |
| 9 | The cap also applies to the last model in the chain | reader.py:521 | `and (not has_next or e.retry_after <= self.max_retry_wait))` -> `and e.retry_after <= self.max_retry_wait)` | CAUGHT: `test_last_model_may_wait_longer_than_the_cap` |

Note: when the cap was added, bug 1 would have been hidden by it (an 85 s wait
is refused by the cap alone), so `test_retry_after_too_long_moves_to_next_provider`
now sets `max_retry_wait=100` to keep testing the window.

## 2026-12-15 - Relay transport (`frontdoor/relay.py`)

Run with `uv run pytest -q tests/test_relay.py` (fake relay MCP server), one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | Items are handled one after another (a slow deliver blocks the rest) | relay.py:193 | `task = asyncio.create_task(self._handle_and_release(item))` -> `await self._handle_and_release(item); continue` | CAUGHT: `test_deliver_answered_before_deadline_while_slow_item_runs` |
| 2 | No dedupe: every copy of a message_id runs the tool | relay.py:237 | `self.once.run(f"relay:{mid}", produce)` -> `self.once.run(f"relay:{mid}:{time.monotonic()}", produce)` | CAUGHT: `test_submit_order_dispatched_once_when_item_comes_twice` |
| 3 | The loop gives up after the first relay error | relay.py:199 | `await asyncio.sleep(delay)` -> `await asyncio.sleep(delay); return` | CAUGHT: `test_reconnects_after_relay_drops` |

Bug 2 was first planted as a call to an undefined helper; that crashed every item
and failed `test_describe_answered` for the wrong reason, so it was planted again
as above.

## 2026-12-15 - Contract v1 output types and idempotent answers (`frontdoor/tools.py`)

Run with `uv run pytest -q checks/test_contract_v1.py`, one bug at a time. Each bug
puts back one of the three failures the Sim Hours contract check reported.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | A repeated order_id answers "order already received" (contract check: idempotent / different_answer) | tools.py:92 | before `if row.get("answer"):` add `if not created: return {..., "message": "order already received"}` | CAUGHT: `test_submit_order_and_repeat_give_the_exact_same_answer[http,relay]`, `test_submit_order_repeat_is_byte_identical_over_http_and_across_transports` |
| 2 | order_status sends `release: null` before a release, and the stored release unchecked (contract check: output_schema) | tools.py:112 | the `if isinstance(release, dict): out["release"] = {...}` block -> `out["release"] = release` | CAUGHT: `test_order_status_without_release_omits_it[http,relay]`, `test_order_status_with_release_is_a_full_object_of_strings[http,relay]` |
| 3 | deliver sends `served_by_version: null` when no version served it (contract check: output_schema) | tools.py:41 | `str(result.get("served_by_version") or "")` -> `result.get("served_by_version")` | CAUGHT: `test_deliver_to_a_product_not_live[http,relay]` |

## 2026-12-15 - World webhooks and the approval backup poll

Run with `uv run pytest -q tests/test_world_webhooks.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | An approval.decided that overtakes its request is lost | apps/halden/service.py:235 | `early = self.state.pop_early_decision(approval_id)` -> `early = None` | CAUGHT: `test_decision_before_the_request_is_kept_and_applied` |
| 2 | The backup poll asks about approvals at once instead of after 25 virtual minutes | apps/halden/service.py:318 | `stale_approvals(str(virtual_now), APPROVAL_POLL_MINUTES)` -> `stale_approvals(str(virtual_now), 0)` | CAUGHT: `test_backup_poll_after_25_virtual_minutes` |
| 3 | No dedupe on webhook-id: every copy of a world webhook reaches the app | frontdoor/tools.py:145 | `once.run(f"world-webhook:{webhook_id}", ...)` -> `once.run(f"world-webhook:{webhook_id}:{time.monotonic()}", ...)` | CAUGHT: `test_repeated_webhook_id_reaches_the_app_once`, `test_relay_webhook_item_goes_to_the_app_once`, `test_http_hook_is_signed_with_the_runs_webhook_secret` |

## 2026-12-15 - Discovery and the mold (`factory/discovery.py`)

Run with `uv run pytest -q tests/test_discovery.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | An answer stating a different number counts as confirming ours (disagreements silently ignored) | discovery.py:211 | `return ("confirmed" if check.expected in heard else "disagreement"), heard` -> `return "confirmed", heard` | CAUGHT: `test_mold_marks_confirmed_defaults_and_flags_disagreements`, `test_mold_yaml_is_written`, `test_factory_discover_writes_records_and_skips_synthetic_worlds` |
| 2 | `view` is not called before asking | discovery.py:269 | `view = self.client.view()` -> `view = {}` | CAUGHT: `test_view_first_then_every_question_logged` |

Bug 1 was first planted with a replacement that matched two lines; it was refused,
nothing changed and the run (9 passed) proved nothing, so it was planted again on
the number branch only.

## 2026-12-15 - World Viewer operations (halden-trail 2.0.0)

Run with `uv run pytest -q tests/test_halden_world_ops.py checks/test_halden_examples.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | R6 ignores what was already credited | apps/halden/policy.py:143 | `- line.refunded_cents - line.credited_cents` -> `- line.refunded_cents` | CAUGHT: `test_r6_subtracts_what_was_already_credited` |
| 2 | Shipping refund sent on the item line, not the shipping line | apps/halden/policy.py:268 | `Action(kind, order.shipping_line_id, shipping, ...)` -> `Action(kind, line.line_id + "", shipping, ...)` | CAUGHT: `test_shipping_refund_is_its_own_refund_line_and_r6_caps_items_only`, `test_gift_credit_lines_carry_the_customer_id`, `test_e4_out_of_stock_refunds_item_and_shipping`, `test_e4_replacement_declined_refunds_item_and_shipping`, `test_follow_up_message_after_refund_never_pays_again` |
| 3 | credit_line sent without the customer id | apps/halden/policy.py:288 | `params["customer"] = order.customer_id` -> `params["customer"] = ""` | CAUGHT: `test_gift_credit_lines_carry_the_customer_id`, `test_customer_id_comes_from_the_ticket_when_the_order_has_none`, `test_e7_gift_recipient_gets_store_credit`, `test_late_return_customer_chooses_store_credit` |
| 4 | Only one label for a multi-line return | apps/halden/policy.py:400 | label list `[:1]` | CAUGHT: `test_a_label_per_returned_line_and_the_fee_once` |
| 5 | Exchange sent with a guessed sku instead of asking | apps/halden/policy.py:412 | `exchange_sku` returns `line.sku or "?"` | CAUGHT: `test_exchange_without_a_sku_is_offered_and_waits` |
| 6 | R11 counts returns over 30 days | apps/halden/service.py:154 | `customer, policy.recent_days` -> `customer, 30` | CAUGHT: `test_r11_counts_returns_by_customer_id_over_90_days` |
| 7 | R10 judges each refund_line call alone (item and shipping split under the limit) | apps/halden/policy.py:440 | `a.params.get("for_line") or a.line_id` -> `a.line_id` | CAUGHT: `test_r10_counts_an_items_shipping_with_it` |
| 8 | Approval subject is not the ticket id | apps/halden/service.py:392 | `p["channel"], ticket_id, ...` -> `p["channel"], p["summary"][:40], ...` | CAUGHT: `test_approval_subject_is_the_ticket_and_reason_names_the_rules` |

## 2026-12-16 - World shape mismatches (shipping line, customer id)

Run with `uv run pytest -q tests/test_halden_world_ops.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | A shipping fee with no shipping line is not detected (shipping refund silently skipped) | apps/halden/world.py:248 | `not order.shipping_line_id` -> `order.shipping_line_id is False` | CAUGHT: `test_shipping_fee_without_a_shipping_line_is_logged_and_noted` |
| 2 | Mismatch logged but no internal note on the ticket | apps/halden/service.py:218 | note action list -> `[]` | CAUGHT: `test_shipping_fee_without_a_shipping_line_is_logged_and_noted`, `test_no_customer_id_is_logged_and_noted` |
| 3 | The log line carries the order's values, not only field names | apps/halden/service.py:209 | fields + `repr(order.to_dict())` | CAUGHT: `test_shipping_fee_without_a_shipping_line_is_logged_and_noted`, `test_no_customer_id_is_logged_and_noted` |

## 2026-12-16 - No customer id: no credit_line, hand to a person

Run with `uv run pytest -q tests/test_halden_world_ops.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | Credit attempted with no customer id (guard removed) | apps/halden/policy.py:180 | `return _credit_needs_customer(decision, order, policy)` -> `return decision` | CAUGHT: `test_credit_without_a_customer_id_goes_to_a_person`, `test_gift_credit_above_the_limit_without_customer_id_asks_no_approval` |
| 2 | Credits held for approval (R10) are not checked, so an approval is asked for a credit that cannot be sent | apps/halden/policy.py:187 | `decision.actions + decision.held` -> `decision.actions` | CAUGHT: `test_gift_credit_above_the_limit_without_customer_id_asks_no_approval` |

## 2026-12-16 - Stub product for clients with no builder

Run with `uv run pytest -q tests/test_stub_product.py tests/test_world_fit.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | Stub release never calls mark_build_complete (the run would wait) | factory/orders.py:323 | `await self._mark_build_complete(...)` removed | CAUGHT: `test_stub_product_new_deliveries_and_change` |
| 2 | Stub change order not reported live | factory/orders.py:325 | `await self._report_change_live(...)` removed | CAUGHT: `test_stub_product_new_deliveries_and_change` |
| 3 | Stub deployments run the Halden desk | factory/deployer.py:40 | `app_module` always `"apps.halden"` | CAUGHT: `test_stub_product_new_deliveries_and_change` (1.0.0 never healthy: no world URL) |
| 4 | Halden world-schema check run for every client | factory/orders.py:188 | `if halden else []` -> `if True else []` | CAUGHT: `test_other_clients_tools_are_saved_without_a_halden_check` |

## 2026-12-16 - Orders per run (order_ids reused across runs)

Run with `uv run pytest -q tests/test_runs.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | Order dedupe on order_id alone (a second run's order is "already received") | frontdoor/store.py:123 | `WHERE run_id=? AND order_id=?` -> `WHERE order_id=?` | CAUGHT: `test_two_runs_same_order_id_and_request_ids_are_independent`, `test_order_status_goes_to_the_latest_run`, `test_an_older_store_is_migrated`, `test_restart_restores_open_runs_and_the_latest_only` |
| 2 | New product id ignores the run (two runs share routes, state and deliveries) | frontdoor/tools.py:31 | seed `run_id + order_id` -> `order_id` | CAUGHT: `test_product_id_is_unique_per_run_and_kept_for_changes`, `test_two_runs_same_order_id_and_request_ids_are_independent`, `test_restart_restores_open_runs_and_the_latest_only` |
| 3 | Delivery dedupe on request_id alone | frontdoor/tools.py:189 | `get_delivery(pid, rid)` -> lookup by `request_id` only | CAUGHT: `test_two_runs_same_order_id_and_request_ids_are_independent` |
| 4 | Restart restores products of every run | factory/orders.py:478 | run filter -> `if False:` | CAUGHT: `test_restart_restores_open_runs_and_the_latest_only` |
| 5 | order_status answers from the oldest run with that order_id | frontdoor/store.py:154 | `ORDER BY created_at DESC` -> `ORDER BY created_at` | CAUGHT: `test_two_runs_same_order_id_and_request_ids_are_independent`, `test_order_status_goes_to_the_latest_run`, `test_an_older_store_is_migrated`, `test_restart_restores_open_runs_and_the_latest_only` |

## 2026-12-16 - Real halden-trail 2.0.0 answers (envelope, line dict, ids) and unreadable data

Run with `uv run pytest -q tests/test_world_samples.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | Sim Hours envelope not unwrapped (the run's crash: no delivered_on at top level) | apps/halden/world.py:448 | `return unwrap(tool, data)` -> `return data` | CAUGHT: `test_real_tk102_is_decided_end_to_end`, `test_customer_found_by_id_when_the_ticket_names_no_order`, `test_rejected_only_when_not_even_the_hand_off_works`, `test_replacement_refused_out_of_stock_means_out_of_stock` |
| 2 | Order lines keyed by line id are not read | apps/halden/world.py:197 | dict branch disabled | CAUGHT: `test_order_from_the_real_answer`, `test_the_ship_line_is_shipping`, `test_missing_delivery_date_is_a_shape_error_naming_fields_not_values`, `test_real_tk102_is_decided_end_to_end`, `test_customer_found_by_id_when_the_ticket_names_no_order`, `test_replacement_refused_out_of_stock_means_out_of_stock` |
| 3 | Unreadable data crashes the delivery (503) again | apps/halden/service.py:105 | `except DATA_ERRORS` -> catches nothing | CAUGHT: `test_unreadable_order_goes_to_a_person_never_a_crash` (5 cases), `test_unreadable_ticket_answer_goes_to_a_person`, `test_rejected_only_when_not_even_the_hand_off_works` |
| 4 | A refused hand-off still answers "handled" | apps/halden/service.py:149 | `failed = signal[1] if signal else None` -> `failed = None` | CAUGHT: `test_rejected_only_when_not_even_the_hand_off_works` |
| 5 | find_orders ids not fetched (customer lookup finds nothing) | apps/halden/world.py:688 | `self.payments_get_order(...)` -> `None` | CAUGHT: `test_customer_found_by_id_when_the_ticket_names_no_order` |
| 6 | The line SHIP is not recognised as shipping | apps/halden/world.py:191 | `lid == "SHIP"` removed | SURVIVED at first: the test's SHIP line also had sku `ship`. Test changed to identify it by line id only; replanted: CAUGHT `test_the_ship_line_is_shipping` |

## 2026-12-16 - Discovery and R11-count fallbacks

Run with `uv run pytest -q tests/test_discovery.py tests/test_halden_world_ops.py`, one bug at a time.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | An unknown customer_returns shape is read as 0 | apps/halden/world.py:319 | `return None` -> `return 0` | CAUGHT: `test_count_returns_shapes` (6 cases), `test_unreadable_returns_answer_goes_to_a_person_and_is_saved` |
| 2 | Dated returns outside 90 days still count | apps/halden/world.py:329 | window `days` -> `days * 100` | CAUGHT: `test_count_returns_shapes[raw3-3]`, `test_dated_returns_outside_90_days_do_not_count` |
| 3 | Raw customer_returns answer not saved | apps/halden/service.py:221 | `_save_sample(...)` -> `pass` | CAUGHT: `test_unreadable_returns_answer_goes_to_a_person_and_is_saved` |
| 4 | view's response not saved | factory/discovery.py:358 | `self._save_view(view)` -> `pass` | CAUGHT: `test_no_parsable_people_falls_back_to_brief_ids_and_logs_view_keys`, `test_factory_saves_view_each_run_and_the_gate_ignores_samples` |
| 5 | Credential-like fields kept in view.json | factory/discovery.py:246 | `scrub` keeps every field | CAUGHT: `test_no_parsable_people_falls_back_to_brief_ids_and_logs_view_keys` |
| 6 | view's key names not logged on fallback | factory/discovery.py:368 | `view_keys=keys` -> `view_keys=[]` | CAUGHT: `test_no_parsable_people_falls_back_to_brief_ids_and_logs_view_keys` |

## 2026-12-16 - Run 01a27de9 fixes: in-band errors, reader, R3 guard, gift credit, discovery

Run with `uv run pytest -q -x <test>`, one bug at a time; the file was restored after each.

| # | Bug planted | Where | Change | Caught by |
|---|---|---|---|---|
| 1 | In-band `{"error": ...}` answers not detected | apps/halden/world.py:499 | the `data.get("error")` check -> `pass` | CAUGHT: `test_in_band_503_is_service_unavailable_and_other_errors_are_refusals` |
| 2 | Money action recorded as done without a clear success | apps/halden/service.py:466 | clear-success check -> `if False` | CAUGHT: `test_a_refund_without_a_clear_success_is_never_recorded_as_done` |
| 3 | An error answer stored as done (TK-137) | apps/halden/service.py:462 | `if res.get("error")` -> `if False` | CAUGHT: `test_an_error_answer_is_never_stored_as_done` |
| 4 | R3 guard skipped (refund before replacement) | apps/halden/policy.py:198 | `_replacement_first` returns the decision unchanged | CAUGHT: `test_guard_stops_a_halden_error_refund_before_replacement` |
| 5 | "arrived ... lens is cracked" not read as damaged on arrival (TK-104) | apps/halden/reader.py:72 | arrival-damage pattern removed | SURVIVED with `test_tk104_damaged_on_arrival_is_replaced_never_refunded`: "cracked" is also a defect word, so the outcome (replacement) is the same. Replanted against the condition test: CAUGHT `test_keyword_conditions_from_run_2` |
| 6 | Kept kit part returned (TK-109) | apps/halden/policy.py:112 | kept words removed from mentions only | SURVIVED: the kit-part filter excludes kept words too. Replanted with both exclusions removed: CAUGHT `test_tk109_kit_part_kept_is_excluded` |
| 7 | Gift credit to the buyer (TK-107) | apps/halden/service.py:217 | `order.gift_recipient_id = ...` -> `pass` | CAUGHT: `test_tk107_gift_credit_goes_to_the_recipient_who_wrote_in` |
| 8 | "wrong size" read as wrong_item (TK-131, TK-126) | apps/halden/reader.py:60 | `size` added back to WRONG_ITEM | CAUGHT: `test_keyword_conditions_from_run_2` |
| 9 | view's suggested_questions ignored | factory/discovery.py:429 | loop over `{}` | CAUGHT: `test_suggested_first_then_rules_and_under_50` |
| 10 | A deflection naming a person not followed | factory/discovery.py:438 | `other = None` | CAUGHT: `test_a_deflection_naming_someone_is_followed_to_them` |
| 11 | No rule follow-up after an unnamed deflection | factory/discovery.py:441 | `elif q.followup` -> `elif False` | CAUGHT: `test_a_deflection_without_a_name_gets_the_rule_followup` |
| 12 | R11-count answer not read into the mold | factory/discovery.py:550 | `"reading": "unclear"` | CAUGHT: `test_mold_records_the_two_open_questions_clearly` |
| 13 | Deployer drops READER_* model keys | factory/deployer.py:87 | prefix pass-through removed | CAUGHT: `test_deployer_passes_reader_and_model_keys_but_not_front_door_secrets` |
| 14 | Active reader not logged at app start | apps/halden/service.py:526 | `log.info(... reader ...)` -> `pass` | CAUGHT: `test_app_start_logs_the_active_reader_without_keys` |

## 2026-12-17 - live builder rehearsal on Brindle Bowl (fixture client, run live-1)

Real `claude -p` (claude-sonnet-5-5) built `product/policy.py` in a local product repo;
the examiner (openai/gpt-oss-120b via the reader chain) wrote 8 cases from the mold and
withdrew 1 (C4, over-specified) on review; gate passed 7/7, product commit 7295d31.
factory/examiner.py then planted 3 bugs in a copy of the built policy:

| # | Bug planted | Where (built product) | Caught by |
|---|---|---|---|
| 1 | first comparison flipped (`<=` -> `<`) | product/policy.py:47 | C1, C2, C3, C5 |
| 2 | `cfg["full_refund_days"]` + 1 | product/policy.py:68 | MISSED: no case on the day-2/day-3 edge |
| 3 | first if-condition negated (cutoff read) | product/policy.py:24 | MISSED: the crash hands to a person, which the cutoff cases expected |

Gap: the examiner's cases miss window edges; the miss is recorded in the ledger
(`mutate` 1/3) and stays visible rather than being tuned away.

## 2026-12-17 - live round 2 on Brindle Bowl (fixture client): boundary cases

The examiner must now cover every numeric constant's edges: last value inside and first value
outside (`full_refund_days` day 2/3, `credit_days` day 7/8, `approval_limit_cents` 6000/6001).
Code finds the edge a case tests from its own dates, amounts and expectation (a hand-off case
does not count; day and money edges need a money expectation) and asks again for missing edges.
Real `claude -p` (claude-sonnet-5-5) built the product; examiner openai/gpt-oss-120b wrote 13
cases (all six edges covered), withdrew 1 under-specified skip case on review; gate 12/12,
money cases run 3 times; product commit 467b6d0.

| # | Bug planted | Where (built product) | Caught by |
|---|---|---|---|
| 1 | first comparison flipped (planted in the first one in the file) | product/policy.py:23 (`_iso` date helper) | MISSED: a helper only the skip path uses |
| 2 | `cfg["full_refund_days"]` + 1 | product/policy.py:91 | CAUGHT: C10 (the day-3 edge case); missed in round 1 without edge cases |
| 3 | first if-condition negated (first in the file) | product/policy.py:23 | MISSED: same helper |

Replanted on the same build where the cases run (lines traced while the cases run; now the default):

| # | Bug planted | Where | Caught by |
|---|---|---|---|
| 1 | comparison flipped: `if not sid and tool == "orders_get_subscription"` | product/policy.py:76 | MISSED: runs, but no tested outcome depends on it (subscription lookup) |
| 2 | `cfg["full_refund_days"]` + 1 | product/policy.py:91 | CAUGHT: C10 |
| 3 | negated: error check on the cutoff read | product/policy.py:66 | MISSED: runs, but the cases' outcome is the same either way |

Result: the window edge bug from round 1 is now caught; the remaining misses are in lookup and
error-handling code whose result the examiner's cases do not depend on.

## 2026-12-17 — meal-box test client through the real factory path (builder inside the harness repo)

Real `claude -p` (claude-sonnet-5-5, $0.19, 58 s) built the Brindle Bowl product with its working
copy at `work/rehearsal-mealbox-144137/work/products/brindle-bowl-f7cae52b/repo` (inside the
harness repo). Examiner: the scripted fake model's 9 cases (all edges). Gate 9/9, money cases run
3 times; product commit 005c1ea released as 1.0.0 `kit:product:v1`. The run before this one
refused the same kind of build: its policy returned `request_approval` and the refund together,
and the kit guard let the money move; fixed in ce5114f (apps/kit/product.py guard, test
`test_guard_holds_money_even_when_the_policy_asks_for_approval_itself`).

| # | Bug planted | Where (built product) | Caught by |
|---|---|---|---|
| 1 | comparison flipped | product/policy.py:27 | CAUGHT: b1-day1, b1-day2, b1-day3 |
| 2 | constant + 1 (day window) | product/policy.py:67 | CAUGHT: b1-day3 (edge case) |
| 3 | condition negated | product/policy.py:27 | CAUGHT: b1-day1, b1-day2, b1-day3 |

Result: 3/3 caught.

## 2026-12-18 - built product larkspur-pantry-76b1239f (run 01a2884a-8d00-75a9-bff6-bc4ebf2bcff5)

Planted by factory/examiner.py in a copy of the built `product/policy.py`, checked with the examiner's cases.

| # | Bug planted | Where | Caught by |
|---|---|---|---|
| 1 | first comparison the cases run, flipped (<= <-> <, == <-> !=) | product/policy.py:105 | MISSED |
| 2 | first cfg[...] value the cases run, shifted by +1 | product/policy.py:150 | MISSED |
| 3 | first if-condition the cases run, negated | product/policy.py:49 | change_window_outside |

## 2026-12-19 - built product larkspur-pantry-03a51a14 (run 01a2904f-8cd5-7491-ba51-d35e11f4a334)

Planted by factory/examiner.py in a copy of the built `product/policy.py`, checked with the examiner's cases.

| # | Bug planted | Where | Caught by |
|---|---|---|---|
| 1 | first comparison the cases run, flipped (<= <-> <, == <-> !=) | product/policy.py:113 | MISSED |
| 2 | first cfg[...] value the cases run, shifted by +1 | - | not planted (no such code) |
| 3 | first if-condition the cases run, negated | product/policy.py:20 | c3_cutoff_thu_in, c5_cutoff_sat_in |
