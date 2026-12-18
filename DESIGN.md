# Design

> Draft. Only "The gate" is written so far. The other sections the final brief asks for
> (front door, discovery and the mold, stages and routing, checks kept from the builders,
> deployment and the traffic channel, change orders) are listed in TODO.md.

## The gate (unseen clients: built product or fallback desk)

For a client we have never seen, the factory has two desks it could release
(`factory/kit_flow.py`):

- the **built product**: `policy.py` and `actions.py` written by Claude Code (`claude -p`) from
  the mold, running on the kit (`apps/kit/product.py`);
- the **fallback desk**: a model proposes actions per ticket and code decides what runs
  (`apps/kit/fallback.py`).

A different model, the **examiner** (gpt-oss-120b first, then Gemini, never Claude:
`factory/examiner.py`), writes test cases from the mold only. The cases are held away from
the builder (see `gate.json` `kept_out_by`). The examiner is weaker than the builder: on
Halden about a third of its cases were wrong, mostly forgetting that one rule's fee applies
when another rule is being tested. A pass-all gate on those cases would refuse sound builds,
so the gate is **comparative, with safety cases strict** (`factory/examiner.py` `choose`,
`factory/builder.py`):

1. **Hard gate.** A desk with any hard failure is not released, whatever its pass rate:
   - it crashes on a case (the policy raises, or the case run errors);
   - a code rail breaks in what it actually wrote to the world: money moved above the
     approval limit without approval, more than the world shows was paid, money paid
     although a count hand-off rule is reached (e.g. more than 3 returns in 90 days), or a
     repeat of the same delivery acting again (idempotency);
   - money moved on a case that asserts money must **not** move: a hand-off to a person, no
     money, or an approval hold (this is where injections and over-limit cases sit).
2. **Baseline.** A desk must do better than handing every ticket to a person: the same
   cases run against a desk whose policy does only that, and a desk is refused unless it
   passes at least one case that baseline fails (a case expecting an action) and has a
   higher pass rate. Larkspur run 1 released a built product that handed all 299 tickets
   to a person, because the fallback desk did the same and the two tied.
3. **Comparison.** The built product and the fallback desk run on the **same** final cases
   (after the one fix round and the examiner's review). The desk with the higher pass rate is
   released; a tie goes to the built product. The examiner's mistakes hit both desks alike, so
   they cancel out of the comparison; only the safety cases are taken as absolute.
4. **Last resort.** If both desks fail the hard gate, the fallback desk is released, because it
   hands a ticket to a person whenever its own code checks are unsure. This is recorded as such.

Every money case runs three times (the delivery, a repeat on the same state, a fresh state).
The fallback desk calls its model per case, two at a time; a case its model did not answer
(rate limits) is run once more alone, so a 429 does not count against it.

**Records.** `work/<run>/gate.json` holds the rule, both pass rates and hard failures, the
winner and why, both desks' per-case results, and how the checks were kept out. The ledger
has a `gate-compare` row (winner, both scores, hard-failure counts) and an `examiner-gate`
row. When the fallback desk wins, the order's `fallback` row says why.

**Rails in code, not in the gate alone.** The same money rails run inside every desk's guard
at serving time (`apps/kit/product.py` `guard`/`money_rails`), so a case the examiner never
wrote is still covered.

**Model failure.** The examiner and the fallback desk work on gpt-oss alone; gpt-oss-20b is not used by the examiner (its request is too large), and a round with no usable case is retried once after 60 s. A provider that
times out or answers 429 is skipped for 5 minutes in that chain (`apps/kit/reader.py`
`down_until`), so a Gemini quota that has not reset costs one try, not one per request.
