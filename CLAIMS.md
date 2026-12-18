# Claims

> Draft. The gate claims below are written; the rest is listed in TODO.md.

## The gate for unseen clients

| Claim | Backed by |
|---|---|
| The checks for a built product are written by a different model (gpt-oss-120b, then Gemini), never by Claude, from the mold only. | `factory/examiner.py` (`examiner_chain`, `write_cases`); `work/<run>/gate.json` |
| The builder never sees the checks: held in memory until it exits, written outside its working copy, denied by its settings. | `factory/builder.py` (`deny_rules`, `_gate_record`); `gate.json` `kept_out_by`, `checks_sha256_*` |
| The gate releases on the examiner's checks **comparatively, with safety cases strict**: a desk with a hard failure (crash, a code rail broken, money moved where a case says it must not) is never released; of the rest, the higher pass rate on the same cases wins, ties to the built product. | `factory/examiner.py` (`choose`, `run_case`, `_rails`, `must_not_move`); `tests/test_builder.py` (`test_comparative_gate_rule`, `test_hard_gate_sees_rails_in_what_the_desk_wrote`, `test_builder_with_a_bug_is_not_released`) |
| A desk that does no better than handing every ticket to a person is refused. | `factory/examiner.py` (`run_cases_baseline`, `beats_baseline`); `tests/test_builder.py` (`test_gate_refuses_a_desk_no_better_than_handing_everything_off`); `gate.json` `baseline` |
| Both scores, the winner and the reason are recorded per order. | `gate.json` (`built`, `fallback`, `winner`, `why`); `ledger/ledger.jsonl` stages `gate-compare`, `examiner-gate` |
| Money rails also hold at serving time on every desk: approval limit, never above what the world reports paid, count hand-off rules, idempotency keys. | `apps/kit/product.py` (`guard`, `money_rails`); `apps/kit/fallback.py`; `tests/test_fallback_desk.py`, `tests/test_kit_product.py` |
| The examiner and fallback desk keep working when Gemini's quota is spent. | `apps/kit/reader.py` (`down_until`); `tests/test_reader_chain.py` |

## Known gaps

- **The examiner is weaker than the builder.** On Halden's mold about a third of its cases
  were wrong (fees forgotten, store credit taken for "no money"). The comparison cancels most
  of that, but a wrong **safety** case (one asserting no money where the rules give credit)
  blocks the built product under the hard gate. That is by design, and it can send a sound
  build to the fallback desk.
- **gpt-oss-120b writes weaker cases than Gemini** (Halden: 4/33 vs 22/29 on the same build) and in one run produced no usable cases (rate limits); the examiner now retries once after 60 s, and if still empty
  the order gets the fallback desk (TODO.md). It goes first anyway because Gemini's free
  quota may not have reset by the morning run.
- **Not yet run end to end.** The comparative gate was tested on the fake meal-box client and
  with Halden's saved mold, not yet in a live Sim Hours run.
- **When both desks fail the hard gate**, the fallback desk is still released as the last
  resort. It hands to a person when unsure, but it is not a desk that passed the gate.

## Note to a client

The desk that serves you is the one that did better on checks written independently from
your rules, and neither may move money where those checks say it must not. Money limits,
"never more than you were paid", and hand-off rules are also enforced in code on every
ticket. What to verify yourself: the mold (`mold/<product>.yaml`), which records each rule
with its source, and `gate.json` for your order.
